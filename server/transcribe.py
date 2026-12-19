"""Live speech-to-text for the ATC scan. Local Whisper model fine-tuned on air traffic control, one text per over
(carrier on -> carrier off), refreshed about once a second while the over is still going on."""
import logging
import os
import re
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

log = logging.getLogger("aether")
MODEL, REVISION = "jacktol/whisper-medium.en-fine-tuned-for-ATC-faster-whisper", "f243e13340c9bc0c34b971f0df4af80b70811895"
CHUNK_S = 0.04
GAP = 8                          # quiet chunks (0.32 s) that end an over; shorter dropouts are bridged
MIN_S, MAX_S = 0.6, 28.0         # Whisper's window is 30 s
PARTIAL_S = 1.0

DIGITS = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine".split())}
DIGITS |= {"niner": "9", "tree": "3", "fife": "5"}
LETTERS = {w: w[0].upper() for w in "alfa alpha bravo charlie delta echo foxtrot golf hotel india juliett juliet kilo lima mike "
           "november oscar papa quebec romeo sierra tango uniform victor whiskey xray yankee zulu".split()}
NAMES = {w.lower(): w for w in "KLM ILS QNH CSA ATIS VFR IFR VOR RNAV Lufthansa Transavia Speedbird Easy Turkish Qatari Ryanair "
         "Swiss Etihad Emirates Schiphol Amsterdam Corendon".split()}


def tidy(text):
    """Spoken ATC numbers and letters -> written: 'contact one two four eight eight zero' -> 'Contact 124.880'."""
    text = re.sub(r"\b(\w+) (ll|re|ve|s|t)\b", r"\1'\2", text.lower().replace("x-ray", "xray").replace("trans avia", "transavia"))
    words, out, i = re.findall(r"[\w']+", text), [], 0
    while i < len(words):
        run, num, total = "", "", None             # run: finished part of the token, num: digits being read
        while i < len(words):
            w = words[i]
            if w in DIGITS:
                num += DIGITS[w]
            elif w in ("hundred", "thousand") and num:
                total, num = (total or 0) + int(num.replace(".", "") or 0) * (100 if w == "hundred" else 1000), ""
            elif w in ("decimal", "point") and num and "." not in num and i + 1 < len(words) and words[i + 1] in DIGITS:
                num += "."
            elif w in LETTERS:
                run, num, total = run + _num(num, total) + LETTERS[w], "", None
            else:
                break
            i += 1
        run += _num(num, total)
        if run:
            out.append(run)
        else:
            out.append(NAMES.get(words[i], words[i]))
            i += 1
    s = " ".join(out)
    return s[:1].upper() + s[1:]


def _num(num, total):
    if total is not None:
        return str(total + int(num.replace(".", "") or 0))
    if re.fullmatch(r"1(1[89]|2\d|3[0-7])\d{2,3}", num):       # airband frequency said without 'decimal'
        return f"{num[:3]}.{num[3:]}"
    return num


class Over:
    def __init__(self, hz):
        self.hz, self.t, self.pcm, self.gap, self.sent = hz, time.time(), [], 0, 0

    @property
    def dur(self):
        return len(self.pcm) * CHUNK_S


class Transcriber:
    def __init__(self, emit, on_state):
        self.emit, self.on_state = emit, on_state       # both called from the worker thread
        self.state, self.on, self.model = "off", False, None
        self.cond = threading.Condition()
        self.done, self.cur = deque(maxlen=20), None    # a slow machine loses the oldest overs, not the live one
        self.thread = None

    def enable(self, on):
        with self.cond:
            self.on = on
            if not on:
                self.done.clear()
                self.cur = None
            if on and not self.thread:
                self.thread = threading.Thread(target=self._work, daemon=True)
                self.thread.start()
            self.cond.notify()

    def feed(self, hz, pcm, is_open):
        """One 40 ms chunk of the channel that is playing (int16 bytes); is_open: its carrier is on."""
        with self.cond:
            if not self.on:
                return
            c = self.cur
            if c and not is_open:
                c.gap += 1
            if c and (hz != c.hz or c.gap >= GAP or c.dur >= MAX_S):
                if c.dur >= MIN_S:
                    self.done.append(c)
                c = self.cur = None
            if is_open and pcm:
                if not c:
                    c = self.cur = Over(hz)
                c.pcm.append(pcm)
                c.gap = 0
            self.cond.notify()

    def _job(self):
        """Next (over, final, audio) to do; None when there is nothing."""
        if self.done:
            c = self.done.popleft()
            return c, True, b"".join(c.pcm)
        c = self.cur
        if c and c.dur - c.sent >= PARTIAL_S:
            c.sent = c.dur
            return c, False, b"".join(c.pcm)
        return None

    def _set(self, state):
        self.state = state
        self.on_state()

    def _work(self):
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.on != bool(self.model))
                on = self.on
            if not on:
                self.model = None                       # gives the GPU memory back
                self._set("off")
                continue
            try:
                self._set("loading")
                self.model = self._load()
                self._set("ready")
                self._run()
            except Exception as e:                      # missing package, no memory, no network...
                log.exception("transcription")
                self._set(f"unavailable: {e}")
                with self.cond:
                    self.cond.wait_for(lambda: not self.on)
                self.model = None

    def _run(self):
        while True:
            with self.cond:
                job = self.cond.wait_for(lambda: not self.on or self._job())
                if not self.on:
                    return
            c, final, pcm = job
            text, conf = self._text(resample_poly(np.frombuffer(pcm, "<i2") / 32768, 1, 3).astype(np.float32), final)
            self.emit({"type": "transcript", "id": f"{int(c.t * 1000)}-{c.hz}", "hz": c.hz, "text": text,
                       "conf": round(conf, 2), "final": final})

    def _load(self):
        import ctranslate2
        for d in (Path(ctranslate2.__file__).parents[1] / "nvidia").glob("*/bin"):     # pip-installed CUDA libraries
            os.environ["PATH"] = f"{d};{os.environ['PATH']}"
        from faster_whisper import WhisperModel
        try:
            return WhisperModel(MODEL, revision=REVISION, local_files_only=True, compute_type="auto")
        except Exception:                               # first run: 3 GB download
            return WhisperModel(MODEL, revision=REVISION, compute_type="auto")

    def _text(self, audio, final):
        seg = list(self.model.transcribe(audio, language="en", beam_size=5 if final else 1, temperature=[0.0, 0.4] if final else 0.0,
                                         condition_on_previous_text=False, without_timestamps=True)[0])
        if not seg:
            return "", 0.0
        conf = float(np.exp(min(s.avg_logprob for s in seg)))
        return (tidy(" ".join(s.text for s in seg)) if conf > 0.37 else ""), conf        # below that it is guessing
