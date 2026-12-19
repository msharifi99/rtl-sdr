import { Waterfall, PALETTES, PALETTE_NAMES } from './waterfall.js';

const $ = (s) => document.querySelector(s);
const BINS = 2048;
const STEP = { wfm: 100e3, nfm: 12.5e3, am: 25e3 };       // wheel / arrow step
const SNAP = { wfm: 100e3, nfm: 6.25e3, am: 25e3 };       // click-to-tune grid (6.25k fits PMR446 channels)
const BW = { wfm: 200e3, nfm: 12.5e3, am: 10e3 };
const DEMODS = ['wfm', 'nfm', 'am'];

// European presets: [name, range label, lo, hi, center, tuned, demod]
const PRESETS = [
  ['FM Broadcast', '87.5–108', 87.5e6, 108e6, 100.0e6, 100.7e6, 'wfm'],
  ['Airband', '118–137', 118e6, 137e6, 132.6e6, 132.975e6, 'am'],      // EHAM ATIS
  ['PMR446', '446.0–446.2', 446.0e6, 446.2e6, 445.8e6, 446.00625e6, 'nfm'],
  ['Marine VHF', '156–162', 156e6, 162e6, 157.2e6, 156.8e6, 'nfm'],    // ch 16
  ['2 m ham', '144–146', 144e6, 146e6, 145.2e6, 145.5e6, 'nfm'],       // FM calling
  ['70 cm ham', '430–440', 430e6, 440e6, 433.0e6, 433.5e6, 'nfm'],
  ['ISM 433', '433.92', 433.05e6, 434.79e6, 433.6e6, 433.92e6, 'nfm'],
];

const throttle = (fn, ms) => {
  let last = 0, timer = 0, args;
  return (...a) => {
    args = a; const now = performance.now();
    clearTimeout(timer);
    if (now - last >= ms) { last = now; fn(...args); }
    else timer = setTimeout(() => { last = performance.now(); fn(...args); }, ms - (now - last));
  };
};
export const setFill = (el) => el.style.setProperty('--p', ((el.value - el.min) / (el.max - el.min || 1)) * 100 + '%');

export class Radio {
  constructor({ send, audio }) {
    this.send = send; this.audio = audio;
    this.view = { center: 100e6, rate: 2.4e6, tuned: 100.3e6, demod: 'wfm' };
    this.status = null; this.dragging = null; this.visible = true;
    this.smooth = new Float32Array(BINS).fill(-120);
    this.peak = new Float32Array(BINS).fill(-120);
    this.range = [-100, -20]; this.autoRange = localStorage.getItem('aether.rangeAuto') !== '0';
    this.haveData = false; this.dirty = false;
    this.autoSeek = !localStorage.getItem('aether.tuned') ? 0 : -1; // frames seen; -1 = disarmed (user has tuned before)
    this.pendingSeek = null;
    this.palette = localStorage.getItem('aether.palette') || 'aether';
    if (!PALETTES[this.palette]) this.palette = 'aether';

    this.spec = $('#spectrum'); this.sctx = this.spec.getContext('2d');
    try { this.wf = new Waterfall($('#waterfall')); this.wf.setPalette(this.palette); }
    catch (e) { console.warn(e); $('#scope-empty').textContent = 'WebGL2 is required for the waterfall'; }

    this.sendTune = throttle((hz) => this.send({ cmd: 'tune', hz: Math.round(hz) }), 70);
    this.sendCenter = throttle((hz) => this.send({ cmd: 'center', hz: Math.round(hz) }), 90);

    this.buildPresets(); this.buildPalettes(); this.bindControls(); this.bindScope(); this.renderTuning(); this.resetRds();
    const loop = () => { requestAnimationFrame(loop); if (this.visible && this.dirty) this.draw(); };
    requestAnimationFrame(loop);
  }

  // ------------------------------------------------------------ server messages
  applyStatus(s) {
    const prevTuned = this.view.tuned, prevDemod = this.view.demod;
    this.status = s;
    if (!this.dragging) {
      this.view.center = s.center_hz ?? this.view.center;
      this.view.tuned = s.tuned_hz ?? this.view.tuned;
    }
    this.view.rate = s.sample_rate || this.view.rate;
    this.view.demod = s.demod || this.view.demod;
    if (Math.abs(prevTuned - this.view.tuned) > 1 || prevDemod !== this.view.demod) this.resetRds();
    if (s.center_hz !== this.lastCenter) { this.lastCenter = s.center_hz; this.peak.fill(-120); } // peak hold is per-span

    // gain
    const gains = s.gains?.length ? s.gains : [0];
    const g = $('#gain'), auto = s.gain === 'auto';
    g.max = gains.length - 1;
    // gain is per mode on the backend: always take this status's value; gain_actual = what the AGC picked
    const shown = auto ? s.gain_actual : s.gain;
    if (shown != null) g.value = gains.reduce((bi, v, i) => (Math.abs(v - shown) < Math.abs(gains[bi] - shown) ? i : bi), 0);
    g.disabled = auto; $('#gain-auto').checked = auto;
    $('#gain-out').textContent = auto ? (s.gain_actual != null ? `Auto · ${(+s.gain_actual).toFixed(1)} dB` : 'Auto') : `${(+gains[g.value]).toFixed(1)} dB`;
    setFill(g);
    // squelch
    if (document.activeElement !== $('#squelch') && s.squelch_db != null) { $('#squelch').value = s.squelch_db; this.renderSquelch(); }
    this.renderTuning();
  }

  onSpectrum(u8) {
    if (!this.haveData) { this.haveData = true; $('#scope-empty').hidden = true; }
    const sm = this.smooth, pk = this.peak;
    for (let i = 0; i < BINS; i++) {
      const db = u8[i] / 2 - 120;
      sm[i] += (db - sm[i]) * 0.38;
      pk[i] = Math.max(sm[i], pk[i] - 0.12);
    }
    if (this.autoRange) this.updateAutoRange();
    this.wf?.push(u8);
    this.dirty = true;

    // first visit: after ~1.5 s of frames, land on the strongest station so the first sound is real
    if (this.autoSeek >= 0 && this.visible && this.status?.mode === 'radio' && !this.status.scan && ++this.autoSeek >= 38) {
      this.autoSeek = -1;
      const best = this.findStations().sort((a, b) => b.db - a.db)[0];
      if (best && Math.abs(best.hz - this.view.tuned) > BW[this.view.demod] / 2) this.tune(best.hz, false, false);
    }
    // seek that moved the hardware centre: retry once the new span has settled (~15 frames)
    const ps = this.pendingSeek;
    if (ps) {
      if (performance.now() - ps.t0 > 4000) { this.pendingSeek = null; this.seekMsg('No station found'); }
      else if (Math.abs(this.lastCenter - ps.center) < 1000 && ++ps.frames >= 15) { this.pendingSeek = null; this.seek(ps.dir, false); }
    }
  }

  // stations in the current span: light box-smooth, local maxima >= 9 dB over the
  // noise floor, merged when closer than the demod bandwidth, snapped to the channel grid
  findStations() {
    const { center, rate, demod } = this.view, binHz = rate / BINS, bw = BW[demod];
    const w = Math.max(1, Math.round(bw / binHz / 8)); // ±bw/8: smooths noise without flattening neighbours
    const pre = new Float64Array(BINS + 1);
    for (let i = 0; i < BINS; i++) pre[i + 1] = pre[i] + this.smooth[i];
    const sm = new Float32Array(BINS);
    for (let i = 0; i < BINS; i++) { const a = Math.max(0, i - w), b = Math.min(BINS, i + w + 1); sm[i] = (pre[b] - pre[a]) / (b - a); }
    const floor = Float32Array.from(this.smooth).sort()[BINS >> 2]; // 25th pct: a busy band lifts the median
    const edge = Math.round(BINS * 0.03), peaks = [];
    for (let i = edge; i < BINS - edge; i++) {
      const v = sm[i];
      if (v < floor + 9 || v < sm[i - 1] || v < sm[i + 1]) continue;
      let hz = center - rate / 2 + (i + 0.5) * binHz;
      if (demod !== 'wfm' && Math.abs(hz - center) < 4 * binHz) continue; // DC spike
      const g = demod === 'am' ? 1e3 : SNAP[demod]; // wfm 100 kHz grid, nfm 6.25 kHz (PMR446-friendly)
      hz = Math.round(hz / g) * g;
      const last = peaks.at(-1);
      if (last && hz - last.hz < bw) { if (v > last.db) Object.assign(last, { hz, db: v }); continue; }
      peaks.push({ hz, db: v });
    }
    return peaks;
  }

  seek(dir, allowShift = true) {
    if (!this.haveData) return;
    const t = this.view.tuned, half = BW[this.view.demod] / 2;
    const c = this.findStations().filter((p) => (dir > 0 ? p.hz >= t + half : p.hz <= t - half));
    if (c.length) { this.pendingSeek = null; this.seekMsg(''); return this.tune(dir > 0 ? c[0].hz : c.at(-1).hz); }
    if (!allowShift) return this.seekMsg('No station found');
    this.setCenter(this.view.center + dir * this.view.rate);
    this.pendingSeek = { dir, center: this.view.center, frames: 0, t0: performance.now() };
    this.seekMsg('Seeking…');
  }
  seekMsg(text) {
    const el = $('#seek-msg'); el.textContent = text;
    clearTimeout(this.seekTimer);
    if (text && text !== 'Seeking…') this.seekTimer = setTimeout(() => (el.textContent = ''), 2500);
  }

  onSignal(m) {
    const lvl = m.level_db, snr = m.snr_db;
    $('#sig-level').textContent = lvl == null ? '— dBFS' : `${lvl.toFixed(1)} dBFS`;
    $('#sig-snr').textContent = snr == null ? '— dB' : `${snr.toFixed(1)} dB`;
    $('#sig-fill').style.transform = `scaleX(${Math.max(0, Math.min(1, ((lvl ?? -120) + 100) / 100))})`;
    $('#snr-fill').style.transform = `scaleX(${Math.max(0, Math.min(1, (snr ?? 0) / 40))})`;
  }

  onRds(m) {
    const has = (v) => v != null && String(v).trim() !== '';
    if (!has(m.pi) && !has(m.ps) && !has(m.rt)) return this.resetRds(); // backend clears on retune
    const el = $('#rds');
    if (has(m.pi)) $('#rds-pi').textContent = `PI ${m.pi}`;
    if (has(m.ps)) {
      const ps = m.ps.trimEnd();
      if (!this.lastPs || this.psTyping) { if (!this.psTyping) this.typePs(ps); else this.psNext = ps; }
      else if (ps !== this.lastPs) $('#rds-ps').textContent = ps;
      this.lastPs = ps;
      el.dataset.state = 'on';
    } else if (el.dataset.state !== 'on' && has(m.rt)) { el.dataset.state = 'on'; $('#rds-ps').textContent = ''; }
    if (has(m.rt) && m.rt !== this.lastRt) {
      this.lastRt = m.rt;
      const span = $('#rds-rt'), box = span.parentElement;
      span.textContent = m.rt.trim() || '…';
      box.classList.remove('scroll');
      requestAnimationFrame(() => {
        if (span.scrollWidth > box.clientWidth) {
          box.style.setProperty('--dur', `${Math.max(8, span.textContent.length / 5)}s`);
          box.classList.add('scroll');
        }
      });
    }
  }
  // PS "moment": typewriter with a cursor (instant under reduced motion)
  typePs(ps) {
    const el = $('#rds-ps');
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) { el.textContent = ps; return; }
    let i = 0;
    const step = () => {
      el.innerHTML = '';
      el.append(ps.slice(0, ++i));
      if (i < ps.length) { el.insertAdjacentHTML('beforeend', '<span class="cur"></span>'); this.psTyping = setTimeout(step, 70); }
      else { this.psTyping = null; if (this.psNext) { el.textContent = this.psNext; this.psNext = null; } }
    };
    step();
  }
  // subdued states: na (not wfm), listen (wfm, first 10 s, shimmer), none (wfm, nothing decoded)
  resetRds() {
    clearTimeout(this.psTyping); clearTimeout(this.rdsTimer);
    this.psTyping = this.psNext = this.lastRt = this.lastPs = null;
    const wfm = this.view.demod === 'wfm', el = $('#rds');
    const set = (state, ps, rt) => { el.dataset.state = state; $('#rds-ps').textContent = ps; $('#rds-rt').textContent = rt; };
    $('#rds-pi').textContent = '';
    $('#rds-rt').parentElement.classList.remove('scroll');
    if (!wfm) return set('na', 'No RDS', 'Station names are broadcast on FM (WFM) only');
    set('listen', 'Listening for RDS…', 'Decoding station name and radio text');
    this.rdsTimer = setTimeout(() => el.dataset.state === 'listen' && set('none', 'No RDS on this station', 'This signal is not carrying station data'), 10000);
  }

  // ------------------------------------------------------------ actions
  tune(hz, live = false, byUser = true) {
    hz = Math.max(24e6, Math.min(1766e6, hz));
    if (byUser) { this.autoSeek = -1; localStorage.setItem('aether.tuned', Math.round(hz)); }
    this.view.tuned = hz; this.renderTuning();
    if (live) this.sendTune(hz); else this.send({ cmd: 'tune', hz: Math.round(hz) });
  }
  setCenter(hz, live = false) {
    hz = Math.round(Math.max(24e6, Math.min(1766e6, hz)) / 1000) * 1000;
    this.view.center = hz; this.renderTuning();
    if (live) this.sendCenter(hz); else this.send({ cmd: 'center', hz });
  }
  tuneStep(dir) { this.tune(this.view.tuned + dir * STEP[this.view.demod]); }
  shiftCenter(dir) { this.setCenter(this.view.center + dir * this.view.rate / 4); }
  setDemod(d) { this.view.demod = d; this.renderTuning(); this.send({ cmd: 'demod', demod: d }); }
  cycleDemod() { this.setDemod(DEMODS[(DEMODS.indexOf(this.view.demod) + 1) % 3]); }
  cyclePalette() { const k = Object.keys(PALETTES); this.setPalette(k[(k.indexOf(this.palette) + 1) % k.length]); }
  setPalette(name) {
    this.palette = name; localStorage.setItem('aether.palette', name);
    this.wf?.setPalette(name); this.dirty = true;
    document.querySelectorAll('#palettes button').forEach((b) => b.setAttribute('aria-checked', b.dataset.v === name));
  }
  applyPreset(p) {
    const [, , , , center, tuned, demod] = p;
    this.view = { ...this.view, center, tuned, demod };
    this.autoSeek = -1; localStorage.setItem('aether.tuned', tuned);
    this.send({ cmd: 'demod', demod }); this.send({ cmd: 'center', hz: center }); this.send({ cmd: 'tune', hz: tuned });
    this.renderTuning();
  }

  async listen() {
    try {
      await this.audio.start();
      this.send({ cmd: 'audio', enabled: true });
      this.audio.ctx.onstatechange = () => this.renderListen();
      this.renderListen();
    } catch (e) { console.error('audio start failed', e); }
  }
  toggleMute() {
    if (!this.audio.running) return this.listen();
    this.audio.setMuted(!this.audio.muted);
    $('#mute').setAttribute('aria-pressed', this.audio.muted);
  }
  nudgeVolume(d) {
    const v = $('#volume'); v.value = Math.max(0, Math.min(100, +v.value + d)); v.dispatchEvent(new Event('input'));
  }
  renderListen() { $('#listen').hidden = this.audio.running; }

  editFreq() {
    const form = $('#freq-edit'), input = $('#freq-input');
    $('#freq').hidden = true; form.hidden = false; form.classList.remove('bad');
    input.value = (this.view.tuned / 1e6).toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
    input.focus(); input.select();
  }
  closeEdit() { $('#freq-edit').hidden = true; $('#freq').hidden = false; }

  // ------------------------------------------------------------ rendering
  renderTuning() {
    const { center, rate, tuned, demod } = this.view;
    $('#freq-digits').innerHTML = fmtFreq(tuned);
    const bw = BW[demod];
    $('#demod-label').textContent = demod.toUpperCase();
    $('#bw-label').textContent = bw >= 1e6 ? `${bw / 1e6} MHz` : `${bw / 1e3} kHz`;
    const p = PRESETS.find((p) => tuned >= p[2] - 1 && tuned <= p[3] + 1);
    $('#band-name').textContent = p ? p[0] : 'Free tuning';
    document.querySelectorAll('#presets .preset').forEach((b, i) => {
      const q = PRESETS[i]; b.setAttribute('aria-pressed', tuned >= q[2] - 1 && tuned <= q[3] + 1 && q[6] === demod);
    });
    document.querySelectorAll('#demod button').forEach((b) => b.setAttribute('aria-checked', b.dataset.v === demod));
    $('#squelch-note').hidden = demod !== 'wfm';
    const lo = center - rate / 2;
    const band = $('#band');
    band.style.left = ((tuned - bw / 2 - lo) / rate) * 100 + '%';
    band.style.width = `max(3px, ${(bw / rate) * 100}%)`;
    band.hidden = tuned < lo || tuned > lo + rate;
    $('#band-tag').textContent = `${(tuned / 1e6).toFixed(demod === 'wfm' ? 1 : 4)}`;
    this.dirty = true;
  }
  renderSquelch() {
    const s = $('#squelch'); setFill(s);
    $('#squelch-out').textContent = +s.value <= -100 ? 'Auto' : `${s.value} dB`;
  }

  updateAutoRange() {
    const tmp = new Float32Array(256);
    let max = -120;
    for (let i = 0; i < 256; i++) tmp[i] = this.smooth[i * 8 + 3];
    for (let i = 0; i < BINS; i++) if (this.smooth[i] > max) max = this.smooth[i];
    tmp.sort();
    const floor = tmp[40];
    const lo = floor - 4, hi = Math.max(max + 4, lo + 40);
    this.range[0] += (lo - this.range[0]) * 0.04;
    this.range[1] += (hi - this.range[1]) * 0.04;
    if (this.wf) this.wf.range = [this.range[0], this.range[1]];
  }

  draw() {
    this.dirty = false;
    this.wf?.draw();
    const c = this.spec, ctx = this.sctx, dpr = devicePixelRatio;
    const W = Math.round(c.clientWidth * dpr), H = Math.round(c.clientHeight * dpr);
    if (!W || !H) return;
    if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
    ctx.clearRect(0, 0, W, H);
    const axisH = 22 * dpr, plotH = H - axisH;
    const top = this.range[1] + 8, bot = this.range[0] - 6;
    const y = (db) => ((top - db) / (top - bot)) * plotH;

    // dB grid
    ctx.font = `${10 * dpr}px "JetBrains Mono", monospace`;
    ctx.textBaseline = 'middle';
    ctx.lineWidth = 1;
    for (let db = Math.ceil(bot / 10) * 10; db <= top; db += 10) {
      const yy = Math.round(y(db)) + 0.5;
      ctx.strokeStyle = 'rgba(150,180,230,0.07)'; ctx.beginPath(); ctx.moveTo(0, yy); ctx.lineTo(W, yy); ctx.stroke();
      ctx.fillStyle = 'rgba(149,161,184,0.55)'; ctx.fillText(`${db}`, 6 * dpr, yy - 7 * dpr);
    }
    // frequency grid + axis
    const { center, rate } = this.view, lo = center - rate / 2;
    const step = niceStep(rate / (W / (110 * dpr)));
    const dec = step >= 1e6 ? 0 : step >= 1e5 ? 1 : step >= 1e4 ? 2 : 3;
    ctx.fillStyle = 'rgba(4,6,10,0.9)'; ctx.fillRect(0, plotH, W, axisH);
    ctx.textAlign = 'center';
    for (let f = Math.ceil(lo / step) * step; f <= lo + rate; f += step) {
      const x = Math.round(((f - lo) / rate) * W) + 0.5;
      ctx.strokeStyle = 'rgba(150,180,230,0.06)'; ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, plotH); ctx.stroke();
      ctx.strokeStyle = 'rgba(150,180,230,0.3)'; ctx.beginPath(); ctx.moveTo(x, plotH); ctx.lineTo(x, plotH + 4 * dpr); ctx.stroke();
      ctx.fillStyle = 'rgba(200,210,228,0.75)'; ctx.fillText((f / 1e6).toFixed(dec), x, plotH + axisH / 2 + 1 * dpr);
    }
    ctx.textAlign = 'left';
    if (!this.haveData) return;

    // trace: peak-preserving decimation to one point per device pixel
    const n = Math.min(W, BINS), xs = W / n;
    const col = (arr, i) => {
      const a = Math.floor((i * BINS) / n), b = Math.max(a + 1, Math.floor(((i + 1) * BINS) / n));
      let m = -200; for (let k = a; k < b; k++) if (arr[k] > m) m = arr[k];
      return m;
    };
    const path = new Path2D();
    for (let i = 0; i < n; i++) { const yy = y(col(this.smooth, i)); i ? path.lineTo(i * xs, yy) : path.moveTo(0, yy); }
    const fill = new Path2D(path); fill.lineTo(W, plotH); fill.lineTo(0, plotH); fill.closePath();
    const g = ctx.createLinearGradient(0, 0, 0, plotH);
    g.addColorStop(0, 'rgba(98,230,255,0.30)'); g.addColorStop(1, 'rgba(98,230,255,0.01)');
    ctx.fillStyle = g; ctx.fill(fill);
    // peak hold
    ctx.beginPath();
    for (let i = 0; i < n; i++) { const yy = y(col(this.peak, i)); i ? ctx.lineTo(i * xs, yy) : ctx.moveTo(0, yy); }
    ctx.strokeStyle = 'rgba(255,255,255,0.22)'; ctx.lineWidth = 1 * dpr; ctx.stroke();
    // glow + line
    ctx.lineJoin = 'round';
    ctx.strokeStyle = 'rgba(98,230,255,0.14)'; ctx.lineWidth = 4 * dpr; ctx.stroke(path);
    ctx.strokeStyle = '#7eeaff'; ctx.lineWidth = 1.2 * dpr; ctx.stroke(path);
  }

  // ------------------------------------------------------------ DOM wiring
  buildPresets() {
    const wrap = $('#presets');
    PRESETS.forEach((p) => {
      const b = document.createElement('button');
      b.className = 'preset'; b.setAttribute('aria-pressed', 'false');
      b.innerHTML = `<b>${p[0]}</b><span>${p[1]} MHz · ${p[6].toUpperCase()}</span>`;
      b.onclick = () => this.applyPreset(p);
      wrap.append(b);
    });
  }
  buildPalettes() {
    const wrap = $('#palettes');
    for (const [k, stops] of Object.entries(PALETTES)) {
      const b = document.createElement('button');
      b.setAttribute('role', 'radio'); b.dataset.v = k; b.setAttribute('aria-checked', k === this.palette);
      b.innerHTML = `<i style="background:linear-gradient(90deg,${stops.join(',')})"></i>${PALETTE_NAMES[k]}`;
      b.onclick = () => this.setPalette(k);
      wrap.append(b);
    }
  }
  bindControls() {
    $('#freq').onclick = () => this.editFreq();
    $('#freq-edit').onsubmit = (e) => {
      e.preventDefault();
      const hz = parseFreq($('#freq-input').value);
      if (hz == null) { const f = $('#freq-edit'); f.classList.remove('bad'); void f.offsetWidth; f.classList.add('bad'); return; }
      this.closeEdit(); this.tune(hz);
    };
    $('#freq-input').onkeydown = (e) => { if (e.key === 'Escape') { e.stopPropagation(); this.closeEdit(); $('#freq').focus(); } };
    $('#freq-input').onblur = () => setTimeout(() => this.closeEdit(), 120);

    document.querySelectorAll('#demod button').forEach((b) => (b.onclick = () => this.setDemod(b.dataset.v)));

    $('#listen').onclick = () => this.listen();
    $('#seek-down').onclick = () => this.seek(-1);
    $('#seek-up').onclick = () => this.seek(1);
    $('#mute').onclick = () => this.toggleMute();
    const vol = $('#volume');
    vol.value = Math.round(this.audio.volume * 100); setFill(vol); $('#volume-out').textContent = vol.value;
    vol.oninput = () => { setFill(vol); $('#volume-out').textContent = vol.value; this.audio.setVolume(vol.value / 100); };
    this.audio.onStats = (s) => {
      $('#buffer-out').textContent = `${Math.round(s.ms)} ms`;
      $('#buffer-fill').style.width = Math.min(100, (s.ms / 500) * 100) + '%';
    };

    const sq = $('#squelch');
    sq.oninput = () => this.renderSquelch();
    sq.onchange = () => this.send({ cmd: 'squelch', db: +sq.value });
    this.renderSquelch();

    const g = $('#gain');
    g.oninput = () => { setFill(g); const gains = this.status?.gains || []; $('#gain-out').textContent = gains.length ? `${(+gains[g.value]).toFixed(1)} dB` : '—'; };
    g.onchange = () => { const gains = this.status?.gains || []; if (gains.length) this.send({ cmd: 'gain', gain: gains[g.value] }); };
    $('#gain-auto').onchange = (e) => {
      const gains = this.status?.gains || [];
      this.send({ cmd: 'gain', gain: e.target.checked ? 'auto' : (gains[g.value] ?? gains.at(-1) ?? 30) });
    };

    const mn = $('#db-min'), mx = $('#db-max'), ra = $('#range-auto');
    const manual = () => {
      if (+mx.value - +mn.value < 10) mx.value = +mn.value + 10;
      [mn, mx].forEach(setFill);
      $('#db-min-out').textContent = mn.value; $('#db-max-out').textContent = mx.value;
      if (!this.autoRange) { this.range = [+mn.value, +mx.value]; if (this.wf) this.wf.range = [...this.range]; this.dirty = true; }
      localStorage.setItem('aether.range', JSON.stringify([+mn.value, +mx.value]));
    };
    try { const r = JSON.parse(localStorage.getItem('aether.range')); if (r) [mn.value, mx.value] = r; } catch {}
    mn.oninput = mx.oninput = manual;
    ra.checked = this.autoRange;
    const setAuto = () => {
      this.autoRange = ra.checked; localStorage.setItem('aether.rangeAuto', ra.checked ? '1' : '0');
      mn.disabled = mx.disabled = ra.checked; manual();
    };
    ra.onchange = setAuto; setAuto();
  }

  bindScope() {
    const scope = $('#scope'), hover = $('#hover');
    const hzAt = (x, rect) => this.view.center - this.view.rate / 2 + ((x - rect.left) / rect.width) * this.view.rate;
    const snap = (hz) => Math.round(hz / SNAP[this.view.demod]) * SNAP[this.view.demod];

    scope.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || e.target.closest('.listen')) return;
      const rect = scope.getBoundingClientRect();
      const onBand = !!e.target.closest('#band');
      this.dragging = { x0: e.clientX, rect, onBand, moved: false, c0: this.view.center, off: onBand ? hzAt(e.clientX, rect) - this.view.tuned : 0 };
      scope.setPointerCapture(e.pointerId);
    });
    scope.addEventListener('pointermove', (e) => {
      const rect = this.dragging?.rect || scope.getBoundingClientRect();
      const fx = (e.clientX - rect.left) / rect.width;
      if (fx >= 0 && fx <= 1) {
        hover.hidden = false;
        hover.style.transform = `translateX(${e.clientX - rect.left}px)`;
        hover.classList.toggle('flip', fx > 0.82);
        const hz = hzAt(e.clientX, rect), bin = Math.min(BINS - 1, Math.max(0, Math.floor(fx * BINS)));
        $('#hover-tag').textContent = `${(hz / 1e6).toFixed(4)} MHz · ${this.haveData ? this.smooth[bin].toFixed(0) : '—'} dB`;
      }
      const d = this.dragging; if (!d) return;
      const dx = e.clientX - d.x0;
      if (!d.moved && Math.abs(dx) < 4) return;
      d.moved = true; scope.classList.add('dragging');
      if (d.onBand) this.tune(snap(hzAt(e.clientX, rect) - d.off), true);
      else this.setCenter(d.c0 - (dx / rect.width) * this.view.rate, true);
    });
    const end = (e) => {
      const d = this.dragging; if (!d) return;
      this.dragging = null; scope.classList.remove('dragging');
      if (e.type !== 'pointerup') return;
      const dx = e.clientX - d.x0;
      if (!d.moved && Math.abs(dx) < 4) this.tune(snap(hzAt(e.clientX, d.rect)));
      else if (d.onBand) this.tune(snap(hzAt(e.clientX, d.rect) - d.off));
      else this.setCenter(d.c0 - (dx / d.rect.width) * this.view.rate);
    };
    scope.addEventListener('pointerup', end);
    scope.addEventListener('pointercancel', end);
    scope.addEventListener('pointerleave', () => { if (!this.dragging) hover.hidden = true; });
    scope.addEventListener('wheel', (e) => {
      e.preventDefault();
      const dir = Math.sign(e.deltaY || e.deltaX); if (!dir) return;
      this.tune(this.view.tuned - dir * STEP[this.view.demod], true);
    }, { passive: false });
    scope.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') this.editFreq();
    });
    new ResizeObserver(() => (this.dirty = true)).observe(scope);
  }

  show() { this.visible = true; this.dirty = true; }
  hide() { this.visible = false; }
}

// ------------------------------------------------------------ helpers
function niceStep(raw) {
  const p = 10 ** Math.floor(Math.log10(raw)), m = raw / p;
  return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 2.5 ? 2.5 : m <= 5 ? 5 : 10) * p;
}

export function fmtFreq(hz) {
  hz = Math.round(hz);
  const mhz = Math.floor(hz / 1e6), khz = Math.floor(hz / 1e3) % 1000, h = hz % 1000;
  const m = String(mhz).padStart(3, '0'), lead = m.length - String(mhz).length;
  const pad = (v) => String(v).padStart(3, '0');
  const dimH = h === 0, dimK = dimH && khz === 0;
  return `<span class="lead">${m.slice(0, lead)}</span>${m.slice(lead)}<span class="dot">.</span>` +
    `<span class="${dimK ? 'd' : ''}">${pad(khz)}</span><span class="dot">.</span><span class="${dimH ? 'd' : ''}">${pad(h)}</span>`;
}

// "100.3" → MHz, "433920k", "1.09G", "100300000" (Hz when large)
export function parseFreq(s) {
  const m = String(s).trim().replace(/,/g, '.').match(/^(\d+(?:\.\d+)?|\.\d+)\s*([kmg]?)(?:hz)?$/i);
  if (!m) return null;
  let v = parseFloat(m[1]);
  const u = m[2].toLowerCase();
  v = u === 'k' ? v * 1e3 : u === 'm' ? v * 1e6 : u === 'g' ? v * 1e9 : v < 1e4 ? v * 1e6 : v;
  return v >= 24e6 && v <= 1766e6 ? Math.round(v) : null;
}
