"""Bring a still image onto the reference image of the empty board.

Every hit shakes the board and whatever the cameras are mounted on. A shift of a single pixel is enough to
make every wire and segment edge look "changed" and to bury the dart. The empty-board reference is also what
the calibration belongs to, so an aligned image fits the calibration again as well.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

from .calibration import CameraCalibration

MIN_POINTS = 30            # matched board features needed to trust the result
MIN_INLIERS = 0.4          # fraction of them that must agree on one movement
MAX_SHIFT = 0.06           # fraction of the image diagonal; more is not a shaken camera
APPLY_PX = 0.04            # smaller movements are not worth resampling the image


@dataclass
class Alignment:
    image: np.ndarray            # the still in the pixel grid of the reference (the input if nothing was done)
    shift_px: float = 0.0        # median movement of the board in the image
    ok: bool = False             # False: the movement could not be measured, image is unchanged


def _local_contrast(img: np.ndarray) -> np.ndarray:
    """Grey image independent of exposure and lighting gradients (8 bit, for optical flow)."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    g = cv2.GaussianBlur(g.astype(np.float32), (0, 0), 1.0)
    small = cv2.resize(g, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
    mean = cv2.GaussianBlur(small, (0, 0), 6.0)
    var = cv2.GaussianBlur(small * small, (0, 0), 6.0) - mean * mean
    size = (g.shape[1], g.shape[0])
    mean = cv2.resize(mean, size, interpolation=cv2.INTER_LINEAR)
    std = cv2.resize(np.sqrt(np.maximum(var, 0.0)), size, interpolation=cv2.INTER_LINEAR)
    return np.clip(128.0 + 48.0 * (g - mean) / (std + 4.0), 0, 255).astype(np.uint8)


def board_mask(calib: CameraCalibration, size: tuple[int, int], radius: float = 172.0) -> np.ndarray:
    """Image area of the flat board surface up to the double ring."""
    a = np.linspace(0, 2 * math.pi, 73)[:-1]
    ring = np.column_stack([radius * np.cos(a), radius * np.sin(a)])
    front = (np.column_stack([ring, np.ones(len(ring))]) @ calib.scaled_H(size).T)[:, 2] > 0
    pts = calib.board_to_image(ring[front], size)
    pts = pts[np.all(np.isfinite(pts), axis=1)]
    mask = np.zeros((size[1], size[0]), np.uint8)
    if len(pts) >= 3:
        pts = np.clip(pts, -4.0 * max(size), 4.0 * max(size)).astype(np.float32)
        cv2.fillConvexPoly(mask, np.round(cv2.convexHull(pts)).astype(np.int32), 255)
    return mask


class Reference:
    """An empty-board still with its features, prepared once and compared with every later still."""

    def __init__(self, image: np.ndarray, calib: CameraCalibration):
        self.image = image
        self.size = (image.shape[1], image.shape[0])
        self.calib = calib
        self._gray = _local_contrast(image)
        pts = cv2.goodFeaturesToTrack(self._gray, 400, 0.02, max(6.0, self.size[0] / 130),
                                      mask=board_mask(calib, self.size), blockSize=5)
        self._pts = pts if pts is not None else np.zeros((0, 1, 2), np.float32)

    def align(self, img: np.ndarray) -> Alignment:
        if img is self.image or img.shape != self.image.shape:
            return Alignment(img, ok=img is self.image)
        if len(self._pts) < MIN_POINTS:
            return Alignment(img)
        cur = _local_contrast(img)
        flow = dict(winSize=(21, 21), maxLevel=3,
                    criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
        q, st1, _ = cv2.calcOpticalFlowPyrLK(self._gray, cur, self._pts, None, **flow)
        back, st2, _ = cv2.calcOpticalFlowPyrLK(cur, self._gray, q, None, **flow)
        p, q, back = (v.reshape(-1, 2) for v in (self._pts, q, back))
        good = (st1.ravel() == 1) & (st2.ravel() == 1) & (np.linalg.norm(back - p, axis=1) < 0.7)
        if np.count_nonzero(good) < MIN_POINTS:
            return Alignment(img)
        p, q = p[good], q[good]
        M, inl = cv2.findHomography(p, q, cv2.RANSAC, 1.0, maxIters=2000, confidence=0.999)
        if M is None:
            return Alignment(img)
        inl = inl.ravel() > 0
        if np.count_nonzero(inl) < MIN_POINTS or inl.mean() < MIN_INLIERS:
            return Alignment(img)
        w, h = self.size
        M, _ = cv2.findHomography(p[inl], q[inl], 0)
        if M is None:
            return Alignment(img)
        shift = np.linalg.norm(cv2.perspectiveTransform(p[inl].reshape(-1, 1, 2).astype(np.float64), M)
                               .reshape(-1, 2) - p[inl], axis=1)
        if float(shift.max()) > MAX_SHIFT * math.hypot(w, h):
            return Alignment(img)
        shift_px = float(np.median(shift))
        if float(shift.max()) < APPLY_PX:
            return Alignment(img, shift_px, True)
        out = cv2.warpPerspective(img, M, (w, h), flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                                  borderMode=cv2.BORDER_REPLICATE)
        return Alignment(out, shift_px, True)
