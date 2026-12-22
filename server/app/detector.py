"""Image analysis: what changed between two still frames (match.py finds the dart in it)."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

import cv2
import numpy as np

from .calibration import CameraCalibration


@dataclass
class DetectionParams:
    blur_sigma: float = 1.0            # pre-blur before differencing
    min_diff: int = 22                 # minimum colour difference counted as change (for a well lit board)
    noise_factor: float = 6.0          # threshold = max(min_diff, noise_factor * median diff)
    min_dart_area: float = 0.00005     # fraction of image area
    max_dart_area: float = 0.03        # above this the change is a hand / person, not a dart
    motion_pixel_diff: int = 25        # low-res motion detection: per pixel threshold
    motion_fraction: float = 0.0015    # fraction of ROI pixels that must change to count as motion
    settle_ms: int = 450               # board must be still this long before analysing
    empty_fraction: float = 0.0015     # diff to empty board below this = board is empty
    normalize_light: bool = True       # compensate exposure / lighting changes before comparing images
    shadow_suppression: bool = True    # drop changes that lie on the board surface in all cameras (shadows)
    auto_tracking: bool = True         # follow small camera movements on the empty board (edge alignment)
    align_frames: bool = True          # undo the small camera / board movement of every hit before comparing
    edge_tolerance: float = 0.5        # px an edge may still be off after that without counting as a change

    @classmethod
    def from_dict(cls, d: dict | None) -> "DetectionParams":
        if not d:
            return cls()
        out = cls()
        for k, v in d.items():
            if k in cls.__dataclass_fields__:
                cur = getattr(out, k)
                if isinstance(cur, bool):
                    v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
                setattr(out, k, type(cur)(v))
        return out

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ChangeMask:
    mask: np.ndarray            # uint8 0/255
    fraction: float             # changed pixels / ROI pixels
    threshold: float
    gain: np.ndarray | None = None   # light correction that was applied to the 'before' image


@dataclass
class DartObservation:
    cam_id: str
    tip: tuple[float, float]              # image px
    direction: tuple[float, float]        # unit vector from tip towards the flight
    line: tuple[float, float, float]      # homogeneous image line of the dart axis
    length_px: float
    width_px: float
    area_px: int
    tip_side_method: str                  # how the tip end was found
    quality: float                        # 0..1
    notes: list[str] = field(default_factory=list)
    undistorted: bool = False             # tip/line are in lens-corrected (pinhole) pixel coordinates

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tip"] = [round(v, 2) for v in self.tip]
        d["direction"] = [round(v, 4) for v in self.direction]
        d["line"] = [float(v) for v in self.line]
        return d


# --------------------------------------------------------------------------- helpers

def prepare(img: np.ndarray, sigma: float) -> np.ndarray:
    """Blurred float32 copy; colour images keep their channels (colour changes matter)."""
    f = img.astype(np.float32)
    if sigma > 0:
        f = cv2.GaussianBlur(f, (0, 0), sigma)
    return f


def _ch_max(img: np.ndarray) -> np.ndarray:
    """Per-pixel maximum over the colour channels (much faster than numpy's max(axis=2))."""
    if img.ndim == 2:
        return img
    c = cv2.split(img)
    out = c[0]
    for x in c[1:]:
        out = cv2.max(out, x)
    return out


def _ch_min(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return img
    c = cv2.split(img)
    out = c[0]
    for x in c[1:]:
        out = cv2.min(out, x)
    return out


def average_frames(frames: list[np.ndarray]) -> np.ndarray:
    if len(frames) == 1:
        return frames[0]
    acc = np.zeros_like(frames[0], dtype=np.float32)
    for f in frames:
        acc += f
    return np.clip(acc / len(frames), 0, 255).astype(np.uint8)


def light_gain(before: np.ndarray, after: np.ndarray, roi: np.ndarray | None = None,
               scale: int = 8) -> np.ndarray | None:
    """Smooth per-channel gain field g with after ~= g * before (exposure, white balance, lighting gradient).

    A quadratic surface in log space is fitted robustly on a downscaled image, so small objects (darts)
    are outliers and do not bend it. Returns a float32 image of the input size, or None if nothing to do.
    """
    h, w = before.shape[:2]
    sw, sh = max(8, w // scale), max(8, h // scale)
    b = cv2.resize(before, (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)
    a = cv2.resize(after, (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)
    if b.ndim == 2:
        b, a = b[..., None], a[..., None]
    valid = (b.min(axis=2) > 20) & (b.max(axis=2) < 245) & (a.max(axis=2) < 250)
    if roi is not None:
        valid &= cv2.resize(roi, (sw, sh), interpolation=cv2.INTER_NEAREST) > 0
    if np.count_nonzero(valid) < 60:
        return None
    ys, xs = np.nonzero(valid)
    u, v = xs / sw - 0.5, ys / sh - 0.5
    X = np.column_stack([np.ones_like(u), u, v, u * u, u * v, v * v])
    lr = np.log((a[ys, xs] + 4.0) / (b[ys, xs] + 4.0))          # (N, C)
    weight = np.ones(len(u))
    coef = np.zeros((X.shape[1], lr.shape[1]))
    for _ in range(4):
        Xw = X * weight[:, None]
        coef = np.linalg.lstsq(Xw.T @ X + 1e-6 * np.eye(X.shape[1]), Xw.T @ lr, rcond=None)[0]
        res = np.abs(lr - X @ coef).max(axis=1)
        c = max(3.0 * float(np.median(res)), 0.02)
        weight = np.clip(1.0 - (res / c) ** 2, 0.0, 1.0) ** 2     # Tukey: darts get weight 0
    if np.abs(coef).max() < 0.004:
        return None
    U, V = np.meshgrid(np.linspace(-0.5, 0.5, sw, dtype=np.float32), np.linspace(-0.5, 0.5, sh, dtype=np.float32))
    basis = np.stack([np.ones_like(U), U, V, U * U, U * V, V * V], -1)
    g_small = np.exp(basis @ coef.astype(np.float32)).astype(np.float32)
    g = cv2.resize(g_small, (w, h), interpolation=cv2.INTER_LINEAR)
    if g.ndim == 2 and before.ndim == 3:
        g = g[..., None]
    return g


def exposure_scale(gray: np.ndarray, roi: np.ndarray | None = None) -> float:
    """1 for a well lit board (bright segments around 200), less for a dim picture."""
    vals = gray[::3, ::3] if roi is None else gray[::3, ::3][roi[::3, ::3] > 0]
    if vals.size == 0:
        return 1.0
    return min(max(float(np.percentile(vals, 95)) / 200.0, 0.3), 1.0)


def _edge_strength(img: np.ndarray) -> np.ndarray:
    """Brightness change per pixel around each pixel: what a movement by one pixel would look like."""
    g = _ch_max(img)
    mag = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0, scale=1 / 8), cv2.Sobel(g, cv2.CV_32F, 0, 1, scale=1 / 8))
    return cv2.dilate(mag, np.ones((3, 3), np.uint8))


def change_mask(before: np.ndarray, after: np.ndarray, roi: np.ndarray | None,
                params: DetectionParams) -> ChangeMask:
    a = prepare(before, params.blur_sigma)
    b = prepare(after, params.blur_sigma)
    g = light_gain(before, after, roi) if params.normalize_light else None
    if g is not None:
        a = a * g
    diff = _ch_max(cv2.absdiff(a, b))
    roi_bool = roi > 0 if roi is not None else np.ones(diff.shape, bool)
    vals = diff[roi_bool]
    if vals.size == 0:
        return ChangeMask(np.zeros(diff.shape, np.uint8), 0.0, float(params.min_diff))
    noise = float(np.median(vals))
    # contrast shrinks with the light: a fixed threshold would lose darts in a dim picture
    thr = max(float(params.min_diff) * exposure_scale(_ch_max(a), roi), params.noise_factor * noise)
    limit = np.float32(thr)
    if params.edge_tolerance > 0:
        limit = thr + params.edge_tolerance * _edge_strength(a)
    mask = ((diff > limit) & roi_bool).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    frac = float(np.count_nonzero(mask)) / float(max(np.count_nonzero(roi_bool), 1))
    return ChangeMask(mask, frac, thr, g)


def motion_score(prev_small: np.ndarray, cur_small: np.ndarray, roi_small: np.ndarray | None,
                 pixel_diff: int) -> float:
    """Fraction of ROI pixels that changed between two downscaled grey frames."""
    if roi_small is not None and np.count_nonzero(roi_small) > 16:
        # ignore a global brightness change (auto exposure, dimmed light): it is not motion
        sel = roi_small > 0
        mp, mc = float(prev_small[sel].mean()), float(cur_small[sel].mean())
        if mp > 5 and abs(mc / mp - 1.0) > 0.01:
            prev_small = np.clip(prev_small.astype(np.float32) * (mc / mp), 0, 255).astype(np.uint8)
    d = cv2.absdiff(prev_small, cur_small)
    m = d > pixel_diff * exposure_scale(prev_small, roi_small)
    if roi_small is not None:
        m &= roi_small > 0
        denom = max(int(np.count_nonzero(roi_small)), 1)
    else:
        denom = m.size
    return float(np.count_nonzero(m)) / denom


# --------------------------------------------------------------------------- shadows (multi camera)

@dataclass
class ShadowView:
    """What one camera saw change, prepared for the cross-camera shadow test."""

    cid: str
    calib: CameraCalibration
    size: tuple[int, int]
    changed: np.ndarray        # bool, baseline -> now (incl. shadows)
    ratio: np.ndarray          # float32, mean brightness ratio now / baseline (light corrected)
    shadowlike: np.ndarray     # bool: darker, colour kept


def shadow_view(cid: str, calib: CameraCalibration, before: np.ndarray, after: np.ndarray,
                cm: ChangeMask, roi: np.ndarray | None = None, normalize: bool = True) -> ShadowView:
    b = before.astype(np.float32)
    if normalize:
        g = cm.gain if cm.gain is not None else light_gain(before, after, roi)
        if g is not None:
            b = b * g
    a = after.astype(np.float32)
    r = cv2.divide(a + 4.0, b + 4.0)
    if r.ndim == 3:
        rmean = cv2.transform(r, np.full((1, r.shape[2]), 1.0 / r.shape[2], np.float32))
        spread = _ch_max(r) - _ch_min(r)
        bright = _ch_max(b)
    else:
        rmean, spread, bright = r, np.zeros_like(r), b
    changed = cm.mask > 0
    shadowlike = changed & (rmean > 0.2) & (rmean < 0.93) & (spread < 0.25 * np.maximum(rmean, 0.3) + 0.06) \
        & (bright > 35)
    return ShadowView(cid, calib, (after.shape[1], after.shape[0]), changed, rmean.astype(np.float32), shadowlike)


def planar_shadow_pixels(view: ShadowView, others: list[ShadowView], tol_px: int = 3,
                         ratio_tol: float = 0.15) -> np.ndarray:
    """Pixels of `view` that are shadows: darker with unchanged colour, and on the board surface.

    A point on the board plane maps between cameras through the board (homographies), and a shadow there
    darkens the board the same way in every camera. A dart sticks out of the board, so its pixels map to
    unrelated places in the other camera (parallax), where the change is different or absent.
    """
    out = np.zeros(view.changed.shape, bool)
    ys, xs = np.nonzero(view.shadowlike)
    if len(xs) == 0 or not others:
        return out
    pts = np.column_stack([xs, ys]).astype(np.float64)
    board = view.calib.image_to_board(pts, view.size)
    good = np.all(np.isfinite(board), axis=1) & (np.hypot(board[:, 0], board[:, 1]) < 240)
    r_a = view.ratio[ys, xs]
    hit = np.zeros(len(xs), bool)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * tol_px + 1, 2 * tol_px + 1))
    for o in others:
        H = o.calib.scaled_H(o.size)
        hom = np.column_stack([board, np.ones(len(board))]) @ H.T
        q = o.calib.board_to_image(board, o.size)
        w, h = o.size
        ok = good & (hom[:, 2] > 0) & np.all(np.isfinite(q), axis=1)
        ok &= (q[:, 0] >= 0) & (q[:, 0] <= w - 1) & (q[:, 1] >= 0) & (q[:, 1] <= h - 1)
        if not ok.any():
            continue
        qi = np.round(q[ok]).astype(int)
        sl = cv2.dilate(o.shadowlike.astype(np.uint8), kernel) > 0
        # darkest and brightest ratio within the tolerance window (calibration error, soft shadow edges)
        r_src = np.where(o.shadowlike, o.ratio, 1.0).astype(np.float32)
        r_lo = cv2.erode(r_src, kernel)[qi[:, 1], qi[:, 0]]
        r_hi = cv2.dilate(np.where(o.shadowlike, o.ratio, 0.0).astype(np.float32), kernel)[qi[:, 1], qi[:, 0]]
        ra = r_a[ok]
        same = sl[qi[:, 1], qi[:, 0]] & (ra > r_lo - ratio_tol) & (ra < r_hi + ratio_tol)
        idx = np.nonzero(ok)[0]
        hit[idx[same]] = True
    out[ys[hit], xs[hit]] = True
    return out


def remove_pixels(cm: ChangeMask, drop: np.ndarray) -> ChangeMask:
    if not drop.any():
        return cm
    mask = cm.mask.copy()
    # components that are mostly shadow go completely (their soft, not quite shadow-like rims too)
    n0, lab0, st0, _ = cv2.connectedComponentsWithStats(mask, 8)
    if n0 > 1:
        dropped = np.bincount(lab0[drop], minlength=n0)
        mostly = dropped / np.maximum(st0[:, cv2.CC_STAT_AREA], 1) > 0.4
        mostly[0] = False
        mask[mostly[lab0]] = 0
    mask[drop] = 0
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    if n > 1:                                   # drop the crumbs, keep thin structures (the steel point)
        keep = stats[:, cv2.CC_STAT_AREA] >= 6
        keep[0] = False
        mask = keep[labels].astype(np.uint8) * 255
    total = max(int(np.count_nonzero(cm.mask)), 1)
    return ChangeMask(mask, cm.fraction * np.count_nonzero(mask) / total, cm.threshold)


def classify_change(cm: ChangeMask, image_shape, params: DetectionParams) -> str:
    """'none' (noise only), 'small' (up to dart size) or 'large' (person, lighting change, ...)."""
    h, w = image_shape[:2]
    n_px = int(np.count_nonzero(cm.mask))
    if n_px < max(12, params.min_dart_area * w * h * 0.5):
        return "none"
    if n_px > params.max_dart_area * w * h:
        return "large"
    return "small"


def split_new_and_removed(cm_baseline: ChangeMask, cm_empty: ChangeMask) -> tuple[ChangeMask, ChangeMask]:
    """Separate what appeared from what disappeared since the baseline.

    cm_baseline: baseline -> current, cm_empty: empty board -> current.
    Pixels that changed since the baseline *and* differ from the empty board show something new
    (a new dart). Pixels that changed but now look like the empty board again had something removed.
    """
    changed = cm_baseline.mask > 0
    differs_from_empty = cm_empty.mask > 0
    # 'removed' areas are big (a whole dart); clean them first and give every other changed pixel to 'new'.
    # Cleaning 'new' itself with an opening would erode the thin steel point and bias the tip.
    removed = (changed & ~differs_from_empty).astype(np.uint8) * 255
    removed = cv2.morphologyEx(removed, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    new = (changed & (removed == 0)).astype(np.uint8) * 255
    n, labels, stats, _ = cv2.connectedComponentsWithStats(new, 8)
    if n > 1:
        keep = stats[:, cv2.CC_STAT_AREA] >= 4
        keep[0] = False
        new = keep[labels].astype(np.uint8) * 255
    total = max(int(np.count_nonzero(changed)), 1)
    return (ChangeMask(new, cm_baseline.fraction * np.count_nonzero(new) / total, cm_baseline.threshold),
            ChangeMask(removed, cm_baseline.fraction * np.count_nonzero(removed) / total, cm_baseline.threshold))


def annotate(img: np.ndarray, cm: ChangeMask | None, obs: DartObservation | None,
             calib: CameraCalibration | None, label: str = "") -> np.ndarray:
    """Debug image: changed pixels in magenta, fitted axis in yellow, tip as a cyan cross."""
    out = img.copy()
    if cm is not None:
        tint = out.copy()
        tint[cm.mask > 0] = (255, 0, 255)
        out = cv2.addWeighted(out, 0.6, tint, 0.4, 0)
    size = (img.shape[1], img.shape[0])
    if calib is not None:
        for r in (6.35, 15.9, 99, 107, 162, 170):
            a = np.linspace(0, 2 * math.pi, 145)
            board = np.column_stack([r * np.cos(a), r * np.sin(a)])
            pts = calib.board_to_image(board, size)
            ok = np.all(np.isfinite(pts), axis=1) & (np.abs(pts) < 4 * max(size)).all(axis=1)
            # also drop points behind the camera (homography sign flip)
            hom = np.column_stack([board, np.ones(len(board))]) @ calib.scaled_H(size).T
            ok &= hom[:, 2] > 0
            pts = pts[ok]
            if len(pts) > 2:
                cv2.polylines(out, [np.round(pts).astype(np.int32)], False, (0, 200, 0), 1, cv2.LINE_AA)
    if obs is not None:
        tip = np.array(obs.tip)
        dd = np.array(obs.direction)
        line_pts = np.array([tip + dd * obs.length_px * k / 8 for k in range(9)])
        if obs.undistorted and calib is not None:
            line_pts = calib.distort_px(line_pts, size)
            tip = line_pts[0]
        cv2.polylines(out, [np.round(line_pts).astype(np.int32)], False, (0, 255, 255), 1, cv2.LINE_AA)
        x, y = np.round(tip).astype(int)
        cv2.drawMarker(out, (int(x), int(y)), (255, 255, 0), cv2.MARKER_CROSS, 18, 2)
    if label:
        cv2.putText(out, label, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(out, label, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
    return out
