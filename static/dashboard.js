const byId = (id) => document.getElementById(id);
const icom = document.body.dataset.icom === 'yes';
const hertzPerMHz = 1_000_000;
const mhzFormat = new Intl.NumberFormat('en-US', {minimumFractionDigits: 3, maximumFractionDigits: 6});
let rfDraft = false;
let squelchDraft = false;
let modProfile = null;
let modDraft = null;
let receiverAudio = null;
let pttHold = null;
let spectrumSession = null;
const statusFields = {
  filter: 'MAIN filter', sub_frequency: 'SUB frequency', sub_mode: 'SUB mode', sub_filter: 'SUB filter',
  split: 'Split', data: 'Data mode', rf_power: 'RF power setting', rf_gain: 'RF gain', af_gain: 'AF gain',
  squelch: 'Squelch', step: 'Tuning step', preamp: 'Preamp', attenuator: 'Attenuator', vox: 'VOX',
  rit: 'RIT', rit_offset: 'RIT offset', data_off_input: 'MOD Input (Data Off)', data_input: 'MOD Input (Data)',
};
const icomSteps = {0: '1 / 10 Hz', 1: '100 Hz', 2: '500 Hz', 3: '1 kHz', 4: '5 kHz', 5: '6.25 kHz',
  6: '10 kHz', 7: '12.5 kHz', 8: '20 kHz', 9: '25 kHz', 0x10: '50 kHz', 0x11: '100 kHz'};
let previousDetails = '';

function formatRadioField(key, value) {
  if (value == null) return '—';
  if (typeof value === 'boolean') return value ? 'On' : 'Off';
  if (key === 'sub_frequency') return `${mhzFormat.format(value / hertzPerMHz)} MHz`;
  if (key === 'step') return icomSteps[value] ?? '—';
  if (key === 'rit_offset') return `${value} Hz`;
  if (['af_gain', 'rf_gain', 'rf_power', 'squelch'].includes(key)) return `${Math.round(value * 100 / 255)}%`;
  if (key.endsWith('_input')) return ['MIC', 'ACC', 'MIC + ACC', 'USB', 'MIC + USB', 'LAN'][value] ?? String(value);
  return String(value);
}

function formatSignal(raw) {
  // IC-9700 CI-V landmarks are S0=0, S9=120, S9+60 dB=241.
  if (raw <= 120) return `S${Math.round(raw * 9 / 120)}`;
  if (raw > 241) return '>S9+60 dB';
  const db = Math.round((raw - 120) * 60 / 121);
  return db ? `S9+${db} dB` : 'S9';
}

function renderIcomMeters() {
  const values = online ? station?.icom_meters : null;
  byId('icom-meter-state').textContent = values?.tx === true ? 'TX' : values?.tx === false ? 'RX' : 'No data';
  const meters = {signal: values?.signal, temperature: online ? station?.pi_temperature : null,
    power: values?.power_watts, swr: values?.swr, voltage: values?.voltage, current: values?.current};
  const units = {temperature: ' °C', power: ' W', swr: ':1', voltage: ' V', current: ' A'};
  for (const [key, value] of Object.entries(meters)) {
    const meter = byId(`meter-${key}`);
    if (key === 'power') meter.max = values?.power_max_watts ?? 100;
    const text = value == null ? '—' : key === 'signal' ? formatSignal(value) :
      `${key === 'swr' && values.swr_over ? '>' : ''}${key === 'temperature' ? value.toFixed(1) : value}${units[key]}`;
    meter.value = value ?? meter.min;
    meter.setAttribute('aria-valuetext', value == null ? 'No data' : text);
    byId(`meter-${key}-value`).textContent = text;
  }
  byId('icom-extra-meters').textContent = Object.entries({alc: 'ALC', comp: 'COMP'})
    .filter(([key]) => values?.[key] != null).map(([key, name]) => `${name} ${values[key]}/255`).join(' · ');
  const details = station?.icom_reading?.details;
  const current = JSON.stringify(details) || '';
  if (current !== previousDetails) {
    previousDetails = current;
    byId('icom-details').replaceChildren(...Object.entries(statusFields).map(([key, label]) => {
      const row = document.createElement('div');
      const term = document.createElement('dt');
      const description = document.createElement('dd');
      term.textContent = label;
      description.textContent = formatRadioField(key, details?.[key]);
      row.append(term, description);
      return row;
    }));
  }
}

function renderModInput(locked, reading) {
  const current = reading?.details;
  const active = current?.data === true ? 'data' : current?.data === false ? 'off' : null;
  const profile = modProfile ?? active ?? 'off';
  const observed = current?.[profile === 'off' ? 'data_off_input' : 'data_input'];
  const select = byId('icom-mod-source');
  select.value = modDraft ?? observed ?? '';
  select.disabled = locked || !reading?.frequency || station?.icom_meters?.tx === true;
  byId('icom-mod-apply').disabled = select.disabled || modDraft == null || Number(modDraft) === observed;
  byId('icom-mod-off').setAttribute('aria-pressed', String(profile === 'off'));
  byId('icom-mod-data').setAttribute('aria-pressed', String(profile === 'data'));
  const actual = observed == null ? '—' : formatRadioField('mod_input', observed);
  const profileName = profile === 'off' ? 'DATA OFF' : 'DATA';
  byId('icom-mod-current').textContent = `${profileName} · Set to ${actual}${active === profile ? ' · Active' : ''}`;
}

function renderSstvReceiver(radioAvailable) {
  const rx = station?.sstv_rx;
  const enabled = rx?.enabled === true;
  const toggle = byId('sstv-rx-toggle');
  toggle.disabled = !online || pending || (!enabled && !radioAvailable);
  toggle.textContent = enabled ? 'Stop receiving' : 'Start receiving';
  toggle.setAttribute('aria-pressed', String(enabled));
  byId('sstv-rx-indicator').hidden = !enabled;

  const status = byId('sstv-rx-status');
  const message = !enabled ? 'Receiver is off.' : station?.icom_meters?.tx === true ? 'Paused during transmission.' :
    rx.mode && rx.audio ? `Receiving ${rx.mode} · ${rx.progress}%` :
    rx.audio ? 'Waiting for an SSTV signal…' : 'Waiting for IC-9700 RX audio…';
  if (status.textContent !== message) status.textContent = message;
  byId('sstv-rx-storage-error').hidden = !rx?.storage_error;
  const progress = byId('sstv-rx-progress');
  progress.hidden = !enabled || !rx?.mode || !rx?.audio;
  progress.value = rx?.progress ?? 0;
  const live = enabled ? rx?.preview : null;
  const image = live || rx?.image;
  byId('sstv-rx-image').hidden = !image;
  const download = byId('sstv-rx-download');
  download.hidden = !image || Boolean(live);
  if (image) {
    const url = live ? `/api/sstv-preview/${image.id}?v=${image.revision}` : `/api/sstv-received/${image.id}`;
    const preview = byId('sstv-rx-preview');
    if (preview.getAttribute('src') !== url) {
      preview.setAttribute('src', url);
      if (!live) {
        download.href = url;
        download.download = image.filename ?? '';
      }
      const time = live ? 'Live' : bangkokTime.format(new Date(image.received_at));
      const saved = !live && image.filename ? ' · Saved on Pi' : '';
      byId('sstv-rx-caption').textContent = `${image.mode} · ${image.width} × ${image.height} · ${time}${saved}`;
    }
  } else {
    byId('sstv-rx-preview').removeAttribute('src');
  }
}
const token = document.querySelector('meta[name="sstv-token"]').content;
const preview = byId('preview');
const previewSize = byId('preview-size');
const mode = byId('mode');
const level = byId('level');
const cameraChannel = byId('camera-channel');
const pttPort = byId('ptt-port');
const scheduleKind = byId('schedule-kind');
const scheduleMinutes = byId('schedule-minutes');
const scheduleTimes = byId('schedule-times');
const phases = {
  idle: 'Ready', capture: 'Capture', encode: 'Encoding', keying: 'Keying PTT',
  play: 'Transmitting', ptt: 'PTT', stopping: 'Stopping', done: 'Done', error: 'Error',
};
const bangkokTime = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Bangkok', dateStyle: 'short', timeStyle: 'medium',
});

let station = null;
let pending = false;
let version = 0;
let commandError = '';
let online = false;
let loaded = false;
let portOptions = '';
let portDraft = null;
let scheduleLoaded = false;

function renderStationSettings(locked) {
  const channel = station?.camera_channel;
  const configurable = station?.operator_configurable;
  byId('camera-selection').hidden = !channel;
  cameraChannel.disabled = locked || !configurable;
  if (channel && !pending) cameraChannel.value = String(channel);

  const port = station?.ptt_port || '';
  const ports = station?.usb_serial_ports || [];
  byId('com-settings').hidden = icom;
  byId('ptt-settings-form').hidden = !configurable;
  byId('current-ptt-port').textContent = port || '—';
  byId('ptt-port-note').hidden = Boolean(ports.length);
  const optionsKey = JSON.stringify([port, ports]);
  if (optionsKey !== portOptions) {
    portOptions = optionsKey;
    pttPort.replaceChildren(new Option('Disable PTT', ''));
    for (const {path, label} of ports) pttPort.add(new Option(label, path));
    const available = new Set(ports.map(({path}) => path));
    if (port && !available.has(port)) {
      const missing = new Option(`${port} · Device not found`, port);
      missing.disabled = true;
      pttPort.add(missing);
    }
    if (portDraft && !available.has(portDraft)) portDraft = null;
  }
  pttPort.value = portDraft ?? port;
  pttPort.disabled = locked || !configurable;
  byId('save-ptt-port').disabled = pttPort.disabled || pttPort.value === port;
}

function canSendSstvOverLan(reading) {
  return Boolean(reading?.frequency && [...byId('icom-mode').options].some(option =>
    option.value === reading.mode && option.hasAttribute('data-sstv-tx')));
}

function renderSchedule(locked) {
  const plan = icom ? station?.icom_send_schedule : station?.send_schedule;
  const lastResult = icom ? station?.icom_schedule_result : station?.schedule_result;
  const configurable = station?.schedule_configurable;
  byId('send-schedule-settings').hidden = !configurable;
  if (configurable && !scheduleLoaded) {
    if (plan) {
      scheduleKind.value = plan.kind;
      if (plan.kind === 'daily') scheduleTimes.value = plan.times.join(', ');
      else scheduleMinutes.value = plan.minutes;
    }
    scheduleLoaded = true;
  }
  const daily = scheduleKind.value === 'daily';
  byId('schedule-interval-fields').hidden = daily;
  byId('schedule-daily-fields').hidden = !daily;
  scheduleKind.disabled = locked;
  scheduleMinutes.disabled = locked || daily;
  scheduleTimes.disabled = locked || !daily;
  const channel = station?.camera_channel;
  const reading = station?.icom_reading;
  const validRadioMode = icom && canSendSstvOverLan(reading);
  const radioTarget = icom ? (validRadioMode ? ` · ${mhzFormat.format(reading.frequency / hertzPerMHz)} MHz ${reading.mode}` :
    ' · Select Read status in USB, LSB or FM') : '';
  byId('schedule-selection').textContent = `Capture a fresh image from ${channel ? `Camera ${channel}` : 'IP camera'} · ${mode.selectedOptions[0].text} · ${level.value}%${radioTarget}`;
  const save = byId('save-schedule');
  const available = icom ? station?.icom_configured && !station?.icom_disconnected && validRadioMode : !station?.tx_waiting;
  save.disabled = locked || !configurable || !station?.camera_ready || !available;
  save.textContent = plan ? 'Save schedule' : 'Start schedule';
  const cancel = byId('cancel-schedule');
  cancel.hidden = !plan;
  cancel.disabled = !online || pending || !plan;

  const next = byId('schedule-next');
  next.hidden = !plan;
  if (plan) {
    const nextAt = bangkokTime.format(new Date(plan.next_at));
    const cadence = plan.kind === 'daily' ? `Daily at ${plan.times.join(', ')}` : `Every ${plan.minutes} min`;
    const camera = plan.camera_channel ? `Camera ${plan.camera_channel}` : 'IP camera';
    const label = [...mode.options].find(option => option.value === plan.mode)?.text || plan.mode;
    const target = icom ? ` · ${mhzFormat.format(plan.radio.frequency / hertzPerMHz)} MHz ${plan.radio.mode}` : '';
    next.textContent = `Next run ${nextAt} (${cadence}) · ${camera} · ${label} · ${plan.level}%${target}`;
  }
  const result = byId('schedule-result');
  result.hidden = !lastResult;
  result.textContent = lastResult || '';
}

function render() {
  const connected = byId('connection');
  connected.dataset.state = online ? 'online' : 'offline';
  connected.lastChild.textContent = online ? ' Connected' : ' Offline';

  const option = mode.selectedOptions[0];
  byId('mode-info').textContent = `${option.dataset.size} px · About ${option.dataset.duration} s`;
  byId('level-value').value = `${level.value}%`;
  const frame = station?.frame;
  const imageMode = previewSize.value === 'full' ? 'full' : mode.value;
  const source = frame ? `/api/frame/${frame.id}/${imageMode}` : null;
  if (source !== preview.getAttribute('src')) {
    loaded = false;
    if (source) preview.setAttribute('src', source);
    else preview.removeAttribute('src');
  }
  preview.hidden = !loaded;
  byId('viewport').dataset.loaded = String(loaded);
  byId('placeholder').hidden = loaded;
  const capturing = station?.phase === 'capture';
  byId('preview-placeholder-title').textContent = capturing ? 'Capturing image' : 'No image captured';
  byId('preview-placeholder-hint').hidden = capturing;
  byId('frame-tag').textContent = loaded ? 'Latest image' : capturing ? 'Capturing' : frame ? 'Loading image' : 'Ready to capture';
  const captureTime = byId('capture-time');
  captureTime.textContent = frame ? bangkokTime.format(new Date(frame.captured_at)) : '—';
  if (frame) captureTime.dateTime = frame.captured_at;
  else captureTime.removeAttribute('datetime');
  const openFull = byId('open-full-frame');
  openFull.hidden = !frame;
  if (frame) openFull.href = `/api/frame/${frame.id}/full`;
  const dimensions = byId('preview-dimensions');
  dimensions.hidden = !loaded;
  if (loaded) dimensions.textContent = `${preview.naturalWidth} × ${preview.naturalHeight} px`;

  const phase = station?.phase;
  const phaseTag = byId('phase');
  phaseTag.textContent = online ? phases[phase] : 'Offline';
  phaseTag.dataset.kind = phase === 'error' || !online ? 'error' : station?.busy ? 'active' : '';
  byId('message').textContent = commandError || (online ? station.message : 'Reconnecting to Raspberry Pi');
  byId('tx-waiting').textContent = station?.tx_waiting || '';
  byId('tx-waiting').hidden = icom || !station?.tx_waiting;
  byId('progress-wrap').hidden = !station?.progress;
  if (station?.progress) {
    const {elapsed, duration} = station.progress;
    byId('progress').max = duration;
    byId('progress').value = elapsed;
    byId('progress-clock').textContent = `Playback ${Math.floor(elapsed)} / ${Math.ceil(duration)} s`;
  }

  const locked = !online || pending || station?.busy;
  renderStationSettings(locked);
  renderSchedule(locked);
  if (!icom) {
    byId('camera-settings').hidden = !station?.camera_configurable;
    byId('save-camera').disabled = locked;
  }
  const radioAvailable = station?.icom_configured && !station?.icom_disconnected;
  byId('spectrum-toggle').disabled = !spectrumSession && (!online || !radioAvailable);
  byId('capture').disabled = locked || !station?.camera_ready;
  byId('encode').disabled = locked || !loaded;
  const reading = station?.icom_reading;
  const icomReady = icom && canSendSstvOverLan(reading);
  if (icom) {
    byId('icom-send-note').textContent = reading?.mode && !icomReady ? 'Select USB, LSB or FM to send SSTV.' :
      'Set MOD Input to LAN and turn off Split before sending.';
    renderIcomMeters();
    renderModInput(locked, reading);
    renderSstvReceiver(radioAvailable);
    byId('icom-connect').disabled = locked || (!station?.icom_connectable && !station?.icom_configured);
    byId('icom-disconnect').disabled = locked || !radioAvailable;
    byId('icom-reconnect-note').hidden = !station?.icom_configured;
    byId('icom-read').disabled = byId('icom-wake').disabled = locked || !radioAvailable;
    byId('icom-tune').disabled = byId('icom-standby').disabled = locked || !reading?.frequency;
    byId('icom-reading').textContent = station?.icom_disconnected ? 'Disconnected. Select Connect to reconnect.' :
      reading?.frequency ? `${mhzFormat.format(reading.frequency / hertzPerMHz)} MHz · ${reading.mode}` :
      reading ? 'LAN connected. Waiting for a CI-V reply.' : 'Read radio status before sending SSTV.';
    const powerControl = byId('icom-rf-level');
    const observed = reading?.details?.rf_power;
    if (!rfDraft && observed != null) powerControl.value = Math.round(observed * 100 / 255);
    powerControl.disabled = locked || !reading?.frequency;
    byId('icom-rf-apply').disabled = powerControl.disabled || !rfDraft;
    byId('icom-rf-value').value = rfDraft || observed != null ? `${powerControl.value}%` : '—';
    const squelch = byId('icom-squelch');
    const observedSquelch = reading?.details?.squelch;
    if (!squelchDraft && observedSquelch != null) squelch.value = Math.round(observedSquelch * 100 / 255);
    squelch.disabled = locked || !reading?.frequency;
    byId('icom-squelch-apply').disabled = squelch.disabled || !squelchDraft;
    byId('icom-squelch-value').value = squelchDraft || observedSquelch != null ? `${squelch.value}%` : '—';
    const listen = byId('icom-listen');
    listen.disabled = !receiverAudio && (!online || !radioAvailable);
    listen.setAttribute('aria-pressed', String(Boolean(receiverAudio)));
    listen.textContent = receiverAudio ? 'Stop listening' : 'Listen';
    const ptt = byId('icom-ptt');
    ptt.disabled = !pttHold && (locked || !reading?.frequency);
    ptt.setAttribute('aria-pressed', String(Boolean(pttHold)));
    ptt.textContent = pttHold ? 'Release to stop transmitting' : 'Hold to transmit (PTT)';
  }
  byId('send').disabled = locked || !loaded || (icom ? !icomReady : Boolean(station?.tx_waiting));
  byId('stop').disabled = !online || pending || !station?.busy || phase === 'stopping';
  mode.disabled = level.disabled = locked;
  const download = byId('download');
  download.hidden = !online || !station?.wav;
  if (station?.wav) download.href = `/api/wav/${station.wav.id}`;
}

async function poll() {
  const current = version;
  try {
    const response = await fetch(icom ? '/api/status?icom=1' : '/api/status', {signal: AbortSignal.timeout(4000)});
    if (!response.ok) throw new Error();
    const result = await response.json();
    if (current === version && !pending) {
      online = true;
      station = result;
      render();
    }
  } catch {
    if (current === version && !pending) {
      online = false;
      render();
    }
  } finally {
    setTimeout(poll, 700);
  }
}

async function control(action, data = {frame: station?.frame?.id, mode: mode.value, level: Number(level.value)}) {
  if (pending) return;
  version += 1;
  pending = true;
  commandError = '';
  render();
  try {
    const response = await fetch(`/api/${action}`, {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-SSTV-Token': token},
      body: JSON.stringify(data),
      signal: AbortSignal.timeout(action === 'icom-connect' ? 65000 : action.startsWith('icom-') ? 28000 : 4000),
    });
    if (response.status === 403) {
      commandError = 'The Pi session changed. Reload this page.';
      return;
    }
    const result = await response.json();
    if (response.ok) {
      station = result;
      if (action.startsWith('icom-')) rfDraft = false;
      if (['icom-squelch', 'icom-connect', 'icom-disconnect'].includes(action)) squelchDraft = false;
      if (['icom-mod-input', 'icom-connect', 'icom-disconnect', 'icom-read', 'icom-tune'].includes(action)) modDraft = null;
      if (action === 'icom-connect' || action === 'icom-disconnect') modProfile = null;
      if (['icom-read', 'icom-tune', 'icom-connect', 'icom-disconnect', 'icom-wake', 'icom-standby'].includes(action)) {
        const frequency = result.icom_reading?.frequency;
        byId('icom-frequency').value = frequency == null ? '' : (frequency / hertzPerMHz).toFixed(6);
        byId('icom-mode').value = result.icom_reading?.mode ?? '';
      }
      if (action === 'camera-auth') byId('camera-settings').open = false;
      if (action === 'ptt-port') portDraft = null;
      return true;
    }
    else commandError = result.error || 'Command failed.';
  } catch {
    commandError = 'Command result unconfirmed. Refreshing station status.';
  } finally {
    version += 1;
    pending = false;
    render();
  }
}

preview.addEventListener('load', () => { loaded = true; render(); });
preview.addEventListener('error', () => {
  loaded = false;
  commandError = 'Preview could not load. Capture a new image.';
  render();
});
mode.addEventListener('change', render);
previewSize.addEventListener('change', render);
level.addEventListener('input', render);
for (const action of ['capture', 'send', 'encode', 'stop']) {
  byId(action).addEventListener('click', () => control(icom && action === 'send' ? 'send-icom' : action));
}
if (icom) {
  byId('sstv-rx-toggle').addEventListener('click', () => control('icom-receive', {enabled: !station?.sstv_rx?.enabled}));
  const workspace = byId('send-panel').parentElement;
  const mobileViews = ['sstv', 'radio'];
  for (const view of mobileViews) {
    byId(`mobile-${view}`).addEventListener('click', () => {
      workspace.dataset.mobileView = view;
      for (const item of mobileViews) byId(`mobile-${item}`).setAttribute('aria-pressed', String(item === view));
    });
  }
  for (const profile of ['off', 'data']) {
    byId(`icom-mod-${profile}`).addEventListener('click', () => {
      if (byId(`icom-mod-${profile}`).getAttribute('aria-pressed') !== 'true') modDraft = null;
      modProfile = profile;
      render();
    });
  }
  byId('icom-mod-source').addEventListener('change', event => {
    modDraft = event.target.value;
    render();
  });
  byId('icom-mod-form').addEventListener('submit', event => {
    event.preventDefault();
    if (byId('icom-mod-apply').disabled) return;
    const profile = byId('icom-mod-data').getAttribute('aria-pressed') === 'true' ? 'data' : 'off';
    control('icom-mod-input', {profile, source: Number(modDraft)});
  });
  async function pttRequest(action, hold) {
    const response = await fetch(`/api/icom-ptt-${action}`, {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-SSTV-Token': token},
      body: JSON.stringify({token: hold.token}),
      keepalive: action === 'release', signal: AbortSignal.timeout(action === 'release' ? 3000 : 1600),
    });
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || 'PTT request failed.');
  }

  function releasePtt(message = '') {
    const hold = pttHold;
    if (!hold) return;
    pttHold = null;
    clearTimeout(hold.timer);
    if (message) commandError = message;
    pttRequest('release', hold).catch(() => {});
    render();
  }

  async function renewPtt(hold) {
    if (pttHold !== hold) return;
    try {
      await pttRequest('keep', hold);
      if (pttHold === hold) hold.timer = setTimeout(() => renewPtt(hold), 500);
    } catch (error) {
      if (pttHold === hold) releasePtt(error.message);
    }
  }

  async function startPtt(source) {
    if (pttHold || byId('icom-ptt').disabled) return;
    const id = crypto.getRandomValues(new Uint8Array(16));
    const hold = {source, token: Array.from(id, byte => byte.toString(16).padStart(2, '0')).join('')};
    pttHold = hold;
    commandError = '';
    render();
    try {
      await pttRequest('start', hold);
      if (pttHold === hold) renewPtt(hold);
      else pttRequest('release', hold).catch(() => {});
    } catch (error) {
      if (pttHold === hold) releasePtt(error.message);
    }
  }

  const audioStatus = byId('icom-audio-status');
  const volume = byId('icom-volume');

  function stopListening(message = '') {
    const audio = receiverAudio;
    receiverAudio = null;
    if (audio) audio.context.close().catch(() => {});
    audioStatus.textContent = message;
    render();
  }

  function queueAudio(audio, pcm) {
    const context = audio.context;
    const samples = new DataView(pcm);
    const buffer = context.createBuffer(1, pcm.byteLength / 2, 48000);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < channel.length; i++) {
      channel[i] = samples.getInt16(i * 2, true) / 32768;
    }
    const now = context.currentTime;
    if (audio.next <= now || audio.next > now + .65) audio.next = now + .09;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(audio.gain);
    source.onended = () => source.disconnect();
    source.start(audio.next);
    audio.next += buffer.duration;
  }

  async function readAudio(audio) {
    try {
      const response = await fetch(`/api/icom-audio?after=${audio.sequence}`, {
        headers: {'X-SSTV-Token': token}, signal: AbortSignal.timeout(2500),
      });
      if (receiverAudio !== audio) return;
      if (response.status === 403 || response.status === 409) {
        stopListening(response.status === 403 ? 'Reload this page to listen.' : 'Select Connect to connect to the IC-9700.');
        return;
      }
      if (!response.ok) throw new Error();
      audio.sequence = Number(response.headers.get('X-Audio-Sequence'));
      if (response.status === 200) {
        const pcm = await response.arrayBuffer();
        if (receiverAudio !== audio) return;
        queueAudio(audio, pcm);
        audio.last = performance.now();
        audioStatus.textContent = 'Receiving radio audio';
      } else if (performance.now() - audio.last > 1000) {
        audioStatus.textContent = 'Waiting for radio audio';
      }
    } catch {
      if (receiverAudio === audio) audioStatus.textContent = 'Reconnecting radio audio';
    } finally {
      if (receiverAudio === audio) setTimeout(() => readAudio(audio), 160);
    }
  }

  byId('icom-listen').addEventListener('click', async () => {
    if (receiverAudio) {
      stopListening();
      return;
    }
    try {
      const context = new AudioContext();
      const gain = context.createGain();
      gain.gain.value = Number(volume.value) / 100;
      gain.connect(context.destination);
      const audio = {context, gain, next: 0, sequence: 0, last: -Infinity};
      receiverAudio = audio;
      audioStatus.textContent = 'Waiting for radio audio';
      render();
      await context.resume();
      if (receiverAudio === audio) readAudio(audio);
    } catch {
      stopListening('This browser could not start audio.');
    }
  });
  volume.addEventListener('input', () => {
    byId('icom-volume-value').value = `${volume.value}%`;
    if (receiverAudio) receiverAudio.gain.gain.value = Number(volume.value) / 100;
  });
  window.addEventListener('pagehide', () => { if (receiverAudio) stopListening(); });
  byId('icom-squelch').addEventListener('input', () => { squelchDraft = true; render(); });
  byId('icom-squelch-form').addEventListener('submit', event => {
    event.preventDefault();
    control('icom-squelch', {percent: Number(byId('icom-squelch').value)});
  });
  byId('icom-rf-level').addEventListener('input', () => { rfDraft = true; render(); });
  byId('icom-rf-form').addEventListener('submit', event => {
    event.preventDefault();
    control('icom-rf-level', {percent: Number(byId('icom-rf-level').value)});
  });
  byId('icom-ptt').addEventListener('pointerdown', event => {
    if (event.button === 0) { event.preventDefault(); startPtt(event.pointerId); }
  });
  for (const type of ['pointerup', 'pointercancel']) {
    window.addEventListener(type, event => { if (pttHold?.source === event.pointerId) releasePtt(); });
  }
  byId('icom-ptt').addEventListener('keydown', event => {
    if (event.key === ' ' || event.key === 'Enter') {
      event.preventDefault();
      if (!event.repeat) startPtt(event.code);
    }
  });
  window.addEventListener('keyup', event => { if (pttHold?.source === event.code) releasePtt(); });
  byId('icom-ptt').addEventListener('blur', () => releasePtt());
  window.addEventListener('blur', () => releasePtt());
  window.addEventListener('pagehide', () => releasePtt());
  document.addEventListener('visibilitychange', () => { if (document.hidden) releasePtt(); });

  byId('icom-connect-form').addEventListener('submit', event => {
    event.preventDefault();
    const host = byId('icom-host');
    const username = byId('icom-user');
    const password = byId('icom-password');
    const data = host.value.trim() || username.value || password.value
      ? {host: host.value.trim(), port: Number(byId('icom-port').value),
        username: username.value, password: password.value} : {};
    control('icom-connect', data).then(success => {
      if (success) host.value = username.value = '';
    });
    password.value = '';
  });
  byId('icom-disconnect').addEventListener('click', async () => {
    await control('icom-disconnect', {});
    if (station?.icom_disconnected) {
      if (receiverAudio) stopListening();
      if (spectrumSession) stopSpectrum();
    }
  });
  byId('icom-read').addEventListener('click', () => control('icom-read', {}));
  byId('icom-wake').addEventListener('click', () => control('icom-wake', {}));
  byId('icom-standby').addEventListener('click', () => control('icom-standby', {}));
  byId('icom-controls').addEventListener('submit', event => {
    event.preventDefault();
    const frequency = Math.round(byId('icom-frequency').valueAsNumber * hertzPerMHz);
    control('icom-tune', {frequency, mode: byId('icom-mode').value});
  });
}
byId('camera-auth')?.addEventListener('submit', (event) => {
  event.preventDefault();
  const password = byId('nvr-password');
  control('camera-auth', {username: byId('nvr-user').value, password: password.value});
  password.value = '';
});
cameraChannel.addEventListener('change', () => {
  control('camera-channel', {channel: Number(cameraChannel.value)});
});
pttPort.addEventListener('change', () => {
  portDraft = pttPort.value;
  render();
});
byId('ptt-settings-form').addEventListener('submit', (event) => {
  event.preventDefault();
  control('ptt-port', {port: pttPort.value});
});
scheduleKind.addEventListener('change', render);
byId('send-schedule-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const data = {kind: scheduleKind.value, minutes: Number(scheduleMinutes.value),
    times: scheduleTimes.value, mode: mode.value, level: Number(level.value)};
  if (icom) {
    data.frequency = station?.icom_reading?.frequency;
    data.radio_mode = station?.icom_reading?.mode;
  }
  control(icom ? 'icom-schedule' : 'schedule', data);
});
byId('cancel-schedule').addEventListener('click', () => control(icom ? 'icom-schedule-cancel' : 'schedule-cancel', {}));

const spectrum = byId('spectrum-plot');
const spectrumToggle = byId('spectrum-toggle');
let spectrumFrame = null;

function showSpectrum(frame, message) {
  const changed = frame !== spectrumFrame;
  spectrumFrame = frame;
  const status = byId('spectrum-status');
  if (status.textContent !== message) status.textContent = message;
  byId('spectrum-scale').hidden = !frame;
  if (frame) {
    byId('spectrum-low').textContent = `${mhzFormat.format(frame.start / hertzPerMHz)} MHz`;
    byId('spectrum-center').textContent = mhzFormat.format((frame.start + frame.end) / (2 * hertzPerMHz));
    byId('spectrum-high').textContent = `${mhzFormat.format(frame.end / hertzPerMHz)} MHz`;
  }
  if (changed) drawSpectrum();
}

function drawSpectrum() {
  const ratio = window.devicePixelRatio || 1;
  const width = Math.round(spectrum.clientWidth * ratio);
  const height = Math.round(spectrum.clientHeight * ratio);
  if (!width || !height) return;
  if (spectrum.width !== width) spectrum.width = width;
  if (spectrum.height !== height) spectrum.height = height;
  const context = spectrum.getContext('2d');
  if (!context) return;
  context.clearRect(0, 0, width, height);
  context.lineWidth = ratio;
  context.strokeStyle = '#25374a';
  context.beginPath();
  for (let i = 1; i < 8; i++) {
    const x = width * i / 8;
    context.moveTo(x, 0);
    context.lineTo(x, height);
  }
  for (let i = 1; i < 4; i++) {
    const y = height * i / 4;
    context.moveTo(0, y);
    context.lineTo(width, y);
  }
  context.stroke();
  if (!spectrumFrame) return;
  const {levels} = spectrumFrame;
  const y = value => height - (height - 3 * ratio) * Math.min(value, 160) / 160;
  context.beginPath();
  context.moveTo(0, y(levels[0]));
  for (let i = 1; i < levels.length; i++) {
    context.lineTo(width * i / (levels.length - 1), y(levels[i]));
  }
  context.strokeStyle = '#70dfd6';
  context.lineWidth = 1.5 * ratio;
  context.stroke();
}

function stopSpectrum(message = '') {
  spectrumSession = null;
  spectrum.hidden = true;
  spectrumToggle.setAttribute('aria-pressed', 'false');
  spectrumToggle.textContent = 'Show Spectrum';
  showSpectrum(null, message);
  render();
}

async function pollSpectrum(session) {
  let delay = 280;
  try {
    if (document.hidden) {
      showSpectrum(null, 'Spectrum paused');
      return;
    }
    const response = await fetch('/api/icom-spectrum', {
      headers: {'X-SSTV-Token': token}, signal: AbortSignal.timeout(2200),
    });
    if (session !== spectrumSession) return;
    if (response.status === 403 || response.status === 409) {
      stopSpectrum(response.status === 403 ? 'Reload this page.' : 'Select Connect to connect to the IC-9700.');
      return;
    }
    if (!response.ok) throw new Error('Spectrum request failed');
    const frame = response.status === 200 ? await response.json() : null;
    if (session !== spectrumSession) return;
    session.retryDelay = 280;
    if (frame?.out_of_range) showSpectrum(null, 'Frequency is outside the radio’s spectrum range.');
    else if (frame?.levels.length > 1 && frame.end > frame.start) {
      session.lastFrame = performance.now();
      showSpectrum(frame, `Live · ${frame.receiver === 1 ? 'SUB' : 'MAIN'}`);
    } else {
      const recent = performance.now() - session.lastFrame < 6000;
      showSpectrum(recent ? spectrumFrame : null, recent ? 'Waiting for new spectrum data' : 'Waiting for spectrum data');
    }
  } catch {
    if (session === spectrumSession) {
      delay = session.retryDelay = Math.min(session.retryDelay * 2, 2000);
      showSpectrum(performance.now() - session.lastFrame < 6000 ? spectrumFrame : null, 'Reconnecting spectrum');
    }
  } finally {
    if (session === spectrumSession) setTimeout(() => pollSpectrum(session), document.hidden ? 500 : delay);
  }
}

spectrumToggle.addEventListener('click', () => {
  if (spectrumSession) {
    stopSpectrum();
    return;
  }
  spectrumSession = {lastFrame: -Infinity, retryDelay: 280};
  spectrum.hidden = false;
  spectrumToggle.setAttribute('aria-pressed', 'true');
  spectrumToggle.textContent = 'Hide Spectrum';
  showSpectrum(null, 'Connecting spectrum');
  pollSpectrum(spectrumSession);
});
new ResizeObserver(drawSpectrum).observe(spectrum);
poll();
