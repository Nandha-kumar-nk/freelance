const $ = id => document.getElementById(id);
const page = document.body.dataset.page;
const csrf = document.querySelector('meta[name=csrf]').content;

function setBackendConnection(connected) {
  const indicator = $('backendConnection');
  if (!indicator) return;
  indicator.dataset.state = connected ? 'connected' : 'lost';
  $('backendConnectionText').textContent = connected ? 'Backend connected' : 'Connection Lost';
}

function message(text, error = false) {
  $('message').textContent = text;
  $('message').className = error ? 'error' : '';
}

async function api(path, body) {
  const options = body === undefined ? {} : { method: 'POST', headers: { 'X-CSRF-Token': csrf }, body };
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4000);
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
      image.alt = 'Captured unmatched face';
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
    try { await api('status'); }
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
  let audioContext = null;
  let audioReady = false;
  let statsLoaded = false;
  let cameraSourceType = 'webcam';
  let browserStream = null;
  let browserStarting = false;
  let browserSession = '';
  let browserBackendStarted = false;
  let browserPumpActive = false;
  let browserPumpTimer = null;
  let browserFrameErrors = 0;
  let browserErrorMessage = '';
  let activeWebcamId = '';
  const browserPreview = $('browserPreview');
  const webcamDevice = $('webcamDevice');
  const uploadCanvas = document.createElement('canvas');
  const uploadContext = uploadCanvas.getContext('2d', { alpha: false });
  let pollDelay = 1800;
  let dashboardPoll = null;
  let configuredSourceLabel = 'Laptop Webcam selected';

  function setFeedVisible(visible) {
    const feed = $('feed');
    if (visible && !streamFailed && !feed.getAttribute('src')) {
      feed.hidden = false;
      browserPreview.hidden = true;
      $('cameraPlaceholder').hidden = true;
      feed.src = '/video_feed';
    } else if (visible) {
      feed.hidden = true;
      if (browserStream && cameraSourceType === 'webcam') {
        browserPreview.hidden = false;
        $('cameraPlaceholder').hidden = true;
      } else {
        browserPreview.hidden = true;
        $('cameraPlaceholder').hidden = false;
      }
    } else if (!visible) {
      feed.removeAttribute('src');
      feed.hidden = true;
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
    if (detail.includes('unable to open/read') || detail.includes('capture failed')) {
      const diagnostic = String(error || '').replace(/^camera capture \[[^\]]+\]:\s*/i, '');
      return (sourceLabel || 'Camera') + ' capture failed: ' + diagnostic.slice(0, 320);
    }
    return 'Camera could not start. Check the selected source and try again.';
  }

  function showCameraStatus(status, error, sourceLabel, captureRate, inferenceRate, captureBackend) {
    const display = browserErrorMessage && cameraSourceType === 'webcam' && status === 'Disconnected'
      ? 'Connection Failed'
      : (streamFailed && status === 'Connected'
      ? 'Connection Failed'
      : (status === 'Disconnected' && !hasStarted ? 'Standby' : status));
    const state = $('cameraState');
    state.dataset.state = display;
    $('cameraStateText').textContent = display;
    $('start').disabled = !statsLoaded || browserStarting || browserBackendStarted || ['Connecting', 'Connected'].includes(status);
    $('stop').disabled = !(['Connecting', 'Connected'].includes(status) || browserStream || browserBackendStarted);
    $('placeholderTitle').textContent = display === 'Standby' ? 'Camera standby' : display;
    const userError = display === 'Connection Failed'
      ? (streamFailed ? 'The live stream ended. Stop and start the camera to reconnect.' : (browserErrorMessage || cameraErrorText(error, sourceLabel)))
      : (status === 'Connecting' && error
        ? 'Camera connection interrupted. Reconnecting…'
        : (status === 'Connected' && error ? cameraErrorText(error, sourceLabel) : ''));
    const descriptions = {
      'Standby': 'Start the camera when you are ready to monitor.',
      'Connecting': 'Connecting to the selected camera source…',
      'Connected': 'Live camera is connected and monitoring.',
      'Disconnected': 'Camera is stopped. Start it again when ready.',
      'Connection Failed': userError || (streamFailed
        ? 'The live stream ended. Stop and start the camera to reconnect.'
        : 'The camera could not be connected. Check the source and try again.')
    };
    $('placeholderText').textContent = descriptions[display] || 'Camera status is updating.';
    const activeSource = sourceLabel && sourceLabel !== 'No camera source' ? sourceLabel : configuredSourceLabel;
    const captureFps = Number.isFinite(captureRate) && captureRate ? captureRate.toFixed(1) : '—';
    const inferenceFps = Number.isFinite(inferenceRate) && inferenceRate ? inferenceRate.toFixed(1) : '—';
    const backendInfo = captureBackend && captureBackend !== 'Opening' ? captureBackend : '';
    $('cameraInfo').textContent = [activeSource, backendInfo, `${captureFps} capture FPS · ${inferenceFps} AI FPS`, userError].filter(Boolean).join(' · ');
    setFeedVisible(status === 'Connected');
    if (status === 'Connection Failed') streamFailed = false;
  }

  document.querySelectorAll('[data-view]').forEach(button => {
    button.onclick = safe(async () => {
      await api('view', { view: button.dataset.view });
      document.querySelectorAll('[data-view]').forEach(option => {
        const selected = option === button;
        option.classList.toggle('active', selected);
        option.setAttribute('aria-pressed', String(selected));
      });
    });
  });

  $('sound').onchange = () => {
    if ($('sound').checked) {
      audioContext = audioContext || new (window.AudioContext || window.webkitAudioContext)();
      audioContext.resume();
      audioReady = true;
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

  $('feed').onerror = () => {
    streamFailed = true;
    setFeedVisible(false);
    $('placeholderTitle').textContent = 'Connection Failed';
    $('placeholderText').textContent = 'The live stream ended. Stop and start the camera to reconnect.';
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
    if (cameraSourceType === 'webcam') return await startBrowserCamera();
    const result = await api('start', {});
    message(result.started ? 'Connecting to camera…' : 'Camera is already connecting or connected.');
  });

  $('stop').onclick = safe(async () => {
    if (cameraSourceType === 'webcam') await stopBrowserSession();
    else {
      await api('stop', {});
      setFeedVisible(false);
    }
    hasStarted = true;
    message('Camera stopped.');
  });

  async function pollDashboard() {
    if (pollBusy) return;
    if (document.hidden) {
      dashboardPoll = setTimeout(pollDashboard, 10000);
      return;
    }
    pollBusy = true;
    try {
      const status = await api('status');
      const events = await api('events');
      document.querySelectorAll('[data-view]').forEach(option => {
        const selected = option.dataset.view === status.view;
        option.classList.toggle('active', selected);
        option.setAttribute('aria-pressed', String(selected));
      });
      if (!statsLoaded) {
        const settings = await api('settings');
        cameraSourceType = settings.camera_source || 'webcam';
        configuredSourceLabel = settings.camera_source === 'esp32'
          ? (settings.esp32_url ? 'ESP32-CAM selected' : 'Add the ESP32-CAM streaming URL in Settings.')
          : 'Laptop Webcam selected (browser capture)';
        webcamDevice.hidden = cameraSourceType !== 'webcam';
        statsLoaded = true;
      }
      const registered = status.registered;
      const summary = [
        ['Registered people', registered],
        ['Authorized in view', status.authorized],
        ['Unregistered in view', status.unregistered],
        ['People detected', status.people],
        ['Open alerts', status.alerts],
        ['Camera FPS', status.fps ? status.fps.toFixed(1) : '—']
      ];
      const stats = $('stats');
      stats.replaceChildren();
      for (const [label, value] of summary) {
        const card = el('div', undefined, 'stat');
        card.append(el('small', label), el('strong', value));
        stats.append(card);
      }
      showCameraStatus(status.status, status.error, status.source_label, status.capture_fps, status.inference_fps, status.capture_backend);
      renderEvents(events.slice(0, 4), $('recent'));
      const newest = events[0]?.id || null;
      if (previousAlert !== null && newest && newest !== previousAlert) beep();
      previousAlert = newest;
      pollDelay = 1800;
    } catch (error) {
      setBackendConnection(false);
      $('start').disabled = true;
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
    try { await loadEvents(); }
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
  const settingIds = ['settings', 'sourceType', 'esp32Source', 'robotUrl', 'robotTestStatus', 'testRobot'];
  const missingSettings = settingIds.filter(id => !$(id));
  if (missingSettings.length) {
    message('Settings page is missing controls: ' + missingSettings.join(', ') + '. Reload the page to refresh its files.', true);
  } else {
  let lastAutoUrls = null;
  async function loadSettings() {
    const settings = await api('settings');
    $('sourceType').value = settings.camera_source || 'webcam';
    $('esp32Source').value = settings.esp32_url || '';
    $('robotUrl').value = settings.robot_url || '';
    lastAutoUrls = urlsForIp($('esp32Source').value);
    updateSourceFields();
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
    await api('settings', {
      camera_source: $('sourceType').value,
      webcam_index: '0',
      esp32_url: $('esp32Source').value.trim(),
      robot_url: $('robotUrl').value.trim()
    });
    $('robotTestStatus').textContent = 'Settings saved.';
    message('Settings saved.');
  });
  $('testRobot').onclick = async () => {
    $('robotTestStatus').textContent = 'Reading controller telemetry only. No movement command will be sent.';
    try {
      const result = await api('robot/test', {});
    $('robotTestStatus').textContent = result.reachable ? 'Controller reachable. Telemetry received; no movement command was sent. Use Connect Hardware to enable controls.' : (result.error || 'Controller API is unavailable.');
    } catch (error) {
      $('robotTestStatus').textContent = error.message;
    }
  };
  loadSettings().catch(error => message(error.message, true));
  }
}

if (page === 'robot') {
  function renderRobot(status) {
    const connected = status.connected === true;
    const telemetry = status.telemetry;
    $('robotStatus').classList.toggle('connected', connected);
    $('robotStatus').lastChild.textContent = connected ? 'Robot Connected' : 'Robot Disconnected';
    $('robotMode').textContent = status.mode === 'autonomous' ? 'Autonomous' : 'Manual';
    $('robotMovement').textContent = connected ? (status.movement || 'Stopped') : 'Stopped';
    $('robotConfig').textContent = status.configured ? 'URL configured' : 'Not configured';
    $('robotNote').textContent = connected
      ? (status.safety_ready ? 'Controller telemetry is current. Movement is still subject to onboard obstacle and lease safety.' : 'Controller is reachable, but the onboard camera/emergency safety check blocks movement.')
      : (status.error || 'Movement controls are disabled until current ESP32 telemetry is received.');
    document.querySelectorAll('.mode-option').forEach(button => {
      const selected = button.dataset.command === status.mode;
      button.classList.toggle('active', selected);
      button.setAttribute('aria-pressed', String(selected));
      button.disabled = button.dataset.command === 'autonomous' ? !status.autonomous_available : !connected;
    });
    document.querySelectorAll('.direction').forEach(button => {
      const isStop = button.dataset.command === 'stop';
      const isAuto = button.dataset.command === 'autonomous';
      button.disabled = isStop ? !status.reachable : (isAuto ? !status.autonomous_available : (!status.manual_available || status.mode !== 'manual'));
    });
    $('emergencyStop').disabled = !status.reachable;
    $('resetEmergency').disabled = !status.reachable || !telemetry || telemetry.emergency !== true;
    $('telemetryAge').textContent = connected ? 'Live · refreshed now' : 'Telemetry unavailable or stale';
    const facts = telemetry ? [
      ['Network', telemetry.network_ready ? 'Ready' : 'Not ready'],
      ['Camera', telemetry.camera_ready ? 'Ready' : (telemetry.camera_error || 'Not ready')],
      ['Video stream', telemetry.video_recent ? 'Recent frames' : 'No recent frame'],
      ['Stream server', telemetry.stream_server ? 'Running' : 'Stopped'],
      ['Camera PID', telemetry.camera_pid ?? '—'],
      ['PSRAM', telemetry.psram_found ? 'Detected' : 'Not detected'],
      ['Stream URL', telemetry.stream_url || 'Unavailable'],
      ['Distance', telemetry.distance_cm == null ? 'No valid sonar echo' : `${Number(telemetry.distance_cm).toFixed(1)} cm`],
      ['Automatic mode', telemetry.auto_available ? 'Available' : 'Unavailable'],
      ['Emergency stop', telemetry.emergency ? 'ACTIVE' : 'Clear'],
      ['Firmware status', telemetry.status || 'Unknown'],
      ['Temperature status', telemetry.temperature_status || 'Unavailable'],
      ['Temperature value', telemetry.temperature_c == null ? 'Not measured by this firmware' : `${telemetry.temperature_c} °C`],
      ['LCD', telemetry.lcd_ready ? 'Ready' : 'Unavailable / retrying'],
      ['LCD errors / recoveries', `${telemetry.lcd_errors ?? '—'} / ${telemetry.lcd_recoveries ?? '—'}`],
      ['Last command', telemetry.last_command || '—'],
      ['Frames sent', telemetry.frames_sent ?? '—'],
      ['Video format', telemetry.camera_format || 'Unavailable'],
      ['Stream errors / drops', telemetry.stream_disconnects_or_errors ?? '—'],
      ['Sonar misses', telemetry.sonar_misses ?? '—'],
      ['Last valid sonar echo', telemetry.last_valid_echo_age_ms == null ? 'Unavailable' : `${telemetry.last_valid_echo_age_ms} ms ago`],
      ['Automatic right turns', telemetry.auto_right_turns ?? '—'],
      ['Control revision', telemetry.control_revision ?? '—'],
      ['Ultrasonic sensor', telemetry.sonar_enabled ? 'Enabled' : 'Disabled'],
      ['I/O expander', telemetry.expander_enabled ? (telemetry.expander_ok ? 'Ready' : 'Error') : 'Not installed'],
      ['Temperature sensor', telemetry.temperature_enabled ? 'Enabled' : 'Disabled'],
      ['LCD address', telemetry.lcd_address ? `0x${Number(telemetry.lcd_address).toString(16)}` : 'Not found'],
      ['Metal sensing', telemetry.metal_enabled ? (telemetry.metal_status || 'Unavailable') : 'Not monitored by this firmware'],
      ['Buzzer monitoring', telemetry.buzzer_enabled ? (telemetry.buzzer_on == null ? 'Unavailable' : telemetry.buzzer_on ? 'On' : 'Off') : 'Not monitored by this firmware']
    ] : [];
    const grid = $('telemetryGrid');
    grid.replaceChildren();
    if (!facts.length) grid.append(el('p', status.error || 'Connect the ESP32 in Settings to view live telemetry.'));
    for (const [label, value] of facts) {
      const tile = el('div'); tile.className = 'telemetry-tile';
      tile.append(el('small', label), el('strong', String(value)));
      grid.append(tile);
    }
  }

  let robotBusy = false;
  const refreshRobot = async () => {
    if (robotBusy || document.hidden) return;
    robotBusy = true;
    try { renderRobot(await api('robot')); }
    catch (error) { $('robotNote').textContent = error.message; }
    finally { robotBusy = false; }
  };
  document.querySelectorAll('[data-command]').forEach(button => {
    button.onclick = safe(async () => {
      renderRobot(await api('robot', { command: button.dataset.command }));
    });
  });
  $('emergencyStop').onclick = safe(async () => renderRobot(await api('robot', { command: 'estop' })));
  $('resetEmergency').onclick = safe(async () => renderRobot(await api('robot', { command: 'reset' })));
  refreshRobot();
  const robotPoll = setInterval(refreshRobot, 1000);
  window.addEventListener('pagehide', () => clearInterval(robotPoll), { once: true });
}
