"""Where a question's time goes, stage by stage, with real model calls.

    uv run python -m bench.latency --doc <document id> [--runs N] [--label TEXT]

Times expansion + search, reranking, and the answer (first token and total) for each question in
bench/questions.txt, against one ingested document, and appends a table to bench/latency.md.
Every knob comes from Settings, so a variant is one run under SYNAPTIX_* overrides, for example
one model with no failover:

    SYNAPTIX_LLM_MODEL=gemini-3.5-flash-lite SYNAPTIX_LLM_FALLBACK_MODELS='[]' \\
        uv run python -m bench.latency --doc <id> --label "lite only"

This spends real quota: about 3 generate calls and 1 embedding call per question per run. The
top 8 chunk ids are printed per row, so two runs can be compared for rerank agreement."""

import argparse
import asyncio
import time
import uuid
from pathlib import Path

from app.core import usage
from app.core.settings import get_settings
from app.db.session import SessionLocal
from app.llm.untrusted import Fence
from app.rag.answer import _ANSWER_SYSTEM, _STYLE, answerer_for
from app.retrieval.context import build_context, render
from app.retrieval.rerank import LLMReranker

HERE = Path(__file__).parent
STAGES = ("expand+search", "rerank", "first_token", "answer")
SHOW_ANSWERS = False


def _served(before: dict[str, int], after: dict[str, int]) -> str:
    """The model(s) whose token count grew during a stage."""
    return ",".join(m for m, n in after.items() if n > before.get(m, 0)) or "-"


async def _one(question: str, doc: uuid.UUID, rerank_chars: int | None) -> dict:
    s = get_settings()
    a = answerer_for(None)
    reranker = LLMReranker(a.llm, rerank_chars) if rerank_chars else a._reranker
    ledger = usage.begin()
    row: dict = {"question": question}

    def mark(stage: str, started: float, before: dict[str, int]) -> None:
        row[stage] = time.perf_counter() - started
        row[f"{stage} model"] = _served(before, dict(ledger.by_model))

    async with SessionLocal() as session:
        t, b = time.perf_counter(), dict(ledger.by_model)
        found = await a.search(
            session, question, [doc], expand=s.query_expansion, rerank=False, top_n=s.retrieval_k
        )
        mark("expand+search", t, b)
        hits, row["queries"] = found.hits, len(found.queries)
        t, b = time.perf_counter(), dict(ledger.by_model)
        try:
            hits = await reranker.rerank(question, hits, s.rerank_top_n)
        except Exception as exc:  # report it, then answer from the fused order
            row["error"] = f"rerank: {type(exc).__name__}"
            hits = hits[: s.rerank_top_n]
        mark("rerank", t, b)
    row["top8"] = [str(h.chunk.id)[:8] for h in hits]

    passages = build_context(hits, s.context_tokens)
    fence = Fence()
    prompt = f"Passages:\n\n{render(passages, fence)}\n\nQuestion: {question}"
    system = _ANSWER_SYSTEM + _STYLE["standard"] + fence.rule
    t, b = time.perf_counter(), dict(ledger.by_model)
    chars, text = 0, []
    async for token in a.llm.stream(prompt, system=system):
        if chars == 0:
            row["first_token"] = time.perf_counter() - t
        chars += len(token)
        text.append(token)
    if SHOW_ANSWERS:
        print(f"\n--- {question}\n{''.join(text)}\n")
    mark("answer", t, b)
    row["first_token model"] = row["answer model"]
    row["chars"], row["calls"] = chars, ledger.calls
    return row


def _table(rows: list[dict], label: str) -> str:
    head = "| question | " + " | ".join(f"{st} (s)" for st in STAGES) + " | models | calls |"
    lines = [f"\n### {label}\n", head, "|" + "---|" * (len(STAGES) + 3)]
    for r in rows:
        times = " | ".join(f"{r[st]:.1f}" if st in r else "err" for st in STAGES)
        served = (r.get(f"{st} model", "-") for st in ("expand+search", "rerank", "answer"))
        models = " / ".join(served)
        lines.append(f"| {r['question'][:40]} | {times} | {models} | {r.get('calls', '-')} |")
    return "\n".join(lines) + "\n"


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--doc", type=uuid.UUID, required=True)
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--label", default="run")
    # Free tier allows about 5 requests a minute per model; a question makes 3.
    p.add_argument("--pause", type=float, default=0.0, help="seconds between questions")
    p.add_argument("--rerank-chars", type=int, help="characters of each passage the reranker sees")
    p.add_argument("--show-answers", action="store_true", help="print each answer's text")
    args = p.parse_args()
    global SHOW_ANSWERS
    SHOW_ANSWERS = args.show_answers
    questions = [q for q in (HERE / "questions.txt").read_text().splitlines() if q.strip()]
    rows = []
    for _ in range(args.runs):
        for q in questions:
            try:
                rows.append(await _one(q, args.doc, args.rerank_chars))
            except Exception as exc:
                rows.append({"question": q, "error": f"{type(exc).__name__}: {exc}"[:200]})
            r = rows[-1]
            print({k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items()})
            await asyncio.sleep(args.pause)
    table = _table(rows, args.label)
    print(table)
    with (HERE / "latency.md").open("a") as f:
        f.write(table)


if __name__ == "__main__":
    asyncio.run(main())
