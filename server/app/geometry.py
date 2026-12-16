"""Projective geometry: board <-> image homographies, camera pose, lines and fusion.

Conventions
    H  : 3x3 homography board(mm, z=0) -> image(px)
    G  : inverse of H, image(px) -> board(mm)
    lines are homogeneous 3-vectors (a, b, c) with a*x + b*y + c = 0, normalised to a^2 + b^2 = 1
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

EPS = 1e-12


# --------------------------------------------------------------------------- basic helpers

def to_h(p) -> np.ndarray:
    return np.array([float(p[0]), float(p[1]), 1.0])


def from_h(v: np.ndarray) -> np.ndarray | None:
    if abs(v[2]) < EPS:
        return None
    return np.array([v[0] / v[2], v[1] / v[2]])


def apply_h(H: np.ndarray, pts) -> np.ndarray:
    """Apply a homography to an (N, 2) array (or a single point). Points at infinity become nan."""
    arr = np.asarray(pts, dtype=float)
    single = arr.ndim == 1
    arr = np.atleast_2d(arr)
    hom = np.hstack([arr, np.ones((len(arr), 1))]) @ H.T
    w = hom[:, 2:3]
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(np.abs(w) > EPS, hom[:, :2] / w, np.nan)
    return out[0] if single else out


def normalize_line(l: np.ndarray) -> np.ndarray:
    n = math.hypot(l[0], l[1])
    if n < EPS:
        raise ValueError("degenerate line")
    return l / n


def line_through(p, q) -> np.ndarray:
    return normalize_line(np.cross(to_h(p), to_h(q)))


def line_from_point_dir(p, d) -> np.ndarray:
    return line_through(p, (p[0] + d[0], p[1] + d[1]))


def transform_line_to_board(H: np.ndarray, l_img: np.ndarray) -> np.ndarray:
    """x_img = H x_board  =>  l_board = H^T l_img."""
    return normalize_line(H.T @ l_img)


def intersect(l1: np.ndarray, l2: np.ndarray) -> np.ndarray | None:
    return from_h(np.cross(l1, l2))


def angle_between_lines_deg(l1: np.ndarray, l2: np.ndarray) -> float:
    c = abs(l1[0] * l2[0] + l1[1] * l2[1])
    return math.degrees(math.acos(min(1.0, c)))


def point_line_distance(l: np.ndarray, p) -> float:
    return float(l[0] * p[0] + l[1] * p[1] + l[2])


# --------------------------------------------------------------------------- lens distortion
# Radial distortion in the OpenCV convention (k1, k2): for normalised undistorted coordinates
# x_n = (u - cx) / f the lens maps them to x_d = x_n * (1 + k1 r^2 + k2 r^4). Barrel distortion of
# typical wide angle OV5640 lenses has k1 < 0.

def intrinsics(focal: float, image_size: tuple[int, int], principal=(0.5, 0.5)) -> np.ndarray:
    """Pinhole camera matrix; `principal` is the optical centre as a fraction of the image size
    (not the image centre when the camera sends an off-centre crop of its sensor)."""
    w, h = image_size
    return np.array([[focal, 0.0, principal[0] * w], [0.0, focal, principal[1] * h], [0.0, 0.0, 1.0]])


def has_distortion(dist) -> bool:
    return dist is not None and any(abs(float(v)) > 1e-9 for v in dist)


def distort_points(pts, K: np.ndarray, dist) -> np.ndarray:
    """Undistorted pixel coordinates -> distorted (as seen by the real lens)."""
    arr = np.asarray(pts, dtype=np.float64)
    if not has_distortion(dist):
        return arr.copy()
    single = arr.ndim == 1
    a = np.atleast_2d(arr)
    fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]
    x = (a[:, 0] - cx) / fx
    y = (a[:, 1] - cy) / fy
    r2 = x * x + y * y
    k1, k2 = float(dist[0]), float(dist[1]) if len(dist) > 1 else 0.0
    s = 1.0 + k1 * r2 + k2 * r2 * r2
    out = np.column_stack([x * s * fx + cx, y * s * fy + cy])
    return out[0] if single else out


def undistort_points(pts, K: np.ndarray, dist, iterations: int = 12) -> np.ndarray:
    """Distorted pixel coordinates -> undistorted (pinhole) pixel coordinates (fixed point iteration)."""
    arr = np.asarray(pts, dtype=np.float64)
    if not has_distortion(dist):
        return arr.copy()
    single = arr.ndim == 1
    a = np.atleast_2d(arr)
    fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]
    xd = (a[:, 0] - cx) / fx
    yd = (a[:, 1] - cy) / fy
    k1, k2 = float(dist[0]), float(dist[1]) if len(dist) > 1 else 0.0
    x, y = xd.copy(), yd.copy()
    for _ in range(iterations):
        r2 = x * x + y * y
        s = 1.0 + k1 * r2 + k2 * r2 * r2
        s = np.where(np.abs(s) < 0.2, 0.2, s)
        x, y = xd / s, yd / s
    out = np.column_stack([x * fx + cx, y * fy + cy])
    return out[0] if single else out


# --------------------------------------------------------------------------- homography fit

@dataclass
class HomographyFit:
    H: np.ndarray
    rms_px: float
    max_px: float
    residuals_px: list[float]


def fit_homography(board_pts: np.ndarray, img_pts: np.ndarray) -> HomographyFit:
    import cv2

    board_pts = np.asarray(board_pts, dtype=np.float64).reshape(-1, 2)
    img_pts = np.asarray(img_pts, dtype=np.float64).reshape(-1, 2)
    if len(board_pts) < 4:
        raise ValueError("Mindestens 4 Kalibrierpunkte nötig")
    H, _ = cv2.findHomography(board_pts, img_pts, 0)
    if H is None or not np.all(np.isfinite(H)):
        raise ValueError("Homographie konnte nicht berechnet werden (Punkte auf einer Linie?)")
    H = H / H[2, 2]
    proj = apply_h(H, board_pts)
    res = np.linalg.norm(proj - img_pts, axis=1)
    return HomographyFit(H=H, rms_px=float(np.sqrt(np.mean(res ** 2))), max_px=float(res.max()),
                         residuals_px=[float(r) for r in res])


# --------------------------------------------------------------------------- camera pose

@dataclass
class CameraPose:
    """Pinhole camera recovered from a plane homography (square pixels, centred principal point)."""

    K: np.ndarray
    R: np.ndarray
    t: np.ndarray
    focal_estimated: bool

    @property
    def center(self) -> np.ndarray:
        return -self.R.T @ self.t

    @property
    def focal(self) -> float:
        return float(self.K[0, 0])

    def project(self, X) -> np.ndarray | None:
        Xc = self.R @ np.asarray(X, dtype=float) + self.t
        if Xc[2] <= 1e-6:
            return None
        x = self.K @ Xc
        return x[:2] / x[2]

    def depth(self, X) -> float:
        return float((self.R @ np.asarray(X, dtype=float) + self.t)[2])

    @property
    def nadir(self) -> np.ndarray:
        """Foot of the camera centre on the board plane (board mm)."""
        return self.center[:2].copy()

    @property
    def height(self) -> float:
        """Distance of the camera in front of the board surface (mm)."""
        return float(self.center[2])

    @property
    def mirrored(self) -> bool:
        return self.height < 0

    def to_dict(self) -> dict:
        return {"K": self.K.tolist(), "R": self.R.tolist(), "t": self.t.tolist(),
                "focal_estimated": bool(self.focal_estimated), "center": self.center.tolist()}

    @classmethod
    def from_dict(cls, d: dict) -> "CameraPose":
        return cls(np.array(d["K"]), np.array(d["R"]), np.array(d["t"]), bool(d.get("focal_estimated", True)))


def _pose_for_focal(H: np.ndarray, f: float, cx: float, cy: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    K = np.array([[f, 0, cx], [0, f, cy], [0, 0, 1.0]])
    M = np.linalg.inv(K) @ H
    n1, n2 = np.linalg.norm(M[:, 0]), np.linalg.norm(M[:, 1])
    lam = 2.0 / (n1 + n2)
    r1, r2, t = M[:, 0] * lam, M[:, 1] * lam, M[:, 2] * lam
    if t[2] < 0:  # the board must lie in front of the camera
        r1, r2, t = -r1, -r2, -t
    # cost: r1, r2 should be orthonormal
    cost = (np.dot(r1, r2) / (np.linalg.norm(r1) * np.linalg.norm(r2))) ** 2 + math.log(n1 / n2) ** 2
    R = np.column_stack([r1, r2, np.cross(r1, r2)])
    U, _, Vt = np.linalg.svd(R)
    R = U @ Vt
    if np.linalg.det(R) < 0:
        R = U @ np.diag([1, 1, -1]) @ Vt
    return K, R, t, cost


def pose_from_homography(H: np.ndarray, image_size: tuple[int, int], focal_hint: float | None = None,
                         principal=(0.5, 0.5)) -> CameraPose:
    """Recover K, R, t from a board->image homography.

    The focal length is the one unknown intrinsic; it is found by a 1D search that makes the
    first two rotation columns orthonormal. If the view is too frontal for that to be well
    conditioned, the hint (or a typical OV5640 value) is used instead. `principal` is the optical
    centre as a fraction of the image size (0.5, 0.5 unless the camera sends an off-centre crop).
    """
    w, h = image_size
    cx, cy = principal[0] * w, principal[1] * h
    # focal search range and default are relative to the size of the whole sensor field, not of a crop
    w = 2.0 * max(cx, w - cx)
    default_f = focal_hint or 0.85 * w

    fs = np.exp(np.linspace(math.log(0.25 * w), math.log(6.0 * w), 400))
    costs = np.array([_pose_for_focal(H, f, cx, cy)[3] for f in fs])
    i = int(np.argmin(costs))
    # golden-section refinement around the best grid value
    lo, hi = fs[max(i - 1, 0)], fs[min(i + 1, len(fs) - 1)]
    g = (math.sqrt(5) - 1) / 2
    a, b = hi - g * (hi - lo), lo + g * (hi - lo)
    for _ in range(40):
        if _pose_for_focal(H, a, cx, cy)[3] < _pose_for_focal(H, b, cx, cy)[3]:
            hi = b
        else:
            lo = a
        a, b = hi - g * (hi - lo), lo + g * (hi - lo)
    f_best = (lo + hi) / 2
    best_cost = _pose_for_focal(H, f_best, cx, cy)[3]

    # well conditioned = a clear minimum that is clearly better than the extremes of the range
    edge = min(costs[0], costs[-1])
    estimated = bool(best_cost < 1e-3 and edge > 10 * max(best_cost, 1e-9) and 0.3 * w < f_best < 5.5 * w)
    f = f_best if estimated else default_f
    K, R, t, _ = _pose_for_focal(H, f, cx, cy)
    return CameraPose(K=K, R=R, t=t, focal_estimated=estimated)


def z_direction_in_image(pose: CameraPose, H: np.ndarray, p_img, step_mm: float = 10.0) -> np.ndarray | None:
    """Unit image direction in which a point on the board moves when lifted out of the board (+z)."""
    G = np.linalg.inv(H)
    b = apply_h(G, p_img)
    if not np.all(np.isfinite(b)):
        return None
    p0 = pose.project([b[0], b[1], 0.0])
    p1 = pose.project([b[0], b[1], step_mm])
    if p0 is None or p1 is None:
        return None
    d = p1 - p0
    n = np.linalg.norm(d)
    return d / n if n > EPS else None


def board_region_polygon(pose: CameraPose, image_size: tuple[int, int], radius_mm: float = 185.0,
                         max_height_mm: float = 170.0, n: int = 72, dist=None) -> np.ndarray:
    """Image polygon (convex hull) that can contain any dart stuck in the board."""
    import cv2

    pts = []
    for z in np.linspace(0.0, max_height_mm, 5):
        for k in range(n):
            a = 2 * math.pi * k / n
            p = pose.project([radius_mm * math.cos(a), radius_mm * math.sin(a), z])
            if p is not None and np.all(np.isfinite(p)):
                pts.append(p)
    if len(pts) < 3:
        w, h = image_size
        return np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], dtype=np.int32)
    w, h = image_size
    arr = np.clip(np.array(pts), [-w, -h], [2 * w, 2 * h])
    if has_distortion(dist):
        arr = np.clip(distort_points(arr, pose.K, dist), [-w, -h], [2 * w, 2 * h])
    arr = arr.astype(np.float32)
    hull = cv2.convexHull(arr).reshape(-1, 2)
    return hull.astype(np.int32)


# --------------------------------------------------------------------------- fusion

@dataclass
class BoardObservation:
    """What one camera says about a dart, expressed on the board plane."""

    cam_id: str
    line: np.ndarray | None          # board line containing the impact point
    tip: np.ndarray | None           # board position of the detected tip
    view_dir: np.ndarray             # unit vector (board plane) from camera nadir towards the tip
    sigma_line: float = 1.5          # mm
    sigma_across: float = 2.0        # mm, tip error perpendicular to the viewing direction
    sigma_along: float = 8.0         # mm, tip error along the viewing direction (depth)


@dataclass
class FusionResult:
    point: np.ndarray
    uncertainty_mm: float
    used: list[str]
    rejected: list[str]
    method: str
    max_angle_deg: float


def _solve(obs: list[BoardObservation], use_lines: bool = True) -> tuple[np.ndarray, np.ndarray] | None:
    A = np.zeros((2, 2))
    b = np.zeros(2)
    for o in obs:
        if use_lines and o.line is not None:
            n = o.line[:2]
            w = 1.0 / o.sigma_line ** 2
            A += w * np.outer(n, n)
            b += -w * o.line[2] * n
        if o.tip is not None:
            u = o.view_dir
            v = np.array([-u[1], u[0]])
            info = np.outer(u, u) / o.sigma_along ** 2 + np.outer(v, v) / o.sigma_across ** 2
            A += info
            b += info @ o.tip
    if np.linalg.cond(A) > 1e10:
        return None
    p = np.linalg.solve(A, b)
    return p, np.linalg.inv(A)


def _normalized_residuals(o: BoardObservation, p: np.ndarray) -> float:
    r = 0.0
    if o.line is not None:
        r = max(r, abs(point_line_distance(o.line, p)) / o.sigma_line)
    if o.tip is not None:
        d = p - o.tip
        u = o.view_dir
        v = np.array([-u[1], u[0]])
        r = max(r, math.hypot(d @ u / o.sigma_along, d @ v / o.sigma_across))
    return r


def fuse(observations: list[BoardObservation], outlier_sigma: float = 6.0) -> FusionResult | None:
    """Weighted least squares over all camera lines and tips with simple outlier rejection."""
    obs = [o for o in observations if o.line is not None or o.tip is not None]
    rejected: list[str] = []
    while obs:
        sol = _solve(obs)
        if sol is None:
            sol = _solve(obs, use_lines=False)
            if sol is None:
                return None
        p, cov = sol
        res = [_normalized_residuals(o, p) for o in obs]
        worst = int(np.argmax(res))
        if res[worst] > outlier_sigma and len(obs) > 1:
            rejected.append(obs[worst].cam_id)
            obs.pop(worst)
            continue
        lines = [o.line for o in obs if o.line is not None]
        max_angle = 0.0
        for i in range(len(lines)):
            for j in range(i + 1, len(lines)):
                max_angle = max(max_angle, angle_between_lines_deg(lines[i], lines[j]))
        method = "triangulation" if max_angle >= 10 else ("single" if len(obs) == 1 else "tips")
        unc = float(math.sqrt(max(np.linalg.eigvalsh(cov).max(), 0.0)))
        return FusionResult(point=p, uncertainty_mm=unc, used=[o.cam_id for o in obs], rejected=rejected,
                            method=method, max_angle_deg=max_angle)
    return None
