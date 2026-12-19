// ATC: multi-channel airband scanner board, "now hearing" scope, transmission log with replay / .wav.
import { SPANS, carrierHz } from './atc-channels.js';

const $ = (s) => document.querySelector(s);
const SR = 48000;
const MAX_CLIPS = 60;
const MAX_CLIP_S = 120;
const MAX_TOTAL_SAMPLES = SR * 600;           // ~57 MB of int16 across all clips, oldest dropped first
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const load = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } };
const save = (k, v) => localStorage.setItem(k, JSON.stringify(v));

// carrier → channel name: 25 kHz carriers keep their own name (as the backend names them), the other two
// 8.33 carriers in block b (b + 8.33, b + 16.67 kHz) are named b + 10 / b + 15 kHz
export function channelName(hz) {
  const khz = hz / 1000, b = Math.floor(khz / 25 + 1e-6) * 25, off = khz - b;
  return ((off < 1 ? b : off < 12 ? b + 10 : b + 15) / 1000).toFixed(3);
}
// the backend reports discovered carriers by channel name (whole 5 kHz); 8.33 carriers never are
const toCarrier = (hz) => (hz % 5000 === 0 ? carrierHz((hz / 1e6).toFixed(3)) : hz);
const clock = (d) => d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
const fmtDur = (s) => (s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`);

export class Atc {
  constructor({ send, audio, radio }) {
    this.send = send; this.audio = audio; this.radio = radio;
    this.spanId = localStorage.getItem('aether.atc.span') || SPANS[0].id;
    if (!SPANS.some((s) => s.id === this.spanId)) this.spanId = SPANS[0].id;
    this.extra = load('aether.atc.extra', {});            // spanId → [hz] added from "discovered"
    // ATIS-like continuous broadcasts start muted (they would hog the scanner); user choices persist
    this.muted = new Set(load('aether.atc.muted', SPANS.flatMap((s) => s.channels.filter((c) => c.continuous).map((c) => c.hz))));
    this.lock = null;
    this.threshold = +(localStorage.getItem('aether.atc.threshold') ?? 8);
    this.hang = +(localStorage.getItem('aether.atc.hang') ?? 1.5);
    this.live = new Map(); this.discovered = []; this.playingHz = null;
    this.rec = null; this.clips = []; this.totalSamples = 0; this.lastHeard = null;
    this.texts = new Map();                               // over id → lines of the transmission it belongs to
    this.env = new Float32Array(240); this.envI = 0;    // rolling loudness history for the scope
    this.visible = false; this.scanning = false;
    this.buildSpans(); this.bindControls(); this.renderBoard(); this.renderLog();
  }

  // ------------------------------------------------------------ model
  get span() { return SPANS.find((s) => s.id === this.spanId); }
  channels() {
    const extra = (this.extra[this.spanId] || []).map((hz) => ({ hz, name: channelName(hz), label: `Unknown ${channelName(hz)}`, role: 'Discovered carrier', added: true }));
    return [...this.span.channels, ...extra].sort((a, b) => a.hz - b.hz);
  }
  chan(hz) { return this.channels().find((c) => c.hz === hz) || { hz, name: channelName(hz), label: `Unknown ${channelName(hz)}`, role: 'Not on this board' }; }

  sendScan() {
    const hzs = this.channels().map((c) => c.hz);
    this.send({ cmd: 'scan', enabled: true, channels: hzs, lock_hz: this.lock, muted: hzs.filter((h) => this.muted.has(h)), threshold_db: this.threshold, hang_s: this.hang });
  }

  setSpan(id) {
    if (id === this.spanId) return;
    this.finishRec(); this.setPlaying(null);
    this.spanId = id; this.lock = null; this.live.clear(); this.discovered = []; $('#now-text').textContent = '';
    localStorage.setItem('aether.atc.span', id);
    this.buildSpans(); this.renderBoard(); this.renderDiscovered();
    if (this.visible) this.sendScan();
  }
  toggleLock(hz) { this.lock = this.lock === hz ? null : hz; this.renderBoard(); this.sendScan(); }
  toggleMute(hz) {
    this.muted.has(hz) ? this.muted.delete(hz) : this.muted.add(hz);
    save('aether.atc.muted', [...this.muted]); this.renderBoard(); this.sendScan();
  }
  addDiscovered(hz) {
    const list = (this.extra[this.spanId] ||= []);
    if (!list.includes(hz)) list.push(hz);
    save('aether.atc.extra', this.extra); this.renderBoard(); this.renderDiscovered(); this.sendScan();
  }
  removeExtra(hz) {
    this.extra[this.spanId] = (this.extra[this.spanId] || []).filter((h) => h !== hz);
    if (this.lock === hz) this.lock = null;
    save('aether.atc.extra', this.extra); this.renderBoard(); this.sendScan();
  }

  // ------------------------------------------------------------ server messages
  applyStatus(s) {
    if (typeof s.scan === 'boolean' && s.scan !== this.scanning) { this.scanning = s.scan; this.renderNow(); }
    $('#atc-state').textContent = this.scanning ? `Scanning ${this.channels().length} channels` : 'Scanner idle';
    $('#atc-state').dataset.on = this.scanning;
    const tr = s.transcribe || 'off', el = $('#atc-tr');
    el.hidden = tr === 'off'; el.dataset.on = tr === 'ready'; el.title = tr;
    el.textContent = { ready: 'Live transcript', loading: 'Loading speech model…' }[tr] || 'No transcript';
    if (!this.scanning) { this.finishRec(); this.setPlaying(null); }
  }

  onChannels(m) {
    for (const c of m.channels || []) this.live.set(c.hz, c);
    this.setPlaying(m.playing_hz ?? null);
    for (const tile of this.tiles || []) {
      const c = this.live.get(tile.hz);
      const lvl = c ? Math.max(0, Math.min(1, (c.snr_db ?? 0) / 30)) : 0;
      tile.fill.style.transform = `scaleX(${lvl})`;
      tile.snr.textContent = c?.snr_db != null ? `${c.snr_db.toFixed(0)} dB` : '';
      tile.el.classList.toggle('active', !!c?.active);
      tile.el.classList.toggle('playing', tile.hz === this.playingHz);
    }
    if (m.discovered) {
      this.discovered = m.discovered.map((d) => ({ ...d, hz: toCarrier(d.hz) }));
      const key = this.discovered.map((d) => d.hz).join();
      if (key !== this.discKey) { this.discKey = key; this.renderDiscovered(); }
      else for (const d of this.discovered) { // update text in place so the + Add buttons stay put under the pointer
        const m = document.querySelector(`#atc-disc [data-hz="${d.hz}"] .d-m`);
        if (m) m.textContent = discMeta(d);
      }
    }
  }

  // segment transmissions from playing_hz changes and record the PCM that arrives meanwhile
  setPlaying(hz) {
    if (hz === this.playingHz) return;
    this.finishRec();
    this.playingHz = hz;
    if (hz != null) this.rec = { hz, t0: performance.now(), wall: new Date(), chunks: [], n: 0, lines: new Map() };
    this.renderNow();
  }
  // text of one over (carrier on → off); repeated with the same id while it is still being spoken
  onTranscript(m) {
    let lines = this.texts.get(m.id);
    if (!lines) {
      lines = this.rec?.hz === m.hz ? this.rec.lines : this.clips.find((c) => c.hz === m.hz)?.lines;
      if (!lines) return;
      this.texts.set(m.id, lines);
    }
    if (m.final) this.texts.delete(m.id);
    if (!m.text && !m.final) return;
    lines.set(m.id, m);
    $('#now-text').innerHTML = line(m);
    const clip = this.clips.find((c) => c.lines === lines);
    const el = clip && document.querySelector(`#atc-log [data-id="${clip.id}"] .clip-text`);
    if (el) el.innerHTML = linesHtml(lines);
  }
  onPcm(i16) {
    const r = this.rec;
    if (!r || r.n > MAX_CLIP_S * SR) return;
    r.chunks.push(i16.slice()); r.n += i16.length; // copy: the view points into the socket buffer
  }
  finishRec() {
    const r = this.rec; this.rec = null;
    if (!r) return;
    this.lastHeard = { hz: r.hz, at: performance.now() };
    let pcm = new Int16Array(r.n), o = 0;
    for (const c of r.chunks) { pcm.set(c, o); o += c.length; }
    // trim the hang-time tail of near-silence (keep 250 ms)
    let end = pcm.length;
    const W = 960;
    while (end > W) {
      let s = 0; for (let i = end - W; i < end; i++) s += pcm[i] * pcm[i];
      if (Math.sqrt(s / W) > 250) break;
      end -= W;
    }
    pcm = pcm.subarray(0, Math.min(pcm.length, end + SR / 4));
    if (pcm.length < SR * 0.4) return;
    const c = this.chan(r.hz);
    this.clips.unshift({ id: `${r.wall.getTime()}-${r.hz}`, hz: r.hz, label: c.label, name: c.name, role: c.role, wall: r.wall, pcm, lines: r.lines, dur: pcm.length / SR, peaks: peaks(pcm, 48) });
    this.totalSamples += pcm.length;
    while (this.clips.length > MAX_CLIPS || this.totalSamples > MAX_TOTAL_SAMPLES) this.totalSamples -= this.clips.pop().pcm.length;
    this.renderLog();
  }

  // ------------------------------------------------------------ replay / export
  async play(id) {
    const clip = this.clips.find((c) => c.id === id); if (!clip) return;
    if (this.replayId === id) { this.stopFn?.(); return; }
    this.replayId = id; this.renderLog();
    this.stopFn = await this.audio.replay(clip.pcm, () => { if (this.replayId === id) { this.replayId = null; this.renderLog(); } });
  }
  replayLast() { if (this.clips[0]) this.play(this.clips[0].id); }
  download(id) {
    const clip = this.clips.find((c) => c.id === id); if (!clip) return;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(wav(clip.pcm));
    const t = clip.wall.toISOString().slice(0, 19).replace(/[-:T]/g, '');
    a.download = `atc-${clip.name}-${t}.wav`;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  }

  // ------------------------------------------------------------ rendering
  buildSpans() {
    $('#atc-spans').innerHTML = SPANS.map((s) => {
      const h = s.channels.map((c) => c.hz);
      return `<button role="radio" aria-checked="${s.id === this.spanId}" data-span="${s.id}" title="${esc(s.note)}"><b>${esc(s.name)}</b><span>${(Math.min(...h) / 1e6).toFixed(2)}–${(Math.max(...h) / 1e6).toFixed(2)} · ${s.channels.length} ch</span></button>`;
    }).join('');
  }

  renderBoard() {
    const chans = this.channels();
    $('#atc-board').innerHTML = chans.map((c) => {
      const muted = this.muted.has(c.hz), locked = this.lock === c.hz;
      return `<li class="ch${muted ? ' muted' : ''}${locked ? ' locked' : ''}${this.lock && !locked ? ' dimmed' : ''}" data-hz="${c.hz}">
        <span class="ch-tx" aria-hidden="true">TX</span>
        <div class="ch-id"><b>${esc(c.label)}</b><span>${esc(c.role)}</span></div>
        <div class="ch-freq" title="Carrier ${(c.hz / 1e6).toFixed(5)} MHz">${esc(c.name)}</div>
        <div class="ch-meter" aria-hidden="true"><i></i></div><span class="ch-snr"></span>
        <div class="ch-btns">
          <button class="icon-btn sm ch-lock" aria-pressed="${locked}" aria-label="Listen only to ${esc(c.label)} ${esc(c.name)}" title="Lock: listen only to this channel"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg></button>
          <button class="icon-btn sm ch-mute" aria-pressed="${muted}" aria-label="Mute ${esc(c.label)} ${esc(c.name)}" title="Mute: never play this channel"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.5h3.5L12 5.5v13l-4.5-4H4z"/><path class="x" d="m16 9.5 5 5m0-5-5 5"/><path class="wave" d="M15.5 9a4 4 0 0 1 0 6"/></svg></button>
          ${c.added ? `<button class="icon-btn sm ch-remove" aria-label="Remove ${esc(c.name)} from the board" title="Remove"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button>` : ''}
        </div></li>`;
    }).join('');
    this.tiles = [...$('#atc-board').children].map((el) => ({ el, hz: +el.dataset.hz, fill: el.querySelector('.ch-meter i'), snr: el.querySelector('.ch-snr') }));
    $('#atc-lock-note').hidden = !this.lock;
    if (this.lock) $('#atc-lock-note').textContent = `Locked to ${this.chan(this.lock).label} ${this.chan(this.lock).name} — other channels still show activity`;
    this.onChannels({ playing_hz: this.playingHz });
  }

  renderDiscovered() {
    const onBoard = new Set(this.channels().map((c) => c.hz));
    const list = this.discovered.filter((d) => !onBoard.has(d.hz));
    $('#atc-disc').innerHTML = list.map((d) => `<li data-hz="${d.hz}"><span class="d-f">${channelName(d.hz)}</span><span class="d-m">${discMeta(d)}</span><button class="btn sm" data-add="${d.hz}" aria-label="Add Unknown ${channelName(d.hz)} to the board">+ Add</button></li>`).join('');
    $('#atc-disc-empty').hidden = list.length > 0;
  }

  renderNow() {
    const box = $('#atc-now');
    const hz = this.playingHz;
    box.dataset.on = hz != null;
    if (hz != null) {
      const c = this.chan(hz);
      $('#now-label').textContent = c.label; $('#now-role').textContent = c.role; $('#now-freq').textContent = c.name;
    } else {
      $('#now-label').textContent = this.scanning ? 'Listening…' : 'Scanner idle';
      $('#now-role').textContent = this.lastHeard ? `Last heard: ${this.chan(this.lastHeard.hz).label} ${this.chan(this.lastHeard.hz).name}` : `Watching ${this.channels().length} channels at once`;
      $('#now-freq').textContent = '———.———';
    }
  }

  renderLog() {
    $('#atc-log-empty').hidden = this.clips.length > 0;
    $('#atc-log-count').textContent = this.clips.length ? `${this.clips.length}` : '';
    $('#atc-log').innerHTML = this.clips.map((c) => {
      const on = this.replayId === c.id;
      return `<li class="clip${on ? ' on' : ''}" data-id="${c.id}">
        <button class="clip-play" data-play="${c.id}" aria-label="${on ? 'Stop' : 'Replay'} ${esc(c.label)} ${esc(c.name)} at ${clock(c.wall)}">${on
          ? '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="1.5"/></svg>'
          : '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13l10.5-6.5z"/></svg>'}</button>
        <div class="clip-id"><b>${esc(c.label)}</b><span>${esc(c.name)} · ${clock(c.wall)}</span></div>
        <svg class="clip-wave" viewBox="0 0 48 20" preserveAspectRatio="none" aria-hidden="true"><path d="${c.peaks}"/></svg>
        <span class="clip-dur">${fmtDur(c.dur)}</span>
        <button class="icon-btn sm" data-dl="${c.id}" aria-label="Download ${esc(c.name)} ${clock(c.wall)} as WAV" title="Download .wav"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v11m-4.5-4.5L12 15l4.5-4.5M5 19.5h14"/></svg></button>
        <div class="clip-text">${linesHtml(c.lines)}</div>
      </li>`;
    }).join('');
  }

  // per-frame: elapsed time, scope, band strip
  frame() {
    const rec = this.rec;
    $('#now-time').textContent = rec ? fmtDur((performance.now() - rec.t0) / 1000) : this.lastHeard ? `${Math.round((performance.now() - this.lastHeard.at) / 1000)} s ago` : '';
    const lb = $('#atc-listen'); if (lb.hidden !== this.audio.running) lb.hidden = this.audio.running;
    this.drawScope(); this.drawStrip();
  }

  drawScope() {
    const c = $('#atc-scope'), ctx = (this.sctx ||= c.getContext('2d')), dpr = devicePixelRatio;
    const W = Math.round(c.clientWidth * dpr), H = Math.round(c.clientHeight * dpr);
    if (!W || !H) return;
    if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
    ctx.clearRect(0, 0, W, H);
    const mid = H / 2, an = this.audio.analyser, on = this.playingHz != null || !!this.audio.replaying;
    let wave = null, rms = 0;
    if (an) {
      wave = (this.wave ||= new Float32Array(an.fftSize)); an.getFloatTimeDomainData(wave);
      for (let i = 0; i < wave.length; i++) rms += wave[i] * wave[i];
      rms = Math.sqrt(rms / wave.length);
    }
    this.env[this.envI = (this.envI + 1) % this.env.length] = rms;
    // centre line + grid
    ctx.strokeStyle = 'rgba(255,181,71,0.08)'; ctx.lineWidth = 1;
    for (let x = 0; x < W; x += 40 * dpr) { ctx.beginPath(); ctx.moveTo(x + 0.5, 0); ctx.lineTo(x + 0.5, H); ctx.stroke(); }
    ctx.beginPath(); ctx.moveTo(0, mid); ctx.lineTo(W, mid); ctx.stroke();
    // loudness history (mirrored bars, oldest left)
    const n = this.env.length, bw = W / n;
    ctx.fillStyle = on ? 'rgba(255,181,71,0.22)' : 'rgba(90,240,168,0.12)';
    for (let i = 0; i < n; i++) {
      const v = Math.min(1, this.env[(this.envI + 1 + i) % n] * 4) * mid * 0.95;
      if (v > 0.5) ctx.fillRect(i * bw, mid - v, Math.max(1, bw - dpr), v * 2);
    }
    // instantaneous waveform
    ctx.beginPath();
    const L = wave ? wave.length : 2;
    for (let i = 0; i < L; i++) {
      const x = (i / (L - 1)) * W, y = mid - (wave ? Math.max(-1, Math.min(1, wave[i] * 1.4)) : 0) * mid * 0.9;
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    }
    ctx.lineJoin = 'round';
    ctx.strokeStyle = on ? 'rgba(255,181,71,0.25)' : 'rgba(90,240,168,0.15)'; ctx.lineWidth = 5 * dpr; ctx.stroke();
    ctx.strokeStyle = on ? '#ffd08a' : 'rgba(140,255,200,0.55)'; ctx.lineWidth = 1.4 * dpr; ctx.stroke();
  }

  drawStrip() {
    const c = $('#atc-strip'), ctx = (this.tctx ||= c.getContext('2d')), dpr = devicePixelRatio;
    const W = Math.round(c.clientWidth * dpr), H = Math.round(c.clientHeight * dpr);
    if (!W || !H) return;
    if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
    ctx.clearRect(0, 0, W, H);
    const r = this.radio, { center, rate } = r.view, sm = r.smooth, N = sm.length;
    const x = (hz) => ((hz - (center - rate / 2)) / rate) * W;
    if (r.haveData) {
      const [lo, hi] = r.range, y = (db) => H - 4 * dpr - Math.max(0, Math.min(1, (db - lo) / (hi - lo + 1e-6))) * (H - 10 * dpr);
      ctx.beginPath();
      for (let i = 0; i < W; i += dpr) { const v = sm[Math.floor((i / W) * N)]; i ? ctx.lineTo(i, y(v)) : ctx.moveTo(i, y(v)); }
      ctx.strokeStyle = 'rgba(98,230,255,0.55)'; ctx.lineWidth = dpr; ctx.stroke();
    }
    ctx.font = `${9 * dpr}px "JetBrains Mono", monospace`; ctx.textAlign = 'center';
    for (const ch of this.channels()) {
      const xx = Math.round(x(ch.hz)) + 0.5, l = this.live.get(ch.hz), play = ch.hz === this.playingHz;
      ctx.strokeStyle = play ? '#ffb547' : l?.active ? '#5af0a8' : this.muted.has(ch.hz) ? 'rgba(255,255,255,0.12)' : 'rgba(255,255,255,0.3)';
      ctx.lineWidth = (play ? 2 : 1) * dpr;
      ctx.beginPath(); ctx.moveTo(xx, 0); ctx.lineTo(xx, H); ctx.stroke();
    }
    for (const d of this.discovered) { // discovered carriers: small violet ticks
      const xx = x(d.hz); ctx.fillStyle = 'rgba(157,139,255,0.8)'; ctx.fillRect(xx - dpr, 0, 2 * dpr, 6 * dpr);
    }
  }

  // ------------------------------------------------------------ wiring / lifecycle
  bindControls() {
    $('#atc-spans').addEventListener('click', (e) => { const b = e.target.closest('[data-span]'); if (b) this.setSpan(b.dataset.span); });
    $('#atc-board').addEventListener('click', (e) => {
      const li = e.target.closest('.ch'); if (!li) return;
      const hz = +li.dataset.hz;
      if (e.target.closest('.ch-lock')) this.toggleLock(hz);
      else if (e.target.closest('.ch-mute')) this.toggleMute(hz);
      else if (e.target.closest('.ch-remove')) this.removeExtra(hz);
    });
    $('#atc-disc').addEventListener('click', (e) => { const b = e.target.closest('[data-add]'); if (b) this.addDiscovered(+b.dataset.add); });
    $('#atc-log').addEventListener('click', (e) => {
      const p = e.target.closest('[data-play]'), d = e.target.closest('[data-dl]');
      if (p) this.play(p.dataset.play); else if (d) this.download(d.dataset.dl);
    });
    $('#atc-listen').onclick = () => this.radio.listen();
    const th = $('#atc-th'), hg = $('#atc-hang');
    th.value = this.threshold; hg.value = this.hang;
    const out = () => { $('#atc-th-out').textContent = `${th.value} dB`; $('#atc-hang-out').textContent = `${(+hg.value).toFixed(1)} s`; th.style.setProperty('--p', ((th.value - th.min) / (th.max - th.min)) * 100 + '%'); hg.style.setProperty('--p', ((hg.value - hg.min) / (hg.max - hg.min)) * 100 + '%'); };
    th.oninput = hg.oninput = out; out();
    th.onchange = hg.onchange = () => {
      this.threshold = +th.value; this.hang = +hg.value;
      localStorage.setItem('aether.atc.threshold', this.threshold); localStorage.setItem('aether.atc.hang', this.hang);
      this.sendScan();
    };
  }

  show() {
    this.visible = true; this.renderNow();
    if (!this.looping) { this.looping = true; const loop = () => { if (!this.visible) return (this.looping = false); requestAnimationFrame(loop); this.frame(); }; requestAnimationFrame(loop); }
  }
  hide() { this.visible = false; }
}

const discMeta = (d) => `${d.snr_db?.toFixed(0) ?? '—'} dB · seen ${d.seen ?? 1}×`;

const line = (m) => `<p class="${m.final ? '' : 'live'}${m.conf < 0.65 ? ' unsure' : ''}">${esc(m.text || 'Unreadable')}</p>`;
const linesHtml = (lines) => [...lines.values()].map(line).join('');

// helpers -----------------------------------------------------------------------------
function peaks(pcm, n) { // tiny symmetric waveform path in a 48×20 box
  const step = pcm.length / n; let d = '';
  for (let i = 0; i < n; i++) {
    let m = 0; for (let k = Math.floor(i * step), e = Math.floor((i + 1) * step); k < e; k += 4) { const v = Math.abs(pcm[k]); if (v > m) m = v; }
    const h = Math.max(0.4, Math.min(1, m / 16000) * 9.5);
    d += `M${i + 0.5} ${(10 - h).toFixed(1)}V${(10 + h).toFixed(1)}`;
  }
  return d;
}
export function wav(pcm) {
  const b = new ArrayBuffer(44 + pcm.length * 2), v = new DataView(b);
  const s = (o, t) => [...t].forEach((ch, i) => v.setUint8(o + i, ch.charCodeAt(0)));
  s(0, 'RIFF'); v.setUint32(4, 36 + pcm.length * 2, true); s(8, 'WAVE'); s(12, 'fmt ');
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, SR, true); v.setUint32(28, SR * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  s(36, 'data'); v.setUint32(40, pcm.length * 2, true);
  new Int16Array(b, 44).set(pcm);
  return new Blob([b], { type: 'audio/wav' });
}
