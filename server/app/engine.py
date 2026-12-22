"""Detection engine: watches all cameras, waits until the board is still, then analyses what changed.

State machine
    WAITING   board is still, nothing happening
    MOTION    something moves in front of the board (dart in flight, vibrating board, a hand)
    ANALYSING board has been still for `settle_ms`: compare against the baseline
    PAUSED    detection switched off (e.g. while calibrating)
Every analysis ends with one of: a dart, a takeout (board empty), a partial removal, or "nothing".
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import cv2
import numpy as np

from .board import DEFAULT_SPEC, BoardSpec
from .calibration import CameraCalibration
from .cameras import Frame, FrameSource
from .detector import (DetectionParams, DartObservation, annotate, average_frames, change_mask, classify_change,
                       motion_score, planar_shadow_pixels, remove_pixels, shadow_view,
                       split_new_and_removed)
from .locate import locate
from .match import View, match_dart
from .register import Reference

log = logging.getLogger("dartvision.engine")

SMALL_WIDTH = 320
TICK_S = 0.04
# A WLAN stream can lag behind the other one: when only some cameras see a change, look again before deciding.
LATE_CAMERA_RETRIES = 3
LATE_CAMERA_WAIT_S = 0.35


@dataclass
class CamState:
    baseline: np.ndarray | None = None       # still frame after the last accepted change
    empty_ref: np.ndarray | None = None      # the board without any dart
    prev_small: np.ndarray | None = None
    prev_seq: int = 0
    roi_small: np.ndarray | None = None
    motion: float = 0.0
    health: dict = field(default_factory=dict)       # image quality of the last empty-board still
    track_fail: int = 0                              # consecutive failed drift checks
    track_message: str = ""
    corrections: int = 0                             # automatic calibration corrections since start
    baseline_id: str = ""                            # ids of the stills above (for recordings / replay)
    empty_id: str = ""
    reference: Reference | None = None               # empty_ref prepared for the alignment
    baseline_aligned: tuple[np.ndarray, np.ndarray] | None = None   # (baseline, the same in the empty_ref grid)

    def aligned(self, img: np.ndarray, calib: CameraCalibration) -> tuple[np.ndarray, np.ndarray, dict]:
        """Baseline and current still, both moved onto the empty-board reference."""
        if self.empty_ref is None or self.empty_ref.shape != img.shape:
            return self.baseline, img, {}
        if self.reference is None or self.reference.image is not self.empty_ref or self.reference.calib is not calib:
            self.reference = Reference(self.empty_ref, calib)
            self.baseline_aligned = None
        if self.baseline_aligned is None or self.baseline_aligned[0] is not self.baseline:
            self.baseline_aligned = (self.baseline, self.reference.align(self.baseline).image)
        al = self.reference.align(img)
        return self.baseline_aligned[1], al.image, {"shift_px": round(al.shift_px, 2), "aligned": al.ok}


@dataclass
class EngineStatus:
    state: str = "waiting"
    darts_on_board: int = 0
    last_analysis_ms: float = 0.0
    last_event: str = ""
    message: str = ""
    analyses: int = 0
    reference_age_s: float = 0.0
    needs_reference: bool = True


@dataclass
class AnalysisRecord:
    id: str
    ts: float
    kind: str                     # dart | takeout | removal | none | disturbance
    located: dict | None = None
    observations: dict = field(default_factory=dict)
    cam_info: dict = field(default_factory=dict)
    tracking: dict = field(default_factory=dict)
    # what the analysis started from (recordings need it to replay the analysis later)
    inputs: dict = field(default_factory=dict)        # cid -> {"image", "baseline", "empty"} still ids
    darts_before: int = 0
    calibrations: dict = field(default_factory=dict)  # cid -> CameraCalibration used
    analysis_ms: float = 0.0


EventCallback = Callable[[dict], Awaitable[None]]


def image_health(img: np.ndarray, roi: np.ndarray | None = None) -> dict:
    """Simple image quality numbers of an empty-board still (shown in the camera view)."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    sel = roi > 0 if roi is not None and roi.shape == gray.shape else np.ones(gray.shape, bool)
    if not sel.any():
        sel = np.ones(gray.shape, bool)
    vals = gray[sel]
    lap = cv2.Laplacian(gray, cv2.CV_32F, ksize=3)
    sharp = float(np.percentile(np.abs(lap[sel]), 99))
    warnings = []
    brightness = float(vals.mean())
    clipped = float(np.mean(vals >= 250))
    dark = float(np.mean(vals <= 8))
    if brightness < 50:
        warnings.append("Bild sehr dunkel – mehr Licht oder Belichtung erhöhen")
    if clipped > 0.02:
        warnings.append("Teile des Boards überbelichtet – Belichtung reduzieren")
    if sharp < 30:
        warnings.append("Bild unscharf – Objektiv scharf stellen")
    return {"brightness": round(brightness, 1), "clipped": round(clipped, 4), "dark": round(dark, 4),
            "sharpness": round(sharp, 1), "warnings": warnings, "ts": time.time()}


class DetectionEngine:
    def __init__(self, sources: dict[str, FrameSource], calibrations: dict[str, CameraCalibration],
                 params: DetectionParams, on_event: EventCallback, capture_dir: Path | None = None,
                 spec: BoardSpec = DEFAULT_SPEC, keep_captures: int = 60, save_raw: bool = True):
        self.sources = sources
        self.calibrations = calibrations
        self.params = params
        self.on_event = on_event
        self.capture_dir = capture_dir
        self.spec = spec
        self.keep_captures = keep_captures
        self.save_raw = save_raw
        self.cams: dict[str, CamState] = {cid: CamState() for cid in sources}
        self.status = EngineStatus()
        self.paused = False
        self._last_motion = 0.0
        self._task: asyncio.Task | None = None
        self._reference_ts = 0.0
        self._force_reference = False
        self._force_analysis = False
        self._lock = asyncio.Lock()
        self._disturbance_streak = 0
        self._init_pending = False
        self._started_at = time.monotonic()
        self.history: list[AnalysisRecord] = []
        self.tracking_enabled = True
        # synchronous observers of every reference / analysis (e.g. the recorder); called on the event loop,
        # must not block. They receive the still images, which are never modified in place.
        self.observers: list[Callable[[dict], None]] = []
        self._reference_reason = "start"

    # ------------------------------------------------------------------ configuration
    def update_sources(self, sources: dict[str, FrameSource]) -> None:
        self.sources = sources
        for cid in sources:
            self.cams.setdefault(cid, CamState())
        for cid in list(self.cams):
            if cid not in sources:
                del self.cams[cid]

    def update_calibration(self, cid: str, calib: CameraCalibration | None) -> None:
        if calib is None:
            self.calibrations.pop(cid, None)
        else:
            self.calibrations[cid] = calib
        if cid in self.cams:
            self.cams[cid].roi_small = None

    def active_cams(self) -> list[str]:
        return [cid for cid, src in self.sources.items() if cid in self.calibrations and src.connected]

    # ------------------------------------------------------------------ public control
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._started_at = time.monotonic()
            self._task = asyncio.create_task(self._loop(), name="detection-engine")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        self.status.state = "paused" if paused else "waiting"

    def request_reference(self, reason: str = "manual") -> None:
        """Next still image is taken as the empty board (user confirmed the board is empty)."""
        self._force_reference = True
        self._reference_reason = reason
        self._last_motion = time.monotonic()
        self.status.state = "motion"

    def request_analysis(self) -> None:
        """Analyse the current stills as soon as the board is still, even without detected motion
        (e.g. the user says a dart was not detected)."""
        self._force_analysis = True

    # ------------------------------------------------------------------ main loop
    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("engine tick failed")
                await asyncio.sleep(0.5)
            await asyncio.sleep(TICK_S)

    async def _tick(self) -> None:
        if self.paused:
            return
        active = self.active_cams()
        if not active:
            self.status.state = "waiting"
            self.status.message = "Keine kalibrierte Kamera verbunden"
            return
        now = time.monotonic()
        moved = False
        for cid in active:
            f = self.sources[cid].latest()
            st = self.cams[cid]
            if f is None or f.seq == st.prev_seq:
                continue
            small = self._small_gray(f.image)
            if st.roi_small is None or st.roi_small.shape != small.shape:
                st.roi_small = cv2.resize(self.calibrations[cid].roi_mask((f.image.shape[1], f.image.shape[0])),
                                          (small.shape[1], small.shape[0]), interpolation=cv2.INTER_NEAREST)
            if st.prev_small is not None and st.prev_small.shape == small.shape:
                st.motion = motion_score(st.prev_small, small, st.roi_small, self.params.motion_pixel_diff)
                if st.motion > self.params.motion_fraction:
                    moved = True
            st.prev_small = small
            st.prev_seq = f.seq
        uninitialised = [cid for cid in active if self.cams[cid].baseline is None]
        if uninitialised:
            nobody_ready = all(st.baseline is None for st in self.cams.values())
            if nobody_ready:
                # first start: wait (max. 5 s) for all cameras, then take the board as empty reference
                waiting_for_others = len(active) < len(self.sources) and now - self._started_at < 5.0
                if not waiting_for_others:
                    self._force_reference = True
                    self._reference_reason = "start"
            else:
                self._init_pending = True           # a camera (re)connected later: initialise only that one
        if moved:
            self._last_motion = now
            if self.status.state != "motion":
                self.status.state = "motion"
                await self._emit({"type": "engine", "state": "motion"})
            return
        if self.status.state == "motion" or self._force_reference or self._init_pending or self._force_analysis:
            if (now - self._last_motion) * 1000 >= self.params.settle_ms:
                self._init_pending = False
                self._force_analysis = False
                self.status.state = "analysing"
                async with self._lock:
                    await self._analyse(active)
                if self.status.state == "analysing":
                    self.status.state = "waiting"
                await self._emit({"type": "engine", "state": self.status.state})

    @staticmethod
    def _small_gray(img: np.ndarray) -> np.ndarray:
        h, w = img.shape[:2]
        small = cv2.resize(img, (SMALL_WIDTH, max(1, int(h * SMALL_WIDTH / w))), interpolation=cv2.INTER_AREA)
        g = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        return cv2.GaussianBlur(g, (3, 3), 0)

    # ------------------------------------------------------------------ analysis
    async def _grab_still(self, cids: list[str], n: int = 2) -> dict[str, np.ndarray]:
        async def one(cid):
            src = self.sources[cid]
            f = src.latest()
            frames: list[Frame] = await src.next_frames(n, f.seq if f else 0, timeout=1.5)
            if not frames and f is not None:
                frames = [f]
            return cid, frames

        out = {}
        for cid, frames in await asyncio.gather(*(one(c) for c in cids)):
            if frames:
                out[cid] = average_frames([fr.image for fr in frames])
        return out

    async def _analyse(self, cids: list[str]) -> None:
        t0 = time.perf_counter()
        stills = await self._grab_still(cids)
        if not stills:
            return
        if self._force_reference:
            self._force_reference = False
            ref_id = "ref-" + time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
            ids = {cid: f"{ref_id}_{cid}" for cid in stills}
            calibs = {cid: self.calibrations[cid] for cid in stills if cid in self.calibrations}
            darts_before = self.status.darts_on_board
            tracked = await asyncio.to_thread(self.set_reference_sync, stills, ids)
            self._notify({"type": "reference", "id": ref_id, "ts": time.time(), "reason": self._reference_reason,
                          "stills": stills, "ids": ids, "calibrations": calibs, "darts_before": darts_before,
                          "tracking": tracked})
            if tracked:
                await self._emit({"type": "tracking", "cameras": tracked})
            self.status.darts_on_board = 0
            self.status.needs_reference = False
            self.status.last_event = "reference"
            await self._emit({"type": "reference"})
            return
        record = None
        for _ in range(LATE_CAMERA_RETRIES):
            record = await asyncio.to_thread(self._analyse_sync, stills, None, True)
            if record is not None:
                break
            await asyncio.sleep(LATE_CAMERA_WAIT_S)
            stills = await self._grab_still(cids) or stills
        if record is None:
            record = await asyncio.to_thread(self._analyse_sync, stills)
        self.status.analyses += 1
        self.status.last_analysis_ms = (time.perf_counter() - t0) * 1000
        record.analysis_ms = self.status.last_analysis_ms
        self.status.last_event = record.kind
        self.history.append(record)
        self.history = self.history[-self.keep_captures:]
        self._notify({"type": "analysis", "record": record, "stills": stills})
        if record.kind == "dart":
            self.status.darts_on_board += 1
            await self._emit({"type": "dart", "id": record.id, "located": record.located,
                              "observations": record.observations, "ts": record.ts})
        elif record.kind == "takeout":
            self.status.darts_on_board = 0
            await self._emit({"type": "takeout", "id": record.id})
        elif record.kind == "removal":
            self.status.darts_on_board = max(0, self.status.darts_on_board - 1)
            await self._emit({"type": "removal", "id": record.id})
        elif record.kind == "disturbance":
            await self._emit({"type": "disturbance", "id": record.id, "info": record.cam_info})
        elif record.kind == "undetected":
            await self._emit({"type": "undetected", "id": record.id, "info": record.cam_info})
        if record.tracking:
            await self._emit({"type": "tracking", "cameras": record.tracking})

    def _notify(self, ev: dict) -> None:
        for fn in list(self.observers):
            try:
                fn(ev)
            except Exception:
                log.exception("engine observer failed")

    def set_reference_sync(self, stills: dict[str, np.ndarray], ids: dict[str, str] | None = None) -> dict:
        """Take the current stills as the empty board; check image quality and follow camera movements."""
        for cid, img in stills.items():
            st = self.cams[cid]
            st.baseline = img
            st.empty_ref = img
            st.baseline_id = st.empty_id = (ids or {}).get(cid, "")
        self._reference_ts = time.time()
        return self.check_empty_board(stills)

    # ------------------------------------------------------------------ empty board: health + drift tracking
    def check_empty_board(self, stills: dict[str, np.ndarray]) -> dict:
        """Run on images of the empty board. Returns {cid: tracking info} for corrected calibrations."""
        out = {}
        for cid, img in stills.items():
            calib = self.calibrations.get(cid)
            if calib is None or cid not in self.cams:
                continue
            st = self.cams[cid]
            st.health = image_health(img, calib.roi_mask((img.shape[1], img.shape[0])))
            if self.tracking_enabled and self.params.auto_tracking:
                info = self._track(cid, calib, img)
                if info:
                    out[cid] = info
        return out

    def _track(self, cid: str, calib: CameraCalibration, img: np.ndarray) -> dict | None:
        from .autocal import refine_calibration

        st = self.cams[cid]
        try:
            res = refine_calibration(calib, img, self.spec, estimate_distortion=False, search_px=16.0,
                                     max_shift_px=40.0, max_click_rms_px=80.0)
        except Exception:
            log.exception("drift tracking failed for %s", cid)
            return None
        st.health["edge_points"] = res.edge_points
        st.health["edge_rms_px"] = round(res.rms_px, 2) if res.rms_px == res.rms_px else None
        if not res.accepted:
            st.track_fail += 1
            st.track_message = res.message
            return None
        st.track_fail = 0
        st.track_message = ""
        if res.shift_px < 0.3 and res.max_shift_px < 0.8:
            return None                                   # nothing moved
        new = res.calibration
        new.refine = calib.refine
        st.corrections += 1
        prev_total = (calib.tracking or {}).get("total_px", 0.0)
        new.tracking = {"ts": time.time(), "shift_px": round(res.shift_px, 2), "max_shift_px": round(res.max_shift_px, 2),
                        "edge_points": res.edge_points, "rms_px": round(res.rms_px, 2),
                        "count": int((calib.tracking or {}).get("count", 0)) + 1,
                        "total_px": round(prev_total + res.shift_px, 2)}
        self.update_calibration(cid, new)
        log.info("camera %s moved by %.1f px (max %.1f): calibration corrected", cid, res.shift_px, res.max_shift_px)
        return {"shift_px": new.tracking["shift_px"], "max_shift_px": new.tracking["max_shift_px"],
                "calibration": new.to_dict()}

    def _analyse_sync(self, stills: dict[str, np.ndarray], ids: dict[str, str] | None = None,
                      all_cameras: bool = False) -> AnalysisRecord | None:
        """all_cameras: return None (and change nothing) if only some of the cameras see a change."""
        p = self.params
        rec = AnalysisRecord(id=time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4], ts=time.time(), kind="none")
        ids = ids or {cid: f"{rec.id}_{cid}" for cid in stills}
        rec.darts_before = self.status.darts_on_board
        for cid in stills:
            st = self.cams[cid]
            rec.inputs[cid] = {"image": ids[cid], "baseline": st.baseline_id if st.baseline is not None else "",
                               "empty": st.empty_id if st.empty_ref is not None else ""}
            if cid in self.calibrations:
                rec.calibrations[cid] = self.calibrations[cid]
        empty_votes, change_votes, removal_votes = 0, 0, 0
        observations: list[tuple[DartObservation, CameraCalibration, tuple[int, int]]] = []
        debug: dict[str, tuple] = {}
        pending: dict[str, dict] = {}
        for cid, img in stills.items():
            st = self.cams[cid]
            calib = self.calibrations[cid]
            size = (img.shape[1], img.shape[0])
            roi = calib.roi_mask(size)
            if st.baseline is None or st.baseline.shape != img.shape:
                st.baseline = img
                st.empty_ref = img
                st.baseline_id = st.empty_id = ids[cid]
                continue
            base, moved = st.baseline, {}
            if p.align_frames:
                base, img, moved = st.aligned(img, calib)
            cm_base = change_mask(base, img, roi, p)
            cm_empty = change_mask(st.empty_ref, img, roi, p) if st.empty_ref is not None else cm_base
            info = {**moved, "changed": round(cm_base.fraction, 5), "vs_empty": round(cm_empty.fraction, 5),
                    "class": classify_change(cm_base, img.shape, p)}
            rec.cam_info[cid] = info
            if cm_empty.fraction < p.empty_fraction:
                empty_votes += 1
            if info["class"] == "none":
                debug[cid] = (img, cm_base, None, calib)
                continue
            change_votes += 1
            new, removed = split_new_and_removed(cm_base, cm_empty)
            pending[cid] = {"img": img, "base": base, "calib": calib, "size": size, "roi": roi, "cm_base": cm_base,
                            "new": new, "removed": removed, "info": info,
                            "old": (cm_empty.mask > 0) & (cm_base.mask == 0)}

        if all_cameras and pending and len(pending) < len(rec.cam_info):
            return None

        # shadows of the new dart: on the board surface, so they line up between the cameras
        if p.shadow_suppression and len(pending) >= 2:
            views = {cid: shadow_view(cid, d["calib"], d["base"], d["img"], d["cm_base"], d["roi"],
                                      p.normalize_light) for cid, d in pending.items()}
            for cid, d in pending.items():
                drop = planar_shadow_pixels(views[cid], [v for k, v in views.items() if k != cid])
                drop &= d["new"].mask > 0
                if drop.any():
                    d["info"]["shadow_px"] = int(np.count_nonzero(drop))
                    d["new"] = remove_pixels(d["new"], drop)

        limit = {cid: p.max_dart_area * d["size"][0] * d["size"][1] for cid, d in pending.items()}
        found = {o.cam_id: o for o in match_dart([
            View(cid, d["calib"], d["new"].mask, d["old"]) for cid, d in pending.items()
            if 12 <= np.count_nonzero(d["new"].mask) <= limit[cid]])}
        for cid, d in pending.items():
            new, removed, info, calib, img = d["new"], d["removed"], d["info"], d["calib"], d["img"]
            obs = found.get(cid)
            info["new_px"] = int(np.count_nonzero(new.mask))
            info["removed_px"] = int(np.count_nonzero(removed.mask))
            if obs is not None:
                observations.append((obs, calib, d["size"]))
                rec.observations[cid] = obs.to_dict()
            elif info["removed_px"] > max(200, 2 * info["new_px"]):
                removal_votes += 1
            debug[cid] = (img, new if obs is not None else d["cm_base"], obs, calib)

        n = len(stills)
        if self.status.darts_on_board > 0 and empty_votes == n and n > 0:
            rec.kind = "takeout"
        elif observations:
            loc = locate(observations, self.spec)
            if loc is not None:
                rec.kind = "dart"
                rec.located = loc.to_dict()
            else:
                rec.kind = "undetected"
        elif removal_votes > 0 and removal_votes >= change_votes / 2:
            rec.kind = "takeout" if empty_votes == n else "removal"
        elif change_votes > 0:
            rec.kind = "disturbance"

        # update references: after a dart/takeout/removal the current still is the new baseline.
        # After a disturbance (e.g. a hand still in view) the old baseline is kept once so that
        # nothing gets lost; if the same disturbance is still there next time it becomes the new
        # normal. Small drift without any change is absorbed.
        self._disturbance_streak = self._disturbance_streak + 1 if rec.kind == "disturbance" else 0
        if rec.kind != "disturbance" or self._disturbance_streak >= 2:
            for cid, img in stills.items():
                self.cams[cid].baseline = img
                self.cams[cid].baseline_id = ids[cid]
                if rec.kind == "takeout" or (empty_votes == n and self.status.darts_on_board == 0):
                    self.cams[cid].empty_ref = img
                    self.cams[cid].empty_id = ids[cid]
        if rec.kind == "takeout":
            self._reference_ts = time.time()
            rec.tracking = self.check_empty_board(stills)

        self._save_debug(rec, debug)
        return rec

    # ------------------------------------------------------------------ debug captures
    def _save_debug(self, rec: AnalysisRecord, debug: dict) -> None:
        if self.capture_dir is None or rec.kind == "none":
            return
        try:
            self.capture_dir.mkdir(parents=True, exist_ok=True)
            label = rec.kind
            if rec.located:
                label = f"{rec.located['hit']['label']}  {rec.located['confidence'] * 100:.0f}%"
            for cid, (img, cm, obs, calib) in debug.items():
                ann = annotate(img, cm, obs, calib, f"{cid}: {label}")
                cv2.imwrite(str(self.capture_dir / f"{rec.id}_{cid}.jpg"), ann, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if self.save_raw:
                    cv2.imwrite(str(self.capture_dir / f"{rec.id}_{cid}_raw.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 95])
            self._prune_captures()
        except Exception:
            log.exception("could not save debug capture")

    def _prune_captures(self) -> None:
        files = sorted(self.capture_dir.glob("*.jpg"))
        ids = sorted({f.name.split("_")[0] for f in files})
        for old in ids[:-self.keep_captures]:
            for f in self.capture_dir.glob(f"{old}_*.jpg"):
                f.unlink(missing_ok=True)

    # ------------------------------------------------------------------ status
    def status_dict(self) -> dict:
        s = self.status
        return {
            "state": s.state, "darts_on_board": s.darts_on_board, "last_analysis_ms": round(s.last_analysis_ms, 1),
            "last_event": s.last_event, "message": s.message, "analyses": s.analyses,
            "needs_reference": s.needs_reference, "paused": self.paused,
            "reference_age_s": round(time.time() - self._reference_ts, 0) if self._reference_ts else None,
            "cameras": {cid: {"motion": round(st.motion, 4), "calibrated": cid in self.calibrations,
                              "has_reference": st.empty_ref is not None, "health": st.health,
                              "calibration_warning": st.track_message if st.track_fail >= 2 else "",
                              "corrections": st.corrections} for cid, st in self.cams.items()},
        }

    async def _emit(self, ev: dict) -> None:
        try:
            await self.on_event(ev)
        except Exception:
            log.exception("event handler failed")
