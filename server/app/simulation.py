"""Synthetic camera renderer: a dartboard on the wall, seen by virtual cameras, with 3D darts.

Used by the unit tests (ground truth for the whole detection pipeline) and by tools/fakecam.py
(develop and demo the system without any hardware).
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

import cv2
import numpy as np

from .board import DEFAULT_SPEC, SEGMENT_ORDER, BoardSpec, boundary_angle, calibration_points
from .geometry import CameraPose, distort_points, has_distortion, undistort_points

TEX_SCALE = 3.0          # texture pixels per mm
TEX_HALF_MM = 240.0      # texture covers +-240 mm


# --------------------------------------------------------------------------- board texture

def _board_texture(spec: BoardSpec = DEFAULT_SPEC) -> np.ndarray:
    size = int(2 * TEX_HALF_MM * TEX_SCALE)
    img = np.full((size, size, 3), (25, 25, 25), np.uint8)
    c = size / 2

    SH = 4                                  # sub-pixel bits for the OpenCV drawing functions

    def to_px(x, y):
        return int(round(c + x * TEX_SCALE)), int(round(c - y * TEX_SCALE))

    def to_fx(x, y):
        return int(round((c + x * TEX_SCALE) * 16)), int(round((c - y * TEX_SCALE) * 16))

    black, cream = (30, 30, 30), (190, 225, 235)
    red, green = (40, 40, 200), (60, 150, 40)
    rings = [
        (spec.double_outer, spec.double_inner, "double"),
        (spec.double_inner, spec.triple_outer, "single"),
        (spec.triple_outer, spec.triple_inner, "triple"),
        (spec.triple_inner, spec.bull_outer, "single"),
    ]
    for i in range(20):
        a1 = boundary_angle(i)              # clockwise wire after segment i
        a0 = a1 + 18.0                      # wire before segment i
        dark = i % 2 == 0                   # 20 is black
        for r_out, r_in, kind in rings:
            if kind == "single":
                col = black if dark else cream
            else:
                col = red if dark else green
            pts = []
            for a in np.linspace(a0, a1, 24):
                pts.append(to_fx(r_out * math.cos(math.radians(a)), r_out * math.sin(math.radians(a))))
            for a in np.linspace(a1, a0, 24):
                pts.append(to_fx(r_in * math.cos(math.radians(a)), r_in * math.sin(math.radians(a))))
            cv2.fillPoly(img, [np.array(pts, np.int32)], col, lineType=cv2.LINE_AA, shift=SH)
    cv2.circle(img, to_fx(0, 0), int(round(spec.bull_outer * TEX_SCALE * 16)), green, -1, cv2.LINE_AA, SH)
    cv2.circle(img, to_fx(0, 0), int(round(spec.bull_inner * TEX_SCALE * 16)), red, -1, cv2.LINE_AA, SH)

    wire = (175, 175, 175)
    for r in (spec.double_outer, spec.double_inner, spec.triple_outer, spec.triple_inner,
              spec.bull_outer, spec.bull_inner):
        cv2.circle(img, to_fx(0, 0), int(round(r * TEX_SCALE * 16)), wire, 2, cv2.LINE_AA, SH)
    for i in range(20):
        a = math.radians(boundary_angle(i))
        p0 = to_fx(spec.bull_outer * math.cos(a), spec.bull_outer * math.sin(a))
        p1 = to_fx(spec.double_outer * math.cos(a), spec.double_outer * math.sin(a))
        cv2.line(img, p0, p1, wire, 2, cv2.LINE_AA, SH)
    for i, n in enumerate(SEGMENT_ORDER):
        a = math.radians(90 - 18 * i)
        x, y = to_px(197 * math.cos(a), 197 * math.sin(a))
        txt = str(n)
        (tw, th), _ = cv2.getTextSize(txt, cv2.FONT_HERSHEY_SIMPLEX, 1.6, 3)
        cv2.putText(img, txt, (x - tw // 2, y + th // 2), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (235, 235, 235), 3, cv2.LINE_AA)
    # a little texture so the board is not perfectly flat in colour (like real sisal)
    rng = np.random.default_rng(7)
    noise = rng.normal(0, 6, img.shape[:2]).astype(np.float32)
    noise = cv2.GaussianBlur(noise, (0, 0), 1.2)
    return np.clip(img.astype(np.float32) + noise[..., None], 0, 255).astype(np.uint8)


_TEXTURE_CACHE: dict[BoardSpec, np.ndarray] = {}


def board_texture(spec: BoardSpec = DEFAULT_SPEC) -> np.ndarray:
    if spec not in _TEXTURE_CACHE:
        _TEXTURE_CACHE[spec] = _board_texture(spec)
    return _TEXTURE_CACHE[spec]


def mm_from_texture() -> np.ndarray:
    """Homography texture px -> board mm."""
    c = TEX_HALF_MM * TEX_SCALE
    return np.array([[1 / TEX_SCALE, 0, -c / TEX_SCALE], [0, -1 / TEX_SCALE, c / TEX_SCALE], [0, 0, 1]])


# --------------------------------------------------------------------------- cameras

def look_at_pose(position, target=(0.0, 0.0, 0.0), image_size=(1280, 720), hfov_deg=68.0,
                 up=(0.0, 0.0, 1.0)) -> CameraPose:
    w, h = image_size
    f = (w / 2) / math.tan(math.radians(hfov_deg / 2))
    K = np.array([[f, 0, w / 2], [0, f, h / 2], [0, 0, 1.0]])
    C = np.asarray(position, float)
    fwd = np.asarray(target, float) - C
    fwd /= np.linalg.norm(fwd)
    right = np.cross(fwd, np.asarray(up, float))
    right /= np.linalg.norm(right)
    down = np.cross(fwd, right)
    R = np.vstack([right, down, fwd])
    return CameraPose(K=K, R=R, t=-R @ C, focal_estimated=False)


def ring_camera(clock_angle_deg: float, radius_mm: float = 320.0, height_mm: float = 70.0,
                image_size=(1280, 720), hfov_deg=68.0, target_z: float = 20.0) -> CameraPose:
    """A camera mounted on a ring around the board, at polar angle `clock_angle_deg` (0 = right, -90 = bottom)."""
    a = math.radians(clock_angle_deg)
    pos = (radius_mm * math.cos(a), radius_mm * math.sin(a), height_mm)
    return look_at_pose(pos, (0.0, 0.0, target_z), image_size, hfov_deg)


def homography_of(pose: CameraPose) -> np.ndarray:
    """board mm (z=0) -> image px."""
    H = pose.K @ np.column_stack([pose.R[:, 0], pose.R[:, 1], pose.t])
    return H / H[2, 2]


# --------------------------------------------------------------------------- darts

@dataclass
class SimDart:
    x: float
    y: float
    tilt_deg: float = 8.0          # angle between dart axis and board normal
    tilt_dir_deg: float = 90.0     # direction (in board plane) the flight leans towards
    spin_deg: float = 0.0          # rotation of the flights around the axis
    flight_color: tuple[int, int, int] = (40, 40, 210)
    dark: bool = False             # black barrel and shaft

    @property
    def axis(self) -> np.ndarray:
        t, d = math.radians(self.tilt_deg), math.radians(self.tilt_dir_deg)
        return np.array([math.sin(t) * math.cos(d), math.sin(t) * math.sin(d), math.cos(t)])

    @classmethod
    def random(cls, x: float, y: float, rng: random.Random | None = None) -> "SimDart":
        rng = rng or random.Random()
        colors = [(40, 40, 210), (200, 90, 30), (40, 170, 40), (30, 200, 220), (180, 40, 160)]
        return cls(x, y, tilt_deg=rng.uniform(2, 18), tilt_dir_deg=rng.uniform(0, 360),
                   spin_deg=rng.uniform(0, 90), flight_color=rng.choice(colors))


# (start mm, end mm, radius mm, BGR colour) along the axis, measured from the tip
_DART_PARTS = [
    (0.0, 26.0, 1.1, (165, 165, 170)),     # steel point
    (26.0, 72.0, 3.6, (95, 95, 100)),      # tungsten barrel
    (72.0, 104.0, 2.0, (25, 25, 25)),      # shaft
]
_FLIGHT = [(98.0, 2.5), (118.0, 16.0), (138.0, 16.0), (138.0, 2.0)]  # (axis pos, half width)


def _perp_basis(axis: np.ndarray, spin_deg: float) -> tuple[np.ndarray, np.ndarray]:
    ref = np.array([1.0, 0, 0]) if abs(axis[0]) < 0.9 else np.array([0, 1.0, 0])
    e1 = np.cross(axis, ref)
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(axis, e1)
    s = math.radians(spin_deg)
    return math.cos(s) * e1 + math.sin(s) * e2, -math.sin(s) * e1 + math.cos(s) * e2


def _draw_dart(img: np.ndarray, pose: CameraPose, dart: SimDart, ss: int) -> None:
    P0 = np.array([dart.x, dart.y, 0.0])
    ax = dart.axis
    e1, e2 = _perp_basis(ax, dart.spin_deg)
    f = pose.focal

    def proj(X):
        p = pose.project(X)
        return None if p is None else p * ss + (ss - 1) / 2

    # flights first when they are further away than the barrel (painter's algorithm, roughly)
    polys = []
    for e in (e1, e2):
        quad = []
        for s, hw in _FLIGHT:
            quad.append(P0 + ax * s + e * hw)
        for s, hw in reversed(_FLIGHT):
            quad.append(P0 + ax * s - e * hw)
        pts = [proj(q) for q in quad]
        if all(p is not None for p in pts):
            polys.append((np.mean([pose.depth(q) for q in quad]), np.array(pts), dart.flight_color))
    parts = []
    for s0, s1, r, col in _DART_PARTS:
        A, B = P0 + ax * s0, P0 + ax * s1
        pa, pb = proj(A), proj(B)
        if pa is None or pb is None:
            continue
        ra = max(f * r / pose.depth(A), 0.4) * ss
        rb = max(f * r / pose.depth(B), 0.4) * ss
        d = pb - pa
        n = np.linalg.norm(d)
        if n < 1e-6:
            continue
        nrm = np.array([-d[1], d[0]]) / n
        quad = np.array([pa + nrm * ra, pb + nrm * rb, pb - nrm * rb, pa - nrm * ra])
        if dart.dark:
            col = tuple(int(v * 0.4) for v in col) if s0 > 0 else col
        parts.append(((pose.depth(A) + pose.depth(B)) / 2, quad, col, (pa, ra), (pb, rb)))
    items = [(d, "poly", q, c) for d, q, c in polys] + [(d, "part", (q, ea, eb), c) for d, q, c, ea, eb in parts]
    items.sort(key=lambda it: -it[0])
    for _, kind, geom, col in items:
        if kind == "poly":
            cv2.fillPoly(img, [np.round(geom).astype(np.int32)], col, cv2.LINE_AA)
        else:
            quad, (pa, ra), (pb, rb) = geom
            cv2.fillPoly(img, [np.round(quad).astype(np.int32)], col, cv2.LINE_AA)
            cv2.circle(img, tuple(np.round(pb).astype(int)), int(round(rb)), col, -1, cv2.LINE_AA)


def _draw_hand(img: np.ndarray, pose: CameraPose, center_xy, ss: int) -> None:
    """A crude hand/arm in front of the board (used to simulate pulling darts)."""
    cx, cy = center_xy
    skin = (120, 150, 200)
    # fist / palm as a few spheres, forearm as a fat cylinder towards the player
    blobs = [((cx, cy, 50.0), 45.0), ((cx + 25, cy + 30, 45.0), 30.0), ((cx - 20, cy - 40, 80.0), 40.0)]
    arm_pts = [(cx - 20 + k * 10, cy - 60 - k * 70, 90.0 + k * 45) for k in range(8)]
    blobs += [(p, 38.0) for p in arm_pts]
    blobs.sort(key=lambda b: -pose.depth(b[0]))
    for X, r in blobs:
        p = pose.project(X)
        if p is None:
            continue
        rad = pose.focal * r / pose.depth(X) * ss
        cv2.circle(img, tuple(np.round(p * ss + (ss - 1) / 2).astype(int)), int(round(rad)), skin, -1, cv2.LINE_AA)


# --------------------------------------------------------------------------- rendering

_ROOM_CACHE: dict[tuple, tuple[np.ndarray | None, np.ndarray | None]] = {}


def _room_layer(pose: CameraPose, w: int, h: int, ss: int):
    key = (pose.R.tobytes(), pose.t.tobytes(), pose.K.tobytes(), w, h, ss)
    if key not in _ROOM_CACHE:
        Kinv = np.linalg.inv(pose.K)
        rays_z = (pose.R.T @ Kinv)[2]
        us = (np.arange(w * ss, dtype=np.float32) - (ss - 1) / 2) / ss
        vs = (np.arange(h * ss, dtype=np.float32) - (ss - 1) / 2) / ss
        dz = rays_z[0] * us[None, :] + rays_z[1] * vs[:, None] + rays_z[2]
        room = dz >= -1e-4
        if room.any():
            grad = (np.linspace(150, 110, h * ss)[:, None] * np.ones((1, w * ss))).astype(np.uint8)
            _ROOM_CACHE[key] = (room, np.stack([grad, grad + 5, grad + 10], -1))
        else:
            _ROOM_CACHE[key] = (None, None)
        if len(_ROOM_CACHE) > 16:
            _ROOM_CACHE.pop(next(iter(_ROOM_CACHE)))
    return _ROOM_CACHE[key]


@dataclass
class Scene:
    darts: list[SimDart] = field(default_factory=list)
    hand_at: tuple[float, float] | None = None
    brightness: float = 1.0
    light: tuple[float, float, float] | None = None   # point light (board mm): darts cast shadows on the board
    shadow_strength: float = 0.45                      # how much light a shadow takes away (0..1)
    gradient: float = 0.0                              # left/right illumination slope (fraction over the image)


def _shadow_layer(scene: Scene, spec: BoardSpec) -> np.ndarray | None:
    """Shadow mask (float 0..1) in board texture coordinates, cast by the darts from the point light."""
    if scene.light is None or not scene.darts:
        return None
    L = np.asarray(scene.light, float)
    size = int(2 * TEX_HALF_MM * TEX_SCALE)
    mask = np.zeros((size, size), np.float32)
    c = size / 2

    def tex(P):
        # project the 3D point from the light onto the board plane z = 0
        k = L[2] / max(L[2] - P[2], 1e-3)
        S = L + (P - L) * k
        return c + S[0] * TEX_SCALE, c - S[1] * TEX_SCALE

    for d in scene.darts:
        P0 = np.array([d.x, d.y, 0.0])
        ax = d.axis
        for s0, s1, r, _ in _DART_PARTS:
            a, b = tex(P0 + ax * s0), tex(P0 + ax * s1)
            cv2.line(mask, (int(round(a[0])), int(round(a[1]))), (int(round(b[0])), int(round(b[1]))), 1.0,
                     max(1, int(round(2 * r * TEX_SCALE))), cv2.LINE_AA)
        e1, e2 = _perp_basis(ax, d.spin_deg)
        for e in (e1, e2):
            quad = [P0 + ax * s + e * hw for s, hw in _FLIGHT] + [P0 + ax * s - e * hw for s, hw in reversed(_FLIGHT)]
            pts = np.array([tex(q) for q in quad], np.float32)
            cv2.fillPoly(mask, [np.round(pts).astype(np.int32)], 1.0, cv2.LINE_AA)
    return cv2.GaussianBlur(mask, (0, 0), 2.5 * TEX_SCALE / 3.0)


_DIST_MAP_CACHE: dict[tuple, tuple[np.ndarray, np.ndarray]] = {}


def _distortion_maps(K: np.ndarray, dist, size: tuple[int, int], margin: tuple[float, float]):
    key = (K.tobytes(), tuple(float(v) for v in dist), size, margin)
    if key not in _DIST_MAP_CACHE:
        w, h = size
        xs, ys = np.meshgrid(np.arange(w, dtype=np.float64), np.arange(h, dtype=np.float64))
        und = undistort_points(np.column_stack([xs.ravel(), ys.ravel()]), K, dist)
        mx = (und[:, 0] + margin[0]).reshape(h, w).astype(np.float32)
        my = (und[:, 1] + margin[1]).reshape(h, w).astype(np.float32)
        _DIST_MAP_CACHE[key] = (mx, my)
        if len(_DIST_MAP_CACHE) > 8:
            _DIST_MAP_CACHE.pop(next(iter(_DIST_MAP_CACHE)))
    return _DIST_MAP_CACHE[key]


def render(pose: CameraPose, scene: Scene, image_size=(1280, 720), spec: BoardSpec = DEFAULT_SPEC,
           noise_sigma: float = 2.0, rng: np.random.Generator | None = None, supersample: int = 2,
           dist=None, blur_sigma: float = 0.0, jpeg_quality: int | None = None) -> np.ndarray:
    """Render what the camera sees.

    dist: radial lens distortion (k1, k2) of the virtual lens, blur_sigma: defocus in px,
    jpeg_quality: run the frame through JPEG like the ESP32 stream does.
    """
    if has_distortion(dist):
        # render an undistorted, larger canvas and resample it through the lens model
        w, h = image_size
        corners = np.array([[0, 0], [w - 1, 0], [0, h - 1], [w - 1, h - 1], [w / 2, 0], [0, h / 2]], float)
        und = undistort_points(corners, pose.K, dist)
        mx = int(math.ceil(max(0.0, -und[:, 0].min(), und[:, 0].max() - (w - 1)))) + 4
        my = int(math.ceil(max(0.0, -und[:, 1].min(), und[:, 1].max() - (h - 1)))) + 4
        K2 = pose.K.copy()
        K2[0, 2] += mx
        K2[1, 2] += my
        big_pose = CameraPose(K=K2, R=pose.R, t=pose.t, focal_estimated=pose.focal_estimated)
        canvas = _render_pinhole(big_pose, scene, (w + 2 * mx, h + 2 * my), spec, supersample)
        mapx, mapy = _distortion_maps(pose.K, dist, (w, h), (float(mx), float(my)))
        img = cv2.remap(canvas, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
    else:
        img = _render_pinhole(pose, scene, image_size, spec, supersample).astype(np.float32)

    if scene.gradient:
        ramp = np.linspace(1.0 - scene.gradient / 2, 1.0 + scene.gradient / 2, img.shape[1], dtype=np.float32)
        img *= ramp[None, :, None]
    img *= scene.brightness
    if blur_sigma > 0:
        img = cv2.GaussianBlur(img, (0, 0), blur_sigma)
    if noise_sigma > 0:
        rng = rng or np.random.default_rng()
        img += rng.normal(0, noise_sigma, img.shape).astype(np.float32)
    out = np.clip(img, 0, 255).astype(np.uint8)
    if jpeg_quality:
        ok, buf = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, int(jpeg_quality)])
        out = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    return out


def _render_pinhole(pose: CameraPose, scene: Scene, image_size, spec: BoardSpec, supersample: int) -> np.ndarray:
    w, h = image_size
    ss = supersample
    tex = board_texture(spec)
    shadow = _shadow_layer(scene, spec)
    if shadow is not None:
        tex = (tex.astype(np.float32) * (1.0 - scene.shadow_strength * shadow[..., None])).astype(np.uint8)
    H = homography_of(pose)
    # pixel i of the output covers supersampled pixels ss*i .. ss*i+ss-1, i.e. its centre is ss*i + (ss-1)/2
    S = np.array([[ss, 0.0, (ss - 1) / 2], [0.0, ss, (ss - 1) / 2], [0.0, 0.0, 1.0]])
    M = S @ H @ mm_from_texture()
    big = cv2.warpPerspective(tex, M, (w * ss, h * ss), flags=cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_CONSTANT, borderValue=(70, 80, 85))

    # pixels whose viewing ray never reaches the wall show the room instead
    room, room_img = _room_layer(pose, w, h, ss)
    if room is not None:
        big[room] = room_img[room]

    darts = sorted(scene.darts, key=lambda d: -pose.depth([d.x, d.y, 60.0]))
    for d in darts:
        _draw_dart(big, pose, d, ss)
    if scene.hand_at is not None:
        _draw_hand(big, pose, scene.hand_at, ss)
    return cv2.resize(big, (w, h), interpolation=cv2.INTER_AREA)


def ground_truth_calibration(pose: CameraPose, names: list[str] | None = None,
                             spec: BoardSpec = DEFAULT_SPEC, dist=None) -> list[dict]:
    pts = calibration_points(spec)
    H = homography_of(pose)
    out = []
    for name in names or list(pts):
        x, y = pts[name]
        v = H @ np.array([x, y, 1.0])
        p = distort_points(np.array([v[0] / v[2], v[1] / v[2]]), pose.K, dist)
        out.append({"name": name, "x": float(p[0]), "y": float(p[1])})
    return out


def bumped(pose: CameraPose, yaw_deg: float = 0.0, pitch_deg: float = 0.0, roll_deg: float = 0.0) -> CameraPose:
    """The same camera after a small knock: rotated around its own centre."""
    def rot(axis, deg):
        r, _ = cv2.Rodrigues(np.asarray(axis, float) * math.radians(deg))
        return r
    Rd = rot([0, 1, 0], yaw_deg) @ rot([1, 0, 0], pitch_deg) @ rot([0, 0, 1], roll_deg)
    C = pose.center
    R = Rd @ pose.R
    return CameraPose(K=pose.K.copy(), R=R, t=-R @ C, focal_estimated=pose.focal_estimated)


DEFAULT_SIM_CAMERAS = {
    "a": dict(clock_angle_deg=-45.0),
    "b": dict(clock_angle_deg=-135.0),
}
