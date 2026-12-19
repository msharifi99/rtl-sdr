"""Meteor-M weather satellites: pass prediction (SGP4) and recording + decoding through SatDump."""
import asyncio
import json
import logging
import os
import shutil
import socket
import time
from pathlib import Path

import aiohttp
import numpy as np
from sgp4.api import Satrec

from .device import BIN, probe_error

log = logging.getLogger("aether")
SATDUMP = os.path.join(BIN, "satdump", "satdump.exe")
CAPTURES = Path(BIN).parent / "captures"
SATS = {59051: "Meteor-M N2-4", 57166: "Meteor-M N2-3"}
CHANNELS = (137.9e6, 137.1e6)                     # usual, backup
PIPELINES = {"72k": "meteor_m2-x_lrpt", "80k": "meteor_m2-x_lrpt_80k"}
TLE_URL = "https://celestrak.org/NORAD/elements/gp.php?NAME=METEOR-M2&FORMAT=TLE"
TLE_MAX_AGE, TLE_RETRY = 12 * 3600, 600           # s (CelesTrak asks for at most one download per 2 h)
HOURS = 48
STEP = 5.0                                        # s between samples when searching for passes
NO_SATDUMP = r"SatDump is not installed: unzip its Windows portable build into bin\satdump (see README)."


def parse_tle(text):
    """{norad: Satrec} for the satellites we know, from 3-line element text."""
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]      # CRLF text saved on Windows gains blank lines
    out = {}
    for a, b in zip(lines, lines[1:]):
        if a.startswith("1 ") and b.startswith("2 ") and a[2:7] == b[2:7] and a[2:7].strip().isdigit():
            n = int(a[2:7])
            if n in SATS:
                out[n] = Satrec.twoline2rv(a, b)
    return out


def look(sat, loc, t):
    """Azimuth and elevation in degrees of `sat` seen from loc=(lat, lon) at unix times t."""
    t = np.atleast_1d(np.asarray(t, float))
    jd, fr = np.floor(t / 86400) + 2440587.5, (t % 86400) / 86400
    _, r, _ = sat.sgp4_array(jd, fr)
    g = np.radians((280.46061837 + 360.98564736629 * (jd - 2451545.0 + fr)) % 360)      # Earth's rotation
    lat, lon = np.radians(loc)
    e2 = 0.00669437999014                                                              # WGS84
    n = 6378.137 / np.sqrt(1 - e2 * np.sin(lat) ** 2)
    dx = r[:, 0] * np.cos(g) + r[:, 1] * np.sin(g) - n * np.cos(lat) * np.cos(lon)
    dy = r[:, 1] * np.cos(g) - r[:, 0] * np.sin(g) - n * np.cos(lat) * np.sin(lon)
    dz = r[:, 2] - n * (1 - e2) * np.sin(lat)
    h = np.cos(lon) * dx + np.sin(lon) * dy
    east = np.cos(lon) * dy - np.sin(lon) * dx
    north = np.cos(lat) * dz - np.sin(lat) * h
    up = np.cos(lat) * h + np.sin(lat) * dz
    return np.degrees(np.arctan2(east, north)) % 360, np.degrees(np.arctan2(up, np.hypot(east, north)))


def find_passes(sats, loc, now, hours=HOURS):
    """Passes above the horizon that end after `now`, soonest first."""
    t = np.arange(now - 1800, now + hours * 3600, STEP)       # start early: a pass may be in progress
    out = []
    for n, sat in sats.items():
        az, el = look(sat, loc, t)
        edge = np.diff((el > 0).astype(int))
        ups, downs = np.flatnonzero(edge == 1), np.flatnonzero(edge == -1)
        for i in ups:
            j = downs[downs > i]
            if not len(j) or t[j[0]] < now:
                continue
            j = j[0]
            cross = lambda k: t[k] + STEP * el[k] / (el[k] - el[k + 1])
            out.append({"norad": n, "sat": SATS[n], "aos": round(cross(i)), "los": round(cross(j)),
                        "max_el": round(float(el[i:j + 2].max())), "az_aos": round(float(az[i])), "az_los": round(float(az[j]))})
    return sorted(out, key=lambda p: p["aos"])


def save_info(d, info):
    """Write a recording's aether.json in one step, so a crash cannot leave half a file."""
    tmp = d / "aether.tmp"
    tmp.write_text(json.dumps(info), "utf-8")
    tmp.replace(d / "aether.json")


def cadu_of(d, rate):
    """The received data of a recording, or None if there is none."""
    f = d / (PIPELINES[rate] + ".cadu")
    return f if f.exists() and f.stat().st_size else None


def captures():
    """Finished and pending recordings on disk, newest first."""
    out = []
    for f in CAPTURES.glob("*/aether.json"):
        try:
            info = json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        # colour composites first, then the raw channels
        img = sorted(f.parent.rglob("*.png"), key=lambda p: ("rgb" not in p.name.lower(), p.name))
        out.append({**info, "id": f.parent.name, "images": [p.relative_to(CAPTURES).as_posix() for p in img]})
    return sorted(out, key=lambda c: c["id"], reverse=True)


class Sat:
    """Ticked once a second in sat mode: keeps orbits fresh, records passes, decodes them afterwards."""

    def __init__(self, on_fail, source=("--source", "rtlsdr")):
        self.on_fail, self.source = on_fail, list(source)
        self.auto, self.min_el, self.hz, self.rate = True, 15, CHANNELS[0], "72k"
        self.sats, self.tle_t, self.tle_try, self.tle_task = {}, 0.0, 0.0, None
        self.passes, self.key = [], None
        self.error = None
        self.rec = self.rec_task = None
        self.quit = asyncio.Event()
        self.skip_until = 0                       # unix time: no automatic recording before this
        self.decoding = {}                        # capture id -> task
        self.caps = captures()
        self.resumed = False

    def resume(self):
        """Decode recordings that a crash or power cut interrupted."""
        for c in self.caps:
            if not c.get("decoded") and cadu_of(CAPTURES / c["id"], c["rate"]):
                self._start_decode(CAPTURES / c["id"], c["rate"])

    def _start_decode(self, d, rate):
        self.decoding[d.name] = asyncio.ensure_future(self._decode(d, rate))

    # ---- orbits ----
    async def _fetch_tle(self):
        f = CAPTURES / "tle.txt"
        try:
            if not self.sats and f.exists():
                self.sats, self.tle_t = parse_tle(f.read_text("utf-8")), f.stat().st_mtime
            if time.time() - self.tle_t < TLE_MAX_AGE and self.sats:
                return
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s, s.get(TLE_URL) as r:
                r.raise_for_status()
                text = await r.text()
            sats = parse_tle(text)
            if not sats:
                raise ValueError("no Meteor orbits in the reply")
            f.write_text(text, "utf-8")
            self.sats, self.tle_t = {**self.sats, **sats}, time.time()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            log.warning("orbit data: %s", e)      # old orbits stay usable for a week or two

    async def tick(self, loc, can_record, gain):
        now = time.time()
        if not self.resumed and os.path.exists(SATDUMP):
            self.resumed = True
            self.resume()
        if now - self.tle_t > TLE_MAX_AGE and now - self.tle_try > (TLE_RETRY if self.sats else 60):
            self.tle_try = now
            self.tle_task = asyncio.ensure_future(self._fetch_tle())
        key = (loc, self.tle_t, int(now / 600))
        if key != self.key:
            self.passes, self.key = find_passes(self.sats, loc, now) if loc else [], key
        self.passes = [p for p in self.passes if p["los"] > now]
        if self.auto and can_record and not self.rec_task and now >= self.skip_until and os.path.exists(SATDUMP):
            for p in self.passes:
                if p["aos"] <= now < p["los"] - 60 and p["max_el"] >= self.min_el:
                    self.start(p, gain)
                    break
        if self.rec:
            self.rec["el"] = round(float(look(self.sats[self.rec["norad"]], loc, now)[1][0])) if loc else None

    # ---- recording ----
    def start(self, p, gain):
        self.quit.clear()
        self.error = None
        name = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "_" + p["sat"].replace(" ", "-")
        self.rec = {**p, "id": name, "started": round(time.time()), "hz": self.hz, "rate": self.rate, "snr": None, "best_snr": None,
                    "lock": False, "locked_s": 0}
        self.rec_task = asyncio.ensure_future(self._record(gain))

    async def stop(self):
        """Free the dongle. Whatever was received so far is still decoded."""
        self.quit.set()
        if self.rec_task:
            await asyncio.wait({self.rec_task})

    async def skip(self):
        """User pressed stop: leave the rest of this pass alone."""
        if self.rec:
            self.skip_until = self.rec["los"]
            await self.stop()

    async def _record(self, gain):
        rec = self.rec
        d = CAPTURES / rec["id"]
        info = lambda: {k: rec[k] for k in ("sat", "started", "max_el", "hz", "rate", "best_snr", "locked_s")}
        try:
            d.mkdir(parents=True)
            save_info(d, info())                  # from here on a crash cannot lose the recording
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            code = await self._run(d, "live", PIPELINES[rec["rate"]], str(d), *self.source, "--samplerate", "1e6",
                                   "--frequency", str(int(rec["hz"])), "--gain", str(gain), "--http_server", f"127.0.0.1:{port}",
                                   "--timeout", str(max(1, int(rec["los"] - time.time()))), stats=port)
            if code and not self.quit.is_set():
                err = await asyncio.to_thread(probe_error)
                if err:
                    self.on_fail(err)
                else:
                    self.skip_until = rec["los"]
                    self.error = f"SatDump stopped early (code {code}), see {d / 'satdump.log'}"
            if time.time() - rec["started"] < 30 and not cadu_of(d, rec["rate"]):
                shutil.rmtree(d, ignore_errors=True)            # nothing happened: do not list it
                return
            save_info(d, info())
            if cadu_of(d, rec["rate"]):
                self._start_decode(d, rec["rate"])
            self.caps = captures()
        except Exception as e:
            log.exception("recording")
            self.error, self.skip_until = f"Recording failed: {e}", rec["los"]
        finally:
            self.rec = self.rec_task = None

    async def _decode(self, d, rate):
        try:
            code = await self._run(d, PIPELINES[rate], "cadu", str(cadu_of(d, rate)), str(d))
            save_info(d, {**json.loads((d / "aether.json").read_text("utf-8")), "decoded": True})
            if code:
                self.error = f"Decoding failed (code {code}), see {d / 'satdump.log'}"
        except OSError as e:
            self.error = f"Decoding failed: {e}"
        finally:
            del self.decoding[d.name]
            self.caps = captures()

    async def _run(self, d, *args, stats=None):
        """Run SatDump to the end (or until quit, when it has live stats). Returns its exit code."""
        with open(d / "satdump.log", "ab") as out:
            p = await asyncio.create_subprocess_exec(SATDUMP, *args, stdout=out, stderr=out, cwd=os.path.dirname(SATDUMP))
        if stats is None:
            return await p.wait()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as s:
                while p.returncode is None and not self.quit.is_set():
                    try:
                        async with s.get(f"http://127.0.0.1:{stats}/api") as r:
                            self._stats(json.loads(await r.text()))
                    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                        pass                      # not up yet, or already shutting down
                    try:
                        await asyncio.wait_for(self.quit.wait(), 1)
                    except asyncio.TimeoutError:
                        pass
        finally:
            if p.returncode is None:
                p.kill()
        return await p.wait()

    def _stats(self, j):
        rec = self.rec
        snr = (j.get("psk_demod") or {}).get("snr")
        rec["snr"] = None if snr is None else round(snr, 1)
        rec["best_snr"] = max(rec["best_snr"] or 0, rec["snr"] or 0)
        # 72k and 80k use different decoder modules, both report this flag
        rec["lock"] = any(m.get("deframer_lock") is True for m in j.values() if isinstance(m, dict))
        rec["locked_s"] += rec["lock"]

    def snapshot(self, loc):
        return {"type": "sat", "located": bool(loc), "orbits": bool(self.sats),
                "error": self.error if os.path.exists(SATDUMP) else NO_SATDUMP,
                "auto": self.auto, "min_el": self.min_el, "hz": int(self.hz), "rate": self.rate,
                "passes": self.passes, "rec": self.rec,
                "captures": [{**c, "decoding": c["id"] in self.decoding} for c in self.caps
                             if not self.rec or c["id"] != self.rec["id"]]}
