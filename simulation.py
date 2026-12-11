"""Software simulation engine for Sentinel sensors, motor speed/PWM, virtual 16x2 LCD, anomaly detection, and rover control."""
import threading
import time


class SimulationController:
    """Thread-safe simulator for motors, PWM speed, HC-SR04 sonar, temp/metal GPIO15 anomaly, LCD, and buzzer."""

    COMMANDS = {'forward', 'backward', 'left', 'right', 'stop', 'manual', 'autonomous', 'estop', 'reset'}
    STOP_CM = 60.0
    CLEAR_CM = 65.0
    RIGHT_TURN_SECONDS = 0.350
    RECHECK_SECONDS = 0.080
    SONAR_WAIT_SECONDS = 3.0
    MAX_AUTO_TURNS = 12
    ALERT_HOLD_SECONDS = 5.0
    DEFAULT_SPEED_PERCENT = 50
    DEFAULT_MAX_AUTO_TURN_SPEED = 60

    def __init__(self, store=None, snapshot_provider=None, max_auto_turn_speed=DEFAULT_MAX_AUTO_TURN_SPEED):
        self.store = store
        self.snapshot_provider = snapshot_provider
        self.max_auto_turn_speed = max(0, min(100, int(max_auto_turn_speed)))
        self.lock = threading.RLock()
        self._closed = threading.Event()
        self._reset_locked(initial=True)
        self._ticker = threading.Thread(target=self._tick_loop, name='sentinel-sim-loop', daemon=True)
        self._ticker.start()

    @staticmethod
    def speed_to_pwm(speed_percent):
        clamped = max(0, min(100, int(round(speed_percent))))
        return round(clamped * 255 / 100)

    def _reset_locked(self, initial=False):
        self.mode = 'manual'
        self.movement = 'stop'
        self.emergency = False
        self.status = 'STOPPED'
        self.last_command = 'stop'
        if initial:
            self.control_revision = 1
        else:
            self.control_revision += 1

        # Motor speed / PWM state
        self.speed_percent = self.DEFAULT_SPEED_PERCENT
        self.effective_speed_percent = 0
        self._last_ramp_at = time.monotonic()

        # Simulated sensor & output inputs
        self.temp_anomaly = False
        self.metal_detected = False
        self.distance_cm = 120.0
        self.ultrasonic_failed = False
        self.connection_failed = False
        self.lcd_available = True
        self.buzzer_enabled = True

        # Combined anomaly tracking
        self.anomaly_detected = False
        self.anomaly_status = 'SYSTEM NORMAL'
        self.anomaly_source = 'NONE'
        self.anomaly_timestamp = None
        self.anomaly_alert_until = 0.0
        self._anomaly_recorded_for_episode = False

        # Autonomous navigation state machine
        self.auto_phase = 'idle'
        self.auto_right_turns = 0
        self.turn_until = 0.0
        self.recheck_until = 0.0
        self.sonar_lost_at = None
        self.sonar_misses = 0

    def close(self):
        self._closed.set()

    def reset(self):
        with self.lock:
            self._reset_locked(initial=False)
            return self.state()

    def _evaluate_anomaly_locked(self, now):
        active = bool(self.temp_anomaly or self.metal_detected)
        self.anomaly_detected = active
        if active:
            self.anomaly_status = 'ANOMALY DETECTED'
            if self.temp_anomaly and self.metal_detected:
                self.anomaly_source = 'SIMULATED TEMP + METAL (GPIO15 EQUIV)'
            elif self.temp_anomaly:
                self.anomaly_source = 'SIMULATED TEMPERATURE'
            else:
                self.anomaly_source = 'SIMULATED METAL DETECTOR'
            self.anomaly_alert_until = max(self.anomaly_alert_until, now + self.ALERT_HOLD_SECONDS)
            if not self._anomaly_recorded_for_episode:
                self._anomaly_recorded_for_episode = True
                stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                self.anomaly_timestamp = stamp
                self._record_anomaly_event_locked()
        else:
            self.anomaly_status = 'SYSTEM NORMAL'
            self.anomaly_source = 'NONE'
            self._anomaly_recorded_for_episode = False

    def _record_anomaly_event_locked(self):
        if self.store is None:
            return
        jpeg = None
        if callable(self.snapshot_provider):
            try:
                jpeg = self.snapshot_provider()
            except Exception:
                jpeg = None
        detail = f'{self.anomaly_status} ({self.anomaly_source}) [SIMULATED]'
        try:
            event = self.store.event('Anomaly detected', detail, None, jpeg)
            self.anomaly_timestamp = event.get('time') or self.anomaly_timestamp
        except Exception:
            pass

    def _target_speed_locked(self):
        if self.movement == 'stop' or self.emergency or self.connection_failed or self.speed_percent <= 0:
            return 0
        if self.mode == 'autonomous' and self.auto_phase == 'turning_right':
            return min(self.speed_percent, self.max_auto_turn_speed)
        return self.speed_percent

    def _update_effective_speed_locked(self, now, immediate=False):
        target = self._target_speed_locked()
        if target == 0 or immediate:
            self.effective_speed_percent = target
            self._last_ramp_at = now
            return
        dt = max(0.0, now - self._last_ramp_at)
        self._last_ramp_at = now
        if dt <= 0:
            return
        # Simulated acceleration/deceleration ramp (~400% per second -> 0-100% in 0.25s).
        max_delta = max(1, int(round(dt * 400.0)))
        if self.effective_speed_percent < target:
            self.effective_speed_percent = min(target, self.effective_speed_percent + max_delta)
        elif self.effective_speed_percent > target:
            self.effective_speed_percent = max(target, self.effective_speed_percent - max_delta)

    def _wheel_speeds_locked(self):
        spd = self.effective_speed_percent
        if self.movement == 'stop' or spd <= 0:
            return 0, 0
        if self.movement == 'forward':
            return spd, spd
        if self.movement == 'backward':
            return -spd, -spd
        if self.movement == 'left':
            return -spd, spd
        if self.movement == 'right':
            return spd, -spd
        return 0, 0

    def set_speed(self, speed_percent, max_auto_turn_speed=None, _now=None):
        now = time.monotonic() if _now is None else _now
        if speed_percent is None:
            raise ValueError('Speed percentage is required')
        try:
            pct = int(round(float(speed_percent)))
        except (TypeError, ValueError) as exc:
            raise ValueError('Speed percentage must be a number between 0 and 100') from exc
        if not 0 <= pct <= 100:
            raise ValueError('Speed percentage must be between 0 and 100')

        with self.lock:
            if max_auto_turn_speed is not None:
                turn_cap = int(round(float(max_auto_turn_speed)))
                if not 0 <= turn_cap <= 100:
                    raise ValueError('Maximum automatic turning speed must be between 0 and 100')
                self.max_auto_turn_speed = turn_cap

            self.speed_percent = pct
            if pct == 0:
                # At 0% speed: stop movement, cancel active movement command, and never auto-restart when increased.
                if self.mode == 'autonomous':
                    self._cancel_auto_locked()
                else:
                    self.movement = 'stop'
                self.last_command = 'stop'
                self.control_revision += 1
                self.effective_speed_percent = 0
                if not self.emergency and not self.connection_failed:
                    self.status = 'STOPPED_ZERO_SPEED'
            else:
                self._update_effective_speed_locked(now, immediate=True)
            return self.state(now=now)

    def update_inputs(self, **kwargs):
        now = kwargs.pop('_now', None)
        if now is None:
            now = time.monotonic()
        with self.lock:
            if 'temp_anomaly' in kwargs:
                self.temp_anomaly = bool(kwargs['temp_anomaly'])
            if 'metal_detected' in kwargs:
                self.metal_detected = bool(kwargs['metal_detected'])
            if 'distance_cm' in kwargs and kwargs['distance_cm'] is not None:
                dist = float(kwargs['distance_cm'])
                if not (2.0 <= dist <= 400.0):
                    raise ValueError('Simulated ultrasonic distance must be between 2 and 400 cm')
                self.distance_cm = round(dist, 1)
            if 'ultrasonic_failed' in kwargs:
                self.ultrasonic_failed = bool(kwargs['ultrasonic_failed'])
                if not self.ultrasonic_failed:
                    self.sonar_lost_at = None
            if 'connection_failed' in kwargs:
                failed = bool(kwargs['connection_failed'])
                self.connection_failed = failed
                if failed:
                    # Link loss safety: stop movement and cancel autonomous mode; never auto-resume.
                    self.movement = 'stop'
                    self.effective_speed_percent = 0
                    if self.mode == 'autonomous':
                        self.mode = 'manual'
                        self.auto_phase = 'idle'
                        self.auto_right_turns = 0
                    self.status = 'SIMULATED_CONNECTION_LOST'
                elif self.status == 'SIMULATED_CONNECTION_LOST':
                    self.status = 'EMERGENCY_STOP' if self.emergency else 'STOPPED'
            if 'lcd_available' in kwargs:
                self.lcd_available = bool(kwargs['lcd_available'])
            if 'buzzer_enabled' in kwargs:
                self.buzzer_enabled = bool(kwargs['buzzer_enabled'])

            self._evaluate_anomaly_locked(now)
            if self.mode == 'autonomous':
                self.step(now)
            else:
                self._update_effective_speed_locked(now)
            return self.state(now=now)

    def _cancel_auto_locked(self):
        self.mode = 'manual'
        self.auto_phase = 'idle'
        self.auto_right_turns = 0
        self.sonar_lost_at = None
        self.movement = 'stop'
        self.effective_speed_percent = 0

    def command(self, cmd, _now=None):
        if cmd not in self.COMMANDS:
            raise ValueError('Invalid command')
        now = time.monotonic() if _now is None else _now
        with self.lock:
            self.control_revision += 1
            self.last_command = cmd

            if cmd == 'estop':
                self.emergency = True
                self._cancel_auto_locked()
                self.status = 'EMERGENCY_STOP'
                return self.state(now=now)

            if cmd == 'reset':
                self.emergency = False
                self._cancel_auto_locked()
                self.status = 'STOPPED'
                return self.state(now=now)

            if cmd == 'stop':
                self._cancel_auto_locked()
                self.status = 'EMERGENCY_STOP' if self.emergency else 'STOPPED'
                return self.state(now=now)

            if cmd == 'manual':
                self._cancel_auto_locked()
                self.status = 'EMERGENCY_STOP' if self.emergency else 'STOPPED'
                return self.state(now=now)

            if self.connection_failed:
                self.movement = 'stop'
                self.effective_speed_percent = 0
                self.status = 'SIMULATED_CONNECTION_LOST'
                raise RuntimeError('Simulated controller connection failure is active')

            if self.emergency:
                self.movement = 'stop'
                self.effective_speed_percent = 0
                self.status = 'EMERGENCY_STOP'
                raise RuntimeError('Emergency stop is active; reset emergency stop before moving')

            if self.speed_percent <= 0:
                self.movement = 'stop'
                self.effective_speed_percent = 0
                self.status = 'STOPPED_ZERO_SPEED'
                raise RuntimeError('Motor speed is 0%; increase speed above 0% before starting movement')

            if cmd == 'autonomous':
                if self.ultrasonic_failed or self.distance_cm is None:
                    self._cancel_auto_locked()
                    self.status = 'AUTO_UNAVAILABLE'
                    raise RuntimeError('Autonomous mode unavailable while simulated ultrasonic sensor is failed')
                self.mode = 'autonomous'
                self.auto_right_turns = 0
                self.sonar_lost_at = None
                self.auto_phase = 'forward'
                self.step(now)
                self._update_effective_speed_locked(now, immediate=True)
                return self.state(now=now)

            # Manual directional movement: NO ultrasonic distance restriction in manual mode.
            # Selecting a direction never switches from manual to automatic mode.
            if self.mode != 'manual':
                raise ValueError('Switch to manual mode before moving')
            self.movement = cmd
            self.status = 'MANUAL_CONTINUOUS'
            self._update_effective_speed_locked(now, immediate=True)
            return self.state(now=now)

    def step(self, now=None):
        """Advance the non-blocking autonomous navigation state machine and simulated speed ramp."""
        if now is None:
            now = time.monotonic()
        with self.lock:
            if self.mode != 'autonomous':
                self._update_effective_speed_locked(now)
                return self.state(now=now)

            if self.emergency or self.connection_failed:
                self._cancel_auto_locked()
                self.status = 'EMERGENCY_STOP' if self.emergency else 'AUTO_SAFETY_STOP'
                return self.state(now=now)

            if self.speed_percent <= 0:
                self._cancel_auto_locked()
                self.status = 'STOPPED_ZERO_SPEED'
                return self.state(now=now)

            # Handle invalid / failed ultrasonic reading: pause and resume if valid returns within recovery window
            if self.ultrasonic_failed or self.distance_cm is None or not (2.0 <= self.distance_cm <= 400.0):
                self.movement = 'stop'
                self.effective_speed_percent = 0
                self.sonar_misses += 1
                if self.sonar_lost_at is None:
                    self.sonar_lost_at = now
                if now - self.sonar_lost_at >= self.SONAR_WAIT_SECONDS:
                    self._cancel_auto_locked()
                    self.status = 'AUTO_NO_ECHO_TIMEOUT'
                else:
                    self.auto_phase = 'wait_echo'
                    self.status = 'AUTO_WAIT_ECHO'
                return self.state(now=now)

            self.sonar_lost_at = None
            if self.auto_phase == 'wait_echo':
                # Valid readings returned within allowed recovery period -> resume checking forward/obstacle
                self.auto_phase = 'recheck'
                self.recheck_until = now

            if self.auto_phase == 'turning_right':
                if now < self.turn_until:
                    self.movement = 'right'
                    self.status = 'AVOIDING_RIGHT'
                    self._update_effective_speed_locked(now, immediate=True)
                    return self.state(now=now)
                # Turn completed (~350 ms): stop briefly and obtain a fresh distance reading
                self.movement = 'stop'
                self.effective_speed_percent = 0
                self.auto_phase = 'recheck'
                self.recheck_until = now + self.RECHECK_SECONDS
                self.status = 'RECHECK'
                return self.state(now=now)

            if self.auto_phase == 'recheck':
                if now < self.recheck_until:
                    self.movement = 'stop'
                    self.effective_speed_percent = 0
                    self.status = 'RECHECK'
                    return self.state(now=now)
                if self.distance_cm < self.CLEAR_CM:
                    if self.auto_right_turns >= self.MAX_AUTO_TURNS:
                        self._cancel_auto_locked()
                        self.status = 'AUTO_BLOCKED'
                        return self.state(now=now)
                    self.auto_right_turns += 1
                    self.auto_phase = 'turning_right'
                    self.turn_until = now + self.RIGHT_TURN_SECONDS
                    self.movement = 'right'
                    self.status = 'AVOIDING_RIGHT'
                    self._update_effective_speed_locked(now, immediate=True)
                    return self.state(now=now)
                # Path is clear (>= 65 cm): resume forward automatically
                self.auto_right_turns = 0
                self.auto_phase = 'forward'
                self.movement = 'forward'
                self.status = 'AUTO_FORWARD'
                self._update_effective_speed_locked(now)
                return self.state(now=now)

            # Forward / initial autonomous check
            if self.distance_cm <= self.STOP_CM:
                self.movement = 'stop'
                if self.auto_right_turns >= self.MAX_AUTO_TURNS:
                    self._cancel_auto_locked()
                    self.status = 'AUTO_BLOCKED'
                    return self.state(now=now)
                self.auto_right_turns += 1
                self.auto_phase = 'turning_right'
                self.turn_until = now + self.RIGHT_TURN_SECONDS
                self.movement = 'right'
                self.status = 'AVOIDING_RIGHT'
                self._update_effective_speed_locked(now, immediate=True)
                return self.state(now=now)

            self.auto_right_turns = 0
            self.auto_phase = 'forward'
            self.movement = 'forward'
            self.status = 'AUTO_FORWARD'
            self._update_effective_speed_locked(now)
            return self.state(now=now)

    def _tick_loop(self):
        while not self._closed.wait(0.025):
            try:
                self.step()
            except Exception:
                pass

    def _lcd_lines_locked(self, now):
        if not self.lcd_available:
            return ['LCD UNAVAILABLE', 'SIMULATED OFFLINE'], 0
        if self.emergency:
            return ['EMERGENCY STOP', 'RESET REQUIRED'], 0
        if self.anomaly_detected or (now < self.anomaly_alert_until):
            return ['ANOMALY DETECTED', 'CHECK SURROUND'], 0

        page = int(now // 2.5) % 3
        if page == 0:
            mode_label = 'AUTO' if self.mode == 'autonomous' else 'MANUAL'
            return ['SENTINEL ONLINE', f'MODE: {mode_label}'], page
        if page == 1:
            return [f'MOTOR: {self.movement.upper()}', f'SPEED: {self.speed_percent}%'], page
        dist_text = 'ERR' if self.ultrasonic_failed else f'{int(round(self.distance_cm))} CM'
        return [f'DISTANCE: {dist_text}', 'SYSTEM NORMAL'], page

    def state(self, now=None):
        if now is None:
            now = time.monotonic()
        with self.lock:
            alert_visible = self.anomaly_detected or (now < self.anomaly_alert_until)
            alert_remaining = max(0.0, round(self.anomaly_alert_until - now, 1)) if alert_visible else 0.0
            buzzer_active = bool(self.buzzer_enabled and (self.anomaly_detected or self.emergency))
            connected = not self.connection_failed
            safety_ready = bool(connected and not self.emergency)
            raw_lines, lcd_page = self._lcd_lines_locked(now)
            lcd_lines = [line[:16].ljust(16) for line in raw_lines]
            pwm_duty = self.speed_to_pwm(self.speed_percent)
            eff_pwm = self.speed_to_pwm(self.effective_speed_percent)
            left_spd, right_spd = self._wheel_speeds_locked()
            telemetry = {
                'simulated': True,
                'data_source': 'SIMULATED',
                'hardware': 'SIMULATED',
                'firmware': 'SENTINEL-SIMULATOR',
                'network_ready': connected,
                'camera_ready': True,
                'video_recent': True,
                'distance_cm': None if self.ultrasonic_failed else self.distance_cm,
                'sonar_enabled': True,
                'sonar_misses': self.sonar_misses,
                'last_valid_echo_age_ms': 0 if not self.ultrasonic_failed else None,
                'mode': self.mode,
                'movement': self.movement,
                'manual_continuous': self.mode == 'manual' and self.movement != 'stop',
                'emergency': self.emergency,
                'status': self.status,
                'last_command': self.last_command,
                'control_revision': self.control_revision,
                'speed_percent': self.speed_percent,
                'pwm_duty': pwm_duty,
                'effective_speed_percent': self.effective_speed_percent,
                'effective_pwm_duty': eff_pwm,
                'max_auto_turn_speed_percent': self.max_auto_turn_speed,
                'left_motor_speed': left_spd,
                'right_motor_speed': right_spd,
                'speed_supported': True,
                'speed_simulated': True,
                'auto_available': bool(safety_ready and not self.ultrasonic_failed and self.speed_percent > 0),
                'auto_right_turns': self.auto_right_turns,
                'auto_phase': self.auto_phase,
                'temperature_enabled': True,
                'temperature_status': 'ANOMALY (SIMULATED)' if self.temp_anomaly else 'NORMAL (SIMULATED)',
                'temperature_c': None,
                'metal_enabled': True,
                'metal_detected': self.metal_detected,
                'metal_status': 'DETECTED (SIMULATED)' if self.metal_detected else 'CLEAR (SIMULATED)',
                'anomaly_detected': self.anomaly_detected,
                'anomaly_status': 'ANOMALY DETECTED' if self.anomaly_detected else 'SYSTEM NORMAL',
                'anomaly_banner_status': 'ANOMALY DETECTED' if alert_visible else 'SYSTEM NORMAL',
                'anomaly_source': self.anomaly_source,
                'anomaly_timestamp': self.anomaly_timestamp,
                'anomaly_alert_active': alert_visible,
                'anomaly_alert_remaining_s': alert_remaining,
                'lcd_ready': self.lcd_available,
                'lcd_lines': lcd_lines,
                'lcd_page': lcd_page,
                'lcd_address': 0x27 if self.lcd_available else 0,
                'lcd_errors': 0,
                'lcd_recoveries': 0,
                'buzzer_enabled': self.buzzer_enabled,
                'buzzer_on': buzzer_active if self.buzzer_enabled else None,
            }
            return {
                'mode': self.mode,
                'last': self.movement,
                'movement': self.movement,
                'configured': True,
                'connected': False,
                'hardware_connected': False,
                'sim_connected': connected,
                'enabled': True,
                'reachable': connected,
                'simulated': True,
                'error': 'Simulated controller connection failure is active' if self.connection_failed else '',
                'safety_ready': safety_ready,
                'manual_available': bool(safety_ready and self.mode == 'manual' and self.speed_percent > 0),
                'autonomous_available': bool(safety_ready and not self.ultrasonic_failed and self.speed_percent > 0),
                'speed_percent': self.speed_percent,
                'pwm_duty': pwm_duty,
                'effective_speed_percent': self.effective_speed_percent,
                'effective_pwm_duty': eff_pwm,
                'left_motor_speed': left_spd,
                'right_motor_speed': right_spd,
                'max_auto_turn_speed_percent': self.max_auto_turn_speed,
                'simulation_inputs': {
                    'temp_anomaly': self.temp_anomaly,
                    'metal_detected': self.metal_detected,
                    'distance_cm': self.distance_cm,
                    'ultrasonic_failed': self.ultrasonic_failed,
                    'connection_failed': self.connection_failed,
                    'lcd_available': self.lcd_available,
                    'buzzer_enabled': self.buzzer_enabled,
                    'speed_percent': self.speed_percent,
                },
                'telemetry': telemetry,
            }
