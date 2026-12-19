"""ATC scan: watch many airband channels in one capture, play the active one (AM), report new carriers."""
import numpy as np
from scipy.fft import fft
from scipy.ndimage import median_filter
from scipy.signal import firwin, lfilter

from .dsp import AFS, FS, N, STEP, Decim, Denoise, cplx, lowpass, pairs

NB = 16384                       # FFT for channel power: 146 Hz bins
NSEG = N // NB
WIN = np.hanning(NB).astype(np.float32)
WSQ = float((WIN.astype(np.float64) ** 2).sum())
HALF = 3500.0                    # channel power is measured over carrier +-3.5 kHz (7 kHz AM bandwidth)
GRID = 25e3 / 3                  # airband 8.33 kHz grid, anchored at 118.000
CHUNK_S = N / FS
RISE, FALL = 0.012, 0.25         # noise floor: +0.3 dB/s up, fast down
WARM = 50                        # chunks before anything may be active
STEADY_S, BURST_S = 20.0, 0.5    # carrier on for longer than STEADY_S is a birdie/ATIS, not a burst
EXPIRE_S = 600


def icao(c):
    """ICAO name (Hz) of the 8.33 grid carrier nearest to c: 25 kHz channels keep their name (.x00/.x25/.x50/.x75),
    the other two carriers in each 25 kHz block are named +10 and +15 kHz."""
    n = int(round((c - 118e6) / GRID))
    return int(118e6 + n // 3 * 25e3 + (0, 10e3, 15e3)[n % 3])


class Floor:
    def __init__(self):
        self.v = None

    def update(self, db, ref):
        """ref: level of the surrounding spectrum. The floor is never below it, so static that rises everywhere
        (gain step, interference, a bad first estimate) does not look like a transmission."""
        if self.v is None:
            self.v = db.copy()
        else:
            self.v = np.where(db > self.v, np.minimum(self.v + RISE, db), self.v + FALL * (db - self.v))
        self.v = np.maximum(self.v, ref)
        return db - self.v


class AmChannel:
    """One AM voice channel from the 2.4 MS/s stream. Carrier-normalised envelope, then a slow voice AGC;
    the gate fades in/out over one chunk so starting or stopping never clicks."""

    def __init__(self, hz, center):
        off = round((hz - center) / STEP) * STEP
        self.rot = np.exp(-2j * np.pi * off * np.arange(N) / FS).astype(np.complex64)
        self.a, self.b = Decim(lowpass(FS, 110e3, 380e3), 5), Decim(lowpass(FS // 5, 100e3, 140e3), 2)
        self.c = Decim(lowpass(240e3, 3.6e3, 5.2e3), 5)
        self.bp = firwin(101, [300, 3400], pass_zero=False, fs=AFS)
        self.zbp, self.zdc = np.zeros(100), np.zeros(1)
        self.car = self.g = None
        self.gate = 0.0
        self.nr = Denoise()

    def process(self, z, want):
        env = np.abs(cplx(self.c(self.b(self.a(pairs(z * self.rot))))))
        c = float(env.mean()) + 1e-9
        prev = c if self.car is None else self.car
        self.car = max(c, prev + 0.05 * (c - prev))
        a = env / np.linspace(prev, self.car, len(env), dtype=np.float32) - 1
        a, self.zdc = lfilter([1.0, -1.0], [1.0, -0.995], a, zi=self.zdc)
        a, self.zbp = lfilter(self.bp, 1.0, a, zi=self.zbp)
        if want and not self.gate:
            self.nr.reset()
        a = self.nr(a)
        g0 = self.g
        if want and self.nr.voice:                 # voice AGC only learns from speech, or it would pump up the hiss in pauses
            des = float(np.clip(0.14 / max(float(np.sqrt(np.mean(a ** 2))), 0.02), 0.3, 12))
            self.g = des if g0 is None else g0 + (0.5 if des < g0 else 0.05) * (des - g0)
            g0 = self.g if g0 is None else g0
        elif g0 is None:
            g0 = self.g = 1.0
        out = np.tanh(a * np.linspace(g0, self.g, len(a), dtype=np.float32))
        out *= np.linspace(self.gate, float(want), len(a), dtype=np.float32)
        self.gate = float(want)
        return out.astype(np.float32)


class Scanner:
    def __init__(self, center, channels, lock_hz=None, muted=(), threshold_db=8.0, hang_s=1.5):
        self.center, self.thr, self.hang = center, float(threshold_db), float(hang_s)
        self.hz = [int(c) for c in channels]
        self.lock, self.muted = lock_hz and int(lock_hz), {int(m) for m in muted}
        self.ch_lo, self.ch_hi = self._bins(np.array(self.hz, float))
        n0 = int(np.ceil((center - 1.05e6 - 118e6) / GRID))
        n1 = int(np.floor((center + 1.05e6 - 118e6) / GRID))
        carr = 118e6 + np.arange(n0, n1 + 1) * GRID
        skip = np.abs(carr - center) < 12e3          # RTL DC spike
        skip |= (carr < 118e6) | (carr > 137e6)      # outside the airband: noise reference only
        for h in self.hz:
            skip |= np.abs(carr - h) < 5e3           # already a listed channel
        self.sl_hz, self.sl_skip = carr, skip
        self.sl_lo, self.sl_hi = self._bins(carr)
        self.ch_sl = np.abs(np.subtract.outer(self.hz, carr)).argmin(1)     # slot nearest to each channel
        self.chf, self.slf = Floor(), Floor()
        self.act = np.zeros(len(self.hz), bool)
        self.sact = np.zeros(len(carr), bool)
        self.run = np.zeros(len(carr), int)
        self.quiet = np.zeros(len(carr), int)
        self.steady = np.zeros(len(carr), bool)
        self.found = {}                              # slot -> dict(seen, last, snr, hz)
        self.play = self.chan = None
        self.last_act = 0.0
        self.lvl = self.snr = np.full(len(self.hz), -120.0)
        self.t, self.n, self.t_msg = 0.0, 0, 0.0

    def _bins(self, f):
        df = FS / NB
        b = lambda x: np.clip(np.rint((x - self.center) / df).astype(int) + NB // 2, 0, NB)
        return b(f - HALF), b(f + HALF)

    def shift(self, db):
        """Tuner gain changed by db: the noise floors move with it."""
        for f in (self.chf, self.slf):
            if f.v is not None:
                f.v = f.v + db

    def _active(self, was, snr, thr):
        return np.where(was, snr >= max(thr - 3, 3), snr >= thr) & (self.n > WARM)

    def process(self, z):
        """z: complex64 chunk (DC-removed). Returns (float32 audio | None, [json msgs], signal dict | None)."""
        seg = z[:NSEG * NB].reshape(NSEG, NB)
        X = fft((seg - seg.mean(1, keepdims=True)) * WIN, axis=1)
        cs = np.concatenate(([0.0], np.cumsum(np.fft.fftshift((X.real ** 2 + X.imag ** 2).mean(0, dtype=np.float64)) / (NB * WSQ))))
        self.t += CHUNK_S
        self.n += 1
        lvl = 10 * np.log10(cs[self.ch_hi] - cs[self.ch_lo] + 1e-15)
        slots = 10 * np.log10(cs[self.sl_hi] - cs[self.sl_lo] + 1e-15)
        ref = median_filter(slots, 61, mode="nearest")        # +-250 kHz: mostly empty slots, whatever is on the air
        self.snr = self.chf.update(lvl, ref[self.ch_sl])
        self.lvl = lvl if self.n == 1 else 0.5 * self.lvl + 0.5 * lvl
        self.act = self._active(self.act, self.snr, self.thr)
        self._discover(slots, ref)
        out = self._play(z)
        msgs, sig = [], None
        if self.t >= self.t_msg:
            self.t_msg = self.t + 0.1
            msgs.append(self._msg())
            if self.play is not None:
                i = self.hz.index(self.play)
                sig = {"type": "signal", "level_db": round(float(self.lvl[i]), 1), "snr_db": round(max(float(self.snr[i]), 0), 1)}
        return out, msgs, sig

    def _play(self, z):
        ok = [i for i, h in enumerate(self.hz) if self.act[i] and h not in self.muted and self.lock in (None, h)]
        cur = None if self.play is None else self.hz.index(self.play) if self.play in self.hz else None
        if cur is not None and self.act[cur]:
            self.last_act = self.t
        keep = cur is not None and self.hz[cur] not in self.muted and self.lock in (None, self.hz[cur]) \
            and (self.act[cur] or self.t - self.last_act < self.hang)
        want = self.play if keep else (self.hz[max(ok, key=lambda i: self.snr[i])] if ok else None)
        out = None
        if want != self.play:
            if self.chan:                            # old channel fades out over this chunk; the new one fades in next
                out = self.chan.process(z, 0)
            self.chan = AmChannel(want, self.center) if want is not None else None
            self.play, self.last_act = want, self.t
            return out
        if self.chan:
            out = self.chan.process(z, bool(self.act[self.hz.index(self.play)]))
        return out

    def _discover(self, lvl, ref):
        snr = self.slf.update(lvl, ref)
        a = self._active(self.sact, snr, self.thr + 3)       # unlisted carriers must be clearly there
        left = np.concatenate(([-99.0], snr[:-1]))
        right = np.concatenate((snr[1:], [-99.0]))
        a &= (snr >= left) & (snr > right) & ~self.sl_skip & ~self.steady      # keep only the local peak
        self.sact = a
        self.run = np.where(a, self.run + 1, 0)
        self.quiet = np.where(a, 0, self.quiet + 1)
        self.steady &= ~(self.quiet > 50)
        for k in np.flatnonzero(self.run == int(BURST_S / CHUNK_S)):
            d = self.found.setdefault(int(k), {"seen": 0, "hz": icao(self.sl_hz[k])})
            d["seen"] += 1
        for k in np.flatnonzero(self.run >= int(BURST_S / CHUNK_S)):
            d = self.found[int(k)]
            d["last"], d["snr"] = self.t, float(snr[k])
        for k in np.flatnonzero(self.run > int(STEADY_S / CHUNK_S)):
            self.steady[k] = True
            self.found.pop(int(k), None)
        for k in [k for k, d in self.found.items() if self.t - d["last"] > EXPIRE_S]:
            del self.found[k]

    def _msg(self):
        found = sorted(self.found.values(), key=lambda d: -d["last"])[:12]
        return {"type": "channels", "playing_hz": self.play,
                "channels": [{"hz": h, "level_db": round(float(self.lvl[i]), 1), "snr_db": round(max(float(self.snr[i]), 0), 1),
                              "active": bool(self.act[i])} for i, h in enumerate(self.hz)],
                "discovered": [{"hz": d["hz"], "snr_db": round(d["snr"], 1), "seen": d["seen"]} for d in found]}
