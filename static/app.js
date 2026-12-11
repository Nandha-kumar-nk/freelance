const $ = id => document.getElementById(id);
const page = document.body.dataset.page;
const csrf = document.querySelector('meta[name=csrf]').content;

function setBackendConnection(connected) {
  const indicator = $('backendConnection');
  if (!indicator) return;
  indicator.dataset.state = connected ? 'connected' : 'lost';
  $('backendConnectionText').textContent = connected ? 'Backend connected' : 'Connection Lost';
}

function updateModeBadge(mode, badgeText) {
  const badge = $('modeBadge');
  if (!badge) return;
  const labels = {
    simulation: 'SIMULATION',
    live_camera_sim: 'LIVE CAMERA + SIMULATION',
    hardware: 'LIVE HARDWARE'
  };
  const resolvedMode = mode || 'live_camera_sim';
  badge.dataset.mode = resolvedMode;
  badge.textContent = badgeText || labels[resolvedMode] || 'LIVE CAMERA + SIMULATION';
}

let lastAnomalyActive = false;
function renderAnomalyBanner(data, beepFn = null) {
  const banner = $('anomalyBanner');
  if (!banner || !data) return;
  const supported = data.anomaly_supported !== false;
  const active = Boolean(data.anomaly_detected || data.anomaly_alert_active);
  if (!supported) {
    banner.dataset.alert = 'unavailable';
    $('anomalyTitle').textContent = 'ANOMALY INPUT UNAVAILABLE';
    $('anomalyMeta').textContent = 'Hardware telemetry does not report GPIO15 anomaly status.';
    $('anomalySource').textContent = 'UNAVAILABLE';
    lastAnomalyActive = false;
    return;
  }
  banner.dataset.alert = active ? 'anomaly' : 'normal';
  $('anomalyTitle').textContent = active ? 'ANOMALY DETECTED' : 'SYSTEM NORMAL';
  const stamp = data.anomaly_timestamp ? new Date(data.anomaly_timestamp).toLocaleString() : 'Active now';
  const holdText = !data.anomaly_detected && data.anomaly_alert_active && data.anomaly_alert_remaining_s
    ? ` · Alert hold ${data.anomaly_alert_remaining_s.toFixed(1)}s`
    : '';
  $('anomalyMeta').textContent = active
    ? `Timestamp: ${stamp}${holdText}`
    : 'Combined temperature & metal sensor status normal';
  $('anomalySource').textContent = active ? (data.anomaly_source || 'GPIO15') : 'NONE';
  if (active && !lastAnomalyActive && typeof beepFn === 'function') beepFn();
  lastAnomalyActive = active;
}

function message(text, error = false) {
  $('message').textContent = text;
  $('message').className = error ? 'error' : '';
}

async function api(path, body) {
  const options = body === undefined ? {} : { method: 'POST', headers: { 'X-CSRF-Token': csrf }, body };
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 5000);
  options.signal = controller.signal;
  if (body !== undefined && !(body instanceof FormData)) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch('/api/' + path, options);
    setBackendConnection(true);
    let data;
    try { data = await response.json(); }
    catch { throw Error('The server returned an invalid response.'); }
    if (!response.ok) throw Error(data.error || 'Request failed');
    return data;
  } catch (error) {
    if (!response || error.name === 'AbortError') setBackendConnection(false);
    if (error.name === 'AbortError') throw Error('The request timed out. Reconnecting automatically.');
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function safe(fn) {
  return async event => {
    try { await fn(event); }
    catch (error) { message(error.message, true); }
  };
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function renderEvents(items, host, review = false) {
  host.replaceChildren();
  if (!items.length) {
    host.append(el('p', review ? 'No detection records available' : 'No alerts to review.'));
    return;
  }
  for (const item of items) {
    const row = el('div', undefined, 'event');
    if (item.image) {
      const image = el('img');
      image.src = '/images/unregistered/' + item.id + '.jpg';
      image.alt = 'Captured alert frame';
      row.append(image);
    }
    const details = el('div');
    details.append(
      el('strong', item.category),
      el('small', item.detail),
      el('small', new Date(item.time).toLocaleString() + (item.score === null ? '' : ' · model score ' + item.score))
    );
    row.append(details);
    if (review && !item.reviewed) {
      const reviewButton = el('button', 'Mark reviewed', 'button-secondary');
      reviewButton.onclick = safe(async () => {
        await api('events/' + item.id + '/review', {});
        await loadEvents();
      });
      row.append(reviewButton);
    } else if (item.reviewed) {
      row.append(el('small', 'Reviewed'));
    }
    if (review) {
      const deleteButton = el('button', 'Delete record', 'button-secondary');
      deleteButton.onclick = safe(async () => {
        if (confirm('Delete this record and its captured image?')) {
          await api('events/' + item.id + '/delete', {});
          await loadEvents();
        }
      });
      row.append(deleteButton);
    }
    host.append(row);
  }
}

async function loadEvents() {
  const items = await api('events');
  renderEvents(items, $('events'), true);
  const deleteAllButton = $('deleteAllRecords');
  if (deleteAllButton) deleteAllButton.disabled = items.length === 0;
  return items;
}

if (!['dashboard', 'events', 'robot'].includes(page)) {
  let healthBusy = false;
  let healthTimer = null;
  async function checkBackend() {
    if (healthBusy || document.hidden) {
      healthTimer = setTimeout(checkBackend, 5000);
      return;
    }
    healthBusy = true;
    try {
      const status = await api('status');
      updateModeBadge(status.operating_mode, status.mode_badge);
    }
    catch {}
    finally {
      healthBusy = false;
      healthTimer = setTimeout(checkBackend, 5000);
    }
  }
  checkBackend();
  window.addEventListener('pagehide', () => clearTimeout(healthTimer), { once: true });
}

if (page === 'dashboard') {
  let previousAlert = null;
  let pollBusy = false;
  let hasStarted = false;
  let streamFailed = false;
  let feedFrameReady = false;
  let streamRetryCount = 0;
  let streamRetryTimer = null;
  let latestBackendStatus = 'Disconnected';
  let displayZoom = 1.0;
  let displayRotation = 0;
  let displaySizePendingUntil = 0;
  let selectedView = 'normal';
  let viewChangedByUser = false;
  let viewPendingUntil = 0;
  let viewSyncInFlight = false;

  const VOICE_COOLDOWN_MS = 15000;
  const VOICE_SAFETY_TIMEOUT_MS = 10000;
  const VOICE_QUEUE_MAX = 4;
  const announcedTracks = new Map();
  const speechQueue = [];
  let speechActive = false;
  let speechSafetyTimer = null;

  function applyFeedPresentation() {
    const feed = $('feed');
    const transform = `rotate(${displayRotation}deg) scale(${displayZoom.toFixed(2)})`;
    feed.style.transform = transform;
    browserPreview.style.transform = transform;
    if ($('zoomLabel')) $('zoomLabel').textContent = `${Math.round(displayZoom * 100)}%`;
    if ($('rotateAngle')) $('rotateAngle').value = String(displayRotation);
  }
  let audioContext = null;
  let audioReady = false;
  let statsLoaded = false;
  let cameraSourceType = 'esp32';
  let browserStream = null;
  let browserStarting = false;
  let browserSession = '';
  let browserBackendStarted = false;
  let browserPumpActive = false;
  let browserPumpTimer = null;
  let browserFrameErrors = 0;
  let browserErrorMessage = '';
  let activeWebcamId = '';
  let dashSliderDragging = false;
  const browserPreview = $('browserPreview');
  const webcamDevice = $('webcamDevice');
  const uploadCanvas = document.createElement('canvas');
  const uploadContext = uploadCanvas.getContext('2d', { alpha: false });
  let pollDelay = 1600;
  let dashboardPoll = null;
  let configuredSourceLabel = 'Camera source';

  function setFeedVisible(visible) {
    const feed = $('feed');
    if (visible && !streamFailed) {
      if (!feed.getAttribute('src')) {
        feedFrameReady = false;
        feed.src = '/video_feed?t=' + Date.now();
      }
      // Keep <img> non-hidden so browser decodes /video_feed; keep placeholder on top until first frame arrives.
      feed.hidden = false;
      browserPreview.hidden = true;
      const decoded = feedFrameReady || (feed.complete && feed.naturalWidth > 0);
      if (decoded) feedFrameReady = true;
      $('cameraPlaceholder').hidden = decoded;
    } else {
      clearTimeout(streamRetryTimer);
      feedFrameReady = false;
      feed.removeAttribute('src');
      feed.hidden = true;
      if ($('staleFrameBadge')) $('staleFrameBadge').hidden = true;
      if (browserStream && cameraSourceType === 'webcam') {
        browserPreview.hidden = false;
        $('cameraPlaceholder').hidden = true;
      } else {
        browserPreview.hidden = true;
        $('cameraPlaceholder').hidden = false;
      }
    }
  }

  function cameraErrorText(error, sourceLabel) {
    const detail = (error || '').toLowerCase();
    if (detail.includes('model initialization')) {
      return 'Camera is connected, but required AI models could not be loaded.';
    }
    if (detail.includes('face detection') || detail.includes('face recognition')) {
      return 'Live video is available, but face recognition needs attention.';
    }
    if (detail.includes('object detection')) {
      return 'Live video is available, but object detection needs attention.';
    }
    if (detail.includes('unable to open/read') || detail.includes('capture failed') || detail.includes('unreachable')) {
      const diagnostic = String(error || '').replace(/^camera capture \[[^\]]+\]:\s*/i, '');
      return (sourceLabel || 'Camera') + ' unreachable: ' + diagnostic.slice(0, 260);
    }
    return error ? String(error).slice(0, 260) : 'Camera could not start. Check the selected source and try again.';
  }

  function showCameraStatus(statusData) {
    const {
      status, error, source_label: sourceLabel, capture_fps: captureRate,
      inference_fps: inferenceRate, delivery_fps: deliveryRate, fps: renderRate,
      capture_backend: captureBackend, latency_ms: latencyMs,
      inference_ms: inferenceMs, frame_age_ms: frameAgeMs,
      raw_resolution: rawResolution, display_resolution: displayResolution,
      display_size: displaySize, upscale_note: upscaleNote
    } = statusData;
    latestBackendStatus = status;
    if (displaySize && $('displaySize') && Date.now() >= displaySizePendingUntil) {
      $('displaySize').value = displaySize;
      $('cameraStage').dataset.size = displaySize;
    }
    const display = browserErrorMessage && cameraSourceType === 'webcam' && status === 'Disconnected'
      ? 'Connection Failed'
      : (streamFailed && status === 'Connected'
      ? 'Connection Failed'
      : (status === 'Disconnected' && !hasStarted ? 'Standby' : status));
    const state = $('cameraState');
    state.dataset.state = display;
    $('cameraStateText').textContent = display;
    $('start').disabled = !statsLoaded || browserStarting || browserBackendStarted || ['Connecting', 'Connected'].includes(status);
    $('reconnect').disabled = !statsLoaded || cameraSourceType === 'webcam' || browserStarting;
    $('stop').disabled = !(['Connecting', 'Connected'].includes(status) || browserStream || browserBackendStarted);
    $('placeholderTitle').textContent = display === 'Standby' ? 'Camera standby' : (display === 'Connected' && !feedFrameReady ? 'Loading video frame…' : display);
    const userError = display === 'Connection Failed'
      ? (streamFailed ? 'The live stream ended. Click Reconnect or Start camera.' : (browserErrorMessage || cameraErrorText(error, sourceLabel)))
      : (status === 'Connecting' && error
        ? 'Camera connection interrupted. Reconnecting…'
        : (status === 'Connected' && error ? cameraErrorText(error, sourceLabel) : ''));
    const descriptions = {
      'Standby': 'Start the camera when you are ready to monitor.',
      'Connecting': 'Connecting to the selected camera source…',
      'Connected': feedFrameReady ? 'Live camera is connected and monitoring.' : 'Connected to camera; waiting for first decoded JPEG frame…',
      'Disconnected': 'Camera is stopped. Start it again when ready.',
      'Connection Failed': userError || 'The camera could not be connected. Check the IP/source in Settings and try again.'
    };
    $('placeholderText').textContent = descriptions[display] || 'Camera status is updating.';
    $('cameraSettingsLink').hidden = !(display === 'Connection Failed' && cameraSourceType === 'esp32');

    const activeSource = sourceLabel && sourceLabel !== 'No camera source' ? sourceLabel : configuredSourceLabel;
    const captureFps = Number.isFinite(captureRate) && captureRate > 0 ? `${captureRate.toFixed(1)} cap FPS` : '— cap FPS';
    const inferenceFps = Number.isFinite(inferenceRate) && inferenceRate > 0 ? `${inferenceRate.toFixed(1)} AI FPS` : '— AI FPS';
    const outRate = Number.isFinite(deliveryRate) && deliveryRate > 0 ? deliveryRate : renderRate;
    const browserFps = Number.isFinite(outRate) && outRate > 0 ? `${outRate.toFixed(1)} out FPS` : '— out FPS';
    const latencyInfo = Number.isFinite(latencyMs) && latencyMs > 0 ? `${latencyMs.toFixed(1)} ms rx` : 'rx latency unavailable';
    const ageInfo = Number.isFinite(frameAgeMs) ? `${frameAgeMs.toFixed(0)} ms age` : '';
    const aiMsInfo = Number.isFinite(inferenceMs) ? `${inferenceMs.toFixed(0)} ms AI` : '';
    const resInfo = rawResolution
      ? `Native ${rawResolution}${displayResolution ? ` · Display ${displayResolution}` : ''}`
      : '';
    const backendInfo = captureBackend && captureBackend !== 'Opening' ? captureBackend : '';
    $('cameraInfo').textContent = [activeSource, backendInfo, resInfo, captureFps, inferenceFps, browserFps, latencyInfo, ageInfo, aiMsInfo, userError].filter(Boolean).join(' · ');
    if (status === 'Connected' && ['Connecting to camera…', 'Reconnecting camera stream…'].includes($('message').textContent)) {
      message('');
    }
    const retainOnBriefReconnect = status === 'Connecting' && feedFrameReady && !streamFailed;
    const staleBadge = $('staleFrameBadge');
    if (staleBadge) {
      if (retainOnBriefReconnect) {
        staleBadge.textContent = 'Reconnecting…';
        staleBadge.hidden = false;
      } else if (status === 'Connected' && feedFrameReady && Number.isFinite(frameAgeMs) && frameAgeMs > 2000) {
        staleBadge.textContent = `Stale frame (${(frameAgeMs / 1000).toFixed(1)}s)`;
        staleBadge.hidden = false;
      } else {
        staleBadge.hidden = true;
      }
    }
    setFeedVisible(status === 'Connected' || retainOnBriefReconnect);
    if (status === 'Connection Failed') streamFailed = false;
  }

  function setViewSelectionUI(view) {
    document.querySelectorAll('[data-view]').forEach(option => {
      const selected = option.dataset.view === view;
      option.classList.toggle('active', selected);
      option.setAttribute('aria-pressed', String(selected));
    });
  }

  document.querySelectorAll('[data-view]').forEach(button => {
    button.onclick = safe(async () => {
      const nextView = button.dataset.view;
      viewChangedByUser = true;
      selectedView = nextView;
      viewPendingUntil = Date.now() + 3000;
      setViewSelectionUI(nextView);
      try {
        await api('view', { view: nextView });
      } finally {
        viewPendingUntil = 0;
      }
    });
  });

  if ($('displaySize')) {
    $('displaySize').onchange = safe(async () => {
      const size = $('displaySize').value;
      displaySizePendingUntil = Date.now() + 2500;
      $('cameraStage').dataset.size = size;
      try {
        await api('display_size', { display_size: size });
      } finally {
        displaySizePendingUntil = 0;
      }
    });
  }
  if ($('zoomIn')) $('zoomIn').onclick = () => { displayZoom = Math.min(3.0, +(displayZoom + 0.25).toFixed(2)); applyFeedPresentation(); };
  if ($('zoomOut')) $('zoomOut').onclick = () => { displayZoom = Math.max(0.5, +(displayZoom - 0.25).toFixed(2)); applyFeedPresentation(); };
  if ($('zoomReset')) $('zoomReset').onclick = () => { displayZoom = 1.0; displayRotation = 0; applyFeedPresentation(); };
  if ($('rotateAngle')) $('rotateAngle').onchange = () => { displayRotation = Number($('rotateAngle').value) || 0; applyFeedPresentation(); };
  if ($('fullscreenBtn')) {
    $('fullscreenBtn').onclick = () => {
      const stage = $('cameraStage');
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      else if (stage && stage.requestFullscreen) stage.requestFullscreen().catch(() => {});
    };
  }
  applyFeedPresentation();

  function speechSupported() {
    return typeof window !== 'undefined' &&
      'speechSynthesis' in window &&
      typeof window.SpeechSynthesisUtterance === 'function';
  }

  function clearSpeechQueue(cancelActive = false) {
    speechQueue.length = 0;
    if (speechSafetyTimer) {
      clearTimeout(speechSafetyTimer);
      speechSafetyTimer = null;
    }
    if (cancelActive) {
      speechActive = false;
      if (speechSupported()) {
        try { window.speechSynthesis.cancel(); } catch {}
      }
    }
  }

  function pumpSpeechQueue() {
    if (!$('sound')?.checked || speechActive || !speechQueue.length || !speechSupported()) return;
    const synth = window.speechSynthesis;
    if (synth.speaking || synth.pending) {
      setTimeout(pumpSpeechQueue, 200);
      return;
    }
    const text = speechQueue.shift();
    if (!text) return;
    try {
      const utterance = new window.SpeechSynthesisUtterance(text);
      utterance.lang = 'en-US';
      utterance.rate = 1.0;
      utterance.pitch = 1.0;
      try {
        const voices = typeof synth.getVoices === 'function' ? synth.getVoices() : [];
        const englishVoice = voices.find(v => v && typeof v.lang === 'string' && /^en(-|_|$)/i.test(v.lang));
        if (englishVoice) utterance.voice = englishVoice;
      } catch {}
      speechActive = true;
      const finish = () => {
        if (speechSafetyTimer) {
          clearTimeout(speechSafetyTimer);
          speechSafetyTimer = null;
        }
        speechActive = false;
        pumpSpeechQueue();
      };
      utterance.onend = finish;
      utterance.onerror = finish;
      speechSafetyTimer = setTimeout(finish, VOICE_SAFETY_TIMEOUT_MS);
      synth.speak(utterance);
    } catch {
      speechActive = false;
    }
  }

  function enqueueAnnouncement(text) {
    if (!$('sound')?.checked || !text || !speechSupported()) return;
    if (speechQueue.includes(text)) return;
    if (speechQueue.length >= VOICE_QUEUE_MAX) speechQueue.shift();
    speechQueue.push(text);
    pumpSpeechQueue();
  }

  function processVoiceAnnouncements(status) {
    if (!status || !['Connected', 'Connecting'].includes(status.status)) {
      announcedTracks.clear();
      clearSpeechQueue(true);
      return;
    }
    const recognized = Array.isArray(status.recognized_faces) ? status.recognized_faces : [];
    const activeIds = new Set(
      Array.isArray(status.active_track_ids)
        ? status.active_track_ids
        : recognized.map(face => face && face.track_id).filter(id => id != null)
    );
    for (const trackId of Array.from(announcedTracks.keys())) {
      if (!activeIds.has(trackId)) {
        announcedTracks.delete(trackId);
      }
    }
    if (!$('sound')?.checked) {
      clearSpeechQueue(true);
      return;
    }
    const now = Date.now();
    for (const face of recognized) {
      if (!face || face.track_id == null) continue;
      let text = '';
      if (face.status === 'authorized' && face.name) {
        text = `Authorized person detected. Welcome, ${face.name}.`;
      } else if (face.status === 'unregistered') {
        text = 'Attention! Unregistered person detected. Verification required.';
      } else {
        continue;
      }
      const prev = announcedTracks.get(face.track_id);
      const identityChanged = !prev || prev.status !== face.status || prev.name !== (face.name || null);
      const cooldownElapsed = Boolean(prev && (now - prev.lastAnnouncedAt >= VOICE_COOLDOWN_MS));
      if (identityChanged || cooldownElapsed) {
        announcedTracks.set(face.track_id, {
          lastAnnouncedAt: now,
          status: face.status,
          name: face.name || null
        });
        enqueueAnnouncement(text);
      }
    }
  }

  $('sound').onchange = () => {
    if ($('sound').checked) {
      try {
        audioContext = audioContext || new (window.AudioContext || window.webkitAudioContext)();
        audioContext.resume().catch(() => {});
        audioReady = true;
      } catch {}
      if (speechSupported()) {
        try { window.speechSynthesis.getVoices?.(); } catch {}
      }
    } else {
      announcedTracks.clear();
      clearSpeechQueue(true);
    }
  };

  function beep() {
    if (!audioContext || !audioReady || !$('sound').checked) return;
    const oscillator = audioContext.createOscillator();
    const gain = audioContext.createGain();
    oscillator.frequency.value = 740;
    gain.gain.value = .12;
    oscillator.connect(gain);
    gain.connect(audioContext.destination);
    oscillator.start();
    oscillator.stop(audioContext.currentTime + .22);
  }

  $('feed').onload = () => {
    const feed = $('feed');
    if (feed.naturalWidth > 0 && feed.naturalHeight > 0) {
      feedFrameReady = true;
      streamFailed = false;
      streamRetryCount = 0;
      feed.hidden = false;
      $('cameraPlaceholder').hidden = true;
    }
  };

  $('feed').onerror = () => {
    feedFrameReady = false;
    if (latestBackendStatus === 'Connected' && streamRetryCount < 3) {
      streamRetryCount += 1;
      $('placeholderTitle').textContent = 'Reconnecting stream…';
      $('placeholderText').textContent = `Retrying video stream (${streamRetryCount}/3)…`;
      $('cameraPlaceholder').hidden = false;
      clearTimeout(streamRetryTimer);
      streamRetryTimer = setTimeout(() => {
        if (latestBackendStatus === 'Connected') {
          $('feed').src = '/video_feed?t=' + Date.now();
        }
      }, 450);
      return;
    }
    streamFailed = true;
    setFeedVisible(false);
    $('placeholderTitle').textContent = 'Connection Failed';
    $('placeholderText').textContent = 'The live stream ended. Click Reconnect or Start camera.';
  };

  function cameraPermissionMessage(error) {
    const name = error && error.name;
    if (name === 'NotAllowedError' || name === 'SecurityError') return 'Browser camera permission was denied. Allow camera access for this local site, then click Start Camera again.';
    if (name === 'NotFoundError' || name === 'DevicesNotFoundError') return 'No laptop webcam is available to this browser. Connect or enable a camera, then try again.';
    if (name === 'NotReadableError' || name === 'TrackStartError' || name === 'AbortError') return 'The webcam could not be opened. Close other camera apps and check the Windows camera driver.';
    if (name === 'OverconstrainedError' || name === 'ConstraintNotSatisfiedError') return 'The selected webcam is unavailable. Choose another device and try again.';
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return 'This browser does not support webcam capture. Open Sentinel from http://127.0.0.1 or localhost in a current browser.';
    return `Webcam capture failed${name ? ` (${name})` : ''}: ${error && error.message ? error.message : 'unknown browser error'}`;
  }

  function setBrowserFailure(text) {
    browserErrorMessage = text;
    streamFailed = false;
    $('cameraState').dataset.state = 'Connection Failed';
    $('cameraStateText').textContent = 'Connection Failed';
    $('placeholderTitle').textContent = 'Connection Failed';
    $('placeholderText').textContent = text;
    $('cameraInfo').textContent = text;
    $('start').disabled = !statsLoaded;
    $('stop').disabled = !(browserStream || browserBackendStarted);
    setFeedVisible(false);
  }

  function newBrowserSession() {
    const values = crypto.getRandomValues(new Uint8Array(24));
    return Array.from(values, value => value.toString(16).padStart(2, '0')).join('');
  }

  async function acquireBrowserStream(deviceId = '') {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error('NotSupportedError');
    const video = { width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 30, max: 30 } };
    if (deviceId) video.deviceId = { exact: deviceId };
    return navigator.mediaDevices.getUserMedia({ video, audio: false });
  }

  async function waitForPreview(video) {
    if (video.videoWidth > 0 && video.videoHeight > 0) return;
    await new Promise((resolve, reject) => {
      const finish = error => {
        clearTimeout(timer);
        video.removeEventListener('loadedmetadata', loaded);
        video.removeEventListener('error', failed);
        error ? reject(error) : resolve();
      };
      const loaded = () => finish();
      const failed = () => finish(new Error('The browser could not decode the webcam preview.'));
      const timer = setTimeout(() => finish(new Error('The webcam opened but did not provide video dimensions.')), 6000);
      video.addEventListener('loadedmetadata', loaded, { once: true });
      video.addEventListener('error', failed, { once: true });
    });
  }

  async function listWebcams(preferredId = activeWebcamId) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return [];
    const devices = (await navigator.mediaDevices.enumerateDevices()).filter(item => item.kind === 'videoinput');
    const selectedId = devices.some(item => item.deviceId === preferredId) ? preferredId : (devices[0] && devices[0].deviceId) || '';
    webcamDevice.replaceChildren();
    for (const [index, device] of devices.entries()) {
      const option = document.createElement('option');
      option.value = device.deviceId;
      option.textContent = device.label || `Webcam ${index + 1}`;
      webcamDevice.append(option);
    }
    webcamDevice.disabled = devices.length < 2 || !browserStream;
    webcamDevice.hidden = cameraSourceType !== 'webcam';
    if (selectedId) webcamDevice.value = selectedId;
    return devices;
  }

  function showBrowserPreview(stream) {
    browserStream = stream;
    const track = stream.getVideoTracks()[0];
    activeWebcamId = track && track.getSettings ? (track.getSettings().deviceId || '') : '';
    browserPreview.srcObject = stream;
    browserPreview.hidden = false;
    $('feed').hidden = true;
    $('feed').removeAttribute('src');
    $('cameraPlaceholder').hidden = true;
    if (track) track.addEventListener('ended', () => {
      if (browserStream && browserStream.getVideoTracks().includes(track)) stopBrowserSession('The webcam disconnected while streaming. Reconnect it and click Start Camera.');
    }, { once: true });
    return browserPreview.play();
  }

  function releaseBrowserTracks() {
    if (browserStream) browserStream.getTracks().forEach(track => track.stop());
    browserStream = null;
    browserPreview.pause();
    browserPreview.srcObject = null;
    browserPreview.hidden = true;
    webcamDevice.disabled = true;
  }

  async function stopBrowserSession(errorText = '') {
    browserPumpActive = false;
    clearTimeout(browserPumpTimer);
    releaseBrowserTracks();
    const hadBackend = browserBackendStarted;
    browserBackendStarted = false;
    browserSession = '';
    if (hadBackend) {
      try { await api('stop', {}); } catch {}
    }
    if (errorText) setBrowserFailure(errorText);
    else { browserErrorMessage = ''; setFeedVisible(false); }
  }

  async function pumpBrowserFrames() {
    if (!browserPumpActive || !browserStream) return;
    try {
      if (browserPreview.videoWidth > 0 && browserPreview.videoHeight > 0) {
        const scale = Math.min(1, 800 / browserPreview.videoWidth);
        uploadCanvas.width = Math.max(2, Math.round(browserPreview.videoWidth * scale));
        uploadCanvas.height = Math.max(2, Math.round(browserPreview.videoHeight * scale));
        uploadContext.drawImage(browserPreview, 0, 0, uploadCanvas.width, uploadCanvas.height);
        const blob = await new Promise(resolve => uploadCanvas.toBlob(resolve, 'image/jpeg', 0.78));
        if (!blob) throw new Error('The browser could not encode the webcam frame.');
        const response = await fetch('/api/camera/frame', {
          method: 'POST',
          headers: { 'Content-Type': 'image/jpeg', 'X-CSRF-Token': csrf, 'X-Camera-Session': browserSession },
          body: blob,
          cache: 'no-store'
        });
        let result = {};
        try { result = await response.json(); } catch {}
        if (!response.ok) throw new Error(result.error || `Frame upload failed (${response.status}).`);
        browserFrameErrors = 0;
      }
    } catch (error) {
      browserFrameErrors++;
      if (browserFrameErrors >= 3) {
        await stopBrowserSession(`Webcam frames stopped reaching the server: ${error.message}`);
        return;
      }
    }
    if (browserPumpActive) browserPumpTimer = setTimeout(pumpBrowserFrames, 90);
  }

  async function startBrowserCamera() {
    if (browserStarting || browserBackendStarted) return;
    browserStarting = true;
    $('start').disabled = true;
    browserErrorMessage = '';
    streamFailed = false;
    const rememberedId = localStorage.getItem('sentinel-webcam-device') || '';
    let stream;
    try {
      try { stream = await acquireBrowserStream(rememberedId); }
      catch (error) {
        if (!rememberedId || !['NotFoundError', 'OverconstrainedError', 'ConstraintNotSatisfiedError'].includes(error.name)) throw error;
        stream = await acquireBrowserStream();
      }
      await showBrowserPreview(stream);
      await waitForPreview(browserPreview);
      const devices = await listWebcams(activeWebcamId || rememberedId);
      if (!devices.length) throw new Error('The browser opened a stream but cannot enumerate a webcam device.');
      if (activeWebcamId) localStorage.setItem('sentinel-webcam-device', activeWebcamId);
    } catch (error) {
      if (stream && stream !== browserStream) stream.getTracks().forEach(track => track.stop());
      await stopBrowserSession(cameraPermissionMessage(error));
      browserStarting = false;
      $('start').disabled = !statsLoaded;
      return;
    }
    browserSession = newBrowserSession();
    try {
      const result = await api('start', { browser_session: browserSession });
      if (!result.started) throw new Error(result.error || 'The Python camera pipeline did not start.');
      browserBackendStarted = true;
      browserPumpActive = true;
      browserFrameErrors = 0;
      pumpBrowserFrames();
      message('Laptop webcam connected. Live frames are being processed by Sentinel.');
    } catch (error) {
      await stopBrowserSession(error.message);
    } finally {
      browserStarting = false;
      $('start').disabled = !statsLoaded || browserBackendStarted || ['Connecting', 'Connected'].includes($('cameraStateText').textContent);
    }
  }

  if (webcamDevice) webcamDevice.onchange = safe(async () => {
    const deviceId = webcamDevice.value;
    if (!deviceId) return;
    localStorage.setItem('sentinel-webcam-device', deviceId);
    if (!browserBackendStarted) return;
    const old = browserStream;
    const oldDeviceId = activeWebcamId;
    let replacement;
    try {
      replacement = await acquireBrowserStream(deviceId);
      await showBrowserPreview(replacement);
      await waitForPreview(browserPreview);
      if (old) old.getTracks().forEach(track => track.stop());
      await listWebcams(deviceId);
    } catch (error) {
      if (replacement) replacement.getTracks().forEach(track => track.stop());
      browserStream = old;
      activeWebcamId = oldDeviceId;
      if (old) {
        browserPreview.srcObject = old;
        browserPreview.hidden = false;
        browserPreview.play().catch(() => {});
      }
      message(cameraPermissionMessage(error), true);
    }
  });

  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener('devicechange', async () => {
      const devices = await listWebcams(activeWebcamId);
      if (browserStream && activeWebcamId && !devices.some(device => device.deviceId === activeWebcamId)) {
        await stopBrowserSession('The selected webcam was disconnected. Connect it again and restart the camera.');
      }
    });
  }

  $('start').onclick = safe(async () => {
    hasStarted = true;
    streamFailed = false;
    feedFrameReady = false;
    streamRetryCount = 0;
    $('feed').removeAttribute('src');
    if (cameraSourceType === 'webcam') return await startBrowserCamera();
    const result = await api('start', {});
    message(result.started ? 'Connecting to camera…' : 'Camera is already connecting or connected.');
  });

  $('reconnect').onclick = safe(async () => {
    hasStarted = true;
    streamFailed = false;
    feedFrameReady = false;
    streamRetryCount = 0;
    $('feed').removeAttribute('src');
    const result = await api('camera/reconnect', {});
    message(result.started ? 'Reconnecting camera stream…' : 'Camera reconnect rejected.');
  });

  $('stop').onclick = safe(async () => {
    streamFailed = false;
    feedFrameReady = false;
    streamRetryCount = 0;
    clearTimeout(streamRetryTimer);
    $('feed').removeAttribute('src');
    if (cameraSourceType === 'webcam') await stopBrowserSession();
    else {
      await api('stop', {});
      setFeedVisible(false);
    }
    hasStarted = true;
    message('Camera stopped.');
    announcedTracks.clear();
    clearSpeechQueue(true);
    pollDashboard();
  });

  $('dashSimTemp').onchange = safe(async () => {
    await api('simulation', { temp_anomaly: $('dashSimTemp').checked });
    pollDashboard();
  });
  $('dashSimMetal').onchange = safe(async () => {
    await api('simulation', { metal_detected: $('dashSimMetal').checked });
    pollDashboard();
  });
  $('dashSimDist').oninput = () => {
    dashSliderDragging = true;
    $('dashSimDistVal').textContent = $('dashSimDist').value + ' cm';
  };
  $('dashSimDist').onchange = safe(async () => {
    dashSliderDragging = false;
    await api('simulation', { distance_cm: Number($('dashSimDist').value) });
    pollDashboard();
  });
  $('dashSimReset').onclick = safe(async () => {
    await api('simulation/reset', {});
    message('Simulation inputs reset to normal.');
    pollDashboard();
  });

  function renderDiagnostics(status) {
    const grid = $('diagSummaryGrid');
    const raw = $('diagRawJson');
    if (!grid || !raw) return;
    const facts = [
      ['Operating Mode', status.mode_badge || status.operating_mode || '—'],
      ['Capture Backend', status.capture_backend || '—'],
      ['Raw Resolution', status.raw_resolution || '—'],
      ['Display Resolution', status.display_resolution || '—'],
      ['Upscaling Note', status.upscale_note || 'Native resolution'],
      ['Capture / Render / Delivery FPS', `${status.capture_fps ?? 0} / ${status.fps ?? 0} / ${status.delivery_fps ?? 0}`],
      ['AI Inference Rate / Latency', `${status.inference_fps ?? 0} FPS · ${status.inference_ms != null ? status.inference_ms + ' ms' : 'Unavailable'}`],
      ['Frame Age / Stream RX', `${status.frame_age_ms != null ? status.frame_age_ms + ' ms' : 'Unavailable'} · ${status.latency_ms != null ? status.latency_ms + ' ms' : 'Unavailable'}`],
      ['Object / Pose Models', `${status.object_model || '—'} / ${status.pose_model || '—'}`],
      ['Supported Hazard Classes', (status.hazard_classes || []).join(', ') || 'None'],
      ['Process Memory', status.memory_mb != null ? `${status.memory_mb} MB` : 'Unavailable']
    ];
    grid.replaceChildren();
    for (const [label, value] of facts) {
      const tile = el('div', undefined, 'telemetry-tile');
      tile.append(el('small', label), el('strong', String(value)));
      grid.append(tile);
    }
    raw.textContent = JSON.stringify(status, null, 2);
  }

  async function pollDashboard() {
    if (pollBusy) return;
    if (document.hidden) {
      dashboardPoll = setTimeout(pollDashboard, 10000);
      return;
    }
    pollBusy = true;
    try {
      const [status, events] = await Promise.all([api('status'), api('events')]);
      updateModeBadge(status.operating_mode, status.mode_badge);
      renderAnomalyBanner(status, beep);

      const simPanel = $('dashboardSimPanel');
      simPanel.hidden = !status.is_simulation;
      if (status.is_simulation && status.simulation_inputs) {
        $('dashSimTemp').checked = Boolean(status.simulation_inputs.temp_anomaly);
        $('dashSimMetal').checked = Boolean(status.simulation_inputs.metal_detected);
        if (!dashSliderDragging) {
          $('dashSimDist').value = Math.round(status.simulation_inputs.distance_cm);
          $('dashSimDistVal').textContent = Math.round(status.simulation_inputs.distance_cm) + ' cm';
        }
        if (Array.isArray(status.lcd_lines)) {
          $('dashLcdLine0').textContent = status.lcd_lines[0] || '';
          $('dashLcdLine1').textContent = status.lcd_lines[1] || '';
        }
      }

      if (!viewChangedByUser && status.view && status.view !== 'normal' && !viewSyncInFlight) {
        viewSyncInFlight = true;
        api('view', { view: 'normal' }).catch(() => {}).finally(() => { viewSyncInFlight = false; });
      } else if (viewChangedByUser && Date.now() >= viewPendingUntil && status.view && status.view !== selectedView && !viewSyncInFlight) {
        viewSyncInFlight = true;
        api('view', { view: selectedView }).catch(() => {}).finally(() => { viewSyncInFlight = false; });
      }
      setViewSelectionUI(selectedView);
      if (!statsLoaded) {
        const settings = await api('settings');
        cameraSourceType = settings.camera_source || 'esp32';
        configuredSourceLabel = cameraSourceType === 'esp32'
          ? (settings.esp32_url ? `ESP32-CAM (${settings.esp32_url})` : 'Add the ESP32-CAM streaming URL in Settings.')
          : cameraSourceType === 'simulated'
            ? 'Simulated Camera (Software Only)'
            : 'Laptop Webcam (browser capture)';
        webcamDevice.hidden = cameraSourceType !== 'webcam';
        statsLoaded = true;
      }
      const registered = status.registered;
      const outFps = status.delivery_fps && status.delivery_fps > 0 ? status.delivery_fps : status.fps;
      const summary = [
        ['Registered people', registered],
        ['Authorized in view', status.authorized],
        ['Unregistered in view', status.unregistered],
        ['People detected', status.people],
        ['Open alerts', status.alerts],
        ['Browser FPS', outFps ? outFps.toFixed(1) : '—']
      ];
      const stats = $('stats');
      stats.replaceChildren();
      for (const [label, value] of summary) {
        const card = el('div', undefined, 'stat');
        card.append(el('small', label), el('strong', value));
        stats.append(card);
      }
      showCameraStatus(status);
      processVoiceAnnouncements(status);
      renderEvents(events.slice(0, 4), $('recent'));
      renderDiagnostics(status);
      const newest = events[0]?.id || null;
      if (previousAlert !== null && newest && newest !== previousAlert) beep();
      previousAlert = newest;
      pollDelay = 1600;
    } catch (error) {
      setBackendConnection(false);
      $('start').disabled = true;
      $('reconnect').disabled = true;
      $('stop').disabled = true;
      $('cameraState').dataset.state = 'Connection Failed';
      $('cameraStateText').textContent = 'Connection Lost';
      $('placeholderTitle').textContent = 'Connection Lost';
      $('placeholderText').textContent = 'Live data is unavailable. Reconnecting automatically…';
      $('cameraInfo').textContent = 'The server is unavailable. The dashboard will reconnect automatically.';
      setFeedVisible(false);
      const stats = $('stats');
      stats.replaceChildren();
      for (const label of ['Registered people', 'Authorized in view', 'Unregistered in view', 'People detected', 'Open alerts', 'Camera FPS']) {
        const card = el('div', undefined, 'stat');
        card.append(el('small', label), el('strong', '—'));
        stats.append(card);
      }
      $('recent').replaceChildren(el('p', 'Live alerts are unavailable while the server reconnects.'));
      pollDelay = Math.min(15000, Math.round(pollDelay * 1.8));
    } finally {
      pollBusy = false;
      dashboardPoll = setTimeout(pollDashboard, pollDelay);
    }
  }

  pollDashboard();
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      clearTimeout(dashboardPoll);
      dashboardPoll = setTimeout(pollDashboard, 0);
    }
  });
  window.addEventListener('pagehide', () => {
    clearTimeout(dashboardPoll);
    clearSpeechQueue(true);
    if (browserStream || browserBackendStarted) {
      browserPumpActive = false;
      clearTimeout(browserPumpTimer);
      releaseBrowserTracks();
      if (browserBackendStarted) {
        fetch('/api/stop', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf }, body: '{}', keepalive: true }).catch(() => {});
      }
    }
    $('feed').removeAttribute('src');
  }, { once: true });
}

if (page === 'register') {
  let captureTimer = null;
  let captureBusy = false;
  let previewUrl = null;

  function detachLivePreview() {
    $('livePreview').removeAttribute('src');
    $('livePreview').hidden = true;
    $('livePlaceholder').hidden = false;
  }

  async function attachLivePreview() {
    const status = await api('status');
    if (status.status === 'Connected') {
      $('livePreview').src = '/video_feed';
      $('livePreview').hidden = false;
      $('livePlaceholder').hidden = true;
    } else {
      detachLivePreview();
      $('livePlaceholder').querySelector('span').textContent = 'Start the camera from Live surveillance first.';
    }
  }

  document.querySelectorAll('[data-tab]').forEach(button => {
    button.onclick = safe(async () => {
      const live = button.dataset.tab === 'live';
      document.querySelectorAll('[data-tab]').forEach(option => {
        const selected = option === button;
        option.classList.toggle('active', selected);
        option.setAttribute('aria-selected', String(selected));
      });
      $('uploadPane').hidden = live;
      $('livePane').hidden = !live;
      if (live) await attachLivePreview();
      else detachLivePreview();
    });
  });

  $('photo').onchange = () => {
    const file = $('photo').files[0];
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    if (file) {
      previewUrl = URL.createObjectURL(file);
      $('preview').src = previewUrl;
      $('preview').hidden = false;
    }
  };

  $('registration').onsubmit = safe(async event => {
    event.preventDefault();
    const person = await api('persons', new FormData(event.target));
    message(person.name + ' registered successfully.');
    event.target.reset();
    $('preview').hidden = true;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = null;
  });

  async function captureStep(form) {
    if (captureBusy || !captureTimer) return;
    captureBusy = true;
    try {
      const result = await api('persons/live/step', {});
      $('captureProgress').value = result.progress || 0;
      if (result.skipped) $('captureStatus').textContent = result.skipped;
      if (result.complete) {
        clearTimeout(captureTimer);
        captureTimer = null;
        $('captureStatus').textContent = result.person.name + ' registered successfully.';
        message(result.person.name + ' registered successfully.');
        form.reset();
        $('captureStart').disabled = false;
        $('captureCancel').hidden = true;
      }
    } catch (error) {
      clearTimeout(captureTimer);
      captureTimer = null;
      $('captureStatus').textContent = error.message;
      $('captureStart').disabled = false;
      $('captureCancel').hidden = true;
    } finally {
      captureBusy = false;
      if (captureTimer) captureTimer = setTimeout(() => captureStep(form), 500);
    }
  }

  $('liveRegistration').onsubmit = safe(async event => {
    event.preventDefault();
    const name = event.target.elements.name.value.trim();
    await api('persons/live/start', { name, consent: event.target.elements.consent.checked });
    $('captureProgress').hidden = false;
    $('captureProgress').value = 0;
    $('captureStart').disabled = true;
    $('captureCancel').hidden = false;
    $('captureStatus').textContent = 'Hold still, then slowly turn your face to show different angles.';
    captureTimer = setTimeout(() => captureStep(event.target), 500);
  });

  $('captureCancel').onclick = safe(async () => {
    if (captureTimer) clearTimeout(captureTimer);
    captureTimer = null;
    await api('persons/live/cancel', {});
    $('captureStart').disabled = false;
    $('captureCancel').hidden = true;
    $('captureStatus').textContent = 'Capture cancelled.';
  });

  window.addEventListener('pagehide', () => {
    if (captureTimer) clearTimeout(captureTimer);
    detachLivePreview();
  }, { once: true });
}

if (page === 'persons') {
  const loadPersons = safe(async () => {
    const people = await api('persons');
    $('persons').replaceChildren();
    if (!people.length) $('persons').append(el('p', 'No authorized people have been registered.'));
    for (const person of people) {
      const card = el('div', undefined, 'person');
      const image = el('img');
      image.src = '/images/authorized/' + person.id + '.jpg';
      image.alt = 'Registered portrait';
      const remove = el('button', 'Remove person', 'button-secondary');
      remove.onclick = safe(async () => {
        if (confirm('Remove this person and their stored face data?')) {
          await api('persons/' + person.id + '/remove', {});
          await loadPersons();
        }
      });
      card.append(image, el('strong', person.name), remove);
      $('persons').append(card);
    }
  });
  loadPersons();
}

if (page === 'events') {
  let busy = false;
  const refresh = async () => {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const [_, status] = await Promise.all([loadEvents(), api('status')]);
      updateModeBadge(status.operating_mode, status.mode_badge);
    }
    catch (error) { message(error.message, true); }
    finally { busy = false; }
  };
  refresh();
  const eventPoll = setInterval(refresh, 5000);
  window.addEventListener('pagehide', () => clearInterval(eventPoll), { once: true });

  const deleteDialog = $('deleteAllDialog');
  $('deleteAllRecords').onclick = () => {
    if (!$('deleteAllRecords').disabled) deleteDialog.showModal();
  };
  $('cancelDeleteAll').onclick = () => deleteDialog.close();
  $('confirmDeleteAll').onclick = async () => {
    const confirmButton = $('confirmDeleteAll');
    confirmButton.disabled = true;
    try {
      const result = await api('events/delete-all', { confirm: true });
      deleteDialog.close();
      try {
        await loadEvents();
        if (result.image_errors) {
          message('Deleted ' + result.deleted_count + ' detection records, but ' + result.image_errors + ' captured alert image(s) could not be removed.', true);
        } else {
          message(result.deleted_count ? 'All detection records have been deleted.' : 'No detection records were available.');
        }
      } catch (error) {
        message('Detection records were deleted, but the list could not be refreshed: ' + error.message, true);
      }
    } catch (error) {
      message(error.message, true);
    } finally {
      confirmButton.disabled = false;
    }
  };
}

if (page === 'settings') {
  const settingIds = ['settings', 'operatingMode', 'sourceType', 'esp32Source', 'robotUrl', 'objectsEnabled', 'robotTestStatus', 'testRobot'];
  const missingSettings = settingIds.filter(id => !$(id));
  if (missingSettings.length) {
    message('Settings page is missing controls: ' + missingSettings.join(', ') + '. Reload the page to refresh its files.', true);
  } else {
    let lastAutoUrls = null;
    async function loadSettings() {
      const settings = await api('settings');
      updateModeBadge(settings.operating_mode, settings.mode_badge);
      $('operatingMode').value = settings.operating_mode || 'live_camera_sim';
      $('sourceType').value = settings.camera_source || 'esp32';
      $('esp32Source').value = settings.esp32_url || '';
      $('robotUrl').value = settings.robot_url || '';
      $('objectsEnabled').checked = Boolean(settings.objects_enabled);
      lastAutoUrls = urlsForIp($('esp32Source').value);
      updateSourceFields();
      $('settingsDiagJson').textContent = JSON.stringify(settings, null, 2);
    }

    function urlsForIp(value) {
      const candidate = value.trim().replace(/^https?:\/\//i, '').split(/[/:]/)[0];
      const octets = candidate.split('.').map(Number);
      if (octets.length !== 4 || octets.some(part => !Number.isInteger(part) || part < 0 || part > 255)) return null;
      const ip = octets.join('.');
      return { camera: `http://${ip}:81/stream`, robot: `http://${ip}/api/command` };
    }

    function autofillHardwareUrls() {
      const urls = urlsForIp($('esp32Source').value);
      if (!urls) return;
      if (!$('robotUrl').value || (lastAutoUrls && $('robotUrl').value === lastAutoUrls.robot)) $('robotUrl').value = urls.robot;
      lastAutoUrls = urls;
    }

    function updateSourceFields() {
      const type = $('sourceType').value;
      $('esp32Source').required = type === 'esp32';
    }

    $('sourceType').onchange = updateSourceFields;
    $('esp32Source').addEventListener('input', autofillHardwareUrls);
    $('settings').onsubmit = safe(async event => {
      event.preventDefault();
      const res = await api('settings', {
        operating_mode: $('operatingMode').value,
        camera_source: $('sourceType').value,
        webcam_index: '0',
        esp32_url: $('esp32Source').value.trim(),
        robot_url: $('robotUrl').value.trim(),
        objects_enabled: $('objectsEnabled').checked
      });
      updateModeBadge(res.settings.operating_mode, res.settings.mode_badge);
      $('settingsDiagJson').textContent = JSON.stringify(res.settings, null, 2);
      const note = res.settings.operating_mode === 'hardware'
        ? 'Settings saved. Click "Activate Hardware Mode" to verify controller telemetry before physical movement.'
        : 'Settings saved.';
      $('robotTestStatus').textContent = note;
      message(note);
    });
    $('testRobot').onclick = async () => {
      $('robotTestStatus').textContent = 'Reading controller telemetry only. No movement command will be sent.';
      try {
        const result = await api('robot/test', {});
        $('robotTestStatus').textContent = result.reachable
          ? 'Controller reachable. Telemetry received; no movement command was sent.'
          : (result.error || 'Controller API is unavailable.');
      } catch (error) {
        $('robotTestStatus').textContent = error.message;
      }
    };
    $('activateHardwareBtn').onclick = safe(async () => {
      $('robotTestStatus').textContent = 'Verifying ESP32 robot controller telemetry…';
      try {
        const result = await api('robot/connect', {});
        updateModeBadge(result.operating_mode, result.mode_badge);
        $('operatingMode').value = 'hardware';
        $('robotTestStatus').textContent = 'Hardware controller verified and Live Hardware mode activated.';
        message('Live Hardware mode activated.');
      } catch (error) {
        $('robotTestStatus').textContent = 'Hardware activation blocked: ' + error.message;
        message('Hardware activation blocked: ' + error.message, true);
      }
    });
    $('deactivateHardwareBtn').onclick = safe(async () => {
      const result = await api('robot/disconnect', {});
      updateModeBadge(result.operating_mode, result.mode_badge);
      $('operatingMode').value = result.operating_mode || 'live_camera_sim';
      $('robotTestStatus').textContent = 'Returned safely to Live Camera + Simulated Hardware mode.';
      message('Returned to simulation mode.');
    });
    loadSettings().catch(error => message(error.message, true));
  }
}

if (page === 'robot') {
  let simSliderDragging = false;
  let speedSliderDragging = false;
  let speedThrottleTimer = null;
  let pendingSpeedValue = null;

  function renderSpeedUI(pct, effPct = 0, leftPct = 0, rightPct = 0, isSim = true) {
    const clamped = Math.max(0, Math.min(100, Math.round(Number(pct ?? 50))));
    const pwm = Math.round(clamped * 255 / 100);
    const effClamped = Math.max(0, Math.min(100, Math.round(Number(effPct ?? 0))));
    const effPwm = Math.round(effClamped * 255 / 100);
    $('speedPercentLabel').textContent = `${clamped}%`;
    $('pwmDutyLabel').textContent = `${pwm} / 255`;
    $('speedGaugeFill').style.width = `${clamped}%`;
    if (!speedSliderDragging) $('speedSlider').value = clamped;
    document.querySelectorAll('.speed-preset').forEach(btn => {
      btn.classList.toggle('active', Number(btn.dataset.speed) === clamped);
    });
    const fmtMotor = val => {
      const n = Math.round(Number(val || 0));
      if (n === 0) return '0% (STOP)';
      return `${n > 0 ? '+' : ''}${n}%${isSim ? ' [SIM]' : ''}`;
    };
    $('leftMotorSpeed').textContent = fmtMotor(leftPct);
    $('rightMotorSpeed').textContent = fmtMotor(rightPct);
    $('effectiveSpeedLabel').textContent = `${effClamped}% · PWM ${effPwm}`;
  }

  function renderRobot(status) {
    const isSim = Boolean(status.is_simulation);
    const connected = isSim ? Boolean(status.sim_connected) : status.connected === true;
    const telemetry = status.telemetry;
    updateModeBadge(status.operating_mode, status.mode_badge);
    renderAnomalyBanner(telemetry ? Object.assign({}, status, telemetry) : status);

    $('robotStatus').classList.toggle('connected', connected);
    $('robotStatus').lastChild.textContent = isSim
      ? (connected ? 'SIMULATED CONTROLLER' : 'SIMULATED LINK LOST')
      : (connected ? 'Robot Connected' : 'Robot Disconnected');

    $('robotMode').textContent = status.mode === 'autonomous' ? 'Autonomous' : 'Manual';
    $('robotMovement').textContent = connected ? (status.movement || 'stop').toUpperCase() : 'STOP';
    $('robotConfig').textContent = isSim ? 'Simulated Python Engine' : (status.configured ? 'URL configured' : 'Not configured');
    const zeroSpeed = isSim && Number(status.speed_percent ?? telemetry?.speed_percent ?? 50) === 0;
    $('robotNote').textContent = isSim
      ? (connected
        ? (zeroSpeed
          ? 'Motor speed is 0%. Movement is stopped; raise speed above 0% and choose a direction.'
          : `Simulation active (${telemetry?.status || 'READY'}). Manual driving ignores ultrasonic limits; autonomous mode avoids obstacles ≤ 60 cm.`)
        : 'Simulated connection failure is active. Movement is halted.')
      : (connected
        ? (status.safety_ready ? 'Live hardware telemetry current.' : 'Controller reachable, but onboard safety blocks movement.')
        : (status.error || 'Movement disabled until Live Hardware mode is verified and connected.'));

    document.querySelectorAll('.mode-option').forEach(button => {
      const selected = button.dataset.command === status.mode;
      button.classList.toggle('active', selected);
      button.setAttribute('aria-pressed', String(selected));
      button.disabled = button.dataset.command === 'autonomous' ? !status.autonomous_available : !connected;
    });
    document.querySelectorAll('.direction').forEach(button => {
      const isStop = button.dataset.command === 'stop';
      const isAuto = button.dataset.command === 'autonomous';
      button.disabled = isStop
        ? !(isSim || status.reachable)
        : (isAuto ? !status.autonomous_available : (!status.manual_available || status.mode !== 'manual'));
    });
    $('emergencyStop').disabled = !(isSim || status.reachable);
    $('resetEmergency').disabled = !(isSim || status.reachable) || !telemetry || telemetry.emergency !== true;

    const speedPct = telemetry?.speed_percent ?? status.speed_percent ?? 50;
    const effSpeed = telemetry?.effective_speed_percent ?? status.effective_speed_percent ?? 0;
    const leftSpd = telemetry?.left_motor_speed ?? status.left_motor_speed ?? 0;
    const rightSpd = telemetry?.right_motor_speed ?? status.right_motor_speed ?? 0;
    renderSpeedUI(speedPct, effSpeed, leftSpd, rightSpd, isSim);
    const speedControlsEnabled = isSim || (connected && telemetry?.speed_supported === true);
    $('speedSlider').disabled = !speedControlsEnabled;
    document.querySelectorAll('.speed-preset').forEach(btn => { btn.disabled = !speedControlsEnabled; });

    const simSection = $('simulationControls');
    simSection.hidden = !isSim;
    if (isSim && status.simulation_inputs) {
      const inp = status.simulation_inputs;
      $('simTempToggle').checked = Boolean(inp.temp_anomaly);
      $('simMetalToggle').checked = Boolean(inp.metal_detected);
      $('simSonarFailToggle').checked = Boolean(inp.ultrasonic_failed);
      $('simConnFailToggle').checked = Boolean(inp.connection_failed);
      $('simLcdToggle').checked = Boolean(inp.lcd_available);
      $('simBuzzerToggle').checked = Boolean(inp.buzzer_enabled);
      if (!simSliderDragging) {
        $('simDistanceSlider').value = Math.round(inp.distance_cm);
        $('simDistanceValue').textContent = Math.round(inp.distance_cm) + ' cm';
      }
    }

    const lcdCard = $('lcdPreview');
    if (telemetry && Array.isArray(telemetry.lcd_lines)) {
      lcdCard.hidden = false;
      $('lcdLine0').textContent = telemetry.lcd_lines[0] || '';
      $('lcdLine1').textContent = telemetry.lcd_lines[1] || '';
    } else {
      lcdCard.hidden = true;
    }

    $('telemetryAge').textContent = isSim ? 'SIMULATED TELEMETRY · Live' : (connected ? 'LIVE HARDWARE · Refreshed now' : 'Hardware telemetry unavailable');

    const tag = isSim ? ' [SIM]' : '';
    const facts = telemetry ? [
      ['Data Source', isSim ? 'SIMULATED' : 'LIVE HARDWARE'],
      ['Combined Anomaly' + tag, telemetry.anomaly_supported === false ? 'Unavailable' : (telemetry.anomaly_status || 'SYSTEM NORMAL')],
      ['Anomaly Source', telemetry.anomaly_source || 'Unavailable'],
      ['Speed / PWM' + tag, `${telemetry.speed_percent ?? '—'}% (PWM ${telemetry.pwm_duty ?? '—'}/255)`],
      ['Effective Output' + tag, `${telemetry.effective_speed_percent ?? 0}% (PWM ${telemetry.effective_pwm_duty ?? 0})`],
      ['Left / Right Motors' + tag, `${telemetry.left_motor_speed ?? 0}% / ${telemetry.right_motor_speed ?? 0}%`],
      ['Network', telemetry.network_ready ? 'Ready' + tag : 'Link Lost' + tag],
      ['Camera', telemetry.camera_ready ? 'Ready' : (telemetry.camera_error || 'Not ready')],
      ['Distance' + tag, telemetry.distance_cm == null ? 'No valid sonar echo' + tag : `${Number(telemetry.distance_cm).toFixed(1)} cm${tag}`],
      ['Automatic Mode', telemetry.auto_available ? 'Available' : 'Unavailable'],
      ['Auto Turns', telemetry.auto_right_turns ?? '—'],
      ['Emergency Stop', telemetry.emergency ? 'ACTIVE' : 'Clear'],
      ['Controller Status', telemetry.status || 'Unknown'],
      ['Temperature' + tag, telemetry.temperature_status || 'Unavailable'],
      ['Metal Sensing' + tag, telemetry.metal_enabled ? (telemetry.metal_status || 'Unavailable') : 'Not monitored'],
      ['LCD' + tag, telemetry.lcd_ready ? 'Ready' + tag : 'Unavailable / offline' + tag],
      ['Buzzer' + tag, telemetry.buzzer_enabled ? (telemetry.buzzer_on == null ? 'Unavailable' : telemetry.buzzer_on ? 'ON' + tag : 'OFF' + tag) : 'Disabled'],
      ['Last Command', telemetry.last_command || '—'],
      ['Control Revision', telemetry.control_revision ?? '—']
    ] : [];

    const grid = $('telemetryGrid');
    grid.replaceChildren();
    if (!facts.length) grid.append(el('p', status.error || 'Verify and activate Live Hardware in Settings to view live hardware telemetry.'));
    for (const [label, value] of facts) {
      const tile = el('div'); tile.className = 'telemetry-tile';
      tile.append(el('small', label), el('strong', String(value)));
      grid.append(tile);
    }
    const rawJson = $('robotRawJson');
    if (rawJson) rawJson.textContent = JSON.stringify(status, null, 2);
  }

  let robotBusy = false;
  const refreshRobot = async () => {
    if (robotBusy || document.hidden) return;
    robotBusy = true;
    try { renderRobot(await api('robot')); }
    catch (error) { $('robotNote').textContent = error.message; }
    finally { robotBusy = false; }
  };

  async function sendSpeed(value) {
    try {
      renderRobot(await api('robot/speed', { speed_percent: Number(value) }));
    } catch (error) {
      message(error.message, true);
    }
  }

  $('speedSlider').oninput = () => {
    speedSliderDragging = true;
    const val = Number($('speedSlider').value);
    pendingSpeedValue = val;
    renderSpeedUI(val);
    if (!speedThrottleTimer) {
      speedThrottleTimer = setTimeout(async () => {
        speedThrottleTimer = null;
        if (pendingSpeedValue !== null) {
          const toSend = pendingSpeedValue;
          pendingSpeedValue = null;
          await sendSpeed(toSend);
        }
      }, 120);
    }
  };
  $('speedSlider').onchange = async () => {
    speedSliderDragging = false;
    if (speedThrottleTimer) {
      clearTimeout(speedThrottleTimer);
      speedThrottleTimer = null;
    }
    pendingSpeedValue = null;
    await sendSpeed($('speedSlider').value);
  };
  document.querySelectorAll('.speed-preset').forEach(btn => {
    btn.onclick = safe(async () => {
      speedSliderDragging = false;
      await sendSpeed(btn.dataset.speed);
    });
  });

  document.querySelectorAll('[data-command]').forEach(button => {
    button.onclick = safe(async () => {
      renderRobot(await api('robot', { command: button.dataset.command }));
    });
  });
  $('emergencyStop').onclick = safe(async () => renderRobot(await api('robot', { command: 'estop' })));
  $('resetEmergency').onclick = safe(async () => renderRobot(await api('robot', { command: 'reset' })));

  $('simTempToggle').onchange = safe(async () => renderRobot(await api('simulation', { temp_anomaly: $('simTempToggle').checked })));
  $('simMetalToggle').onchange = safe(async () => renderRobot(await api('simulation', { metal_detected: $('simMetalToggle').checked })));
  $('simSonarFailToggle').onchange = safe(async () => renderRobot(await api('simulation', { ultrasonic_failed: $('simSonarFailToggle').checked })));
  $('simConnFailToggle').onchange = safe(async () => renderRobot(await api('simulation', { connection_failed: $('simConnFailToggle').checked })));
  $('simLcdToggle').onchange = safe(async () => renderRobot(await api('simulation', { lcd_available: $('simLcdToggle').checked })));
  $('simBuzzerToggle').onchange = safe(async () => renderRobot(await api('simulation', { buzzer_enabled: $('simBuzzerToggle').checked })));
  $('simDistanceSlider').oninput = () => {
    simSliderDragging = true;
    $('simDistanceValue').textContent = $('simDistanceSlider').value + ' cm';
  };
  $('simDistanceSlider').onchange = safe(async () => {
    simSliderDragging = false;
    renderRobot(await api('simulation', { distance_cm: Number($('simDistanceSlider').value) }));
  });
  $('simResetBtn').onclick = safe(async () => {
    renderRobot(await api('simulation/reset', {}));
    message('Simulation reset to default normal state.');
  });

  refreshRobot();
  const robotPoll = setInterval(refreshRobot, 750);
  window.addEventListener('pagehide', () => {
    clearInterval(robotPoll);
    if (speedThrottleTimer) clearTimeout(speedThrottleTimer);
  }, { once: true });
}
