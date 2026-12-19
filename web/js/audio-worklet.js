// Jitter buffer for 48 kHz mono PCM pushed from the main thread as Float32Array chunks.
const SR = 48000;
const TARGET = Math.round(SR * 0.2);   // start / restart playback at 200 ms buffered
const HIGH = Math.round(SR * 0.5);     // above 500 ms: drop back to target (latency creep)
const FADE = Math.round(SR * 0.006);   // 6 ms ramps hide restart/drop clicks

class PcmPlayer extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buf = new Float32Array(SR * 2);
    this.r = 0; this.w = 0; this.n = 0;
    this.playing = false; this.ramp = 0;
    this.underruns = 0; this.overruns = 0; this.tick = 0;
    this.port.onmessage = (e) => this.push(e.data);
  }
  push(d) {
    const L = this.buf.length;
    for (let i = 0; i < d.length; i++) { this.buf[this.w] = d[i]; this.w = (this.w + 1) % L; }
    this.n += d.length;
    if (this.n > L) { this.r = this.w; this.n = L; } // full: oldest sample sits at w
    if (this.n > HIGH) {
      const drop = this.n - TARGET;
      this.r = (this.r + drop) % this.buf.length; this.n = TARGET;
      this.ramp = 0; this.overruns++;
    }
  }
  process(_in, outputs) {
    const out = outputs[0][0];
    if (!out) return true;
    if (!this.playing && this.n >= TARGET) { this.playing = true; this.ramp = 0; }
    if (this.playing) {
      const L = this.buf.length;
      for (let i = 0; i < out.length; i++) {
        if (this.n === 0) { out.fill(0, i); this.playing = false; this.underruns++; break; }
        const g = this.ramp < FADE ? this.ramp++ / FADE : 1;
        out[i] = this.buf[this.r] * g;
        this.r = (this.r + 1) % L; this.n--;
      }
    } else out.fill(0);
    if (++this.tick % 94 === 0) // ~4 Hz stats
      this.port.postMessage({ ms: this.n / SR * 1000, playing: this.playing, underruns: this.underruns, overruns: this.overruns });
    return true;
  }
}
registerProcessor('aether-pcm', PcmPlayer);
