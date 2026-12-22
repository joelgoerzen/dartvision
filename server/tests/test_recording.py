"""Test recordings: recorder, export, replay and the recording API."""

import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.bench import CONDITIONS, run
from app.context import AppContext
from app.detector import DetectionParams
from app.main import app
from app.recorder import Recorder, RecordingError, summarize
from app.replay import Recording, replay


@pytest.fixture(scope="module")
def bench_recording(tmp_path_factory):
    """A synthetic recording of 6 darts (2 conditions) with the exact truth."""
    root = tmp_path_factory.mktemp("rec")
    rec = Recorder(root, "test", min_free_bytes=0)
    rec.start("Bench", context={"simulation": True, "params": DetectionParams().to_dict()})
    r1 = run(CONDITIONS["ideal"], rounds=1, seed=3, recorder=rec)
    r2 = run(CONDITIONS["schatten"], rounds=1, seed=4, recorder=rec)
    rid = rec.stop("done")
    rec.flush()
    return rec, rid, r1.correct + r2.correct


def test_recording_files_and_summary(bench_recording):
    rec, rid, correct = bench_recording
    d = rec.root / rid
    m = json.loads((d / "manifest.json").read_text())
    assert m["format"] == "dartvision-recording" and m["stopped"]
    s = m["summary"]
    assert s["darts_known"] == 6 and s["correct"] == correct
    assert set(s["per_condition"]) == {"ideal", "schatten"}
    # each reference + 3 analyses per camera; nothing stored twice
    frames = list((d / "frames").glob("*.jpg"))
    assert len(frames) == 2 * (2 * 4)
    assert len(list((d / "calibrations").glob("*.json"))) == 4      # 2 cameras x 2 conditions
    events = [json.loads(line) for line in (d / "events.jsonl").read_text().splitlines()]
    analyses = [e for e in events if e["type"] == "analysis"]
    for a in analyses:
        for c in a["cams"].values():
            assert (d / "frames" / f"{c['image']}.jpg").exists()
            assert (d / "frames" / f"{c['baseline']}.jpg").exists()
            assert (d / "calibrations" / f"{c['calib']}.json").exists()
    assert rec.list()[0]["summary"]["darts_known"] == 6


def test_export_and_replay_reproduce_the_recording(bench_recording, tmp_path):
    rec, rid, correct = bench_recording
    path = rec.export(rid)
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
        assert f"{rid}/manifest.json" in names and f"{rid}/LIESMICH.txt" in names
        with Recording(path) as r:
            report = replay(r, capture_dir=tmp_path / "caps")
    finally:
        path.unlink()
    # every analysis is replayed with exactly its recorded inputs: same result as recorded
    assert report.recorded.correct == correct
    assert report.replay.correct == report.recorded.correct
    assert not report.worse and not report.improved
    assert all(e.new_label == e.rec_label for e in report.events)
    # JPEG frames: positions agree to about a tenth of a millimetre (measuring error: 0.5 mm)
    diffs = sorted(abs(a - b) for a, b in zip(report.replay.errors_mm, report.recorded.errors_mm))
    assert len(diffs) == 6 and diffs[3] < 0.25 and diffs[-1] < 0.6
    assert "Replay" in report.text()
    assert json.dumps(report.to_dict())


def test_replay_detects_worse_settings(bench_recording, tmp_path):
    rec, rid, _ = bench_recording
    with Recording(rec.root / rid) as r:
        base = replay(r)
        # a dart can never be this big: every dart is lost
        report = replay(r, overrides={"max_dart_area": 0.00001}, capture_dir=tmp_path, baseline=base)
        same = replay(r, baseline=base)
    assert report.reference == "Basis" and report.recorded.correct == base.replay.correct
    assert report.replay.correct == 0
    assert len(report.worse) == 6
    assert len(list(tmp_path.glob("*_missed_*.jpg"))) >= 6
    # replay against replay is exact
    assert same.replay.errors_mm == pytest.approx(same.recorded.errors_mm, abs=1e-9)


def test_summary_semantics():
    ev = [
        {"type": "analysis", "id": "a1", "kind": "dart", "located": {"hit": {"label": "T20"}, "wire_distance_mm": 1.0}},
        {"type": "analysis", "id": "a2", "kind": "dart", "located": {"hit": {"label": "S5"}}, "condition": "Kunstlicht"},
        {"type": "analysis", "id": "a3", "kind": "dart", "located": {"hit": {"label": "D1"}}},
        {"type": "analysis", "id": "a4", "kind": "undetected"},
        {"type": "analysis", "id": "a5", "kind": "dart", "located": {"hit": {"label": "S3"}}},
        {"type": "truth", "uid": "t1", "event": "a1", "dart": True, "label": "T20"},
        {"type": "truth", "uid": "t2", "event": "a2", "dart": True, "label": "S20"},
        {"type": "truth", "uid": "t3", "event": "a3", "dart": False, "label": None},
        {"type": "missed", "uid": "m1", "event": "a4", "label": "Bull"},
        {"type": "missed", "uid": "m2", "event": "a4", "label": "S1"},
        {"type": "retract", "uid": "m2"},
    ]
    s = summarize(ev)
    assert (s["correct"], s["wrong"], s["missed"], s["false_alarms"], s["unconfirmed"]) == (1, 1, 1, 1, 1)
    assert s["accuracy"] == pytest.approx(1 / 3, abs=1e-4)
    assert s["coverage"]["triple"] == 1 and s["coverage"]["bull"] == 1 and s["coverage"]["near_wire"] == 1
    assert s["per_condition"]["Kunstlicht"]["wrong"] == 1


def test_resume_after_restart_and_safety(tmp_path):
    seen = []
    rec = Recorder(tmp_path, "test", min_free_bytes=0, on_active_change=seen.append)
    rec.start("Neustart")
    rid = rec.active.id
    rec.set_condition("Tageslicht")
    rec.add_note("vor dem Neustart")
    rec.flush()
    assert seen == [rid]
    with pytest.raises(RecordingError):
        rec.start("zweite")
    with pytest.raises(RecordingError):
        rec.delete(rid)

    rec2 = Recorder(tmp_path, "test", min_free_bytes=0)          # server restarted
    assert rec2.resume(rid)
    assert rec2.active.condition == "Tageslicht"
    rec2.add_note("nach dem Neustart")
    rec2.stop()
    rec2.flush()
    types = [json.loads(line)["type"] for line in (tmp_path / "recordings" / rid / "events.jsonl").read_text().splitlines()]
    assert types == ["condition", "note", "resume", "note", "stop"]
    assert not rec2.resume(rid)                                    # finished recordings are not resumed

    for bad in ("../x", "a/b", ""):
        with pytest.raises((RecordingError, FileNotFoundError)):
            rec2.detail(bad)
    with pytest.raises(RecordingError):
        rec2.image_path(rid, "../../manifest")
    rec2.delete(rid)
    assert rec2.list() == []

    full = Recorder(tmp_path, "test", min_free_bytes=10 ** 18)
    with pytest.raises(RecordingError, match="Speicherplatz"):
        full.start("voll")


# =========================================================================== API

@pytest.fixture()
def client(tmp_path):
    app.state.ctx = AppContext(tmp_path, simulation=True)
    with TestClient(app) as c:
        yield c
    del app.state.ctx


def wait_until(fn, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError("timeout")


def test_recording_api_flow(client):
    wait_until(lambda: client.get("/api/state").json()["engine"]["last_event"] == "reference")
    client.post("/api/game", json={"mode": "x01", "players": ["A"], "settings": {"start": 501}})
    r = client.post("/api/recordings", json={"name": "API Test", "notes": "Demo"})
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    assert client.post("/api/recordings", json={}).status_code == 400          # only one at a time
    wait_until(lambda: client.get("/api/state").json()["recording"]["summary"]["references"] == 1)

    client.post("/api/sim/throw", json={"label": "T20"})
    st = wait_until(lambda: (s := client.get("/api/state").json())["recording"]["summary"]["darts_detected"] == 1 and s)
    assert st["recording"]["active"] and st["recording"]["summary"]["unconfirmed"] == 1
    ev = next(e for e in client.get(f"/api/recordings/{rid}").json()["events"] if e["type"] == "analysis")
    assert ev["kind"] == "dart" and ev["label"] == "T20"

    # event detail: the detected tip projected into both camera images; marking it there gives the same field
    detail = client.get(f"/api/recordings/{rid}/events/{ev['id']}").json()
    cam, info = next(iter(detail["camera"].items()))
    px, py = info["points"]["detected"]
    loc = client.post(f"/api/recordings/{rid}/locate", json={"event_id": ev["id"], "cam": cam, "x": px, "y": py}).json()
    assert loc["label"] == "T20"
    assert abs(loc["x"] - ev["x"]) < 0.5 and abs(loc["y"] - ev["y"]) < 0.5
    img = client.get(f"/api/recordings/{rid}/frames/{info['image']}")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"

    # correcting the dart in the game is also the truth of the recording
    game = client.get("/api/state").json()["session"]["game"]
    client.put(f"/api/game/dart/{game['current_turn']['darts'][0]['event']}", json={"label": "S20"})
    s = client.get("/api/state").json()["recording"]["summary"]
    assert s["wrong"] == 1 and s["unconfirmed"] == 0
    # ... and the user can still fix that answer in the recording
    r = client.post("/api/recordings/current/truth", json={"event_id": ev["id"], "label": "T20", "x": loc["x"], "y": loc["y"]})
    assert r.status_code == 200 and r.json()["recording"]["summary"]["correct"] == 1

    # "dart not detected": a forced analysis whose frames show the board now
    r = client.post("/api/recordings/current/capture")
    assert r.status_code == 200, r.text
    forced = r.json()["entry"]
    assert forced["late"] is True
    r = client.post("/api/recordings/current/missed", json={"label": "D5", "event_id": forced["id"]})
    uid = r.json()["entry"]["uid"]
    assert client.get("/api/state").json()["recording"]["summary"]["missed"] == 1
    client.delete(f"/api/recordings/current/entries/{uid}")
    assert client.get("/api/state").json()["recording"]["summary"]["missed"] == 0

    assert client.post("/api/recordings/current/condition", json={"text": "Kunstlicht"}).status_code == 200
    assert client.post("/api/recordings/current/note", json={"text": ""}).status_code == 400
    assert client.post("/api/recordings/current/truth", json={"event_id": "nope"}).status_code == 400

    done = client.post("/api/recordings/current/stop").json()
    assert done["stopped"] and done["summary"]["correct"] == 1 and done["summary"]["late"] == 1
    assert client.get("/api/state").json()["recording"] is None
    assert client.post("/api/recordings/current/stop").status_code == 400

    r = client.get(f"/api/recordings/{rid}/export.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    manifest = json.loads(z.read(f"{rid}/manifest.json"))
    assert manifest["name"] == "API Test" and manifest["cameras"]
    assert all("url" not in c and "stream_url" not in c for c in manifest["cameras"])
    assert not list((client.app.state.ctx.data_dir / "recordings").glob(".export-*"))   # temp file removed

    assert client.get("/api/recordings/../etc").status_code in (400, 404)
    assert client.delete(f"/api/recordings/{rid}").status_code == 200
    assert client.get(f"/api/recordings/{rid}").status_code == 404
