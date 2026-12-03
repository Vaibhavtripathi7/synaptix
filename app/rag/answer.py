"""Question answering over ingested documents.

    question -> (expand) -> embed -> hybrid search -> rerank -> context -> Gemini -> tokens
                                                                            `-> citations

Citations are `[n]` markers that refer to the numbered passages the model was shown; the
passages are returned alongside the answer so a client can resolve them to page/element."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

import structlog
from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import Settings, get_settings
from app.db.models import Document
from app.db.session import end_read
from app.llm.client import Gemini
from app.llm.embeddings import Embedder, build_embedder
from app.llm.untrusted import Fence
from app.retrieval.context import Passage, build_context, render
from app.retrieval.hybrid import Hit, hybrid_search
from app.retrieval.rerank import Reranker, build_reranker

log = structlog.get_logger()

_EXPAND_SYSTEM = (
    "Rewrite the user's question as two alternative search queries that use different "
    "wording and likely document vocabulary (technical terms, synonyms, the underlying "
    "entities). Stay within the subject matter of the documents being searched. "
    "Do not answer the question."
)
_ANSWER_SYSTEM = (
    "You answer questions using only the numbered passages provided. Every factual claim "
    "must end with the citation(s) it comes from, like [2] or [1][3]. Prefer exact figures, "
    "names and units from the passages. If the passages do not contain the answer, say what "
    "is missing instead of guessing. Answer in Markdown, with mathematics as LaTeX between "
    "$ delimiters."
)

Style = Literal["brief", "standard", "explain"]
_STYLE: dict[Style, str] = {
    "brief": " Answer in one or two sentences, or a single formula. No preamble, no restating "
    "the question, no elaboration beyond what was asked.",
    "standard": " Be direct and complete: cover the answer and the reasoning behind it without "
    "padding.",
    "explain": " Teach the answer to someone meeting it for the first time: define the terms "
    "you use, work through the reasoning step by step, show intermediate steps for any "
    "derivation, and end with the intuition for why the result holds.",
}


# An optional stage's budget runs this much past its per-attempt deadline, so the attempt's own
# deadline fires first and marks a hung model cold; otherwise the next stage would wait on it too.
_GRACE_S = 0.25


class _Queries(BaseModel):
    queries: list[str]


@dataclass(slots=True)
class Searched:
    hits: list[Hit]
    queries: list[str]  # the question and the variants that were searched
    candidates: int  # fused candidates before reranking
    timings: dict[str, float]  # seconds per stage: expand, search, rerank
    degraded: list[str]  # optional stages skipped because they failed or ran out of time


StageHook = Callable[[str, float, bool], None]
"""Called as a retrieval stage finishes: its name, its seconds, and whether it was skipped."""


@dataclass(slots=True)
class Retrieval:
    passages: list[Passage]
    queries: list[str]
    candidates: int
    timings: dict[str, float] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)


class Answerer:
    def __init__(
        self, llm: Gemini, embedder: Embedder, reranker: Reranker, settings: Settings
    ) -> None:
        self.llm, self.embedder, self._reranker, self.settings = llm, embedder, reranker, settings

    async def search(
        self,
        session: AsyncSession,
        question: str,
        document_ids: list[uuid.UUID],
        *,
        expand: bool,
        rerank: bool,
        top_n: int,
        on_stage: StageHook | None = None,
    ) -> Searched:
        """Retrieval only. Expansion and reranking are optional: each runs under a total budget
        across its model chain, and a failure or timeout skips it instead of failing the search.
        `on_stage(name, seconds, skipped)` is called as each stage finishes."""
        timings: dict[str, float] = {}
        degraded: list[str] = []

        def finished(name: str, seconds: float) -> None:
            timings[name] = seconds
            if on_stage is not None:
                on_stage(name, seconds, name in degraded)

        queries = [question]
        clock = time.perf_counter()
        if expand:
            try:
                titles = await self._titles(session, document_ids)
                await end_read(session)
                queries += await self._expand(question, titles)
            except Exception as exc:  # optional: search goes on with the question alone
                degraded.append("expand")
                log.warning("query.expansion_failed", error=str(exc) or type(exc).__name__)
        finished("expand", time.perf_counter() - clock)
        clock = time.perf_counter()
        vectors = await self.embedder.embed_queries(queries)
        hits = await hybrid_search(
            session,
            list(zip(queries, vectors, strict=True)),
            document_ids=document_ids,
            k=self.settings.retrieval_k,
        )
        candidates = len(hits)
        await end_read(session)
        finished("search", time.perf_counter() - clock)
        clock = time.perf_counter()
        if rerank:
            try:
                async with asyncio.timeout(self.settings.rerank_timeout_s + _GRACE_S):
                    hits = await self._reranker.rerank(question, hits, top_n)
            except Exception as exc:  # optional: keep the fused order
                degraded.append("rerank")
                log.warning("query.rerank_failed", error=str(exc) or type(exc).__name__)
        finished("rerank", time.perf_counter() - clock)
        return Searched(hits[:top_n], queries, candidates, timings, degraded)

    async def _expand(self, question: str, titles: list[str]) -> list[str]:
        fence = Fence()  # titles come from PDF metadata: attacker-controlled
        prompt = (
            f"Documents being searched:\n{fence.wrap('; '.join(titles), 'titles')}\n\n"
            f"Question: {question}"
        )
        budget = self.settings.expand_timeout_s
        async with asyncio.timeout(budget + _GRACE_S):
            extra = await self.llm.generate_structured(
                prompt,
                _Queries,
                system=_EXPAND_SYSTEM + fence.rule,
                route="expand",
                timeout_s=budget,
            )
        return [q for q in extra.queries[:2] if q and q != question]

    async def retrieve(
        self,
        session: AsyncSession,
        question: str,
        document_ids: list[uuid.UUID],
        on_stage: StageHook | None = None,
    ) -> Retrieval:
        found = await self.search(
            session,
            question,
            document_ids,
            expand=self.settings.query_expansion,
            rerank=True,
            top_n=self.settings.rerank_top_n,
            on_stage=on_stage,
        )
        passages = build_context(found.hits, self.settings.context_tokens)
        return Retrieval(passages, found.queries, found.candidates, found.timings, found.degraded)

    @staticmethod
    async def _titles(session: AsyncSession, document_ids: list[uuid.UUID]) -> list[str]:
        stmt = select(Document.title).where(Document.id.in_(document_ids)).limit(20)
        return [t for t in await session.scalars(stmt) if t]

    async def stream(
        self, question: str, passages: list[Passage], style: Style = "standard"
    ) -> AsyncIterator[str]:
        fence = Fence()
        prompt = f"Passages:\n\n{render(passages, fence)}\n\nQuestion: {question}"
        system = _ANSWER_SYSTEM + _STYLE[style] + fence.rule
        stream = self.llm.stream(
            prompt,
            system=system,
            route="answer",
            timeout_s=self.settings.answer_first_token_timeout_s,
        )
        async for token in stream:
            yield token

    async def answer(
        self, question: str, passages: list[Passage], style: Style = "standard"
    ) -> str:
        return "".join([t async for t in self.stream(question, passages, style)])


class MissingKeyError(RuntimeError):
    """No user key was supplied and this server does not provide one."""


@lru_cache(maxsize=64)
def answerer_for(api_key: str | None) -> Answerer:
    """The client stack for one Gemini key, reused across requests and jobs.

    Users bring their own key, so each key gets its own client and therefore its own
    concurrency limit: one user's burst cannot starve another's. With no user key the server's
    configured key is used, if the operator set one; a hosted deployment simply doesn't."""
    settings = get_settings()
    if api_key:
        settings = settings.model_copy(
            update={"google_api_key": SecretStr(api_key), "gemini_backend": "api_key"}
        )
    elif settings.gemini_backend == "api_key" and settings.google_api_key is None:
        raise MissingKeyError("add a Gemini API key: this server does not provide one")
    llm = Gemini(settings)
    return Answerer(llm, build_embedder(settings, llm), build_reranker(settings, llm), settings)
