import cv2
import logging
import numpy as np
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)


class UnsupportedMjpegError(RuntimeError):
    """Raised when an HTTP endpoint responds with a non-MJPEG media stream."""


class MjpegStreamCapture:
    """Single-connection HTTP MJPEG reader for AI-Thinker ESP32-CAM streams."""

    SOI = b'\xff\xd8'
    EOI = b'\xff\xd9'

    def __init__(self, url, open_timeout=4.0, read_timeout=4.0, opener=None):
        self.url = url
        self.open_timeout = open_timeout
        self.read_timeout = read_timeout
        self.opener = opener or urllib.request.urlopen
        self._response = None
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._closed = False
        self._opened = False
        self.last_latency_ms = None
        self._open()

    def _open(self):
        req = urllib.request.Request(
            self.url,
            headers={'User-Agent': 'SentinelSurveillance/1.0', 'Connection': 'close', 'Accept': 'multipart/x-mixed-replace,image/jpeg,*/*'}
        )
        try:
            resp = self.opener(req, timeout=self.open_timeout)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f'ESP32-CAM HTTP {exc.code}: {exc.reason}') from exc
        except urllib.error.URLError as exc:
            reason_text = str(exc.reason)
            if 'timed out' in reason_text.lower() and self.opener is urllib.request.urlopen:
                busy_msg = self._check_stream_busy_hint()
                if busy_msg:
                    raise RuntimeError(busy_msg) from exc
            raise RuntimeError(f'ESP32-CAM unreachable ({exc.reason})') from exc
        except TimeoutError as exc:
            if self.opener is urllib.request.urlopen:
                busy_msg = self._check_stream_busy_hint()
                if busy_msg:
                    raise RuntimeError(busy_msg) from exc
            raise RuntimeError('ESP32-CAM connection timed out') from exc
        except Exception as exc:
            if self.opener is urllib.request.urlopen:
                busy_msg = self._check_stream_busy_hint()
                if busy_msg:
                    raise RuntimeError(busy_msg) from exc
            raise RuntimeError(f'ESP32-CAM connection error: {type(exc).__name__}: {exc}') from exc

        headers = getattr(resp, 'headers', None)
        content_type = (headers.get('Content-Type') or '').lower() if headers else ''
        if content_type and not any(token in content_type for token in ('multipart', 'jpeg', 'jpg', 'octet-stream')):
            try:
                resp.close()
            except Exception:
                pass
            raise UnsupportedMjpegError(f'Unexpected stream Content-Type: {content_type}')

        # Set read timeout on underlying socket if available.
        try:
            sock = getattr(getattr(resp, 'fp', None), 'raw', None)
            sock = getattr(sock, '_sock', sock)
            if sock is not None and hasattr(sock, 'settimeout'):
                sock.settimeout(self.read_timeout)
        except Exception:
            pass

        with self._lock:
            self._response = resp
            self._opened = not self._closed
            if self._closed:
                try:
                    resp.close()
                except Exception:
                    pass

    def _check_stream_busy_hint(self):
        try:
            from urllib.parse import urlsplit
            import json as _json
            parsed = urlsplit(self.url)
            if not parsed.hostname:
                return ''
            telem_url = f'{parsed.scheme}://{parsed.hostname}/api/telemetry'
            with urllib.request.urlopen(urllib.request.Request(telem_url), timeout=1.5) as r:
                data = _json.loads(r.read(8192).decode('utf-8'))
            if isinstance(data, dict) and data.get('video_recent'):
                return (
                    'ESP32-CAM stream busy: another client is already connected to :81/stream '
                    '(ESP32 supports 1 stream client at a time). Release/close the ESP32 browser preview and click Reconnect.'
                )
        except Exception:
            pass
        return ''

    def isOpened(self):
        with self._lock:
            return self._opened and not self._closed and self._response is not None

    def set(self, _property, _value):
        return True

    def read(self):
        if not self.isOpened():
            return False, None
        start = time.monotonic()
        deadline = start + max(self.read_timeout, 1.0)
        while not self._closed:
            # Extract complete JPEG using SOI/EOI markers (handles Content-Length or raw multipart).
            soi = self._buffer.find(self.SOI)
            if soi != -1:
                if soi > 0:
                    del self._buffer[:soi]
                eoi = self._buffer.find(self.EOI, 2)
                if eoi != -1:
                    jpg_bytes = bytes(self._buffer[:eoi + 2])
                    del self._buffer[:eoi + 2]
                    decode_started = time.monotonic()
                    frame = cv2.imdecode(np.frombuffer(jpg_bytes, np.uint8), cv2.IMREAD_COLOR)
                    if frame is not None and frame.size > 0:
                        elapsed_ms = (time.monotonic() - start) * 1000.0
                        decode_ms = (time.monotonic() - decode_started) * 1000.0
                        # Report real receive+decode duration; avoid misleading 0.0 ms when buffered.
                        self.last_latency_ms = round(max(elapsed_ms, decode_ms), 1) if elapsed_ms >= 0.5 else round(max(decode_ms, 0.1), 1)
                        return True, frame
                    # Corrupt JPEG frame; continue scanning next frame in buffer.
                    continue
            if time.monotonic() > deadline:
                return False, None
            with self._lock:
                resp = self._response
            if resp is None or self._closed:
                return False, None
            try:
                # Use read1() so Python returns immediately when a single 160x120 JPEG (~3-5 KB) arrives
                # instead of blocking to fill a 16 KB buffer across multiple frames.
                chunk = resp.read1(4096) if hasattr(resp, 'read1') else resp.read(2048)
            except Exception:
                return False, None
            if not chunk:
                return False, None
            self._buffer.extend(chunk)
            if len(self._buffer) > 2 * 1024 * 1024:
                # Guard against unbounded growth on malformed streams without JPEG EOI.
                del self._buffer[:-65536]
        return False, None

    def release(self):
        with self._lock:
            self._closed = True
            self._opened = False
            resp = self._response
            self._response = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


class SimulatedVideoCapture:
    """Synthetic surveillance camera source for Full Software Simulation mode."""

    def __init__(self, width=640, height=360):
        self.width = width
        self.height = height
        self._opened = True
        self._frame_idx = 0
        self.last_latency_ms = 5.0

    def isOpened(self):
        return self._opened

    def set(self, _property, _value):
        return True

    def read(self):
        if not self._opened:
            return False, None
        time.sleep(0.066)
        self._frame_idx += 1
        frame = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        frame[:] = (22, 28, 38)
        # Subtle grid lines
        for gx in range(0, self.width, 80):
            cv2.line(frame, (gx, 0), (gx, self.height), (34, 46, 62), 1)
        for gy in range(0, self.height, 60):
            cv2.line(frame, (0, gy), (self.width, gy), (34, 46, 62), 1)
        # Moving patrol marker
        cx = int(90 + ((self._frame_idx * 4) % (self.width - 180)))
        cy = int(self.height * 0.56)
        cv2.rectangle(frame, (cx - 24, cy - 60), (cx + 24, cy + 60), (50, 170, 150), 2)
        cv2.circle(frame, (cx, cy - 75), 16, (50, 170, 150), 2)
        cv2.putText(frame, 'SIMULATED CAMERA FEED (NO HARDWARE)', (18, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (120, 235, 212), 2)
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        cv2.putText(frame, f'FRAME {self._frame_idx:05d} | {stamp}', (18, self.height - 18), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (160, 180, 200), 1)
        return True, frame

    def release(self):
        self._opened = False


class Camera:
    def __init__(self, store, faces, models):
        self.store = store
        self.faces = faces
        self.models = Path(models)
        self.lock = threading.RLock()
        self.lifecycle_lock = threading.RLock()
        self.model_load_lock = threading.RLock()
        self.frame_condition = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        self.thread = None
        self.capture_thread = None
        self.render_thread = None
        self.capture = None
        self.browser_capture = False
        self.browser_session = None
        self.latest_frame = None
        self.latest_frame_at = 0.0
        self.frame_sequence = 0
        self.jpeg_sequence = 0
        self.jpeg = None
        self.thermal_jpeg = None
        self.snapshot = None
        self.display_mode = 'normal'
        self.display_size = 'fit'
        self.annotations = []
        self.annotations_source_size = (0, 0)
        self.annotations_frame_sequence = 0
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
        self.inference_fps_count = 0
        self.inference_fps_started = time.monotonic()
        self.delivery_fps_count = 0
        self.delivery_fps_started = time.monotonic()
        self.is_esp32_stream = False
        self.is_simulated_stream = False
        self.last_source = None
        self.last_objects = False
        self._next_face_track_id = 0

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
            'people': 0, 'objects': 0, 'fps': 0, 'delivery_fps': 0, 'capture_fps': 0, 'inference_fps': 0,
            'latency_ms': None, 'inference_ms': None, 'frame_age_ms': None,
            'raw_resolution': '', 'display_resolution': '', 'display_size': 'fit',
            'upscaled': False, 'upscale_note': '',
            'reconnect_count': 0,
            'object_model': 'Disabled', 'gun_model': 'Disabled', 'pose_model': 'Not configured',
            'hazard_classes': ['knife', 'baseball bat', 'scissors'],
            'source_label': 'No camera source',
            'recognized_faces': [], 'active_track_ids': []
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
                self.latest_frame_at = 0.0
                self.frame_sequence = 0
                self.jpeg_sequence = 0
                self.jpeg = None
                self.thermal_jpeg = None
                self.snapshot = None
                self.annotations = []
                self.annotations_frame_sequence = 0
                self.capture_fps_count = 0
                self.capture_fps_started = time.monotonic()
                self.render_fps_count = 0
                self.render_fps_started = time.monotonic()
                self.inference_fps_count = 0
                self.inference_fps_started = time.monotonic()
                self.delivery_fps_count = 0
                self.delivery_fps_started = time.monotonic()
                self.capture = None
                self.browser_capture = bool(browser)
                self.browser_session = browser_session if browser else None
                self.is_esp32_stream = bool(not browser and isinstance(source, str) and source.startswith(('http://', 'https://')))
                self.is_simulated_stream = bool(not browser and source == 'simulated')
                self.last_source = source
                self.last_objects = bool(objects)
                source_label = ('Laptop webcam (browser capture)' if browser else
                                'Simulated surveillance camera' if self.is_simulated_stream else
                                'ESP32-CAM live stream' if self.is_esp32_stream else 'Laptop webcam')
                self.state.update(
                    status='Connecting', error='', authorized=0, unregistered=0,
                    people=0, objects=0, fps=0, delivery_fps=0, capture_fps=0, inference_fps=0,
                    latency_ms=None, inference_ms=None, frame_age_ms=None,
                    raw_resolution='', upscaled=False, upscale_note='',
                    reconnect_count=0,
                    object_model='Loading' if objects else 'Disabled (settings off)',
                    gun_model='Loading' if objects else 'Disabled (settings off)',
                    pose_model='Loading' if objects else 'Disabled (settings off)',
                    capture_backend='Browser getUserMedia' if browser else 'Opening',
                    source_label=source_label,
                    recognized_faces=[], active_track_ids=[]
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
                    worker.join(timeout=6.0 if worker is self.thread else 1.5)
            if capture_worker and capture_worker.is_alive():
                capture_worker.join(timeout=1.5)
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
                                      fps=0, capture_fps=0, inference_fps=0, recognized_faces=[], active_track_ids=[])
                self.browser_capture = False
                self.browser_session = None
                self.is_esp32_stream = False
                self.is_simulated_stream = False
                self.frame_condition.notify_all()
            return not alive

    def reconnect(self, source, objects):
        """Stop any existing camera workers cleanly and open a single fresh connection."""
        with self.lifecycle_lock:
            self.stop()
            return self.start(source, objects)

    def status(self):
        with self.lock:
            out = dict(self.state) | {'view': self.display_mode, 'display_size': self.display_size}
            out['recognized_faces'] = [dict(item) for item in self.state.get('recognized_faces', ())]
            out['active_track_ids'] = list(self.state.get('active_track_ids', ()))
            if self.latest_frame_at and out['status'] == 'Connected':
                out['frame_age_ms'] = round(max(0.0, (time.monotonic() - self.latest_frame_at) * 1000.0), 1)
            else:
                out['frame_age_ms'] = None
            return out

    def set_display_size(self, size):
        allowed = ('fit', 'original', '320x240', '480x360', '640x480')
        if size not in allowed:
            raise ValueError('Display size must be fit, original, 320x240, 480x360, or 640x480')
        with self.lock:
            self.display_size = size
            self.state['display_size'] = size
        return size

    def stream_ready(self):
        with self.lock:
            return self.state['status'] == 'Connected' and bool(self.jpeg or self.thermal_jpeg or self.latest_frame is not None)

    def wait_ready(self, timeout=1.5):
        deadline = time.monotonic() + max(0.0, timeout)
        with self.frame_condition:
            while time.monotonic() < deadline:
                if self.stream_ready():
                    return True
                if self.stop_event.is_set() or self.state['status'] in ('Disconnected', 'Connection Failed'):
                    return False
                self.frame_condition.wait(timeout=min(0.15, max(0.01, deadline - time.monotonic())))
            return self.stream_ready()

    def set_view(self, mode):
        if mode not in ('normal', 'thermal'):
            raise ValueError('View must be normal or thermal')
        with self.frame_condition:
            self.display_mode = mode
            # Clear the newly selected view's cached buffer so frames() never serves an old frame from a prior toggle.
            if mode == 'thermal':
                self.thermal_jpeg = None
            else:
                self.jpeg = None
            self.frame_condition.notify_all()
        return mode

    def _capture_candidates(self, source):
        if source == 'simulated':
            return [('Simulated Camera', lambda: SimulatedVideoCapture())]
        if isinstance(source, str) and source.startswith(('http://', 'https://')):
            params = [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000
            ]
            return [
                ('HTTP MJPEG', lambda: MjpegStreamCapture(source)),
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
            except UnsupportedMjpegError as error:
                if capture is not None:
                    self._release_capture(capture)
                failures.append(f'{backend}: {error}')
            except Exception as error:
                if capture is not None:
                    self._release_capture(capture)
                failures.append(f'{backend}: {type(error).__name__}: {error}')
                if backend == 'HTTP MJPEG':
                    # Network unreachable / refused / timeout for ESP32 stream: fail fast with clear message.
                    break
        raise RuntimeError(f'Unable to open/read camera source {source!r}. ' + '; '.join(failures))

    def _release_capture(self, capture):
        try:
            capture.release()
        except Exception:
            logger.exception('Failed to release a camera capture handle')
        with self.lock:
            if self.capture is capture:
                self.capture = None

    def _prepare_frame(self, frame, display_size=None):
        height, width = frame.shape[:2]
        if display_size == 'original':
            return frame
        if display_size in ('320x240', '480x360', '640x480'):
            target_w = int(display_size.split('x')[0])
            target_h = max(2, int(round(height * target_w / width)))
            interp = cv2.INTER_CUBIC if target_w > width else cv2.INTER_AREA
            return cv2.resize(frame, (target_w, target_h), interpolation=interp)
        if width > 800:
            return cv2.resize(frame, (800, int(height * 800 / width)), interpolation=cv2.INTER_AREA)
        if self.is_esp32_stream and width < 320:
            target_w = 480
            target_h = max(2, int(round(height * target_w / width)))
            return cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_CUBIC)
        return frame

    @staticmethod
    def _draw_annotations(display, annotations, src_size):
        disp_h, disp_w = display.shape[:2]
        src_w, src_h = src_size if src_size and src_size[0] > 0 and src_size[1] > 0 else (disp_w, disp_h)
        sx = disp_w / float(src_w)
        sy = disp_h / float(src_h)
        placed_pills = []

        for item in annotations:
            kind = item[0]
            box = item[1]
            label = item[2]
            color = item[3]
            anchor = item[4] if len(item) > 4 else 'top'
            if kind == 'line':
                x1 = max(0, min(disp_w - 1, int(round(box[0] * sx))))
                y1 = max(0, min(disp_h - 1, int(round(box[1] * sy))))
                x2 = max(0, min(disp_w - 1, int(round(box[2] * sx))))
                y2 = max(0, min(disp_h - 1, int(round(box[3] * sy))))
                cv2.line(display, (x1, y1), (x2, y2), color, 1)
                continue

            x1 = max(0, min(disp_w - 2, int(round(box[0] * sx))))
            y1 = max(0, min(disp_h - 2, int(round(box[1] * sy))))
            x2 = max(x1 + 1, min(disp_w - 1, int(round(box[2] * sx))))
            y2 = max(y1 + 1, min(disp_h - 1, int(round(box[3] * sy))))
            cv2.rectangle(display, (x1, y1), (x2, y2), color, 2)
            if not label:
                continue

            font_scale = 0.42 if disp_w <= 360 else 0.48
            thickness = 1 if disp_w <= 360 else 2
            (tw, th), baseline = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, font_scale, thickness)
            pad_x, pad_y = 4, 4
            pill_w = min(disp_w - 2, tw + pad_x * 2)
            pill_h = th + baseline + pad_y * 2

            tx = max(0, min(disp_w - pill_w - 1, x1))
            if anchor == 'bottom':
                ty = min(disp_h - pill_h - 1, max(0, y2 - pill_h))
            else:
                ty = y1 - pill_h - 2 if y1 - pill_h - 2 >= 0 else min(disp_h - pill_h - 1, y1 + 2)

            # Stagger vertically if overlapping an existing label pill so text remains readable.
            for _ in range(5):
                collides = any(
                    not (tx + pill_w <= px or tx >= px + pw or ty + pill_h <= py or ty >= py + ph)
                    for px, py, pw, ph in placed_pills
                )
                if not collides:
                    break
                next_ty = ty + pill_h + 2
                if next_ty + pill_h <= disp_h - 1:
                    ty = next_ty
                elif ty - pill_h - 2 >= 0:
                    ty = ty - pill_h - 2
                else:
                    break

            placed_pills.append((tx, ty, pill_w, pill_h))
            cv2.rectangle(display, (tx, ty), (tx + pill_w, ty + pill_h), (12, 18, 28), -1)
            cv2.rectangle(display, (tx, ty), (tx + pill_w, ty + pill_h), color, 1)
            text_y = min(disp_h - 3, ty + pad_y + th)
            cv2.putText(display, label, (tx + pad_x, text_y), cv2.FONT_HERSHEY_SIMPLEX, font_scale, color, thickness, cv2.LINE_AA)

    def _publish_frame(self, frame, latency_ms=None):
        now = time.monotonic()
        raw_h, raw_w = frame.shape[:2]
        upscaled = bool(self.is_esp32_stream and raw_w < 320)
        with self.frame_condition:
            if self.stop_event.is_set():
                return
            if self.frame_sequence == 0:
                self.capture_fps_started = now
                self.render_fps_started = now
                self.inference_fps_started = now
                self.delivery_fps_started = now
                self.capture_fps_count = 0
                self.render_fps_count = 0
                self.inference_fps_count = 0
                self.delivery_fps_count = 0
            self.latest_frame = frame.copy()
            self.latest_frame_at = now
            self.frame_sequence += 1
            self.capture_fps_count += 1
            self.state['raw_resolution'] = f'{raw_w}x{raw_h}'
            self.state['upscaled'] = upscaled
            self.state['upscale_note'] = (
                f'Display/AI upscaled from {raw_w}x{raw_h} (does not recover missing image detail)'
                if upscaled else ''
            )
            if latency_ms is not None:
                self.state['latency_ms'] = latency_ms
            elapsed = now - self.capture_fps_started
            if elapsed >= 1:
                self.state['capture_fps'] = round(self.capture_fps_count / elapsed, 1)
                self.capture_fps_count = 0
                self.capture_fps_started = now
            self.frame_condition.notify_all()

    def render_frames(self):
        last_sequence = 0
        last_render_at = 0.0
        last_render_mode = None
        render_interval = 1 / 20
        while not self.stop_event.is_set():
            with self.frame_condition:
                self.frame_condition.wait_for(
                    lambda: (
                        self.latest_frame is not None and (
                            self.frame_sequence > last_sequence or
                            self.display_mode != last_render_mode
                        )
                    ) or self.stop_event.is_set(),
                    timeout=.5
                )
                if self.stop_event.is_set():
                    break
                mode_changed = self.display_mode != last_render_mode
                if not mode_changed:
                    remaining = render_interval - (time.monotonic() - last_render_at)
                    while remaining > 0 and not self.stop_event.is_set() and self.display_mode == last_render_mode:
                        self.frame_condition.wait(timeout=remaining)
                        remaining = render_interval - (time.monotonic() - last_render_at)
                if self.stop_event.is_set():
                    break
                if self.latest_frame is None or (self.frame_sequence <= last_sequence and self.display_mode == last_render_mode):
                    continue
                frame = self.latest_frame.copy()
                last_sequence = self.frame_sequence
                # Associate overlays with their originating frames; ignore stale overlays if AI lags far behind.
                annotations = list(self.annotations) if (self.frame_sequence - self.annotations_frame_sequence <= 15) else []
                ann_src_size = self.annotations_source_size
                render_thermal = self.display_mode == 'thermal'
                last_render_mode = self.display_mode
                disp_size_mode = self.display_size

            try:
                clean_native = self._prepare_frame(frame)
                display_base = self._prepare_frame(frame, display_size=disp_size_mode)
                disp_h, disp_w = display_base.shape[:2]
                if render_thermal:
                    display = cv2.applyColorMap(cv2.cvtColor(display_base, cv2.COLOR_BGR2GRAY), cv2.COLORMAP_INFERNO)
                else:
                    display = display_base.copy()
                self._draw_annotations(display, annotations, ann_src_size)
                ok_display, display_jpeg = cv2.imencode('.jpg', display, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if not ok_display:
                    message = 'simulated thermal' if render_thermal else 'normal'
                    raise RuntimeError(f'OpenCV failed to encode the {message} camera frame as JPEG')
                ok_snapshot, snapshot = cv2.imencode('.jpg', clean_native, [cv2.IMWRITE_JPEG_QUALITY, 90])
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
                self.state['display_resolution'] = f'{disp_w}x{disp_h}'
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
            self._publish_frame(frame, getattr(capture, 'last_latency_ms', None))
            while not self.stop_event.is_set():
                read_started = time.monotonic()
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
                            reconnect_count=reconnect_attempts,
                            error=f'{backend} read failed ({consecutive_read_failures} times); reconnect {reconnect_attempts}/{max_reconnect_attempts}'
                        )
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
                latency = getattr(capture, 'last_latency_ms', None)
                if latency is None:
                    elapsed_ms = (time.monotonic() - read_started) * 1000.0
                    latency = round(elapsed_ms, 1) if elapsed_ms >= 0.5 else None
                self._publish_frame(frame, latency)
                time.sleep(.001)
        except Exception as error:
            if not self.stop_event.is_set():
                logger.exception('Camera capture worker failed')
                with self.frame_condition:
                    self.state.update(
                        status='Connection Failed',
                        error=f'camera capture [{backend}]: {type(error).__name__}: {error}',
                        fps=0, capture_fps=0, authorized=0, unregistered=0, people=0, objects=0,
                        recognized_faces=[], active_track_ids=[]
                    )
                    self.stop_event.set()
                    self.frame_condition.notify_all()
        finally:
            if capture is not None:
                self._release_capture(capture)
            with self.frame_condition:
                self.frame_condition.notify_all()

    def warmup_async(self, objects=True):
        """Preload AI models and warm up PyTorch/YOLO inference in the background."""
        def _warm():
            dummy = np.zeros((240, 320, 3), dtype=np.uint8)
            try:
                with self.faces.lock:
                    self.faces.load()
                    self.faces.detect(dummy)
            except Exception:
                pass
            if objects:
                try:
                    base, hazard, pose = self._load_object_models()
                    if base is not None:
                        base.predict(dummy, imgsz=320, conf=.55, device='cpu', verbose=False)
                    if pose is not None:
                        pose.predict(dummy, imgsz=320, conf=.35, device='cpu', verbose=False)
                except Exception:
                    pass
        threading.Thread(target=_warm, name='sentinel-ai-warmup', daemon=True).start()

    def _load_object_models(self):
        with self.model_load_lock:
            settings = self.store.settings()
            config = (settings.get('hazard_model_path', ''), settings.get('pose_model_path', ''))
            if not self.object_models_loaded or config != self.object_model_config:
                from ultralytics import YOLO
                if self.stop_event.is_set():
                    return self.object_model, self.gun_model, self.pose_model
                self.hazard_model_path = settings.get('hazard_model_path', '')
                self.pose_model_path = settings.get('pose_model_path', '')
                path = self.models / 'yolov8n.pt'
                if self.object_model is None:
                    self.object_model = YOLO(str(path) if path.exists() else 'yolov8n.pt')
                if self.stop_event.is_set():
                    return self.object_model, self.gun_model, self.pose_model
                hazard_path = self.models / self.hazard_model_path if self.hazard_model_path else self.models / 'gun.pt'
                self.gun_model = None
                self.hazard_model_error = ''
                if hazard_path.is_file():
                    try:
                        self.gun_model = YOLO(str(hazard_path))
                    except Exception as error:
                        self.hazard_model_error = f'{type(error).__name__}: {error}'
                        logger.exception('Optional hazard checkpoint failed; bundled object detection remains enabled')
                if self.stop_event.is_set():
                    return self.object_model, self.gun_model, self.pose_model
                pose_path = self.models / self.pose_model_path if self.pose_model_path else self.models / 'yolov8n-pose.pt'
                self.pose_model = None
                self.pose_model_error = ''
                if pose_path.is_file():
                    try:
                        self.pose_model = YOLO(str(pose_path))
                    except Exception as error:
                        self.pose_model = None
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
            frame_no = 0
            people = 0
            detections = []
            detections_at = 0.0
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
                frame = self._prepare_frame(frame)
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
                            self.state.update(object_model='Loaded', gun_model='Loaded' if gun else (('Error: ' + self.hazard_model_error) if self.hazard_model_error else ('Not configured (optional)' if not self.hazard_model_path else 'Weights missing: ' + self.hazard_model_path)),
                                              pose_model='Loaded' if pose else (('Error: ' + self.pose_model_error) if self.pose_model_error else ('Weights missing: ' + (self.pose_model_path or 'yolov8n-pose.pt'))),
                                              hazard_classes=sorted(set(supported)))
                        elif not objects:
                            self.state.update(object_model='Disabled (settings off)', gun_model='Disabled (settings off)', pose_model='Disabled (settings off)')
                        elif self.state['object_model'] != 'Error':
                            self.state.update(object_model='Error', gun_model='Error')
                    initialized = True
                    t = time.monotonic()

                def draw(box, label, color, anchor='top'):
                    annotations.append(('box', box, label, color, anchor))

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
                        self._next_face_track_id += 1
                        track = {
                            'id': self._next_face_track_id, 'x': center[0], 'y': center[1], 'box': box,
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

                recognized_faces = []
                active_track_ids = [track['id'] for track in face_tracks]
                for box, face, track in current_faces:
                    decision = track['decision']
                    score = track['score']
                    if decision == 'authorized' and track['name']:
                        auth += 1
                        label = f"AUTH: {track['name']} {score:.0%}"
                        color = (80, 220, 90)
                        recognized_faces.append({
                            'track_id': track['id'],
                            'status': 'authorized',
                            'name': track['name'],
                        })
                    elif decision == 'unregistered':
                        unknown += 1
                        label = 'UNREGISTERED (REVIEW)' if not gallery else f'UNREGISTERED {score:.0%}'
                        color = (50, 70, 255)
                        if track['unregistered_hits'] >= 2:
                            recognized_faces.append({
                                'track_id': track['id'],
                                'status': 'unregistered',
                                'name': None,
                            })
                    else:
                        label = f'VERIFY? {score:.0%}' if decision == 'uncertain' else 'VERIFY?'
                        color = (0, 190, 255)
                    draw(box, label, color, anchor='top')

                run_objects = bool(model) and (frame_no % 3 == 0 or (self.is_esp32_stream and self.state.get('capture_fps', 0) <= 8))
                if run_objects:
                    try:
                        detections = []
                        detections_at = t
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
                            short_hand = 'held?' if held else ('not held' if posed_people else 'pose?')
                            detections.append((box, f'? {pretty} ({short_hand})', score))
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

                # Expire stale object detections so old boxes are never drawn repeatedly on new frames.
                if detections and (t - detections_at > 1.2):
                    detections = []
                    people = 0

                face_centers = [((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0) for b, _, _ in current_faces]
                for box, label, score in detections:
                    if label.lower() == 'person':
                        px1, py1, px2, py2 = box
                        has_face = any(px1 - 20 <= fx <= px2 + 20 and py1 - 20 <= fy <= py2 + 20 for fx, fy in face_centers)
                        draw(box, f'Person {score:.0%}', (0, 190, 255), anchor='bottom' if has_face else 'top')
                    else:
                        draw(box, f'{label} {score:.0%}', (0, 190, 255), anchor='top')
                if model:
                    annotations.append(('line', (int(width * .7), 0, int(width * .7), height), '', (0, 190, 255)))
                frame_no += 1
                completed_at = time.monotonic()
                inference_ms = round((completed_at - t) * 1000.0, 1)
                with self.frame_condition:
                    if self.stop_event.is_set():
                        break
                    self.annotations = annotations
                    self.annotations_source_size = (width, height)
                    self.annotations_frame_sequence = last_frame_sequence
                    self.inference_fps_count += 1
                    inf_elapsed = completed_at - self.inference_fps_started
                    if inf_elapsed >= 1.0:
                        self.state['inference_fps'] = round(self.inference_fps_count / inf_elapsed, 1)
                        self.inference_fps_count = 0
                        self.inference_fps_started = completed_at
                    elif self.state.get('inference_fps', 0) == 0:
                        self.state['inference_fps'] = round(self.inference_fps_count / max(0.25, inf_elapsed), 1)
                    self.state.update(
                        error=ai_error, authorized=auth, unregistered=unknown,
                        people=people, objects=len(detections), inference_ms=inference_ms,
                        recognized_faces=recognized_faces, active_track_ids=active_track_ids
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
                self.state.update(authorized=0, unregistered=0, people=0, objects=0, fps=0, delivery_fps=0, inference_fps=0, inference_ms=None, frame_age_ms=None, recognized_faces=[], active_track_ids=[])
                self.frame_condition.notify_all()

    def get_snapshot(self):
        with self.lock:
            return self.snapshot

    def frames(self):
        last_sequence = 0
        last_raw_sequence = 0
        while True:
            raw_fallback = None
            fallback_thermal = False
            with self.frame_condition:
                self.frame_condition.wait_for(
                    lambda: (
                        self.jpeg_sequence > last_sequence or
                        ((self.thermal_jpeg if self.display_mode == 'thermal' else self.jpeg) is None and self.latest_frame is not None and self.frame_sequence > last_raw_sequence) or
                        self.state['status'] not in ('Connected', 'Connecting') or
                        self.stop_event.is_set()
                    ),
                    timeout=1.0
                )
                if self.state['status'] not in ('Connected', 'Connecting') or self.stop_event.is_set():
                    break
                fallback_thermal = self.display_mode == 'thermal'
                if self.jpeg_sequence > last_sequence:
                    data = self.thermal_jpeg if fallback_thermal else self.jpeg
                    last_sequence = self.jpeg_sequence
                else:
                    data = None
                if data is None and self.latest_frame is not None and self.frame_sequence > last_raw_sequence:
                    raw_fallback = self.latest_frame.copy()
                    last_raw_sequence = self.frame_sequence
            if data is None and raw_fallback is not None:
                # Deliver raw captured frame immediately if processed/rendered frame is not ready yet,
                # preserving the active thermal/normal display mode.
                prepared = self._prepare_frame(raw_fallback, display_size=self.display_size)
                if fallback_thermal:
                    prepared = cv2.applyColorMap(cv2.cvtColor(prepared, cv2.COLOR_BGR2GRAY), cv2.COLORMAP_INFERNO)
                ok, encoded = cv2.imencode('.jpg', prepared, [cv2.IMWRITE_JPEG_QUALITY, 85])
                data = encoded.tobytes() if ok else None
            if not data:
                continue
            now = time.monotonic()
            with self.lock:
                self.delivery_fps_count += 1
                elapsed = now - self.delivery_fps_started
                if elapsed >= 1.0:
                    self.state['delivery_fps'] = round(self.delivery_fps_count / elapsed, 1)
                    self.delivery_fps_count = 0
                    self.delivery_fps_started = now
            header = (
                f'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(data)}\r\n\r\n'
            ).encode('ascii')
            yield header + data + b'\r\n'
