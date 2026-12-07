# ESP32 AI Surveillance — Flask + SQLite

A software-focused security operations dashboard with Flask, OpenCV, YOLO and SQLite. It listens on 127.0.0.1 only. Use a controlled setting with consenting volunteers; face matches and unmatched faces are probabilistic results, not proof of access rights or wrongdoing.

## Windows / VS Code setup

Use Python 3.11 (64-bit recommended). Open a terminal inside this extracted folder:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe setup_models.py --face
.venv\Scripts\python.exe app.py
```

Open http://127.0.0.1:5100. The app listens only on 127.0.0.1 and uses port 5100 by default. To choose another port, set `APP_PORT` before starting `app.py` (for example, `$env:APP_PORT='5101'` in PowerShell). SQLite is included in standard Python; the app automatically creates `data/surveillance.db` and its tables. No database server or password is needed.

## Test without hardware

1. Register a consenting volunteer through Register Person using Upload Photo or Live Camera. Live enrollment requires the dashboard camera to be running; it samples eight quality checked frames from the shared stream. Ask the person to slowly turn their head between samples.
2. In Settings, choose Laptop Webcam or ESP32-CAM. Laptop Webcam asks for permission after you click Start Camera on the dashboard; select among available webcams in the camera controls. Browser capture sends only the newest JPEG frame to Flask for the shared Python AI pipeline, and does not open an OpenCV webcam handle. The ESP32-CAM IP, stream URL and robot command API URL remain separate optional fields. Enable YOLO detection in Settings. The project includes standard YOLOv8n and YOLOv8n-pose weights; `python setup_models.py --face` downloads OpenCV YuNet/SFace weights if missing.
3. Test a registered volunteer and an unregistered consenting volunteer. Unmatched faces trigger review records after repeated detection. Recognition is affected by lighting, pose, and image quality; it has no liveness verification.
4. View registered persons and event records; review or delete records as needed. Robot movement controls remain disabled until a configured controller acknowledges the safe connection check.
5. Optional gun detection: supply compatible, trusted custom weights as `models/gun.pt`. `setup_models.py --gun` opts into a third-party checkpoint listed in the script; inspect its provenance and license before downloading or loading it. It is not bundled, not validated here, and should not be relied on for real security. Use safe mock props or prerecorded approved material for tests.

## Storage

- `data/surveillance.db`: person IDs, names, face features (including multiple enrollment embeddings), timestamps, event types, scores, review status and saved connection settings. Existing single feature rows are migrated to the embedding table at startup without deleting records.
- `data/authorized/`: enrolled images.
- `data/unregistered/`: captured unmatched face images.
- Events persist across restarts, with automatic retention of the latest 500 records; deleting a record also removes its associated image.
- Keep this local data private and delete volunteer records after the exercise. Do not expose this login-free interface to the network. Real deployment would require authentication, access controls, secure transport, retention policy and biometric consent safeguards.

## Hardware integration (optional)

The supplied `hardware/ROVER_V9_reference.ino` is a read-only protocol reference. In Settings, enter an optional ESP32 IP, ESP32-CAM stream URL, and Robot Controller command API URL; an entered IP fills `http://IP:81/stream` and `http://IP/api/command`, and each field stays editable. Test Connection performs a read-only telemetry request. Connect Hardware enables telemetry and controls; Disconnect Hardware sends the firmware's safe stop command when connected and disables polling. All three fields may stay empty during laptop webcam testing; local camera capture and AI do not contact hardware.

The dashboard opens one camera stream through the shared capture worker. The reference firmware permits one video client at a time; close its browser preview before Flask connects. On Windows local webcam capture tries DirectShow, then Media Foundation, then OpenCV default. Each failed backend is released before the next is tried; initialization and frame retries are bounded. Inference and rendering use the newest captured frame; Normal and Simulated Thermal are display modes.

Robot controls stay disabled until telemetry is current and firmware reports network/camera readiness without emergency stop. Autonomous mode additionally requires `auto_available`. Commands use the firmware's `expected_revision`; continuous motion and autonomous mode are renewed with 2.5-second firmware leases only while the Robot control page continues polling. Closing or hiding that page lets the firmware stop; software never automatically resumes movement after reconnect. Emergency stop and reset are explicit controls. AI alerts never command robot movement. Temperature is reported as firmware status only (the firmware does not provide Celsius); its metal input and buzzer are unmonitored when disabled in that build.

The telemetry panel shows camera/video state, sonar distance and freshness, operating mode, emergency state, firmware status, temperature status, LCD, last command, control revision, frame/sonar counts, and hardware sensor availability. It reports unsupported/unmonitored values as such rather than inventing readings.

## Object and pose models

The bundled `models/yolov8n.pt` is the standard COCO checkpoint. Its inspected classes include person, knife, baseball bat, and scissors; it does not detect guns, metal rods, pipes, wooden sticks, hammers, or machetes. The official Ultralytics YOLOv8n-pose checkpoint is included for wrist keypoint estimation. Pose proximity can indicate a *possible* hand-held object; it cannot prove a person is holding an object. Do not rely on the COCO model to detect objects outside its labels.

To configure custom hazard weights, put a compatible Ultralytics `.pt` or `.onnx` file in the existing `models` folder and enter its filename in Settings. The optional hazard model is evaluated alongside the bundled COCO model. Pose association checks each detected object's overlap with a person's pose box and nearby wrist keypoints; when the visual evidence is insufficient the UI says the held status is uncertain. Hazard alerts require three nearby detections across successive inference samples, include a captured frame, recur after `HAZARD_ALERT_INTERVAL_SECONDS` (default 20), and always request human verification. The official pose weights can be re-fetched with `python setup_models.py --pose`. Supported object labels come from the configured model checkpoints; unsupported categories are never generated by heuristic guesses.

Face detection continues on every processed frame; matching runs every 300 ms by default. Configure `FACE_RECOGNITION_INTERVAL_MS` from 200 to 500, unmatched-face alert cooldown with `FACE_ALERT_INTERVAL_SECONDS` (default 10 seconds), and hazard alert cooldown with `HAZARD_ALERT_INTERVAL_SECONDS` (default 20 seconds, minimum 1). Similarity decisions can be tuned with `FACE_MATCH_THRESHOLD` (default 0.42) and `FACE_UNCERTAIN_MARGIN` (default 0.04); validate them with consenting volunteers in representative camera conditions.

## Models and limitations

The source links are in `setup_models.py`. Models are downloaded separately. YOLOv8 COCO detects persons and knives, but not guns without a separate model. Behaviour analysis is limited to crowd and marked-zone rules, not intent recognition. Check upstream licenses for redistribution, especially Ultralytics and third-party checkpoints.

## Tests

```powershell
python -m unittest discover -s tests -v
```

Tests cover SQLite persistence, camera lifecycle and bounded retries, latest-frame processing under slow inference, normal/thermal frame separation, Flask responsiveness during camera initialization and active inference, saved settings, robot command safety, registration and record preservation. Camera and controller integration tests use controlled fakes; verify real webcam, ESP32 streaming, model inference and physical movement on the target system.
