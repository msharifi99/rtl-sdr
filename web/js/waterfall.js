// WebGL2 waterfall: a 2048 x ROWS R8 ring texture, one row uploaded per spectrum frame,
// mapped through a 256-entry palette texture in the fragment shader.
export const PALETTES = {
  aether:   ['#020308', '#0a0b2b', '#152f6b', '#0d7a8c', '#3dd6c4', '#ffd166', '#fff6e2'],
  inferno:  ['#000004', '#1b0c41', '#4a0c6b', '#781c6d', '#a52c60', '#cf4446', '#ed6925', '#fb9b06', '#f7d13d', '#fcffa4'],
  phosphor: ['#000201', '#001a0b', '#00552a', '#13a34d', '#5cf28f', '#dcffe7'],
};
export const PALETTE_NAMES = { aether: 'Aether', inferno: 'Inferno', phosphor: 'Phosphor' };

export function paletteLUT(stops) {
  const rgb = stops.map((h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16)));
  const lut = new Uint8Array(256 * 4);
  for (let i = 0; i < 256; i++) {
    const t = (i / 255) * (rgb.length - 1), k = Math.min(rgb.length - 2, Math.floor(t)), f = t - k;
    for (let c = 0; c < 3; c++) lut[i * 4 + c] = rgb[k][c] + (rgb[k + 1][c] - rgb[k][c]) * f;
    lut[i * 4 + 3] = 255;
  }
  return lut;
}

const VS = `#version 300 es
in vec2 p; out vec2 uv;
void main() { uv = p * 0.5 + 0.5; gl_Position = vec4(p, 0.0, 1.0); }`;
const FS = `#version 300 es
precision highp float;
uniform sampler2D data; uniform sampler2D pal;
uniform float head; uniform float rows; uniform vec2 range;
in vec2 uv; out vec4 o;
void main() {
  float t = 1.0 - uv.y;                              // 0 = top (newest)
  float v = fract((head + 0.5 - t * rows) / rows);
  float db = texture(data, vec2(uv.x, v)).r * 127.5 - 120.0;
  float n = clamp((db - range.x) / (range.y - range.x), 0.0, 1.0);
  o = texture(pal, vec2(n, 0.5));
}`;

export class Waterfall {
  constructor(canvas, bins = 2048, rows = 512) {
    this.canvas = canvas; this.bins = bins; this.rows = rows; this.head = 0; this.range = [-100, -20];
    const gl = (this.gl = canvas.getContext('webgl2', { antialias: false, alpha: false, preserveDrawingBuffer: false }));
    if (!gl) throw new Error('WebGL2 unavailable');
    const sh = (type, src) => {
      const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
      return s;
    };
    const prog = (this.prog = gl.createProgram());
    gl.attachShader(prog, sh(gl.VERTEX_SHADER, VS)); gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, FS));
    gl.linkProgram(prog); gl.useProgram(prog);
    gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(prog, 'p');
    gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);

    this.dataTex = this.tex(0, gl.R8, bins, rows, gl.RED, new Uint8Array(bins * rows));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.REPEAT);
    this.palTex = this.tex(1, gl.RGBA8, 256, 1, gl.RGBA, paletteLUT(PALETTES.aether));
    gl.uniform1i(gl.getUniformLocation(prog, 'data'), 0);
    gl.uniform1i(gl.getUniformLocation(prog, 'pal'), 1);
    gl.uniform1f(gl.getUniformLocation(prog, 'rows'), rows);
    this.uHead = gl.getUniformLocation(prog, 'head');
    this.uRange = gl.getUniformLocation(prog, 'range');
  }
  tex(unit, ifmt, w, h, fmt, px) {
    const gl = this.gl, t = gl.createTexture();
    gl.activeTexture(gl.TEXTURE0 + unit); gl.bindTexture(gl.TEXTURE_2D, t);
    gl.texImage2D(gl.TEXTURE_2D, 0, ifmt, w, h, 0, fmt, gl.UNSIGNED_BYTE, px);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    return t;
  }
  setPalette(name) {
    const gl = this.gl;
    gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, this.palTex);
    gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, 256, 1, gl.RGBA, gl.UNSIGNED_BYTE, paletteLUT(PALETTES[name]));
  }
  push(row) {
    const gl = this.gl;
    this.head = (this.head + 1) % this.rows;
    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, this.dataTex);
    gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, this.head, this.bins, 1, gl.RED, gl.UNSIGNED_BYTE, row);
  }
  draw() {
    const gl = this.gl, c = this.canvas;
    const w = Math.round(c.clientWidth * devicePixelRatio), h = Math.round(c.clientHeight * devicePixelRatio);
    if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
    gl.viewport(0, 0, w, h);
    gl.uniform1f(this.uHead, this.head);
    gl.uniform2f(this.uRange, this.range[0], this.range[1]);
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  }
}
