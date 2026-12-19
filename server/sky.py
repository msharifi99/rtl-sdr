"""ADS-B: aircraft table (fed by decoded messages or the simulator) and the rtl_adsb subprocess."""
import asyncio
import math
import os
import time
from collections import deque

from pyModeS import decode
from pyModeS.position import airborne_position_pair, airborne_position_with_ref

from .device import BIN

KNOWN = 60          # s until an aircraft is dropped
CPR_PAIR = 10       # s max between even/odd frames for a global decode


def dist_km(a, b):
    p = math.pi / 180
    h = math.sin((b[0] - a[0]) * p / 2) ** 2 + math.cos(a[0] * p) * math.cos(b[0] * p) * math.sin((b[1] - a[1]) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


class Aircraft:
    def __init__(self, icao, now):
        self.icao = icao
        self.callsign = self.lat = self.lon = self.alt = self.gs = self.trk = self.vr = None
        self.squawk = self.cat = self.rssi = None
        self.msgs, self.seen, self.pos_t, self.trail_t = 0, now, None, 0.0
        self.cpr = [None, None]
        self.trail = deque(maxlen=120)


class Tracker:
    def __init__(self):
        self.ac, self.rx, self.total, self.max_range = {}, None, 0, 0.0
        self.hist = deque()

    def set_receiver(self, rx):
        if rx != self.rx:
            self.rx, self.max_range = rx, 0.0

    def update(self, icao, now, callsign=None, lat=None, lon=None, alt=None, gs=None, trk=None, vr=None,
               squawk=None, cat=None, rssi=None, nmsg=1):
        a = self.ac.get(icao) or self.ac.setdefault(icao, Aircraft(icao, now))
        a.msgs += nmsg
        a.seen = now
        self.total += nmsg
        for k, v in (("callsign", callsign), ("alt", alt), ("gs", gs), ("trk", trk), ("vr", vr),
                     ("squawk", squawk), ("cat", cat), ("rssi", rssi)):
            if v is not None:
                setattr(a, k, v)
        if lat is not None:
            self._set_pos(a, lat, lon, now)
        return a

    def _set_pos(self, a, lat, lon, now):
        a.lat, a.lon, a.pos_t = lat, lon, now
        if now - a.trail_t >= 5:
            a.trail_t = now
            a.trail.append([round(lat, 5), round(lon, 5), a.alt or 0])
        if self.rx:
            self.max_range = max(self.max_range, dist_km(self.rx, (lat, lon)))

    def ingest(self, msg, now=None):
        """Decode one hex Mode S message. Returns True if it was accepted."""
        now = now or time.time()
        msg = msg.strip().strip("*;").upper()
        if len(msg) not in (14, 28):
            return False
        try:
            d = decode(msg)
        except Exception:
            return False
        df, icao = d.get("df"), d.get("icao")
        if df in (17, 18):
            if not d.get("crc_valid"):
                return False
        elif df in (4, 5, 11, 20, 21):
            if icao not in self.ac:         # address is XORed into the parity: only trust ones seen in DF17
                return False
        else:
            return False
        kw = {}
        tc = d.get("typecode") if df in (17, 18) else None
        if tc is not None and 1 <= tc <= 4:
            kw["callsign"] = (d.get("callsign") or "").strip("_ ") or None
            if d.get("category") is not None:
                kw["cat"] = "DCBA"[tc - 1] + str(d["category"])
        elif tc is not None and 9 <= tc <= 18:
            kw["alt"] = d.get("altitude")
        elif tc == 19:
            kw["gs"] = d.get("groundspeed") or d.get("airspeed")
            kw["trk"] = d.get("track") if d.get("track") is not None else d.get("heading")
            kw["vr"] = d.get("vertical_rate")
        elif df in (4, 20) and d.get("altitude") is not None:
            kw["alt"] = d["altitude"]
        elif df in (5, 21) and d.get("squawk"):
            kw["squawk"] = d["squawk"]
        a = self.update(icao, now, **kw)
        if tc is not None and 9 <= tc <= 18 and d.get("cpr_lat") is not None:
            self._cpr(a, d["cpr_format"], d["cpr_lat"], d["cpr_lon"], now)
        return True

    def _cpr(self, a, fmt, clat, clon, now):
        a.cpr[fmt] = (clat, clon, now)
        o = a.cpr[1 - fmt]
        p = None
        if o and abs(now - o[2]) <= CPR_PAIR:
            e, od = a.cpr[0], a.cpr[1]
            p = airborne_position_pair(e[0], e[1], od[0], od[1], even_is_newer=(fmt == 0))
        if p is None:
            ref = (a.lat, a.lon) if a.pos_t and now - a.pos_t < KNOWN else self.rx
            if ref:
                p = airborne_position_with_ref(fmt, clat, clon, *ref)
        if p is None:
            return
        # reject jumps no airliner can make (corrupt-but-CRC-valid frames, wrong CPR zone)
        if a.pos_t and now - a.pos_t < 15 and dist_km((a.lat, a.lon), p) > 0.35 * (now - a.pos_t) + 3:
            return
        self._set_pos(a, p[0], p[1], now)

    def snapshot(self, now=None):
        now = now or time.time()
        for k in [k for k, a in self.ac.items() if now - a.seen > KNOWN]:
            del self.ac[k]
        self.hist.append((now, self.total))
        while now - self.hist[0][0] > 5:
            self.hist.popleft()
        t0, n0 = self.hist[0]
        rate = (self.total - n0) / (now - t0) if now > t0 else 0.0
        r = lambda v, n: None if v is None else round(v, n)
        return {"type": "aircraft",
                "receiver": {"lat": self.rx[0], "lon": self.rx[1]} if self.rx else None,
                "stats": {"msgs_total": self.total, "msgs_per_sec": round(rate, 1), "aircraft": len(self.ac),
                          "max_range_km": round(self.max_range, 1)},
                "aircraft": [{
                    "icao": a.icao, "callsign": a.callsign, "lat": r(a.lat, 5), "lon": r(a.lon, 5),
                    "alt_ft": a.alt, "gs_kt": r(a.gs, 0), "track_deg": r(a.trk, 1), "vrate_fpm": a.vr,
                    "squawk": a.squawk, "category": a.cat, "seen_s": round(now - a.seen, 1),
                    "seen_pos_s": r(a.pos_t and now - a.pos_t, 1), "msgs": a.msgs, "rssi_db": a.rssi,
                    "trail": list(a.trail)} for a in self.ac.values()]}


class AdsbProc:
    """rtl_adsb.exe child process; lines go to tracker.ingest. on_exit(msg) fires if it dies by itself."""

    def __init__(self, tracker, gain, on_exit):
        self.tracker, self.gain, self.on_exit = tracker, gain, on_exit
        self.proc = self.task = None
        self.err = deque(maxlen=5)

    async def start(self):
        args = [os.path.join(BIN, "rtl_adsb.exe")] + ([] if self.gain == "auto" else ["-g", str(self.gain)])
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=BIN)
        self.task = asyncio.ensure_future(self._watch())

    async def _lines(self, stream, is_out):
        async for raw in stream:
            line = raw.decode(errors="replace").strip()
            if is_out and line.startswith("*"):
                self.tracker.ingest(line)
            elif line:
                self.err.append(line)

    async def _watch(self):
        await asyncio.gather(self._lines(self.proc.stdout, True), self._lines(self.proc.stderr, False))
        code = await self.proc.wait()
        self.on_exit(f"rtl_adsb exited ({code}): " + (self.err[-1] if self.err else "no output"))

    async def stop(self):
        if self.task:
            self.task.cancel()
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
