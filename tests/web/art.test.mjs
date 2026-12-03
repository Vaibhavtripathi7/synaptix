// The landing page's generated drawings. The design reference (the handoff's rendered index.html)
// was drawn by the same generator code, so the port must reproduce its paths exactly. Each value
// is the first 16 hex digits of the SHA-256 of that path's d attribute in the reference.
// Run: node --test tests/web
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";

import { beat, box, ring, rng, scope, sequencer, smooth, squiggle, outro } from "../../web/art.mjs";

const REFERENCE = {
  ring: "db2c1925c3494b73", squiggle: "2ad61157a1ed8e5e", box: "c3780374adfcf27d", outro: "a72c35dc8e916cb1",
  p: "83aa52805a6ddc5b", p2: "bb692226074763b8", v: "51103de66e19f228", v2: "bf08dd552d6cb7f1",
  i: "2c1fec93c8a83dd9", i2: "5eaa549fe2a15877",
  beats: ["1ebf1248d3cbce9f", "7a156f8c6343252a", "225ea87dea99761e", "e84a9b3a7bb2e9e4", "6cee657682675a4a"],
};
const digest = (d) => createHash("sha256").update(d).digest("hex").slice(0, 16);

test("the seeded generator is the Park-Miller sequence, so every render matches", () => {
  assert.equal(rng(7)(), (7 * 16807 - 1) / 2147483646);
  const a = rng(7), b = rng(7);
  for (let k = 0; k < 50; k++) assert.equal(a(), b());
});

test("smoothing joins the points with quadratic midpoints", () => {
  assert.equal(smooth([[0, 0], [10, 10], [20, 0]]), "M0.0 0.0 Q10.0 10.0 15.0 5.0 L20.0 0.0");
});

test("the pen loop and the squiggle match the reference", () => {
  assert.equal(digest(ring()), REFERENCE.ring);
  assert.equal(digest(squiggle()), REFERENCE.squiggle);
});

test("the oscilloscope's three waves and their ghosts match the reference", () => {
  const s = scope();
  for (const k of ["p", "p2", "v", "v2", "i", "i2"]) assert.equal(digest(s[k]), REFERENCE[k], k);
});

test("each divider matches, its wave shifted a beat further along the page", () => {
  assert.deepEqual([0, 1, 2, 3, 4].map((n) => digest(beat(n).d)), REFERENCE.beats);
});

test("the playhead sits on the wave, one sixth further right each time", () => {
  assert.deepEqual([0, 1, 2, 3, 4].map((n) => beat(n).top), [24, 11.9, 11.9, 24, 36.1]);
  assert.deepEqual([0, 1, 2, 3, 4].map((n) => beat(n).left), ["16.67%", "33.33%", "50.00%", "66.67%", "83.33%"]);
});

test("the checkbox and the outro match the reference", () => {
  assert.equal(digest(box()), REFERENCE.box);
  assert.equal(digest(outro()), REFERENCE.outro);
});

test("the sequencer lights one cell per 125 ms, stage after stage, inside the grid", () => {
  const rows = sequencer([
    { start: 0, len: 1.1 }, { start: 1.1, len: 0.5 }, { start: 1.6, len: 2.5 },
    { start: 4.1, len: 0.9 }, { start: 5.0, len: 0.5 },
  ], 8, 44);
  const lit = rows.map((r) => r.flatMap((on, c) => (on ? [c] : [])));
  assert.deepEqual(lit.map((c) => [c[0], c.at(-1)]), [[0, 8], [9, 12], [13, 32], [33, 39], [40, 43]]);
  assert.ok(rows.every((r) => r.length === 44));
});

test("a stage too short for a cell still gets one", () => {
  assert.deepEqual(sequencer([{ start: 5.4, len: 0.001 }], 8, 44)[0].flatMap((on, c) => (on ? [c] : [])), [43]);
});
