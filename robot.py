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
        self.url = ''
        self.enabled = False
        self.connected = False
        self.mode = 'manual'
        self.last = 'stop'
        self.error = ''
        self.telemetry = None
        self.telemetry_at = 0.0
        self.lease_command = None
        self.lease_revision = None
        self.control_client_seen = 0.0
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
            self.telemetry = None
            self.telemetry_at = 0
            self.error = ''
            self.lease_command = None
            self.lease_revision = None
            self.control_client_seen = 0.0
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
    def _valid_telemetry(data):
        return isinstance(data, dict) and all(k in data for k in Robot.TELEMETRY_FIELDS)

    def refresh_telemetry(self, force=False):
        with self.lock:
            url = self.url
            enabled = self.enabled
        if not url or (not enabled and not force):
            return self.status()
        try:
            data = self._request(url + '/api/telemetry')
            if not self._valid_telemetry(data):
                raise RuntimeError('Controller telemetry is missing required firmware fields')
            with self.lock:
                self.telemetry = data
                self.telemetry_at = time.monotonic()
                self.connected = True
                self.error = ''
                self.mode = data['mode'] if data['mode'] in ('manual', 'autonomous') else self.mode
                self.last = data.get('movement') or 'stop'
                if self.lease_command and data.get('control_revision') != self.lease_revision:
                    self.lease_command = None
                    self.lease_revision = None
            return self.status()
        except Exception as exc:
            with self.lock:
                self.connected = False
                self.enabled = False
                self.error = f'{type(exc).__name__}: {exc}'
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
            should_stop = bool(self.enabled and self.connected and url)
            self.enabled = False
            self.lease_command = None
            self.lease_revision = None
            self.control_client_seen = 0.0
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
            connected = bool(self.enabled and reachable and t and t.get('network_ready'))
            safety_ready = bool(connected and t.get('camera_ready') and not t.get('emergency'))
            return {
                'mode': t.get('mode', self.mode) if t else self.mode,
                'last': t.get('movement', self.last) if t else 'stop',
                'movement': t.get('movement', self.last) if t else 'stop',
                'configured': bool(self.url), 'connected': connected,
                'enabled': self.enabled,
                'reachable': reachable,
                'simulated': not connected, 'error': self.error,
                'safety_ready': safety_ready,
                'manual_available': bool(safety_ready and t.get('mode') == 'manual'),
                'autonomous_available': bool(safety_ready and t.get('auto_available')),
                'telemetry': t,
            }

    def _send_command(self, command, continuous=False, revision=None):
        with self.lock:
            url = self.url
            telemetry = self.telemetry
            fresh = telemetry is not None and time.monotonic() - self.telemetry_at < 1.8
            if not url:
                raise RuntimeError('Configure the controller and connect hardware before sending commands')
            if not self.enabled:
                raise RuntimeError('Connect hardware explicitly before sending commands')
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
                self.connected = False
                self.error = f'{type(exc).__name__}: {exc}'
                self.lease_command = None
                self.lease_revision = None
            raise
        with self.lock:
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
