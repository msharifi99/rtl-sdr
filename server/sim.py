"""Simulator: synthetic IQ source (same interface as RealSource) and simulated aircraft."""
import math
import random
import time

import numpy as np
from scipy.signal import lfilter

from . import rds
from .dsp import AFS, FS, N

GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0,
         29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6]
NA = N * AFS // FS                    # audio samples per chunk (1920)
LUT_BITS = 14
LUT = np.exp(2j * np.pi * np.arange(1 << LUT_BITS) / (1 << LUT_BITS)).astype(np.complex64)
AR = np.arange(N) / FS


class Music:
    """Pentatonic chords + arpeggio, deterministic function of absolute audio sample index."""

    def __init__(self, seed):
        r = np.random.default_rng(seed)
        self.bpm = int(r.integers(88, 132))
        self.root = 110 * 2 ** (int(r.integers(0, 12)) / 12)
        self.prog = r.integers(0, 5, 8)
        self.mel = r.integers(0, 10, 32)
        self.rest = r.random(32) < 0.25

    def f(self, deg):
        return self.root * 2 ** (([0, 2, 4, 7, 9][deg % 5] + 12 * (deg // 5)) / 12)

    def render(self, a0, n):
        t = (a0 + np.arange(n)) / AFS
        beat = self.bpm / 60
        out = np.zeros(n)
        for s in range(int(t[0] * beat * 2) - 1, int(t[-1] * beat * 2) + 1):      # eighth-note melody
            if s < 0 or self.rest[s % 32]:
                continue
            tau = t - s / (2 * beat)
            m = (tau >= 0) & (tau < 0.6)
            f = self.f(int(self.mel[s % 32]) + 5)
            out += 0.35 * m * np.minimum(tau / 0.01, 1) * np.exp(-tau * 6) * (
                np.sin(2 * np.pi * f * tau) + 0.3 * np.sin(4 * np.pi * f * tau))
        for c in range(int(t[0] * beat / 4) - 1, int(t[-1] * beat / 4) + 1):      # chord per 4 beats
            if c < 0:
                continue
            tau = t - c * 4 / beat
            m = (tau >= 0) & (tau < 4 / beat)
            env = m * np.minimum(tau / 0.05, 1) * np.minimum((4 / beat - tau) / 0.05, 1)
            d = int(self.prog[c % 8])
            for k in (0, 2, 4):
                out += 0.16 * env * np.sin(2 * np.pi * self.f(d + k) * t)
        return out


def voice(a0, n):
    """Speech-ish: vibrato'd harmonic buzz gated by a syllable envelope."""
    t = (a0 + np.arange(n)) / AFS
    ph = 130 * t - 18 / (2 * np.pi * 0.7) * np.cos(2 * np.pi * 0.7 * t)
    tone = sum(np.sin(2 * np.pi * k * ph) / k for k in range(1, 9))
    syll = np.clip(np.sin(2 * np.pi * 3.7 * t) + 0.6 * np.sin(2 * np.pi * 1.3 * t + 1), 0, 1)
    return 0.25 * tone * syll


FORMANTS = [(700, 1100, 2600), (500, 1500, 2500), (300, 2200, 3000), (400, 800, 2500), (600, 1700, 2600)]


def speech(seed, secs=24):
    """Speech-like 48 kHz audio loop: buzzy syllables shaped by vowel formants, grouped into words with pauses."""
    r = np.random.default_rng(seed)
    out = np.zeros(secs * AFS)
    pos = 0
    while pos < len(out) - AFS // 2:
        for _ in range(int(r.integers(2, 6))):
            n = int(r.uniform(0.12, 0.28) * AFS)
            t = np.arange(n) / AFS
            f0 = r.uniform(95, 170) * (1 + 0.08 * np.sin(2 * np.pi * 3 * t))
            y = (np.mod(np.cumsum(f0) / AFS, 1) - 0.5) * 2                     # sawtooth buzz
            for f in FORMANTS[int(r.integers(len(FORMANTS)))]:
                rr = np.exp(-np.pi * 100 / AFS)
                y = lfilter([1 - rr], [1, -2 * rr * np.cos(2 * np.pi * f / AFS), rr * rr], y)
            if pos >= len(out):
                break
            end = min(pos + n, len(out))
            out[pos:end] += (y * np.abs(np.sin(np.pi * t / t[-1])) ** 1.5)[:end - pos]
            pos += n
        pos += int(r.uniform(0.15, 0.5) * AFS)
    return np.clip(out * 0.25 / (out.std() + 1e-9), -0.9, 0.9)


class Tx:
    def __init__(self, hz, amp, kind, seed=0, rds_info=None, ppm=0.0):
        self.hz, self.amp, self.kind = hz, amp, kind
        self.rds_bits = rds.make_bits(*rds_info) if rds_info else None
        self.ppm = ppm
        if kind == "am":                          # bursty voice: 2-8 s transmissions separated by gaps
            r = np.random.default_rng(seed)
            t, st, en = r.uniform(0, 6), [], []
            while t < 7200:
                d = r.uniform(2, 8)
                st.append(t); en.append(t + d)
                t += d + r.uniform(1.5, 12)
            self.st, self.en, self.speech = np.array(st), np.array(en), speech(seed)
        self.music = Music(seed) if kind == "fm" else None
        self.seed = seed
        self.phase = 0.0         # cycles; modulation integral carried across chunks
        self.carr = 0.0

    def on(self, chunk):         # nfm/am voice nets key up in bursts
        if self.kind in ("fm", "cw"):
            return True
        if self.kind == "am":
            t = chunk * N / FS
            i = np.searchsorted(self.st, t, "right") - 1
            return i >= 0 and t < self.en[i]
        slot = chunk * N / FS // 3
        return random.Random(self.seed * 7919 + int(slot)).random() < 0.45

    def iq(self, center, chunk, gain):
        foff = self.hz - center
        if abs(foff) > FS / 2 - 50e3 or not self.on(chunk):
            return None
        a0 = chunk * NA
        mod = 0.0
        amp = self.amp * gain
        if self.kind == "fm":
            au = np.clip(self.music.render(a0, NA), -1, 1)
            tm = (a0 + np.arange(NA * 5) / 5) / AFS
            mpx = 0.8 * np.repeat(au, 5) + 0.09 * np.sin(2 * np.pi * 19e3 * tm)
            if self.rds_bits is not None:
                mpx += 0.05 * rds.wave(self.rds_bits, chunk * NA * 5, NA * 5, self.ppm)
            cyc = np.concatenate(([0.0], np.cumsum(75e3 * mpx / 240e3)))
            mod = np.interp(np.arange(N) / 10, np.arange(len(cyc)), cyc) + self.phase
            self.phase = (self.phase + cyc[-1]) % 1.0
        elif self.kind == "nfm":
            cyc = np.concatenate(([0.0], np.cumsum(2.5e3 * voice(a0, NA) / AFS)))
            mod = np.interp(np.arange(N) * AFS / FS, np.arange(len(cyc)), cyc) + self.phase
            self.phase = (self.phase + cyc[-1]) % 1.0
        cyc_t = self.carr + foff * AR + mod
        s = LUT[np.floor(cyc_t * (1 << LUT_BITS)).astype(np.int64) & ((1 << LUT_BITS) - 1)]
        self.carr = (self.carr + foff * N / FS) % 1.0
        if self.kind == "am":
            i = np.searchsorted(self.st, chunk * N / FS, "right") - 1
            au = self.speech[(a0 + i * 54321 + np.arange(NA + 1)) % len(self.speech)]
            s = s * (1 + 0.8 * np.interp(np.arange(N) * AFS / FS, np.arange(NA + 1), au)).astype(np.float32)
        return s * np.float32(amp)


def build_world():
    r = random.Random(11)
    w = []
    names = ["AETHER FM", "SIM RADIO", "DEMO 100", "NOVA SIM", "PULSE FM", "ECHO 102", "DELTA FM", "TEST 101"]
    for k in range(0, 104):                       # FM broadcast raster 87.7 .. 108.5, ~half occupied
        mhz = 87.7 + 0.2 * k
        strong = {100.3: .22, 99.9: .12, 100.7: .06, 99.5: .09}.get(round(mhz, 1))
        if strong or r.random() < 0.5:
            amp = strong or 10 ** (r.uniform(-2.9, -1.2))
            ps = r.choice(names) if strong or r.random() < 0.7 else None
            info = (0x8000 + k, ps, f"{ps} - simulated broadcast. Now playing: Pentatonic Study No. {k}") if ps else None
            w.append(Tx(round(mhz, 1) * 1e6, amp, "fm", k, info))
    for i, ch in enumerate((1, 4, 9, 13)):        # PMR446 voice nets
        w.append(Tx(446.00625e6 + 12.5e3 * ch, 0.02 + 0.015 * i, "nfm", 100 + i))
    air = {118.275: 0.0030, 119.055: 0.0012, 119.225: 0.0020, 118.900: 0.0022, 119.700: 0.0016, 120.275: 0.0020, 120.500: 0.0015, 121.205: 0.0025, 123.450: 0.0010,
           124.325: 0.0018, 125.745: 0.0035, 126.675: 0.0028, 128.150: 0.0012, 130.800: 0.0016, 132.100: 0.0010}
    for i, (mhz, amp) in enumerate(air.items()):    # airband voice: AM, bursty
        w.append(Tx(mhz * 1e6, amp, "am", 200 + i))
    w.append(Tx(127.075e6, 0.002, "cw", 0))
    w.append(Tx(119.5e6, 0.002, "cw", 0))        # steady carrier (birdie / ATIS-like)
    for mhz in (99.35, 101.62, 446.2, 433.92):    # narrow carriers
        w.append(Tx(mhz * 1e6, 0.01, "cw", 0))
    return w


class SimSource:
    name = "Simulator"
    demo = True
    gains = GAINS

    def __init__(self, center_hz, gain):
        self.center, self.gain = center_hz, float(gain)
        self.world = build_world()
        self.rng = np.random.default_rng(3)
        self.noise = self.rng.standard_normal((1 << 20, 2)).astype(np.float32)   # reused with random offsets
        self.chunk = 0
        self.t = time.monotonic()

    def retune(self, hz):
        self.center = hz

    def set_gain(self, gain):
        self.gain = float(gain)

    def read(self):
        self.t += N / FS
        time.sleep(max(0, self.t - time.monotonic()))
        if time.monotonic() - self.t > 0.5:
            self.t = time.monotonic()
        g = 10 ** ((self.gain - 28) / 20)
        x = np.zeros(N, np.complex64)
        for tx in self.world:
            s = tx.iq(self.center, self.chunk, g)
            if s is not None:
                x += s
        self.chunk += 1
        o = int(self.rng.integers(0, (1 << 20) - N))
        nz = self.noise[o:o + N]
        x += (nz[:, 0] + 1j * nz[:, 1]).astype(np.complex64) * np.float32(0.002 * g)
        iq = x.view(np.float32)
        return np.clip(np.rint(iq * 127.5 + 127.5), 0, 255).astype(np.uint8)

    def close(self):
        pass


# ---- aircraft ----

AIRLINES = ["KLM", "TRA", "EZY", "RYR", "DLH", "BAW", "AFR", "UAL", "DAL", "SAS", "VLG", "WZZ", "TUI", "LOT", "FIN", "THY",
            "IBE", "SWR", "AUA", "EIN", "NAX", "CFG", "UAE", "QTR"]
HOME = (52.3086, 4.7639)


def _destination(lat, lon, brg, km):
    b = math.radians(brg)
    return lat + km * math.cos(b) / 111.19, lon + km * math.sin(b) / (111.19 * math.cos(math.radians(lat)))


class SimAc:
    def __init__(self, rx, kind=None):
        r = random
        self.kind = kind or r.choice(["cruise"] * 3 + ["arr", "dep"])
        self.icao = "%06X" % r.choice([r.randrange(0x484000, 0x485000), r.randrange(0x3C0000, 0x3C8000),
                                       r.randrange(0x400000, 0x410000), r.randrange(0xA00000, 0xA40000)])
        self.callsign = r.choice(AIRLINES) + str(r.randrange(1, 9999)) + r.choice(["", "", "A", "B", "K"])
        self.squawk = "".join(str(r.randrange(8)) for _ in range(4))
        self.cat = r.choice(["A3", "A3", "A3", "A5", "A2"])
        self.rssi = r.uniform(-30, -10)
        if self.kind == "cruise":
            self.lat, self.lon = _destination(*rx, r.uniform(0, 360), r.uniform(20, 260))
            self.trk = r.uniform(0, 360)
            self.alt = r.uniform(24000, 39000)
            self.gs = r.uniform(420, 490)
            self.vr = 0
        elif self.kind == "arr":
            brg = r.uniform(0, 360)
            self.lat, self.lon = _destination(*rx, brg, r.uniform(50, 90))
            self.trk = (brg + 180 + r.uniform(-8, 8)) % 360
            self.alt, self.gs, self.vr = r.uniform(7000, 12000), r.uniform(220, 280), -r.uniform(1200, 2200)
        else:
            self.lat, self.lon = _destination(*rx, r.uniform(0, 360), r.uniform(0.5, 4))
            self.trk = r.uniform(0, 360)
            self.alt, self.gs, self.vr = r.uniform(300, 1500), r.uniform(150, 200), r.uniform(1800, 3000)
        self.turn = r.uniform(-0.15, 0.15) if self.kind == "cruise" else 0.0
        self.alive = True

    def step(self, dt, rx):
        self.trk = (self.trk + self.turn * dt) % 360
        self.lat, self.lon = _destination(self.lat, self.lon, self.trk, self.gs * 1.852 / 3600 * dt)
        self.alt += self.vr / 60 * dt
        if self.kind == "dep":
            self.gs = min(self.gs + 2 * dt, 330)
            if self.alt > 32000:
                self.kind, self.vr = "cruise", 0
        d = math.hypot((self.lat - rx[0]) * 111.19, (self.lon - rx[1]) * 111.19 * math.cos(math.radians(rx[0])))
        if self.kind == "arr" and (self.alt < 2000 or d < 3):
            self.alive = False
        self.alive = self.alive and d < 280


class SimSky:
    def __init__(self, tracker, target=20):
        self.tr, self.target, self.acs, self.rx, self.t = tracker, target, [], None, None

    def tick(self, rx):
        rx = rx or HOME
        now = time.time()
        if self.rx != rx:
            self.rx, self.acs, self.t = rx, [], now
            self.tr.ac.clear()
            self.tr.max_range = 0.0
        dt, self.t = now - (self.t or now), now
        for a in self.acs:
            a.step(dt, rx)
        self.acs = [a for a in self.acs if a.alive]
        first = not self.acs
        while len(self.acs) < self.target and (first or random.random() < (1 if len(self.acs) < 12 else 0.05)):
            self.acs.append(SimAc(rx))
        for a in self.acs:
            n = random.randint(3, 6)
            self.tr.update(a.icao, now, callsign=a.callsign, lat=a.lat, lon=a.lon, alt=int(a.alt // 25 * 25),
                           gs=round(a.gs), trk=round(a.trk, 1), vr=int(a.vr // 64 * 64), squawk=a.squawk,
                           cat=a.cat, rssi=round(a.rssi + random.uniform(-2, 2), 1), nmsg=n)
