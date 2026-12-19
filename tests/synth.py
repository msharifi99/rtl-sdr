"""Synthetic IQ helpers for DSP tests."""
import numpy as np
from server.dsp import FS, N


def chunks(kind, off_hz, tone=1000.0, n_chunks=10, amp=0.3, noise=0.003, seed=1):
    """Yield uint8 chunks: `kind` modulated by a tone at +off_hz from centre."""
    r = np.random.default_rng(seed)
    for c in range(n_chunks):
        t = (np.arange(N) + c * N) / FS
        m = np.sin(2 * np.pi * tone * t)
        if kind == "wfm":
            ph = (75e3 * 0.5 / tone) * -np.cos(2 * np.pi * tone * t)       # 37.5 kHz deviation
        elif kind == "nfm":
            ph = (2.5e3 / tone) * -np.cos(2 * np.pi * tone * t)
        if kind == "am":
            s = amp * (1 + 0.5 * m) * np.exp(2j * np.pi * off_hz * t)
        else:
            s = amp * np.exp(1j * (2 * np.pi * off_hz * t + ph))
        s = s + noise * (r.standard_normal(N) + 1j * r.standard_normal(N))
        iq = np.empty((N, 2), np.float32)
        iq[:, 0], iq[:, 1] = s.real, s.imag
        yield np.clip(np.rint(iq * 127.5 + 127.5), 0, 255).astype(np.uint8).ravel()
