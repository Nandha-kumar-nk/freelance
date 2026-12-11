import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from datetime import datetime
import os
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from camera import Camera
from storage import Store


class FakeCapture:
    def __init__(self):
        self.frame = np.zeros((96, 160, 3), dtype=np.uint8)
        self.frame[:, :, 0] = 180
        self.released = False

    def isOpened(self):
        return True

    def set(self, _property, _value):
        return True

    def read(self):
        return (not self.released), self.frame.copy()

    def release(self):
        self.released = True


class EmptyCapture(FakeCapture):
    def __init__(self):
        super().__init__()
        self.reads = 0

    def read(self):
        self.reads += 1
        return True, np.zeros((1, 1, 3), dtype=np.uint8)


class FakeFaces:
    def __init__(self):
        self.lock = threading.RLock()
        self.frame_means = []
        self.detection_times = []
        self.feature_times = []

    def load(self):
        pass

    def detect(self, frame):
        self._record_detection(frame)
        return []

    def _record_detection(self, frame):
        self.frame_means.append(float(frame[:, :, 0].mean()))
        self.detection_times.append(time.monotonic())

    def feature(self, frame, face):
        self.feature_times.append(time.monotonic())
        return face

    def match(self, feature, gallery):
        return None, 0.0, 'unregistered'


class TimedCapture(FakeCapture):
    def __init__(self, returning_after=0):
        super().__init__()
        self.read_count = 0
        self.returning_after = returning_after

    def read(self):
        time.sleep(.01)
        self.read_count += 1
        frame = self.frame.copy()
        if not self.returning_after or self.read_count <= 25 or self.read_count > self.returning_after:
            frame[0, 0, 1] = 180
        return not self.released, frame


class MultiUnknownFaces(FakeFaces):
    def detect(self, frame):
        self._record_detection(frame)
        return [
            ((10, 10, 55, 70), np.array([1.0], dtype=np.float32)),
            ((60, 10, 105, 70), np.array([2.0], dtype=np.float32)),
            ((110, 10, 155, 70), np.array([3.0], dtype=np.float32)),
        ]

    def match(self, feature, gallery):
        if int(feature[0]) == 1:
            return 'Riley', 0.94, 'authorized'
        return None, 0.21, 'unregistered'


class ReturningUnknownFaces(FakeFaces):
    def detect(self, frame):
        self._record_detection(frame)
        if frame[0, 0, 1] == 180:
            return [((20, 10, 80, 70), np.array([1.0], dtype=np.float32))]
        return []


class SlowFaces(FakeFaces):
    def detect(self, frame):
        self._record_detection(frame)
        time.sleep(.1)
        return []


class SequenceCapture(FakeCapture):
    def __init__(self):
        super().__init__()
        self.read_count = 0

    def read(self):
        time.sleep(.002)
        self.read_count += 1
        frame = np.full((96, 160, 3), self.read_count % 200, dtype=np.uint8)
        return not self.released, frame


class CameraLifecycle(unittest.TestCase):
    def test_browser_frames_use_shared_inference_and_thermal_renderer_without_opencv_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory); faces=FakeFaces(); camera=Camera(store,faces,'models'); token='browser-session-token-1234567890'
            frame=np.zeros((96,160,3),dtype=np.uint8); frame[:,:,1]=150
            ok,jpeg=cv2.imencode('.jpg',frame); self.assertTrue(ok)
            with patch('camera.cv2.VideoCapture',side_effect=AssertionError('browser capture must not open an OpenCV device')):
                self.assertTrue(camera.start_browser(False,token))
                accepted,error=camera.submit_browser_frame(jpeg.tobytes(),token)
                self.assertTrue(accepted,error)
                deadline=time.monotonic()+2
                while not camera.stream_ready() and time.monotonic()<deadline: time.sleep(.02)
                self.assertTrue(camera.stream_ready())
                self.assertEqual(camera.status()['capture_backend'],'Browser getUserMedia')
                self.assertIsNotNone(camera.get_snapshot())
                camera.set_view('thermal')
                accepted,error=camera.submit_browser_frame(jpeg.tobytes(),token)
                self.assertTrue(accepted,error)
                deadline=time.monotonic()+2
                while camera.thermal_jpeg is None and time.monotonic()<deadline: time.sleep(.02)
                self.assertIsNotNone(camera.thermal_jpeg)
            camera.stop()

    def test_windows_webcam_candidates_include_directshow_msmf_and_default(self):
        with tempfile.TemporaryDirectory() as directory:
            camera=Camera(Store(directory),FakeFaces(),'models')
            with patch('camera.os.name','nt'):
                candidates=camera._capture_candidates(0)
            self.assertEqual([name for name,_ in candidates],['DirectShow','Media Foundation','default'])

    def test_capture_open_retries_are_bounded_and_report_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = Camera(Store(directory), FakeFaces(), directory)
            captures = [EmptyCapture(), EmptyCapture()]
            candidates = [('first', lambda: captures[0]), ('second', lambda: captures[1])]
            with patch.object(camera, '_capture_candidates', return_value=candidates):
                with self.assertRaisesRegex(RuntimeError, 'after 3 reads'):
                    camera._open_capture(0)
            self.assertEqual([capture.reads for capture in captures], [3, 3])
            self.assertTrue(all(capture.released for capture in captures))

    def test_object_models_are_cached_on_the_camera_instance(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = Camera(Store(directory), FakeFaces(), directory)
            calls = []

            class FakeYolo:
                def __init__(self, path):
                    calls.append(path)

            with patch.dict('sys.modules', {'ultralytics': SimpleNamespace(YOLO=FakeYolo)}):
                first = camera._load_object_models()
                second = camera._load_object_models()

            self.assertIs(first[0], second[0])
            self.assertEqual(len(calls), 1)

    def test_bad_optional_hazard_model_does_not_disable_base_yolo(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory)
            store.save_settings({'hazard_model_path':'hazard.pt','pose_model_path':''})
            models=Path(directory)/'models'; models.mkdir(); (models/'hazard.pt').write_bytes(b'checkpoint')
            camera=Camera(store,FakeFaces(),models)
            class FakeYolo:
                def __init__(self,path):
                    if str(path).endswith('hazard.pt'): raise ValueError('invalid optional checkpoint')
                    self.names={0:'person'}
            with patch.dict('sys.modules',{'ultralytics':SimpleNamespace(YOLO=FakeYolo)}):
                base,hazard,pose=camera._load_object_models()
            self.assertIsNotNone(base)
            self.assertIsNone(hazard)
            self.assertIsNone(pose)
            self.assertIn('invalid optional checkpoint',camera.hazard_model_error)

    def test_repeated_supported_hazard_detection_creates_review_event_with_image(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory); camera=Camera(store,FakeFaces(),directory)
            class Scalar:
                def item(self): return 0
            class DetectionBox:
                cls=Scalar(); conf=type('Confidence',(),{'item':lambda self:.91})()
                xyxy=np.array([[30,20,90,80]],dtype=np.float32)
            class Result:
                names={0:'knife'}; boxes=[DetectionBox()]
            class Model:
                names={0:'knife'}
                def predict(self,*args,**kwargs): return [Result()]
            camera._load_object_models=lambda:(Model(),None,None)
            capture=FakeCapture()
            with patch('camera.cv2.VideoCapture',return_value=capture):
                self.assertTrue(camera.start(0,True))
                deadline=time.monotonic()+3
                while not store.events() and time.monotonic()<deadline: time.sleep(.02)
                self.assertTrue(store.events(),'Three repeated detections should create a review event')
                event=store.events()[0]
                self.assertEqual(event['category'],'Potential hazardous object')
                self.assertIn('human verification required',event['detail'])
                self.assertTrue(event['image'])
                self.assertTrue(camera.stop())

    def test_start_stream_view_switch_and_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            faces = FakeFaces()
            camera = Camera(store, faces, directory)
            capture = FakeCapture()
            capture2 = FakeCapture()
            with patch('camera.cv2.VideoCapture', side_effect=[capture,capture2]):
                self.assertEqual(camera.status()['status'], 'Disconnected')
                self.assertTrue(camera.start(0, False))
                self.assertFalse(camera.start(0, False))
                deadline = time.monotonic() + 3
                while not camera.stream_ready() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(camera.stream_ready())
                original = camera.get_snapshot()
                normal = camera.jpeg
                stream = camera.frames()
                self.assertIn(b'--frame\r\n', next(stream))
                self.assertIsNotNone(original)
                self.assertIsNotNone(normal)

                camera.set_view('thermal')
                self.assertEqual(camera.status()['view'], 'thermal')
                deadline = time.monotonic() + 3
                while camera.thermal_jpeg is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertIsNotNone(camera.thermal_jpeg)
                self.assertNotEqual(camera.thermal_jpeg, normal)
                snapshot = cv2.imdecode(np.frombuffer(camera.get_snapshot(), np.uint8), cv2.IMREAD_COLOR)
                self.assertAlmostEqual(float(snapshot[:, :, 0].mean()), 180, delta=3)
                self.assertTrue(faces.frame_means)
                self.assertAlmostEqual(faces.frame_means[0], 180, delta=3)

                camera.stop()
                camera.thread.join(timeout=3)
                camera.capture_thread.join(timeout=3)
                camera.render_thread.join(timeout=3)
                self.assertFalse(camera.thread.is_alive())
                self.assertFalse(camera.capture_thread.is_alive())
                self.assertFalse(camera.render_thread.is_alive())
                self.assertEqual(camera.status()['status'], 'Disconnected')
                self.assertFalse(camera.stream_ready())
                self.assertTrue(capture.released)
                with self.assertRaises(StopIteration):
                    next(stream)
                self.assertTrue(camera.start(0,False),'Camera should restart after all workers have stopped')
                deadline=time.monotonic()+3
                while not camera.stream_ready() and time.monotonic()<deadline: time.sleep(.02)
                self.assertTrue(camera.stream_ready())
                self.assertTrue(camera.stop())
                self.assertTrue(capture2.released)

    def test_unknown_faces_alert_repeats_per_track_at_configured_interval(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            'FACE_RECOGNITION_INTERVAL_MS': '200',
            'FACE_ALERT_INTERVAL_SECONDS': '1',
        }):
            store = Store(directory)
            camera = Camera(store, MultiUnknownFaces(), directory)
            capture = TimedCapture()
            with patch('camera.cv2.VideoCapture', return_value=capture):
                self.assertTrue(camera.start(0, False))
                deadline = time.monotonic() + 4
                while len(store.events()) < 4 and time.monotonic() < deadline:
                    if camera.status()['status'] == 'Connection Failed':
                        self.fail(camera.status()['error'])
                    time.sleep(.02)
                self.assertEqual(camera.status()['authorized'], 1)
                self.assertEqual(camera.status()['unregistered'], 2)
                camera.stop()
                camera.thread.join(timeout=3)
                camera.capture_thread.join(timeout=3)
                camera.render_thread.join(timeout=3)

            events = sorted(store.events(), key=lambda event: event['time'])
            self.assertEqual(len(events), 4)
            self.assertTrue(all(event['image'] for event in events))
            self.assertTrue(all(event['score'] == 0.21 for event in events))
            times = [datetime.fromisoformat(event['time']).timestamp() for event in events]
            self.assertLess(times[1] - times[0], .3)
            self.assertLess(times[3] - times[2], .3)
            self.assertGreaterEqual(times[2] - times[1], .9)
            self.assertGreater(len(camera.faces.detection_times), len(camera.faces.feature_times))
            self.assertGreaterEqual(len(camera.faces.feature_times), 8)

    def test_face_return_after_leaving_gets_a_new_alert(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            'FACE_RECOGNITION_INTERVAL_MS': '200',
            'FACE_ALERT_INTERVAL_SECONDS': '10',
        }):
            store = Store(directory)
            camera = Camera(store, ReturningUnknownFaces(), directory)
            capture = TimedCapture(returning_after=175)
            with patch('camera.cv2.VideoCapture', return_value=capture):
                self.assertTrue(camera.start(0, False))
                deadline = time.monotonic() + 6
                while len(store.events()) < 2 and time.monotonic() < deadline:
                    if camera.status()['status'] == 'Connection Failed':
                        self.fail(camera.status()['error'])
                    time.sleep(.02)
                camera.stop()
                camera.thread.join(timeout=3)
                camera.capture_thread.join(timeout=3)
                camera.render_thread.join(timeout=3)

            events = sorted(store.events(), key=lambda event: event['time'])
            self.assertEqual(len(events), 2)
            self.assertTrue(all(event['image'] for event in events))
            times = [datetime.fromisoformat(event['time']).timestamp() for event in events]
            self.assertGreaterEqual(times[1] - times[0], 1.0)

    def test_slow_inference_processes_latest_frame_without_backlog(self):
        with tempfile.TemporaryDirectory() as directory:
            faces = SlowFaces()
            camera = Camera(Store(directory), faces, directory)
            capture = SequenceCapture()
            with patch('camera.cv2.VideoCapture', return_value=capture):
                self.assertTrue(camera.start(0, False))
                deadline = time.monotonic() + 2
                while len(faces.frame_means) < 4 and time.monotonic() < deadline:
                    time.sleep(.01)
                rendered_frames = camera.jpeg_sequence
                inference_frames = len(faces.frame_means)
                camera.stop()
                camera.thread.join(timeout=3)
                camera.capture_thread.join(timeout=3)
                camera.render_thread.join(timeout=3)

            self.assertGreaterEqual(len(faces.frame_means), 4)
            deltas = [
                (int(after) - int(before)) % 200
                for before, after in zip(faces.frame_means, faces.frame_means[1:])
            ]
            self.assertGreater(max(deltas), 5)
            self.assertGreater(capture.read_count, len(faces.frame_means) * 3)
            self.assertGreater(rendered_frames, inference_frames)

    def test_thermal_view_raw_fallback_and_switches_never_emit_normal_or_restart_capture(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            faces = FakeFaces()
            camera = Camera(store, faces, d)
            capture = FakeCapture()
            # Start directly in thermal mode while camera.jpeg is None.
            camera.set_view('thermal')
            with patch('camera.cv2.VideoCapture', return_value=capture) as vc:
                self.assertTrue(camera.start(0, False))
                deadline = time.monotonic() + 3
                while not camera.stream_ready() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(camera.stream_ready())
                # Verify raw fallback in thermal mode produces thermal-colormapped output, not blue-only normal frame.
                with camera.frame_condition:
                    camera.thermal_jpeg = None
                    camera.jpeg_sequence = 0
                    camera.frame_sequence += 1
                    camera.frame_condition.notify_all()
                gen = camera.frames()
                chunk = next(gen)
                jpg_start = chunk.find(b'\xff\xd8')
                decoded = cv2.imdecode(np.frombuffer(chunk[jpg_start:], np.uint8), cv2.IMREAD_COLOR)
                self.assertIsNotNone(decoded)
                # Normal FakeCapture has B=180, G=0, R=0; INFERNO colormap of gray(21) is NOT pure blue (B=180, R=0).
                self.assertFalse(decoded[:, :, 0].mean() > 150 and decoded[:, :, 2].mean() < 5)
                # Repeated view switches must not restart capture.
                for mode in ('normal', 'thermal', 'normal', 'thermal'):
                    self.assertEqual(camera.set_view(mode), mode)
                    self.assertEqual(camera.status()['view'], mode)
                    time.sleep(.08)
                self.assertEqual(vc.call_count, 1)
                self.assertFalse(capture.released)
                camera.stop()

    def test_recognized_faces_status_tracks_authorized_unregistered_and_leave_return(self):
        class ScenarioFaces(FakeFaces):
            def __init__(self):
                super().__init__()
                self.mode = 'mixed'

            def detect(self, frame):
                self._record_detection(frame)
                if self.mode == 'empty':
                    return []
                if self.mode == 'returned':
                    return [((10, 10, 55, 70), np.array([1.0], dtype=np.float32))]
                return [
                    ((10, 10, 55, 70), np.array([1.0], dtype=np.float32)),
                    ((60, 10, 105, 70), np.array([2.0], dtype=np.float32)),
                    ((110, 10, 155, 70), np.array([3.0], dtype=np.float32)),
                    ((10, 50, 55, 90), np.array([4.0], dtype=np.float32)),
                ]

            def match(self, feature, gallery):
                idx = int(feature[0])
                if idx == 1:
                    return 'Alice', 0.91, 'authorized'
                if idx == 2:
                    return 'Bob', 0.87, 'authorized'
                if idx == 3:
                    return None, 0.40, 'uncertain'
                return None, 0.12, 'unregistered'

        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
            'FACE_RECOGNITION_INTERVAL_MS': '200',
            'FACE_ALERT_INTERVAL_SECONDS': '10',
        }):
            store = Store(d)
            faces = ScenarioFaces()
            camera = Camera(store, faces, d)
            capture = FakeCapture()
            with patch('camera.cv2.VideoCapture', return_value=capture):
                self.assertTrue(camera.start(0, False))
                deadline = time.monotonic() + 3
                while len(camera.status()['recognized_faces']) < 3 and time.monotonic() < deadline:
                    time.sleep(.03)
                st = camera.status()
                by_status = st['recognized_faces']
                auth_names = sorted(item['name'] for item in by_status if item['status'] == 'authorized')
                unreg_items = [item for item in by_status if item['status'] == 'unregistered']
                self.assertEqual(auth_names, ['Alice', 'Bob'])
                self.assertEqual(len(unreg_items), 1)
                self.assertEqual(len({item['track_id'] for item in by_status}), 3)
                alice_track_1 = next(item['track_id'] for item in by_status if item.get('name') == 'Alice')

                # Leave view for > 1.0s so track expires, then return -> must receive a new track_id.
                faces.mode = 'empty'
                time.sleep(1.25)
                faces.mode = 'returned'
                deadline = time.monotonic() + 2
                alice_track_2 = None
                while time.monotonic() < deadline:
                    st2 = camera.status()
                    match = [item for item in st2['recognized_faces'] if item.get('name') == 'Alice']
                    if match:
                        alice_track_2 = match[0]['track_id']
                        break
                    time.sleep(.03)
                self.assertIsNotNone(alice_track_2)
                self.assertNotEqual(alice_track_1, alice_track_2)
                camera.stop()
