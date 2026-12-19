// SATELLITES: upcoming Meteor passes, the recording in progress, and the decoded images.
import { setFill } from './radio.js';

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const compass = (d) => ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'][Math.round(d / 45) % 8];
const hm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
const day = (t) => new Date(t * 1000).toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' });
const span = (s) => { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60; return h ? `${h} h ${m} min` : m ? `${m} min ${s % 60} s` : `${s} s`; };
const quality = (el) => (el >= 50 ? 'Great' : el >= 25 ? 'Good' : 'Low');
const caption = (path) => path.split('/').pop().replace(/\.png$/i, '').replace(/^msu_mr_(rgb_)?/i, '').replace(/_/g, ' ');

export class Satellites {
  constructor({ send, locate }) {
    this.send = send;
    $('#sat-auto').onchange = (e) => send({ cmd: 'sat', auto: e.target.checked });
    $('#sat-el').oninput = (e) => { setFill(e.target); $('#sat-el-out').textContent = `${e.target.value}°`; };
    $('#sat-el').onchange = (e) => send({ cmd: 'sat', min_el: +e.target.value });
    $('#sat-channel').onchange = (e) => { const [hz, rate] = e.target.value.split('|'); send({ cmd: 'sat', hz: +hz, rate }); };
    $('#sat-gain').oninput = (e) => { setFill(e.target); $('#sat-gain-out').textContent = `${this.gains[e.target.value].toFixed(1)} dB`; };
    $('#sat-gain').onchange = (e) => send({ cmd: 'gain', gain: this.gains[e.target.value] });
    $('#sat-stop').onclick = () => confirm('Stop recording this pass? What has been received so far will still be decoded.') && send({ cmd: 'sat_stop' });
    $('#sat-locate').onclick = locate;
    this.gains = [0];
  }

  get recording() { return !!this.m?.rec; }

  applyStatus(s) {
    if (s.mode !== 'sat' || !s.gains?.length) return;
    this.demo = s.demo; this.gains = s.gains;
    const g = $('#sat-gain');
    g.max = s.gains.length - 1;
    if (document.activeElement !== g) g.value = s.gains.reduce((b, v, i) => (Math.abs(v - s.gain_actual) < Math.abs(s.gains[b] - s.gain_actual) ? i : b), 0);
    g.oninput({ target: g });
  }

  onSat(m) { // 1 Hz
    this.m = m;
    const now = Date.now() / 1000, next = m.passes.find((p) => p.max_el >= m.min_el), rec = m.rec;
    $('#sat-auto').checked = m.auto;
    const el = $('#sat-el');
    if (document.activeElement !== el) { el.value = m.min_el; el.oninput({ target: el }); }
    $('#sat-channel').value = `${m.hz}|${m.rate}`;
    $('#sat-error').hidden = !m.error; $('#sat-error').textContent = m.error || '';
    $('#sat-nolocation').hidden = m.located;

    // hero
    const hero = $('#sat-now');
    hero.dataset.on = !!rec;
    $('#sat-stop').hidden = !rec;
    $('#sat-meter').hidden = !rec;
    let k = 'Next pass', title = '—', sub = '', time = '';
    if (rec) {
      k = 'Recording'; title = rec.sat;
      sub = rec.lock ? 'Receiving image data' : rec.snr == null ? 'Starting the decoder…' : rec.snr > 0 ? 'Signal heard, too weak for an image so far' : 'No signal yet';
      time = `${span(rec.los - now)} left`;
      $('#sat-el-now').textContent = rec.el == null ? '—' : `${rec.el}°`;
      $('#sat-snr').textContent = rec.snr == null ? '—' : `${rec.snr.toFixed(1)} dB`;
      $('#sat-snr-fill').style.transform = `scaleX(${Math.min(1, Math.max(0, (rec.snr || 0) / 15))})`;
    } else if (next) {
      const up = next.aos <= now;
      title = next.sat; time = up ? `${span(next.los - now)} left` : `in ${span(next.aos - now)}`;
      k = up ? 'Overhead now' : 'Next pass';
      sub = `${day(next.aos)} ${hm(next.aos)}, up to ${next.max_el}° high, ${compass(next.az_aos)} to ${compass(next.az_los)}. ` +
        (this.demo ? 'Connect the dongle to record it.' : m.auto ? 'Will be recorded.' : 'Recording is off.');
    } else if (!m.located) title = 'Where are you?';
    else if (!m.orbits) { title = 'Loading orbits'; sub = 'Needs internet the first time.'; }
    else title = 'No pass this high in 48 hours';
    $('#sat-k').textContent = k; $('#sat-title').textContent = title; $('#sat-sub').textContent = sub; $('#sat-time').textContent = time;

    this.render('#sat-passes', m.passes.map((p) =>
      `<li class="sat-pass${p.max_el < m.min_el ? ' low' : ''}"><span><b>${hm(p.aos)}</b><small>${esc(day(p.aos))}</small></span>` +
      `<span>${esc(p.sat)}<small>${compass(p.az_aos)} to ${compass(p.az_los)}, ${Math.round((p.los - p.aos) / 60)} min</small></span>` +
      `<span class="num">${p.max_el}°<small>${p.max_el < m.min_el ? 'Skipped' : quality(p.max_el)}</small></span></li>`).join(''));
    this.render('#sat-captures', m.captures.map((c) => {
      // SatDump reads exactly 0 dB on pure noise, so anything above it was a satellite
      const why = c.decoding ? 'Decoding the images…'
        : c.images.length ? '' : c.locked_s || c.decoded ? 'Some data arrived, but not enough for an image.'
          : `No image data. ${c.best_snr > 0 ? 'There was a signal, but too weak or in another format: move the antenna, or try 80k.' : 'No signal at all: check the antenna (two arms of about 53 cm) and its view of the sky.'}`;
      return `<li class="sat-cap"><div class="sat-cap-head"><b>${esc(c.sat)}</b><span>${esc(day(c.started))} ${hm(c.started)}, ${c.max_el}° high, best SNR ${(c.best_snr ?? 0).toFixed(1)} dB</span></div>` +
        (why ? `<p class="atc-empty">${why}</p>` : '') +
        `<div class="sat-imgs">${c.images.map((p) => { const u = '/captures/' + p.split('/').map(encodeURIComponent).join('/'); return `<a href="${u}" target="_blank" rel="noopener"><img src="${u}" loading="lazy" alt="${esc(caption(p))}"><span>${esc(caption(p))}</span></a>`; }).join('')}</div></li>`;
    }).join(''));
    $('#sat-captures-empty').hidden = m.captures.length > 0;
  }

  // only touch the DOM when the markup changed: keeps images, focus and scroll
  render(sel, html) { const e = $(sel); if (e.markup !== html) { e.markup = html; e.innerHTML = html; } }
}
