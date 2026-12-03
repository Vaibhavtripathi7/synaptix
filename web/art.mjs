// The landing page's drawings: the oscilloscope, the pen strokes, the dividers and the LED
// sequencer. Seeded, so every render draws the same wobble. Ported from the design handoff's
// generator; tests/web/art.test.mjs checks the paths against its rendered reference.

/** Park-Miller: a deterministic stream of numbers in [0, 1). */
export const rng = (seed) => () => {
  seed = (seed * 16807) % 2147483647;
  return (seed - 1) / 2147483646;
};

/** One SVG path through the points, with quadratic curves between midpoints. */
export function smooth(pts) {
  let d = "M" + pts[0][0].toFixed(1) + " " + pts[0][1].toFixed(1);
  for (let k = 1; k < pts.length - 1; k++) {
    const mx = (pts[k][0] + pts[k + 1][0]) / 2, my = (pts[k][1] + pts[k + 1][1]) / 2;
    d += " Q" + pts[k][0].toFixed(1) + " " + pts[k][1].toFixed(1) + " " + mx.toFixed(1) + " " + my.toFixed(1);
  }
  const last = pts[pts.length - 1];
  return d + " L" + last[0].toFixed(1) + " " + last[1].toFixed(1);
}

/** Samples fn every `step` px across `width`, with up to `jitter` px of seeded wobble. */
export function trace(width, fn, seed, jitter, step) {
  const r = rng(seed), pts = [];
  for (let x = 0; x <= width; x += step) pts.push([x, fn(x) + (r() - 0.5) * jitter]);
  return smooth(pts);
}

const W = 1200;

/** v(t), i(t) lagging it by phi (an RL circuit), and p(t) = v·i at twice the frequency. */
export function scope() {
  const mid = 120, cycles = 2.25, phi = 0.9;
  const a = (x) => 2 * Math.PI * cycles * x / W;
  const v = (x) => mid - 78 * Math.sin(a(x));
  const i = (x) => mid - 56 * Math.sin(a(x) - phi);
  const p = (x) => mid - 92 * Math.sin(a(x)) * Math.sin(a(x) - phi);
  return {
    v: trace(W, v, 11, 0.6, 6), v2: trace(W, (x) => v(x) + 3, 12, 0.4, 6),
    i: trace(W, i, 21, 0.6, 6), i2: trace(W, (x) => i(x) + 3, 22, 0.4, 6),
    p: trace(W, p, 31, 0.6, 5), p2: trace(W, (x) => p(x) + 3, 32, 0.4, 5),
  };
}

/** A pen loop that overshoots its start, like a circle drawn by hand. */
export function ring() {
  const r = rng(7), pts = [];
  for (let t = -0.4; t <= 2 * Math.PI + 0.7; t += 0.18) {
    const k = 1 + (r() - 0.5) * 0.05 + t * 0.012;
    pts.push([120 + 112 * k * Math.cos(t), 55 + 46 * k * Math.sin(t) + t * 1.6]);
  }
  return smooth(pts);
}

export const squiggle = () => trace(300, (x) => 10 + 5 * Math.sin(x / 300 * Math.PI * 5), 5, 0.6, 6);

/** A hand-drawn checkbox: a quadrilateral with jittered corners. */
export function box() {
  const r = rng(3), j = () => (r() - 0.5) * 2.2;
  return `M${4 + j()} ${4 + j()} L${20 + j()} ${3 + j()} L${21 + j()} ${20 + j()} L${3 + j()} ${21 + j()} Z`;
}

/** Divider n: the same wave a beat (60°) further on, and where its playhead sits. */
export function beat(n) {
  const phase = n * Math.PI / 3, f = (x) => 24 - 14 * Math.sin(2 * Math.PI * 6 * x / W + phase);
  return { d: trace(W, f, 40 + n, 0, 4), left: ((n + 1) / 6 * 100).toFixed(2) + "%", top: +f(W * (n + 1) / 6).toFixed(1) };
}

/** The footer's wave, decaying to a flat line. */
export const outro = () => trace(W, (x) => 20 - 14 * Math.exp(-x / 260) * Math.sin(2 * Math.PI * 9 * x / W), 77, 0, 4);

/** For each stage ({start, len} in seconds), which of `total` cells are lit at `perSecond` cells a second. */
export function sequencer(stages, perSecond, total) {
  return stages.map(({ start, len }) => {
    const first = Math.round(start * perSecond), n = Math.max(1, Math.round(len * perSecond));
    return Array.from({ length: total }, (_, c) => c >= first && c < first + n);
  });
}
