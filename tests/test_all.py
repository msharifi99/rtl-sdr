import asyncio
import json
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import aiohttp
import numpy as np

from server import rds, sat
from server.dsp import AFS, BW, FS, N, NFFT, Agc, Denoise, Radio
from server.scan import Scanner, icao
from server.sim import GAINS, Tx
from server.sky import Tracker
from server.transcribe import Transcriber, tidy
from tests.synth import chunks

ROOT = Path(__file__).resolve().parent.parent


class NoDenoise:
    """A steady test tone is noise to the real one."""
    def reset(self): pass
    def __call__(self, a): return a


def demod_peak(kind, off):
    r = Radio()
    r.configure(100e6, 100e6 + off, kind, -100)
    r.nr = NoDenoise()
    pcm = [np.frombuffer(r.process(raw)[1], "<i2") for raw in chunks(kind, off, tone=1000.0, n_chunks=30)]
    au = np.concatenate(pcm)[AFS // 2:].astype(float)
    P = np.abs(np.fft.rfft(au * np.hanning(len(au))))
    f = np.fft.rfftfreq(len(au), 1 / AFS)
    assert len(pcm[0]) == AFS // 25                       # stable 40 ms chunking
    assert np.abs(au).max() < 32767 * 0.95                # no clipping
    assert au.std() > 1500                                # audible
    return f[P.argmax()], au


def test_wfm_tone():
    f, _ = demod_peak("wfm", 300e3)
    assert abs(f - 1000) < 10, f


def test_nfm_tone():
    f, _ = demod_peak("nfm", -500e3)
    assert abs(f - 1000) < 10, f


def test_am_tone():
    f, _ = demod_peak("am", 125e3)
    assert abs(f - 1000) < 10, f


def test_no_chunk_boundary_clicks():
    _, au = demod_peak("wfm", -200e3)
    d = np.abs(np.diff(au))
    assert d.max() < 3 * np.percentile(d, 99.9) + 1, (d.max(), np.percentile(d, 99.9))


def test_squelch_closes():
    r = Radio()
    r.configure(100e6, 100.1e6, "nfm", 0)                 # gate at 0 dBFS, above the ~ -10 dBFS signal -> must mute
    out = [np.frombuffer(r.process(raw)[1], "<i2") for raw in chunks("nfm", 100e3, n_chunks=12)]
    assert np.abs(np.concatenate(out[8:])).max() == 0


def test_auto_squelch_mutes_static():
    rng = np.random.default_rng(4)
    static = [np.clip(np.rint(rng.standard_normal(2 * N) * 6 + 127.5), 0, 255).astype(np.uint8) for _ in range(20)]
    for kind in ("nfm", "am"):
        r = Radio()
        r.configure(100e6, 100.1e6, kind, -100)
        level = lambda raw: np.abs(np.frombuffer(r.process(raw)[1], "<i2").astype(int)).max()
        assert max(level(x) for x in static) == 0                                    # no carrier: silent from the start
        assert min([level(x) for x in chunks(kind, 100e3, n_chunks=6)][1:4]) > 0      # carrier: opens
        assert [level(x) for x in static][3:] == [0] * 17                            # carrier gone: closes


def test_denoise_keeps_voice_and_removes_hiss():
    rng = np.random.default_rng(5)
    t = np.arange(AFS * 6) / AFS
    on = (t % 0.5 < 0.25) & (t > 0.2)                                                # syllables
    voice = 0.2 * on * sum(np.sin(2 * np.pi * 140 * k * t) / k for k in range(3, 15))
    d = Denoise()
    out = np.concatenate([d(c) for c in (voice + 0.02 * rng.standard_normal(len(t))).reshape(-1, AFS // 25)])
    out, voice, on, t = out[480:], voice[:-480], on[:-480], t[:-480]                  # 10 ms overlap-add delay
    late = t > 1
    gap = late & (t % 0.5 > 0.3) & (t % 0.5 < 0.48)
    assert out[gap].std() < 0.02 / 4                                                 # hiss down > 12 dB
    assert abs(20 * np.log10(out[late & on].std() / voice[late & on].std())) < 1     # voice level kept
    assert (out - voice)[late & on].std() < 0.02                                     # and cleaner than the input


def test_spectrum_encoding():
    r = Radio()
    raw = next(chunks("am", 300e3, n_chunks=1, amp=0.1))   # carrier amplitude 0.1 (-20 dBFS), AM depth 0.5 splits power
    spec = np.frombuffer(r.process(raw)[0], np.uint8)
    assert len(spec) == NFFT
    i = int(spec.argmax())
    assert i == NFFT // 2 + round(300e3 / (FS / NFFT)), i   # DC in the middle, +300 kHz right of it
    assert abs((spec[i] / 2 - 120) - (-20)) < 1.5, spec[i]  # value = (dBFS+120)*2
    floor = spec[:50].mean() / 2 - 120
    assert -85 < floor < -73, floor                         # 8-bit IQ noise floor per bin


def test_adsb_global_cpr_through_tracker():
    t = Tracker()
    # the newest frame picks the latitude zone; 52.2572/3.9194 is the pair's position with the even frame last
    for m, dt in (("8D4840D6202CC371C32CE0576098", 0), ("8D40621D58C386435CC412692AD6", 0), ("8D40621D58C382D690C8AC2863A7", 1)):
        assert t.ingest(m, 1000.0 + dt)
    a = t.ac["40621D"]
    assert abs(a.lat - 52.2572) < 1e-3 and abs(a.lon - 3.9194) < 2e-3, (a.lat, a.lon)
    assert a.alt == 38000 and t.ac["4840D6"].callsign == "KLM1023"
    assert not t.ingest("8D40621D58C386435CC412692AD7", 1002.0)   # bad CRC
    assert a.msgs == 2
    s = t.snapshot(1003.0)
    assert s["stats"]["aircraft"] == 2 and s["aircraft"][1]["trail"]
    assert t.snapshot(1000 + 62)["aircraft"] == []                # dropped after 60 s


def test_adsb_velocity_local_cpr_and_squawk():
    t = Tracker()
    t.set_receiver((52.0, 4.0))
    assert t.ingest("8D485020994409940838175B284F", 5.0)
    a = t.ac["485020"]
    assert a.gs == 159 and abs(a.trk - 182.88) < 0.1 and a.vr == -832
    t.ingest("8D40621D58C382D690C8AC2863A7", 6.0)                 # single frame: local decode vs receiver
    b = t.ac["40621D"]
    assert abs(b.lat - 52.2572) < 0.01 and abs(b.lon - 3.9194) < 0.02, (b.lat, b.lon)
    assert t.max_range > 10
    assert t.ingest("A800161C2C2C0000A3ABA6C21420", 7.0) is False  # DF21 from unseen address is ignored
    t.update("A8321B", 7.0)
    assert t.ingest("A800161C2C2C0000A3ABA6C21420", 7.1) and t.ac["A8321B"].squawk == "2233"


def rds_run(ppm, secs=6, amp=0.1, noise=0.003, info=(0x8201, "TESTFM", "Hello RDS, this is a test.")):
    off = 300e3
    tx = Tx(100e6 + off, amp, "fm", 5, info, ppm)
    r = Radio()
    r.configure(100e6, 100e6 + off, "wfm", -100)
    rng = np.random.default_rng(0)
    msgs = []
    for c in range(int(secs * 25)):
        x = tx.iq(100e6, c, 1.0) + noise * (rng.standard_normal(N) + 1j * rng.standard_normal(N)).astype(np.complex64)
        raw = np.clip(np.rint(x.view(np.float32) * 127.5 + 127.5), 0, 255).astype(np.uint8)
        msgs += r.process(raw)[3]
    return msgs


def test_rds_decodes_ps_rt_through_fm_path():
    for ppm in (0, 40, -60):                 # subcarrier/bit clock off by tens of ppm: timing loop must follow
        m = rds_run(ppm)
        assert m and m[-1] == {"type": "rds", "pi": "8201", "ps": "TESTFM", "rt": "Hello RDS, this is a test."}, (ppm, m[-3:])
        assert all(x["ps"] in (None, "TESTFM") and x["rt"] in (None, "Hello RDS, this is a test.") for x in m)


def test_rds_no_false_decode_without_subcarrier():
    assert rds_run(0, secs=5, info=None) == []


def test_rds_block_codes_and_error_handling():
    for kind in rds.OFFS:                              # clean block: syndrome == offset word
        assert rds.synd(rds._block_bits(0xBEEF, kind)) == rds.OFFS[kind]
    d = rds.make_bits(0x8201, "TESTFM", "Hi")
    a = d ^ np.concatenate(([d[-1]], d[:-1]))          # undo differential encoding
    rng = np.random.default_rng(1)
    r, out = rds.Rds(), []
    for bit in np.tile(a, 3) ^ (rng.random(3 * len(a)) < 0.004):   # 0.4% bit errors
        r._push(int(bit), out)
    assert out and out[-1]["ps"] == "TESTFM" and out[-1]["pi"] == "8201"
    assert all(m["ps"] in (None, "TESTFM") and m["pi"] in (None, "8201") for m in out)   # bad blocks never leak through


def raw_with(peak, clip=0):
    r = np.full(2 * N, 128, np.uint8)
    r[0] = 128 + peak
    r[1] = 128 - peak
    r[2:2 + clip] = 255
    return r


def test_agc_steps_down_fast_up_slow_with_hysteresis():
    a = Agc(GAINS, 28.0)
    for _ in range(Agc.SETTLE):
        a.update(raw_with(10))
    assert a.update(raw_with(10, clip=500)) == 25.4          # clipping: immediate step down
    assert a.update(raw_with(10)) is None                    # settling
    ups = [a.update(raw_with(40)) for _ in range(Agc.SETTLE + Agc.UP_CHUNKS + 5)]
    assert [u for u in ups if u] == []                       # 28.0 clipped a moment ago: banned
    a.n += Agc.BAN_CHUNKS
    ups = [a.update(raw_with(40)) for _ in range(Agc.UP_CHUNKS + 2)]
    assert [u for u in ups if u] == [28.0]                   # slow step up once the ban expires
    b = Agc(GAINS, 28.0)
    assert [x for x in (b.update(raw_with(108)) for _ in range(300)) if x] == []   # no headroom: stays put


def scan_run(chans, txs, secs, center, **kw):
    """Drive a Scanner with synthetic AM carriers; txs = [(hz, amp, [(on_s, off_s), ...])]. Returns per-chunk records."""
    sc = Scanner(center, chans, **kw)
    sim_tx = []
    for hz, amp, spans in txs:
        t = Tx(hz, amp, "am", 7)
        t.st, t.en = np.array([a for a, _ in spans]), np.array([b for _, b in spans])
        sim_tx.append(t)
    rng = np.random.default_rng(2)
    rec, audio = [], []
    for c in range(int(secs * 25)):
        z = 0.002 * (rng.standard_normal(N) + 1j * rng.standard_normal(N)).astype(np.complex64)
        for t in sim_tx:
            x = t.iq(center, c, 1.0)
            if x is not None:
                z += x
        out, msgs, _ = sc.process(z.astype(np.complex64))
        audio.append(out)
        rec.append((c / 25, sc.play, [bool(a) for a in sc.act], msgs[-1] if msgs else None))
    return sc, rec, audio


A, B, C0 = 118_275_000, 119_225_000, 118_750_000
CH = [A, B]


def playing_at(rec, t):
    return next(p for (tt, p, _, _) in rec if tt >= t)


def test_scan_priority_hang_and_no_clicks():
    # A talks alone, B (stronger) joins while A is playing, both stop; later B and A start together
    sc, rec, audio = scan_run(CH, [(A, 0.004, [(4, 12), (30, 36)]), (B, 0.012, [(8, 10), (30, 33)])], 40, C0, hang_s=1.5)
    assert playing_at(rec, 3) is None                               # nothing active yet (also during warm-up)
    assert playing_at(rec, 6) == A
    assert playing_at(rec, 9) == A                                  # incumbent keeps the audio although B is stronger
    assert playing_at(rec, 12.5) == A                               # hang: still selected just after it went quiet
    assert playing_at(rec, 15) is None                              # hang expired
    assert playing_at(rec, 31) == B                                 # nothing playing: strongest active wins
    assert any(r[2] == [True, True] for r in rec if 30.5 < r[0] < 32)
    a = np.concatenate([x for x in audio if x is not None])
    assert 0.03 < a.std() < 0.4 and np.abs(a).max() < 0.99          # AGC'd level sane, no clipping
    # every audible stretch starts and ends faded (no step to/from silence)
    on = [i for i, x in enumerate(audio) if x is not None and np.abs(x).max() > 0]
    for i in on:
        if i == 0 or audio[i - 1] is None or np.abs(audio[i - 1]).max() == 0:
            assert abs(audio[i][0]) < 0.02, audio[i][0]
        if i + 1 >= len(audio) or audio[i + 1] is None or np.abs(audio[i + 1]).max() == 0:
            assert abs(audio[i][-1]) < 0.02, audio[i][-1]


def test_scan_ignores_static_that_rises_everywhere():
    sc = Scanner(C0, CH)
    rng = np.random.default_rng(6)
    for c in range(250):
        amp = 0.0005 if c < 5 else 0.002 if c < 150 else 0.006                       # settling tuner, then interference
        sc.process((amp * (rng.standard_normal(N) + 1j * rng.standard_normal(N))).astype(np.complex64))
        assert sc.play is None and not sc.act.any(), (c, sc.snr)
    assert not sc.found


def test_scan_switch_has_no_discontinuity():
    sc, rec, audio = scan_run(CH, [(A, 0.01, [(4, 8)]), (B, 0.01, [(7, 14)])], 16, C0, hang_s=0.0)
    assert playing_at(rec, 6) == A and playing_at(rec, 10) == B
    a = np.concatenate([x for x in audio if x is not None])
    d = np.abs(np.diff(a))
    edges = d[1919::1920]                                           # steps across chunk boundaries (incl. the switch)
    assert edges.max() < 3 * np.percentile(d, 99.9), (edges.max(), np.percentile(d, 99.9))


def test_scan_lock_and_mute():
    for kw, expect in (({"lock_hz": A}, A), ({"muted": [B]}, A), ({"lock_hz": B, "muted": [B]}, None)):
        sc, rec, audio = scan_run(CH, [(A, 0.004, [(4, 12)]), (B, 0.012, [(4, 12)])], 12, C0, **kw)
        assert playing_at(rec, 9) == expect, (kw, playing_at(rec, 9))
        last = rec[-60][3] or next(r[3] for r in reversed(rec) if r[3])
        assert all(c["active"] for c in last["channels"]), last     # muted/locked-out channels still reported


def test_scan_discovers_bursty_not_steady_unlisted_carriers():
    from server.sim import Tx as T
    steady = T(118_500_000, 0.01, "cw", 0)
    sc = Scanner(C0, CH)
    rng = np.random.default_rng(3)
    burst = T(119_000_000, 0.01, "am", 5)
    burst.st, burst.en = np.array([5.0, 12.0]), np.array([8.0, 15.0])
    for c in range(int(20 * 25)):
        z = 0.002 * (rng.standard_normal(N) + 1j * rng.standard_normal(N)).astype(np.complex64)
        z += steady.iq(C0, c, 1.0)
        b = burst.iq(C0, c, 1.0)
        if b is not None:
            z += b
        _, msgs, _ = sc.process(z.astype(np.complex64))
        if c == int(10 * 25):
            assert [d["seen"] for d in sc._msg()["discovered"] if d["hz"] == 119_000_000] == [1]
    d = sc._msg()["discovered"]
    assert [x["hz"] for x in d] == [119_000_000] and d[0]["seen"] == 2 and d[0]["snr_db"] > 10, d   # steady 118.5 absent


def test_tidy_atc_numbers():
    for said, want in (("sun turk three four kilo quebec contact one two four eight eight zero", "Sun turk 34KQ contact 124.880"),
                       ("praha one two five decimal seven five good bye", "Praha 125.75 good bye"),
                       ("passing two thousand two hundred climb level six zero", "Passing 2200 climb level 60"),
                       ("taxi delta five six hold short alfa nine", "Taxi D56 hold short A9"),
                       ("ten thousand feet", "Ten thousand feet"), ("we ll call you klm zero one x-ray", "We'll call you KLM 01X"), ("", "")):
        assert tidy(said) == want, (tidy(said), want)


def test_transcriber_splits_overs():
    out, states = [], []
    tr = Transcriber(out.append, lambda: states.append(tr.state))
    tr._load = lambda: "model"
    tr._text = lambda audio, final: (f"{len(audio) / 16000:.2f}", 0.9)
    chunk = np.ones(1920, "<i2").tobytes()
    tr.enable(True)
    for hz, n, is_open in ((A, 50, True), (A, 4, False), (A, 25, True), (A, 20, False), (A, 5, True), (A, 20, False), (B, 25, True), (A, 1, False)):
        for _ in range(n):
            tr.feed(hz, chunk, is_open)
            time.sleep(0.001)
    end = time.monotonic() + 5
    while sum(m["final"] for m in out) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    finals = [(m["hz"], m["text"]) for m in out if m["final"]]
    assert finals == [(A, "3.00"), (B, "1.00")], finals            # short dropout bridged, 0.2 s blip ignored, new channel = new over
    assert any(not m["final"] for m in out) and out[0]["id"] == next(m for m in out if m["final"])["id"]      # live text first, same id
    tr.enable(False)
    while tr.state != "off" and time.monotonic() < end:
        time.sleep(0.01)
    assert states == ["loading", "ready", "off"] and tr.model is None


def test_icao_names():
    assert icao(118.0e6) == 118_000_000 and icao(126.675e6) == 126_675_000
    assert icao(118e6 + 25e3 / 3) == 118_010_000 and icao(118e6 + 50e3 / 3) == 118_015_000
    assert icao(125.74167e6) == 125_740_000


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def next_status(ws, pred=lambda j: True):
    while True:
        m = await ws.receive(timeout=8)
        if m.type == aiohttp.WSMsgType.TEXT:
            j = json.loads(m.data)
            if j["type"] == "status" and pred(j):
                return j


async def smoke(port):
    seen, sky_seen = {}, None
    async with aiohttp.ClientSession() as s, s.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
        t_end = time.time() + 3
        while time.time() < t_end:
            m = await ws.receive(timeout=5)
            if m.type == aiohttp.WSMsgType.BINARY:
                seen[m.data[0]] = seen.get(m.data[0], 0) + 1
                assert m.data[1:4] == b"\0\0\0" and len(m.data) % 4 == 0
                assert len(m.data) == 4 + NFFT if m.data[0] == 1 else len(m.data) == 4 + 2 * 1920
            else:
                j = json.loads(m.data)
                seen[j["type"]] = seen.get(j["type"], 0) + 1
                if j["type"] == "status":
                    assert j["demo"] is True and j["device"] == "Simulator" and j["gains"]
                    assert j["gain"] == "auto" and j["gain_actual"] in j["gains"]      # software AGC reports its choice
        assert seen.get("status") and seen.get(1, 0) > 40 and seen.get(2, 0) > 40 and seen.get("signal", 0) > 15, seen
        chans = [118.275e6, 119.225e6, 119.055e6, 120.275e6]
        await ws.send_json({"cmd": "scan", "enabled": True, "channels": chans})
        j = await next_status(ws, lambda j: j["scan"])
        assert j["demod"] == "am" and abs(j["center_hz"] - 119.275e6) < 1e3, j
        got = None
        while not got:
            m = await ws.receive(timeout=5)
            if m.type == aiohttp.WSMsgType.TEXT and json.loads(m.data)["type"] == "channels":
                got = json.loads(m.data)
        assert [c["hz"] for c in got["channels"]] == [int(c) for c in chans] and "discovered" in got
        await ws.send_json({"cmd": "tune", "hz": 99e6})                  # ignored while scanning
        await ws.send_json({"cmd": "scan", "enabled": False})
        j = await next_status(ws, lambda j: not j["scan"])
        assert j["center_hz"] == 100e6 and j["demod"] == "wfm" and j["tuned_hz"] == 100.3e6, j
        await ws.send_json({"cmd": "scan", "enabled": True, "channels": [118e6, 130e6]})
        j = await next_status(ws, lambda j: j["error"])
        assert "fit" in j["error"] and not j["scan"], j
        await ws.send_json({"cmd": "gain", "gain": 40})
        j = await next_status(ws, lambda j: j["gain"] == 40.2)  # (AGC statuses may arrive first)
        assert j["gain_actual"] == 40.2, j                     # snapped to a valid tuner gain
        await ws.send_json({"cmd": "tune", "hz": 446.1e6})
        await ws.send_json({"cmd": "demod", "demod": "nfm"})
        await ws.send_json({"cmd": "tune", "hz": "bogus"})
        await ws.send_json({"cmd": "mode", "mode": "sky"})
        errors, t_end = 0, time.time() + 6
        while time.time() < t_end and not sky_seen:
            m = await ws.receive(timeout=5)
            if m.type == aiohttp.WSMsgType.TEXT:
                j = json.loads(m.data)
                errors += j["type"] == "status" and bool(j["error"])
                if j["type"] == "status" and j["tuned_hz"] > 4e8:
                    assert j["center_hz"] != 100e6 and j["demod"] in ("wfm", "nfm") and abs(j["center_hz"] - 446.1e6) < 1.2e6
                if j["type"] == "aircraft" and j["aircraft"]:
                    sky_seen = j
        assert errors >= 1, "bad value must yield a status with error"
        await ws.send_json({"cmd": "audio", "enabled": True})      # elicits a status
        j = await next_status(ws)
        assert j["mode"] == "sky" and j["gain"] == "auto", j   # gain is stored per mode
        await ws.send_json({"cmd": "mode", "mode": "sat"})
        await ws.send_json({"cmd": "sat", "min_el": 30, "hz": 137100000, "rate": "80k"})
        await ws.send_json({"cmd": "sat", "hz": 100e6})                 # not a Meteor channel
        j = await next_status(ws, lambda j: j["error"])
        assert j["mode"] == "sat" and j["gain_actual"] == 38.6, j
        got = None
        while not got:
            m = await ws.receive(timeout=5)
            if m.type == aiohttp.WSMsgType.TEXT and json.loads(m.data)["type"] == "sat":
                got = json.loads(m.data)
        assert got["located"] and got["min_el"] == 30 and got["hz"] == 137100000 and got["rate"] == "80k", got
        assert got["rec"] is None                                        # nothing to record from a simulator
        await ws.send_json({"cmd": "mode", "mode": "radio"})
        j = await next_status(ws, lambda j: j["mode"] == "radio")
        assert j["gain"] == 40.2, j
        assert sky_seen and sky_seen["stats"]["aircraft"] >= 10 and sky_seen["aircraft"][0]["callsign"]


def test_e2e_demo_server():
    port = free_port()
    p = subprocess.Popen([sys.executable, "-m", "server", "--demo", "--port", str(port)], cwd=ROOT,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.2)
        asyncio.run(smoke(port))
    finally:
        p.kill()
        p.wait()


TLE = """METEOR-M2 4
1 59051U 24039A   26347.27308375 -.00000001  00000+0  19106-4 0  9997
2 59051  98.7287 304.5433 0007459  20.1369 340.0101 14.22446056144722
METEOR-M2 3 DEB
1 60448U 23091BC  26346.58261594  .00000237  00000+0  11957-3 0  9995
2 60448  98.5888  38.9390 0004070  22.4110 337.7246 14.25134902144230"""


def test_sat_recording():
    """A pass in progress is recorded once, decoded after it is stopped, and never restarted by itself."""
    class Fake(sat.Sat):
        runs = []

        async def _run(self, d, *args, stats=None):
            self.runs.append(args)
            if stats:
                self._stats({"psk_demod": {"snr": 7.04, "freq": None}, "ccsds_conv_concat_decoder": {"deframer_lock": True}})
                (d / "meteor_m2-x_lrpt.cadu").write_bytes(b"x")
                await self.quit.wait()
            else:
                (d / "MSU-MR").mkdir()
                (d / "MSU-MR" / "MSU-MR-1.png").write_bytes(b"x")
                (d / "MSU-MR" / "msu_mr_rgb_221.png").write_bytes(b"x")
            return 0

    async def go():
        s, now = Fake(None), time.time()
        s.sats, s.tle_t = sat.parse_tle(TLE.replace("\n", "\r\r\n")), now   # as read back from the cache on Windows
        assert list(s.sats) == [59051]                                   # debris is ignored
        loc = (52.3086, 4.7639)
        s.key = (loc, s.tle_t, int(now / 600))
        s.passes = [{"norad": 59051, "sat": "Meteor-M N2-4", "aos": now - 60, "los": now + 600, "max_el": 40}]
        s.min_el = 50
        await s.tick(loc, True, 38.6)
        assert not s.rec                                                 # too low
        s.min_el = 15
        await s.tick(loc, False, 38.6)
        assert not s.rec                                                 # no dongle
        await s.tick(loc, True, 38.6)
        await asyncio.sleep(0.05)
        assert s.snapshot(loc)["rec"]["snr"] == 7.0 and s.rec["lock"]
        await s.skip()
        assert not s.rec
        while s.decoding:
            await asyncio.sleep(0)
        await s.tick(loc, True, 38.6)
        assert not s.rec and [r[0] for r in s.runs] == ["live", "meteor_m2-x_lrpt"], s.runs
        c, = s.snapshot(loc)["captures"]
        assert [i.split("/")[-1] for i in c["images"]] == ["msu_mr_rgb_221.png", "MSU-MR-1.png"] and not c["decoding"], c
        # a crash before or during decoding: the next start finishes the job, once
        info = sat.CAPTURES / c["id"] / "aether.json"
        info.write_text(json.dumps({k: v for k, v in json.loads(info.read_text()).items() if k != "decoded"}))
        (info.parent / "MSU-MR" / "MSU-MR-1.png").unlink()
        (info.parent / "MSU-MR" / "msu_mr_rgb_221.png").unlink()
        (info.parent / "MSU-MR").rmdir()
        for decodes in (1, 0):
            s, Fake.runs = Fake(None), []
            s.tle_t = now
            await s.tick(loc, False, 38.6)
            while s.decoding:
                await asyncio.sleep(0)
            assert len(s.runs) == decodes and len(s.snapshot(loc)["captures"][0]["images"]) == 2, s.runs

    keep, exe = sat.CAPTURES, sat.SATDUMP
    with tempfile.TemporaryDirectory() as d:
        sat.CAPTURES, sat.SATDUMP = Path(d), sys.executable
        try:
            asyncio.run(go())
        finally:
            sat.CAPTURES, sat.SATDUMP = keep, exe


def test_dsp_speed():
    """DSP must use well under 50% of a core at 2.4 MS/s."""
    r = Radio()
    r.configure(100e6, 100.3e6, "wfm", -100)
    raws = list(chunks("wfm", 300e3, n_chunks=50))
    t = time.perf_counter()
    for raw in raws:
        r.process(raw)
    load = (time.perf_counter() - t) / (50 * N / FS)
    print(f"  wfm: {load:.3f} s CPU per s of IQ", end="")
    assert load < 0.5
