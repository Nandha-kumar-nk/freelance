"""Client for the ROVER_V9 HTTP control and telemetry API."""
import json
import threading
import time
import urllib.error
import urllib.request


class Robot:
    COMMANDS = {'forward', 'backward', 'left', 'right', 'stop', 'manual', 'autonomous', 'estop', 'reset'}
    TELEMETRY_FIELDS = ('camera_ready', 'network_ready', 'video_recent', 'distance_cm', 'mode',
                        'movement', 'emergency', 'temperature_status', 'lcd_ready', 'status',
                        'last_command', 'frames_sent', 'auto_available', 'control_revision')

    def __init__(self):
        self.lock = threading.RLock()
        self.request_lock = threading.Lock()
        self.command_lock = threading.Lock()
        self.url = ''
        self.enabled = False
        self.connected = False
        self.camera_only_firmware = False
        self.mode = 'manual'
        self.last = 'stop'
        self.error = ''
        self.telemetry = None
        self.telemetry_at = 0.0
        self.lease_command = None
        self.lease_revision = None
        self.control_client_seen = 0.0
        self._command_epoch = 0
        self._closed = threading.Event()
        self._heartbeat = threading.Thread(target=self._heartbeat_loop, name='rover-heartbeat', daemon=True)
        self._heartbeat.start()

    @staticmethod
    def _base_url(url):
        value = (url or '').rstrip('/')
        for suffix in ('/api/command', '/api/telemetry', '/api'):
            if value.lower().endswith(suffix):
                value = value[:-len(suffix)].rstrip('/')
                break
        return value

    def set_url(self, url):
        url = self._base_url(url)
        with self.lock:
            changed = url != self.url
            old = self.url
            self.url = url
            self.enabled = False
            self.connected = False
            self.camera_only_firmware = False
            self.telemetry = None
            self.telemetry_at = 0
            self.error = ''
            self.lease_command = None
            self.lease_revision = None
            self.control_client_seen = 0.0
            self._command_epoch += 1
        if changed and old:
            try:
                self._request(old + '/api/command', {'command': 'stop', 'duration_ms': 0}, timeout=.8)
            except Exception:
                pass

    def _request(self, url, payload=None, timeout=1.2):
        data = None if payload is None else json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(url, data=data,
            headers={'Content-Type': 'application/json'} if data is not None else {},
            method='POST' if data is not None else 'GET')
        with self.request_lock:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read(65536)
        result = json.loads(raw.decode('utf-8'))
        if not isinstance(result, dict):
            raise RuntimeError('Controller returned invalid JSON')
        return result

    @staticmethod
    def _is_camera_only(data):
        if not isinstance(data, dict):
            return False
        hw = str(data.get('hardware') or '').upper()
        fw = str(data.get('firmware') or '').upper()
        return (data.get('camera_only') is True or
                data.get('robot_control_available') is False or
                data.get('motor_control_available') is False or
                'CAMERA_ONLY' in hw or 'CAMERA-ONLY' in fw or 'CAMERA_ONLY' in fw)

    @staticmethod
    def _valid_telemetry(data):
        return isinstance(data, dict) and all(k in data for k in Robot.TELEMETRY_FIELDS)

    @staticmethod
    def _normalize_anomaly_fields(data):
        if not isinstance(data, dict) or 'anomaly_detected' not in data or data.get('anomaly_detected') is None:
            return {
                'anomaly_supported': False,
                'anomaly_detected': None,
                'anomaly_status': 'UNAVAILABLE',
                'anomaly_source': 'UNAVAILABLE',
            }
        detected = bool(data['anomaly_detected'])
        status = data.get('anomaly_status') or ('ANOMALY DETECTED' if detected else 'SYSTEM NORMAL')
        source = data.get('anomaly_source') or 'SHARED GPIO15'
        return {
            'anomaly_supported': True,
            'anomaly_detected': detected,
            'anomaly_status': str(status),
            'anomaly_source': str(source),
        }

    def refresh_telemetry(self, force=False):
        with self.lock:
            url = self.url
            enabled = self.enabled
        if not url or (not enabled and not force):
            return self.status()
        try:
            data = self._request(url + '/api/telemetry')
            if self._is_camera_only(data):
                with self.lock:
                    self.camera_only_firmware = True
                    self.connected = False
                    self.enabled = False
                    self.telemetry = None
                    self.telemetry_at = 0
                    self.lease_command = None
                    self.lease_revision = None
                    self.error = 'Camera-only firmware detected; physical robot movement is disabled'
                return self.status()
            if not self._valid_telemetry(data):
                raise RuntimeError('Controller telemetry is missing required firmware fields')
            normalized = dict(data) | self._normalize_anomaly_fields(data)
            with self.lock:
                self.camera_only_firmware = False
                self.telemetry = normalized
                self.telemetry_at = time.monotonic()
                self.connected = True
                self.error = ''
                self.mode = normalized['mode'] if normalized['mode'] in ('manual', 'autonomous') else self.mode
                self.last = normalized.get('movement') or 'stop'
                if self.lease_command and normalized.get('control_revision') != self.lease_revision:
                    self.lease_command = None
                    self.lease_revision = None
            return self.status()
        except Exception as exc:
            is_cam_only_http = isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 405, 501)
            with self.lock:
                self.camera_only_firmware = is_cam_only_http
                self.connected = False
                self.enabled = False
                self.error = ('Camera-only firmware (no /api/telemetry control endpoint); movement disabled'
                              if is_cam_only_http else f'{type(exc).__name__}: {exc}')
                self.telemetry = None
                self.telemetry_at = 0
                self.lease_command = None
                self.lease_revision = None
            return self.status()

    def test_connection(self):
        return self.refresh_telemetry(force=True)

    def connect(self):
        """Explicitly enable hardware polling after the operator requests it."""
        with self.lock:
            if not self.url:
                self.error = 'Robot Controller API URL is not configured'
                self.enabled = False
                return self.status()
            self.enabled = True
        result = self.refresh_telemetry()
        if not result.get('reachable'):
            with self.lock:
                self.enabled = False
            return self.status()
        return result

    def disconnect(self):
        """Disable polling and issue a safe stop if a live controller is present."""
        with self.lock:
            url = self.url
            should_stop = bool(self.enabled and self.connected and url and not self.camera_only_firmware)
            self.enabled = False
            self.lease_command = None
            self.lease_revision = None
            self.control_client_seen = 0.0
            self._command_epoch += 1
        if should_stop:
            try:
                reply = self._request(url + '/api/command', {'command': 'stop', 'duration_ms': 0})
                if reply.get('ok') is not True:
                    raise RuntimeError(reply.get('error') or 'Controller rejected stop')
            except Exception as exc:
                with self.lock:
                    self.error = f'Stop during disconnect failed: {type(exc).__name__}: {exc}'
        with self.lock:
            self.connected = False
            self.telemetry = None
            self.telemetry_at = 0.0
        return self.status()

    def touch_control_client(self):
        """Mark the browser control page alive; leases expire when its polling stops."""
        with self.lock:
            self.control_client_seen = time.monotonic()

    def status(self):
        with self.lock:
            fresh = self.telemetry is not None and time.monotonic() - self.telemetry_at < 1.8
            t = dict(self.telemetry) if fresh else None
            reachable = bool(self.connected and fresh)
            connected = bool(self.enabled and reachable and t and t.get('network_ready') and not self.camera_only_firmware)
            safety_ready = bool(connected and t.get('camera_ready') and not t.get('emergency'))
            anomaly = self._normalize_anomaly_fields(t) if t else {
                'anomaly_supported': False,
                'anomaly_detected': None,
                'anomaly_status': 'UNAVAILABLE',
                'anomaly_source': 'UNAVAILABLE',
            }
            return {
                'mode': t.get('mode', self.mode) if t else self.mode,
                'last': t.get('movement', self.last) if t else 'stop',
                'movement': t.get('movement', self.last) if t else 'stop',
                'configured': bool(self.url), 'connected': connected,
                'enabled': self.enabled,
                'reachable': reachable,
                'camera_only_firmware': self.camera_only_firmware,
                'simulated': not connected, 'error': self.error,
                'safety_ready': safety_ready,
                'manual_available': bool(safety_ready and t.get('mode') == 'manual'),
                'autonomous_available': bool(safety_ready and t.get('auto_available')),
                'anomaly_supported': anomaly['anomaly_supported'],
                'anomaly_detected': anomaly['anomaly_detected'],
                'anomaly_status': anomaly['anomaly_status'],
                'anomaly_source': anomaly['anomaly_source'],
                'telemetry': t,
            }

    def _send_command(self, command, continuous=False, revision=None):
        is_heartbeat = command in {'heartbeat', 'manual_heartbeat'}
        if not is_heartbeat:
            with self.command_lock:
                return self._execute_command(command, continuous=continuous, revision=revision, is_heartbeat=False)
        return self._execute_command(command, continuous=continuous, revision=revision, is_heartbeat=True)

    def _execute_command(self, command, continuous=False, revision=None, is_heartbeat=False):
        with self.lock:
            url = self.url
            telemetry = self.telemetry
            fresh = telemetry is not None and time.monotonic() - self.telemetry_at < 1.8
            if not url:
                raise RuntimeError('Configure the controller and connect hardware before sending commands')
            if self.camera_only_firmware:
                raise RuntimeError('Camera-only firmware detected; physical movement is disabled')
            if not self.enabled:
                raise RuntimeError('Connect hardware explicitly before sending commands')
            if not is_heartbeat:
                self._command_epoch += 1
                # Prevent duplicate identical continuous movement commands when already active.
                if (command in {'forward', 'backward', 'left', 'right'} and fresh and self.connected and
                        self.mode == 'manual' and self.last == command and self.lease_command == 'manual_heartbeat' and
                        not telemetry.get('emergency')):
                    return self.status()
            epoch = self._command_epoch
            if command in {'forward', 'backward', 'left', 'right', 'autonomous'}:
                if not fresh or not self.connected:
                    raise RuntimeError('Verify the controller connection with current telemetry before moving')
                if not telemetry.get('camera_ready') or not telemetry.get('network_ready') or telemetry.get('emergency'):
                    raise RuntimeError('Movement blocked: camera, network, or emergency-stop safety check failed')
                if command == 'autonomous' and not telemetry.get('auto_available'):
                    raise RuntimeError('Autonomous mode is unavailable until fresh sonar and all safety checks pass')
                if command in {'forward', 'backward', 'left', 'right'} and telemetry.get('mode') != 'manual':
                    raise ValueError('Switch to manual mode before moving')
            revision = telemetry.get('control_revision') if revision is None and telemetry else revision
        body = {'command': command, 'duration_ms': 500 if continuous else 0}
        if continuous:
            body['continuous'] = True
        if revision is not None and command not in {'stop', 'manual', 'estop', 'reset'}:
            body['expected_revision'] = int(revision)
        try:
            reply = self._request(url + '/api/command', body)
            if reply.get('ok') is not True:
                raise RuntimeError(reply.get('error') or 'Controller rejected the command')
        except Exception as exc:
            with self.lock:
                if not is_heartbeat or self._command_epoch == epoch:
                    self.connected = False
                    self.error = f'{type(exc).__name__}: {exc}'
                    self.lease_command = None
                    self.lease_revision = None
            raise
        with self.lock:
            # Never let a delayed heartbeat response override a newer STOP/mode/direction command.
            if is_heartbeat and (self._command_epoch != epoch or self.lease_command != command):
                return self.status()
            self.connected = True
            self.error = ''
            self.mode = reply.get('mode', self.mode)
            self.last = reply.get('movement', command)
            if reply.get('control_revision') is not None:
                revision_out = int(reply['control_revision'])
                self.telemetry = dict(self.telemetry or {}) | reply
                self.telemetry['control_revision'] = revision_out
                self.telemetry['mode'] = self.mode
                self.telemetry['movement'] = self.last
                self.telemetry['emergency'] = reply.get('emergency', False)
                self.telemetry_at = time.monotonic()
            else:
                revision_out = revision
            if command in {'stop', 'manual', 'estop', 'reset'}:
                self.lease_command = None
                self.lease_revision = None
            elif command in {'autonomous', 'forward', 'backward', 'left', 'right'}:
                self.lease_command = 'heartbeat' if command == 'autonomous' else 'manual_heartbeat'
                self.lease_revision = revision_out
            return self.status()

    def command(self, command):
        if command not in self.COMMANDS:
            raise ValueError('Invalid command')
        return self._send_command(command, continuous=command in {'forward', 'backward', 'left', 'right'})

    def set_speed(self, speed_percent):
        """Send speed to hardware controller ONLY when explicitly connected and speed_supported is True."""
        pct = max(0, min(100, int(round(float(speed_percent)))))
        pwm_duty = round(pct * 255 / 100)
        with self.command_lock:
            with self.lock:
                url = self.url
                telemetry = self.telemetry
                fresh = telemetry is not None and time.monotonic() - self.telemetry_at < 1.8
                if not url or not self.enabled or not self.connected or not fresh:
                    raise RuntimeError('Connect and verify hardware controller before setting physical speed')
                if self.camera_only_firmware:
                    raise RuntimeError('Camera-only firmware detected; physical speed control is disabled')
                if telemetry.get('speed_supported') is False:
                    raise RuntimeError('Installed firmware reports speed_supported=false')
            reply = self._request(url + '/api/robot/speed', {'speed_percent': pct, 'pwm_duty': pwm_duty})
            if reply.get('ok') is False:
                raise RuntimeError(reply.get('error') or 'Controller rejected speed update')
            with self.lock:
                if self.telemetry is not None:
                    self.telemetry['speed_percent'] = reply.get('speed_percent', pct)
                    self.telemetry['pwm_duty'] = reply.get('pwm_duty', pwm_duty)
            return self.status()

    def _heartbeat_loop(self):
        while not self._closed.wait(.55):
            with self.lock:
                command = self.lease_command
                revision = self.lease_revision
                url = self.url
                active = self.telemetry is not None and time.monotonic() - self.telemetry_at < 2.0
                client_active = time.monotonic() - self.control_client_seen < 1.7
            if not command or not url:
                continue
            if not active or not client_active:
                with self.lock:
                    self.lease_command = None
                    self.lease_revision = None
                continue
            try:
                self._send_command(command, revision=revision)
            except Exception:
                # The firmware's 2.5-second lease is the fail-safe; never resume after link loss.
                with self.lock:
                    self.lease_command = None
                    self.lease_revision = None

    def close(self):
        self._closed.set()
