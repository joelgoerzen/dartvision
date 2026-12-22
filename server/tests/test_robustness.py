"""Detection under realistic disturbances, through the real engine (see app/bench.py, tools/benchmark.py)."""

import numpy as np
import pytest

from app.bench import CONDITIONS, run
from app.calibration import CameraCalibration
from app.detector import DetectionParams, change_mask, light_gain
from app.simulation import Scene, SimDart, bumped, ground_truth_calibration, render, ring_camera

SIZE = (1280, 720)


@pytest.mark.parametrize("name, min_correct", [
    ("verzeichnung", 14), ("belichtung", 14), ("kamera-verschoben", 14), ("schatten", 13), ("alles", 13),
])
def test_benchmark_conditions(name, min_correct):
    res = run(CONDITIONS[name], rounds=5, seed=7)
    print("\n" + res.row())
    assert res.missing <= 1
    assert res.correct >= min_correct
    assert res.median_mm < 1.5


@pytest.mark.parametrize("name, min_correct", [("wackeln", 14), ("dunkel", 14), ("alltag", 12)])
def test_everyday_conditions(name, min_correct):
    """What real boards do and the first versions could not cope with: 20-30 % correct instead of 95 %."""
    res = run(CONDITIONS[name], rounds=5, seed=7)
    print("\n" + res.row())
    assert res.missing <= 1
    assert res.correct >= min_correct
    assert res.takeouts == 5
    assert max(res.errors_mm) < 40                            # no more darts metres off the board


def test_alignment_measures_a_shaken_camera():
    from app.register import Reference

    pose = ring_camera(-45)
    cal = CameraCalibration.from_points("a", SIZE, ground_truth_calibration(pose, ["D20|1", "D6|10", "D3|19", "D11|14"]))
    ref = render(pose, Scene(), SIZE, rng=np.random.default_rng(0))
    moved = render(bumped(pose, yaw_deg=0.2, pitch_deg=-0.1), Scene(darts=[SimDart(20, 40)], brightness=0.8), SIZE,
                   rng=np.random.default_rng(1))
    al = Reference(ref, cal).align(moved)
    assert al.ok and 2.0 < al.shift_px < 6.0
    roi = cal.roi_mask()
    before, after = (change_mask(ref, img, roi, DetectionParams()).fraction for img in (moved, al.image))
    assert after < 0.5 * before


def test_alignment_gives_up_without_a_board():
    from app.register import Reference

    pose = ring_camera(-45)
    cal = CameraCalibration.from_points("a", SIZE, ground_truth_calibration(pose, ["D20|1", "D6|10", "D3|19", "D11|14"]))
    noise = np.random.default_rng(0).integers(0, 255, (SIZE[1], SIZE[0], 3), np.uint8)
    al = Reference(render(pose, Scene(), SIZE), cal).align(noise)
    assert not al.ok and al.image is noise


def test_late_camera_is_waited_for():
    """One stream still shows the old picture: no decision yet, and nothing is lost for the next look."""
    from app.bench import _Still
    from app.engine import DetectionEngine

    poses = {"a": ring_camera(-45), "b": ring_camera(-135)}
    cals = {c: CameraCalibration.from_points(c, SIZE, ground_truth_calibration(p, ["D20|1", "D6|10", "D3|19", "D11|14"]))
            for c, p in poses.items()}
    engine = DetectionEngine({c: _Still(c) for c in cals}, cals, DetectionParams(), None)
    empty = {c: render(p, Scene(), SIZE) for c, p in poses.items()}
    hit = {c: render(p, Scene(darts=[SimDart(0, 103)]), SIZE) for c, p in poses.items()}
    engine.set_reference_sync(empty)
    assert engine._analyse_sync({"a": hit["a"], "b": empty["b"]}, None, True) is None
    rec = engine._analyse_sync(hit, None, True)
    assert rec.kind == "dart" and rec.located["hit"]["label"] == "T20" and len(rec.located["cams_used"]) == 2


def test_light_gain_ignores_darts():
    pose = ring_camera(-45)
    before = render(pose, Scene(), SIZE, rng=np.random.default_rng(0))
    after = render(pose, Scene(darts=[SimDart(20, 40)], brightness=0.85, gradient=0.1), SIZE,
                   rng=np.random.default_rng(1))
    g = light_gain(before, after)
    assert g is not None
    # 0.85 overall, darker on the left than on the right
    assert 0.75 < float(np.median(g)) < 0.95
    assert g[:, :100].mean() < g[:, -100:].mean()


def test_exposure_change_keeps_sensitivity():
    """Without light correction a brighter frame raises the noise threshold so much that the dart is lost."""
    from app.match import View, match_dart

    pose = ring_camera(-135)
    cal = CameraCalibration.from_points("b", SIZE, ground_truth_calibration(pose, ["D20|1", "D6|10", "D3|19", "D11|14"]))
    before = render(pose, Scene(), SIZE)
    after = render(pose, Scene(darts=[SimDart(-40, 60)], brightness=1.15), SIZE)
    on = change_mask(before, after, cal.roi_mask(), DetectionParams())
    off = change_mask(before, after, cal.roi_mask(), DetectionParams(normalize_light=False))
    assert on.threshold < 40 < 80 < off.threshold
    assert len(match_dart([View("b", cal, on.mask)])) == 1
    assert np.count_nonzero(off.mask) < 0.5 * np.count_nonzero(on.mask)     # only bits of the flight survive


def test_bool_params_from_dict():
    p = DetectionParams.from_dict({"shadow_suppression": "false", "normalize_light": False, "auto_tracking": 1})
    assert p.shadow_suppression is False and p.normalize_light is False and p.auto_tracking is True
