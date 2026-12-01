// Text fixes shared by the landing page and the app. Tested: make test-web

// Chunks are stored with their heading path as a first line, "[Section > Subsection]", which
// helps search but is noise on screen, where the heading is already shown. And a chunk boundary
// can fall inside a formula, leaving one `$` without its partner; rendered, that shows raw TeX
// such as `$Z = \sqrt{R^2`. The cut-off part becomes an ellipsis instead.
const PREFIX = /^\[[^\n]*\]\n/;
const DISPLAY = /(?<!\\)\$\$/g;
const INLINE = /(?<![\\$])\$(?!\$)/g;
const MATHY = /[\\^_{}]/;

function trimUnpaired(text, delimiter, width) {
  const at = [...text.matchAll(delimiter)].map((m) => m.index);
  if (at.length % 2 === 0) return text;
  // An odd count means one end was cut. If what precedes the first delimiter reads as maths,
  // the passage starts mid-formula; otherwise it ends mid-formula.
  if (MATHY.test(text.slice(0, at[0]))) return "…" + text.slice(at[0] + width);
  return text.slice(0, at[at.length - 1]) + "…";
}

export function cleanPassage(text) {
  const body = String(text ?? "").replace(PREFIX, "");
  return trimUnpaired(trimUnpaired(body, DISPLAY, 2), INLINE, 1);
}

// A citation written after a displayed formula would wrap onto a line of its own. It is moved
// into the formula's line and shown at its right end, the way a textbook numbers equations.
const isBlank = (n) => n.nodeType === Node.TEXT_NODE && !n.textContent.trim();
const isCite = (n) => n.nodeType === Node.ELEMENT_NODE && n.classList.contains("cite");

export function pinCitations(root) {
  for (const eq of root.querySelectorAll(".katex-display")) {
    let n = eq.nextSibling;
    // Markdown can also put the citations in a paragraph of their own after the formula's.
    if (!n && eq.parentElement?.nextElementSibling?.matches("p")) {
      const p = eq.parentElement.nextElementSibling;
      if ([...p.childNodes].every((c) => isBlank(c) || isCite(c))) {
        n = p.firstChild;
        p.dataset.emptied = "1";
      }
    }
    const cites = [];
    while (n && (isBlank(n) || isCite(n))) {
      if (isCite(n)) cites.push(n);
      n = n.nextSibling;
    }
    if (!cites.length) continue;
    const tag = document.createElement("span");
    tag.className = "eq-cites";
    tag.append(...cites);
    eq.append(tag);
    eq.classList.add("numbered");
  }
  root.querySelectorAll("p[data-emptied]").forEach((p) => !p.textContent.trim() && p.remove());
}
