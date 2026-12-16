"""Network cameras: reads the MJPEG stream of each ESP32 camera and keeps the latest frames."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit, urlunsplit

import cv2
import httpx
import numpy as np

log = logging.getLogger("dartvision.cameras")

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
MAX_BUFFER = 4 * 1024 * 1024


@dataclass
class CameraConfig:
    id: str
    name: str
    url: str                      # control base URL, e.g. http://192.168.178.50
    stream_url: str = ""          # default: same host, port 81, /stream
    enabled: bool = True

    @property
    def effective_stream_url(self) -> str:
        if self.stream_url:
            return self.stream_url
        parts = urlsplit(self.url if "://" in self.url else f"http://{self.url}")
        netloc = parts.hostname or ""
        return urlunsplit((parts.scheme or "http", f"{netloc}:81", "/stream", "", ""))

    @property
    def control_url(self) -> str:
        u = self.url if "://" in self.url else f"http://{self.url}"
        return u.rstrip("/")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["effective_stream_url"] = self.effective_stream_url
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "CameraConfig":
        return cls(id=str(d["id"]), name=str(d.get("name") or d["id"]), url=str(d.get("url", "")),
                   stream_url=str(d.get("stream_url") or ""), enabled=bool(d.get("enabled", True)))


@dataclass
class Frame:
    seq: int
    ts: float
    image: np.ndarray            # BGR
    jpeg: bytes


def crop_signature(settings: dict) -> str:
    """Short text that changes whenever the sensor crop changes ("" = whole image)."""
    if not settings.get("crop") or settings.get("crop_edit"):
        return ""
    keys = ("crop_x", "crop_y", "crop_w", "crop_h")
    try:
        return "{},{},{}x{}@{}".format(*(int(settings[k]) for k in keys), int(settings.get("crop_scale", 100)))
    except (KeyError, TypeError, ValueError):
        return ""


def extract_jpegs(buf: bytearray) -> list[bytes]:
    """Pop all complete JPEG images from the front of a byte buffer (works with any multipart framing)."""
    out = []
    while True:
        start = buf.find(SOI)
        if start < 0:
            # keep a possible half marker
            del buf[:max(0, len(buf) - 1)]
            return out
        end = buf.find(EOI, start + 2)
        if end < 0:
            if start > 0:
                del buf[:start]
            return out
        out.append(bytes(buf[start:end + 2]))
        del buf[:end + 2]


class FrameSource:
    """Interface the detection engine uses; implemented by network cameras and by test doubles."""

    id: str

    def latest(self) -> Frame | None:  # pragma: no cover - interface
        raise NotImplementedError

    async def next_frames(self, n: int, after_seq: int, timeout: float) -> list[Frame]:  # pragma: no cover
        raise NotImplementedError

    @property
    def connected(self) -> bool:  # pragma: no cover
        raise NotImplementedError

    def status(self) -> dict:  # pragma: no cover
        raise NotImplementedError


class NetworkCamera(FrameSource):
    def __init__(self, cfg: CameraConfig, client: httpx.AsyncClient):
        self.cfg = cfg
        self.id = cfg.id
        self.client = client
        self._latest: Frame | None = None
        self._seq = 0
        self._cond = asyncio.Condition()
        self._task: asyncio.Task | None = None
        self._connected = False
        self.last_error = ""
        self._times: deque[float] = deque(maxlen=30)
        self._bytes: deque[tuple[float, int]] = deque(maxlen=60)
        self.reconnects = 0
        self.optics: dict | None = None     # image geometry reported by the DartCam firmware (see update_optics)
        self._optics_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"camera-{self.id}")

    async def stop(self) -> None:
        if self._optics_task and not self._optics_task.done():
            self._optics_task.cancel()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._connected = False

    async def _run(self) -> None:
        backoff = 1.0
        while True:
            try:
                await self._read_stream()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network errors, decode errors ...
                self.last_error = f"{type(e).__name__}: {e}"[:200]
                log.warning("camera %s: %s", self.id, self.last_error)
            self._connected = False
            self.reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.7, 8.0)

    async def _refresh_optics(self) -> None:
        try:
            await self.get_settings()
        except Exception:  # other MJPEG sources have no settings API: keep the defaults
            pass

    def update_optics(self, settings: dict) -> None:
        """Remember the sensor crop and the optical centre from the firmware's /settings answer."""
        if not isinstance(settings, dict) or "out_w" not in settings:
            return
        try:
            w, h = int(settings["out_w"]), int(settings["out_h"])
            cx, cy = float(settings.get("center_x", w / 2)), float(settings.get("center_y", h / 2))
        except (TypeError, ValueError):
            return
        if w <= 0 or h <= 0:
            return
        self.optics = {"size": [w, h], "principal": [cx / w, cy / h],
                       "crop": crop_signature(settings), "crop_edit": bool(settings.get("crop_edit"))}

    @property
    def principal(self) -> tuple[float, float]:
        p = (self.optics or {}).get("principal") or (0.5, 0.5)
        return float(p[0]), float(p[1])

    @property
    def crop(self) -> str:
        return (self.optics or {}).get("crop", "")

    async def _read_stream(self) -> None:
        if self._optics_task is None or self._optics_task.done():
            self._optics_task = asyncio.create_task(self._refresh_optics())
        url = self.cfg.effective_stream_url
        timeout = httpx.Timeout(connect=4.0, read=5.0, write=4.0, pool=4.0)
        async with self.client.stream("GET", url, timeout=timeout) as resp:
            resp.raise_for_status()
            self._connected = True
            self.last_error = ""
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                now = time.monotonic()
                self._bytes.append((now, len(chunk)))
                buf.extend(chunk)
                if len(buf) > MAX_BUFFER:
                    buf.clear()
                for jpg in extract_jpegs(buf):
                    img = await asyncio.to_thread(cv2.imdecode, np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                    if img is None:
                        continue
                    await self._publish(img, jpg)

    async def _publish(self, img: np.ndarray, jpg: bytes) -> None:
        self._seq += 1
        now = time.monotonic()
        self._times.append(now)
        async with self._cond:
            self._latest = Frame(self._seq, now, img, jpg)
            self._cond.notify_all()

    # ------------------------------------------------------------------ FrameSource
    def latest(self) -> Frame | None:
        return self._latest

    async def next_frames(self, n: int, after_seq: int, timeout: float) -> list[Frame]:
        frames: list[Frame] = []
        deadline = time.monotonic() + timeout
        last = after_seq
        while len(frames) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            async with self._cond:
                try:
                    await asyncio.wait_for(self._cond.wait_for(lambda: self._latest is not None and self._latest.seq > last),
                                           remaining)
                except asyncio.TimeoutError:
                    break
                f = self._latest
            frames.append(f)
            last = f.seq
        return frames

    @property
    def connected(self) -> bool:
        return self._connected and self._latest is not None and time.monotonic() - self._latest.ts < 3.0

    @property
    def fps(self) -> float:
        if len(self._times) < 2:
            return 0.0
        span = self._times[-1] - self._times[0]
        return (len(self._times) - 1) / span if span > 0 else 0.0

    @property
    def kbps(self) -> float:
        if len(self._bytes) < 2:
            return 0.0
        span = self._bytes[-1][0] - self._bytes[0][0]
        return sum(b for _, b in self._bytes) / 1024 / span if span > 0 else 0.0

    def status(self) -> dict:
        f = self._latest
        return {
            "id": self.id,
            "name": self.cfg.name,
            "connected": self.connected,
            "fps": round(self.fps, 1),
            "kbps": round(self.kbps, 0),
            "resolution": [int(f.image.shape[1]), int(f.image.shape[0])] if f else None,
            "last_error": self.last_error,
            "reconnects": self.reconnects,
            "crop": self.crop or None,
            "crop_edit": bool((self.optics or {}).get("crop_edit")),
        }

    # ------------------------------------------------------------------ control API of the firmware
    async def get_settings(self) -> dict:
        r = await self.client.get(f"{self.cfg.control_url}/settings", timeout=4.0)
        r.raise_for_status()
        data = r.json()
        self.update_optics(data)
        return data

    async def set_settings(self, values: dict) -> dict:
        r = await self.client.post(f"{self.cfg.control_url}/settings", json=values, timeout=6.0)
        r.raise_for_status()
        data = r.json()
        self.update_optics(data)
        return data

    async def device_status(self) -> dict:
        r = await self.client.get(f"{self.cfg.control_url}/status", timeout=4.0)
        r.raise_for_status()
        return r.json()

    async def lock_exposure(self, lock: bool) -> dict:
        r = await self.client.post(f"{self.cfg.control_url}/lock", json={"lock": lock}, timeout=6.0)
        r.raise_for_status()
        return r.json()
