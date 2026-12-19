// SKY: ADS-B radar on a Leaflet map with dead-reckoned aircraft, trails and a radar sweep.
const $ = (s) => document.querySelector(s);
const RAD = Math.PI / 180;
const RINGS = [25, 50, 100, 200];
const SWEEP_MS = 4000;
const EMERG = { '7500': 'Hijack', '7600': 'Radio failure', '7700': 'General emergency' };
const PLANE = 'M12 1.6c.7 0 1.1.6 1.1 1.4v6.1l8 4.6v2.1l-8-2.4v4.9l2.2 1.6v1.6L12 20.6l-3.3.9v-1.6l2.2-1.6v-4.9l-8 2.4v-2.1l8-4.6V3c0-.8.4-1.4 1.1-1.4z';
const reduced = matchMedia('(prefers-reduced-motion: reduce)');

// altitude (ft) → colour; also feeds the legend gradient
const KM_PER_FT = 0.0003048;             // ADS-B reports feet; the UI shows km
const ALT_STOPS = [[0, [255, 107, 61]], [10000, [255, 200, 69]], [20000, [124, 242, 154]], [30000, [63, 216, 255]], [40000, [143, 123, 255]], [45000, [224, 123, 255]]];
export function altColor(ft) {
  if (ft == null) return '#9aa6bb';
  ft = Math.max(0, Math.min(45000, ft));
  let i = 0; while (i < ALT_STOPS.length - 2 && ft > ALT_STOPS[i + 1][0]) i++;
  const [a0, c0] = ALT_STOPS[i], [a1, c1] = ALT_STOPS[i + 1], f = (ft - a0) / (a1 - a0);
  return `rgb(${c0.map((v, k) => Math.round(v + (c1[k] - v) * f)).join(',')})`;
}
document.documentElement.style.setProperty('--alt-gradient',
  `linear-gradient(90deg, ${ALT_STOPS.filter((s) => s[0] <= 40000).map((s) => `rgb(${s[1]}) ${(s[0] * KM_PER_FT / 12) * 100}%`).join(',')})`);

function distBrg(a, b) { // km, deg
  const φ1 = a[0] * RAD, φ2 = b[0] * RAD, dφ = φ2 - φ1, dλ = (b[1] - a[1]) * RAD;
  const h = Math.sin(dφ / 2) ** 2 + Math.cos(φ1) * Math.cos(φ2) * Math.sin(dλ / 2) ** 2;
  const brg = Math.atan2(Math.sin(dλ) * Math.cos(φ2), Math.cos(φ1) * Math.sin(φ2) - Math.sin(φ1) * Math.cos(φ2) * Math.cos(dλ));
  return [12742 * Math.asin(Math.sqrt(h)), (brg / RAD + 360) % 360];
}
const compass = (d) => ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'][Math.round(d / 45) % 8];
const km = (ft) => (ft == null ? '—' : `${(ft * KM_PER_FT).toFixed(ft < 10000 ? 2 : 1)} km`);
const locateText = (t) => document.querySelectorAll('.locate-text').forEach((e) => (e.textContent = t)); // the button exists in Sky and Satellites
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

// adsbdb enrichment, cached per key (promise), silent on failure
const enrichCache = new Map();
function adsbdb(kind, key) {
  const k = `${kind}/${key}`;
  if (!enrichCache.has(k)) {
    enrichCache.set(k, fetch(`https://api.adsbdb.com/v0/${kind}/${encodeURIComponent(key)}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => (j && typeof j.response === 'object' ? j.response : null))
      .catch(() => null));
  }
  return enrichCache.get(k);
}

export class Sky {
  constructor({ send }) {
    this.send = send;
    this.ac = new Map();
    this.selected = null; this.visible = false; this.map = null;
    this.rx = null;           // receiver [lat, lon] (server or local); distances only ever come from this
    this.fitted = false;
    this.local = JSON.parse(localStorage.getItem('aether.location') || 'null');
    if (this.local) this.rx = [this.local.lat, this.local.lon];
    this.lastPing = 0;
    $('#locate').onclick = () => this.locate();
    $('#recenter').onclick = () => this.fit() || this.focus(this.rx || [52.3086, 4.7639], 8);
    $('#detail-close').onclick = () => this.select(null);
    $('#overhead-btn').onclick = () => this.overheadIcao && this.select(this.overheadIcao, true);
    $('#emerg').onclick = () => this.emergIcao && this.select(this.emergIcao, true);
    this.markLocated();
  }

  get location() { return this.local; }

  init() {
    const m = (this.map = L.map('map', { zoomControl: false, worldCopyJump: true, minZoom: 4 }).setView(this.rx || [52.3086, 4.7639], 9));
    this.focus(this.rx || [52.3086, 4.7639], 9); // auto-fit happens on the next aircraft message
    // Esri dark gray canvas: keyless (CARTO basemaps now return "API key required" tiles)
    const esri = 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/';
    L.tileLayer(esri + 'World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}', {
      maxNativeZoom: 16, maxZoom: 18,
      attribution: 'Tiles &copy; Esri &mdash; Esri, HERE, Garmin, &copy; OpenStreetMap contributors · routes <a href="https://www.adsbdb.com">adsbdb</a>',
    }).addTo(m);
    m.createPane('labels').style.zIndex = 420;
    m.getPane('labels').style.pointerEvents = 'none';
    L.tileLayer(esri + 'World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}', { pane: 'labels', maxNativeZoom: 16, maxZoom: 18, opacity: 0.7 }).addTo(m);
    L.control.zoom({ position: 'bottomright' }).addTo(m);
    m.createPane('sweep').style.zIndex = 450;
    this.canvas = L.DomUtil.create('canvas', 'sky-canvas', m.getPane('sweep'));
    this.ctx = this.canvas.getContext('2d');
    this.rxMarker = null;
    m.on('click', () => this.select(null));
    m.on('dragstart', () => (this.userMoved = true));
    m.getContainer().addEventListener('wheel', () => (this.userMoved = true), { passive: true });
    if (this.rx) this.placeRx();
    const loop = (t) => { if (!this.visible) return (this.looping = false); requestAnimationFrame(loop); this.frame(t); };
    this.loop = loop;
  }

  show() {
    this.visible = true;
    if (!this.map) this.init();
    this.map.invalidateSize();
    if (!this.looping) { this.looping = true; requestAnimationFrame(this.loop); }
  }
  hide() { this.visible = false; }

  // ------------------------------------------------------------ data
  onAircraft(msg) {
    if (msg.receiver) { this.rx = [msg.receiver.lat, msg.receiver.lon]; if (this.map) this.placeRx(); }
    const st = msg.stats || {};
    $('#st-count').textContent = st.aircraft ?? msg.aircraft.length;
    $('#st-rate').textContent = st.msgs_per_sec != null ? Math.round(st.msgs_per_sec) : '—';
    $('#st-range').textContent = st.max_range_km ? `${Math.round(st.max_range_km)} km` : '—';

    const now = performance.now(), seen = new Set();
    for (const d of msg.aircraft) {
      seen.add(d.icao);
      let a = this.ac.get(d.icao);
      if (!a) { a = { icao: d.icao, disp: null }; this.ac.set(d.icao, a); }
      a.d = d; a.t = now;
      a.color = d.squawk in EMERG ? '#ff4d5e' : altColor(d.alt_ft);
    }
    for (const [k, a] of this.ac) if (!seen.has(k)) { a.marker?.remove(); this.ac.delete(k); if (this.selected === k) this.select(null); }

    for (const a of this.ac.values()) {
      if (this.rx && a.d.lat != null) [a.dist, a.brg] = distBrg(this.rx, [a.d.lat, a.d.lon]);
      else a.dist = a.brg = null;
    }
    // auto-fit on first data, and keep refitting for 12 s while positions trickle in (unless the user moved the map)
    if (!this.fitted) { this.fitted = this.fit(); if (this.fitted) this.refitUntil = now + 12000; }
    else if (now < this.refitUntil && !this.userMoved) this.fit(true);
    this.markLocated();
    this.renderList();
    this.renderDetail();
    this.renderAlerts();
  }

  predict(a, now) {
    const d = a.d;
    if (d.lat == null) return null;
    const age = Math.min(20, (now - a.t) / 1000 + (d.seen_pos_s ?? 0));
    if (d.gs_kt == null || d.track_deg == null) return [d.lat, d.lon];
    const m = d.gs_kt * 0.514444 * age, br = d.track_deg * RAD;
    return [d.lat + (m * Math.cos(br)) / 111320, d.lon + (m * Math.sin(br)) / (111320 * Math.cos(d.lat * RAD))];
  }

  // ------------------------------------------------------------ per-frame
  frame(t) {
    const m = this.map, now = performance.now();
    const dt = Math.min(0.1, (now - (this.lastT || now)) / 1000); this.lastT = now;
    const k = 1 - Math.exp(-dt / 0.35);
    for (const a of this.ac.values()) {
      const target = this.predict(a, now);
      if (!target) { if (a.marker) { a.marker.remove(); a.marker = null; } continue; }
      if (!a.disp || Math.abs(a.disp[0] - target[0]) + Math.abs(a.disp[1] - target[1]) > 0.08) a.disp = target;
      else { a.disp[0] += (target[0] - a.disp[0]) * k; a.disp[1] += (target[1] - a.disp[1]) * k; }
      if (!a.marker) this.makeMarker(a);
      a.marker.setLatLng(a.disp);
      this.styleMarker(a, now);
    }
    this.drawCanvas(t);
  }

  makeMarker(a) {
    const icon = L.divIcon({
      className: '', iconSize: [0, 0],
      html: `<div class="ac"><svg class="ac-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="${PLANE}"/></svg><button class="ac-hit" aria-label="Aircraft"></button><div class="ac-lbl"><b></b><span></span></div></div>`,
    });
    a.marker = L.marker(a.disp, { icon, keyboard: false }).addTo(this.map);
    a.marker.on('click', (e) => { L.DomEvent.stopPropagation(e); this.select(a.icao); });
    const el = a.marker.getElement();
    a.el = el.firstChild; a.ico = a.el.firstChild; a.lb = a.el.querySelector('b'); a.ls = a.el.querySelector('span');
    a.hit = a.el.querySelector('.ac-hit');
    a.hit.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); this.select(a.icao); } });
    a.key = '';
  }

  styleMarker(a, now) {
    const d = a.d, posAge = (now - a.t) / 1000 + (d.seen_pos_s ?? 0);
    const key = `${a.color}|${d.track_deg}|${d.callsign}|${d.alt_ft}|${posAge > 20 ? (posAge > 45 ? 2 : 1) : 0}|${this.selected === a.icao}|${d.squawk}`;
    if (key === a.key) return; // only touch the DOM when something visible changed
    a.key = key;
    a.el.style.setProperty('--c', a.color);
    a.ico.style.transform = `rotate(${d.track_deg ?? 0}deg)`;
    a.lb.textContent = d.callsign || d.icao;
    a.ls.textContent = km(d.alt_ft);
    a.hit.setAttribute('aria-label', `${d.callsign || d.icao}, ${km(d.alt_ft)}`);
    a.el.classList.toggle('stale', posAge > 20 && posAge <= 45);
    a.el.classList.toggle('ghost', posAge > 45);
    a.el.classList.toggle('sel', this.selected === a.icao);
    a.el.classList.toggle('emerg', d.squawk in EMERG);
    a.marker.setZIndexOffset(this.selected === a.icao ? 1000 : d.squawk in EMERG ? 900 : Math.round((d.alt_ft ?? 0) / 100));
  }

  drawCanvas(t) {
    const m = this.map, c = this.canvas, ctx = this.ctx, dpr = devicePixelRatio;
    const size = m.getSize();
    const W = Math.round(size.x * dpr), H = Math.round(size.y * dpr);
    if (c.width !== W || c.height !== H) { c.width = W; c.height = H; c.style.width = size.x + 'px'; c.style.height = size.y + 'px'; }
    L.DomUtil.setPosition(c, m.containerPointToLayerPoint([0, 0]));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, size.x, size.y);
    const P = (ll) => m.latLngToContainerPoint(ll);

    // trails
    for (const a of this.ac.values()) {
      const tr = a.d.trail; if (!tr?.length || !a.disp) continue;
      const sel = this.selected === a.icao;
      const pts = tr.map((p) => [P([p[0], p[1]]), p[2]]);
      pts.push([P(a.disp), a.d.alt_ft]);
      ctx.lineWidth = sel ? 2.6 : 1.4; ctx.lineCap = 'round';
      for (let i = 1; i < pts.length; i++) {
        ctx.globalAlpha = (sel ? 0.95 : 0.55) * (0.15 + 0.85 * (i / pts.length));
        ctx.strokeStyle = altColor(pts[i][1]);
        ctx.beginPath(); ctx.moveTo(pts[i - 1][0].x, pts[i - 1][0].y); ctx.lineTo(pts[i][0].x, pts[i][0].y); ctx.stroke();
      }
    }
    ctx.globalAlpha = 1;

    // range rings (only around a known receiver; never around a guessed point)
    const panelW = this.panelW ??= $('.sky-panel').offsetWidth + 14;
    const o = this.rx ? P(this.rx) : L.point((size.x - panelW) / 2, size.y / 2);
    const kmPx = (km) => o.y - P([this.rx[0] + km / 111.32, this.rx[1]]).y;
    ctx.font = '500 10.5px "JetBrains Mono", monospace';
    let outer = Math.min(size.x - panelW, size.y) * 0.46;
    if (this.rx) for (const km of RINGS) {
      const r = kmPx(km); outer = r;
      ctx.setLineDash(km === 200 ? [] : [3, 5]);
      ctx.strokeStyle = 'rgba(98,230,255,0.22)'; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.arc(o.x, o.y, r, 0, Math.PI * 2); ctx.stroke();
      if (r > 30) {
        const lx = o.x + r * Math.cos(-Math.PI / 4), ly = o.y + r * Math.sin(-Math.PI / 4);
        ctx.fillStyle = 'rgba(4,6,10,0.75)'; ctx.fillRect(lx + 3, ly - 15, ctx.measureText(`${km} km`).width + 8, 16);
        ctx.fillStyle = 'rgba(98,230,255,0.75)'; ctx.fillText(`${km} km`, lx + 7, ly - 3);
      }
    }
    ctx.setLineDash([]);
    // crosshair
    ctx.strokeStyle = 'rgba(98,230,255,0.08)';
    if (this.rx) {
      ctx.beginPath(); ctx.moveTo(o.x - outer, o.y); ctx.lineTo(o.x + outer, o.y);
      ctx.moveTo(o.x, o.y - outer); ctx.lineTo(o.x, o.y + outer); ctx.stroke();
    }

    if (reduced.matches) return;
    // sweep: a fading wedge trailing the beam (0 rad = north, clockwise)
    const ang = ((t % SWEEP_MS) / SWEEP_MS) * Math.PI * 2;
    const a0 = ang - Math.PI / 2; // canvas angle
    const g = ctx.createConicGradient(a0 - 1.1, o.x, o.y);
    g.addColorStop(0, 'rgba(98,230,255,0)');
    g.addColorStop(1.1 / (Math.PI * 2), 'rgba(98,230,255,0.20)');
    g.addColorStop(1.1 / (Math.PI * 2) + 0.0001, 'rgba(98,230,255,0)');
    ctx.fillStyle = g;
    ctx.beginPath(); ctx.moveTo(o.x, o.y); ctx.arc(o.x, o.y, outer, a0 - 1.1, a0); ctx.closePath(); ctx.fill();
    ctx.strokeStyle = 'rgba(160,240,255,0.7)'; ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(o.x, o.y); ctx.lineTo(o.x + outer * Math.cos(a0), o.y + outer * Math.sin(a0)); ctx.stroke();

    // ping aircraft as the beam passes them (screen angle from the sweep centre)
    const deg = ang / RAD, prev = this.lastSweep ?? deg; this.lastSweep = deg;
    for (const a of this.ac.values()) {
      if (!a.disp || !a.el) continue;
      const q = P(a.disp), b = (Math.atan2(q.x - o.x, o.y - q.y) / RAD + 360) % 360;
      if (Math.hypot(q.x - o.x, q.y - o.y) > outer) continue;
      const crossed = prev <= deg ? b > prev && b <= deg : b > prev || b <= deg;
      if (crossed) { const b = a.el.classList.contains('ping-a'); a.el.classList.toggle('ping-a', !b); a.el.classList.toggle('ping-b', b); } // two names restart the animation without a reflow
    }
  }

  // ------------------------------------------------------------ panel
  sorted() {
    const name = (a) => a.d.callsign || a.icao;
    return [...this.ac.values()].sort((a, b) => (a.dist ?? 1e9) - (b.dist ?? 1e9) || name(a).localeCompare(name(b)));
  }
  renderList() {
    const list = $('#ac-list'), focused = document.activeElement?.closest?.('.ac-row')?.dataset.icao;
    const rows = this.sorted();
    $('#list-empty').hidden = rows.length > 0;
    list.innerHTML = rows.map((a) => {
      const d = a.d, em = d.squawk in EMERG, stale = d.seen_s > 30;
      return `<li><button class="ac-row${em ? ' emerg' : ''}${stale ? ' stale' : ''}" data-icao="${esc(a.icao)}" style="--c:${a.color}" aria-current="${this.selected === a.icao}">` +
        `<span class="cs"><i></i>${esc(d.callsign || a.icao)}</span><span class="num">${km(d.alt_ft)}</span>` +
        `<span class="num">${d.gs_kt != null ? Math.round(d.gs_kt) + ' kt' : '—'}</span><span class="num">${a.dist != null ? a.dist.toFixed(a.dist < 10 ? 1 : 0) + ' km' : '—'}</span></button></li>`;
    }).join('');
    if (focused) list.querySelector(`[data-icao="${CSS.escape(focused)}"]`)?.focus();
  }

  select(icao, pan = false) {
    this.selected = icao && this.ac.has(icao) ? icao : null;
    document.querySelectorAll('.ac-row').forEach((r) => r.setAttribute('aria-current', r.dataset.icao === this.selected));
    if (this.selected && pan) { const a = this.ac.get(this.selected); if (a.disp) this.focus(a.disp, null); }
    this.renderDetail(true);
  }

  renderDetail(fresh = false) {
    const box = $('#detail'), a = this.selected && this.ac.get(this.selected);
    if (!a) { box.hidden = true; return; }
    const d = a.d, em = EMERG[d.squawk];
    box.hidden = false; box.classList.toggle('alert', !!em);
    box.style.setProperty('--c', a.color);
    $('#d-call').textContent = d.callsign || '—';
    $('#d-hex').textContent = a.icao;
    $('#d-alt').innerHTML = km(d.alt_ft) +
      (d.vrate_fpm > 250 ? ' <span class="up">▲</span>' : d.vrate_fpm < -250 ? ' <span class="down">▼</span>' : '');
    $('#d-vr').textContent = d.vrate_fpm != null ? `${d.vrate_fpm > 0 ? '+' : ''}${Math.round(d.vrate_fpm)} fpm` : '—';
    $('#d-gs').textContent = d.gs_kt != null ? `${Math.round(d.gs_kt)} kt · ${Math.round(d.gs_kt * 1.852)} km/h` : '—';
    $('#d-trk').textContent = d.track_deg != null ? `${Math.round(d.track_deg)}° ${compass(d.track_deg)}` : '—';
    $('#d-dist').textContent = a.dist != null ? `${a.dist.toFixed(1)} km` : '—';
    $('#d-brg').textContent = a.brg != null ? `${Math.round(a.brg)}° ${compass(a.brg)}` : '—';
    $('#d-sq').textContent = d.squawk ?? '—';
    $('#d-seen').textContent = `${d.seen_s?.toFixed(1) ?? '—'} s`;
    $('#d-msgs').textContent = d.msgs?.toLocaleString() ?? '—';
    $('#d-rssi').textContent = d.rssi_db != null ? `${d.rssi_db.toFixed(1)} dB` : '—';
    const sq = $('#d-squawk-alert');
    sq.hidden = !em; if (em) sq.textContent = `SQUAWK ${d.squawk} · ${em.toUpperCase()}`;

    if (fresh || a.enrichKey !== `${d.callsign}|${a.icao}`) {
      a.enrichKey = `${d.callsign}|${a.icao}`;
      if (fresh) { $('#d-route').hidden = true; $('#d-airline').textContent = ''; $('#d-type').textContent = ''; $('#d-photo').hidden = true; }
      this.enrich(a);
    }
  }

  async enrich(a) {
    const icao = a.icao, cs = a.d.callsign?.trim();
    const [route, plane] = await Promise.all([cs ? adsbdb('callsign', cs) : null, adsbdb('aircraft', icao)]);
    if (this.selected !== icao) return;
    const fr = route?.flightroute;
    if (fr?.origin && fr?.destination) {
      const ap = (x) => x.municipality || x.name;
      $('#d-from-code').textContent = fr.origin.iata_code || fr.origin.icao_code || '';
      $('#d-from').textContent = ap(fr.origin); $('#d-from').title = fr.origin.name;
      $('#d-to-code').textContent = fr.destination.iata_code || fr.destination.icao_code || '';
      $('#d-to').textContent = ap(fr.destination); $('#d-to').title = fr.destination.name;
      $('#d-route').hidden = false;
      $('#d-route').setAttribute('aria-label', `${ap(fr.origin)} ${fr.origin.iata_code} to ${ap(fr.destination)} ${fr.destination.iata_code}`);
    }
    $('#d-airline').textContent = fr?.airline?.name || plane?.aircraft?.registered_owner || '';
    const ac = plane?.aircraft;
    if (ac) {
      $('#d-type').innerHTML = `${esc(ac.manufacturer ? ac.manufacturer + ' ' : '')}${esc(ac.type || ac.icao_type || '')}` +
        (ac.registration ? ` <small>· ${esc(ac.registration)}</small>` : '');
      const url = ac.url_photo || ac.url_photo_thumbnail; // thumbnails are ~200px: too soft for the card
      if (url) {
        const img = $('#d-img');
        img.onload = () => { if (this.selected === icao) $('#d-photo').hidden = false; };
        img.onerror = () => ($('#d-photo').hidden = true);
        img.alt = `Photo of ${ac.registration || icao}`;
        img.src = url;
        $('#d-photo-link').href = ac.url_photo || url;
      }
    }
  }

  renderAlerts() {
    // overhead: closest fresh aircraft within 15 km
    const near = this.rx ? this.sorted().find((a) => a.dist != null && a.dist < 15 && (a.d.seen_pos_s ?? 99) < 20) : null;
    const box = $('#overhead');
    if (near) {
      const d = near.d;
      this.overheadIcao = near.icao;
      $('#overhead-main').textContent = `${d.callsign || near.icao} · ${km(d.alt_ft)}`;
      const vr = d.vrate_fpm > 250 ? 'climbing' : d.vrate_fpm < -250 ? 'descending' : 'level';
      let sub = `${near.dist.toFixed(1)} km ${compass(near.brg)} · ${vr}`;
      const cs = d.callsign?.trim();
      if (cs) adsbdb('callsign', cs).then((r) => {
        const fr = r?.flightroute;
        if (fr && this.overheadIcao === near.icao) $('#overhead-sub').textContent = `${fr.origin.municipality || fr.origin.iata_code} → ${fr.destination.municipality || fr.destination.iata_code} · ${sub}`;
      });
      if (!$('#overhead-sub').textContent.endsWith(sub)) $('#overhead-sub').textContent = sub;
      box.hidden = false;
    } else { box.hidden = true; this.overheadIcao = null; }

    const em = [...this.ac.values()].find((a) => a.d.squawk in EMERG);
    const eb = $('#emerg');
    if (em) {
      this.emergIcao = em.icao;
      eb.innerHTML = `⚠ SQUAWK <b>${esc(em.d.squawk)}</b> · ${EMERG[em.d.squawk]} · <b>${esc(em.d.callsign || em.icao)}</b>${em.dist != null ? ` · ${em.dist.toFixed(0)} km ${compass(em.brg)}` : ''}`;
      eb.hidden = false;
    } else { eb.hidden = true; this.emergIcao = null; }
  }

  // ------------------------------------------------------------ location
  locate() {
    const btn = $('#locate');
    if (!navigator.geolocation) return locateText('Unavailable');
    btn.classList.add('busy'); locateText('Locating…');
    navigator.geolocation.getCurrentPosition((p) => {
      btn.classList.remove('busy');
      this.local = { lat: +p.coords.latitude.toFixed(5), lon: +p.coords.longitude.toFixed(5) };
      localStorage.setItem('aether.location', JSON.stringify(this.local));
      this.send({ cmd: 'location', ...this.local });
      this.rx = [this.local.lat, this.local.lon];
      this.markLocated();
      if (this.map) { this.placeRx(); this.fit() || this.focus(this.rx, 9); }
    }, (err) => {
      btn.classList.remove('busy');
      locateText(err.code === 1 ? 'Permission denied' : 'Location failed');
      setTimeout(() => this.markLocated(), 3000);
    }, { enableHighAccuracy: false, timeout: 15000, maximumAge: 600000 });
  }
  markLocated() {
    if ($('#locate').classList.contains('busy')) return;
    locateText(this.rx ? 'Located' : 'Locate me');
    $('#locate').classList.toggle('ok', !!this.rx);
    $('#locate').classList.toggle('needed', !this.rx);
    $('#locate-hint').hidden = !!this.rx;
  }
  placeRx() {
    const icon = L.divIcon({ className: '', iconSize: [0, 0], html: '<div class="rx" title="Your receiver"></div>' });
    if (this.rxMarker) this.rxMarker.setLatLng(this.rx);
    else this.rxMarker = L.marker(this.rx, { icon, interactive: false, keyboard: false, zIndexOffset: -100 }).addTo(this.map);
  }
  // fit receiver + aircraft with positions into the area left of the panel (zoom 7..11)
  fit(animate = false) {
    const m = this.map; if (!m) return false;
    const pts = [...this.ac.values()].filter((a) => a.d.lat != null && (a.d.seen_pos_s ?? 0) < 60).map((a) => [a.d.lat, a.d.lon]);
    if (this.rx) pts.push(this.rx);
    if (!pts.length) return false;
    const pr = $('.sky-panel').offsetWidth + 14;
    m.fitBounds(L.latLngBounds(pts).pad(0.1), { paddingTopLeft: [40, 80], paddingBottomRight: [pr + 40, 50], maxZoom: 11, animate });
    if (m.getZoom() < 7) m.setZoom(7, { animate: false });
    return true;
  }
  // centre a point in the part of the map not covered by the side panel
  focus(ll, zoom) {
    const m = this.map; if (!m) return;
    if (zoom != null) m.setView(ll, zoom, { animate: false });
    const off = ($('.sky-panel').offsetWidth + 14) / 2;
    const target = m.containerPointToLatLng(m.latLngToContainerPoint(ll).add([off, 0]));
    zoom != null ? m.setView(target, zoom, { animate: false }) : m.panTo(target);
  }
}
