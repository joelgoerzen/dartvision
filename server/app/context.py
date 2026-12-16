"""Application wiring: storage, cameras, detection engine, game session and live clients."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

import httpx
import numpy as np
from fastapi import WebSocket

from . import __version__
from .board import BoardSpec
from .calibration import CameraCalibration
from .cameras import CameraConfig, FrameSource, NetworkCamera
from .detector import DetectionParams
from .engine import DetectionEngine
from .recorder import Recorder
from .session import GameSession
from .storage import Storage

log = logging.getLogger("dartvision")


class AppContext:
    def __init__(self, data_dir: Path, simulation: bool | None = None):
        self.data_dir = data_dir
        self.storage = Storage(data_dir / "dartvision.db")
        # explicit argument / env var wins, otherwise the switch in the app
        self.simulation = bool(self.storage.get("simulation", False)) if simulation is None else simulation
        self.session = GameSession(self.storage)
        self.http = httpx.AsyncClient(follow_redirects=True)
        self.sources: dict[str, FrameSource] = {}
        self.clients: set[WebSocket] = set()
        self.sim_world = None  # type: ignore[assignment]
        self.spec = BoardSpec.from_dict(self.storage.get("board_spec"))
        self.params = DetectionParams.from_dict(self.storage.get("detection_params"))
        self.engine = DetectionEngine({}, {}, self.params, self.on_engine_event,
                                      capture_dir=data_dir / "captures", spec=self.spec)
        self.recorder = Recorder(data_dir, __version__,
                                 on_active_change=lambda rid: self.storage.set("active_recording", rid))
        self.engine.observers.append(self.recorder.on_engine)
        self.session.truth_hook = self.recorder.game_truth
        self._status_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        for cid, data in self.storage.calibrations().items():
            try:
                self.engine.update_calibration(cid, CameraCalibration.from_dict(data))
            except Exception:
                log.exception("invalid calibration for %s ignored", cid)
        if self.simulation:
            self._setup_simulation()
        rid = self.storage.get("active_recording")
        if rid and not self.recorder.resume(rid):
            self.storage.set("active_recording", None)
        await self.rebuild_sources()
        self.engine.start()
        self._status_task = asyncio.create_task(self._status_loop())
        log.info("DartVision %s started (simulation=%s, data=%s)", __version__, self.simulation, self.data_dir)

    async def stop(self) -> None:
        if self._status_task:
            self._status_task.cancel()
        await self.engine.stop()
        await asyncio.to_thread(self.recorder.close)   # write what is queued; the recording stays active
        for src in self.sources.values():
            await src.stop()  # type: ignore[attr-defined]
        await self.http.aclose()
        self.storage.close()

    def _setup_simulation(self) -> None:
        from .simcam import SimWorld
        from .simulation import DEFAULT_SIM_CAMERAS

        if self.sim_world is None:
            self.sim_world = SimWorld(cameras={f"sim-{k}": v for k, v in DEFAULT_SIM_CAMERAS.items()})
        existing = self.storage.calibrations()
        rng = np.random.default_rng(0)
        for cid in self.sim_world.poses:
            if cid in existing:
                continue
            # pre-calibrate with realistic click noise so the demo is playable right away
            pts = self.sim_world.calibration_points(cid)
            for p in pts:
                p["x"] += float(rng.normal(0, 0.7))
                p["y"] += float(rng.normal(0, 0.7))
            cal = CameraCalibration.from_points(cid, self.sim_world.size, pts, self.spec)
            self.storage.save_calibration(cid, cal.to_dict())
            self.engine.update_calibration(cid, cal)

    async def set_simulation(self, on: bool) -> None:
        if on == self.simulation:
            return
        self.simulation = on
        self.storage.set("simulation", on)
        if on:
            self._setup_simulation()
        await self.rebuild_sources()
        self.engine.request_reference("demo")

    # ------------------------------------------------------------------ cameras
    def camera_configs(self) -> list[CameraConfig]:
        if self.simulation:
            return [CameraConfig(id=cid, name=f"Simulation {cid.upper()}", url="sim://", enabled=True)
                    for cid in self.sim_world.poses]
        return [CameraConfig.from_dict(d) for d in self.storage.get("cameras", [])]

    def save_camera_configs(self, cfgs: list[CameraConfig]) -> None:
        self.storage.set("cameras", [{"id": c.id, "name": c.name, "url": c.url, "stream_url": c.stream_url,
                                      "enabled": c.enabled} for c in cfgs])

    async def rebuild_sources(self) -> None:
        for src in self.sources.values():
            await src.stop()  # type: ignore[attr-defined]
        self.sources = {}
        for cfg in self.camera_configs():
            if not cfg.enabled:
                continue
            if self.simulation:
                from .simcam import SimulatedCamera

                src = SimulatedCamera(self.sim_world, cfg.id, fps=8.0)
            else:
                src = NetworkCamera(cfg, self.http)
            src.start()  # type: ignore[attr-defined]
            self.sources[cfg.id] = src
        self.engine.update_sources(self.sources)

    def calibrations(self) -> dict[str, CameraCalibration]:
        return dict(self.engine.calibrations)

    def set_calibration(self, cid: str, cal: CameraCalibration | None) -> None:
        if cal is None:
            self.storage.delete_calibration(cid)
        else:
            self.storage.save_calibration(cid, cal.to_dict())
        self.engine.update_calibration(cid, cal)

    async def still_image(self, cid: str, frames: int = 4) -> np.ndarray | None:
        """Average of a few fresh frames of one camera (less noise for calibration)."""
        from .detector import average_frames

        src = self.sources.get(cid)
        if src is None:
            return None
        f = src.latest()
        if f is None:
            return None
        got = await src.next_frames(frames, f.seq - 1, timeout=2.5)
        imgs = [fr.image for fr in got] or [f.image]
        return average_frames(imgs)

    async def auto_refine(self, cal: CameraCalibration) -> tuple[CameraCalibration, dict | None]:
        """Automatic edge refinement of a (clicked) calibration on the current camera image."""
        from .autocal import calibrate_with_image

        img = await self.still_image(cal.cam_id)
        if img is None:
            return cal, {"accepted": False, "message": "Kein Kamerabild für die Auto-Feinjustierung"}
        new, res = await asyncio.to_thread(calibrate_with_image, cal, img, self.spec)
        return new, (res.summary() if res else None)

    def set_params(self, params: DetectionParams) -> None:
        self.params = params
        self.engine.params = params
        self.storage.set("detection_params", params.to_dict())
        self.recorder.on_params(params.to_dict())

    # ------------------------------------------------------------------ test recordings
    async def start_recording(self, name: str, notes: str = "", image_format: str = "jpg",
                              new_reference: bool = True) -> dict:
        cams = []
        for cfg in self.camera_configs():
            st = self.camera_status(cfg)
            # no addresses (local network, maybe passwords) in a file that is meant to be shared
            info = {k: v for k, v in st.items() if k not in ("url", "stream_url", "effective_stream_url", "last_error")}
            src = self.sources.get(cfg.id)
            if isinstance(src, NetworkCamera):
                try:
                    info["settings"] = await asyncio.wait_for(src.get_settings(), timeout=2.0)
                except Exception:
                    info["settings"] = None
            cams.append(info)
        context = {"board_spec": self.spec.to_dict(), "params": self.params.to_dict(), "cameras": cams,
                   "simulation": self.simulation}
        # the engine's current references: the first analyses of the recording compare against them
        initial = {}
        for st in self.engine.cams.values():
            if st.baseline is not None and st.baseline_id:
                initial[st.baseline_id] = st.baseline
            if st.empty_ref is not None and st.empty_id:
                initial[st.empty_id] = st.empty_ref
        status = self.recorder.start(name, notes, image_format, context, initial)
        if new_reference:
            self.engine.request_reference("recording")
        await self.push_state()
        return status

    async def capture_analysis(self, timeout: float = 8.0) -> dict:
        """Force an analysis now and return its recorded event (frames that show a missed dart)."""
        from .recorder import RecordingError

        self.recorder._require()
        if self.engine.paused:
            raise RecordingError("Erkennung ist pausiert")
        if not self.engine.active_cams():
            raise RecordingError("Keine kalibrierte Kamera verbunden")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()

        def watch(ev: dict) -> None:
            if ev["type"] == "analysis" and not fut.done():
                fut.set_result(ev["record"].id)

        self.engine.observers.append(watch)
        try:
            self.engine.request_analysis()
            try:
                eid = await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                raise RecordingError("Keine Analyse möglich – ist noch Bewegung vor dem Board?")
        finally:
            self.engine.observers.remove(watch)
        return self.recorder.event_summary(eid)

    async def stop_recording(self, reason: str = "") -> dict:
        rid = self.recorder.stop(reason)
        await asyncio.to_thread(self.recorder.flush)
        await self.push_state()
        return self.recorder.detail(rid)

    def set_spec(self, spec: BoardSpec) -> None:
        self.spec = spec
        self.engine.spec = spec
        self.storage.set("board_spec", spec.to_dict())
        self.recorder.on_board_spec(spec.to_dict())

    # ------------------------------------------------------------------ live updates
    def full_state(self) -> dict:
        return {
            "version": __version__,
            "simulation": self.simulation,
            "session": self.session.state(),
            "engine": self.engine.status_dict(),
            "cameras": [self.camera_status(c) for c in self.camera_configs()],
            "recording": self.recorder.status(),
        }

    def camera_status(self, cfg: CameraConfig) -> dict:
        src = self.sources.get(cfg.id)
        st = src.status() if src else {"id": cfg.id, "connected": False}
        cal = self.engine.calibrations.get(cfg.id)
        eng = self.engine.status_dict()["cameras"].get(cfg.id, {}) if cfg.id in self.engine.cams else {}
        warning = eng.get("calibration_warning", "")
        optics = getattr(src, "optics", None)
        if cal is not None and optics and not optics.get("crop_edit") and optics.get("crop", "") != cal.crop:
            warning = "Der Bildausschnitt der Kamera wurde seit der Kalibrierung geändert: bitte neu kalibrieren."
        return {**cfg.to_dict(), **st, "name": cfg.name, "calibrated": cal is not None,
                "calibration_rms_px": round(cal.rms_px, 2) if cal else None,
                "auto_refined": bool(cal and cal.refine and cal.refine.get("accepted")),
                "edge_rms_px": (cal.refine or {}).get("rms_px") if cal else None,
                "distortion_k1": round(cal.dist[0], 4) if cal else None,
                "tracking": cal.tracking if cal else None,
                "health": eng.get("health") or {},
                "calibration_warning": warning}

    async def broadcast(self, msg: dict) -> None:
        if not self.clients:
            return
        data = json.dumps(msg, default=_json_default)
        dead = []
        for ws in list(self.clients):
            try:
                await asyncio.wait_for(ws.send_text(data), timeout=2.0)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def push_state(self) -> None:
        await self.broadcast({"type": "state", **self.full_state()})

    async def on_engine_event(self, ev: dict) -> None:
        kind = ev["type"]
        if kind == "dart":
            result = self.session.on_detected_dart(ev)
            await self.broadcast({"type": "detection", "located": ev["located"], "id": ev["id"], "result": result})
            await self.push_state()
        elif kind == "takeout":
            self.session.on_takeout()
            await self.broadcast({"type": "takeout"})
            await self.push_state()
        elif kind == "tracking":
            moved = {}
            for cid, info in ev["cameras"].items():
                cal = self.engine.calibrations.get(cid)
                if cal is not None:
                    self.storage.save_calibration(cid, cal.to_dict())
                moved[cid] = {"shift_px": info["shift_px"], "max_shift_px": info["max_shift_px"]}
            await self.broadcast({"type": "tracking", "cameras": moved})
            await self.push_state()
        elif kind in ("removal", "disturbance", "undetected", "reference"):
            await self.broadcast({"type": kind, **{k: v for k, v in ev.items() if k != "type"}})
            await self.push_state()
        elif kind == "engine":
            await self.broadcast({"type": "engine", "engine": self.engine.status_dict()})

    async def _status_loop(self) -> None:
        while True:
            await asyncio.sleep(2.0)
            try:
                await self.broadcast({"type": "engine", "engine": self.engine.status_dict(),
                                      "cameras": [self.camera_status(c) for c in self.camera_configs()],
                                      "recording": self.recorder.status()})
            except Exception:
                log.exception("status broadcast failed")


def _json_default(o):
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(f"not serialisable: {type(o)}")


def context_from_env() -> AppContext:
    data_dir = Path(os.environ.get("DV_DATA_DIR", "/data" if Path("/data").exists() else "./data")).resolve()
    env = os.environ.get("DV_SIMULATION", "").lower()
    simulation = True if env in ("1", "true", "yes", "on") else (False if env in ("0", "false", "no", "off") else None)
    return AppContext(data_dir, simulation)
