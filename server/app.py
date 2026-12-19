"""AETHER server: aiohttp static + /ws, mode/device management, radio and sky pipelines."""
import asyncio
import json
import logging
import queue
import threading
import time
from pathlib import Path

from aiohttp import WSMsgType, web

from . import sim
from .device import RealSource, probe_error, usb_name
from .dsp import BW, FS, Agc, Radio
from .sat import CAPTURES, CHANNELS, PIPELINES, Sat
from .scan import Scanner
from .sky import AdsbProc, Tracker
from .transcribe import Transcriber

log = logging.getLogger("aether")
WEB = Path(__file__).resolve().parent.parent / "web"
RETRY_S = 5
RDS_CLEAR = json.dumps({"type": "rds", "pi": None, "ps": None, "rt": None})
SCAN_GAIN = 38.6        # airband and satellites are weak and there is no strong FM in span: start high
AGC_START = 20.7        # dB: where the software AGC begins (FM band is usually fine here)
MIN_HZ, MAX_HZ = 0.5e6, 1.75e9
SPAN_OK = FS / 2 - 150e3          # tuned channel must stay this close to the hardware centre
DEMO_ERR = "Using simulated data."


class RadioIO:
    """Reader thread (device/simulator -> queue) + DSP thread (queue -> frames via emit)."""

    def __init__(self, src, radio, emit, on_fail, on_gain, gain):
        self.src, self.radio, self.emit, self.on_fail, self.on_gain = src, radio, emit, on_fail, on_gain
        self.agc = Agc(src.gains, src.gain_db) if gain == "auto" else None
        self.gain_db = src.gain_db
        self.q = queue.Queue(maxsize=12)
        self.lock = threading.Lock()          # guards radio.configure vs process
        self.stop = threading.Event()
        self.epoch = 0
        self.cpu = [0.0, 0.0]                 # dsp seconds, wall start
        self.threads = [threading.Thread(target=f, daemon=True) for f in (self._read, self._dsp)]
        for t in self.threads:
            t.start()

    def set_gain(self, g):                    # call with self.lock held
        if self.radio.scan:
            self.radio.scan.shift(g - self.gain_db)
        self.src.set_gain(g)
        self.gain_db = g

    def reset(self):
        """After a hardware retune: drop in-flight chunks captured at the old settings."""
        self.epoch += 1
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break

    def _read(self):
        while not self.stop.is_set():
            ep = self.epoch
            try:
                raw = self.src.read()
            except Exception as e:
                if not self.stop.is_set():
                    self.on_fail(f"RTL-SDR read failed ({e}). Replug it.")
                return
            try:
                self.q.put_nowait((ep, raw))
            except queue.Full:
                log.warning("DSP behind: dropped a chunk")

    def _dsp(self):
        t_log = time.monotonic()
        while not self.stop.is_set():
            try:
                ep, raw = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if ep != self.epoch:
                continue
            t = time.perf_counter()
            with self.lock:
                out = self.radio.process(raw)
                g = self.agc.update(raw) if self.agc else None
                if g is not None:
                    self.set_gain(g)
            self.cpu[0] += time.perf_counter() - t
            if g is not None:
                self.on_gain()
            self.emit(*out)
            if time.monotonic() - t_log > 30:
                log.info("DSP load %.1f%% of one core", 100 * self.cpu[0] / (time.monotonic() - t_log))
                self.cpu[0], t_log = 0.0, time.monotonic()

    def close(self):
        self.stop.set()
        for t in self.threads:
            t.join(2)
        self.src.close()


class Client:
    def __init__(self, ws):
        self.ws, self.q = ws, asyncio.Queue(maxsize=200)

    def put(self, data):
        try:
            self.q.put_nowait(data)
        except asyncio.QueueFull:
            pass                      # slow client: drop frames rather than lag everyone

    async def writer(self):
        try:
            while True:
                d = await self.q.get()
                await (self.ws.send_bytes(d) if isinstance(d, bytes) else self.ws.send_str(d))
        except (ConnectionError, RuntimeError, asyncio.CancelledError):
            pass


class App:
    def __init__(self, demo):
        self.force_demo, self.demo, self.error = demo, demo, None
        self.mode, self.center, self.tuned = "radio", 100e6, 100.3e6
        self.demod, self.audio, self.squelch = "wfm", True, -100
        self.gain_by_mode = {"radio": "auto", "sky": "auto", "sat": "auto"}
        self.device, self.gains = "Simulator", sim.GAINS
        self.location = None
        self.clients = set()
        self.radio, self.io, self.adsb = Radio(), None, None
        self.tracker, self.simsky, self.sat = Tracker(), None, Sat(self._failed)
        self.lock = asyncio.Lock()
        self.tasks = []
        self.scanning, self.scan_cfg, self.pre_scan = False, None, None
        self.tr = Transcriber(lambda m: self.loop.call_soon_threadsafe(self.send, json.dumps(m)), self._push_status)

    @property
    def gain(self):
        return self.gain_by_mode[self.mode]

    def gain_actual(self):
        if self.mode == "radio":
            return self.io.gain_db if self.io else None
        if self.gain != "auto":
            return self.gain
        return SCAN_GAIN if self.mode == "sat" else None

    # ---- output ----
    def send(self, data):
        for c in self.clients:
            c.put(data)

    def status(self, error=None):
        return json.dumps({
            "type": "status", "mode": self.mode, "demo": self.demo, "device": self.device,
            "center_hz": int(self.center), "sample_rate": FS, "tuned_hz": int(self.tuned), "demod": self.demod,
            "gain": self.gain, "gain_actual": self.gain_actual(), "gains": self.gains, "audio": self.audio, "squelch_db": self.squelch,
            "scan": self.scanning, "transcribe": self.tr.state, "error": error or self.error})

    def emit_frames(self, spec, pcm, sig, rds):    # DSP thread -> event loop
        self.loop.call_soon_threadsafe(self._frames, spec, pcm, sig, rds)
        s = self.radio.scan
        if s:
            self.tr.feed(s.play, pcm, bool(s.chan and s.chan.gate))

    def _push_status(self):                        # any thread
        self.loop.call_soon_threadsafe(lambda: self.send(self.status()))

    def _frames(self, spec, pcm, sig, rds):
        if self.mode != "radio":
            return
        self.send(b"\x01\0\0\0" + spec)
        if self.audio and pcm:
            self.send(b"\x02\0\0\0" + pcm)
        if sig:
            self.send(json.dumps(sig))
        for m in rds:
            self.send(json.dumps(m))

    # ---- device / mode lifecycle (call with self.lock held) ----
    async def _start(self):
        self.error = None
        g0 = AGC_START if self.gain == "auto" else self.gain
        if self.force_demo:
            real = None
        elif self.mode == "radio":
            real = await self._try(lambda: RealSource(self.center, g0))
        else:
            err = await asyncio.to_thread(probe_error)
            real = not err or None
            self.error = err
        self.demo = not real
        if self.mode == "radio":
            src = real or sim.SimSource(self.center, g0)
            self.device, self.gains = src.name, src.gains
            src.gain_db = min(self.gains, key=lambda g: abs(g - g0))
            src.set_gain(src.gain_db)
            if self.gain != "auto":
                self.gain_by_mode["radio"] = src.gain_db
            self.radio.configure(self.center, self.tuned, self.demod, self.squelch)
            self.radio.scan = Scanner(self.center, **self.scan_cfg) if self.scanning else None
            self.io = RadioIO(src, self.radio, self.emit_frames, self._failed, self._push_status, self.gain)
            if self.scanning and self.io.agc:
                self.io.agc = Agc(self.gains, max(src.gain_db, SCAN_GAIN), up_chunks=25)
        elif self.mode == "sat":                       # SatDump opens the dongle itself, only during a pass
            self.device = "Simulator" if self.demo else usb_name() or "RTL-SDR"
            self.tasks.append(asyncio.ensure_future(self._sat_loop()))
        else:
            if self.demo:
                self.device = "Simulator"
                self.simsky = sim.SimSky(self.tracker)
            else:
                self.adsb = AdsbProc(self.tracker, self.gain, self._failed)
                await self.adsb.start()
            self.tracker.set_receiver(self.location or (sim.HOME if self.demo else None))
            self.tasks.append(asyncio.ensure_future(self._sky_loop()))
        self._update_transcriber()

    def _update_transcriber(self):                 # simulated voices are not words
        self.tr.enable(self.scanning and self.mode == "radio" and not self.demo)

    async def _try(self, make):
        try:
            return await asyncio.to_thread(make)
        except OSError as e:
            self.error = str(e)
            log.warning("device: %s", e)

    async def _stop(self):
        for t in self.tasks:
            t.cancel()
        self.tasks.clear()
        if self.io:
            io, self.io = self.io, None
            await asyncio.to_thread(io.close)
        if self.adsb:
            adsb, self.adsb = self.adsb, None
            await adsb.stop()
        await self.sat.stop()
        self.simsky = None

    def _failed(self, msg):                   # any thread: device died -> simulator until it returns
        self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._fallback(msg)))

    async def _fallback(self, msg):
        async with self.lock:
            await self._stop()
            await self._start_sim(msg)

    async def _start_sim(self, msg):
        force, self.force_demo = self.force_demo, True
        try:
            await self._start()
        finally:
            self.force_demo = force
        self.error = msg
        self.send(self.status())

    async def _sky_loop(self):
        while True:
            if self.simsky:
                self.simsky.tick(self.location)
            self.send(json.dumps(self.tracker.snapshot()))
            await asyncio.sleep(1)

    async def _sat_loop(self):
        while True:
            loc = self.location or (sim.HOME if self.demo else None)
            await self.sat.tick(loc, not self.demo, self.gain_actual())
            self.send(json.dumps(self.sat.snapshot(loc)))
            await asyncio.sleep(1)

    async def _retry_loop(self):
        while True:
            await asyncio.sleep(RETRY_S)
            if self.force_demo or not self.demo or self.lock.locked():
                continue
            err = await asyncio.to_thread(probe_error)
            if err and err != self.error:
                self.error = err
                self.send(self.status())
            elif not err:
                async with self.lock:
                    await self._stop()
                    await self._start()
                    log.info("RTL-SDR available: switched from simulator")
                    self.send(self.status())

    # ---- commands ----
    async def command(self, m):
        c = m.get("cmd")
        try:
            err = await self._command(c, m)
        except Exception as e:
            log.exception("command %s", c)
            err = f"{c} failed: {e}"
        self._update_transcriber()
        self.send(self.status(err))

    @staticmethod
    def _num(v, lo, hi):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            raise ValueError(f"value out of range ({lo}..{hi})")
        return float(v)

    async def _command(self, c, m):
        try:
            if c == "mode":
                if m.get("mode") not in self.gain_by_mode:
                    raise ValueError("mode must be radio, sky or sat")
                if m["mode"] != self.mode:
                    async with self.lock:
                        await self._stop()
                        if self.scanning:
                            self._scan_state(False)
                        self.mode = m["mode"]
                        await self._start()
            elif c == "scan":
                return self._scan(m)
            elif c in ("tune", "center", "demod", "squelch") and self.scanning:
                pass                                 # the scan owns the tuner until it is switched off
            elif c == "tune":
                self.tuned = self._num(m.get("hz"), MIN_HZ, MAX_HZ)
                if abs(self.tuned - self.center) > SPAN_OK:
                    self.center = max(self.tuned - FS / 4, MIN_HZ)
                    self._apply(retune=True)
                else:
                    self._apply()
            elif c == "center":
                self.center = self._num(m.get("hz"), MIN_HZ, MAX_HZ)
                if abs(self.tuned - self.center) > SPAN_OK:
                    self.tuned = self.center + FS / 4
                self._apply(retune=True)
            elif c == "demod":
                if m.get("demod") not in BW:
                    raise ValueError("demod must be wfm, nfm or am")
                self.demod = m["demod"]
                self._apply()
            elif c == "gain":
                g = m.get("gain")
                if g != "auto":
                    g = min(self.gains, key=lambda x: abs(x - self._num(g, 0, 60)))
                self.gain_by_mode[self.mode] = g
                if self.io:
                    with self.io.lock:
                        if g == "auto":
                            self.io.agc = Agc(self.gains, self.io.gain_db, up_chunks=25 if self.scanning else None)
                        else:
                            self.io.agc = None
                            self.io.set_gain(g)
                elif self.adsb:                      # rtl_adsb takes gain only at launch
                    async with self.lock:
                        await self._stop()
                        await self._start()
            elif c == "sat":
                s = self.sat
                if "auto" in m:
                    s.auto = bool(m["auto"])
                if "min_el" in m:
                    s.min_el = self._num(m["min_el"], 0, 90)
                if "hz" in m:
                    if m["hz"] not in CHANNELS:
                        raise ValueError("hz must be one of the Meteor channels")
                    s.hz = m["hz"]
                if "rate" in m:
                    if m["rate"] not in PIPELINES:
                        raise ValueError("rate must be 72k or 80k")
                    s.rate = m["rate"]
            elif c == "sat_stop":
                await self.sat.skip()
            elif c == "audio":
                self.audio = bool(m.get("enabled"))
            elif c == "squelch":
                self.squelch = self._num(m.get("db"), -100, 0)
                self.radio.squelch = self.squelch
            elif c == "location":
                self.location = (self._num(m.get("lat"), -90, 90), self._num(m.get("lon"), -180, 180))
                self.tracker.set_receiver(self.location)
        except ValueError as e:
            return str(e)

    def _scan_state(self, on, cfg=None):
        """Switch scan bookkeeping; the caller applies it to the hardware."""
        if on and not self.scanning:
            self.pre_scan = (self.center, self.tuned, self.demod)
        if not on and self.scanning:
            self.center, self.tuned, self.demod = self.pre_scan
        self.scanning, self.scan_cfg = on, cfg

    def _scan(self, m):
        if self.mode != "radio":
            return "scan needs radio mode"
        if not m.get("enabled"):
            if self.scanning:
                self._scan_state(False)
                self.radio.scan = None
                if self.io:
                    with self.io.lock:
                        self.io.agc = Agc(self.gains, self.io.gain_db) if self.gain == "auto" else None
                self._apply(retune=True)
            return None
        ch = m.get("channels")
        if not isinstance(ch, list) or not 1 <= len(ch) <= 64:
            raise ValueError("channels must be a list of 1..64 frequencies")
        ch = [int(self._num(h, MIN_HZ, MAX_HZ)) for h in ch]
        lo, hi = min(ch), max(ch)
        if hi - lo > 2 * SPAN_OK:
            raise ValueError(f"channels span {(hi - lo) / 1e6:.2f} MHz: must fit within +-1.05 MHz of one centre")
        centre = round((lo + hi) / 2, -3)
        if min(abs(h - centre) for h in ch) < 15e3 and max(hi - centre - 50e3, centre + 50e3 - lo) <= SPAN_OK:
            centre += 50e3                           # keep channels off the DC spike
        cfg = {"channels": ch, "lock_hz": m.get("lock_hz") and int(self._num(m["lock_hz"], MIN_HZ, MAX_HZ)),
               "muted": [int(self._num(h, MIN_HZ, MAX_HZ)) for h in m.get("muted") or []],
               "threshold_db": self._num(m.get("threshold_db", 8), 1, 40), "hang_s": self._num(m.get("hang_s", 1.5), 0, 30)}
        first = not self.scanning
        self._scan_state(True, cfg)
        self.center, self.tuned, self.demod = centre, ch[0], "am"
        self._apply(retune=True)
        if self.io and first:
            with self.io.lock:
                if self.io.agc:
                    self.io.agc = Agc(self.gains, max(self.io.gain_db, SCAN_GAIN), up_chunks=25)
                self.io.set_gain(max(self.io.gain_db, SCAN_GAIN) if self.io.agc else self.io.gain_db)
        return None

    def _apply(self, retune=False):
        if not self.io:
            return
        with self.io.lock:
            self.radio.configure(self.center, self.tuned, self.demod, self.squelch)
            self.radio.scan = Scanner(self.center, **self.scan_cfg) if self.scanning else None
            if self.io.agc:
                self.io.agc.reset()
        self.send(RDS_CLEAR)
        if retune:
            self.io.src.retune(self.center)
            self.io.reset()

    # ---- http ----
    async def ws(self, req):
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 16)
        await ws.prepare(req)
        c = Client(ws)
        wt = asyncio.ensure_future(c.writer())
        c.put(self.status())
        self.clients.add(c)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        m = json.loads(msg.data)
                    except ValueError:
                        continue
                    if isinstance(m, dict):
                        await self.command(m)
        finally:
            self.clients.discard(c)
            wt.cancel()
        return ws

    async def static(self, req):
        p = (WEB / (req.match_info.get("p") or "index.html")).resolve()
        if WEB.resolve() not in p.parents or not p.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Cache-Control": "no-store"})

    async def on_start(self, app):
        self.loop = asyncio.get_running_loop()
        async with self.lock:
            await self._start()
        self.bg = asyncio.ensure_future(self._retry_loop())

    async def on_stop(self, app):
        self.bg.cancel()
        async with self.lock:
            await self._stop()
        if self.sat.decoding:                    # takes seconds: do not lose a pass to a restart
            await asyncio.wait(self.sat.decoding.values())

    def make(self):
        app = web.Application()
        app.router.add_get("/ws", self.ws)
        app.router.add_get("/", self.static)
        CAPTURES.mkdir(exist_ok=True)
        app.router.add_static("/captures", CAPTURES)
        app.router.add_get("/{p:.+}", self.static)
        app.on_startup.append(self.on_start)
        app.on_cleanup.append(self.on_stop)
        return app
