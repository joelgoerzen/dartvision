"""HTTP + WebSocket API and static web app."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

import cv2
import httpx
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .board import DEFAULT_CALIBRATION_ORDER, BoardSpec, Hit, calibration_points
from .calibration import CalibrationError, CameraCalibration
from .cameras import CameraConfig, NetworkCamera
from .context import AppContext, context_from_env
from .detector import DetectionParams

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dartvision.api")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
CAM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")

ctx: AppContext = None  # type: ignore[assignment]


@asynccontextmanager
async def lifespan(app: FastAPI):
    global ctx
    ctx = app.state.ctx if hasattr(app.state, "ctx") else context_from_env()
    app.state.ctx = ctx
    await ctx.start()
    try:
        yield
    finally:
        await ctx.stop()


app = FastAPI(title="DartVision", lifespan=lifespan)


@app.exception_handler(ValueError)
async def value_error_handler(_, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


# =========================================================================== models

class NewGame(BaseModel):
    mode: str = "x01"
    players: list[str] = Field(min_length=1, max_length=8)
    settings: dict = Field(default_factory=dict)


class DartIn(BaseModel):
    label: str | None = None
    number: int | None = None
    multiplier: int | None = None

    def hit(self) -> Hit:
        if self.label is not None:
            return Hit.parse(self.label)
        if self.number is None or self.multiplier is None:
            raise ValueError("label oder number+multiplier angeben")
        return Hit(self.number, self.multiplier)


class CameraIn(BaseModel):
    id: str
    name: str = ""
    url: str
    stream_url: str = ""
    enabled: bool = True


class CalibrationIn(BaseModel):
    image_size: tuple[int, int]
    points: list[dict]
    refine: bool = True          # automatic fine adjustment on the board edges


class Toggle(BaseModel):
    on: bool


class RecordingIn(BaseModel):
    name: str = ""
    notes: str = ""
    image_format: str = "jpg"     # jpg (q95) or png (lossless, ~5x larger)
    new_reference: bool = True    # board is empty: take a fresh reference at the start


class TruthIn(BaseModel):
    event_id: str
    dart: bool = True             # False: there was no dart (false alarm)
    label: str | None = None      # what was really hit; None = the detected field is right
    x: float | None = None        # exact position in board mm (optional)
    y: float | None = None


class MissedIn(BaseModel):
    label: str
    x: float | None = None
    y: float | None = None
    event_id: str | None = None   # default: the latest analysis


class TextIn(BaseModel):
    text: str = ""


class LocateIn(BaseModel):
    event_id: str
    cam: str
    x: float                      # pixel in the full camera image
    y: float


class SimThrow(BaseModel):
    x: float | None = None
    y: float | None = None
    label: str | None = None


# =========================================================================== state + websocket

@app.get("/api/state")
async def get_state():
    return ctx.full_state()


@app.websocket("/ws")
async def websocket(ws: WebSocket):
    await ws.accept()
    ctx.clients.add(ws)
    try:
        await ws.send_json({"type": "state", **ctx.full_state()})
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ctx.clients.discard(ws)


async def _changed():
    await ctx.push_state()
    return ctx.full_state()


# =========================================================================== game

@app.post("/api/game")
async def new_game(body: NewGame):
    ctx.session.new_game(body.mode, body.players, body.settings)
    return await _changed()


@app.post("/api/game/rematch")
async def rematch():
    ctx.session.rematch()
    return await _changed()


@app.delete("/api/game")
async def end_game():
    ctx.session.end_game()
    return await _changed()


@app.post("/api/game/dart")
async def add_dart(body: DartIn):
    ctx.session.manual_dart(body.hit())
    return await _changed()


@app.put("/api/game/dart/{event_index}")
async def correct_dart(event_index: int, body: DartIn):
    ctx.session.correct(event_index, body.hit())
    return await _changed()


@app.post("/api/game/undo")
async def undo():
    ctx.session.undo()
    return await _changed()


@app.post("/api/game/next")
async def next_turn():
    ctx.session.next_turn()
    return await _changed()


@app.get("/api/games")
async def list_games():
    return ctx.storage.games()


@app.get("/api/games/{game_id}")
async def get_game(game_id: int):
    g = ctx.storage.game(game_id)
    if not g:
        raise HTTPException(404, "Spiel nicht gefunden")
    from .games import load_game

    g["view"] = load_game(g["data"]).to_dict()
    del g["data"]
    return g


@app.delete("/api/games/{game_id}")
async def delete_game(game_id: int):
    if ctx.session.game_id == game_id:
        raise HTTPException(400, "Laufendes Spiel zuerst beenden")
    ctx.storage.delete_game(game_id)
    return {"ok": True}


@app.get("/api/stats")
async def stats():
    return {"detections": ctx.storage.detection_stats(), "engine": ctx.engine.status_dict()}


# =========================================================================== cameras

def _source(cid: str):
    src = ctx.sources.get(cid)
    if src is None:
        raise HTTPException(404, f"Kamera {cid} nicht aktiv")
    return src


@app.get("/api/cameras")
async def list_cameras():
    return [ctx.camera_status(c) for c in ctx.camera_configs()]


@app.put("/api/cameras")
async def save_cameras(body: list[CameraIn]):
    if ctx.simulation:
        raise HTTPException(400, "Im Demo-Modus sind die Kameras simuliert")
    ids = set()
    cfgs = []
    for c in body:
        cid = c.id.strip().lower()
        if not CAM_ID_RE.match(cid):
            raise HTTPException(400, f"Ungültige Kamera-ID '{c.id}' (a-z, 0-9, - und _)")
        if cid in ids:
            raise HTTPException(400, f"Kamera-ID '{cid}' doppelt")
        ids.add(cid)
        if not c.url.strip():
            raise HTTPException(400, f"Adresse für Kamera '{cid}' fehlt")
        cfgs.append(CameraConfig(id=cid, name=c.name.strip() or cid.upper(), url=c.url.strip(),
                                 stream_url=c.stream_url.strip(), enabled=c.enabled))
    ctx.save_camera_configs(cfgs)
    await ctx.rebuild_sources()
    return await _changed()


@app.get("/api/cameras/{cid}/snapshot.jpg")
async def snapshot(cid: str, average: int = 3):
    src = _source(cid)
    f = src.latest()
    if f is None:
        raise HTTPException(503, "Noch kein Bild von der Kamera")
    frames = await src.next_frames(max(1, min(average, 8)), f.seq - 1, timeout=2.0) if average > 1 else [f]
    from .detector import average_frames

    img = average_frames([fr.image for fr in frames]) if frames else f.image
    ok, jpg = await asyncio.to_thread(cv2.imencode, ".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return Response(jpg.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/cameras/{cid}/live")
async def live(cid: str, width: int = 640, fps: float = 5.0):
    src = _source(cid)
    width = max(160, min(width, 1600))
    period = 1.0 / max(0.5, min(fps, 15.0))

    async def gen():
        last = -1
        while True:
            f = src.latest()
            if f is not None and f.seq != last:
                last = f.seq
                h, w = f.image.shape[:2]
                img = cv2.resize(f.image, (width, int(h * width / w)), interpolation=cv2.INTER_AREA) if w > width else f.image
                ok, jpg = await asyncio.to_thread(cv2.imencode, ".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
                if ok:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg.tobytes() + b"\r\n"
            await asyncio.sleep(period)

    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


def _network_cam(cid: str) -> NetworkCamera:
    src = _source(cid)
    if not isinstance(src, NetworkCamera):
        raise HTTPException(400, "Simulierte Kamera hat keine Einstellungen")
    return src


async def _cam_call(coro):
    try:
        return await coro
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Kamera nicht erreichbar: {e}")


@app.get("/api/cameras/{cid}/settings")
async def cam_settings(cid: str):
    return await _cam_call(_network_cam(cid).get_settings())


_crop_pauses: set[str] = set()     # cameras whose crop preview paused the detection


@app.post("/api/cameras/{cid}/settings")
async def cam_set_settings(cid: str, values: dict):
    cam = _network_cam(cid)
    pausing = values.get("crop_edit") is True and cid not in _crop_pauses and not ctx.engine.paused
    if pausing:
        # the preview shows the whole sensor field: no detection and no drift tracking on it
        ctx.engine.set_paused(True)
        _crop_pauses.add(cid)
    ok = False
    try:
        result = await _cam_call(cam.set_settings(values))
        ok = True
    finally:
        ending = "crop_edit" in values and values["crop_edit"] is not True
        if cid in _crop_pauses and (ending or (pausing and not ok)):
            _crop_pauses.discard(cid)
            if not _crop_pauses:
                ctx.engine.set_paused(False)
    if "crop_edit" in values or any(k.startswith("crop") for k in values):
        ctx.engine.request_reference("camera")
        await ctx.push_state()
    return result


@app.post("/api/cameras/{cid}/lock")
async def cam_lock(cid: str, body: Toggle):
    return await _cam_call(_network_cam(cid).lock_exposure(body.on))


@app.get("/api/cameras/{cid}/device")
async def cam_device(cid: str):
    return await _cam_call(_network_cam(cid).device_status())


# =========================================================================== calibration

@app.get("/api/calibration/points")
async def cal_points():
    pts = calibration_points(ctx.spec)
    return {"points": {k: list(v) for k, v in pts.items()}, "default_order": list(DEFAULT_CALIBRATION_ORDER),
            "spec": ctx.spec.to_dict()}


@app.get("/api/calibration")
async def get_calibrations():
    return {cid: c.to_dict() for cid, c in ctx.calibrations().items()}


def _optics(cid: str) -> dict:
    """Optical centre and sensor crop of a camera, stored with its calibration."""
    src = ctx.sources.get(cid)
    if not isinstance(src, NetworkCamera):
        return {}
    return {"principal": src.principal, "crop": src.crop}


@app.post("/api/calibration/{cid}/preview")
async def cal_preview(cid: str, body: CalibrationIn):
    try:
        cal = CameraCalibration.from_points(cid, body.image_size, body.points, ctx.spec, **_optics(cid))
    except CalibrationError as e:
        raise HTTPException(400, str(e))
    return cal.to_dict()


@app.put("/api/calibration/{cid}")
async def cal_save(cid: str, body: CalibrationIn):
    if not CAM_ID_RE.match(cid):
        raise HTTPException(400, "Ungültige Kamera-ID")
    try:
        cal = CameraCalibration.from_points(cid, body.image_size, body.points, ctx.spec, **_optics(cid))
    except CalibrationError as e:
        raise HTTPException(400, str(e))
    refine = None
    if body.refine and cid in ctx.sources:
        cal, refine = await ctx.auto_refine(cal)
    ctx.set_calibration(cid, cal)
    ctx.engine.request_reference("calibration")
    await ctx.push_state()
    return {**cal.to_dict(), "refine_result": refine}


@app.post("/api/calibration/{cid}/refine")
async def cal_refine(cid: str):
    """Run the automatic fine adjustment again on the stored calibration (board should be empty)."""
    cal = ctx.calibrations().get(cid)
    if cal is None:
        raise HTTPException(404, "Kamera nicht kalibriert")
    if cid not in ctx.sources:
        raise HTTPException(400, f"Kamera {cid} nicht aktiv")
    new, refine = await ctx.auto_refine(cal)
    if refine and refine.get("accepted"):
        new.tracking = None
        ctx.set_calibration(cid, new)
        ctx.engine.request_reference("calibration")
        await ctx.push_state()
    return {**new.to_dict(), "refine_result": refine}


@app.delete("/api/calibration/{cid}")
async def cal_delete(cid: str):
    ctx.set_calibration(cid, None)
    await ctx.push_state()
    return {"ok": True}


# =========================================================================== engine + settings

@app.post("/api/engine/reference")
async def engine_reference():
    ctx.engine.request_reference()
    return await _changed()


@app.post("/api/engine/pause")
async def engine_pause(body: Toggle):
    ctx.engine.set_paused(body.on)
    return await _changed()


@app.get("/api/settings")
async def get_settings():
    return {"detection": ctx.params.to_dict(), "board": ctx.spec.to_dict(), "simulation": ctx.simulation,
            "defaults": {"detection": DetectionParams().to_dict(), "board": BoardSpec().to_dict()}}


@app.put("/api/settings/detection")
async def put_detection(values: dict):
    ctx.set_params(DetectionParams.from_dict({**ctx.params.to_dict(), **values}))
    return await get_settings()


@app.put("/api/settings/board")
async def put_board(values: dict):
    spec = BoardSpec.from_dict({**ctx.spec.to_dict(), **values})
    if not (0 < spec.bull_inner < spec.bull_outer < spec.triple_inner < spec.triple_outer
            < spec.double_inner < spec.double_outer < 250):
        raise HTTPException(400, "Radien müssen von innen nach außen steigen")
    ctx.set_spec(spec)
    return await get_settings()


@app.put("/api/settings/simulation")
async def put_simulation(body: Toggle):
    await ctx.set_simulation(body.on)
    return await _changed()


# =========================================================================== debug captures

@app.get("/api/captures")
async def captures():
    out = []
    for rec in reversed(ctx.engine.history):
        files = sorted(p.name for p in (ctx.data_dir / "captures").glob(f"{rec.id}_*.jpg") if "_raw" not in p.name)
        out.append({"id": rec.id, "ts": rec.ts, "kind": rec.kind, "located": rec.located,
                    "observations": rec.observations, "cam_info": rec.cam_info, "images": files})
    return out


@app.get("/captures/{name}")
async def capture_file(name: str):
    if not re.match(r"^[\w.-]+\.jpg$", name):
        raise HTTPException(404)
    p = ctx.data_dir / "captures" / name
    if not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg")


# =========================================================================== test recordings

def _rec_call(fn, *args, **kwargs):
    from .recorder import RecordingError

    try:
        return fn(*args, **kwargs)
    except RecordingError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError:
        raise HTTPException(404, "Aufnahme nicht gefunden")


def _label(label: str | None) -> str | None:
    return Hit.parse(label).label if label else None


@app.get("/api/recordings")
async def recordings_list():
    return {"active": ctx.recorder.status(), "recordings": await asyncio.to_thread(ctx.recorder.list)}


@app.post("/api/recordings")
async def recording_start(body: RecordingIn):
    from .recorder import RecordingError

    try:
        status = await ctx.start_recording(body.name, body.notes, body.image_format, body.new_reference)
    except RecordingError as e:
        raise HTTPException(400, str(e))
    return status


@app.post("/api/recordings/current/stop")
async def recording_stop():
    from .recorder import RecordingError

    try:
        return await ctx.stop_recording()
    except RecordingError as e:
        raise HTTPException(400, str(e))


async def _rec_changed(result=None):
    await ctx.broadcast({"type": "recording", "recording": ctx.recorder.status()})
    return {"ok": True, "entry": result, "recording": ctx.recorder.status()}


@app.post("/api/recordings/current/truth")
async def recording_truth(body: TruthIn):
    e = _rec_call(ctx.recorder.add_truth, body.event_id, body.dart, _label(body.label), body.x, body.y)
    return await _rec_changed(e)


@app.post("/api/recordings/current/confirm-all")
async def recording_confirm_all():
    """All detected darts without an answer so far were right."""
    rec = ctx.recorder
    s = _rec_call(rec._require)
    answered = {e.get("event") for e in s.events if e.get("type") == "truth"}
    ids = [e["id"] for e in s.events if e.get("type") == "analysis" and e.get("kind") == "dart"
           and e["id"] not in answered]
    for eid in ids:
        rec.add_truth(eid, True, None, source="confirm_all")
    return await _rec_changed({"confirmed": len(ids)})


@app.post("/api/recordings/current/missed")
async def recording_missed(body: MissedIn):
    e = _rec_call(ctx.recorder.add_missed, _label(body.label), body.x, body.y, body.event_id)
    return await _rec_changed(e)


@app.post("/api/recordings/current/capture")
async def recording_capture():
    """'Dart not detected': analyse the board now, so that the recording holds images of the missed dart."""
    from .recorder import RecordingError

    try:
        item = await ctx.capture_analysis()
        ctx.recorder.mark_late(item["id"])
    except RecordingError as e:
        raise HTTPException(400, str(e))
    return await _rec_changed(ctx.recorder.event_summary(item["id"]))


@app.delete("/api/recordings/current/entries/{uid}")
async def recording_retract(uid: str):
    _rec_call(ctx.recorder.retract, uid)
    return await _rec_changed()


@app.post("/api/recordings/current/condition")
async def recording_condition(body: TextIn):
    _rec_call(ctx.recorder.set_condition, body.text)
    return await _rec_changed()


@app.post("/api/recordings/current/note")
async def recording_note(body: TextIn):
    _rec_call(ctx.recorder.add_note, body.text)
    return await _rec_changed()


@app.get("/api/recordings/{rid}")
async def recording_detail(rid: str, limit: int = 60):
    detail = _rec_call(ctx.recorder.detail, rid)
    detail["events"] = _rec_call(ctx.recorder.events, rid, max(1, min(limit, 2000)))
    return detail


@app.get("/api/recordings/{rid}/events/{event_id}")
async def recording_event(rid: str, event_id: str):
    return await asyncio.to_thread(_rec_call, ctx.recorder.event_detail, rid, event_id)


@app.post("/api/recordings/{rid}/locate")
async def recording_locate(rid: str, body: LocateIn):
    """Board position (mm) and field of a point marked in a camera image of an analysis."""
    return _rec_call(ctx.recorder.locate, rid, body.event_id, body.cam, body.x, body.y, ctx.spec)


@app.get("/api/recordings/{rid}/frames/{image}")
async def recording_frame(rid: str, image: str):
    p = _rec_call(ctx.recorder.image_path, rid, image)
    return FileResponse(p, media_type="image/png" if p.suffix == ".png" else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/recordings/{rid}/export.zip")
async def recording_export(rid: str):
    from starlette.background import BackgroundTask

    path = await asyncio.to_thread(_rec_call, ctx.recorder.export, rid)
    return FileResponse(path, media_type="application/zip", filename=f"dartvision-{rid}.zip",
                        background=BackgroundTask(path.unlink, missing_ok=True))


@app.delete("/api/recordings/{rid}")
async def recording_delete(rid: str):
    await asyncio.to_thread(_rec_call, ctx.recorder.delete, rid)
    return {"ok": True}


# =========================================================================== simulation helpers

def _sim():
    if not ctx.simulation or ctx.sim_world is None:
        raise HTTPException(400, "Nur im Demo-Modus verfügbar")
    return ctx.sim_world


@app.post("/api/sim/throw")
async def sim_throw(body: SimThrow):
    world = _sim()
    x, y = body.x, body.y
    if body.label:
        x, y = _point_for_label(Hit.parse(body.label))
    d = world.throw(x, y)
    return {"x": d.x, "y": d.y}


@app.post("/api/sim/takeout")
async def sim_takeout():
    world = _sim()
    asyncio.create_task(world.takeout())
    return {"ok": True}


@app.get("/api/sim/calibration/{cid}")
async def sim_calibration(cid: str):
    world = _sim()
    if cid not in world.poses:
        raise HTTPException(404)
    return {"image_size": list(world.size), "points": world.calibration_points(cid)}


def _point_for_label(hit: Hit) -> tuple[float, float]:
    import math
    import random

    from .board import segment_center_angle

    s = ctx.spec
    if hit.number == 0:
        a = random.uniform(0, 2 * math.pi)
        return 190 * math.cos(a), 190 * math.sin(a)
    if hit.number == 25:
        r = random.uniform(0, s.bull_inner * 0.7) if hit.multiplier == 2 else (s.bull_inner + s.bull_outer) / 2
        a = random.uniform(0, 2 * math.pi)
        return r * math.cos(a), r * math.sin(a)
    r = {1: random.uniform(s.bull_outer + 8, s.triple_inner - 6), 2: (s.double_inner + s.double_outer) / 2,
         3: (s.triple_inner + s.triple_outer) / 2}[hit.multiplier]
    a = math.radians(segment_center_angle(hit.number) + random.uniform(-5, 5))
    return r * math.cos(a), r * math.sin(a)


# =========================================================================== web app

@app.get("/healthz")
async def health():
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


class RevalidatingStatic(StaticFiles):
    """Static files that the browser must revalidate (ETag), so app updates show up immediately."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/", RevalidatingStatic(directory=WEB_DIR), name="web")
