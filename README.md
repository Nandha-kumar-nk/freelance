# Sentinel — AI Surveillance & Security Robot

A local-first security operations dashboard and rover controller built with Flask, OpenCV, Ultralytics YOLOv8, and SQLite. The server binds strictly to `127.0.0.1` (localhost only). Face matches and hazardous-object detections are probabilistic signals requiring human verification with consenting volunteers.

---

## 1. Windows Installation & Environment Setup

Requires **Python 3.11 (64-bit)** and **Git**.

```powershell
git clone https://github.com/Nandha-kumar-nk/freelance.git
cd freelance
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe setup_models.py --face --pose
```

> **Note:** `setup_models.py --face --pose` downloads only official Ultralytics (`yolov8n.pt`, `yolov8n-pose.pt`) and OpenCV Zoo (`face_detection_yunet_2023mar.onnx`, `face_recognition_sface_2021dec.onnx`) models with SHA-256 verification. Third-party weights (`--gun`) are never downloaded automatically.

SQLite initializes automatically at `data/surveillance.db` on first startup without any external database server.

### Launching Sentinel

Double-click `START_SENTINEL.bat` or run:

```powershell
.\.venv\Scripts\python.exe app.py
```

Open `http://127.0.0.1:5100` in your browser. Set `APP_PORT` before running `app.py` to use a different localhost port.

---

## 2. Operating Modes

Configure the operating mode in **Settings** (`/settings`):

1. **Full Simulation (`SIMULATION`)**
   - Uses **Simulated Camera** or **Laptop Webcam**; no ESP32 required.
   - Simulates motors, motor speed/PWM, HC-SR04 ultrasonic readings, HW-103 temperature anomaly, metal detection, virtual 16×2 LCD, and buzzer.
   - Blocks all physical hardware network commands.
2. **Live Camera + Simulated Hardware (`LIVE CAMERA + SIMULATION`) — Default**
   - Uses the real **AI-Thinker ESP32-CAM** (`GC2145`, `160×120` RGB565 → MJPEG) stream (`http://10.100.122.155:81/stream`, configurable in Settings).
   - Runs real AI inference (YuNet, SFace, YOLOv8n, YOLOv8n-pose) on live frames.
   - Simulates motors, motor speed/PWM, ultrasonic distance, temperature/metal sensors, virtual 16×2 LCD, and buzzer in Python.
   - Never transmits physical motor or speed commands to the ESP32 and does not depend on external sensor telemetry.
3. **Full Hardware Mode (`LIVE HARDWARE`)**
   - Prepared for future testing with actual ESP32 motor control, ultrasonic readings, GPIO15 anomaly telemetry, and `POST /api/robot/speed`.
   - Requires explicit operator activation (**Activate Hardware Mode** in Settings) and successful `/api/telemetry` controller verification. Camera-only firmware (`CAMERA_ONLY`) keeps physical motor movement disabled.

---

## 3. ESP32-CAM Integration & Low-Resolution AI

- **Single Upstream Stream:** `camera.py` uses `MjpegStreamCapture` to maintain **one** HTTP MJPEG connection to `http://<esp32-ip>:81/stream` and shares decoded frames across AI inference, `/video_feed` dashboard viewers, event screenshots, and live face registration.
- **Single-Client Firmware Constraint:** The ESP32 allows only one direct streaming client at a time. Release or close the ESP32 browser camera preview before connecting Sentinel; if `:81/stream` is busy, Sentinel reports an explicit busy-stream hint instead of silently substituting synthetic video.
- **160×120 RGB565 → MJPEG Optimization:** Low-resolution ESP32-CAM frames (`160×120`) are upscaled cleanly to `480×360` for display and YuNet/YOLO input compatibility. Upscaling improves presentation and model sizing; it does **not** recover missing optical detail.
- **Supported Object Categories:** `yolov8n.pt` (COCO) detects `person` and COCO classes including `knife`, `baseball bat`, and `scissors`. It does **not** detect guns or unrepresented categories. Wrist-keypoint proximity from `yolov8n-pose.pt` indicates a *possible* hand-held object only.

---

## 4. Motor Speed Controller, Virtual LCD & Combined Anomaly Detection

- **Motor Speed Controller (`/robot`):**
  - `0%–100%` slider (default `50%`), quick presets (`25%`, `50%`, `75%`, `100%`), live PWM duty display (`round(speed_percent * 255 / 100)` from `0` to `255`), speed gauge, simulated left/right motor outputs, and throttled slider requests.
  - Setting speed to `0%` stops movement and cancels any active drive command; raising speed afterward does **not** automatically resume movement. `STOP` and `Emergency Stop` override all speed settings.
  - Automatic navigation applies the selected forward speed and caps turning speed at `<= 60%`.
- **Virtual 16×2 LCD:** Rotates backend-driven 16-character status pages (`SENTINEL ONLINE / MODE`, `MOTOR / SPEED`, `DISTANCE / SYSTEM NORMAL`) and immediately displays `ANOMALY DETECTED / CHECK SURROUND` when an anomaly is active.
- **Combined Anomaly Detection:** `anomaly_detected = temperature_detected or metal_detected`.
  - Triggers a red `ANOMALY DETECTED` banner held for at least 5 seconds, event timestamp, optional alert sound, snapshot capture, and deduplicated SQLite recording (`Anomaly detected`). Anomaly alerts never independently start motor movement.
- **Manual vs. Automatic Navigation:**
  - Manual driving supports continuous `forward`, `backward`, `left`, `right`, and `stop` with **no** ultrasonic distance restrictions.
  - Automatic navigation stops at `<= 60 cm`, turns right for ~350 ms, rechecks distance, repeats up to 12 turns if `< 65 cm`, and resumes forward at `>= 65 cm`. Invalid sonar pauses movement (`AUTO_WAIT_ECHO`) and resumes if valid readings return within 3s, or stops safely after timeout.

---

## 5. Automated Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

See [TEST_REPORT.md](TEST_REPORT.md) for automated test results, live ESP32-CAM verification, browser verification screenshots, and testing boundaries.
