# Sentinel — Software, Camera & Browser Test Report

**Date:** 2026-12-08  
**Environment:** Windows (64-bit), Python 3.11.18 (`.venv`), Git, VS Code, Flask 3.1.3, OpenCV 4.14.0, PyTorch 2.15.0+cpu, Ultralytics 8.4.230, Playwright 1.65.3 (headless Microsoft Edge)  
**Repository:** `d:\Projects\ESP32_Rover_People\freelance`

---

## 1. Test Categories & Hardware Boundaries

1. **Automated Unit & Integration Tests (Mocked Network/Captures + Real SQLite/OpenCV/AI + DOM Regression):** Deterministic verification via `unittest` + Playwright DOM check.
2. **Real Hardware Camera & Firmware Probe (`10.100.122.155`):** Read-only `/api/telemetry` inspection and live `:81/stream` verification against the AI-Thinker ESP32-CAM (`GC2145`) over Wi-Fi `Airtel_Hari_1975`.
3. **Real Browser Automation (Playwright + Headless Microsoft Edge):** Live desktop (`1366×900`) end-to-end verification against `http://127.0.0.1:5100` (local Flask server kept strictly in `live_camera_sim`), with screenshots saved in `screenshots/`.
4. **Disconnected Hardware Components:** L298N motor driver, 4 DC motors, HC-SR04 ultrasonic sensor, HW-103 temperature sensor, metal detector, buzzer, and 16×2 I2C LCD remain **physically disconnected** and tested only in Python simulation.

---

## 2. Live ESP32-CAM Endpoint Observations (`10.100.122.155`, Read-Only)

| Endpoint | Observed Result | Notes |
| --- | --- | --- |
| `GET http://10.100.122.155/api/telemetry` | `200 OK` (earlier in session) / Timed out later | Earlier probe returned `firmware: SENTINEL-V12-PWM`, `camera_pid: 0x2145`, `camera_format: RGB565 -> software JPEG`, `video_recent: true`, `frames_sent` advancing (`184 → 189`) while Chrome held `:81/stream`; later timed out (`ESP32-CAM unreachable (timed out)`). |
| `GET http://10.100.122.155:81/stream` | Connected live in earlier browser run; busy/timed out later | Earlier run decoded live `160×120` ESP32 video at ~`10.1` Browser FPS (`diag_current.png`); single-client busy stream triggers `ESP32-CAM stream busy` hint on `RemoteDisconnected`; final 120s check timed out (`Connection Failed`). |

---

## 3. Automated Test Suite Results (`unittest`)

Command executed after final code edits (`camera.py`, `static/style.css`, `static/app.js`):

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

**Result:** `Ran 49 tests in 26.718s — OK` (49 passed, 0 failed, 0 skipped).

| Suite | Tests | Scope Verified |
| --- | ---: | --- |
| `tests/test_core.py` | 7 | SQLite `Store`, person registration/removal, multi-embedding gallery migration, `delete_all_events` preserving biometric data, `Robot` connection/revision/disconnect safety |
| `tests/test_camera.py` | 10 | Browser webcam session isolation, Windows capture backend ordering, bounded retries, model caching, bad optional hazard model isolation, hazard alert creation, view switching, track alerts, latest-frame processing under slow inference |
| `tests/test_web.py` | 11 | Page routes, CSRF/origin guards, browser session framing, IPv4/URL settings persistence, empty URLs with webcam, non-blocking `/api/start`, `/api/status` & `/api/events` responsiveness under blocking inference, registration |
| `tests/test_sentinel.py` | 21 | Python dependencies, module imports, SQLite default Mode 2 (`10.100.122.155`), HTTP MJPEG `read1()` non-blocking decoding & cleanup, `/video_feed` `Content-Length` + raw-frame fallback, unique-frame AI counting (`detect_calls <= frame_sequence`), Playwright DOM regression for `setFeedVisible(true)` polling, simulated camera start/stop/reconnect & single-stream enforcement, 4:3 display size scaling & proportional annotation coordinate mapping, face NMS suppressing duplicate overlapping boxes, combined `temp OR metal` anomaly OR logic + 5s alert hold + SQLite deduplication, continuous manual movement without ultrasonic restrictions, motor speed → PWM (`round(pct*255/100)`), live speed adjustment, `0%` stop + no auto-restart, autonomous 60 cm stop / ~350 ms right turn / 65 cm resume / ≤ 60% turn speed cap / 3s sonar recovery & timeout / 12-turn cap, rotating 16×2 LCD row-length validation, `POST /api/robot/speed` simulation isolation, camera-only firmware protection, delayed heartbeat not overriding STOP, real `Faces` + `yolov8n.pt` + `yolov8n-pose.pt` loading and inference |

---

## 4. Camera Display, View Controls, AI Overlay & 120s Browser Verification

### Key Fixes Verified
1. **Live Video Visibility & Polling Races (`static/app.js`, `static/style.css`):**
   - `setFeedVisible(visible)` keeps `#feed` visible across dashboard polls without reloading `/video_feed`.
   - Added `displaySizePendingUntil` guard so background `/api/status` polls do not revert `#displaySize` while `POST /api/display_size` is in flight.
   - Added `.view-row { position: relative; z-index: 4; }` and `.camera-stage { ... isolation: isolate; contain: layout paint; }` so zoomed/rotated `#feed` never intercepts clicks on toolbar controls (`#fullscreenBtn`, `#zoomIn`, etc.).
2. **4:3 Aspect Ratio, Scaling & Presentation Controls (`camera.py`, `templates/index.html`, `static/style.css`, `static/app.js`):**
   - Preserves complete uncropped 4:3 frame (`object-fit: contain`, black sidebars inside `.camera-stage`).
   - Display size selector (`fit` → `480×360`, `original` → `160×120`, `320×240`, `480×360`, `640×480`).
   - Presentation-only Zoom (`50%–300%` via `+`/`−`/`Reset`), Rotate (`0°`/`90°`/`180°`/`270°`), and Fullscreen toggle.
3. **AI Bounding Boxes & Labels (`vision.py`, `camera.py`):**
   - Applied `_nms_boxes(items, iou_threshold=0.35)` to `Faces.detect()` to suppress duplicate face boxes.
   - Normalized coordinate scaling from inference size to display size with clamped labels, dark pill backgrounds, vertical stagger collision avoidance, bottom-anchored `Person` label when a face lies inside the person box, and 1.2s stale-detection expiry on a clean frame copy.
4. **Single-Client Busy Detection (`camera.py`):**
   - `MjpegStreamCapture` now also checks `_check_stream_busy_hint()` on `RemoteDisconnected` / general open exceptions when `urllib.request.urlopen` is used.

### End-to-End Playwright Results (`http://127.0.0.1:5100`, Local 4:3 `160×120` Calibration MJPEG Stream)
Because `http://10.100.122.155:81/stream` timed out during the final E2E run, the full UI/display/120s check ran against a local `160×120` (4:3) corner-calibrated MJPEG test stream, after which Settings was restored to `http://10.100.122.155:81/stream` (`live_camera_sim`):
- **Display sizes:** `fit` (`480×360` stream, `978.59×538` stage with `object-fit: contain` → `screenshots/qa_fit_normal.png`), `original` (`160×120`), `320x240` (`320×240` → `screenshots/qa_320x240.png`), `480x360` (`480×360`), `640x480` (`640×480`). All 4 corner markers and borders remained completely uncropped.
- **Presentation-only zoom & rotation:** Verified `150%` + `90°` (`screenshots/qa_zoom_rotate90.png`), `180°`, `270°`, and `Reset` (`100%` / `0°`); `/api/camera/snapshot` stayed identical before and after zoom/rotation (`zoom_rotate_snap_ok: true`).
- **Fullscreen:** Entered (`entered: true`) and exited (`exited: true`) cleanly via `#fullscreenBtn` / `document.exitFullscreen()`.
- **Views & AI Toggle:** Verified `Normal view` vs `Simulated thermal` (`screenshots/qa_thermal.png`) and `objects_enabled` toggling (`false` → `true`).
- **120-Second Continuous Streaming:** Ran `123.4s` (`61` samples @ 2s intervals): `status: Connected`, `placeholderHidden: true`, `naturalWidth: 480`, `naturalHeight: 360`, `8.2–8.3 capture FPS`, `8.2–8.9 AI FPS`, `3–8.3 delivery FPS`, **0** console errors, **0** uncaught page errors, and **0** HTTP `>= 400` responses (`screenshots/qa_120s_end.png`).
- **Restored Configuration Verified (`/api/settings`):** `operating_mode: live_camera_sim`, `camera_source: esp32`, `esp32_url: http://10.100.122.155:81/stream`, `objects_enabled: true`, `hardware_connected: false`.

---

## 5. Remaining Limitations

- Physical motor movement, physical ultrasonic readings, physical HW-103/metal/GPIO15 anomaly signaling, physical buzzer, and physical 16×2 I2C LCD remain unverified on real hardware because those peripherals are disconnected/excluded in simulation mode.
- The ESP32-CAM (`10.100.122.155:81/stream`) accepts only **1** direct MJPEG client at a time; close any direct `http://10.100.122.155/` browser preview tab before clicking **Start camera** in Sentinel, and power on / keep the ESP32-CAM reachable on Wi-Fi.
