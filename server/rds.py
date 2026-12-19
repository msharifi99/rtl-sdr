"""RDS (57 kHz DBPSK, 1187.5 bit/s): decoder from 24 kHz complex baseband, plus a bit/waveform generator
used by the simulator and the tests."""
import numpy as np

BITRATE = 1187.5
G = 0x5B9                                         # x^10+x^8+x^7+x^5+x^4+x^3+1
OFFS = {"A": 0x0FC, "B": 0x198, "C": 0x168, "Cp": 0x350, "D": 0x1B4}
SYN = {v: k for k, v in OFFS.items()}             # syndrome of a clean block == its offset word
NEXT = {"A": ("B",), "B": ("C", "Cp"), "C": ("D",), "Cp": ("D",), "D": ("A",)}
POS = {"A": 0, "B": 1, "C": 2, "Cp": 2, "D": 3}


def _rem(x):
    for i in range(x.bit_length() - 1, 9, -1):
        if x >> i & 1:
            x ^= G << (i - 10)
    return x


_TAB = [[_rem(b << (8 * j)) for b in range(256)] for j in range(4)]   # syndrome is linear in the bits


def synd(w):
    return _TAB[0][w & 255] ^ _TAB[1][w >> 8 & 255] ^ _TAB[2][w >> 16 & 255] ^ _TAB[3][w >> 24]


def _ch(x):
    return chr(x) if 0x20 <= x < 0x7F else "?"


class Rds:
    """feed(complex 24 kHz baseband) -> list of {"type":"rds",...} dicts when pi/ps/rt change."""

    FS = 24000
    T = FS / BITRATE           # samples per bit (20.21): bit timing is fractional

    def __init__(self):
        self.buf, self.i0, self.tau = np.zeros(0, complex), 0, None
        self.prev = 0j
        self.reg = self.count = self.since = self.pos = self.chain = 0
        self.pend, self.synced, self.score, self.grp, self.nosync = None, False, 0.0, None, 0
        self.pi = self.pi_c = self.ps = self.ps_c = self.rt = None
        self.ps_cur, self.rt_buf, self.rt_ab, self.rt_age = [None] * 8, [None] * 64, None, 0

    # ---- bit timing + differential detection ----
    def _y(self, cs, x):
        """Biphase matched filter (first half minus second half) of the bit starting at fractional index x."""
        def S(v):
            i = np.maximum(v, 0).astype(int)
            f = np.maximum(v, 0) - i
            return cs[i] + f * (cs[i + 1] - cs[i])
        return 2 * S(x + self.T / 2) - S(x) - S(x + self.T)

    def feed(self, z):
        self.buf = np.concatenate((self.buf, z))
        cs = np.concatenate(([0j], np.cumsum(self.buf)))
        T = self.T
        if self.tau is None:
            if len(self.buf) < 3000:
                return []
            m = int((len(self.buf) - T - 3) // T)
            e = [np.sum(np.abs(self._y(cs, o + np.arange(m) * T)) ** 2) for o in range(20)]
            self.tau = self.i0 + int(np.argmax(e))
        tl = self.tau - self.i0
        n = int((len(self.buf) - 3 - tl - T) // T)
        if n <= 0:
            return []
        ts = tl + np.arange(n) * T
        y = self._y(cs, ts)
        early, late = np.abs(self._y(cs, ts - 1.5)).sum(), np.abs(self._y(cs, ts + 1.5)).sum()
        self.tau += n * T + 1.75 * (late - early) / (late + early + 1e-12)      # early/late gate
        ys = np.concatenate(([self.prev], y))
        bits = ((ys[1:] * ys[:-1].conj()).real < 0).tolist()                    # 1 = phase flip
        self.prev = y[-1]
        keep = int(self.tau - self.i0 - 4)
        if keep > 0:
            self.buf, self.i0 = self.buf[keep:], self.i0 + keep
        out = []
        for a in bits:
            self._push(a, out)
        self.nosync = 0 if self.synced else self.nosync + n
        if self.nosync > 8 * BITRATE:                                          # lost the clock: re-acquire
            self.buf, self.i0, self.tau, self.nosync = np.zeros(0, complex), 0, None, 0
        return out

    # ---- block sync ----
    def _push(self, a, out):
        self.reg = ((self.reg << 1) | a) & 0x3FFFFFF
        self.count += 1
        if not self.synced:
            k = SYN.get(synd(self.reg))
            if not k:
                return
            if self.pend and self.count - self.pend[0] == 26 and k in NEXT[self.pend[1]]:
                self.chain += 1
            else:
                self.chain = 1
            self.pend = (self.count, k)
            if self.chain >= 3:                       # three correctly ordered blocks in a row
                self.synced, self.since, self.score, self.grp = True, 0, 0.0, None
                self.pos = POS[k]
                self._block(k, out)
            return
        self.since += 1
        if self.since == 26:
            self.since = 0
            k = SYN.get(synd(self.reg))
            self.pos = (self.pos + 1) % 4
            ok = k is not None and POS[k] == self.pos
            self.score = self.score * 0.92 + (0 if ok else 1)
            if self.score > 2.5:
                self.synced, self.chain, self.pend = False, 0, None
            elif ok:
                self._block(k, out)
            else:
                self.grp = None                       # any bad block voids its group

    def _block(self, k, out):
        data = self.reg >> 10
        if k == "A":
            self.grp = [data]
            if data == self.pi_c:
                if data != self.pi:
                    self.pi = data
                    out.append(self._msg())
            self.pi_c = data
        elif self.grp is not None and len(self.grp) == POS[k]:
            self.grp.append(data)
            if k == "D":
                self._group(*self.grp, out)
        else:
            self.grp = None

    # ---- group payloads ----
    def _group(self, a, b, c, d, out):
        gt, ver = b >> 12, b >> 11 & 1
        before = (self.ps, self.rt)
        if gt == 0:
            seg = b & 3
            self.ps_cur[2 * seg], self.ps_cur[2 * seg + 1] = _ch(d >> 8), _ch(d & 255)
            if None not in self.ps_cur:
                cand = "".join(self.ps_cur)
                if cand == self.ps_c:
                    self.ps = cand.rstrip()
                self.ps_c, self.ps_cur = cand, [None] * 8
        elif gt == 2:
            if (b >> 4 & 1) != self.rt_ab:            # A/B flag toggled: new message
                self.rt_ab, self.rt_buf, self.rt_age = b >> 4 & 1, [None] * 64, 0
            seg = b & 15
            chars = (c >> 8, c & 255, d >> 8, d & 255) if ver == 0 else (d >> 8, d & 255)
            for j, ch in enumerate(chars):
                self.rt_buf[seg * len(chars) + j] = chr(ch) if ch == 0x0D else _ch(ch)
            self.rt_age += 1
            text, done = "", False
            for ch in self.rt_buf:
                if ch is None:
                    break
                if ch == "\r":
                    done = True
                    break
                text += ch
            done = done or self.rt_buf[63 if ver == 0 else 31] is not None
            if text.strip() and (done or self.rt_age >= 40):
                self.rt = text.rstrip()
        if (self.ps, self.rt) != before:
            out.append(self._msg())

    def _msg(self):
        return {"type": "rds", "pi": None if self.pi is None else "%04X" % self.pi, "ps": self.ps, "rt": self.rt}


# ---- generator (simulator / tests) ----

def _crc(data):
    return _rem(data << 10)


def _block_bits(data, kind):
    return (data << 10) | (_crc(data) ^ OFFS[kind])


def make_bits(pi, ps, rt):
    """Differentially encoded bits for a repeating cycle of 0A (PS) and 2A (RT) groups, wrap-safe."""
    ps = ps.ljust(8)[:8]
    rt = (rt[:63] + "\r").ljust(64)
    words = []
    for i in range(16):
        seg = i % 4
        b = 10 << 5 | seg
        words.append((_block_bits(pi, "A") << 78) | (_block_bits(b, "B") << 52) | (_block_bits(0xE0E0, "C") << 26)
                     | _block_bits(ord(ps[2 * seg]) << 8 | ord(ps[2 * seg + 1]), "D"))
        b = 2 << 12 | 10 << 5 | i
        t = [ord(ch) for ch in rt[4 * i:4 * i + 4]]
        words.append((_block_bits(pi, "A") << 78) | (_block_bits(b, "B") << 52) | (_block_bits(t[0] << 8 | t[1], "C") << 26)
                     | _block_bits(t[2] << 8 | t[3], "D"))
    a = np.array([int(c) for w in words for c in format(w, "0104b")] * 2, np.uint8)
    return np.bitwise_xor.accumulate(a)                # d_k = a_k xor d_{k-1}


def wave(dbits, n0, n, ppm=0.0, fs=240e3):
    """RDS subcarrier (+-1 amplitude) for samples n0..n0+n-1 at 240 kHz: sine-shaped biphase DBPSK on 57 kHz."""
    m = n0 + np.arange(n)
    k = m * BITRATE * (1 + ppm * 1e-6) / fs
    i = np.floor(k).astype(np.int64)
    sym = (2.0 * dbits[i % len(dbits)] - 1) * np.sin(2 * np.pi * (k - i))
    cyc = 57e3 * (1 + ppm * 1e-6) * m / fs
    return sym * np.cos(2 * np.pi * (cyc % 1.0))
