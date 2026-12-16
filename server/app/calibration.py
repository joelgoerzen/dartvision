"""Per-camera calibration: clicked reference points -> homography, camera pose and region of interest."""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

from .board import DEFAULT_SPEC, BoardSpec, calibration_points
from .geometry import (CameraPose, HomographyFit, apply_h, board_region_polygon, distort_points, fit_homography,
                       has_distortion, pose_from_homography, undistort_points)


class CalibrationError(ValueError):
    pass


@dataclass
class CameraCalibration:
    cam_id: str
    image_size: tuple[int, int]
    points: list[dict]                       # [{"name": "D20|1", "x": px, "y": px}, ...]
    H: np.ndarray                            # board mm -> undistorted image px
    pose: CameraPose
    rms_px: float
    max_px: float
    residuals: dict[str, float] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    dist: tuple[float, float] = (0.0, 0.0)  # radial lens distortion (k1, k2), see geometry.distort_points
    refine: dict | None = None               # result of the automatic edge refinement (autocal)
    tracking: dict | None = None             # last automatic drift correction
    principal: tuple[float, float] = (0.5, 0.5)  # optical centre as a fraction of the image size
    crop: str = ""                           # sensor crop of the camera when calibrated ("" = none)
    _roi_cache: np.ndarray | None = field(default=None, repr=False, compare=False)
    _roi_cache_size: tuple[int, int] | None = field(default=None, repr=False, compare=False)

    # ------------------------------------------------------------------ construction
    @classmethod
    def from_points(cls, cam_id: str, image_size: tuple[int, int], points: list[dict],
                    spec: BoardSpec = DEFAULT_SPEC, principal=(0.5, 0.5), crop: str = "") -> "CameraCalibration":
        ref = calibration_points(spec)
        clean = []
        seen = set()
        for p in points:
            name = str(p["name"])
            if name not in ref:
                raise CalibrationError(f"Unbekannter Kalibrierpunkt: {name}")
            if name in seen:
                raise CalibrationError(f"Punkt doppelt gesetzt: {name}")
            seen.add(name)
            clean.append({"name": name, "x": float(p["x"]), "y": float(p["y"])})
        if len(clean) < 4:
            raise CalibrationError("Mindestens 4 Punkte setzen")
        board = np.array([ref[p["name"]] for p in clean])
        img = np.array([[p["x"], p["y"]] for p in clean])
        # a homography needs 4 points of which no 3 are collinear on the board
        if _max_triangle_area(board) < 200.0:
            raise CalibrationError("Punkte liegen (fast) auf einer Linie, bitte weiter verteilte Punkte wählen")
        try:
            fit: HomographyFit = fit_homography(board, img)
        except ValueError as e:
            raise CalibrationError(str(e)) from e
        principal = (float(principal[0]), float(principal[1]))
        pose = pose_from_homography(fit.H, image_size, principal=principal)
        warnings = []
        if pose.mirrored:
            warnings.append("Das Bild scheint gespiegelt zu sein (in den Kamera-Einstellungen 'Spiegeln' umschalten).")
        if not pose.focal_estimated:
            warnings.append("Brennweite nicht eindeutig bestimmbar, Standardwert verwendet. "
                            "Kamera flacher zur Scheibe ausrichten oder mehr Punkte setzen.")
        if fit.max_px > 6:
            warnings.append(f"Ein Punkt passt schlecht (max. Abweichung {fit.max_px:.1f} px). Bitte prüfen.")
        if len(clean) == 4:
            warnings.append("Mit nur 4 Punkten gibt es keine Fehlerkontrolle. 6 oder mehr Punkte sind genauer.")
        return cls(cam_id=cam_id, image_size=tuple(image_size), points=clean, H=fit.H, pose=pose,
                   rms_px=fit.rms_px, max_px=fit.max_px,
                   residuals={p["name"]: r for p, r in zip(clean, fit.residuals_px)}, warnings=warnings,
                   principal=principal, crop=crop)

    # ------------------------------------------------------------------ derived
    @property
    def G(self) -> np.ndarray:
        return np.linalg.inv(self.H)

    @property
    def distorted(self) -> bool:
        return has_distortion(self.dist)

    def K_for(self, image_size: tuple[int, int] | None = None) -> np.ndarray:
        size = tuple(image_size or self.image_size)
        sx, sy = size[0] / self.image_size[0], size[1] / self.image_size[1]
        return np.diag([sx, sy, 1.0]) @ self.pose.K

    def undistort_px(self, pts, image_size: tuple[int, int] | None = None) -> np.ndarray:
        """Pixel coordinates as seen by the lens -> ideal pinhole pixel coordinates (same resolution)."""
        if not self.distorted:
            return np.asarray(pts, dtype=np.float64).copy()
        return undistort_points(pts, self.K_for(image_size), self.dist)

    def distort_px(self, pts, image_size: tuple[int, int] | None = None) -> np.ndarray:
        if not self.distorted:
            return np.asarray(pts, dtype=np.float64).copy()
        return distort_points(pts, self.K_for(image_size), self.dist)

    def image_to_board(self, pts, image_size: tuple[int, int] | None = None) -> np.ndarray:
        size = tuple(image_size or self.image_size)
        return apply_h(np.linalg.inv(self.scaled_H(size)), self.undistort_px(pts, size))

    def board_to_image(self, pts, image_size: tuple[int, int] | None = None) -> np.ndarray:
        size = tuple(image_size or self.image_size)
        return self.distort_px(apply_h(self.scaled_H(size), pts), size)

    def with_geometry(self, H: np.ndarray, dist=(0.0, 0.0), focal: float | None = None) -> "CameraCalibration":
        """Copy with a new homography / distortion (pose is re-derived, clicked points are kept)."""
        pose = pose_from_homography(H, self.image_size, focal_hint=focal or self.pose.focal, principal=self.principal)
        if focal is not None or not pose.focal_estimated:
            from .geometry import _pose_for_focal
            f = focal or self.pose.focal
            K, R, t, _ = _pose_for_focal(H, f, self.principal[0] * self.image_size[0],
                                         self.principal[1] * self.image_size[1])
            pose = CameraPose(K=K, R=R, t=t, focal_estimated=self.pose.focal_estimated)
        return CameraCalibration(cam_id=self.cam_id, image_size=self.image_size, points=self.points, H=H, pose=pose,
                                 rms_px=self.rms_px, max_px=self.max_px, residuals=dict(self.residuals),
                                 warnings=list(self.warnings), dist=(float(dist[0]), float(dist[1])),
                                 refine=self.refine, tracking=self.tracking, principal=self.principal, crop=self.crop)

    def roi_mask(self, image_size: tuple[int, int] | None = None) -> np.ndarray:
        """Mask (uint8 0/255) of where darts can appear in this camera's image."""
        size = tuple(image_size or self.image_size)
        if self._roi_cache is not None and self._roi_cache_size == size:
            return self._roi_cache
        w, h = size
        sx, sy = w / self.image_size[0], h / self.image_size[1]
        poly = board_region_polygon(self.pose, self.image_size, dist=self.dist).astype(np.float64)
        poly[:, 0] *= sx
        poly[:, 1] *= sy
        mask = np.zeros((h, w), np.uint8)
        cv2.fillPoly(mask, [np.round(poly).astype(np.int32)], 255)
        self._roi_cache, self._roi_cache_size = mask, size
        return mask

    def scaled_H(self, image_size: tuple[int, int]) -> np.ndarray:
        """Homography for a different image resolution of the same camera."""
        sx, sy = image_size[0] / self.image_size[0], image_size[1] / self.image_size[1]
        return np.diag([sx, sy, 1.0]) @ self.H

    # ------------------------------------------------------------------ serialisation
    def to_dict(self) -> dict:
        return {
            "cam_id": self.cam_id,
            "image_size": list(self.image_size),
            "points": self.points,
            "H": self.H.tolist(),
            "pose": self.pose.to_dict(),
            "rms_px": self.rms_px,
            "max_px": self.max_px,
            "residuals": self.residuals,
            "warnings": self.warnings,
            "camera_height_mm": round(self.pose.height, 1),
            "camera_position_mm": [round(v, 1) for v in self.pose.center.tolist()],
            "focal_px": round(self.pose.focal, 1),
            "dist": [float(v) for v in self.dist],
            "refine": self.refine,
            "tracking": self.tracking,
            "principal": [float(v) for v in self.principal],
            "crop": self.crop,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CameraCalibration":
        return cls(cam_id=d["cam_id"], image_size=tuple(d["image_size"]), points=d["points"],
                   H=np.array(d["H"]), pose=CameraPose.from_dict(d["pose"]), rms_px=d["rms_px"],
                   max_px=d["max_px"], residuals=d.get("residuals", {}), warnings=d.get("warnings", []),
                   dist=tuple(float(v) for v in (d.get("dist") or (0.0, 0.0))[:2]), refine=d.get("refine"),
                   tracking=d.get("tracking"),
                   principal=tuple(float(v) for v in (d.get("principal") or (0.5, 0.5))[:2]),
                   crop=str(d.get("crop") or ""))


def _max_triangle_area(pts: np.ndarray) -> float:
    """Largest-area triangle among the points; small means they are (nearly) collinear."""
    best = 0.0
    n = len(pts)
    for i in range(n):
        for j in range(i + 1, n):
            for k in range(j + 1, n):
                u, v = pts[j] - pts[i], pts[k] - pts[i]
                a = abs(u[0] * v[1] - u[1] * v[0]) / 2
                best = max(best, a)
    return best
