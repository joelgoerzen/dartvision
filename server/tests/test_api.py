"""Full server in demo mode: HTTP API, websocket, simulated cameras and the detection engine."""

import time

import pytest
from fastapi.testclient import TestClient

from app.context import AppContext
from app.main import app


@pytest.fixture()
def client(tmp_path):
    app.state.ctx = AppContext(tmp_path, simulation=True)
    with TestClient(app) as c:
        yield c
    del app.state.ctx


def wait_until(fn, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError("timeout")


def test_demo_game_flow(client):
    st = client.get("/api/state").json()
    assert st["simulation"] is True
    assert {c["id"] for c in st["cameras"]} == {"sim-a", "sim-b"}
    assert all(c["calibrated"] for c in st["cameras"])

    r = client.post("/api/game", json={"mode": "x01", "players": ["Joel", "Gast"], "settings": {"start": 501}})
    assert r.status_code == 200
    # wait for the engine to take the empty-board reference
    wait_until(lambda: client.get("/api/state").json()["engine"]["needs_reference"] is False)

    client.post("/api/sim/throw", json={"label": "T20"})
    game = wait_until(lambda: (g := client.get("/api/state").json()["session"]["game"])["event_count"] == 1 and g)
    dart = game["current_turn"]["darts"][0]
    assert dart["label"] == "T20"
    assert dart["source"] == "auto"
    assert game["players"][0]["score"] == 441

    # correct it to a single 20, then undo it
    r = client.put(f"/api/game/dart/{dart['event']}", json={"label": "S20"})
    assert r.json()["session"]["game"]["players"][0]["score"] == 481
    r = client.post("/api/game/undo")
    assert r.json()["session"]["game"]["players"][0]["score"] == 501

    # manual input works too
    r = client.post("/api/game/dart", json={"label": "D20"})
    assert r.json()["session"]["game"]["players"][0]["score"] == 461

    stats = client.get("/api/stats").json()
    assert stats["detections"]["total"] >= 1
    assert stats["detections"]["corrected"] == 1


def test_websocket_sends_state(client):
    with client.websocket_connect("/ws") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "state"
        assert "session" in msg and "engine" in msg


def test_calibration_preview_and_errors(client):
    pts = client.get("/api/sim/calibration/sim-a").json()
    r = client.post("/api/calibration/sim-a/preview", json=pts)
    assert r.status_code == 200
    body = r.json()
    assert body["rms_px"] < 0.01
    assert len(body["H"]) == 3
    r = client.post("/api/calibration/sim-a/preview", json={"image_size": [1280, 720], "points": pts["points"][:3]})
    assert r.status_code == 400
    assert "4" in r.json()["detail"]


def test_cameras_cannot_be_edited_in_demo(client):
    r = client.put("/api/cameras", json=[{"id": "a", "url": "http://1.2.3.4"}])
    assert r.status_code == 400


def test_invalid_game_requests(client):
    assert client.post("/api/game", json={"mode": "golf", "players": ["A"]}).status_code == 400
    assert client.post("/api/game/dart", json={"label": "T20"}).status_code == 400  # no game yet
    assert client.post("/api/game", json={"mode": "x01", "players": []}).status_code == 422


def test_static_index(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "DartVision" in r.text


def test_calibration_save_runs_auto_refinement(client):
    wait_until(lambda: all(c["connected"] for c in client.get("/api/state").json()["cameras"]))
    cal = client.get("/api/sim/calibration/sim-a").json()
    # clumsy clicks: the automatic refinement on the board edges must clean them up
    pts = [{**p, "x": p["x"] + 2.5, "y": p["y"] - 2.0} for p in cal["points"]]
    r = client.put("/api/calibration/sim-a", json={"image_size": cal["image_size"], "points": pts})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["refine_result"]["accepted"], body["refine_result"]
    assert body["refine"]["edge_points"] > 200
    cams = {c["id"]: c for c in client.get("/api/cameras").json()}
    assert cams["sim-a"]["auto_refined"] is True

    r = client.post("/api/calibration/sim-a/refine")
    assert r.status_code == 200 and r.json()["refine_result"]["accepted"]
    assert client.post("/api/calibration/nope/refine").status_code == 404


def test_crop_preview_pauses_detection_and_flags_old_calibration(client):
    import httpx

    from app.cameras import CameraConfig, NetworkCamera

    ctx = app.state.ctx
    state = {"crop": False, "crop_edit": False}

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        if request.method == "POST":
            state.update(json.loads(request.content))
        crop = state["crop"] and not state["crop_edit"]
        return httpx.Response(200, json={"crop_supported": True, "crop_x": 640, "crop_y": 320, "crop_w": 1280,
                                         "crop_h": 1088, "crop_scale": 100, **state,
                                         "out_w": 1280, "out_h": 1088 if crop else 720,
                                         "center_x": 640.0, "center_y": 640.0 if crop else 360.0})

    original = ctx.sources["sim-a"]
    cam = NetworkCamera(CameraConfig(id="sim-a", name="A", url="http://cam"),
                        httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    ctx.sources["sim-a"] = cam
    try:
        assert client.post("/api/cameras/sim-a/settings", json={"crop_edit": True}).status_code == 200
        assert ctx.engine.paused
        r = client.post("/api/cameras/sim-a/settings", json={"crop": True, "crop_x": 640, "crop_y": 320, "crop_w": 1280,
                                                             "crop_h": 1088, "crop_scale": 100, "crop_edit": False})
        assert r.status_code == 200 and r.json()["crop"] is True
        assert not ctx.engine.paused
        cams = {c["id"]: c for c in client.get("/api/cameras").json()}
        assert "neu kalibrieren" in cams["sim-a"]["calibration_warning"]
        assert cams["sim-a"]["crop"] == "640,320,1280x1088@100"
        assert "neu kalibrieren" not in cams["sim-b"]["calibration_warning"]
        # a user pause is not lifted by the crop dialog
        client.post("/api/engine/pause", json={"on": True})
        client.post("/api/cameras/sim-a/settings", json={"crop_edit": True})
        client.post("/api/cameras/sim-a/settings", json={"crop_edit": False})
        assert ctx.engine.paused
    finally:
        ctx.sources["sim-a"] = original
