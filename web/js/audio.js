// Audio output: AudioContext + worklet jitter buffer. Must be started from a user gesture.
// Graph: worklet → live (ducked during replays) → master (volume/mute) → destination; analyser taps master.
export class AudioOut {
  constructor() {
    this.ctx = null; this.node = null; this.live = null; this.gain = null; this.analyser = null;
    this.volume = +(localStorage.getItem('aether.volume') ?? 70) / 100;
    this.muted = false;
    this.onStats = null;
    this.onPcm = null;        // (Int16Array) => void, called for every received frame, playing or not
    this.replaying = null;
  }
  get running() { return this.ctx?.state === 'running'; }

  async start() {
    if (!this.ctx) {
      this.ctx = new AudioContext({ sampleRate: 48000, latencyHint: 'interactive' });
      await this.ctx.audioWorklet.addModule(new URL('./audio-worklet.js', import.meta.url));
      this.node = new AudioWorkletNode(this.ctx, 'aether-pcm', { numberOfInputs: 0, outputChannelCount: [1] });
      this.node.port.onmessage = (e) => this.onStats?.(e.data);
      this.live = this.ctx.createGain();
      this.gain = this.ctx.createGain();
      this.analyser = this.ctx.createAnalyser();
      this.analyser.fftSize = 2048;
      this.node.connect(this.live).connect(this.gain).connect(this.ctx.destination);
      this.gain.connect(this.analyser);
      this.applyGain();
    }
    await this.ctx.resume();
  }

  push(i16) {
    this.onPcm?.(i16);
    if (!this.node || !this.running) return; // ctx can be running before the worklet module has loaded
    const f = new Float32Array(i16.length);
    for (let i = 0; i < i16.length; i++) f[i] = i16[i] / 32768;
    this.node.port.postMessage(f, [f.buffer]);
  }

  // Play a recorded clip through the same graph; live audio is ducked until it ends. Returns a stop function.
  async replay(i16, onEnd) {
    await this.start();
    this.stopReplay();
    const buf = this.ctx.createBuffer(1, i16.length, 48000), ch = buf.getChannelData(0);
    for (let i = 0; i < i16.length; i++) ch[i] = i16[i] / 32768;
    const src = this.ctx.createBufferSource();
    src.buffer = buf; src.connect(this.gain);
    this.live.gain.setTargetAtTime(0, this.ctx.currentTime, 0.02);
    const done = () => {
      if (this.replaying !== src) return;
      this.replaying = null;
      this.live.gain.setTargetAtTime(1, this.ctx.currentTime, 0.05);
      onEnd?.();
    };
    src.onended = done;
    src.start();
    this.replaying = src;
    return () => { try { src.stop(); } catch {} done(); };
  }
  stopReplay() { if (this.replaying) { const s = this.replaying; try { s.stop(); } catch {} s.onended?.(); } }

  setVolume(v) { this.volume = v; localStorage.setItem('aether.volume', Math.round(v * 100)); this.applyGain(); }
  setMuted(m) { this.muted = m; this.applyGain(); }
  applyGain() {
    if (!this.gain) return;
    const v = this.muted ? 0 : this.volume * this.volume; // perceptual curve
    this.gain.gain.setTargetAtTime(v, this.ctx.currentTime, 0.03);
  }
}
