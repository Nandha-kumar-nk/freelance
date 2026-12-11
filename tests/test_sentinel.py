"""Comprehensive automated tests for Sentinel modes, MJPEG streaming, simulation, and safety."""
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

import cv2
import numpy as np

import app as app_module
import camera as camera_module
import config as config_module
import robot as robot_module
import simulation as simulation_module
import storage as storage_module
import vision as vision_module
from app import create_app, ensure_default_runtime_settings
from camera import Camera, MjpegStreamCapture, SimulatedVideoCapture
from robot import Robot
from simulation import SimulationController
from storage import Store


class FakeFaces:
    def __init__(self):
        self.lock = threading.RLock()

    def load(self):
        pass

    def detect(self, frame):
        return []

    def extract(self, frame):
        return []

    def quality(self, frame, box):
        return True, ''


class FakeStreamResponse:
    def __init__(self, payload, content_type='multipart/x-mixed-replace; boundary=frame', chunk_size=256):
        self._buf = io.BytesIO(payload)
        self._chunk_size = chunk_size
        self.headers = {'Content-Type': content_type}
        self.closed = False

    def read(self, n=-1):
        if self.closed:
            return b''
        return self._buf.read(min(n if n > 0 else self._chunk_size, self._chunk_size))

    def close(self):
        self.closed = True


class SentinelFeatureTests(unittest.TestCase):
    def test_module_imports(self):
        for mod in (app_module, camera_module, config_module, robot_module, simulation_module, storage_module, vision_module):
            self.assertIsNotNone(mod)

    def test_sqlite_initialization_and_default_runtime_settings(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            ensure_default_runtime_settings(store)
            s = store.settings()
            self.assertEqual(s['operating_mode'], 'live_camera_sim')
            self.assertEqual(s['camera_source'], 'esp32')
            self.assertEqual(s['esp32_ip'], '10.100.122.155')
            self.assertEqual(s['esp32_url'], 'http://10.100.122.155:81/stream')
            self.assertEqual(s['robot_url'], 'http://10.100.122.155/api/command')
            self.assertTrue(s['objects_enabled'])
            # Second call preserves user changes.
            store.save_settings({'esp32_ip': '10.15.44.200', 'esp32_url': 'http://10.15.44.200:81/stream'})
            ensure_default_runtime_settings(store)
            self.assertEqual(store.settings()['esp32_url'], 'http://10.15.44.200:81/stream')

    def test_mjpeg_stream_decoding_and_release(self):
        img1 = np.zeros((120, 160, 3), dtype=np.uint8)
        img1[:, :, 1] = 200
        img2 = np.zeros((120, 160, 3), dtype=np.uint8)
        img2[:, :, 2] = 220
        ok1, j1 = cv2.imencode('.jpg', img1)
        ok2, j2 = cv2.imencode('.jpg', img2)
        self.assertTrue(ok1 and ok2)
        payload = (
            b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ' + str(len(j1)).encode() + b'\r\n\r\n' + j1.tobytes() + b'\r\n'
            b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ' + str(len(j2)).encode() + b'\r\n\r\n' + j2.tobytes() + b'\r\n'
        )
        fake_resp = FakeStreamResponse(payload)
        cap = MjpegStreamCapture('http://10.15.44.155:81/stream', opener=lambda req, timeout: fake_resp)
        self.assertTrue(cap.isOpened())
        ok, f1 = cap.read()
        self.assertTrue(ok)
        self.assertEqual(f1.shape, (120, 160, 3))
        self.assertIsNotNone(cap.last_latency_ms)
        ok, f2 = cap.read()
        self.assertTrue(ok)
        self.assertEqual(f2.shape, (120, 160, 3))
        cap.release()
        self.assertFalse(cap.isOpened())
        self.assertTrue(fake_resp.closed)

    def test_simulated_camera_start_stop_reconnect_and_no_duplicate_connections(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            cam = Camera(store, FakeFaces(), d)
            self.assertTrue(cam.start('simulated', False))
            # Duplicate start must be rejected so only one capture worker runs.
            self.assertFalse(cam.start('simulated', False))
            deadline = time.monotonic() + 3.0
            while not cam.stream_ready() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(cam.stream_ready())
            status = cam.status()
            self.assertEqual(status['capture_backend'], 'Simulated Camera')
            self.assertEqual(status['raw_resolution'], '640x360')
            # Multiple consumers share the same underlying render buffer via frames().
            stream1 = cam.frames()
            stream2 = cam.frames()
            self.assertIn(b'--frame\r\n', next(stream1))
            self.assertIn(b'--frame\r\n', next(stream2))
            self.assertTrue(cam.reconnect('simulated', False))
            deadline = time.monotonic() + 3.0
            while not cam.stream_ready() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(cam.stream_ready())
            self.assertTrue(cam.stop())
            self.assertEqual(cam.status()['status'], 'Disconnected')

    def test_esp32_low_res_stream_upscales_and_notes_limitation(self):
        img = np.zeros((120, 160, 3), dtype=np.uint8)
        img[:, :, 0] = 160
        ok, jpg = cv2.imencode('.jpg', img)
        self.assertTrue(ok)
        frame_bytes = b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + jpg.tobytes() + b'\r\n'
        open_calls = []

        class LoopingResponse(FakeStreamResponse):
            def read(self, n=-1):
                if self.closed:
                    return b''
                data = super().read(n)
                if not data:
                    self._buf.seek(0)
                    time.sleep(0.01)
                    data = super().read(n)
                return data

        def opener(req, timeout):
            open_calls.append(req.full_url)
            return LoopingResponse(frame_bytes)

        with tempfile.TemporaryDirectory() as d:
            cam = Camera(Store(d), FakeFaces(), d)
            with patch('camera.MjpegStreamCapture', side_effect=lambda url: MjpegStreamCapture(url, opener=opener)):
                self.assertTrue(cam.start('http://10.15.44.155:81/stream', False))
                self.assertFalse(cam.start('http://10.15.44.155:81/stream', False))
                deadline = time.monotonic() + 3.0
                while not cam.stream_ready() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(cam.stream_ready())
                st = cam.status()
                self.assertEqual(st['raw_resolution'], '160x120')
                self.assertTrue(st['upscaled'])
                self.assertIn('does not recover missing image detail', st['upscale_note'])
                self.assertEqual(len(open_calls), 1)
                self.assertTrue(cam.stop())

    def test_combined_anomaly_or_logic_dedup_and_hold_duration(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            sim = SimulationController(store=store, snapshot_provider=lambda: b'fakejpeg')
            try:
                t0 = 100.0
                s = sim.state(now=t0)['telemetry']
                self.assertFalse(s['anomaly_detected'])
                self.assertEqual(s['anomaly_status'], 'SYSTEM NORMAL')
                self.assertEqual(len(store.events()), 0)

                # Temperature anomaly only -> ANOMALY DETECTED + single SQLite event
                s = sim.update_inputs(temp_anomaly=True, _now=t0 + 1.0)['telemetry']
                self.assertTrue(s['anomaly_detected'])
                self.assertEqual(s['anomaly_status'], 'ANOMALY DETECTED')
                self.assertEqual(len(store.events()), 1)

                # Continuous activation (both on) must NOT create duplicate SQLite entries
                s = sim.update_inputs(metal_detected=True, _now=t0 + 2.0)['telemetry']
                self.assertTrue(s['anomaly_detected'])
                self.assertEqual(s['anomaly_status'], 'ANOMALY DETECTED')
                self.assertEqual(len(store.events()), 1)

                # Temp off, metal still on -> still ANOMALY DETECTED, still 1 event
                s = sim.update_inputs(temp_anomaly=False, _now=t0 + 2.5)['telemetry']
                self.assertTrue(s['anomaly_detected'])
                self.assertEqual(s['anomaly_status'], 'ANOMALY DETECTED')
                self.assertEqual(len(store.events()), 1)

                # Both off -> live sensor returns to SYSTEM NORMAL, banner stays active >= 5s
                s = sim.update_inputs(metal_detected=False, _now=t0 + 3.0)['telemetry']
                self.assertFalse(s['anomaly_detected'])
                self.assertEqual(s['anomaly_status'], 'SYSTEM NORMAL')
                self.assertTrue(s['anomaly_alert_active'])
                self.assertEqual(s['anomaly_banner_status'], 'ANOMALY DETECTED')

                # After 5 seconds hold window expires, banner clears
                s_later = sim.state(now=t0 + 8.5)['telemetry']
                self.assertFalse(s_later['anomaly_alert_active'])
                self.assertEqual(s_later['anomaly_banner_status'], 'SYSTEM NORMAL')

                # New rising edge (metal only) records a second event
                s = sim.update_inputs(metal_detected=True, _now=t0 + 9.0)['telemetry']
                self.assertTrue(s['anomaly_detected'])
                self.assertEqual(len(store.events()), 2)
                self.assertTrue(store.events()[0]['image'])
            finally:
                sim.close()

    def test_manual_driving_continuous_and_no_ultrasonic_restriction(self):
        with tempfile.TemporaryDirectory() as d:
            sim = SimulationController(store=Store(d))
            try:
                # Set obstacle at minimum 2 cm: manual forward MUST still work!
                sim.update_inputs(distance_cm=2.0, _now=10.0)
                st = sim.command('forward', _now=10.1)
                self.assertEqual(st['movement'], 'forward')
                self.assertEqual(st['telemetry']['status'], 'MANUAL_CONTINUOUS')

                # Continuous reverse movement
                st = sim.command('backward', _now=11.0)
                self.assertEqual(st['movement'], 'backward')

                # Stop and emergency stop / reset
                st = sim.command('stop', _now=12.0)
                self.assertEqual(st['movement'], 'stop')

                st = sim.command('estop', _now=13.0)
                self.assertTrue(st['telemetry']['emergency'])
                self.assertEqual(st['movement'], 'stop')
                self.assertRaisesRegex(RuntimeError, 'Emergency stop', sim.command, 'forward', _now=13.1)

                st = sim.command('reset', _now=14.0)
                self.assertFalse(st['telemetry']['emergency'])
                st = sim.command('forward', _now=14.1)
                self.assertEqual(st['movement'], 'forward')
            finally:
                sim.close()

    def test_autonomous_navigation_state_machine_and_safety_limits(self):
        with tempfile.TemporaryDirectory() as d:
            sim = SimulationController(store=Store(d))
            try:
                t = 100.0
                sim.update_inputs(distance_cm=150.0, _now=t)
                st = sim.command('autonomous', _now=t)
                self.assertEqual(st['mode'], 'autonomous')
                self.assertEqual(st['movement'], 'forward')

                # Obstacle at 60 cm -> stop and turn right for ~350 ms
                t += 0.2
                st = sim.update_inputs(distance_cm=60.0, _now=t)
                self.assertEqual(st['movement'], 'right')
                self.assertEqual(st['telemetry']['status'], 'AVOIDING_RIGHT')
                self.assertEqual(st['telemetry']['auto_right_turns'], 1)

                # After 350 ms -> stop briefly to recheck
                t += 0.36
                st = sim.step(now=t)
                self.assertEqual(st['movement'], 'stop')
                self.assertEqual(st['telemetry']['status'], 'RECHECK')

                # Obstacle still at 62 cm (< 65 cm resume threshold) -> turn right again
                t += 0.1
                sim.update_inputs(distance_cm=62.0, _now=t)
                st = sim.step(now=t)
                self.assertEqual(st['movement'], 'right')
                self.assertEqual(st['telemetry']['auto_right_turns'], 2)

                # Finish second turn -> recheck -> path clear at 65 cm -> resume forward
                t += 0.36
                sim.step(now=t)
                t += 0.1
                st = sim.update_inputs(distance_cm=65.0, _now=t)
                self.assertEqual(st['movement'], 'forward')
                self.assertEqual(st['telemetry']['status'], 'AUTO_FORWARD')
                self.assertEqual(st['telemetry']['auto_right_turns'], 0)

                # Invalid ultrasonic reading pauses movement, and persistent failure exits auto safely
                t += 0.2
                st = sim.update_inputs(ultrasonic_failed=True, _now=t)
                self.assertEqual(st['movement'], 'stop')
                self.assertEqual(st['telemetry']['status'], 'AUTO_WAIT_ECHO')
                t += 3.1
                st = sim.step(now=t)
                self.assertEqual(st['mode'], 'manual')
                self.assertEqual(st['movement'], 'stop')
                self.assertEqual(st['telemetry']['status'], 'AUTO_NO_ECHO_TIMEOUT')

                # Consecutive right-turn safety cap (MAX_AUTO_TURNS = 12)
                sim.update_inputs(ultrasonic_failed=False, distance_cm=40.0, _now=t)
                st = sim.command('autonomous', _now=t)
                for _ in range(11):
                    t += 0.36
                    sim.step(now=t)
                    t += 0.1
                    sim.step(now=t)
                self.assertEqual(sim.state(now=t)['telemetry']['auto_right_turns'], 12)
                t += 0.36
                sim.step(now=t)
                t += 0.1
                st = sim.step(now=t)
                self.assertEqual(st['mode'], 'manual')
                self.assertEqual(st['movement'], 'stop')
                self.assertEqual(st['telemetry']['status'], 'AUTO_BLOCKED')
            finally:
                sim.close()

    def test_simulation_modes_block_hardware_requests_and_api_routes_work(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            ensure_default_runtime_settings(store)
            robot = Robot()
            app = create_app(store=store, faces=FakeFaces(), robot=robot)
            app.testing = True
            c = app.test_client()

            for page in ('dashboard', 'register', 'persons', 'events', 'robot', 'settings'):
                self.assertEqual(c.get('/' + page).status_code, 200)

            with c.session_transaction() as sess:
                csrf = sess['csrf']
            headers = {'X-CSRF-Token': csrf}

            with patch('robot.urllib.request.urlopen', side_effect=AssertionError('Must not contact ESP32 during simulation')):
                st = c.get('/api/status')
                self.assertEqual(st.status_code, 200)
                self.assertEqual(st.json['operating_mode'], 'live_camera_sim')
                self.assertEqual(st.json['mode_badge'], 'LIVE CAMERA + SIMULATION')
                self.assertTrue(st.json['is_simulation'])

                # Simulated controls & robot endpoints work without any hardware network calls
                sim_res = c.post('/api/simulation', json={'temp_anomaly': True, 'distance_cm': 10}, headers=headers)
                self.assertEqual(sim_res.status_code, 200)
                self.assertTrue(sim_res.json['telemetry']['anomaly_detected'])

                move_res = c.post('/api/robot', json={'command': 'forward'}, headers=headers)
                self.assertEqual(move_res.status_code, 200)
                self.assertEqual(move_res.json['movement'], 'forward')
                self.assertFalse(move_res.json['connected'])
                self.assertTrue(move_res.json['simulated'])

                diag = c.get('/api/diagnostics')
                self.assertEqual(diag.status_code, 200)
                self.assertEqual(diag.json['mode_badge'], 'LIVE CAMERA + SIMULATION')

                reset_res = c.post('/api/simulation/reset', json={}, headers=headers)
                self.assertEqual(reset_res.status_code, 200)
                self.assertFalse(reset_res.json['telemetry']['anomaly_detected'])
            robot.close()

    def test_camera_only_firmware_and_missing_hardware_telemetry_disable_movement(self):
        robot = Robot()
        robot.set_url('http://10.15.44.155')
        try:
            # HTTP 404 on /api/telemetry -> camera-only firmware detected -> movement blocked
            http_404 = urllib.error.HTTPError('http://10.15.44.155/api/telemetry', 404, 'Not Found', {}, None)
            with patch('robot.urllib.request.urlopen', side_effect=http_404):
                res = robot.connect()
            self.assertFalse(res['connected'])
            self.assertTrue(res['camera_only_firmware'])
            self.assertRaisesRegex(RuntimeError, 'Camera-only firmware', robot.command, 'forward')

            # Explicit CAMERA_ONLY JSON payload -> movement blocked
            class Reply:
                def __init__(self, data):
                    self.data = data

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

                def read(self, *args):
                    return self.data

            cam_only_json = json.dumps({'hardware': 'CAMERA_ONLY', 'camera_ready': True}).encode()
            with patch('robot.urllib.request.urlopen', return_value=Reply(cam_only_json)):
                res = robot.connect()
            self.assertFalse(res['connected'])
            self.assertTrue(res['camera_only_firmware'])

            # Full hardware telemetry WITHOUT anomaly_detected reports UNAVAILABLE rather than inventing values
            hw_json = json.dumps({
                'camera_ready': True, 'network_ready': True, 'video_recent': True,
                'distance_cm': 100, 'mode': 'manual', 'movement': 'stop', 'emergency': False,
                'temperature_status': 'DISABLED', 'lcd_ready': True, 'status': 'STOPPED',
                'last_command': 'stop', 'frames_sent': 1, 'auto_available': True, 'control_revision': 1
            }).encode()
            with patch('robot.urllib.request.urlopen', return_value=Reply(hw_json)):
                res = robot.connect()
            self.assertTrue(res['connected'])
            self.assertFalse(res['anomaly_supported'])
            self.assertEqual(res['anomaly_status'], 'UNAVAILABLE')
        finally:
            robot.close()

    def test_delayed_heartbeat_does_not_override_stop(self):
        class Reply:
            def __init__(self, data):
                self.data = data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self, *args):
                return self.data

        robot = Robot()
        robot.set_url('http://10.15.44.155')
        try:
            telemetry = {
                'camera_ready': True, 'network_ready': True, 'video_recent': True,
                'distance_cm': 100, 'mode': 'manual', 'movement': 'stop', 'emergency': False,
                'temperature_status': 'DISABLED', 'lcd_ready': True, 'status': 'STOPPED',
                'last_command': 'stop', 'frames_sent': 1, 'auto_available': True, 'control_revision': 5
            }
            with patch('robot.urllib.request.urlopen', return_value=Reply(json.dumps(telemetry).encode())):
                self.assertTrue(robot.connect()['connected'])
            with patch('robot.urllib.request.urlopen', return_value=Reply(b'{"ok":true,"mode":"manual","movement":"forward","emergency":false,"control_revision":6}')):
                robot.command('forward')

            hb_started = threading.Event()
            release_hb = threading.Event()

            def delayed_urlopen(req, timeout):
                body = json.loads(req.data)
                if body['command'] == 'manual_heartbeat':
                    hb_started.set()
                    release_hb.wait(2.0)
                    return Reply(b'{"ok":true,"mode":"autonomous","movement":"forward","emergency":false,"control_revision":6}')
                return Reply(b'{"ok":true,"mode":"manual","movement":"stop","emergency":false,"control_revision":7}')

            with patch('robot.urllib.request.urlopen', side_effect=delayed_urlopen):
                t = threading.Thread(target=lambda: robot._send_command('manual_heartbeat', revision=6))
                t.start()
                self.assertTrue(hb_started.wait(1.0))
                # Issue stop concurrently while heartbeat is waiting on network
                stop_thread = threading.Thread(target=lambda: robot.command('stop'))
                stop_thread.start()
                time.sleep(0.05)
                release_hb.set()
                t.join(timeout=2.0)
                stop_thread.join(timeout=2.0)

            self.assertEqual(robot.status()['movement'], 'stop')
            self.assertEqual(robot.status()['mode'], 'manual')
        finally:
            robot.close()

    def test_motor_speed_conversion_live_adjustment_and_zero_speed_stop(self):
        with tempfile.TemporaryDirectory() as d:
            sim = SimulationController(store=Store(d))
            try:
                # Default speed 50% -> PWM 128
                st = sim.state(now=10.0)
                self.assertEqual(st['speed_percent'], 50)
                self.assertEqual(st['pwm_duty'], 128)
                self.assertEqual(SimulationController.speed_to_pwm(0), 0)
                self.assertEqual(SimulationController.speed_to_pwm(25), 64)
                self.assertEqual(SimulationController.speed_to_pwm(75), 191)
                self.assertEqual(SimulationController.speed_to_pwm(100), 255)

                # Move forward and adjust speed live while moving
                st = sim.command('forward', _now=10.1)
                self.assertEqual(st['left_motor_speed'], 50)
                self.assertEqual(st['right_motor_speed'], 50)
                st = sim.set_speed(80, _now=10.2)
                self.assertEqual(st['movement'], 'forward')
                self.assertEqual(st['left_motor_speed'], 80)
                self.assertEqual(st['right_motor_speed'], 80)
                self.assertEqual(st['pwm_duty'], 204)

                # All 4 manual directions reflect speed cleanly
                for direction in ('backward', 'left', 'right', 'forward'):
                    st = sim.command(direction, _now=10.3)
                    self.assertEqual(st['movement'], direction)

                # Setting speed to 0% stops movement & cancels active movement command
                st = sim.set_speed(0, _now=10.4)
                self.assertEqual(st['movement'], 'stop')
                self.assertEqual(st['left_motor_speed'], 0)
                self.assertEqual(st['right_motor_speed'], 0)
                self.assertEqual(st['telemetry']['last_command'], 'stop')

                # Increasing speed back to 50% must NOT auto-restart movement
                st = sim.set_speed(50, _now=10.5)
                self.assertEqual(st['movement'], 'stop')
                self.assertEqual(st['left_motor_speed'], 0)
                self.assertEqual(st['right_motor_speed'], 0)
            finally:
                sim.close()

    def test_autonomous_turn_speed_cap_and_ultrasonic_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            sim = SimulationController(store=Store(d), max_auto_turn_speed=60)
            try:
                t = 200.0
                sim.set_speed(90, _now=t)
                sim.update_inputs(distance_cm=150.0, _now=t)
                st = sim.command('autonomous', _now=t)
                self.assertEqual(st['movement'], 'forward')
                self.assertEqual(st['effective_speed_percent'], 90)

                # Obstacle at 55 cm -> turn right capped at 60%
                t += 0.2
                st = sim.update_inputs(distance_cm=55.0, _now=t)
                self.assertEqual(st['movement'], 'right')
                self.assertEqual(st['effective_speed_percent'], 60)

                # Invalid ultrasonic pauses movement, then valid reading within 3s resumes auto
                t += 0.1
                st = sim.update_inputs(ultrasonic_failed=True, _now=t)
                self.assertEqual(st['movement'], 'stop')
                self.assertEqual(st['telemetry']['status'], 'AUTO_WAIT_ECHO')

                t += 1.0
                st = sim.update_inputs(ultrasonic_failed=False, distance_cm=100.0, _now=t)
                self.assertEqual(st['mode'], 'autonomous')
                self.assertEqual(st['movement'], 'forward')
                self.assertEqual(st['effective_speed_percent'], 90)
            finally:
                sim.close()

    def test_virtual_16x2_lcd_rotates_and_respects_16_char_limit(self):
        with tempfile.TemporaryDirectory() as d:
            sim = SimulationController(store=Store(d))
            try:
                sim.update_inputs(distance_cm=85.0, _now=0.0)
                sim.command('forward', _now=0.0)
                # Page 0 (t=0.0s)
                p0 = sim.state(now=0.0)['telemetry']['lcd_lines']
                # Page 1 (t=2.6s)
                p1 = sim.state(now=2.6)['telemetry']['lcd_lines']
                # Page 2 (t=5.1s)
                p2 = sim.state(now=5.1)['telemetry']['lcd_lines']
                for lines in (p0, p1, p2):
                    self.assertEqual(len(lines), 2)
                    self.assertTrue(all(len(row) == 16 for row in lines))
                self.assertIn('SENTINEL ONLINE', p0[0])
                self.assertIn('MODE: MANUAL', p0[1])
                self.assertIn('MOTOR: FORWARD', p1[0])
                self.assertIn('SPEED: 50%', p1[1])
                self.assertIn('DISTANCE: 85 CM', p2[0])
                self.assertIn('SYSTEM NORMAL', p2[1])

                # Anomaly overrides rotation
                pa = sim.update_inputs(temp_anomaly=True, _now=5.2)['telemetry']['lcd_lines']
                self.assertIn('ANOMALY DETECTED', pa[0])
                self.assertIn('CHECK SURROUND', pa[1])
                self.assertTrue(all(len(row) == 16 for row in pa))
            finally:
                sim.close()

    def test_speed_api_endpoint_and_hardware_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            ensure_default_runtime_settings(store)
            robot = Robot()
            app = create_app(store=store, faces=FakeFaces(), robot=robot)
            app.testing = True
            c = app.test_client()
            c.get('/robot')
            with c.session_transaction() as sess:
                csrf = sess['csrf']
            headers = {'X-CSRF-Token': csrf}
            with patch('robot.urllib.request.urlopen', side_effect=AssertionError('Physical speed endpoint must not be called in simulation')):
                r = c.post('/api/robot/speed', json={'speed_percent': 75}, headers=headers)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json['speed_percent'], 75)
                self.assertEqual(r.json['pwm_duty'], 191)
                self.assertFalse(r.json['connected'])
            robot.close()

    def test_python_dependencies_and_real_ai_models_load_and_infer(self):
        import flask, ultralytics, torch
        self.assertIsNotNone(flask)
        self.assertIsNotNone(ultralytics)
        self.assertIsNotNone(torch)
        models_dir = config_module.MODELS
        if not (models_dir / 'yolov8n.pt').is_file():
            self.skipTest('Official model weights not present locally')
        faces = vision_module.Faces(models_dir)
        faces.load()
        blank = np.zeros((240, 320, 3), dtype=np.uint8)
        self.assertIsInstance(faces.detect(blank), list)
        yolo = ultralytics.YOLO(str(models_dir / 'yolov8n.pt'))
        pose = ultralytics.YOLO(str(models_dir / 'yolov8n-pose.pt'))
        res = yolo.predict(blank, imgsz=320, device='cpu', verbose=False)
        pres = pose.predict(blank, imgsz=320, device='cpu', verbose=False)
        self.assertEqual(len(res), 1)
        self.assertEqual(len(pres), 1)

    def test_video_feed_raw_fallback_content_length_and_read1_nonblocking(self):
        # Verify MjpegStreamCapture prefers read1() so small 160x120 frames do not block for 16 KB.
        img = np.zeros((120, 160, 3), dtype=np.uint8)
        img[:, :, 1] = 180
        ok, jpg = cv2.imencode('.jpg', img)
        self.assertTrue(ok)
        payload = b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + jpg.tobytes() + b'\r\n'

        class Read1Resp(FakeStreamResponse):
            def __init__(self, data):
                super().__init__(data)
                self.read1_calls = 0

            def read1(self, n=-1):
                self.read1_calls += 1
                return self.read(n)

        r1 = Read1Resp(payload)
        cap = MjpegStreamCapture('http://10.100.122.155:81/stream', opener=lambda req, timeout: r1)
        ok, frame = cap.read()
        self.assertTrue(ok)
        self.assertEqual(frame.shape, (120, 160, 3))
        self.assertGreater(r1.read1_calls, 0)
        self.assertIsNotNone(cap.last_latency_ms)
        self.assertGreater(cap.last_latency_ms, 0.0)
        cap.release()

        # Verify Camera.frames() includes Content-Length and can emit raw fallback even if jpeg is None.
        with tempfile.TemporaryDirectory() as d:
            cam = Camera(Store(d), FakeFaces(), d)
            with cam.frame_condition:
                cam.state['status'] = 'Connected'
                cam.latest_frame = img.copy()
                cam.frame_sequence = 1
                cam.jpeg = None
            gen = cam.frames()
            chunk = next(gen)
            self.assertIn(b'Content-Length:', chunk)
            self.assertIn(b'\xff\xd8', chunk)
            with cam.frame_condition:
                cam.stop_event.set()
                cam.state['status'] = 'Disconnected'
                cam.frame_condition.notify_all()

    def test_unique_frame_processing_never_recounts_same_frame(self):
        class CountingFaces(FakeFaces):
            def __init__(self):
                super().__init__()
                self.detect_calls = 0

            def detect(self, frame):
                self.detect_calls += 1
                return []

        with tempfile.TemporaryDirectory() as d:
            faces = CountingFaces()
            cam = Camera(Store(d), faces, d)
            img = np.zeros((120, 160, 3), dtype=np.uint8)
            img[:, :, 0] = 100
            with patch('camera.cv2.VideoCapture') as vc:
                # Emit 4 frames spaced at 60ms, then wait before stopping
                frames_left = [4]

                class FourFrameCap:
                    def isOpened(self): return True
                    def set(self, *a): return True
                    def release(self): pass
                    def read(self):
                        if frames_left[0] > 0:
                            frames_left[0] -= 1
                            time.sleep(0.06)
                            return True, img.copy()
                        time.sleep(0.3)
                        return True, img.copy()

                vc.return_value = FourFrameCap()
                self.assertTrue(cam.start(0, False))
                time.sleep(0.45)
                seq = cam.frame_sequence
                calls = faces.detect_calls
                cam.stop()
                self.assertLessEqual(calls, seq)
                self.assertGreaterEqual(calls, 1)

    def test_repeated_setFeedVisible_keeps_video_visible_and_src_unchanged(self):
        import os
        edge = r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
        if not os.path.isfile(edge):
            self.skipTest('Microsoft Edge not installed for DOM regression test')
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest('Playwright not installed')
        from werkzeug.serving import make_server

        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            ensure_default_runtime_settings(store)
            cam = Camera(store, FakeFaces(), d)
            app = create_app(store=store, faces=FakeFaces(), camera=cam)
            srv = make_server('127.0.0.1', 0, app, threaded=True)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # Start simulated camera so /video_feed serves real JPEG frames
                self.assertTrue(cam.start('simulated', False))
                deadline = time.monotonic() + 3.0
                while not cam.stream_ready() and time.monotonic() < deadline:
                    time.sleep(0.02)

                with sync_playwright() as p:
                    b = p.chromium.launch(executable_path=edge, headless=True)
                    page = b.new_page()
                    page.goto(f'http://127.0.0.1:{port}/dashboard', wait_until='domcontentloaded')
                    # Wait until first poll attaches /video_feed and decodes a real frame
                    page.wait_for_function("() => { const f = document.getElementById('feed'); return f && !f.hidden && f.naturalWidth > 0 && document.getElementById('cameraPlaceholder').hidden; }", timeout=10000)
                    initial_src = page.eval_on_selector('#feed', "el => el.getAttribute('src')")
                    self.assertTrue(initial_src and initial_src.startswith('/video_feed'))

                    # Simulate 15 repeated dashboard status polls while connected
                    for _ in range(15):
                        res = page.evaluate("""async () => {
                            const s = await fetch('/api/status').then(r => r.json());
                            const f = document.getElementById('feed');
                            const ph = document.getElementById('cameraPlaceholder');
                            return { status: s.status, src: f.getAttribute('src'), hidden: f.hidden, phHidden: ph.hidden, natW: f.naturalWidth };
                        }""")
                        self.assertEqual(res['status'], 'Connected')
                        self.assertEqual(res['src'], initial_src)
                        self.assertFalse(res['hidden'])
                        self.assertTrue(res['phHidden'])
                        self.assertGreater(res['natW'], 0)
                        time.sleep(0.15)
                    b.close()
            finally:
                cam.stop()
                srv.shutdown()

    def test_face_nms_suppresses_duplicate_overlapping_boxes(self):
        # Two heavily overlapping face boxes with scores 0.92 and 0.78 -> keep only 0.92
        f1 = np.zeros(15, dtype=np.float32)
        f1[14] = 0.92
        f2 = np.zeros(15, dtype=np.float32)
        f2[14] = 0.78
        f3 = np.zeros(15, dtype=np.float32)
        f3[14] = 0.88
        kept = vision_module.Faces._nms_boxes([
            ((20, 20, 100, 100), f2),
            ((22, 22, 102, 102), f1),
            ((220, 40, 300, 120), f3),
        ])
        self.assertEqual(len(kept), 2)
        scores = sorted(float(item[1][14]) for item in kept)
        self.assertAlmostEqual(scores[0], 0.88, places=2)
        self.assertAlmostEqual(scores[1], 0.92, places=2)

    def test_display_size_scaling_4_3_and_annotation_coordinate_mapping(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            cam = Camera(store, FakeFaces(), d)
            cam.is_esp32_stream = True
            native = np.zeros((120, 160, 3), dtype=np.uint8)
            for size, expected in (('original', (120, 160)), ('320x240', (240, 320)), ('480x360', (360, 480)), ('640x480', (480, 640))):
                cam.set_display_size(size)
                out = cam._prepare_frame(native, display_size=size)
                self.assertEqual(out.shape[:2], expected)
                # Preserve exact 4:3 aspect ratio
                self.assertAlmostEqual(out.shape[1] / out.shape[0], 4.0 / 3.0, places=3)

            # Coordinate mapping from 480x360 inference space to 320x240 display space without out-of-bounds
            disp = np.zeros((240, 320, 3), dtype=np.uint8)
            anns = [
                ('box', (0, 0, 120, 90), 'AUTH: Alex 90%', (80, 220, 90), 'top'),
                ('box', (10, 5, 130, 180), 'Person 85%', (0, 190, 255), 'bottom'),
                ('line', (336, 0, 336, 360), '', (0, 190, 255)),
            ]
            Camera._draw_annotations(disp, anns, (480, 360))
            self.assertGreater(int(disp.sum()), 0)

            app = create_app(store=store, faces=FakeFaces(), camera=cam)
            app.testing = True
            c = app.test_client()
            c.get('/dashboard')
            with c.session_transaction() as sess:
                csrf = sess['csrf']
            r = c.post('/api/display_size', json={'display_size': '640x480'}, headers={'X-CSRF-Token': csrf})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json['display_size'], '640x480')
            bad = c.post('/api/display_size', json={'display_size': '1920x1080'}, headers={'X-CSRF-Token': csrf})
            self.assertEqual(bad.status_code, 400)

    def test_thermal_view_persistence_and_voice_announcements_ui(self):
        import os
        edge = r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
        if not os.path.isfile(edge):
            self.skipTest('Microsoft Edge not installed for DOM regression test')
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest('Playwright not installed')
        from werkzeug.serving import make_server

        class ScriptedFaces(FakeFaces):
            def __init__(self):
                super().__init__()
                self.mode = 'none'

            def detect(self, frame):
                if self.mode == 'none':
                    return []
                if self.mode == 'alice_bob':
                    return [
                        ((20, 20, 90, 110), np.array([1.0], dtype=np.float32)),
                        ((130, 20, 200, 110), np.array([2.0], dtype=np.float32)),
                    ]
                if self.mode == 'uncertain':
                    return [((20, 20, 90, 110), np.array([3.0], dtype=np.float32))]
                if self.mode == 'unregistered':
                    return [((20, 20, 90, 110), np.array([4.0], dtype=np.float32))]
                if self.mode == 'alice':
                    return [((20, 20, 90, 110), np.array([1.0], dtype=np.float32))]
                return []

            def feature(self, frame, face):
                return face

            def match(self, feature, gallery):
                val = int(feature[0])
                if val == 1:
                    return 'Alice', 0.92, 'authorized'
                if val == 2:
                    return 'Bob', 0.88, 'authorized'
                if val == 3:
                    return None, 0.40, 'uncertain'
                return None, 0.18, 'unregistered'

        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
            'FACE_RECOGNITION_INTERVAL_MS': '200',
            'FACE_ALERT_INTERVAL_SECONDS': '10',
        }):
            store = Store(d)
            ensure_default_runtime_settings(store)
            faces = ScriptedFaces()
            cam = Camera(store, faces, d)
            app = create_app(store=store, faces=faces, camera=cam)
            srv = make_server('127.0.0.1', 0, app, threaded=True)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                self.assertTrue(cam.start('simulated', False))
                deadline = time.monotonic() + 3.0
                while not cam.stream_ready() and time.monotonic() < deadline:
                    time.sleep(0.02)

                with sync_playwright() as p:
                    b = p.chromium.launch(executable_path=edge, headless=True)
                    context = b.new_context()
                    # Instrument SpeechSynthesis + controllable clock offset for 15s cooldown verification.
                    context.add_init_script("""
                        window.__spoken = [];
                        window.__speechCancelled = 0;
                        window.__clockOffsetMs = 0;
                        const origNow = Date.now.bind(Date);
                        Date.now = () => origNow() + window.__clockOffsetMs;
                        class MockUtterance {
                            constructor(text) {
                                this.text = text;
                                this.lang = '';
                                this.rate = 1;
                                this.pitch = 1;
                                this.voice = null;
                                this.onend = null;
                                this.onerror = null;
                            }
                        }
                        window.SpeechSynthesisUtterance = MockUtterance;
                        Object.defineProperty(window, 'speechSynthesis', {
                            configurable: true,
                            value: {
                                speaking: false,
                                pending: false,
                                getVoices: () => [{ lang: 'en-US', name: 'Mock English' }],
                                speak: (utt) => {
                                    window.__spoken.push({ text: utt.text, lang: utt.lang, at: Date.now(), overlapped: window.speechSynthesis.speaking });
                                    window.speechSynthesis.speaking = true;
                                    setTimeout(() => {
                                        window.speechSynthesis.speaking = false;
                                        if (typeof utt.onend === 'function') utt.onend();
                                    }, 30);
                                },
                                cancel: () => {
                                    window.__speechCancelled += 1;
                                    window.speechSynthesis.speaking = false;
                                    window.speechSynthesis.pending = false;
                                }
                            }
                        });
                    """)
                    page = context.new_page()
                    page.goto(f'http://127.0.0.1:{port}/dashboard', wait_until='domcontentloaded')
                    page.wait_for_function("() => { const f = document.getElementById('feed'); return f && !f.hidden && f.naturalWidth > 0; }", timeout=10000)

                    # 1. Default view must be Normal view.
                    self.assertEqual(page.get_attribute('[data-view="normal"]', 'aria-pressed'), 'true')
                    self.assertEqual(page.get_attribute('[data-view="thermal"]', 'aria-pressed'), 'false')
                    initial_src = page.get_attribute('#feed', 'src')

                    # 2. Switch to Simulated thermal and confirm it stays active across multiple poll cycles without restarting stream.
                    page.click('[data-view="thermal"]')
                    page.wait_for_function("() => document.querySelector('[data-view=\"thermal\"]').getAttribute('aria-pressed') === 'true'")
                    time.sleep(5.2)
                    self.assertEqual(page.get_attribute('[data-view="thermal"]', 'aria-pressed'), 'true')
                    self.assertEqual(page.get_attribute('[data-view="normal"]', 'aria-pressed'), 'false')
                    self.assertEqual(cam.status()['view'], 'thermal')
                    self.assertEqual(page.get_attribute('#feed', 'src'), initial_src)

                    # 3. Repeated manual switching between Normal and Thermal without restarting camera.
                    for target in ('normal', 'thermal', 'normal', 'thermal'):
                        page.click(f'[data-view="{target}"]')
                        page.wait_for_function(f"() => document.querySelector('[data-view=\"{target}\"]').getAttribute('aria-pressed') === 'true'")
                        self.assertEqual(cam.status()['view'], target)
                    self.assertEqual(page.get_attribute('#feed', 'src'), initial_src)

                    # 4. With Alert sound unchecked, face detections must NOT speak.
                    faces.mode = 'alice_bob'
                    time.sleep(2.0)
                    self.assertEqual(page.evaluate("() => window.__spoken.length"), 0)

                    # 5. Check Alert sound -> Alice and Bob announced independently with exact registered names and no overlap.
                    page.check('#sound')
                    page.wait_for_function("() => window.__spoken.length >= 2", timeout=5000)
                    spoken_texts = page.evaluate("() => window.__spoken.map(x => x.text)")
                    self.assertIn('Authorized person detected. Welcome, Alice.', spoken_texts)
                    self.assertIn('Authorized person detected. Welcome, Bob.', spoken_texts)
                    self.assertFalse(any(x['overlapped'] for x in page.evaluate("() => window.__spoken")))

                    # 6. Same people remain visible within 15s cooldown -> must NOT repeat.
                    count_before = page.evaluate("() => window.__spoken.length")
                    time.sleep(2.2)
                    self.assertEqual(page.evaluate("() => window.__spoken.length"), count_before)

                    # 7. Advance clock past 15s cooldown -> repeats once per tracked person.
                    page.evaluate("() => { window.__clockOffsetMs += 15500; }")
                    page.wait_for_function(f"() => window.__spoken.length >= {count_before + 2}", timeout=5000)

                    # 8. Uncertain match must NOT be announced.
                    faces.mode = 'none'
                    time.sleep(1.3)
                    faces.mode = 'uncertain'
                    count_uncertain = page.evaluate("() => window.__spoken.length")
                    time.sleep(2.2)
                    self.assertEqual(page.evaluate("() => window.__spoken.length"), count_uncertain)

                    # 9. Unregistered person reliably detected -> announces attention prompt.
                    faces.mode = 'unregistered'
                    page.wait_for_function(f"() => window.__spoken.length > {count_uncertain}", timeout=5000)
                    last_utt = page.evaluate("() => window.__spoken[window.__spoken.length - 1].text")
                    self.assertEqual(last_utt, 'Attention! Unregistered person detected. Verification required.')

                    # 10. Leaving and returning announces immediately again.
                    faces.mode = 'none'
                    time.sleep(2.2)
                    count_before_return = page.evaluate("() => window.__spoken.length")
                    faces.mode = 'alice'
                    page.wait_for_function(f"() => window.__spoken.length > {count_before_return}", timeout=5000)
                    self.assertEqual(
                        page.evaluate("() => window.__spoken[window.__spoken.length - 1].text"),
                        'Authorized person detected. Welcome, Alice.'
                    )

                    # 11. Unchecking Alert sound cancels speech and disables further announcements.
                    page.uncheck('#sound')
                    cancelled_count = page.evaluate("() => window.__speechCancelled")
                    self.assertGreater(cancelled_count, 0)
                    count_muted = page.evaluate("() => window.__spoken.length")
                    faces.mode = 'unregistered'
                    time.sleep(2.2)
                    self.assertEqual(page.evaluate("() => window.__spoken.length"), count_muted)

                    b.close()
            finally:
                cam.stop()
                srv.shutdown()
