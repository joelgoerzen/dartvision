"""End-to-end vision tests on synthetic camera images with known ground truth."""

import random

import numpy as np
import pytest

from app.board import score_point
from app.calibration import CameraCalibration
from app.detector import DetectionParams, change_mask, classify_change, split_new_and_removed
from app.locate import locate
from app.match import View, match_dart
from app.simulation import Scene, SimDart, ground_truth_calibration, render, ring_camera

SIZE = (1280, 720)
CAL_POINTS = ["D20|1", "D6|10", "D3|19", "D11|14", "D15|2", "D9|12", "Bull"]


def make_setup(click_noise_px=0.0, seed=0):
    rng = np.random.default_rng(seed)
    cams = {"a": ring_camera(-45), "b": ring_camera(-135)}
    cals = {}
    for cid, pose in cams.items():
        pts = ground_truth_calibration(pose, CAL_POINTS)
        for p in pts:
            p["x"] += rng.normal(0, click_noise_px)
            p["y"] += rng.normal(0, click_noise_px)
        cals[cid] = CameraCalibration.from_points(cid, SIZE, pts)
    return cams, cals


def detect(cams, cals, before: Scene, after: Scene, params=None, seed=0):
    params = params or DetectionParams()
    rng = np.random.default_rng(seed)
    views = []
    for cid, pose in cams.items():
        b = render(pose, before, SIZE, rng=rng)
        a = render(pose, after, SIZE, rng=rng)
        cm = change_mask(b, a, cals[cid].roi_mask(), params)
        views.append(View(cid, cals[cid], cm.mask))
    obs = [(o, cals[o.cam_id], SIZE) for o in match_dart(views)]
    return locate(obs), obs


def test_single_dart_exact_calibration():
    cams, cals = make_setup()
    dart = SimDart(0.0, 103.0, tilt_deg=8, tilt_dir_deg=100)
    loc, obs = detect(cams, cals, Scene(), Scene(darts=[dart]))
    assert len(obs) == 2
    assert loc.hit.label == "T20"
    assert np.hypot(loc.x - 0.0, loc.y - 103.0) < 2.0
    assert loc.method == "triangulation"


def test_no_change_gives_nothing():
    cams, cals = make_setup()
    sc = Scene(darts=[SimDart(50, 50)])
    loc, obs = detect(cams, cals, sc, sc)
    assert loc is None and obs == []


def test_hand_is_not_a_dart():
    cams, cals = make_setup()
    pose = cams["a"]
    b = render(pose, Scene(), SIZE)
    a = render(pose, Scene(hand_at=(0, 40)), SIZE)
    cm = change_mask(b, a, cals["a"].roi_mask(), DetectionParams())
    assert classify_change(cm, a.shape, DetectionParams()) != "none"
    assert match_dart([View("a", cals["a"], cm.mask)]) == []


def test_removed_dart_is_not_detected_as_new():
    cams, cals = make_setup()
    pose = cams["b"]
    p = DetectionParams()
    roi = cals["b"].roi_mask()
    d1, d2 = SimDart(30, 60), SimDart(-80, -20)
    empty = render(pose, Scene(), SIZE)
    before = render(pose, Scene(darts=[d1, d2]), SIZE)
    after = render(pose, Scene(darts=[d1]), SIZE)          # d2 pulled out
    new, removed = split_new_and_removed(change_mask(before, after, roi, p), change_mask(empty, after, roi, p))
    assert match_dart([View("b", cals["b"], new.mask)]) == []
    assert np.count_nonzero(removed.mask) > 1000
    # and the other way round: a new dart is in the 'new' part
    after2 = render(pose, Scene(darts=[d1, d2, SimDart(100, 30)]), SIZE)
    new, removed = split_new_and_removed(change_mask(before, after2, roi, p), change_mask(empty, after2, roi, p))
    assert len(match_dart([View("b", cals["b"], new.mask)])) == 1
    assert np.count_nonzero(removed.mask) < 200


@pytest.mark.parametrize("click_noise", [0.0, 1.5])
def test_random_throws_accuracy(click_noise):
    """Throw 3-dart rounds at random positions; the segment must be right for nearly all."""
    cams, cals = make_setup(click_noise_px=click_noise, seed=3)
    rnd = random.Random(42)
    errors, wrong, missing = [], [], 0
    n_rounds = 12
    for r in range(n_rounds):
        board = Scene()
        for k in range(3):
            rad = 170 * np.sqrt(rnd.random())
            ang = rnd.uniform(0, 2 * np.pi)
            d = SimDart.random(rad * np.cos(ang), rad * np.sin(ang), rnd)
            after = Scene(darts=board.darts + [d])
            loc, _ = detect(cams, cals, board, after, seed=r * 10 + k)
            board = after
            if loc is None:
                missing += 1
                continue
            err = float(np.hypot(loc.x - d.x, loc.y - d.y))
            errors.append(err)
            truth = score_point(d.x, d.y)
            if loc.hit != truth:
                wrong.append((truth.label, loc.hit.label, round(err, 1), round(loc.confidence, 2)))
    total = n_rounds * 3
    median = float(np.median(errors))
    print(f"\nclick_noise={click_noise}: median error {median:.2f} mm, p90 {np.percentile(errors, 90):.2f} mm, "
          f"wrong {len(wrong)}/{total}, missing {missing}: {wrong}")
    assert missing <= 1
    assert median < 3.0
    assert len(wrong) <= max(2, int(0.08 * total))
