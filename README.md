# DartVision

Automatic dart scoring with networked ESP32-S3 cameras and a Raspberry Pi 5 (Umbrel). No PC in the dart room:
the cameras only stream JPEG frames over WLAN, all image processing runs on the Pi.

**Aufbau & Inbetriebnahme (Deutsch): [docs/aufbau.md](docs/aufbau.md)**

```
[ESP32-S3 Cam A] ─┐  WLAN, MJPEG (:81/stream)
[ESP32-S3 Cam B] ─┴──► Pi 5 / Umbrel: Docker container "dartvision"
                         ├─ camera readers (auto reconnect)
                         ├─ detection engine: motion → still → diff → dart axis + tip
                         ├─ geometry: homography + camera pose per camera, triangulation of the impact point
                         ├─ game rules: X01, Cricket, practice (event sourced: undo/correction always consistent)
                         └─ FastAPI + WebSocket + SQLite + web app (phone/tablet)
```

## How detection works

1. Each camera looks flat across the board from below (≈ 90° apart). A calibration (≥ 4 clicked board points)
   gives a first homography board → image. **Auto refinement** then aligns the board model with several hundred ring and
   segment borders in the image (search along the imaged edge normals with a wire-tolerant step filter, robust
   Gauss-Newton over homography + radial lens distortion k1/k2, coarse to fine). This removes click noise and corrects
   wide-angle lens distortion. The camera pose and focal length are recovered from the refined homography.
2. When the board has been still for `settle_ms`, a few frames are averaged and **aligned with the empty-board image**
   (optical flow on the board surface, `register.py`), because every hit shifts the board or the cameras by a pixel or two.
   The result is compared with the previous still image. If only one camera sees a change, the others get a moment to catch up.
   A smooth gain field (robust quadratic fit, darts are outliers) compensates exposure and lighting changes first.
   Pixels that changed **and** differ from the empty-board reference are "new"; those that now look like the empty
   board again were "removed" (pulled dart).
3. **Shadows** are removed by plane parallax: a shadow lies on the board surface, so it maps between the cameras through
   the board homographies and darkens the board the same way in all of them; a dart sticks out of the board and does not.
4. The dart is found by **fitting a 3D dart model to all cameras at once** (`match.py`): every camera proposes straight
   lines through the changed pixels, two lines from two cameras define one axis in space, and that axis is projected back
   and compared with every picture (rod of known length, starts on the board, nothing beside or below it, parts hidden by
   other darts are neutral). The best axis is then refined to sub-pixel accuracy in each picture.
5. Each camera's dart axis, projected onto the board plane, is a line through the impact point. All lines and tips are
   fused by weighted least squares (tips have large uncertainty along the viewing direction, lines are precise across it)
   with outlier rejection. The result gives the segment, an uncertainty in mm and a confidence (chance of being on the
   right side of the nearest wire).
6. Whenever the board is empty (reference image, darts pulled), the edge alignment runs again on each camera:
   small camera movements are **tracked** and corrected automatically, image quality (brightness, clipping,
   sharpness) is reported in the camera view.

### Accuracy (synthetic benchmark, `python tools/benchmark.py`)

24 throws per condition (`--rounds 8`), two cameras, through the real detection engine. "0.2.0" is the previous detection on
the same conditions; the older conditions were already fine there.

| Condition | 0.2.0 correct | 0.3.0 correct | 0.3.0 median |
|---|---|---|---|
| **cameras shaken by every hit (0.1°, 1–2 px)** | 4/24 | 23/24 | 0.59 mm |
| **dim light** | 14/24 | 23/24 | 0.58 mm |
| **everyday: shaken, dim, ceiling light, grouped and nudged darts** | 3/24 | 23/24 | 0.54 mm |
| **everyday, darker, black darts** | 5/24 | 24/24 | 0.42 mm |
| ideal (exact clicks) | | 23/24 | 0.69 mm |
| click noise 1.5 px | | 23/24 | 0.69 mm |
| stream (noise, blur, JPEG 75) | | 23/24 | 0.69 mm |
| lens distortion k1 = −0.28 | | 23/24 | 0.68 mm |
| shadows, light above the board | | 22/24 | 0.70 mm |
| shadows, light from the side | | 23/24 | 0.58 mm |
| exposure / lighting changes | | 23/24 | 0.59 mm |
| camera knocked by 0.6° | | 23/24 | 0.64 mm |
| everything of the older conditions combined | | 23/24 | 0.66 mm |

**These are simulated pictures.** Version 0.2.0 also looked good here until the conditions in bold were added, while a real tester
saw at most one dart in three scored correctly. Only a recording from a real board shows the real hit rate.

The remaining wrong ones are mostly darts within 1 mm of a wire, and long hard shadows from a single point light.
Real cameras will be worse (sensor quirks, motion blur, real lighting); the app logs corrections, so you can see the
real hit rate under *Statistik*.

### Test recordings: measuring on the real board

The *Aufnahme* tab records real throws: every analysed still, the empty-board references, the calibration and settings
in use, the live result and the truth the player enters (confirm, correct by tapping the dart tip in a zoomable camera
image, "not detected", "no dart"). The export is one ZIP file. `tools/replay.py` replays every analysis of it through
the current code and compares with the truth, per test condition, so every change to the detection can be measured
on real data before it ships. Guide (German): [docs/testaufnahme.md](docs/testaufnahme.md).

```bash
python tools/replay.py recording.zip                       # recorded settings
python tools/replay.py recording.zip --basis --set min_diff=18 --captures out/
```

## Repository layout

| Path | Content |
|---|---|
| `server/app/` | Python server (FastAPI). `board.py` scoring, `geometry.py` homography/pose/lens distortion/fusion, `autocal.py` edge-based calibration refinement and drift tracking, `register.py` alignment of shaken pictures, `detector.py` image analysis (light correction, shadows), `match.py` dart model fitting, `locate.py` per-camera → board position, `engine.py` state machine, `recorder.py` test recordings, `replay.py` replay + evaluation, `games/` rules, `simulation.py`/`simcam.py` virtual board + cameras, `bench.py` accuracy benchmark |
| `server/web/` | Web app (plain ES modules, no build step) |
| `server/tests/` | pytest: scoring, geometry, full vision pipeline on rendered images, engine with live simulated cameras, games, API |
| `firmware/DartCam/` | ESP32-S3 camera firmware (Arduino, esp32 core 3.x) |
| `umbrel-store/` | Umbrel community app store (put its content into its own repository) |
| `tools/dev_server.py` | Run the server locally, demo mode by default |
| `tools/benchmark.py` | Accuracy benchmark under realistic disturbances (lens distortion, shadows, lighting, knocked camera); `--record` writes a synthetic test recording |
| `tools/replay.py` | Replay a test recording (ZIP or folder) through the current detection and compare with the truth |

## Development

```bash
cd server
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
python -m pytest -q
python ../tools/dev_server.py          # http://localhost:8000, simulated cameras
```

Demo mode (simulated cameras, "throw" buttons in the game view) can also be switched on in the app settings,
e.g. to try the app on Umbrel before the cameras arrive.

## Firmware HTTP API (port 80, stream on port 81)

| Endpoint | |
|---|---|
| `GET /stream` (port 81) | MJPEG stream, frame rate limited by `max_fps` |
| `GET /capture` | single JPEG |
| `GET /status` | device, sensor, WLAN, stream statistics |
| `GET /settings`, `POST /settings` | image settings as JSON (partial updates), stored in flash |
| `POST /lock` `{"lock": true}` | freeze exposure, gain and white balance (OV5640: register level) |
