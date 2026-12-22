"""Accuracy benchmark on synthetic scenes with realistic disturbances.

Runs the real detection engine (`DetectionEngine._analyse_sync`) on rendered frames and compares the result
with the ground truth. Used by tests and by tools/benchmark.py.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field, replace

import numpy as np

from .board import score_point
from .calibration import CameraCalibration
from .detector import DetectionParams
from .simulation import Scene, SimDart, bumped, ground_truth_calibration, render, ring_camera

SIZE = (1280, 720)
CAL_POINTS = ["D20|1", "D6|10", "D3|19", "D11|14", "D15|2", "D9|12", "Bull"]


@dataclass
class Condition:
    name: str
    dist: tuple[float, float] | None = None     # lens distortion of both cameras
    click_noise: float = 1.0                    # px, user clicking the calibration points
    noise: float = 2.0                          # sensor noise sigma
    blur: float = 0.0                           # defocus sigma px
    jpeg: int | None = None                     # stream JPEG quality
    light: tuple[float, float, float] | None = None   # point light -> dart shadows
    brightness_jitter: float = 0.0              # +- relative exposure change between frames
    gradient_jitter: float = 0.0                # +- left/right illumination slope between frames
    bump_deg: float = 0.0                       # cameras knocked by this much after calibration
    exposure: float = 1.0                       # overall brightness of the picture
    shake_deg: float = 0.0                      # every hit leaves the cameras rotated by about this much
    nudge_deg: float = 0.0                      # every hit tilts the darts already on the board a little
    group_mm: float = 0.0                       # rounds aimed at one spot with this spread (darts hide each other)
    dark_darts: bool = False                    # black barrel, shaft and flight
    cameras: dict[str, float] = field(default_factory=lambda: {"a": -45.0, "b": -135.0})


CONDITIONS: dict[str, Condition] = {c.name: c for c in [
    Condition("ideal", click_noise=0.0),
    Condition("klick-rauschen", click_noise=1.5),
    Condition("stream", noise=3.0, blur=0.8, jpeg=75),
    Condition("verzeichnung", dist=(-0.28, 0.06)),
    Condition("schatten", light=(0.0, 230.0, 160.0)),
    Condition("schatten-seitlich", light=(260.0, -150.0, 150.0)),
    Condition("belichtung", brightness_jitter=0.12, gradient_jitter=0.08),
    Condition("kamera-verschoben", bump_deg=0.6),
    Condition("alles", dist=(-0.28, 0.06), noise=3.0, blur=0.8, jpeg=75, light=(0.0, 230.0, 160.0),
              brightness_jitter=0.08, gradient_jitter=0.05, bump_deg=0.4),
    Condition("wackeln", dist=(-0.2, 0.04), noise=3.0, blur=0.8, jpeg=75, shake_deg=0.1),
    Condition("dunkel", dist=(-0.2, 0.04), noise=5.0, blur=0.8, jpeg=75, exposure=0.45),
    Condition("alltag", dist=(-0.2, 0.04), noise=4.0, blur=1.2, jpeg=75, light=(60.0, 300.0, 600.0), exposure=0.6,
              brightness_jitter=0.05, shake_deg=0.12, nudge_deg=1.5, group_mm=45.0),
    Condition("alltag-dunkel", dist=(-0.2, 0.04), noise=5.0, blur=1.2, jpeg=75, light=(60.0, 300.0, 600.0),
              exposure=0.4, brightness_jitter=0.05, shake_deg=0.12, nudge_deg=1.5, group_mm=45.0, dark_darts=True),
]}


@dataclass
class BenchResult:
    condition: str
    total: int
    missing: int
    wrong: list[tuple]
    errors_mm: list[float]
    takeouts: int = 0            # rounds after which the empty board was recognised

    @property
    def median_mm(self) -> float:
        return float(np.median(self.errors_mm)) if self.errors_mm else float("nan")

    @property
    def p90_mm(self) -> float:
        return float(np.percentile(self.errors_mm, 90)) if self.errors_mm else float("nan")

    @property
    def correct(self) -> int:
        return self.total - self.missing - len(self.wrong)

    def row(self) -> str:
        return (f"{self.condition:<18} {self.correct:>3}/{self.total:<3} richtig  "
                f"fehlend {self.missing:>2}  falsch {len(self.wrong):>2}  "
                f"Median {self.median_mm:5.2f} mm  p90 {self.p90_mm:6.2f} mm")


class _Still:
    """Minimal FrameSource stand-in: the engine only needs ids and calibrations for _analyse_sync."""

    connected = True

    def __init__(self, cid: str):
        self.id = cid


def make_calibrations(cond: Condition, poses: dict, seed: int = 0, refine_images: dict | None = None,
                      autocal: bool = True) -> dict[str, CameraCalibration]:
    rng = np.random.default_rng(seed)
    cals = {}
    for cid, pose in poses.items():
        pts = ground_truth_calibration(pose, CAL_POINTS, dist=cond.dist)
        for p in pts:
            p["x"] += rng.normal(0, cond.click_noise)
            p["y"] += rng.normal(0, cond.click_noise)
        cal = CameraCalibration.from_points(cid, SIZE, pts)
        if autocal and refine_images is not None:
            cal = _refine(cal, refine_images[cid])
        cals[cid] = cal
    return cals


def _refine(cal: CameraCalibration, image: np.ndarray) -> CameraCalibration:
    from .autocal import calibrate_with_image

    return calibrate_with_image(cal, image)[0]


def run(cond: Condition, rounds: int = 12, seed: int = 42, params: DetectionParams | None = None,
        autocal: bool = True, tracking: bool = True, verbose: bool = False,
        capture_dir=None, recorder=None) -> BenchResult:
    """recorder: an active app.recorder.Recorder; gets every reference and analysis plus the true hit,
    i.e. a synthetic test recording that tools/replay.py can replay."""
    import time

    from .engine import DetectionEngine

    params = params or DetectionParams()
    true_poses = {cid: ring_camera(a, image_size=SIZE) for cid, a in cond.cameras.items()}
    # the frames come from the (maybe knocked) cameras, the calibration was made before the knock
    live_poses = {cid: bumped(p, yaw_deg=cond.bump_deg, pitch_deg=-0.6 * cond.bump_deg) if cond.bump_deg else p
                  for cid, p in true_poses.items()}
    img_rng = np.random.default_rng(seed)
    rnd = random.Random(seed)

    def shoot(poses, scene: Scene, shake: bool = True) -> dict[str, np.ndarray]:
        out = {}
        for cid, pose in poses.items():
            if cond.shake_deg and shake:
                pose = bumped(pose, *(img_rng.normal(0, cond.shake_deg) for _ in range(2)))
            sc = replace(scene, darts=list(scene.darts), light=cond.light,
                         brightness=cond.exposure + cond.exposure * rnd.uniform(-cond.brightness_jitter, cond.brightness_jitter),
                         gradient=rnd.uniform(-cond.gradient_jitter, cond.gradient_jitter))
            out[cid] = render(pose, sc, SIZE, noise_sigma=cond.noise, rng=img_rng, dist=cond.dist,
                              blur_sigma=cond.blur, jpeg_quality=cond.jpeg)
        return out

    calib_frames = shoot(true_poses, Scene(), shake=False)
    cals = make_calibrations(cond, true_poses, seed=seed, refine_images=calib_frames, autocal=autocal)

    async def _noop(_ev):
        return None

    engine = DetectionEngine({cid: _Still(cid) for cid in cals}, cals, params, _noop, capture_dir=capture_dir,
                             keep_captures=1000, save_raw=False)
    engine.tracking_enabled = tracking

    if recorder is not None:
        recorder.set_condition(cond.name)

    def reference(stills):
        ref_id = f"ref-{time.strftime('%Y%m%d-%H%M%S')}-{rnd.getrandbits(32):08x}"
        ids = {cid: f"{ref_id}_{cid}" for cid in stills}
        tracked = engine.set_reference_sync(stills, ids)
        if recorder is not None:
            recorder.on_engine({"type": "reference", "id": ref_id, "ts": time.time(), "reason": "bench",
                                "stills": stills, "ids": ids, "calibrations": dict(engine.calibrations),
                                "darts_before": engine.status.darts_on_board, "tracking": tracked})

    errors, wrong, missing, total, takeouts = [], [], 0, 0, 0
    for r in range(rounds):
        board = Scene()
        reference(shoot(live_poses, board))
        aim = (rnd.uniform(-90, 90), rnd.uniform(-90, 90)) if cond.group_mm else None
        for _ in range(3):
            rad = 170 * np.sqrt(rnd.random())
            ang = rnd.uniform(0, 2 * np.pi)
            x, y = rad * np.cos(ang), rad * np.sin(ang)
            if aim:
                x, y = (a + rnd.gauss(0, cond.group_mm) for a in aim)
            d = SimDart.random(x, y, rnd)
            if cond.dark_darts:
                d = replace(d, flight_color=(35, 32, 30), dark=True)
            before = board.darts
            if cond.nudge_deg:
                before = [replace(o, tilt_deg=max(0.0, o.tilt_deg + rnd.gauss(0, cond.nudge_deg))) for o in before]
            board = Scene(darts=before + [d])
            stills = shoot(live_poses, board)
            rec = engine._analyse_sync(stills)
            total += 1
            if recorder is not None:
                recorder.on_engine({"type": "analysis", "record": rec, "stills": stills})
                recorder.add_truth(rec.id, True, score_point(d.x, d.y).label, d.x, d.y, source="bench")
            if rec.kind != "dart" or not rec.located:
                missing += 1
                if verbose:
                    print("  missing", rec.kind, rec.cam_info)
                engine.status.darts_on_board += 1   # the dart is there even if we missed it
                continue
            engine.status.darts_on_board += 1
            x, y = rec.located["x"], rec.located["y"]
            err = float(np.hypot(x - d.x, y - d.y))
            errors.append(err)
            truth = score_point(d.x, d.y)
            if rec.located["hit"]["label"] != truth.label:
                wrong.append((truth.label, rec.located["hit"]["label"], round(err, 1)))
                if verbose:
                    print("  wrong", rec.id, truth.label, rec.located["hit"]["label"], round(err, 1),
                          f"dart=({d.x:.1f},{d.y:.1f}) tilt={d.tilt_deg:.0f}/{d.tilt_dir_deg:.0f}",
                          rec.located["per_cam"], {k: v.get("shadow_px") for k, v in rec.cam_info.items()})
        rec = engine._analyse_sync(shoot(live_poses, Scene()))
        takeouts += rec.kind == "takeout"
        engine.status.darts_on_board = 0
    return BenchResult(cond.name, total, missing, wrong, errors, takeouts)
