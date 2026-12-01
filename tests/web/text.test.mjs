// The text fixes the landing page and the app share. Run: node --test tests/web
import assert from "node:assert/strict";
import { test } from "node:test";

import { cleanPassage } from "../../web/text.mjs";

test("the internal heading prefix is dropped (the heading is shown above the passage)", () => {
  const text = "[Unit 2 > We can compare the phasors]\nPower factor is cos θ.";
  assert.equal(cleanPassage(text), "Power factor is cos θ.");
});

test("a passage without a prefix is left alone, brackets inside it included", () => {
  const text = "The loops [1] may occur, see [Smith 2007].";
  assert.equal(cleanPassage(text), text);
});

test("balanced maths is kept", () => {
  const text = "So $Z = \\sqrt{R^2 + X_L^2}$ and $$\\cos\\theta = R/Z$$ hold.";
  assert.equal(cleanPassage(text), text);
});

test("maths cut off at the end of a chunk becomes an ellipsis", () => {
  assert.equal(cleanPassage("The impedance is where $Z = \\sqrt{R^2"), "The impedance is where …");
});

test("maths cut off at the start of a chunk becomes an ellipsis", () => {
  assert.equal(cleanPassage("R^2 + X_L^2}$ so the current lags."), "… so the current lags.");
});

test("a display formula cut off at the end is dropped too", () => {
  assert.equal(cleanPassage("Then\n$$\\cos\\theta = \\frac{P}{S"), "Then\n…");
});
