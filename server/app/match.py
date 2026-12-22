"""Find the new dart by fitting a dart model to all cameras at once.

A dart is a straight rod of known length that starts on the board surface and sticks out of it. Every camera
proposes straight lines through the changed pixels. Two lines from two cameras define exactly one axis in
space, which is then projected back into every picture and compared with what changed there. This works when the
dart falls apart into pieces (a dark barrel in front of a dark background), when other darts were nudged, and
with shadows or noise around it: those do not look like the same dart from two sides.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

import cv2
import numpy as np

from .calibration import CameraCalibration
from .detector import DartObservation
from .geometry import line_from_point_dir

BODY_MM = np.arange(2.0, 122.0, 4.0)            # sample positions along the dart, from the tip
BELOW_MM = np.arange(-30.0, -5.0, 4.0)          # the same axis continued behind the board: nothing may be there
SIDE_MM = np.arange(14.0, 92.0, 9.0)            # beside point and barrel nothing changes either (a hand does)
FLIGHT_MM = np.arange(103.0, 124.0, 4.0)
SIDE_OFFSET = 13.0
MAX_TILT = math.radians(38.0)
MAX_RADIUS = 235.0                              # impact this far from the centre is not on the board or its rim
LINES_PER_CAMERA = 10
MIN_COVERAGE = 0.38                             # part of the visible dart that must have changed


@dataclass
class View:
    """The changed pixels of one camera."""

    cid: str
    calib: CameraCalibration
    mask: np.ndarray                             # uint8 0/255, what is new in the picture
    old: np.ndarray | None = None                # bool, darts that were there before
    P: np.ndarray = field(init=False)
    C: np.ndarray = field(init=False)
    evidence: np.ndarray = field(init=False)     # 0..1 per pixel
    points: np.ndarray = field(init=False)       # changed pixels, lens-corrected, in calibration pixels
    weights: np.ndarray = field(init=False)

    def __post_init__(self):
        pose = self.calib.pose
        self.P = pose.K @ np.column_stack([pose.R, pose.t])
        self.C = pose.center
        h, w = self.mask.shape
        self.size = (w, h)
        self.scale = np.array([w / self.calib.image_size[0], h / self.calib.image_size[1]])
        ev = (self.mask > 0).astype(np.float32)
        if self.old is not None and self.old.any():
            # a hit moves the darts next to it a little: changes along their outline say less
            r = max(2, int(round(0.007 * math.hypot(w, h))))
            near = cv2.dilate(self.old.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1,) * 2))
            ev[near > 0] *= 0.35
        ys, xs = np.nonzero(ev)
        if len(xs) > 6000:
            step = np.random.default_rng(0).choice(len(xs), 6000, replace=False)
            ys, xs = ys[step], xs[step]
        self.weights = ev[ys, xs].astype(np.float64)
        px = np.column_stack([xs, ys]).astype(np.float64)
        self.points = self.calib.undistort_px(px, self.size) / self.scale
        self.evidence = cv2.dilate(ev, np.ones((3, 3), np.uint8))
        corners = np.array([[x, y] for x in (0, w / 2, w - 1) for y in (0, h / 2, h - 1)], float)
        und = self.calib.undistort_px(corners, self.size) / self.scale
        self._lo, self._hi = und.min(axis=0), und.max(axis=0)

    # ---------------------------------------------------------------- projection
    def project(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Lens-corrected calibration pixels of 3D points (..., 3) and whether they are in the picture."""
        q = X @ self.P[:, :3].T + self.P[:, 3]
        ok = q[..., 2] > 1.0
        uv = q[..., :2] / np.where(ok, q[..., 2], 1.0)[..., None]
        ok &= np.all((uv > self._lo) & (uv < self._hi), axis=-1)
        return uv, ok

    def sample(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """For 3D points: the evidence, whether they are in the picture, whether another dart is there."""
        uv, ok = self.project(X)
        px = self.calib.distort_px(uv.reshape(-1, 2) * self.scale, self.size).reshape(uv.shape)
        i = np.round(np.nan_to_num(px, nan=-1.0)).clip(-1, 1e6).astype(int)
        ok = ok & (i[..., 0] >= 0) & (i[..., 1] >= 0) & (i[..., 0] < self.size[0]) & (i[..., 1] < self.size[1])
        out = np.zeros(ok.shape, np.float32)
        hidden = np.zeros(ok.shape, bool)
        at = i[..., 1][ok], i[..., 0][ok]
        out[ok] = self.evidence[at]
        if self.old is not None:
            hidden[ok] = self.old[at]
        return out, ok, hidden

    def px_per_mm(self, X: np.ndarray) -> float:
        return self.calib.pose.focal / max(self.calib.pose.depth(X), 1.0)

    # ---------------------------------------------------------------- line candidates
    def lines(self) -> list[np.ndarray]:
        """Straight lines (homogeneous, calibration pixels) that run along changed pixels the furthest."""
        if len(self.points) < 12:
            return []
        w, h = self.calib.image_size
        diag = math.hypot(w, h)
        c = self.points.mean(axis=0)
        up = self._up(c)
        rel = self.points - c
        rho_bin, t_bin = max(diag / 450, 2.0), max(diag / 180, 4.0)
        found = []
        for deg in np.arange(-48.0, 48.1, 1.5):
            a = math.radians(deg)
            d = np.array([up[0] * math.cos(a) - up[1] * math.sin(a), up[0] * math.sin(a) + up[1] * math.cos(a)])
            n = np.array([-d[1], d[0]])
            rho, t = rel @ n / rho_bin, rel @ d / t_bin
            r0, t0 = math.floor(rho.min()), math.floor(t.min())
            ri, ti = (rho - r0).astype(int), (t - t0).astype(int)
            nr, nt = ri.max() + 1, ti.max() + 1
            hist = np.bincount(ri * nt + ti, weights=self.weights, minlength=nr * nt).reshape(nr, nt)
            cover = np.minimum(hist / 1.5, 1.0).sum(axis=1)
            for k in np.argsort(-cover)[:6]:
                if cover[k] >= 4:
                    found.append((float(cover[k]), c + n * (r0 + k + 0.5) * rho_bin, d))
        found.sort(key=lambda f: -f[0])
        out: list[tuple[np.ndarray, np.ndarray]] = []
        half = 0.09 * diag
        for _, p, d in found:
            n = np.array([-d[1], d[0]])
            ends = [p + d * s for s in (-half, half)]
            if any(max(abs((e - q) @ np.array([-dq[1], dq[0]])) for e in ends) < 2.5 * rho_bin for q, dq in out):
                continue
            out.append((p, d))
            if len(out) >= LINES_PER_CAMERA:
                break
        return [line_from_point_dir(p, d) for p, d in out]

    def _up(self, p: np.ndarray) -> np.ndarray:
        """Image direction 'out of the board' around an image point (vanishing point of the board normal)."""
        v = self.calib.pose.K @ self.calib.pose.R[:, 2]
        d = v[:2] - v[2] * p
        n = np.linalg.norm(d)
        return d / n if n > 1e-9 else np.array([0.0, -1.0])


@dataclass
class Axis:
    impact: np.ndarray           # (3,) on the board plane
    dir: np.ndarray              # unit vector towards the flight
    score: float
    coverage: dict[str, float]   # changed part of the dart per camera (parts hidden by other darts left out)
    visible: dict[str, float]    # part of the dart that is in the picture and not hidden


def _plane(view: View, line: np.ndarray) -> np.ndarray:
    p = view.P.T @ line
    return p / np.linalg.norm(p[:3])


def _pair_axes(pa: np.ndarray, pb: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Axes in space (impact points, directions) for all pairs of planes from two cameras."""
    a, b = np.repeat(pa, len(pb), axis=0), np.tile(pb, (len(pa), 1))
    d = np.cross(a[:, :3], b[:, :3])
    n = np.linalg.norm(d, axis=1)
    det = a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]
    ok = (n > 0.12) & (np.abs(det) > 1e-6)       # else both cameras look along the same plane
    a, b, d, n, det = a[ok], b[ok], d[ok], n[ok], det[ok]
    d = d / n[:, None] * np.where(d[:, 2] >= 0, 1.0, -1.0)[:, None]
    x = (-a[:, 3] * b[:, 1] + b[:, 3] * a[:, 1]) / det
    y = (-a[:, 0] * b[:, 3] + b[:, 0] * a[:, 3]) / det
    return _plausible(np.column_stack([x, y, np.zeros(len(x))]), d)


def _plane_axes(pl: np.ndarray, step_mm: float, tilts_deg) -> tuple[np.ndarray, np.ndarray]:
    """Axes that one camera alone allows for a line: every impact point and tilt within its viewing plane."""
    n = pl[:3]
    g = float(np.linalg.norm(n[:2]))
    if g < 1e-3:
        return np.zeros((0, 3)), np.zeros((0, 3))
    foot, along = -pl[3] * n[:2] / g ** 2, np.array([-n[1], n[0], 0.0]) / g
    up = np.array([0.0, 0.0, 1.0]) - n[2] * n
    up /= np.linalg.norm(up)
    s = np.arange(-MAX_RADIUS, MAX_RADIUS, step_mm)
    a = np.radians(np.asarray(tilts_deg, float))
    impacts = np.append(foot, 0.0) + np.multiply.outer(s, along)
    dirs = np.multiply.outer(np.cos(a), up) + np.multiply.outer(np.sin(a), along)
    return _plausible(np.repeat(impacts, len(a), axis=0), np.tile(dirs, (len(s), 1)))


def _plausible(impacts: np.ndarray, dirs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    ok = (dirs[:, 2] > math.cos(MAX_TILT)) & (np.hypot(impacts[:, 0], impacts[:, 1]) <= MAX_RADIUS)
    return impacts[ok], dirs[ok]


def _mean(values: np.ndarray, seen: np.ndarray, default: float) -> np.ndarray:
    n = seen.sum(axis=1)
    return np.where(n > 0, (values * seen).sum(axis=1) / np.maximum(n, 1), default)


def _best(impacts: np.ndarray, dirs: np.ndarray, views: list[View]) -> Axis | None:
    """The axis for which the pictures agree best with a dart on it."""
    if len(impacts) == 0:
        return None
    total = np.zeros(len(impacts))
    count = np.zeros(len(impacts))
    covs, vis = {}, {}
    for v in views:
        e = np.cross(dirs, impacts + dirs * 60.0 - v.C)
        e /= np.maximum(np.linalg.norm(e, axis=1), 1e-9)[:, None]

        def at(s, off):
            return v.sample(impacts[:, None] + s[None, :, None] * dirs[:, None] + off * e[:, None])

        c, ok, hidden = at(BODY_MM, 0.0)
        for off in (-1.8, 1.8):
            c = np.maximum(c, at(BODY_MM, off)[0])
        seen = ok & ~(hidden & (c < 0.3))        # behind or in front of another dart: says nothing
        n_seen = seen.sum(axis=1)
        cov = _mean(c, seen, 0.0)
        below, ok_b, _ = at(BELOW_MM, 0.0)
        # beside the dart: one side may well be covered by a shadow or another dart, both only by a hand
        beside = np.minimum(*(_mean(x, k, 0.0) for x, k, _ in (at(SIDE_MM, -SIDE_OFFSET), at(SIDE_MM, SIDE_OFFSET))))
        flight = np.mean([_mean(x, k & ~(h & (x < 0.3)), 0.5) for x, k, h in (at(FLIGHT_MM, -5.0), at(FLIGHT_MM, 5.0))],
                         axis=0)
        point = _mean(c[:, :5], seen[:, :5], 0.3)               # decides where the dart starts
        part = n_seen / len(BODY_MM)
        use = n_seen >= 6
        total += use * (cov + 0.25 * flight + 0.25 * point - 0.45 * _mean(below, ok_b, 0.0) - 0.8 * beside) \
            * np.minimum(0.4 + 0.75 * part, 1.0)
        count += use
        covs[v.cid], vis[v.cid] = np.where(use, cov, 0.0), part
    tilt = np.arccos(np.clip(dirs[:, 2], -1.0, 1.0))
    total -= 0.35 * len(views) * np.maximum(0.0, tilt / MAX_TILT - 0.4) ** 2
    good = (np.max(list(covs.values()), axis=0) >= MIN_COVERAGE) & (count > 0) & (total > 0.4 * count)
    if not good.any():
        return None
    k = int(np.argmax(np.where(good, total, -np.inf)))
    return Axis(impacts[k], dirs[k], float(total[k]), {c: float(x[k]) for c, x in covs.items()},
                {c: float(x[k]) for c, x in vis.items()})


def _refine_line(view: View, axis: Axis) -> tuple[np.ndarray, float] | None:
    """Exact image line of the dart: centre of the changed pixels per piece of length, all pieces equal.

    (A plain fit through all pixels would mostly follow the wide flight.)
    """
    ends, ok = view.project(np.array([axis.impact - axis.dir * 4.0, axis.impact + axis.dir * 140.0]))
    p, d = ends[0], ends[1] - ends[0]
    length = float(np.linalg.norm(d))
    if length < 8:
        return None
    d = d / length
    ppm = view.px_per_mm(axis.impact + axis.dir * 40.0)
    band = max(5.5 * ppm, 3.0)
    for _ in range(25):                          # follow the pixels until the line no longer moves
        n = np.array([-d[1], d[0]])
        rel = view.points - p
        t, r = rel @ d, rel @ n
        sel = (t > -2.0 * ppm) & (t < length) & (np.abs(r) < band)
        if np.count_nonzero(sel) < 10:
            return None
        bins = (t[sel] / max(length / 45, 2.0)).astype(int)
        bins -= bins.min()
        wt = np.bincount(bins, weights=view.weights[sel])
        good = wt >= 1.0
        if np.count_nonzero(good) < 6:
            return None
        tm = np.bincount(bins, weights=view.weights[sel] * t[sel])[good] / wt[good]
        rm = np.bincount(bins, weights=view.weights[sel] * r[sel])[good] / wt[good]
        w = np.ones(len(tm))
        for _i in range(6):
            A = np.column_stack([np.ones_like(tm), tm])
            k = np.linalg.lstsq(A * w[:, None], rm * w, rcond=None)[0]
            res = np.abs(rm - A @ k)
            s = max(1.5 * float(np.median(res)), 0.35)
            w = np.sqrt(np.minimum(1.0, s / np.maximum(res, 1e-9)))
        p = p + n * k[0]
        d = d + n * k[1]
        d /= np.linalg.norm(d)
        band = max(4.2 * ppm, 2.5)
        if abs(k[0]) < 0.002 and abs(k[1]) * length < 0.002:
            break
    return line_from_point_dir(p, d), float(np.median(res))


def _tip(view: View, axis: Axis, line: np.ndarray) -> tuple[np.ndarray, bool]:
    """Image position of the tip on the line: where the changes start, if that is close to the computed impact."""
    uv, _ = view.project(axis.impact[None])
    n = line[:2]
    p = uv[0] - n * (n @ uv[0] + line[2])
    top, _ = view.project((axis.impact + axis.dir * 30.0)[None])
    d = np.array([-n[1], n[0]])
    d = d if d @ (top[0] - uv[0]) > 0 else -d
    ppm = view.px_per_mm(axis.impact)
    rel = view.points - p
    t = rel @ d
    near = np.abs(rel @ n) < max(1.6 * ppm, 1.8)
    s = np.sort(t[near & (t > -9.0 * ppm) & (t < 26.0 * ppm)])
    if len(s) < 5:
        return p, False
    # first position that is followed by a closed run of changed pixels (not a lonely speck)
    run = np.searchsorted(s, s + max(5.0 * ppm, 4.0)) - np.arange(len(s))
    solid = np.nonzero(run >= max(4, 0.5 * np.median(run)))[0]
    if len(solid) == 0:
        return p, False
    start = float(s[solid[0]])
    if start > 9.0 * ppm:
        return p, False                          # the point itself is not visible: keep the computed impact
    return p + d * start, True


def match_dart(views: list[View]) -> list[DartObservation]:
    """The new dart as seen by each camera (empty if nothing in the pictures looks like one)."""
    planes = {}
    for v in views:
        lines = v.lines()
        if lines:
            planes[v.cid] = np.array([_plane(v, l) for l in lines])
    pairs = [_pair_axes(planes[a.cid], planes[b.cid]) for a, b in itertools.combinations(views, 2)
             if a.cid in planes and b.cid in planes]
    best = _best(*(np.concatenate(x) for x in zip(*pairs)), views) if pairs else None
    if best is None or sum(_reliable(best, v) for v in views) < 2:
        # only one camera has a clear view: search along its lines, the others still have their say
        cand = [_plane_axes(p, 4.0, np.arange(-24.0, 24.1, 6.0)) for pl in planes.values() for p in pl[:4]]
        coarse = _best(*(np.concatenate(x) for x in zip(*cand)), views) if cand else None
        if coarse is not None and (best is None or coarse.score > best.score):
            best = coarse
    if best is None:
        return []
    used = [v for v in views if _reliable(best, v)]
    if not used:
        used = [max(views, key=lambda v: best.coverage[v.cid] * best.visible[v.cid])]
    return [o for o in (_observation(v, best) for v in used) if o is not None]


def _reliable(axis: Axis, v: View) -> bool:
    return axis.coverage[v.cid] >= MIN_COVERAGE and axis.visible[v.cid] >= 0.4


def _observation(v: View, axis: Axis) -> DartObservation | None:
    fit = _refine_line(v, axis)
    if fit is None:
        return None
    line, spread = fit
    tip, seen = _tip(v, axis, line)
    ends, _ = v.project(np.array([axis.impact, axis.impact + axis.dir * 138.0]))
    d = np.array([-line[1], line[0]])
    d = d if d @ (ends[1] - ends[0]) > 0 else -d
    cov = axis.coverage[v.cid]
    s = v.scale
    tip_px, d_px = tip * s, d * s / np.linalg.norm(d * s)
    quality = float(np.clip(cov * (1.0 if seen else 0.6) / (1.0 + 0.25 * max(0.0, spread - 1.0)), 0.1, 1.0))
    ppm = v.px_per_mm(axis.impact)
    notes = [] if seen else ["Spitze nicht sichtbar, aus der Achse berechnet"]
    return DartObservation(cam_id=v.cid, tip=(float(tip_px[0]), float(tip_px[1])),
                           direction=(float(d_px[0]), float(d_px[1])),
                           line=tuple(float(x) for x in line_from_point_dir(tip_px, d_px)),
                           length_px=float(np.linalg.norm((ends[1] - ends[0]) * s)), width_px=float(7.0 * ppm * s[0]),
                           area_px=int(np.count_nonzero(v.mask)), tip_side_method="model", quality=quality,
                           notes=notes, undistorted=True)
