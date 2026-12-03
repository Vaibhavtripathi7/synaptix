import * as pdfjs from "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.10.38/pdf.min.mjs";
import { cleanPassage, pinCitations } from "/text.mjs?v=20261203c";
pdfjs.GlobalWorkerOptions.workerSrc = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.10.38/pdf.worker.min.mjs";

const API = "/api/v1";
const $ = (id) => document.getElementById(id);
const state = {
  docs: [], samples: [], pass: null,
  item: null,          // what is open: { id, title, short, kind, pages, sample?, doc? }
  pdf: null, pdfFor: null, loading: 0,
  sources: [], at: 0, turn: null,  // the cited sources in view, which one is shown, and their answer
  playing: null,       // the recorded answer being played back, so a new one can stop it
};

// The five stages, as the server reports them and as the lights show them.
const CELLS = 44;
const STAGES = [
  { key: "rewrite", from: "expand", name: "Rewrite", doing: () => "Rewriting your question" },
  { key: "search", from: "search", name: "Search", doing: (pages) => (pages ? `Searching ${pages} pages` : "Searching") },
  { key: "rerank", from: "rerank", name: "Rerank", doing: () => "Reranking the passages", hot: true },
  { key: "answer", from: "answer", name: "Answer", doing: () => "Writing the answer" },
  { key: "remember", from: "remember", name: "Remember", doing: () => "Saving to the cache" },
];

// ---------- identity: an anonymous library per browser, the user's own Gemini key ----------
// The library token is 256 random bits and is the library: anyone holding it can read it,
// which is why it only leaves this browser as a request header or a link the user copies.
const store = {
  get: (k) => { try { return localStorage.getItem(`synaptix.${k}`) || ""; } catch { return ""; } },
  set: (k, v) => { try { v ? localStorage.setItem(`synaptix.${k}`, v) : localStorage.removeItem(`synaptix.${k}`); } catch {} },
};
function workspaceToken() {
  let t = store.get("workspace");
  if (!t) {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    t = btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    store.set("workspace", t);
  }
  return t;
}

// An invite code arrives once in the link (?pass=...), a library link as #library=... (after the
// #, so it never reaches the server or its logs). Both move into this browser's storage and out
// of the address bar at once, so they don't end up in screenshots, history or a shared URL.
let opened = "";
{
  const url = new URL(location.href);
  const code = url.searchParams.get("pass");
  if (code) { store.set("pass", code); url.searchParams.delete("pass"); }
  const lib = /(?:^|&)library=([A-Za-z0-9_-]{32,})/.exec(url.hash.slice(1));
  if (lib) {
    if (lib[1] !== store.get("workspace")) opened = "opened the library from your link";
    store.set("workspace", lib[1]);
    url.hash = "";
  }
  if (code || lib) history.replaceState(null, "", url.pathname + url.search);
}

function headers(extra = {}) {
  const h = { ...extra, "x-workspace": workspaceToken() };
  if (store.get("gemini")) h["x-gemini-key"] = store.get("gemini");
  if (store.get("pass")) h["x-demo-pass"] = store.get("pass");
  if (store.get("key")) h.authorization = `Bearer ${store.get("key")}`;
  return h;
}
// Every API call goes through here, so the identity headers are added in one place.
async function call(path, opts = {}) {
  const r = await fetch(API + path, { ...opts, headers: headers(opts.headers) });
  if (r.status === 403 || r.status === 429) {
    const detail = await r.clone().json().then((d) => String(d.detail || "")).catch(() => "");
    if (/link has expired/.test(detail)) {
      store.set("pass", "");  // a dead pass would refuse every later request too
      showPass(null);
      banner(detail);
      return call(path, opts);
    }
    if (/free questions|free uploads/.test(detail)) banner(detail);
  }
  if (r.status === 401 || r.status === 400) {
    const detail = await r.clone().json().then((d) => String(d.detail || "")).catch(() => "");
    if (/Gemini API key/.test(detail)) openKey("Add your Gemini key to read and ask your own documents.");
    else if (/invalid or missing API key/.test(detail)) {
      const key = prompt("This server requires an access key.");
      if (key) { store.set("key", key.trim()); return call(path, opts); }
    }
  }
  return r;
}
async function api(path, opts = {}) {
  const r = await call(path, { headers: { "content-type": "application/json" }, ...opts });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail?.toString?.() || r.statusText);
  return r.status === 204 ? null : r.json();
}
// Figures are library-scoped, and an <img src> cannot send headers: fetch, then show a blob.
async function hydrateImages(root) {
  for (const img of root.querySelectorAll("img[data-src]")) {
    const url = img.dataset.src;
    img.removeAttribute("data-src");
    const r = await fetch(url, { headers: headers() });
    if (r.ok) img.src = URL.createObjectURL(await r.blob());
  }
}

// ---------- the key and the library link ----------
let afterKey = null;
function openKey(why = "", then = null) {
  $("key-why").textContent = why || "Uploading and asking your own questions run on your own free Gemini key.";
  $("gemini-key").value = store.get("gemini");
  $("remove-key").hidden = !store.get("gemini");
  afterKey = then;
  if (!$("key-dialog").open) $("key-dialog").showModal();
  $("gemini-key").focus();
}
$("key-form").onsubmit = (e) => {
  const key = $("gemini-key").value.trim();
  if (!key) { e.preventDefault(); $("gemini-key").focus(); return; }
  store.set("gemini", key);
  keyButton();
  const then = afterKey;
  afterKey = null;
  then?.();  // still inside the click, so it may open the file chooser
};
$("key-cancel").onclick = () => { afterKey = null; $("key-dialog").close(); };
$("remove-key").onclick = () => { store.set("gemini", ""); keyButton(); $("key-dialog").close(); };
$("key-btn").onclick = () => openKey();
function keyButton() { $("key-btn").textContent = store.get("gemini") ? "Change key" : "Add key"; }

$("copy-link").onclick = async () => {
  const link = `${location.origin}/app/#library=${workspaceToken()}`;
  try {
    await navigator.clipboard.writeText(link);
    flash($("copy-link"), "Copied");
  } catch { prompt("Your library link. Anyone with it can read your documents:", link); }
};
function flash(button, text) {
  const was = button.textContent;
  button.textContent = text;
  setTimeout(() => (button.textContent = was), 1800);
}

// ---------- invite link: what is left on it ----------
function showPass(p) {
  state.pass = p;
  $("invite").hidden = !p;
  if (!p) return;
  const total = p.questions_allowed ?? p.questions_left;
  $("invite-count").textContent = `${p.questions_left} / ${total}`;
  const shown = Math.min(total, 40);
  const lights = $("invite-lights");
  lights.style.setProperty("--n", shown);
  lights.replaceChildren(...Array.from({ length: shown }, (_, i) => span(i < p.questions_left ? "on" : "")));
  const days = Math.max(0, Math.ceil((new Date(p.expires_at) - Date.now()) / 86400000));
  $("invite-valid").textContent = `Link valid ${days} more day${days === 1 ? "" : "s"}`;
}
async function refreshPass() {
  if (!store.get("pass")) return showPass(null);
  const r = await call("/pass");
  showPass(r.ok ? await r.json() : null);
}

// ---------- the library ----------
// The samples come first: recorded answers anyone can play, and live documents when the visitor's
// invite link opens the sample library. Then the visitor's own uploads.
function items() {
  const byId = new Map(state.docs.map((d) => [d.id, d]));
  const recorded = new Set(state.samples.map((s) => s.document_id));
  return [
    ...state.samples.map((s) => ({
      id: s.document_id, title: s.document, short: s.title, kind: s.kind, pages: s.pages, sample: s,
      doc: byId.get(s.document_id) || null,
    })),
    ...state.docs.filter((d) => !recorded.has(d.id)).map((d) => ({
      id: d.id, title: d.title || d.filename, short: d.title || d.filename,
      kind: d.shared ? "Sample" : null, pages: d.page_count, doc: d,
    })),
  ];
}
function renderLibrary() {
  $("documents").replaceChildren(...items().map((it, i) => {
    const li = document.createElement("li");
    const b = document.createElement("button");
    b.type = "button";
    b.className = "track";
    b.setAttribute("aria-current", String(state.item?.id === it.id));
    const d = it.doc;
    const status = d && d.status === "failed" ? `<span class="failed">Couldn’t read this file</span>`
      : d && d.status !== "ready" ? `<span class="busy">Reading pages…</span>`
      : it.pages ? `${it.pages} pages` : "";
    const tag = it.sample || it.kind === "Sample" ? `<span class="tag">Sample</span>` : "";
    b.innerHTML = `<span class="track-n">${String(i + 1).padStart(2, "0")}</span>
      <span><span class="track-title">${esc(it.title)}</span><span class="track-meta">${status}${tag}</span></span>`;
    b.onclick = () => (it.sample ? playSample(it) : openItem(it));
    li.append(b);
    return li;
  }));
}
async function loadDocs() {
  try { state.docs = await api("/documents"); } catch { state.docs = []; }
  renderLibrary();
  fillCompare();
  if (state.item?.doc) {
    const fresh = state.docs.find((d) => d.id === state.item.id);
    const it = fresh && fresh.status !== state.item.doc.status && items().find((x) => x.id === fresh.id);
    if (it) openItem(it);
  }
  if (state.docs.some((d) => !["ready", "failed"].includes(d.status))) setTimeout(loadDocs, 4000);
}
async function loadSamples() {
  try { state.samples = await (await fetch("/recorded.json", { cache: "no-cache" })).json(); } catch { state.samples = []; }
}

// ---------- uploading ----------
const canUpload = () => !!store.get("gemini") || (state.pass?.uploads_left ?? 0) > 0;
function chooseFile() {
  if (!canUpload()) return openKey("Add your Gemini key to read your own PDF.", () => $("file").click());
  $("file").click();
}
$("upload-btn").onclick = chooseFile;
$("file").onchange = (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (file) upload(file);
};
async function upload(file) {
  if (!canUpload()) return openKey("Add your Gemini key to read your own PDF.", () => upload(file));
  const body = new FormData();
  body.append("file", file);
  banner("uploading…");
  try {
    const r = await call("/documents", { method: "POST", body });
    const doc = await r.json();
    if (!r.ok) throw new Error(doc.detail || r.statusText);
    banner("");
    await loadDocs();
    const it = items().find((x) => x.id === doc.id);
    if (it) openItem(it);
  } catch (err) { banner(`the upload failed: ${err.message}`); }
}
function wireDrop(zone) {
  zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("over"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("over"));
  zone.addEventListener("drop", (e) => {
    e.preventDefault();
    zone.classList.remove("over");
    const file = [...e.dataTransfer.files].find((f) => f.type === "application/pdf");
    if (file) upload(file);
    else banner("that isn't a PDF");
  });
}

// ---------- what the reading column shows ----------
function header(it) {
  $("doc-title").textContent = it ? it.short : "No document open";
  const d = it?.doc;
  const meta = !it ? ""
    : d && d.status === "failed" ? "Couldn’t read this file"
    : d && d.status !== "ready" ? "Reading pages…"
    : [it.kind, it.pages && `${it.pages} pages`].filter(Boolean).join(" · ");
  $("doc-meta").textContent = meta;
  $("doc-meta").hidden = !meta;
  $("question").placeholder = !it ? "Pick a sample, or upload a PDF, then ask…"
    : it.sample ? `Ask a follow-up about ${/handwritten/i.test(it.kind || "") ? "these notes" : "this paper"}…`
    : "Ask this document…";
}

function welcome() {
  stopPlayback();
  state.item = null;
  header(null);
  selectTab("ask");
  const n = state.samples.length;
  const count = ["No", "One sample is", "Two samples are", "Three samples are"][n] || `${n} samples are`;
  const cards = state.samples.map((s, i) => {
    const cover = s.cover?.image
      ? `<span class="cover"><img src="/${esc(s.cover.image)}" alt="" style="object-position:${esc(s.cover.position || "50% 30%")}"></span>`
      : `<span class="cover dark"><span>${esc(s.cover?.text || s.kind)}</span></span>`;
    return `<button type="button" class="sample" data-i="${i}">${cover}<span class="sample-body">
      <span class="sample-title">${esc(s.title)}</span>
      <span class="sample-meta">${esc(s.kind)} · ${s.pages} pages</span>
      <span class="sample-q">“${esc(s.question)}”</span>
      <span class="sample-go">Ask this →</span></span></button>`;
  }).join("");
  $("thread").innerHTML = `<div class="welcome">
    <h2>Pick a document to start</h2>
    <p class="intro">${n ? `${count} ready to try, no key needed. ` : ""}Every answer cites the page it came from, and that page opens on the right.</p>
    ${n ? `<div class="samples">${cards}</div>` : ""}
    ${n ? `<p class="hand-note" aria-hidden="true">↑ start with the handwritten one, it’s the fun one</p>` : ""}
    <div class="drop" id="drop">
      <div><p class="drop-title">Or drop your own PDF here</p>
      <p class="drop-sub">Lecture slides, papers, scanned handwriting. Uses your Gemini key or your invite link.</p></div>
      <button type="button" class="ghostbtn strong" id="choose-file">Choose a file</button>
    </div></div>`;
  $("thread").querySelectorAll(".sample").forEach((b) => {
    b.onclick = () => playSample(items().find((x) => x.id === state.samples[+b.dataset.i].document_id));
  });
  $("choose-file").onclick = chooseFile;
  wireDrop($("drop"));
  evidenceEmpty();
  renderLibrary();
  resetPanels();
}

function openItem(it) {
  stopPlayback();
  state.item = it;
  header(it);
  renderLibrary();
  evidenceEmpty();
  resetPanels();
  const d = it.doc;
  $("thread").innerHTML = d && d.status === "failed"
    ? `<div class="doc-hint"><h2>Couldn’t read this file</h2><p>${esc(d.error || "The PDF could not be parsed.")}</p></div>`
    : d && d.status !== "ready"
      ? `<div class="doc-hint"><h2>Reading this PDF</h2><p>Scanned and handwritten pages are read by a vision model, so a long deck can take a minute. It turns ready in the library on its own.</p></div>`
      : `<div class="doc-hint"><h2>Ask anything about it</h2><p>Every answer cites its pages, and each page opens on the right, with the passage marked on typed pages.</p></div>`;
  if (d?.status === "ready") ensurePdf(d.id).catch(() => {});
}

// ---------- tabs ----------
const tabs = () => [...document.querySelectorAll("#tabs [role=tab]")];
function selectTab(name, focus = false) {
  tabs().forEach((t) => {
    const on = t.id === `tab-${name}`;
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
    $(t.getAttribute("aria-controls")).hidden = !on;
    if (on && focus) t.focus();
  });
  if (name === "summary") showSummary();
  if (name === "analysis") loadAnalyses();
}
tabs().forEach((t) => (t.onclick = () => selectTab(t.id.slice(4))));
$("tabs").addEventListener("keydown", (e) => {
  const all = tabs();
  const i = all.findIndex((t) => t.getAttribute("aria-selected") === "true");
  const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: all.length - 1 }[e.key];
  if (next === undefined) return;
  e.preventDefault();
  selectTab(all[(next + all.length) % all.length].id.slice(4), true);
});

// ---------- the progress lights ----------
// A light is lit when its time has passed and it falls inside its own stage. Eight lights a
// second until the run goes past 5.5 s; then the row compresses so it still fits.
class Progress {
  constructor(box, pages, plan = null) {
    this.box = box;
    this.pages = pages;
    this.plan = plan;      // recorded playback: every stage's [start, end] is known up front
    this.ends = {};        // live: when each finished stage ended, in seconds since the start
    this.skipped = {};
    this.t0 = performance.now();
    box.innerHTML = `<div class="working-head"><p class="working-now"></p><span class="working-clock">0.0 s</span></div>
      <div class="stages"><div class="stages-inner">${STAGES.map((s) => `<div class="stage">
        <span class="stage-name">${s.name}</span>
        <div class="lights" aria-hidden="true">${"<span></span>".repeat(CELLS)}</div>
        <span class="stage-mark"></span></div>`).join("")}</div></div>
      <p class="working-foot">Every step has a time limit. If rewriting or reranking runs slow, it’s skipped, and the answer still comes.</p>`;
    this.rows = [...box.querySelectorAll(".stage")];
    this.timer = setInterval(() => this.render(), 125);
    this.render();
  }
  elapsed() { return (performance.now() - this.t0) / 1000; }
  // A live stage event: its duration, so it ends where the previous one ended plus that.
  finished(key, seconds, skipped) {
    const i = STAGES.findIndex((s) => s.key === key);
    if (i < 0) return;
    const start = i > 0 ? this.ends[STAGES[i - 1].key] ?? 0 : 0;
    this.ends[key] = start + seconds;
    if (skipped) this.skipped[key] = true;
    this.render();
  }
  span(i) {
    if (this.plan) return this.plan[i];
    const start = i > 0 ? this.ends[STAGES[i - 1].key] : 0;
    if (start === undefined) return null;  // not started yet
    return [start, this.ends[STAGES[i].key]];
  }
  render(t = this.plan ? this.playT ?? 0 : this.elapsed()) {
    const ends = this.plan ? this.plan.map((p) => p[1]) : Object.values(this.ends);
    const scale = Math.max(5.5, t, ...ends) / CELLS;
    let now = null;
    this.rows.forEach((row, i) => {
      const s = STAGES[i];
      const span = this.span(i);
      const [a, b] = span || [Infinity, Infinity];
      const done = b !== undefined && t >= b;
      const running = !done && t >= a;
      if (running && !now) now = s;
      row.className = `stage${done ? " done" : running ? " running" : ""}`;
      row.querySelector(".stage-mark").textContent = this.skipped[s.key] ? "skipped" : done ? "✓" : running ? "…" : "";
      const lights = row.querySelector(".lights").children;
      for (let c = 0; c < CELLS; c++) {
        const ct = c * scale;
        const inStage = !this.skipped[s.key] && ct >= a && ct < (b ?? t);
        lights[c].className = inStage && ct < t ? (s.hot ? "hot" : "on") : inStage && this.plan ? "due" : "";
      }
    });
    this.box.querySelector(".working-now").textContent = `${(now || STAGES[3]).doing(this.pages)}…`;
    this.box.querySelector(".working-clock").textContent = `${t.toFixed(1)} s`;
  }
  stop() { clearInterval(this.timer); }
}

// The receipt under an answer: the same five stages in one row, and the real timings.
function receipt(t, { cached = false, recorded = "", degraded = [] } = {}) {
  const v = (x) => (x < 10 ? x.toFixed(1) : Math.round(x));
  const div = document.createElement("div");
  div.className = "receipt";
  let text;
  if (cached) text = `${v(t.total ?? 0)} s · from the cache, no model call`;
  else {
    const part = (key, label) => (degraded.includes(key) ? `${label} skipped` : t[key] != null ? `${label} ${v(t[key])}` : null);
    text = [`${v(t.total ?? 0)} s`, part("rewrite", "rewrite"), part("search", "search"), part("rerank", "rerank"), part("answer", "answer")]
      .filter(Boolean).join(" · ");
  }
  if (recorded) text += ` · recorded ${dateOf(recorded)}`;
  let cells = "";
  if (!cached) {
    const scale = Math.max(5.5, t.total ?? 0) / CELLS;
    let at = 0;
    const spans = STAGES.slice(0, 4).map((s) => {
      const len = degraded.includes(s.key) ? 0 : t[s.key] ?? 0;
      const span = [at, at + len, s.hot];
      at += t[s.key] ?? 0;
      return span;
    });
    for (let c = 0; c < CELLS; c++) {
      const ct = c * scale;
      const hit = spans.find(([a, b]) => ct >= a && ct < b);
      cells += hit ? `<span class="${hit[2] ? "hot" : "on"}"></span>` : "<span></span>";
    }
  }
  div.innerHTML = `${cells ? `<div class="lights" aria-hidden="true">${cells}</div>` : ""}
    <span class="receipt-text">${esc(text)}</span>
    <span class="receipt-actions"><button type="button" class="ghostbtn" data-act="copy">Copy</button>${state.samples.length ? `<button type="button" class="ghostbtn" data-act="back">Back to samples</button>` : ""}</span>`;
  return div;
}
const dateOf = (iso) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "long" });

// ---------- a turn: one question and its answer ----------
function newTurn(question) {
  const thread = $("thread");
  if (!thread.querySelector(".turn")) thread.replaceChildren();  // the welcome or the hint goes
  const turn = document.createElement("div");
  turn.className = "turn";
  turn.innerHTML = `<div class="q"><p></p></div><div class="working" role="status" aria-live="polite"></div>
    <article class="answer" aria-live="polite" aria-busy="true" hidden><div class="answer-text"></div></article>`;
  turn.querySelector(".q p").textContent = question;
  thread.append(turn);
  turn.scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  return turn;
}
function showAnswer(turn) {
  turn.progress?.stop();
  turn.querySelector(".working")?.remove();
  turn.querySelector(".answer").hidden = false;
}
function fail(turn, message) {
  turn.progress?.stop();
  turn.querySelector(".working")?.remove();
  const a = turn.querySelector(".answer");
  a.hidden = false;
  a.setAttribute("aria-busy", "false");
  a.querySelector(".answer-text").innerHTML = `<p class="failed">${esc(message)}</p>`;
  evidenceEmpty();
}

// Renders the answer so far: Markdown and maths, [n] as citation buttons, formulas as rows.
function renderAnswer(turn, markdown, valid) {
  const el = turn.querySelector(".answer-text");
  el.innerHTML = renderMarkdown(markdown).replace(/\[(\d{1,2})\]/g, (m, n) =>
    valid.has(+n) ? `<button type="button" class="cite" data-n="${n}" aria-pressed="false" aria-label="Open source ${n}">${n}</button>` : "");
  formulaRows(el);
  pinCitations(el);
  const shown = state.turn === turn ? state.sources[state.at]?.n : null;
  el.querySelectorAll(".cite").forEach((c) => c.setAttribute("aria-pressed", String(+c.dataset.n === shown)));
}
// A list item holding a displayed formula becomes a row: its words, the formula, its citations.
function formulaRows(root) {
  for (const li of root.querySelectorAll("li")) {
    const display = li.querySelector(":scope > .katex-display, :scope > p > .katex-display");
    if (!display) continue;
    const host = display.parentElement;
    const lead = document.createElement("span");
    lead.className = "lead";
    const cites = document.createElement("span");
    cites.className = "cites";
    for (const node of [...host.childNodes]) {
      if (node === display) continue;
      if (node.nodeType === 1 && node.classList.contains("cite")) cites.append(node);
      else if (node.textContent.trim()) lead.append(node);
      else node.remove();
    }
    lead.innerHTML = lead.innerHTML.trim().replace(/:(\s*<\/(?:strong|em|b)>)?$/, "$1");
    display.before(lead);
    display.after(cites);
    // Inline maths can wrap at = and +, so a long formula breaks across lines instead of scrolling.
    const tex = display.querySelector('annotation[encoding="application/x-tex"]')?.textContent;
    if (tex) {
      const math = document.createElement("span");
      math.className = "formula-math";
      math.innerHTML = katex.renderToString(`\\displaystyle ${tex}`, { displayMode: false, throwOnError: false });
      display.replaceWith(math);
    }
    if (host !== li) host.replaceWith(...host.childNodes);
    li.classList.add("formula");
  }
}
const cited = (markdown) => [...new Set([...markdown.matchAll(/\[(\d{1,2})\]/g)].map((m) => +m[1]))];

// ---------- a recorded sample answer, played at its real timings ----------
function stopPlayback() {
  if (state.playing) { clearInterval(state.playing.timer); state.playing.turn.progress?.stop(); state.playing = null; }
}
function playSample(it) {
  if (!it) return;
  stopPlayback();
  state.item = it;
  header(it);
  renderLibrary();
  resetPanels();
  selectTab("ask");
  $("thread").replaceChildren();
  const s = it.sample;
  const turn = newTurn(s.question);
  evidenceWaiting();
  const t = s.timings;
  const plan = [];
  let at = 0;
  for (const k of ["rewrite", "search", "rerank", "answer"]) { plan.push([at, at + (t[k] || 0)]); at += t[k] || 0; }
  const firstWord = at;
  plan.push([t.total, t.total + 0.125]);  // the cache write, once the answer is complete
  turn.progress = new Progress(turn.querySelector(".working"), s.pages, plan);
  const valid = new Set(s.passages.map((p) => p.n));
  const lines = s.answer.split("\n");
  const started = performance.now();
  const play = { turn, timer: 0 };
  state.playing = play;
  play.timer = setInterval(() => {
    const now = (performance.now() - started) / 1000;
    if (now < firstWord) { turn.progress.playT = now; turn.progress.render(now); return; }
    if (turn.querySelector(".working")) showAnswer(turn);
    // The rest of the answer arrives over the time it took to stream, line by line.
    const share = Math.min(1, (now - firstWord) / Math.max(0.1, t.total - firstWord));
    renderAnswer(turn, lines.slice(0, Math.ceil(lines.length * share)).join("\n"), valid);
    if (share < 1) return;
    clearInterval(play.timer);
    state.playing = null;
    finishTurn(turn, s.answer, recordedSources(s), receipt(t, { recorded: s.recorded, degraded: s.degraded || [] }));
  }, 125);
}
const recordedSources = (s) => {
  const order = cited(s.answer);
  return s.passages.slice().sort((a, b) => order.indexOf(a.n) - order.indexOf(b.n))
    .map((p) => ({ n: p.n, page: p.page, pages: s.pages, image: `/${p.image}`, width: p.width, height: p.height,
      highlighted: p.highlighted, document: s.document }));
};
function finishTurn(turn, markdown, sources, receiptEl) {
  turn.querySelector(".answer").setAttribute("aria-busy", "false");
  turn.querySelector(".answer").append(receiptEl);
  turn.sources = sources;
  turn.markdown = markdown;
  if (sources.length) setSources(turn, 0, false);
  else evidenceEmpty();
}

// ---------- a live question, streamed with its stages ----------
$("ask-form").onsubmit = (e) => {
  e.preventDefault();
  const question = $("question").value.trim();
  if (question) askLive(question, $("style").value);
};
$("question").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("ask-form").requestSubmit(); }
});

async function askLive(question, style) {
  const it = state.item;
  if (!it) { banner("pick a sample or upload a PDF first"); return; }
  if (it.sample && !it.doc) {
    // Without an invite link the samples are recorded answers only; the live ones need the link.
    $("question").value = "";
    stopPlayback();
    const turn = newTurn(question);
    fail(turn, "Your own questions about the samples come with an invite link. With your Gemini key, upload a PDF and ask it anything.");
    return;
  }
  if (it.doc.status !== "ready") { banner("this document is still being read"); return; }
  if (!store.get("gemini") && !state.pass) {
    openKey("Add your Gemini key to ask your own questions.", () => askLive(question, style));
    return;
  }
  stopPlayback();
  $("question").value = "";
  $("ask-btn").disabled = true;
  const turn = newTurn(question);
  turn.progress = new Progress(turn.querySelector(".working"), it.pages);
  evidenceWaiting();
  let text = "";
  let passages = [];
  try {
    const r = await call("/query", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ question, document_ids: [it.id], style, stream: true }),
    });
    if (!r.ok) throw new Error(await r.json().then((d) => d.detail).catch(() => r.statusText));
    for await (const ev of sse(r)) {
      if (ev.event === "stage") turn.progress.finished(STAGES.find((s) => s.from === ev.data.stage)?.key, ev.data.s, ev.data.skipped);
      else if (ev.event === "passages") passages = ev.data;
      else if (ev.event === "token") {
        if (!text) showAnswer(turn);
        text += ev.data;
        renderAnswer(turn, text, new Set(passages.map((p) => p.n)));
      } else if (ev.event === "done") {
        if (!text) showAnswer(turn);
        renderAnswer(turn, text, new Set(passages.map((p) => p.n)));
        hydrateFigures(turn, text, passages);
        const tm = ev.data.timings || {};
        const t = { rewrite: tm.expand, search: tm.search, rerank: tm.rerank, answer: tm.first_token, total: tm.total };
        const order = cited(text);
        const sources = order.map((n) => passages.find((p) => p.n === n)).filter(Boolean)
          .map((p) => ({ n: p.n, page: p.page_start, pages: it.pages, passage: p, document: it.title }));
        const deg = (ev.data.degraded || []).map((d) => (d === "expand" ? "rewrite" : d));
        finishTurn(turn, text, sources, receipt(t, { cached: !!ev.data.cached, degraded: deg }));
      } else if (ev.event === "error") throw new Error(ev.data.detail);
    }
  } catch (err) { fail(turn, `Couldn’t answer: ${err.message}`); }
  $("ask-btn").disabled = false;
  refreshPass();
}
async function* sse(response) {
  const reader = response.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i);
      buf = buf.slice(i + 2);
      const event = /^event: (.*)$/m.exec(block)?.[1];
      const data = /^data: (.*)$/m.exec(block)?.[1];
      if (event && data) yield { event, data: JSON.parse(data) };
    }
  }
}
// A cited passage that is a figure shows the figure under the answer.
function hydrateFigures(turn, text, passages) {
  const used = new Set(cited(text));
  const figures = passages.filter((p) => used.has(p.n) && p.images?.length).map((p) =>
    `<figure><img data-src="${esc(p.images[0])}" alt="Figure cited as source ${p.n}">
      <figcaption><button type="button" class="cite" data-n="${p.n}" aria-pressed="false" aria-label="Open source ${p.n}">${p.n}</button> page ${p.page_start}</figcaption></figure>`).join("");
  if (!figures) return;
  turn.querySelector(".answer-text").insertAdjacentHTML("beforeend", figures);
  hydrateImages(turn);
}

// Citation chips, receipt buttons: one listener for every turn.
$("thread").addEventListener("click", (e) => {
  const turn = e.target.closest(".turn");
  const chip = e.target.closest(".cite");
  if (chip && turn?.sources) {
    const i = turn.sources.findIndex((s) => s.n === +chip.dataset.n);
    if (i >= 0) setSources(turn, i, true);
    return;
  }
  const act = e.target.closest("[data-act]")?.dataset.act;
  if (act === "back") welcome();
  if (act === "copy" && turn?.markdown) {
    const text = turn.querySelector(".answer-text").innerText;
    navigator.clipboard.writeText(text).then(() => flash(e.target, "Copied")).catch(() => {});
  }
});

// ---------- the evidence panel ----------
function showOnly(id) {
  for (const x of ["ev-empty", "ev-wait", "ev-source"]) $(x).hidden = x !== id;
}
function evidenceEmpty() {
  state.sources = [];
  state.turn = null;
  $("ev-title").textContent = "Nothing cited yet";
  $("prev").disabled = $("next").disabled = true;
  showOnly("ev-empty");
}
function evidenceWaiting() {
  state.sources = [];
  $("ev-title").textContent = "Waiting for citations";
  $("prev").disabled = $("next").disabled = true;
  showOnly("ev-wait");
}
function setSources(turn, i, focus) {
  state.turn = turn;
  state.sources = turn.sources;
  showSource(i, focus);
}
async function showSource(i, focus = true) {
  const src = state.sources[i];
  if (!src) return;
  state.at = i;
  showOnly("ev-source");
  $("prev").disabled = i === 0;
  $("next").disabled = i === state.sources.length - 1;
  document.querySelectorAll(".turn .cite").forEach((c) =>
    c.setAttribute("aria-pressed", String(c.closest(".turn") === state.turn && +c.dataset.n === src.n)));
  $("pills").replaceChildren(...state.sources.map((s, j) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "pill";
    b.setAttribute("aria-pressed", String(j === i));
    b.innerHTML = `<i>${s.n}</i>${j === i ? `Page ${s.page}` : `Source ${s.n}`}`;
    b.onclick = () => showSource(j);
    return b;
  }));
  const title = (page) => `Source ${src.n} · page ${page}${src.pages ? ` of ${src.pages}` : ""}`;
  $("ev-title").textContent = title(src.page);
  if (focus) $("ev-title").focus();
  if (src.image) {  // a recorded sample: the page as it was captured, highlight included
    $("stage").hidden = true;
    $("ev-text").hidden = true;
    const img = $("ev-image");
    img.hidden = false;
    if (src.width) { img.width = src.width; img.height = src.height; }
    img.src = src.image;
    img.alt = `Page ${src.page} of ${src.document}${src.highlighted ? ", the cited passage highlighted" : ""}`;
    $("ev-info").hidden = src.highlighted;
    return;
  }
  // A live answer: the real page, drawn by pdf.js, with the cited elements marked.
  $("ev-image").hidden = true;
  const p = src.passage;
  const path = p.heading_path?.[0] === p.title ? p.heading_path.slice(1) : p.heading_path || [];
  $("passage").innerHTML = `<p class="where">${esc(path.join(" › "))}</p>${renderMarkdown(cleanPassage(p.text || ""))}`;
  $("ev-text").hidden = false;
  try {
    const [pdf, elements] = await Promise.all([
      ensurePdf(p.document_id),
      Promise.all(p.chunk_ids.map((c) => api(`/documents/${p.document_id}/chunks/${c}`))).then((x) => x.flat()),
    ]);
    if (state.sources[state.at] !== src) return;  // another source was picked meanwhile
    const boxes = elements.filter((el) => el.bbox);
    const page = boxes[0]?.page ?? p.page_start;
    $("ev-title").textContent = title(page);
    $("ev-info").hidden = boxes.length > 0;
    await showPage(pdf, page, boxes);
  } catch { $("stage").hidden = true; }
}
$("prev").onclick = () => showSource(state.at - 1);
$("next").onclick = () => showSource(state.at + 1);

async function ensurePdf(id) {
  if (state.pdfFor === id && state.pdf) return state.pdf;
  // A large PDF can finish loading after a newer selection; only the latest may be kept.
  const load = ++state.loading;
  const pdf = await pdfjs.getDocument({ url: `${API}/documents/${id}/file`, httpHeaders: headers() }).promise;
  if (load !== state.loading) { pdf.destroy(); throw new Error("superseded"); }
  state.pdf?.destroy();
  state.pdf = pdf;
  state.pdfFor = id;
  return pdf;
}
async function showPage(pdf, n, boxes) {
  n = Math.max(1, Math.min(n, pdf.numPages));
  const page = await pdf.getPage(n);
  const width = $("ev-body").clientWidth - 48;
  const scale = Math.min(1.6, width / page.getViewport({ scale: 1 }).width);
  const viewport = page.getViewport({ scale });
  const canvas = $("canvas");
  canvas.width = viewport.width;
  canvas.height = viewport.height;
  await page.render({ canvasContext: canvas.getContext("2d"), viewport }).promise;
  $("stage").hidden = false;
  drawMarks(page, viewport, boxes.filter((b) => b.page === n));
}
// PyMuPDF boxes are top-left-origin points relative to the crop box; pdf.js user space is
// bottom-left-origin, so convert through the page's view box and the viewport transform.
function drawMarks(page, viewport, boxes) {
  const [vx0, , , vy1] = page.view;
  const marks = $("marks");
  marks.replaceChildren(...boxes.map((el) => {
    const [x0, y0, x1, y1] = el.bbox;
    const [ax, ay] = viewport.convertToViewportPoint(vx0 + x0, vy1 - y0);
    const [bx, by] = viewport.convertToViewportPoint(vx0 + x1, vy1 - y1);
    const m = document.createElement("div");
    m.className = "mark";
    m.style.cssText = `left:${Math.min(ax, bx)}px;top:${Math.min(ay, by)}px;width:${Math.abs(bx - ax)}px;height:${Math.abs(by - ay)}px`;
    return m;
  }));
  const first = marks.firstElementChild;
  if (first) {
    const scroller = $("ev-body");  // scroll only the evidence panel, never the window
    scroller.scrollTo({ top: $("stage").offsetTop + first.offsetTop - scroller.clientHeight / 3,
      behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  }
}

// ---------- summary, analysis, graph: these need a document the server can read ----------
const NEEDS_DOC = "The samples’ summaries, study guides and graphs come with an invite link. Upload your own PDF to make them for it.";
function resetPanels() {
  $("summary").innerHTML = "";
  $("analysis").innerHTML = "";
  $("graph").replaceChildren();
  $("graph-stats").textContent = "";
  fillCompare();
}
function readyDoc() {
  const d = state.item?.doc;
  return d && d.status === "ready" ? d : null;
}
function showSummary() {
  const d = readyDoc();
  if (!state.item) { $("summary").innerHTML = `<p class="quiet">Open a document to summarise it.</p>`; return; }
  if (!d) { $("summary").innerHTML = `<p class="quiet">${state.item.sample ? NEEDS_DOC : "This document isn’t ready yet."}</p>`; return; }
  $("summary").innerHTML = d.summary ? renderMarkdown(d.summary)
    : `<button type="button" class="ghostbtn strong" id="summarise">Summarise this document</button>`;
  $("summarise")?.addEventListener("click", summarise);
}
async function summarise() {
  const d = readyDoc();
  $("summary").innerHTML = `<p class="quiet">Summarising…</p>`;
  try {
    const { summary } = await api(`/documents/${d.id}/summary`, { method: "POST" });
    d.summary = summary;
    $("summary").innerHTML = renderMarkdown(summary);
  } catch (err) { $("summary").innerHTML = `<p class="quiet">Couldn’t summarise: ${esc(err.message)}</p>`; }
}

const STAGE_TITLES = { outline: "Study outline", practice: "Practice questions", comparison: "Comparison" };
const FIELD_TITLES = {
  key_concepts: "Key concepts", formulas: "Formulas", worked_examples: "Worked examples",
  pitfalls: "Watch out for", questions: "Questions", data_and_setup: "Data and setup",
  strengths_and_limitations: "Strengths and limitations",
};
// Each schema field renders to its own shape; anything unlisted falls back to `.text`.
const ITEM = {
  key_concepts: (c) => `<strong>${esc(c.name)}</strong> — ${inline(c.explanation)}`,
  formulas: (f) => `<strong>${esc(f.name)}</strong>${renderMarkdown(`$$${f.latex}$$`)}<span class="symbols">${inline(f.symbols)}</span>`,
  questions: (q) => `<div>${inline(q.question)}<span class="tag">${esc(q.difficulty)}</span></div><div>${inline(q.answer)}</div>`,
};
const inline = (md) => renderMarkdown(md).replace(/^<p>/, "").replace(/<\/p>\s*$/, "");
async function loadAnalyses() {
  const d = readyDoc();
  const box = $("analysis");
  $("run-study-guide").disabled = !d;
  if (!d) { box.innerHTML = `<p class="quiet">${state.item?.sample ? NEEDS_DOC : "Open a ready document to make a study guide."}</p>`; return; }
  const runs = await api(`/analyses?document_id=${d.id}`).catch(() => []);
  if (!runs.length) { box.innerHTML = `<p class="quiet">No study guides yet for this document.</p>`; return; }
  box.replaceChildren(...runs.map(renderRun));
  if (runs.some((r) => ["queued", "running"].includes(r.status))) setTimeout(loadAnalyses, 5000);
}
function renderRun(run) {
  const div = document.createElement("div");
  div.className = "run";
  const when = new Date(run.created_at).toLocaleString();
  const kind = run.kind === "study_guide" ? "Study guide" : "Comparison";
  if (run.status !== "done") {
    div.innerHTML = `<p class="head">${kind}, ${when}</p><p class="quiet">${
      run.status === "failed" ? `Failed: ${esc(run.error)}` : "Working through the document…"}</p>`;
    return div;
  }
  let html = `<p class="head">${kind}, ${when}</p>`;
  for (const [stage, { output }] of Object.entries(run.result)) {
    html += `<section><h3>${STAGE_TITLES[stage] || stage}</h3>`;
    for (const [field, value] of Object.entries(output)) {
      if (typeof value === "string") { html += inline(value); continue; }
      if (!value.length) continue;
      const item = ITEM[field] || ((x) => inline(x.text ?? String(x)));
      html += `<h4>${FIELD_TITLES[field] || field.replaceAll("_", " ")}</h4><ul>`;
      html += value.map((x) => `<li>${item(x)}</li>`).join("");
      html += "</ul>";
    }
    html += "</section>";
  }
  div.innerHTML = html;
  return div;
}
// Comparison candidates: every other ready document the server can read.
function fillCompare() {
  const others = state.docs.filter((d) => d.status === "ready" && d.id !== state.item?.id);
  $("compare-with").replaceChildren(...others.map((d) => new Option(d.title || d.filename, d.id)));
  $("run-comparison").disabled = !others.length || !readyDoc();
}
$("run-study-guide").onclick = () => startAnalysis({ kind: "study_guide", document_ids: [readyDoc()?.id] });
$("run-comparison").onclick = () => {
  const other = $("compare-with").value;
  if (other) startAnalysis({ kind: "comparison", document_ids: [readyDoc()?.id, other] });
};
async function startAnalysis(body) {
  if (!readyDoc()) return;
  if (!store.get("gemini") && !state.pass) { openKey("Add your Gemini key to make study guides."); return; }
  try { await api("/analyses", { method: "POST", body: JSON.stringify(body) }); loadAnalyses(); }
  catch (err) { banner(`couldn’t start: ${err.message}`); }
}

const TYPE_COLOR = { organisation: "#7a5410", person: "#8a3a2f", product: "#3f6b4f", technology: "#2e5a6b", method: "#2e5a6b", metric: "#b88a2e", location: "#6f6a60", concept: "#9a9488" };
$("build-graph").onclick = async () => {
  const d = readyDoc();
  if (!d) { $("graph-stats").textContent = state.item?.sample ? NEEDS_DOC : "Open a ready document first."; return; }
  if (!store.get("gemini") && !state.pass) { openKey("Add your Gemini key to build the graph."); return; }
  $("graph-stats").textContent = "Finding the entities…";
  try {
    const g = await api(`/documents/${d.id}/graph`, { method: "POST" });
    $("graph-stats").textContent = `${g.nodes.length} entities, ${g.edges.length} relations`;
    const nodes = g.nodes.map((n) => ({ id: n.id, label: n.name, value: n.mentions, color: TYPE_COLOR[n.type] || TYPE_COLOR.concept, title: n.type }));
    const edges = g.edges.map((e) => ({ from: e.source, to: e.target, label: e.predicate, title: e.pages ? `pp. ${e.pages[0]}–${e.pages[1]}` : "" }));
    new vis.Network($("graph"), { nodes, edges }, {
      nodes: { shape: "dot", scaling: { min: 8, max: 26 }, font: { face: "IBM Plex Sans", size: 13, color: "#2e2b26" }, borderWidth: 0 },
      edges: { color: { color: "#b8b2a6" }, font: { face: "IBM Plex Sans", size: 10, color: "#6f6a60", strokeWidth: 0 }, arrows: "to", smooth: { type: "continuous" } },
      physics: { stabilization: { iterations: 200 }, barnesHut: { gravitationalConstant: -6000, springLength: 140 } },
      interaction: { hover: true },
    });
  } catch (err) { $("graph-stats").textContent = `Couldn’t build the graph: ${err.message}`; }
};

// ---------- rendering untrusted text ----------
// Every piece of model- or document-derived HTML passes through here, so this is where untrusted
// text becomes markup. Two hazards:
//  * Markdown eats maths (`V_m \sin` turns into italics), so maths spans are lifted out first
//    and rendered back in with KaTeX afterwards.
//  * `marked` passes raw HTML through. A PDF can instruct the model to emit
//    `<img onerror=...>`, and a script running here can read the user's Gemini key and library
//    token. So the Markdown output is sanitised before the maths goes back in (KaTeX escapes its
//    own input), and the server's Content-Security-Policy stops inline script and outbound
//    requests even if something slipped past.
const MATH_RE = [
  [/\$\$([\s\S]+?)\$\$/g, true],
  [/\\\[([\s\S]+?)\\\]/g, true],
  [/\\\(([\s\S]+?)\\\)/g, false],
  [/\$(?!\s)([^\n$]+?)(?<!\s)\$/g, false],
];
// Links in rendered output come from model or document text: open them in a new tab with no
// handle back to this page (reverse tabnabbing) and no referrer. DOMPurify already removes
// javascript: URLs and event handlers; this is about ordinary links.
DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName === "A" && node.hasAttribute("href")) {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer nofollow");
  }
});
function renderMarkdown(md) {
  const spans = [];
  let src = String(md ?? "");
  for (const [re, display] of MATH_RE) {
    src = src.replace(re, (_, tex) => `MATHSPAN${spans.push({ tex, display }) - 1}ENDSPAN`);
  }
  return DOMPurify.sanitize(marked.parse(src)).replace(/MATHSPAN(\d+)ENDSPAN/g, (whole, i) => {
    const s = spans[i];
    if (!s) return whole;
    try { return katex.renderToString(s.tex, { displayMode: s.display, throwOnError: false }); }
    catch { return esc(s.tex); }
  });
}
function esc(s) { return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function span(cls) { const s = document.createElement("span"); if (cls) s.className = cls; return s; }
function banner(text) {
  $("banner").hidden = !text;
  $("banner").textContent = text ? text[0].toUpperCase() + text.slice(1) + (/[.…!?]$/.test(text) ? "" : ".") : "";
}

// ---------- start ----------
keyButton();
if (opened) banner(opened);
const passReady = refreshPass();
await loadSamples();
welcome();
loadDocs();
await passReady;
