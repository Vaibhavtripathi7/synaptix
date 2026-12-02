// The recorded answers in the hero: real answers taken from the live site's cache, each citation
// opening the page it rests on. No API calls: this page works without a key or a pass.
import { pinCitations } from "./text.mjs";

const $ = (id) => document.getElementById(id);
let records = [];
let current = 0;
let shown = null; // the passage whose page is in the clipping

// Model output is untrusted text even when recorded: sanitised, then maths rendered back in.
const MATH = [[/\$\$([\s\S]+?)\$\$/g, true], [/\$(?!\s)([^\n$]+?)(?<!\s)\$/g, false]];
function render(md) {
  const spans = [];
  let src = String(md);
  for (const [re, display] of MATH) {
    src = src.replace(re, (_, tex) => `MATHSPAN${spans.push({ tex, display }) - 1}ENDSPAN`);
  }
  return DOMPurify.sanitize(marked.parse(src)).replace(/MATHSPAN(\d+)ENDSPAN/g, (whole, i) => {
    const s = spans[i];
    return s ? katex.renderToString(s.tex, { displayMode: s.display, throwOnError: false }) : whole;
  });
}

const dateOf = (iso) =>
  new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" });

function show(i) {
  current = i;
  const r = records[i];
  document.querySelectorAll("#specimen-tabs button").forEach((b, j) => b.setAttribute("aria-selected", String(j === i)));
  $("specimen-question").textContent = r.question;
  const cited = new Set(r.passages.map((p) => p.n));
  const answer = $("specimen-answer");
  answer.innerHTML = render(r.answer).replace(/\[(\d{1,2})\]/g, (m, n) =>
    cited.has(+n) ? `<button class="cite" type="button" data-n="${n}" aria-pressed="false" aria-label="Show source ${n}">${n}</button>` : "");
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
    : `Source ${n}: page ${p.page}. A scanned page, so the passage isn't marked.`;
  const img = $("specimen-page");
  img.src = p.image;
  img.alt = `Page ${p.page} of ${r.document}${p.highlighted ? ", the cited passage highlighted" : ""}`;
}

document.addEventListener("click", (e) => {
  const b = e.target.closest("#specimen-answer .cite");
  if (b) open(+b.dataset.n);
});

$("open-page").addEventListener("click", () => {
  if (!shown) return;
  const img = $("dialog-page");
  img.src = shown.image;
  img.alt = $("specimen-page").alt;
  $("page-dialog").showModal();
});
// A click on the backdrop closes the dialog too.
$("page-dialog").addEventListener("click", (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });

fetch("recorded.json")
  .then((r) => r.json())
  .then((data) => {
    records = data;
    $("specimen-tabs").replaceChildren(...records.map((r, i) => {
      const b = document.createElement("button");
      b.type = "button";
      b.setAttribute("role", "tab");
      b.textContent = r.label;
      b.title = r.document;
      b.onclick = () => show(i);
      return b;
    }));
    show(0);
  })
  .catch(() => { $("specimen-answer").textContent = "The recorded answers could not be loaded."; });
