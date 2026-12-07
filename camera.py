import cv2
import logging
import numpy as np
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class Camera:
    def __init__(self, store, faces, models):
        self.store = store
        self.faces = faces
        self.models = Path(models)
        self.lock = threading.RLock()
        self.lifecycle_lock = threading.RLock()
        self.frame_condition = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        self.thread = None
        self.capture_thread = None
        self.render_thread = None
        self.capture = None
        self.browser_capture = False
        self.browser_session = None
        self.latest_frame = None
        self.frame_sequence = 0
        self.jpeg_sequence = 0
        self.jpeg = None
        self.thermal_jpeg = None
        self.snapshot = None
        self.display_mode = 'normal'
        self.annotations = []
        self.object_models_loaded = False
        self.object_model_config = None
        self.object_model = None
        self.gun_model = None
        self.pose_model = None
        self.hazard_model_path = ''
        self.pose_model_path = ''
        self.hazard_model_error = ''
        self.pose_model_error = ''
        self.capture_fps_count = 0
        self.capture_fps_started = time.monotonic()
        self.render_fps_count = 0
        self.render_fps_started = time.monotonic()

        recognition_ms = float(os.getenv('FACE_RECOGNITION_INTERVAL_MS', '300'))
        self.face_alert_interval = float(os.getenv('FACE_ALERT_INTERVAL_SECONDS', '10'))
        if not np.isfinite(recognition_ms) or not 200 <= recognition_ms <= 500:
            raise ValueError('FACE_RECOGNITION_INTERVAL_MS must be between 200 and 500')
        if not np.isfinite(self.face_alert_interval) or not 1 <= self.face_alert_interval <= 86400:
            raise ValueError('FACE_ALERT_INTERVAL_SECONDS must be between 1 and 86400')
        self.face_recognition_interval = recognition_ms / 1000
        self.hazard_alert_interval = float(os.getenv('HAZARD_ALERT_INTERVAL_SECONDS', '20'))
        if not np.isfinite(self.hazard_alert_interval) or not 1 <= self.hazard_alert_interval <= 86400:
            raise ValueError('HAZARD_ALERT_INTERVAL_SECONDS must be between 1 and 86400')
        self.state = {
            'status': 'Disconnected', 'error': '', 'authorized': 0, 'unregistered': 0,
            'people': 0, 'objects': 0, 'fps': 0, 'capture_fps': 0, 'inference_fps': 0,
            'object_model': 'Disabled', 'gun_model': 'Disabled', 'pose_model': 'Not configured',
            'hazard_classes': ['knife', 'baseball bat', 'scissors'],
            'source_label': 'No camera source'
        }

    def start_browser(self, objects, browser_session):
        return self.start(None, objects, browser=True, browser_session=browser_session)

    def start(self, source, objects, browser=False, browser_session=None):
        if browser and (not isinstance(browser_session, str) or len(browser_session) < 24):
            raise ValueError('A valid browser camera session token is required')
        with self.lifecycle_lock:
            with self.lock:
                if any(worker and worker.is_alive() for worker in (self.thread, self.capture_thread, self.render_thread)):
                    return False
                self.stop_event.clear()
                self.latest_frame = None
                self.frame_sequence = 0
                self.jpeg_sequence = 0
                self.jpeg = None
                self.thermal_jpeg = None
                self.snapshot = None
                self.annotations = []
                self.capture_fps_count = 0
                self.capture_fps_started = time.monotonic()
                self.render_fps_count = 0
                self.render_fps_started = time.monotonic()
                self.capture = None
                self.browser_capture = bool(browser)
                self.browser_session = browser_session if browser else None
                source_label = ('Laptop webcam (browser capture)' if browser else
                                'ESP32-CAM live stream' if isinstance(source, str) and source.startswith(('http://', 'https://')) else 'Laptop webcam')
                self.state.update(
                    status='Connecting', error='', authorized=0, unregistered=0,
                    people=0, objects=0, fps=0, capture_fps=0, inference_fps=0,
                    object_model='Loading' if objects else 'Disabled (settings off)',
                    gun_model='Loading' if objects else 'Disabled (settings off)',
                    pose_model='Loading' if objects else 'Disabled (settings off)',
                    capture_backend='Browser getUserMedia' if browser else 'Opening',
                    source_label=source_label
                )
                self.capture_thread = None if browser else threading.Thread(
                    target=self.capture_frames, args=(source,), name='camera-capture', daemon=True
                )
                self.thread = threading.Thread(
                    target=self.run, args=(objects,), name='camera-inference', daemon=True
                )
                self.render_thread = threading.Thread(
                    target=self.render_frames, name='camera-render', daemon=True
                )
                if self.capture_thread:
                    self.capture_thread.start()
                self.thread.start()
                self.render_thread.start()
                return True

    def submit_browser_frame(self, jpeg, browser_session):
        """Publish the newest browser webcam frame into the shared AI/render pipeline."""
        with self.lock:
            if (not self.browser_capture or self.browser_session != browser_session or
                    self.stop_event.is_set() or self.state['status'] not in ('Connecting', 'Connected')):
                return False, 'Browser camera session is not active'
        if not isinstance(jpeg, bytes) or not jpeg or len(jpeg) > 4 * 1024 * 1024:
            return False, 'Invalid or oversized JPEG frame'
        frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        frame = self._normalize_frame(frame)
        if frame is None or frame.size > 24_000_000:
            return False, 'The browser sent an invalid camera frame'
        with self.lock:
            if self.browser_session != browser_session or self.stop_event.is_set():
                return False, 'Browser camera session has stopped'
        self._publish_frame(frame)
        return True, ''

    def stop(self):
        with self.lifecycle_lock:
            self.stop_event.set()
            with self.frame_condition:
                capture = self.capture
                workers = [worker for worker in (self.capture_thread, self.thread, self.render_thread)
                           if worker and worker is not threading.current_thread()]
                self.frame_condition.notify_all()
            # Give the capture owner time to leave read() and release its own handle first.
            capture_worker = self.capture_thread
            if capture_worker and capture_worker is not threading.current_thread():
                capture_worker.join(timeout=1.0)
            with self.lock:
                capture = self.capture or capture
            if capture_worker and capture_worker.is_alive() and capture is not None:
                try:
                    capture.release()  # bounded fallback for a backend blocked in read()
                except Exception:
                    logger.exception('Failed to interrupt a blocked camera read')
            for worker in workers:
                if worker is not capture_worker:
                    worker.join(timeout=.8)
            if capture_worker and capture_worker.is_alive():
                capture_worker.join(timeout=.8)
            alive = [worker.name for worker in workers if worker.is_alive()]
            with self.frame_condition:
                self.latest_frame = None
                self.frame_sequence = 0
                self.jpeg_sequence = 0
                self.jpeg = None
                self.thermal_jpeg = None
                self.snapshot = None
                self.annotations = []
                if alive:
                    self.state.update(status='Connection Failed', error='Camera workers did not stop cleanly: ' + ', '.join(alive))
                else:
                    self.state.update(status='Disconnected', error='', authorized=0, unregistered=0, people=0, objects=0,
                                      fps=0, capture_fps=0, inference_fps=0)
                self.browser_capture = False
                self.browser_session = None
                self.frame_condition.notify_all()
            return not alive

    def status(self):
        with self.lock:
            return dict(self.state) | {'view': self.display_mode}

    def stream_ready(self):
        with self.lock:
            return self.state['status'] == 'Connected' and bool(self.jpeg or self.thermal_jpeg)

    def set_view(self, mode):
        if mode not in ('normal', 'thermal'):
            raise ValueError('View must be normal or thermal')
        with self.lock:
            self.display_mode = mode
        return mode

    def _capture_candidates(self, source):
        if isinstance(source, str) and source.startswith(('http://', 'https://')):
            params = [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000
            ]
            return [
                ('FFmpeg', lambda: cv2.VideoCapture(source, cv2.CAP_FFMPEG, params)),
                ('default', lambda: cv2.VideoCapture(source, cv2.CAP_ANY))
            ]
        if os.name == 'nt' and isinstance(source, int):
            return [
                ('DirectShow', lambda: cv2.VideoCapture(source, cv2.CAP_DSHOW)),
                ('Media Foundation', lambda: cv2.VideoCapture(source, cv2.CAP_MSMF)),
                ('default', lambda: cv2.VideoCapture(source, cv2.CAP_ANY))
            ]
        return [('default', lambda: cv2.VideoCapture(source, cv2.CAP_ANY))]

    @staticmethod
    def _normalize_frame(frame):
        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            return None
        if frame.ndim == 2:
            frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
        elif frame.ndim == 3 and frame.shape[2] == 4:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        elif frame.ndim != 3 or frame.shape[2] != 3:
            return None
        if frame.shape[0] < 2 or frame.shape[1] < 2:
            return None
        if frame.dtype != np.uint8:
            frame = cv2.convertScaleAbs(frame)
        return frame

    def _open_capture(self, source):
        failures = []
        for backend, create in self._capture_candidates(source):
            capture = None
            try:
                capture = create()
                with self.lock:
                    self.capture = capture
                if not capture.isOpened():
                    failures.append(f'{backend}: device/stream did not open')
                    self._release_capture(capture)
                    continue
                try:
                    capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                except Exception:
                    logger.debug('Capture backend does not support a buffer-size setting', exc_info=True)
                for attempt in range(3):
                    ok, frame = capture.read()
                    frame = self._normalize_frame(frame) if ok else None
                    if frame is not None:
                        return capture, backend, frame
                    if attempt < 2:
                        time.sleep(.12 * (attempt + 1))
                failures.append(f'{backend}: opened but returned no valid frame after 3 reads')
                self._release_capture(capture)
            except Exception as error:
                if capture is not None:
                    self._release_capture(capture)
                failures.append(f'{backend}: {type(error).__name__}: {error}')
        raise RuntimeError(f'Unable to open/read camera source {source!r}. ' + '; '.join(failures))

    def _release_capture(self, capture):
        try:
            capture.release()
        except Exception:
            logger.exception('Failed to release a camera capture handle')
        with self.lock:
            if self.capture is capture:
                self.capture = None

    def _publish_frame(self, frame):
        now = time.monotonic()
        with self.frame_condition:
            if self.stop_event.is_set():
                return
            self.latest_frame = frame.copy()
            self.frame_sequence += 1
            self.capture_fps_count += 1
            elapsed = now - self.capture_fps_started
            if elapsed >= 1:
                self.state['capture_fps'] = round(self.capture_fps_count / elapsed, 1)
                self.capture_fps_count = 0
                self.capture_fps_started = now
            self.frame_condition.notify_all()

    def render_frames(self):
        last_sequence = 0
        last_render_at = 0.0
        render_interval = 1 / 15
        while not self.stop_event.is_set():
            with self.frame_condition:
                self.frame_condition.wait_for(
                    lambda: (self.latest_frame is not None and self.frame_sequence > last_sequence) or self.stop_event.is_set(),
                    timeout=.5
                )
                if self.stop_event.is_set():
                    break
                remaining = render_interval - (time.monotonic() - last_render_at)
                while remaining > 0 and not self.stop_event.is_set():
                    self.frame_condition.wait(timeout=remaining)
                    remaining = render_interval - (time.monotonic() - last_render_at)
                if self.stop_event.is_set():
                    break
                if self.latest_frame is None or self.frame_sequence <= last_sequence:
                    continue
                frame = self.latest_frame.copy()
                last_sequence = self.frame_sequence
                annotations = list(self.annotations)
                render_thermal = self.display_mode == 'thermal'

            try:
                height, width = frame.shape[:2]
                if width > 800:
                    frame = cv2.resize(frame, (800, int(height * 800 / width)))
                clean = frame.copy()
                if render_thermal:
                    display = cv2.applyColorMap(cv2.cvtColor(clean, cv2.COLOR_BGR2GRAY), cv2.COLORMAP_INFERNO)
                else:
                    display = clean.copy()
                for kind, box, label, color in annotations:
                    if kind == 'box':
                        x, y, right, bottom = box
                        cv2.rectangle(display, (x, y), (right, bottom), color, 2)
                        cv2.putText(display, label, (max(0, x), max(18, y - 7)), cv2.FONT_HERSHEY_SIMPLEX, .48, color, 2)
                    else:
                        cv2.line(display, (box[0], box[1]), (box[2], box[3]), color, 1)
                ok_display, display_jpeg = cv2.imencode('.jpg', display, [cv2.IMWRITE_JPEG_QUALITY, 82])
                if not ok_display:
                    message = 'simulated thermal' if render_thermal else 'normal'
                    raise RuntimeError(f'OpenCV failed to encode the {message} camera frame as JPEG')
                ok_snapshot, snapshot = cv2.imencode('.jpg', clean, [cv2.IMWRITE_JPEG_QUALITY, 90])
                if not ok_snapshot:
                    raise RuntimeError('OpenCV failed to encode the camera registration snapshot as JPEG')
            except Exception as error:
                logger.exception('Camera rendering failed; skipping this display frame')
                with self.lock:
                    self.state['error'] = f'Frame rendering unavailable: {type(error).__name__}: {error}'
                continue

            now = time.monotonic()
            with self.frame_condition:
                if self.stop_event.is_set():
                    break
                if render_thermal:
                    self.thermal_jpeg = display_jpeg.tobytes()
                else:
                    self.jpeg = display_jpeg.tobytes()
                self.snapshot = snapshot.tobytes()
                self.jpeg_sequence += 1
                elapsed = now - self.render_fps_started
                self.render_fps_count += 1
                if elapsed >= 1:
                    self.state['fps'] = round(self.render_fps_count / elapsed, 1)
                    self.render_fps_count = 0
                    self.render_fps_started = now
                self.state['status'] = 'Connected'
                self.frame_condition.notify_all()
            last_render_at = now

    def capture_frames(self, source):
        capture = None
        backend = 'not opened'
        consecutive_read_failures = 0
        reconnect_attempts = 0
        max_reconnect_attempts = 2
        try:
            capture, backend, frame = self._open_capture(source)
            with self.lock:
                self.state.update(capture_backend=backend,error='')
            self._publish_frame(frame)
            while not self.stop_event.is_set():
                ok, raw = capture.read()
                frame = self._normalize_frame(raw) if ok else None
                if frame is None:
                    consecutive_read_failures += 1
                    if self.stop_event.is_set():
                        break
                    if consecutive_read_failures < 3:
                        time.sleep(.1 * consecutive_read_failures)
                        continue
                    if reconnect_attempts >= max_reconnect_attempts:
                        raise RuntimeError(
                            f'{backend} capture failed: {consecutive_read_failures} consecutive reads returned no valid frame; '
                            f'{reconnect_attempts} reconnect attempts exhausted for source {source!r}'
                        )
                    reconnect_attempts += 1
                    with self.frame_condition:
                        self.state.update(
                            status='Connecting',
                            error=f'{backend} read failed ({consecutive_read_failures} times); reconnect {reconnect_attempts}/{max_reconnect_attempts}'
                        )
                        self.latest_frame = None
                        self.jpeg = None
                        self.thermal_jpeg = None
                        self.snapshot = None
                        self.frame_condition.notify_all()
                    self._release_capture(capture)
                    capture = None
                    time.sleep(.2 * reconnect_attempts)
                    capture, backend, frame = self._open_capture(source)
                    consecutive_read_failures = 0
                    with self.lock:
                        self.state.update(error='',capture_backend=backend)
                else:
                    consecutive_read_failures = 0
                self._publish_frame(frame)
                time.sleep(.001)
        except Exception as error:
            if not self.stop_event.is_set():
                logger.exception('Camera capture worker failed')
                with self.frame_condition:
                    self.state.update(
                        status='Connection Failed',
                        error=f'camera capture [{backend}]: {type(error).__name__}: {error}',
                        fps=0, capture_fps=0, authorized=0, unregistered=0, people=0, objects=0
                    )
                    self.stop_event.set()
                    self.frame_condition.notify_all()
        finally:
            if capture is not None:
                self._release_capture(capture)
            with self.frame_condition:
                self.frame_condition.notify_all()

    def _load_object_models(self):
        settings = self.store.settings()
        config = (settings.get('hazard_model_path', ''), settings.get('pose_model_path', ''))
        if not self.object_models_loaded or config != self.object_model_config:
            from ultralytics import YOLO
            self.hazard_model_path = settings.get('hazard_model_path', '')
            self.pose_model_path = settings.get('pose_model_path', '')
            path = self.models / 'yolov8n.pt'
            if self.object_model is None:
                self.object_model = YOLO(str(path) if path.exists() else 'yolov8n.pt')
            hazard_path = self.models / self.hazard_model_path if self.hazard_model_path else self.models / 'gun.pt'
            self.gun_model = None
            self.hazard_model_error = ''
            if hazard_path.is_file():
                try:
                    self.gun_model = YOLO(str(hazard_path))
                except Exception as error:
                    self.hazard_model_error = f'{type(error).__name__}: {error}'
                    logger.exception('Optional hazard checkpoint failed; bundled object detection remains enabled')
            pose_path = self.models / self.pose_model_path if self.pose_model_path else self.models / 'yolov8n-pose.pt'
            self.pose_model = None
            self.pose_model_error = ''
            if pose_path.is_file():
                try:
                    self.pose_model = YOLO(str(pose_path))
                except Exception as error:
                    self.pose_model_error = f'{type(error).__name__}: {error}'
                    logger.exception('Optional pose checkpoint failed; object detection remains enabled')
            self.object_model_config = config
            self.object_models_loaded = True
        return self.object_model, self.gun_model, self.pose_model

    def run(self, objects):
        phase = 'waiting for camera frames'
        backend = 'capture worker'
        try:
            last_frame_sequence = 0
            initialized = False
            faces_ready = False
            ai_error = ''
            model = gun = pose = None
            hazard_tracks = {}
            last = {}
            face_tracks = []
            next_track_id = 0
            frame_no = 0
            people = 0
            detections = []
            gallery = []
            gallery_refresh_at = 0.0
            last_recognition_at = float('-inf')
            last_inference_at = 0.0

            while not self.stop_event.is_set():
                with self.frame_condition:
                    self.frame_condition.wait_for(
                        lambda: (self.latest_frame is not None and self.frame_sequence > last_frame_sequence) or self.stop_event.is_set(),
                        timeout=.5
                    )
                    if self.stop_event.is_set():
                        break
                    if self.frame_sequence <= last_frame_sequence:
                        continue
                    frame = self.latest_frame.copy()
                    last_frame_sequence = self.frame_sequence

                t = time.monotonic()
                phase = 'frame processing'
                height, width = frame.shape[:2]
                if width > 800:
                    frame = cv2.resize(frame, (800, int(height * 800 / width)))
                height, width = frame.shape[:2]
                clean = frame.copy()
                auth = unknown = 0
                annotations = []

                if not initialized:
                    phase = 'model initialization'
                    try:
                        with self.faces.lock:
                            self.faces.load()
                        faces_ready = True
                    except Exception as error:
                        ai_error = f'model initialization: {type(error).__name__}: {error}'
                        logger.exception('Face recognition model initialization failed')
                    if objects:
                        try:
                            model, gun, pose = self._load_object_models()
                        except Exception as error:
                            ai_error = f'model initialization: {type(error).__name__}: {error}'
                            logger.exception('Object detection model initialization failed')
                            with self.lock:
                                self.state.update(object_model='Error', gun_model='Error')
                    with self.lock:
                        if model:
                            base_labels = set(str(v).lower() for v in model.names.values())
                            supported = sorted(base_labels.intersection({'knife', 'baseball bat', 'scissors'}))
                            if gun:
                                supported.extend(sorted(set(str(v).lower() for v in gun.names.values())))
                            self.state.update(object_model='Loaded', gun_model='Loaded' if gun else (('Error: ' + self.hazard_model_error) if self.hazard_model_error else ('Weights missing: ' + (self.hazard_model_path or 'gun.pt'))),
                                              pose_model='Loaded' if pose else (('Error: ' + self.pose_model_error) if self.pose_model_error else ('Weights missing: ' + (self.pose_model_path or 'yolov8n-pose.pt'))),
                                              hazard_classes=sorted(set(supported)))
                        elif not objects:
                            self.state.update(object_model='Disabled (settings off)', gun_model='Disabled (settings off)', pose_model='Disabled (settings off)')
                        elif self.state['object_model'] != 'Error':
                            self.state.update(object_model='Error', gun_model='Error')
                    initialized = True
                    t = time.monotonic()

                def draw(box, label, color):
                    annotations.append(('box', box, label, color))

                def alert(key, category, detail, score=None, jpeg=None, delay=20):
                    if t - last.get(key, -1e9) >= delay:
                        self.store.event(category, detail, score, jpeg)
                        last[key] = t

                phase = 'face detection'
                if t - gallery_refresh_at >= 1:
                    gallery = self.store.persons(private=True)
                    gallery_refresh_at = t
                try:
                    face_detections = self.faces.detect(clean) if faces_ready else []
                except Exception as error:
                    logger.exception('Face detection failed; video capture will continue')
                    ai_error = f'Face detection unavailable: {type(error).__name__}: {error}'
                    faces_ready = False
                    face_detections = []
                    face_tracks = []

                assigned_tracks = set()
                current_faces = []
                for box, face in face_detections:
                    x, y, right, bottom = box
                    center = ((x + right) / 2, (y + bottom) / 2)
                    candidates = [
                        (float(np.hypot(center[0] - track['x'], center[1] - track['y'])), track)
                        for track in face_tracks
                        if track['id'] not in assigned_tracks and t - track['last_seen'] <= 1.0
                    ]
                    max_distance = max(60.0, width * .12)
                    nearby = [item for item in candidates if item[0] <= max_distance]
                    if nearby:
                        _, track = min(nearby, key=lambda item: item[0])
                    else:
                        next_track_id += 1
                        track = {
                            'id': next_track_id, 'x': center[0], 'y': center[1], 'box': box,
                            'last_seen': t, 'decision': 'pending', 'name': None, 'score': 0.0,
                            'recognized_at': 0.0, 'unregistered_hits': 0, 'last_alert': None
                        }
                        face_tracks.append(track)
                    track.update(x=center[0], y=center[1], box=box, last_seen=t)
                    assigned_tracks.add(track['id'])
                    current_faces.append((box, face, track))
                face_tracks = [track for track in face_tracks if t - track['last_seen'] <= 1.0]

                phase = 'face recognition'
                if t - last_recognition_at >= self.face_recognition_interval:
                    for box, face, track in current_faces:
                        try:
                            feature = self.faces.feature(clean, face)
                            name, score, decision = self.faces.match(feature, gallery)
                        except Exception as error:
                            logger.exception('Face recognition failed; video capture will continue')
                            ai_error = f'Face recognition unavailable: {type(error).__name__}: {error}'
                            track.update(name=None, score=0.0, decision='uncertain', recognized_at=time.monotonic())
                            continue
                        if decision == 'unregistered':
                            track['unregistered_hits'] = track['unregistered_hits'] + 1 if track['decision'] == 'unregistered' else 1
                        else:
                            track['unregistered_hits'] = 0
                        track.update(name=name, score=float(score), decision=decision, recognized_at=time.monotonic())
                        if decision == 'unregistered' and track['unregistered_hits'] >= 2:
                            if track['last_alert'] is None or track['recognized_at'] - track['last_alert'] >= self.face_alert_interval:
                                x, y, right, bottom = box
                                crop = clean[y:bottom, x:right]
                                if crop.size:
                                    ok, jpg = cv2.imencode('.jpg', crop)
                                    if not ok:
                                        raise RuntimeError('OpenCV failed to encode an unmatched face alert image')
                                    self.store.event(
                                        'Not registered', 'Unmatched face — review required',
                                        round(score, 3), jpg.tobytes()
                                    )
                                    track['last_alert'] = track['recognized_at']
                    last_recognition_at = time.monotonic()

                for box, face, track in current_faces:
                    decision = track['decision']
                    score = track['score']
                    if decision == 'authorized' and track['name']:
                        auth += 1
                        label = f"AUTHORIZED - {track['name']} {score:.0%}"
                        color = (80, 220, 90)
                    elif decision == 'unregistered':
                        unknown += 1
                        label = f'NOT REGISTERED {score:.0%}'
                        color = (50, 70, 255)
                    else:
                        label = f'VERIFICATION REQUIRED {score:.0%}' if decision == 'uncertain' else 'VERIFICATION REQUIRED'
                        color = (0, 190, 255)
                    draw(box, label, color)

                if model and frame_no % 3 == 0:
                    try:
                        detections = []
                        people = 0
                        raw_hazards = []
                        for detection_model in (model, gun):
                            if detection_model is None:
                                continue
                            result = detection_model.predict(clean, imgsz=320, conf=.55, device='cpu', max_det=50, verbose=False)[0]
                            for box_data in result.boxes:
                                label = str(result.names[int(box_data.cls.item())])
                                score = float(box_data.conf.item())
                                box = tuple(map(int, box_data.xyxy[0].tolist()))
                                low = label.lower()
                                if detection_model is model and low == 'person':
                                    people += 1
                                if detection_model is gun or low in {'knife', 'gun', 'pistol', 'handgun', 'firearm', 'metal rod', 'iron pipe', 'pipe', 'wooden stick', 'baseball bat', 'hammer', 'machete', 'scissors'}:
                                    raw_hazards.append((box, label, score))
                                else:
                                    detections.append((box, label, score))
                        posed_people = []
                        if raw_hazards and pose is not None:
                            pose_result = pose.predict(clean, imgsz=320, conf=.35, device='cpu', max_det=30, verbose=False)[0]
                            if getattr(pose_result, 'keypoints', None) is not None:
                                points = pose_result.keypoints.xy.cpu().numpy()
                                confidence = getattr(pose_result.keypoints, 'conf', None)
                                confidence = confidence.cpu().numpy() if confidence is not None else None
                                person_boxes = pose_result.boxes.xyxy.cpu().numpy() if getattr(pose_result, 'boxes', None) is not None else []
                                for person_index, person_points in enumerate(points):
                                    wrists = []
                                    for wrist_index in (9, 10):
                                        if wrist_index < len(person_points):
                                            point = person_points[wrist_index]
                                            conf = confidence[person_index][wrist_index] if confidence is not None else 1.0
                                            if conf >= .25 and point[0] > 0 and point[1] > 0:
                                                wrists.append((float(point[0]), float(point[1])))
                                    if wrists and person_index < len(person_boxes):
                                        posed_people.append((tuple(map(float, person_boxes[person_index])), wrists))
                        for box, label, score in raw_hazards:
                            x1, y1, x2, y2 = box
                            margin = max(30, int(np.hypot(x2 - x1, y2 - y1) * .2))
                            held = False
                            for person_box, wrists in posed_people:
                                px1, py1, px2, py2 = person_box
                                person_margin = max(20, int(np.hypot(px2 - px1, py2 - py1) * .04))
                                person_overlaps_object = not (px2 + person_margin < x1 or px1 - person_margin > x2 or py2 + person_margin < y1 or py1 - person_margin > y2)
                                wrist_near_object = any(x1-margin <= wx <= x2+margin and y1-margin <= wy <= y2+margin for wx, wy in wrists)
                                if person_overlaps_object and wrist_near_object:
                                    held = True
                                    break
                            hand_status = ('possible hand-held' if held else
                                           'not visibly held' if posed_people else
                                           'hand-held status uncertain (no reliable pose evidence)')
                            tracking = hazard_tracks.get(label, [])
                            nearby = next((item for item in tracking if t-item['time'] <= .65 and np.hypot((x1+x2)/2-item['cx'], (y1+y2)/2-item['cy']) < max(70, width*.1)), None)
                            if nearby:
                                increment = nearby.get('frame') != frame_no
                                nearby.update(cx=(x1+x2)/2, cy=(y1+y2)/2, time=t, frame=frame_no, hits=nearby['hits']+int(increment))
                            else:
                                nearby = {'cx':(x1+x2)/2, 'cy':(y1+y2)/2, 'time':t, 'frame':frame_no, 'hits':1}
                                tracking.append(nearby)
                            hazard_tracks[label] = [item for item in tracking if t-item['time'] <= 1.5]
                            pretty = label[:1].upper() + label[1:]
                            detections.append((box, f'Potential {pretty} Detected - {hand_status}', score))
                            if nearby['hits'] >= 3:
                                summary = f'Potential {pretty} detected; {hand_status}; human verification required'
                                ok, evidence = cv2.imencode('.jpg', clean, [cv2.IMWRITE_JPEG_QUALITY, 88])
                                alert('hazard:'+label, 'Potential hazardous object', summary, round(score, 3), evidence.tobytes() if ok else None, self.hazard_alert_interval)
                        if people >= 4:
                            alert('crowd', 'Crowding', 'Four or more people detected')
                        for box, label, score in detections:
                            if label == 'person' and (box[0] + box[2]) / 2 > width * .7:
                                alert('zone', 'Zone entry', 'Person detected in marked review zone')
                    except Exception as error:
                        logger.exception('Object detection failed; face monitoring and video capture will continue')
                        ai_error = f'Object detection unavailable: {type(error).__name__}: {error}'
                        model = gun = pose = None
                        detections = []
                        people = 0
                        with self.lock:
                            self.state.update(object_model='Error')

                for box, label, score in detections:
                    draw(box, f'{label} {score:.0%}', (0, 190, 255))
                if model:
                    annotations.append(('line', (int(width * .7), 0, int(width * .7), height), '', (0, 190, 255)))
                frame_no += 1
                completed_at = time.monotonic()
                inference_fps = 1 / max(.001, completed_at - last_inference_at) if last_inference_at else 1 / max(.001, completed_at - t)
                with self.frame_condition:
                    if self.stop_event.is_set():
                        break
                    self.annotations = annotations
                    self.state.update(
                        error=ai_error, authorized=auth, unregistered=unknown,
                        people=people, objects=len(detections), inference_fps=round(inference_fps, 1)
                    )
                    last_inference_at = completed_at
                    self.frame_condition.notify_all()
        except Exception as error:
            logger.exception('Camera inference worker failed during %s', phase)
            with self.frame_condition:
                self.state.update(
                    status='Connection Failed',
                    error=f'{phase} [{backend}]: {type(error).__name__}: {error}'
                )
                if phase == 'model initialization' and objects:
                    self.state.update(object_model='Error')
                capture = self.capture
                self.stop_event.set()
                self.frame_condition.notify_all()
            if capture is not None:
                try:
                    capture.release()
                except Exception:
                    logger.exception('Failed to release the camera after inference failure')
        finally:
            with self.frame_condition:
                if self.state['status'] != 'Connection Failed':
                    self.state.update(status='Disconnected')
                self.jpeg = None
                self.thermal_jpeg = None
                self.snapshot = None
                self.annotations = []
                self.state.update(authorized=0, unregistered=0, people=0, objects=0, fps=0, inference_fps=0)
                self.frame_condition.notify_all()

    def get_snapshot(self):
        with self.lock:
            return self.snapshot

    def frames(self):
        last_sequence = 0
        while True:
            with self.frame_condition:
                self.frame_condition.wait_for(
                    lambda: self.jpeg_sequence > last_sequence or self.state['status'] != 'Connected' or self.stop_event.is_set(),
                    timeout=1
                )
                if self.state['status'] != 'Connected' or self.stop_event.is_set():
                    break
                data = self.thermal_jpeg if self.display_mode == 'thermal' else self.jpeg
                if not data:
                    last_sequence = self.jpeg_sequence
                    continue
                last_sequence = self.jpeg_sequence
            yield b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + data + b'\r\n'
