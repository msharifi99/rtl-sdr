import { AudioOut } from './audio.js';
import { Radio } from './radio.js';
import { Sky } from './sky.js';
import { Atc } from './atc.js';
import { Satellites } from './sat.js';

const $ = (s) => document.querySelector(s);
let ws = null, retry = 0, retryTimer = 0, localSwitchAt = -1e9, dismissedError = localStorage.getItem('aether.dismissedError');

const send = (obj) => { if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj)); };
const audio = new AudioOut();
const radio = new Radio({ send, audio });
const sky = new Sky({ send });
const atc = new Atc({ send, audio, radio });
const sat = new Satellites({ send, locate: () => sky.locate() });
audio.onPcm = (i16) => atc.onPcm(i16);
let mode = 'radio', server = { mode: null, scan: false };

// ------------------------------------------------------------ connection
function connect() {
  clearTimeout(retryTimer);
  setConn('connecting', 'Connecting');
  ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    retry = 0; setConn('live', 'Live');
    if (sky.location) send({ cmd: 'location', ...sky.location });
    if (audio.running) send({ cmd: 'audio', enabled: true });
    if (mode === 'atc') { localSwitchAt = performance.now(); if (server.mode !== 'radio') send({ cmd: 'mode', mode: 'radio' }); atc.sendScan(); }
  };
  ws.onmessage = (e) => {
    if (typeof e.data !== 'string') {
      const buf = e.data, tag = new Uint8Array(buf, 0, 1)[0];
      if (tag === 1) radio.onSpectrum(new Uint8Array(buf, 4, Math.min(2048, buf.byteLength - 4)));
      else if (tag === 2) audio.push(new Int16Array(buf, 4, (buf.byteLength - 4) >> 1));
      return;
    }
    let m; try { m = JSON.parse(e.data); } catch { return; }
    if (m.type === 'status') applyStatus(m);
    else if (m.type === 'signal') radio.onSignal(m);
    else if (m.type === 'rds') radio.onRds(m);
    else if (m.type === 'aircraft') sky.onAircraft(m);
    else if (m.type === 'sat') sat.onSat(m);
    else if (m.type === 'channels') atc.onChannels(m);
    else if (m.type === 'transcript') atc.onTranscript(m);
  };
  ws.onclose = () => {
    const delay = Math.min(10000, 600 * 2 ** retry++);
    const until = Date.now() + delay;
    const tickDown = () => {
      const s = Math.ceil((until - Date.now()) / 1000);
      if (s > 0) { setConn('offline', `Offline · retry in ${s}s`); retryTimer = setTimeout(tickDown, 250); }
      else connect();
    };
    tickDown();
  };
  ws.onerror = () => ws.close();
}
function setConn(state, text) { $('#conn').dataset.state = state; $('#conn-text').textContent = text; }

// ------------------------------------------------------------ status
function applyStatus(s) {
  $('#device').textContent = s.device || '—';
  $('#sim-badge').hidden = !s.demo;
  server = { mode: s.mode ?? server.mode, scan: typeof s.scan === 'boolean' ? s.scan : server.scan };
  // follow the server (other tabs, a tune that ended the scan) unless we just switched locally
  const view = s.mode === 'sky' || s.mode === 'sat' ? s.mode : typeof s.scan === 'boolean' ? (s.scan ? 'atc' : 'radio') : mode === 'atc' ? 'atc' : 'radio';
  if (s.mode && view !== mode && performance.now() - localSwitchAt > 1500) setMode(view, false);
  radio.applyStatus(s);
  atc.applyStatus(s);
  sat.applyStatus(s);
  showError(s.error, s.demo);
}

function showError(msg, demo) {
  const callout = $('#callout');
  $('#err-chip').hidden = !msg;
  if (!msg) { callout.hidden = true; return; }
  const driver = /zadig|winusb|libusb|driver|access denied|LIBUSB_ERROR/i.test(msg);
  $('#callout-title').textContent = driver ? 'Your RTL-SDR needs a driver' : 'The radio reported a problem';
  $('#callout-msg').textContent = msg;
  $('#callout-steps').hidden = !driver;
  $('#callout-foot').hidden = !demo;
  if (msg !== dismissedError) callout.hidden = false;
}
$('#callout-close').onclick = () => { dismissedError = $('#callout-msg').textContent; localStorage.setItem('aether.dismissedError', dismissedError); $('#callout').hidden = true; $('#err-chip').focus(); };
$('#err-chip').onclick = () => { $('#callout').hidden = !$('#callout').hidden; };

// ------------------------------------------------------------ modes
// views: radio / sky / sat map 1:1 to server modes; atc = radio mode + scan
const VIEWS = ['radio', 'sky', 'atc', 'sat'];
function setMode(m, tell = true) {
  if (!VIEWS.includes(m)) return;
  if (tell && mode === 'sat' && m !== 'sat' && sat.recording && !confirm('Leaving stops the recording of this pass. Leave anyway?')) return;
  const prev = mode;
  mode = m;
  if (tell) {
    localSwitchAt = performance.now();
    if (m === 'sky' || m === 'sat') send({ cmd: 'mode', mode: m });
    else {
      if (server.mode !== 'radio') send({ cmd: 'mode', mode: 'radio' });
      if (m === 'atc') atc.sendScan();
      else if (prev === 'atc' || server.scan) send({ cmd: 'scan', enabled: false });
    }
  }
  document.body.dataset.mode = m;
  document.querySelectorAll('.modes button').forEach((b) => b.setAttribute('aria-selected', b.dataset.mode === m));
  $('#view-radio').hidden = m !== 'radio';
  $('#view-sky').hidden = m !== 'sky';
  $('#view-atc').hidden = m !== 'atc';
  $('#view-sat').hidden = m !== 'sat';
  radio[m === 'radio' ? 'show' : 'hide']();
  sky[m === 'sky' ? 'show' : 'hide']();
  atc[m === 'atc' ? 'show' : 'hide']();
}
document.querySelectorAll('.modes button').forEach((b) => (b.onclick = () => setMode(b.dataset.mode)));
document.querySelector('.modes').addEventListener('keydown', (e) => {
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') { e.preventDefault(); e.stopPropagation(); setMode(VIEWS[(VIEWS.indexOf(mode) + (e.key === 'ArrowLeft' ? 3 : 1)) % 4]); $(`#tab-${mode}`).focus(); }
});

// ------------------------------------------------------------ keyboard
const help = $('#help');
$('#help-btn').onclick = () => help.showModal();
document.addEventListener('keydown', (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const t = e.target;
  if (t.matches?.('input:not([type=range]):not([type=checkbox]), textarea, select') || help.open) return;
  const onRange = t.matches?.('input[type=range]');
  const k = e.key;
  if (k === '?') { help.showModal(); return; }
  if (k === '1') return setMode('radio');
  if (k === '2') return setMode('sky');
  if (k === '3') return setMode('atc');
  if (k === '4') return setMode('sat');
  if (k === 'Escape') { if (mode === 'sky') sky.select(null); $('#callout').hidden = true; return; }
  if (mode === 'radio') {
    if (k === ' ' && !t.matches?.('button')) { e.preventDefault(); radio.toggleMute(); }
    else if (onRange) return;
    else if (k === 'ArrowLeft' || k === 'ArrowRight') { e.preventDefault(); const d = k === 'ArrowLeft' ? -1 : 1; e.shiftKey ? radio.shiftCenter(d) : radio.tuneStep(d); }
    else if (k === 'ArrowUp' || k === 'ArrowDown') { e.preventDefault(); radio.nudgeVolume(k === 'ArrowUp' ? 5 : -5); }
    else if (k === 'f' || k === 'F') { e.preventDefault(); radio.editFreq(); }
    else if (k === '[' || k === ']') radio.seek(k === ']' ? 1 : -1);
    else if (k === 'd' || k === 'D') radio.cycleDemod();
    else if (k === 'c' || k === 'C') radio.cyclePalette();
  } else if (mode === 'atc') {
    if (k === ' ' && !t.matches?.('button')) { e.preventDefault(); radio.toggleMute(); }
    else if (k === 'r' || k === 'R') atc.replayLast();
    else if (!onRange && (k === 'ArrowUp' || k === 'ArrowDown')) { e.preventDefault(); radio.nudgeVolume(k === 'ArrowUp' ? 5 : -5); }
  } else if (k === 'l' || k === 'L') sky.locate(); // sky and sat
});
$('#ac-list').addEventListener('click', (e) => { const r = e.target.closest('.ac-row'); if (r) sky.select(r.dataset.icao, true); });

window.aether = { radio, sky, audio, atc, sat }; // console handle for debugging
setMode("radio", false);
connect();
