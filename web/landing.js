// The landing page: draws the generated art once, lights the pipeline sequencer, and plays the
// recorded answers (real answers taken from the live site's cache, each citation opening the page
// it rests on). No API calls: this page works without a key or a pass.
import { beat, box, outro, ring, scope, sequencer, squiggle } from "./art.mjs?v=20261203b";
import { pinCitations } from "./text.mjs?v=20261203b";

const $ = (id) => document.getElementById(id);

// ---- Art: computed once, then the pen strokes start drawing (CSS does the motion).
const s = scope();
const art = {
  ring: ring(), squiggle: squiggle(), box: box(), outro: outro(),
  "scope-p": s.p, "scope-p2": s.p2, "scope-v": s.v, "scope-v2": s.v2, "scope-i": s.i, "scope-i2": s.i2,
};
for (const n of [0, 1, 2, 3, 4]) art[`beat-${n}`] = beat(n).d;
for (const el of document.querySelectorAll("[data-art]")) {
  el.setAttribute("d", art[el.dataset.art]);
  if (el.hasAttribute("data-draw")) el.classList.add("draw");
}
for (const dot of document.querySelectorAll("[data-beat]")) {
  const b = beat(+dot.dataset.beat);
  dot.style.left = b.left;
  dot.style.top = `${b.top}px`;
}

// ---- The sequencer: one cell per 125 ms of the measured run in bench/latency.md (server total
// 5.5 s: rewrite 1.1, search 0.5, rerank 2.5, first word 0.9, then the rest of the answer streams).
const PER_SECOND = 8, CELLS = 44;
const ROWS = [
  [{ start: 0, len: 1.1 }],
  [{ start: 1.1, len: 0.5 }],
  [{ start: 1.6, len: 2.5 }],
  [{ start: 4.1, len: 0.9 }, { start: 5.0, len: 0.5, soft: true }],
  [{ start: 5.4, len: 0.001 }], // the cache write, once the answer is complete
];
document.querySelectorAll(".stage .cells").forEach((row, r) => {
  const lit = ROWS[r].map((seg) => [sequencer([seg], PER_SECOND, CELLS)[0], seg.soft]);
  row.replaceChildren(...Array.from({ length: CELLS }, (_, c) => {
    const cell = document.createElement("span");
    const hit = lit.find(([on]) => on[c]);
    if (hit) cell.className = hit[1] ? "soft" : "on";
    return cell;
  }));
});

// ---- Recorded answers
let records = [];
let current = 0;
let shown = null; // the passage whose page is in the panel

// Model output is untrusted text even when recorded: sanitised, then maths rendered back in.
const MATH = [[/\$\$([\s\S]+?)\$\$/g, true], [/\$(?!\s)([^\n$]+?)(?<!\s)\$/g, false]];
function render(md) {
  const spans = [];
  let src = String(md);
  for (const [re, display] of MATH) {
    src = src.replace(re, (_, tex) => `MATHSPAN${spans.push({ tex, display }) - 1}ENDSPAN`);
  }
  return DOMPurify.sanitize(marked.parse(src)).replace(/MATHSPAN(\d+)ENDSPAN/g, (whole, i) => {
    const m = spans[i];
    return m ? katex.renderToString(m.tex, { displayMode: m.display, throwOnError: false }) : whole;
  });
}

// A list item holding a displayed formula becomes a formula row: its words on top, the formula,
// and its citations at the end of the row.
function formulaRows(answer) {
  for (const li of answer.querySelectorAll("li")) {
    const display = li.querySelector(":scope > .katex-display, :scope > p > .katex-display");
    if (!display) continue;
    const lead = document.createElement("span");
    lead.className = "lead";
    const cites = document.createElement("span");
    cites.className = "cites";
    const host = display.parentElement;
    for (const node of [...host.childNodes]) {
      if (node === display) continue;
      if (node.nodeType === 1 && node.classList.contains("cite")) cites.append(node);
      else if (display.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_PRECEDING) lead.append(node);
      else if (node.textContent.trim()) lead.append(node);
      else node.remove();
    }
    lead.normalize();
    if (lead.textContent.trim()) display.before(lead);
    display.after(cites);
    if (host !== li) host.replaceWith(...host.childNodes);
    li.classList.add("formula");
  }
}

const dateOf = (iso) =>
  new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" });

const tabs = () => [...document.querySelectorAll("#specimen-tabs [role=tab]")];

function show(i, focus = false) {
  current = i;
  const r = records[i];
  tabs().forEach((t, j) => {
    t.setAttribute("aria-selected", String(j === i));
    t.tabIndex = j === i ? 0 : -1;
  });
  if (focus) tabs()[i].focus();
  $("specimen").setAttribute("aria-labelledby", `tab-${i}`);
  $("specimen-question").textContent = r.question;
  const cited = new Set(r.passages.map((p) => p.n));
  const answer = $("specimen-answer");
  answer.innerHTML = render(r.answer).replace(/\[(\d{1,2})\]/g, (m, n) =>
    cited.has(+n) ? `<button class="cite" type="button" data-n="${n}" aria-pressed="false" aria-label="Show source ${n}">${n}</button>` : "");
  formulaRows(answer);
  pinCitations(answer);
  $("specimen-caption").textContent = `${r.source}. ${r.licence}. Recorded on ${dateOf(r.recorded)}.`;
  open(r.passages[0].n);
}

function open(n) {
  const r = records[current];
  const p = r.passages.find((x) => x.n === n);
  if (!p) return;
  shown = p;
  document.querySelectorAll("#specimen-answer .cite").forEach((c) => c.setAttribute("aria-pressed", String(+c.dataset.n === n)));
  // Headings of scanned pages are raw transcription, so the page alone names those.
  const heading = p.highlighted ? p.heading.split(" / ").pop() : "";
  $("specimen-where").textContent = p.highlighted
    ? `Source ${n}: page ${p.page}${heading ? `, ${heading}` : ""}`
    : `Source ${n}: page ${p.page}. A scanned page, so the passage isn’t marked.`;
  const img = $("specimen-page");
  img.classList.toggle("scan", !p.highlighted);
  img.src = p.image;
  img.alt = `Page ${p.page} of ${r.document}${p.highlighted ? ", the cited passage highlighted" : ""}`;
}

document.addEventListener("click", (e) => {
  const b = e.target.closest("#specimen-answer .cite");
  if (b) open(+b.dataset.n);
});

// Arrow keys move between the tabs, as in any tab list; Home and End jump to the ends.
$("specimen-tabs").addEventListener("keydown", (e) => {
  if (!records.length) return;
  const last = records.length - 1;
  const next = { ArrowRight: current + 1, ArrowLeft: current - 1, Home: 0, End: last }[e.key];
  if (next === undefined) return;
  e.preventDefault();
  show((next + records.length) % records.length, true);
});
tabs().forEach((t, i) => t.addEventListener("click", () => records.length && show(i)));

$("open-page").addEventListener("click", () => {
  if (!shown) return;
  const img = $("dialog-page");
  img.src = shown.image;
  img.alt = $("specimen-page").alt;
  $("page-dialog").showModal();
});
// A click on the backdrop closes the dialog too.
$("page-dialog").addEventListener("click", (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });

fetch("recorded.json", { cache: "no-cache" })  // always checks for a newer recording
  .then((r) => r.json())
  .then((data) => {
    records = data;
    tabs().forEach((t, i) => {
      if (records[i]) { t.textContent = records[i].label; t.title = records[i].document; } else t.remove();
    });
    show(0);
  })
  .catch(() => { $("specimen-answer").textContent = "The recorded answers could not be loaded."; });
