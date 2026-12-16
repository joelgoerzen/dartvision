"""Automatic calibration refinement: align the board model with the edges in the camera image.

The clicked points give a rough board -> image mapping (homography). The board itself has hundreds of
sharp colour edges at known positions: the ring borders (bull, triple, double) and the borders between the
segments. For each such model edge point we search the image along the edge normal for the strongest colour
gradient and then fit the homography plus a radial lens distortion (k1, k2) to all measured edge points
(robust Gauss-Newton, coarse to fine). This

* removes the click noise of the manual calibration,
* estimates the lens distortion (wide angle lenses), which the manual 4-7 points cannot,
* follows small camera movements (a knock against the camera, thermal drift) when run on an empty-board
  image from time to time (see engine drift tracking).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import cv2
import numpy as np

from .board import DEFAULT_SPEC, BoardSpec, boundary_angle, calibration_points
from .calibration import CameraCalibration
from .geometry import apply_h, distort_points, has_distortion

log = logging.getLogger("dartvision.autocal")

# board points whose image positions parametrise the homography (well spread, always in front of the camera)
ANCHORS = np.array([[120.0, 0.0], [0.0, 120.0], [-120.0, 0.0], [0.0, -120.0]])


@dataclass
class EdgeModel:
    P: np.ndarray        # (N, 2) board points on an edge (mm)
    n: np.ndarray        # (N, 2) unit edge normal on the board
    gap: np.ndarray      # (N,) distance (mm) to the next parallel edge: limits the search window
    kind: np.ndarray     # (N,) 0 = ring, 1 = segment border


def edge_model(spec: BoardSpec = DEFAULT_SPEC) -> EdgeModel:
    P, n, gap, kind = [], [], [], []
    radii = [spec.double_outer, spec.double_inner, spec.triple_outer, spec.triple_inner, spec.bull_outer,
             spec.bull_inner]
    for r in radii:
        others = [abs(r - q) for q in radii + [0.0] if q != r]
        g = min(others)
        if r <= spec.bull_outer:
            angles = np.arange(0.0, 360.0, 9.0) + 4.5
        else:
            # around each segment centre, away from the radial wires
            angles = np.concatenate([boundary_angle(i) + 9.0 + np.array([-6.0, -3.0, 0.0, 3.0, 6.0])
                                     for i in range(20)])
        for a in np.radians(angles):
            u = np.array([math.cos(a), math.sin(a)])
            P.append(r * u)
            n.append(u)
            gap.append(g)
            kind.append(0)
    # borders between neighbouring segments (colour changes: black/cream, red/green)
    ring_r = sorted(radii)
    for i in range(20):
        a = math.radians(boundary_angle(i))
        u = np.array([math.cos(a), math.sin(a)])
        t = np.array([-u[1], u[0]])
        for r in np.arange(spec.bull_outer + 5.0, spec.double_outer - 1.0, 5.0):
            if min(abs(r - q) for q in ring_r) < 2.5:
                continue
            P.append(r * u)
            n.append(t)
            gap.append(r * math.radians(18.0) / 2)
            kind.append(1)
    return EdgeModel(np.array(P), np.array(n), np.array(gap), np.array(kind))


@dataclass
class RefineResult:
    calibration: CameraCalibration
    accepted: bool
    message: str
    edge_points: int = 0
    rms_px: float = float("nan")
    shift_px: float = 0.0              # median movement of the board in the image vs. the start
    max_shift_px: float = 0.0
    click_rms_px: float = float("nan")  # how well the clicked points agree with the refined model
    dist: tuple[float, float] = (0.0, 0.0)
    details: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {"accepted": self.accepted, "message": self.message, "edge_points": self.edge_points,
                "rms_px": round(self.rms_px, 3) if math.isfinite(self.rms_px) else None,
                "shift_px": round(self.shift_px, 2), "max_shift_px": round(self.max_shift_px, 2),
                "click_rms_px": round(self.click_rms_px, 2) if math.isfinite(self.click_rms_px) else None,
                "k1": round(self.dist[0], 5), "k2": round(self.dist[1], 5)}


class _Projector:
    """board mm -> distorted image px for parameter vector [8 anchor coords, k1, k2]."""

    def __init__(self, K: np.ndarray):
        self.K = K

    @staticmethod
    def H(theta: np.ndarray) -> np.ndarray:
        img = theta[:8].reshape(4, 2).astype(np.float32)
        return cv2.getPerspectiveTransform(ANCHORS.astype(np.float32), img).astype(np.float64)

    def __call__(self, theta: np.ndarray, P: np.ndarray) -> np.ndarray:
        und = apply_h(self.H(theta), P)
        return distort_points(und, self.K, (theta[8], theta[9]))


def _sample_profiles(img: np.ndarray, p: np.ndarray, d: np.ndarray, half: np.ndarray, step: float = 0.5):
    """Colour profiles along the normals: returns positions t (K,) and profiles (N, K, C)."""
    L = float(half.max()) + 2.0
    t = np.arange(-L, L + 1e-9, step, dtype=np.float32)
    xs = (p[:, 0:1] + d[:, 0:1] * t[None, :]).astype(np.float32)
    ys = (p[:, 1:2] + d[:, 1:2] * t[None, :]).astype(np.float32)
    prof = cv2.remap(img, xs, ys, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    if prof.ndim == 2:
        prof = prof[..., None]
    return t, prof.astype(np.float32)


def _measure(img: np.ndarray, proj: _Projector, theta: np.ndarray, model: EdgeModel, search_px: float,
             size: tuple[int, int], wire_mm: float = 0.6):
    """Find the colour border along each model normal. Returns (idx, measured points, normals) of usable ones.

    The border is located with a gapped step filter: mean colour of a window on one side minus the other,
    leaving a gap for the spider wire that sits on every border. Because the wire is centred on the border,
    the response peaks at the wire centre instead of at one of its two flanks.
    """
    w, h = size
    p = proj(theta, model.P)
    q = proj(theta, model.P + 0.5 * model.n)
    tb = np.column_stack([-model.n[:, 1], model.n[:, 0]])
    pt = proj(theta, model.P + 0.5 * tb)
    # search and measure along the normal of the edge *in the image* (under strong perspective the image of
    # the board normal is not perpendicular to the imaged edge)
    tan = pt - p
    d = np.column_stack([-tan[:, 1], tan[:, 0]])
    d /= np.maximum(np.linalg.norm(d, axis=1), 1e-9)[:, None]
    s = ((q - p) * d).sum(axis=1)
    d *= np.sign(s)[:, None]
    s = np.abs(s)                                         # px per 0.5 mm board normal, along the image normal
    ok = np.all(np.isfinite(p), axis=1) & np.all(np.isfinite(q), axis=1) & np.all(np.isfinite(pt), axis=1)
    ok &= s > 1e-6
    # visible, not too close to the border, in front of the camera (homography sign)
    hom = np.column_stack([model.P, np.ones(len(model.P))]) @ proj.H(theta).T
    ok &= hom[:, 2] > 0
    ok &= (p[:, 0] > 6) & (p[:, 0] < w - 7) & (p[:, 1] > 6) & (p[:, 1] < h - 7)
    px_per_mm = 2.0 * s
    gap_px = np.maximum(wire_mm * px_per_mm, 0.5)                 # half gap for the wire
    win_px = np.clip(1.2 * px_per_mm, 1.0, 4.0)                   # averaging window on each side
    half = np.minimum(search_px, 0.5 * model.gap * px_per_mm - gap_px - win_px)
    ok &= half >= 1.0                                     # edges squeezed together: not measurable
    idx = np.nonzero(ok)[0]
    if len(idx) < 20:
        return idx[:0], np.zeros((0, 2)), np.zeros((0, 2))
    step = 0.5
    t, prof = _sample_profiles(img, p[idx], d[idx], half[idx] + gap_px[idx] + win_px[idx] + 1.0, step)
    n_s, n_t, n_c = prof.shape
    cs = np.concatenate([np.zeros((n_s, 1, n_c), np.float32), np.cumsum(prof, axis=1)], axis=1)
    g = np.maximum(np.round(gap_px[idx] / step).astype(int), 1)
    wn = np.maximum(np.round(win_px[idx] / step).astype(int), 1)
    k = np.arange(n_t)[None, :]

    def box(a, b):   # mean of prof[:, a:b] per row/position (indices clipped)
        a = np.clip(a, 0, n_t)
        b = np.clip(b, 0, n_t)
        sa = np.take_along_axis(cs, a[..., None].repeat(n_c, axis=2), axis=1)
        sb = np.take_along_axis(cs, b[..., None].repeat(n_c, axis=2), axis=1)
        return (sb - sa) / np.maximum(b - a, 1)[..., None]

    right = box(k + g[:, None], k + g[:, None] + wn[:, None])
    left = box(k - g[:, None] - wn[:, None] + 1, k - g[:, None] + 1)
    resp = np.sqrt(((right - left) ** 2).sum(axis=2))
    inside = np.abs(t)[None, :] <= half[idx][:, None]
    resp = np.where(inside, resp, 0.0)
    kk = np.argmax(resp, axis=1)
    rows = np.arange(len(idx))
    peak = resp[rows, kk]
    kk = np.clip(kk, 1, n_t - 2)
    g0, g1, g2 = resp[rows, kk - 1], resp[rows, kk], resp[rows, kk + 1]
    den = g0 - 2 * g1 + g2
    off = np.where(np.abs(den) > 1e-6, 0.5 * (g0 - g2) / den, 0.0)
    tk = t[kk] + np.clip(off, -1.0, 1.0) * step
    # a real border: clear colour step, and not at the end of the search window
    strong = (peak > 25.0) & (np.abs(tk) < half[idx] - 0.25)
    idx, tk, dn = idx[strong], tk[strong], d[idx][strong]
    m = p[idx] + dn * tk[:, None]
    return idx, m, dn


def _edge_score(grad: np.ndarray, proj: _Projector, theta: np.ndarray, model: EdgeModel) -> float:
    """How well the model edges lie on image edges (mean gradient magnitude at the predicted edges)."""
    h, w = grad.shape[:2]
    p = proj(theta, model.P)
    ok = np.all(np.isfinite(p), axis=1) & (p[:, 0] >= 0) & (p[:, 0] < w - 1) & (p[:, 1] >= 0) & (p[:, 1] < h - 1)
    if ok.sum() < 50:
        return 0.0
    v = cv2.remap(grad, p[ok, 0:1].astype(np.float32), p[ok, 1:2].astype(np.float32), cv2.INTER_LINEAR)
    return float(v.mean()) * min(1.0, ok.sum() / (0.5 * len(p)))


def _initial_theta(cal: CameraCalibration, image: np.ndarray, proj: _Projector, model: EdgeModel,
                   spec: BoardSpec, estimate_distortion: bool) -> np.ndarray:
    """Start values: the clicked homography, tried with a few lens distortions (wide angle lenses)."""
    base = np.concatenate([apply_h(cal.H, ANCHORS).ravel(), [cal.dist[0], cal.dist[1]]])
    if not estimate_distortion or len(cal.points) < 4:
        return base
    from .geometry import fit_homography, undistort_points

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    gray = cv2.GaussianBlur(gray.astype(np.float32), (0, 0), 3.0)
    grad = cv2.magnitude(cv2.Sobel(gray, cv2.CV_32F, 1, 0), cv2.Sobel(gray, cv2.CV_32F, 0, 1))
    ref = calibration_points(spec)
    board = np.array([ref[p["name"]] for p in cal.points])
    clicks = np.array([[p["x"], p["y"]] for p in cal.points])
    best, best_score = base, _edge_score(grad, proj, base, model)
    for k1 in (-0.1, -0.2, -0.3, -0.4, 0.1):
        try:
            H = fit_homography(board, undistort_points(clicks, proj.K, (k1, 0.0))).H
        except ValueError:
            continue
        th = np.concatenate([apply_h(H, ANCHORS).ravel(), [k1, 0.0]])
        sc = _edge_score(grad, proj, th, model)
        if sc > best_score * 1.03:
            best, best_score = th, sc
    return best


def _solve(proj: _Projector, theta: np.ndarray, model: EdgeModel, idx: np.ndarray, m: np.ndarray,
           dn: np.ndarray, free: np.ndarray, prior_sigma: np.ndarray, huber: float, iters: int = 6):
    P = model.P[idx]
    weights = np.ones(len(idx))
    for _ in range(iters):
        p0 = proj(theta, P)
        r0 = ((m - p0) * dn).sum(axis=1)
        a = np.abs(r0)
        weights = np.where(a <= huber, 1.0, huber / np.maximum(a, 1e-9))
        J = np.zeros((len(idx), len(theta)))
        for j in np.nonzero(free)[0]:
            eps = 0.05 if j < 8 else 1e-4
            th = theta.copy()
            th[j] += eps
            J[:, j] = ((proj(th, P) - p0) * dn).sum(axis=1) / eps
        Jf = J[:, free]
        A = Jf.T @ (Jf * weights[:, None])
        b = Jf.T @ (weights * r0)
        # weak priors (keep distortion small unless the data clearly wants it) + Levenberg damping
        pri = 1.0 / prior_sigma[free] ** 2
        A += np.diag(pri) + 1e-3 * np.diag(np.diag(A))
        b -= pri * (theta[free] - 0.0) * (~np.isinf(prior_sigma[free]))
        try:
            delta = np.linalg.solve(A, b)
        except np.linalg.LinAlgError:
            break
        theta = theta.copy()
        theta[free] += delta
        if np.abs(delta[: min(8, len(delta))]).max(initial=0.0) < 1e-3:
            break
    p = proj(theta, P)
    r = ((m - p) * dn).sum(axis=1)
    return theta, r


def refine_calibration(cal: CameraCalibration, image: np.ndarray, spec: BoardSpec = DEFAULT_SPEC,
                       estimate_distortion: bool = True, search_px: float = 14.0,
                       max_shift_px: float | None = None, max_click_rms_px: float = 8.0) -> RefineResult:
    """Refine homography (+ distortion) of `cal` on an image of the (empty) board."""
    h, w = image.shape[:2]
    size = (w, h)
    if size != tuple(cal.image_size):
        # work at the calibration resolution
        image = cv2.resize(image, tuple(cal.image_size), interpolation=cv2.INTER_AREA)
        size = tuple(cal.image_size)
        w, h = size
    model = edge_model(spec)
    focal = cal.pose.focal
    K = cal.K_for(size)
    proj = _Projector(K)
    theta = _initial_theta(cal, image, proj, model, spec, estimate_distortion)
    free = np.ones(10, bool)
    if not estimate_distortion:
        free[8:] = False
    prior = np.array([np.inf] * 8 + [0.35, 0.15])

    levels = [(search_px, 2.0), (max(search_px * 0.5, 4.0), 1.2), (3.0, 0.8), (2.0, 0.6)]
    img_f = image.astype(np.float32)
    r = np.zeros(0)
    idx = np.zeros(0, int)
    for k, (sp, sigma) in enumerate(levels):
        blurred = cv2.GaussianBlur(img_f, (0, 0), sigma)
        for _ in range(2):
            idx, m, dn = _measure(blurred, proj, theta, model, sp, size)
            if len(idx) < 40:
                return RefineResult(cal, False, "Zu wenige Board-Kanten gefunden (Licht, Schärfe, Bildausschnitt?)",
                                    edge_points=int(len(idx)))
            fr = free.copy()
            if k == 0:
                fr[9] = False          # k2 only once the coarse alignment is done
            theta, r = _solve(proj, theta, model, idx, m, dn, fr, prior, huber=max(1.0, sp / 4))

    inl = np.abs(r) < 1.5
    rms = float(np.sqrt(np.mean(r[inl] ** 2))) if inl.any() else float("inf")
    H = proj.H(theta)
    dist = (float(theta[8]), float(theta[9])) if estimate_distortion else tuple(cal.dist)
    # how far did the board move in the image?
    grid = np.array([[r_ * math.cos(a), r_ * math.sin(a)] for r_ in (60.0, 120.0, 170.0)
                     for a in np.linspace(0, 2 * math.pi, 12, endpoint=False)])
    before = cal.board_to_image(grid, size)
    after = distort_points(apply_h(H, grid), K, dist)
    vis = np.all(np.isfinite(before), axis=1) & np.all(np.isfinite(after), axis=1)
    vis &= (after[:, 0] > 0) & (after[:, 0] < w) & (after[:, 1] > 0) & (after[:, 1] < h)
    moves = np.linalg.norm(after[vis] - before[vis], axis=1) if vis.any() else np.zeros(1)
    shift, max_shift = float(np.median(moves)), float(moves.max())

    new = cal.with_geometry(H, dist, focal=focal)
    # agreement with the clicked points (they are noisy, but a large disagreement means a wrong lock)
    ref = calibration_points(spec)
    click_err = []
    for p in cal.points:
        if p["name"] in ref:
            q = new.board_to_image(np.array(ref[p["name"]]), size)
            click_err.append(float(np.hypot(q[0] - p["x"], q[1] - p["y"])))
    click_rms = float(np.sqrt(np.mean(np.square(click_err)))) if click_err else float("nan")

    n_in = int(inl.sum())
    res = RefineResult(new, False, "", edge_points=n_in, rms_px=rms, shift_px=shift, max_shift_px=max_shift,
                       click_rms_px=click_rms, dist=dist)
    if n_in < 60 or n_in < 0.35 * len(r):
        res.message = f"Nur {n_in} Kantenpunkte passen – Bild zu unscharf, zu dunkel oder Board verdeckt?"
    elif rms > 1.0:
        res.message = f"Kanten passen nicht genau genug ({rms:.2f} px)"
    elif max_shift_px is not None and max_shift > max_shift_px:
        res.message = f"Board müsste um {max_shift:.0f} px verschoben werden – bitte neu kalibrieren"
    elif click_rms == click_rms and click_rms > max_click_rms_px:
        res.message = (f"Ergebnis weicht {click_rms:.1f} px von den geklickten Punkten ab – "
                       "Punkte prüfen und neu setzen")
    elif abs(dist[0]) > 1.2 or abs(dist[1]) > 1.0:
        res.message = "Unplausible Linsenverzeichnung – Ergebnis verworfen"
    else:
        res.accepted = True
        res.message = (f"{n_in} Kantenpunkte, {rms:.2f} px"
                       + (f", Verzeichnung k1={dist[0]:+.3f}" if has_distortion(dist) else ""))
    if res.accepted:
        new.refine = {**res.summary()}
    return res


def calibrate_with_image(cal: CameraCalibration, image: np.ndarray | None,
                         spec: BoardSpec = DEFAULT_SPEC) -> tuple[CameraCalibration, RefineResult | None]:
    """Clicked calibration + automatic refinement (with a second pass after re-estimating the focal length)."""
    if image is None:
        return cal, None
    try:
        res = refine_calibration(cal, image, spec)
    except Exception as e:  # never break saving a calibration because of the refinement
        log.exception("autocal failed")
        return cal, RefineResult(cal, False, f"Auto-Feinjustierung fehlgeschlagen: {e}")
    if not res.accepted:
        return cal, res
    out = res.calibration
    # the focal length from the clicked (lens distorted) points is rough: re-estimate it from the refined,
    # undistorted homography and refine once more with it (the distortion is defined relative to it)
    from .geometry import pose_from_homography

    pose2 = pose_from_homography(out.H, out.image_size, principal=out.principal)
    if pose2.focal_estimated and abs(pose2.focal / out.pose.focal - 1.0) > 0.02:
        try:
            cand = out.with_geometry(out.H, out.dist, focal=pose2.focal)
            res2 = refine_calibration(cand, image, spec)
            if res2.accepted and res2.rms_px <= res.rms_px * 1.1:
                res, out = res2, res2.calibration
        except Exception:
            log.exception("autocal second pass failed")
    out.rms_px = cal.rms_px
    if res.click_rms_px == res.click_rms_px:
        out.warnings = [w for w in out.warnings if "Fehlerkontrolle" not in w and "passt schlecht" not in w]
    return out, res
