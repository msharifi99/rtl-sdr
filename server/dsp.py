"""Radio DSP: one uint8 IQ chunk in -> spectrum row, 48 kHz audio, signal level out.

All filter/phase state is kept across chunks, so chunk boundaries are click-free.
"""
import functools
import time

import numpy as np
from scipy.fft import fft, irfft, rfft
from scipy.signal import firwin, kaiserord, lfilter, upfirdn

from .rds import Rds

FS = 2_400_000
N = 96_000            # samples per chunk: 40 ms -> 25 fps, 1920 audio samples
NFFT = 2048
AFS = 48_000
STEP = FS // N        # 25 Hz: offsets on this grid make the mixer exactly periodic per chunk
BW = {"wfm": 200e3, "nfm": 12.5e3, "am": 10e3}
WIN = np.hanning(NFFT).astype(np.float32)
WIN_SUM, WIN_SQ = WIN.sum(), (WIN ** 2).sum()
NSEG = N // NFFT
RDS_LO = np.exp(-2j * np.pi * 57e3 * np.arange(N // 10) / 240e3).astype(np.complex64)   # 80-sample period: chunk-periodic


@functools.cache
def lowpass(fs, fpass, fstop, atten=60):
    n, beta = kaiserord(atten, (fstop - fpass) / (fs / 2))
    return firwin(n | 1, (fpass + fstop) / 2, window=("kaiser", beta), fs=fs).astype(np.float32)


class Decim:
    """Stateful polyphase FIR decimator over axis 0; input length must be a multiple of m."""

    def __init__(self, taps, m):
        self.m = m
        self.hn = -(-(len(taps) - 1) // m) * m          # history length, multiple of m
        self.h = np.zeros(self.hn + 1, np.float32)
        self.h[:len(taps)] = taps
        self.hist = None

    def __call__(self, x):
        if self.hist is None:
            self.hist = np.zeros((self.hn,) + x.shape[1:], np.float32)
        xe = np.concatenate((self.hist, x))
        self.hist = xe[-self.hn:]
        y = upfirdn(self.h, xe, 1, self.m, axis=0)
        k = self.hn // self.m
        return y[k:k + len(x) // self.m]


def cplx(x):
    return np.ascontiguousarray(x).view(np.complex64).ravel()


def pairs(z):
    return z.view(np.float32).reshape(-1, 2)


class Denoise:
    """Voice noise reduction at 48 kHz: a decision-directed Wiener gain per 50 Hz bin. The noise spectrum is learned
    from the bins where speech is improbable (Gerkmann & Hendriks 2012), so it needs no silent lead-in.
    shortcut: voice only, a steady tone is learned as noise; bypass it if CW or data audio is ever wanted."""

    HOP = AFS // 100
    WIN = np.sqrt(np.hanning(2 * HOP + 1)[:-1])
    XI = 10 ** 1.5                  # speech is assumed 15 dB above the noise when present
    FLOOR = 0.1                     # -20 dB: residual hiss, total silence between words sounds broken

    def __init__(self):
        self.x, self.y = np.zeros(self.HOP), np.zeros(self.HOP)
        self.reset()

    def reset(self):
        """Learn the noise from scratch: every transmission has its own."""
        self.lam, self.s, self.pm, self.voice = None, 0.0, 0.5, False

    def __call__(self, a):
        b = np.concatenate((self.x, a)).reshape(-1, self.HOP)
        self.x = b[-1]
        X = rfft(np.hstack((b[:-1], b[1:])) * self.WIN, axis=1)
        PP = X.real ** 2 + X.imag ** 2 + 1e-12
        if self.lam is None:                       # quietest frame, so the carrier's onset does not count as noise
            lam = PP[1:].min(0) * (len(PP) - 1)                            # min of n frames is n times too low
            self.lam = np.convolve(lam, np.ones(9) / 9, "same")            # a bin guessed too low would chirp
        out = []
        s = lam = 0.0
        for F, P in zip(X, PP):
            p = 1 / (1 + (1 + self.XI) * np.exp(-np.minimum(P / self.lam, 99) * self.XI / (1 + self.XI)))
            self.pm = 0.9 * self.pm + 0.1 * p
            p = np.where(self.pm > 0.99, np.minimum(p, 0.99), p)           # never lock onto a wrong estimate
            self.lam = 0.8 * self.lam + 0.2 * (p * self.lam + (1 - p) * P)
            xi = 0.98 * self.s / self.lam + 0.02 * np.maximum(P / self.lam - 1, 0)
            G = np.maximum(xi / (1 + xi), self.FLOOR)
            self.s = G ** 2 * P
            y = irfft(F * G) * self.WIN
            out.append(self.y + y[:self.HOP])
            self.y = y[self.HOP:]
            s, lam = s + self.s.sum(), lam + self.lam.sum()
        self.voice = bool(s > lam)
        return np.concatenate(out).astype(np.float32)


class Radio:
    def __init__(self):
        self.scan = None                   # Scanner when ATC scan is on
        self.configure(100e6, 100.3e6, "wfm", -100)

    def configure(self, center_hz, tuned_hz, demod, squelch_db):
        self.center, self.tuned, self.demod, self.squelch = center_hz, tuned_hz, demod, squelch_db
        off = round((tuned_hz - center_hz) / STEP) * STEP
        self.rot = np.exp(-2j * np.pi * off * np.arange(N) / FS).astype(np.complex64) if off else None
        self.a = Decim(lowpass(FS, 110e3, 380e3), 5)               # 2.4M -> 480k
        self.b = Decim(lowpass(FS // 5, 100e3, 140e3), 2)          # 480k -> 240k
        if demod == "wfm":
            self.audio_dec = Decim(lowpass(240e3, 15e3, 19e3), 5)  # also kills pilot and 38 kHz
            al = 1 - np.exp(-1 / (AFS * 50e-6))                    # 50 us de-emphasis
            self.deemph = ([al], [1, al - 1])
            self.zi = np.zeros(1)
            self.rds_dec = Decim(lowpass(240e3, 2.2e3, 4e3), 10)   # 57 kHz -> baseband, 24 kHz complex
            self.rds = Rds()
        else:
            fp, fs_ = (5.5e3, 9.5e3) if demod == "nfm" else (4.5e3, 8e3)
            self.c = Decim(lowpass(240e3, fp, fs_), 5)             # 240k -> 48k
            self.bp = firwin(127, [300, 3800], pass_zero=False, fs=AFS)
            self.zi = np.zeros(126 if demod == "nfm" else 1)       # nfm: bandpass FIR; am: DC blocker
            self.car = None
            self.nr = Denoise()
        self.last = np.complex64(1)
        self.fade = True
        self.gate, self.hang = 0.0, 9     # squelch starts closed
        self.acc = [0.0, 0.0, 0.0, 0]     # power sum, noise sum, pn, chunk count
        self.t_sig = time.monotonic()

    def process(self, raw):
        """raw: uint8 array of 2*N. Returns (spectrum u8 bytes, int16 audio bytes, signal dict|None, rds msgs)."""
        self.rds_out = []
        f = raw.astype(np.float32).reshape(N, 2)
        f -= f.mean(0)                 # RTL DC offset
        f *= 1 / 127.5
        z = cplx(f)
        spec, noise = self._spectrum(z)
        if self.scan:
            audio, msgs, sig = self.scan.process(z)
            pcm = None if audio is None else (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
            return spec, pcm, sig, msgs
        x = pairs(z * self.rot if self.rot is not None else z)
        x = self.b(self.a(x))
        z2 = cplx(x)
        if self.demod == "wfm":
            p = float(np.mean(z2.real ** 2 + z2.imag ** 2))
            audio = self._wfm(z2)
        else:
            x = self.c(x)
            z2 = cplx(x)
            p = float(np.mean(z2.real ** 2 + z2.imag ** 2))
            ramp = self._squelch(p, noise)
            audio = self.nr(self._nfm(z2) if self.demod == "nfm" else self._am(z2)) * ramp
        if self.fade:
            audio *= np.linspace(0, 1, len(audio), dtype=np.float32)
            self.fade = False
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
        return spec, pcm, self._signal(p, noise), self.rds_out

    def _spectrum(self, z):
        seg = z[:NSEG * NFFT].reshape(NSEG, NFFT)
        X = fft((seg - seg.mean(1, keepdims=True)) * WIN, axis=1)    # per-segment DC removal
        p = np.fft.fftshift((X.real ** 2 + X.imag ** 2).mean(0))
        c = NFFT // 2
        p[c - 1:c + 2] = (p[c - 2] + p[c + 2]) / 2                 # hide what is left of the RTL DC spike
        db = 10 * np.log10(p / WIN_SUM ** 2 + 1e-20)               # tone-referenced dBFS
        u8 = np.clip(np.rint((db + 120) * 2), 0, 255).astype(np.uint8).tobytes()
        pn = np.percentile(p[205:1843], 10) / (NFFT * WIN_SQ)      # noise power per bin
        return u8, pn * BW[self.demod] / (FS / NFFT)

    def _signal(self, p, noise):
        a = self.acc
        a[0] += p; a[1] += noise; a[3] += 1
        if time.monotonic() - self.t_sig < 0.1:
            return None
        p, noise = a[0] / a[3], a[1] / a[3]
        self.acc = [0.0, 0.0, 0.0, 0]
        self.t_sig = time.monotonic()
        snr = 10 * np.log10(max(p / noise - 1, 1))   # >= 0 dB
        return {"type": "signal", "level_db": round(10 * np.log10(p + 1e-12), 1), "snr_db": round(float(snr), 1)}

    def _disc(self, z):
        zz = np.concatenate(([self.last], z))
        self.last = z[-1]
        return np.angle(zz[1:] * zz[:-1].conj())      # rad/sample

    def _wfm(self, z):
        d = self._disc(z) * np.float32(240e3 / (2 * np.pi * 75e3))   # +-75 kHz -> +-1
        d = d.astype(np.float32)
        b = self.rds_dec(pairs(d * RDS_LO))
        self.rds_out = self.rds.feed(cplx(b).astype(np.complex128))
        a = self.audio_dec(d)
        a, self.zi = lfilter(*self.deemph, a, zi=self.zi)
        return (a * 0.9).astype(np.float32)

    def _nfm(self, z):
        d = (self._disc(z) * np.float32(AFS / (2 * np.pi * 3e3))).astype(np.float32)   # 3 kHz dev = full scale
        a, self.zi = lfilter(self.bp, 1.0, d, zi=self.zi)
        return (a * 0.8).astype(np.float32)

    def _am(self, z):
        env = np.abs(z)
        c = float(env.mean()) + 1e-9
        prev = c if self.car is None else self.car
        self.car = max(c, prev + 0.05 * (c - prev))                  # fast attack, slow release AGC
        a = env / np.linspace(prev, self.car, len(env), dtype=np.float32) - 1
        a, self.zi = lfilter([1.0, -1.0], [1.0, -0.995], a, zi=self.zi)
        return (a * 0.8).astype(np.float32)

    def _squelch(self, p, noise):
        auto = self.squelch <= -100                                  # open 8 dB above the noise, close at 5 dB
        ok = p > noise * (3 if self.gate else 6) if auto else 10 * np.log10(p + 1e-12) >= self.squelch
        self.hang = 0 if ok else self.hang + 1
        g = 0.0 if self.hang > (1 if auto else 3) else 1.0           # 40 / 120 ms hang
        if g > self.gate:
            self.nr.reset()
        ramp = np.linspace(self.gate, g, AFS // 25, dtype=np.float32)
        self.gate = g
        return ramp


class Agc:
    """Software gain: highest tuner gain at which the ADC is not clipping.
    Steps down at once when samples hit the rails, up only after ~4 s of clear headroom, and never
    back into a gain that just clipped for 30 s (hysteresis)."""

    CLIP = 0.0005           # fraction of samples at 0/255 that counts as clipping
    NEAR_RAIL = 115         # peak (of 127.5) that already counts as too hot
    HEADROOM = 100          # predicted peak allowed after a step up (gap to NEAR_RAIL = hysteresis)
    UP_CHUNKS, BAN_CHUNKS, SETTLE = 100, 750, 3

    def __init__(self, gains, start, up_chunks=None):
        self.gains = gains
        self.up_chunks = up_chunks or self.UP_CHUNKS
        self.i = min(range(len(gains)), key=lambda k: abs(gains[k] - start))
        self.reset()

    @property
    def gain(self):
        return self.gains[self.i]

    def reset(self):
        """After a retune the new band may be louder or quieter: re-evaluate from here."""
        self.hold, self.good, self.ban, self.n = self.SETTLE, 0, {}, 0

    def update(self, raw):
        """Feed one raw uint8 chunk. Returns the new gain in dB if it changed, else None."""
        self.n += 1
        if self.hold:
            self.hold -= 1
            return None
        clip = (np.count_nonzero(raw == 0) + np.count_nonzero(raw == 255)) / raw.size
        peak = max(int(raw.max()) - 127.5, 127.5 - int(raw.min()))
        if (clip > self.CLIP or peak > self.NEAR_RAIL) and self.i > 0:
            self.ban[self.i] = self.n + self.BAN_CHUNKS
            self.i = max(0, self.i - (3 if clip > 0.01 else 1))
            self.hold, self.good = self.SETTLE, 0
            return self.gain
        nxt = self.i + 1
        if nxt < len(self.gains) and self.ban.get(nxt, 0) <= self.n and clip == 0:
            if peak * 10 ** ((self.gains[nxt] - self.gain) / 20) < self.HEADROOM:
                self.good += 1
                if self.good >= self.up_chunks:
                    self.i, self.hold, self.good = nxt, self.SETTLE, 0
                    return self.gain
                return None
        self.good = 0
