import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app.api.demo import give_back, quota_error, spend
from app.api.deps import (
    AdmissionDep,
    AnswerCacheDep,
    AnswererDep,
    Caller,
    CallerDep,
    ModelLimit,
    SessionDep,
    SettingsDep,
    WorkspaceDep,
)
from app.api.documents import readable_document
from app.core import usage
from app.core.settings import Settings
from app.db.models import Chunk, DocStatus, Document, Element, ElementKind
from app.db.session import end_read
from app.llm.client import ModelTimeout
from app.rag.answer import Style
from app.rag.cache import cache_key
from app.rag.graph import build_graph
from app.rag.summarize import summarize_document
from app.retrieval.context import Passage

router = APIRouter(tags=["query"])


class QueryRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    # None = every ready document in the workspace. Capped: an unbounded list becomes an
    # unbounded IN clause, and a workspace holds at most `max_documents_per_workspace` anyway.
    document_ids: list[uuid.UUID] | None = Field(default=None, max_length=50)
    style: Style = "standard"  # how much explanation the answer should carry
    stream: bool = False


class PassageOut(BaseModel):
    n: int
    chunk_ids: list[uuid.UUID]
    document_id: uuid.UUID
    title: str
    heading_path: list[str]
    page_start: int
    page_end: int
    kind: ElementKind
    text: str
    score: float
    images: list[str] = []  # figure URLs, so a client can show what the answer cites

    @classmethod
    def from_passage(cls, p: Passage) -> "PassageOut":
        return cls(**{f: getattr(p, f) for f in cls.model_fields if hasattr(p, f)})


class QueryResponse(BaseModel):
    answer: str
    passages: list[PassageOut]
    queries: list[str]
    candidates: int
    usage: dict  # tokens this answer consumed, across expansion, reranking and generation
    cached: bool = False  # served from the answer cache: no model was called
    # Seconds: expand, search, rerank, first_token (from the answer call), total (the request).
    timings: dict[str, float] = {}
    degraded: list[str] = []  # optional stages skipped: "expand", "rerank"


async def _searchable(
    session: AsyncSession, readable: tuple[str, ...], requested: list[uuid.UUID] | None
) -> list[uuid.UUID]:
    """The documents a query may touch: the requested ones if all are readable (the caller's
    workspace, plus the sample library with a pass), otherwise every ready readable document.
    A foreign id is a 404, never silently dropped."""
    stmt = select(Document.id).where(
        Document.workspace_id.in_(readable), Document.status == DocStatus.ready
    )
    if requested:
        stmt = stmt.where(Document.id.in_(requested))
    ids = list(await session.scalars(stmt))
    if requested and len(ids) != len(set(requested)):
        raise HTTPException(404, "one or more documents were not found or are not ready")
    return ids


_SHARED_TTL_S = 30 * 86_400  # sample-library answers: kept a month, until a sample changes


async def _keep(cache, key: str, payload: dict, ttl_s: int | None) -> bool:
    """Caches an answer only if it cites something. One that cites nothing can't show where it
    came from, and the next ask may do better; cached, it would be served as is until it
    expired, for a sample question to every visitor for a month."""
    if _cited(payload["answer"]):
        await cache.put(key, payload, ttl_s=ttl_s)
        return True
    cache.abandon(key)  # releases anyone waiting on it; they compute for themselves
    return False


async def _all_in(session: AsyncSession, ids: list[uuid.UUID], workspace: str) -> bool:
    n = await session.scalar(
        select(func.count()).where(Document.id.in_(ids), Document.workspace_id == workspace)
    )
    return n == len(ids)


async def _attach_images(session: AsyncSession, passages: list[PassageOut]) -> None:
    """Fills `images` on figure passages: two queries for the whole result set, not per passage."""
    wanted = {c for p in passages if p.kind is ElementKind.figure for c in p.chunk_ids}
    if not wanted:
        return
    element_ids = await session.execute(
        select(Chunk.id, Chunk.element_ids).where(Chunk.id.in_(wanted))
    )
    by_chunk = dict(element_ids.all())
    rows = await session.execute(
        select(Element.id, Element.document_id, Element.meta["image_key"].astext)
        .where(Element.id.in_({e for ids in by_chunk.values() for e in ids}))
        .where(Element.meta.has_key("image_key"))
    )
    keys = {eid: (doc, key) for eid, doc, key in rows.all()}
    for p in passages:
        p.images = [
            f"/api/v1/documents/{keys[e][0]}/figures/{keys[e][1].rsplit('/', 1)[-1]}"
            for c in p.chunk_ids
            for e in by_chunk.get(c, [])
            if e in keys
        ]


@router.post("/query", response_model=QueryResponse, dependencies=[ModelLimit])
async def query(
    body: QueryRequest,
    request: Request,
    workspace: WorkspaceDep,
    caller: CallerDep,
    settings: SettingsDep,
    answerer: AnswererDep,
    admission: AdmissionDep,
    cache: AnswerCacheDep,
    session: SessionDep,
):
    """Answer a question with citations. With `stream: true` the response is Server-Sent
    Events: a `stage` event as each stage finishes (expand, search, rerank; answer at the first
    token; remember once stored), one `passages` event, `token` events, then `done` (or `error`)."""
    clock = time.perf_counter()  # not `started`: that name is the stream's flag below

    # Answers about the sample library alone are cached once for every pass (the "shared" scope);
    # everything else per workspace. A shared entry is only ever stored after the ids it names
    # were checked to be samples, so a lookup in that scope can't leak anything else.
    shared = bool(caller.pass_hash and settings.demo_workspace and body.document_ids)
    scope = settings.demo_workspace if shared else workspace

    def key_for(version: str) -> str:
        return cache_key(
            scope, version, body.document_ids, body.question, body.style, answerer.settings
        )

    # The cache comes before the database and before admission: a hit reads no database, and
    # neither a hit nor a coalesced answer takes one of the replica's model slots.
    version = await cache.version(scope)
    if version and (cached := await cache.get(key_for(version))) is not None:
        return _serve_cached(cached, body.stream, clock)  # no database read at all

    document_ids = await _searchable(session, caller.readable(settings), body.document_ids)
    if not document_ids:
        raise HTTPException(404, "no ready documents to search in this workspace")
    if shared and not await _all_in(session, document_ids, settings.demo_workspace):
        shared, scope = False, workspace  # mixes own documents in: cache per workspace
        version = await cache.version(scope)
        if version and (cached := await cache.get(key_for(version))) is not None:
            return _serve_cached(cached, body.stream, clock)
    await end_read(session)  # waits and model calls below must not hold locks
    version = version or await cache.mint_version(scope, pinned=shared)
    key = key_for(version)
    keep_s = _SHARED_TTL_S if shared else None

    cached = None
    if (leader := await cache.follow(key)) is not None:
        try:  # another request here is computing, or just computed, this answer: wait for it
            cached = await asyncio.wait_for(asyncio.shield(leader), timeout=120)
        except TimeoutError:
            cached = None  # the leader is stuck; compute independently
    if cached is not None:
        return _serve_cached(cached, body.stream, clock)

    try:
        await spend(request, caller, settings, questions=1)  # a demo pass pays only for a miss
    except BaseException:
        cache.abandon(key)
        raise
    try:
        ticket = admission.enter()
    except BaseException:
        cache.abandon(key)
        await give_back(caller, questions=1)
        raise

    if not body.stream:
        try:
            retrieval, passages, payload = await _retrieve(
                answerer, session, body.question, document_ids
            )
            timings = dict(retrieval.timings)
            asked, tokens = time.perf_counter(), []
            async for token in answerer.stream(body.question, retrieval.passages, body.style):
                timings.setdefault("first_token", time.perf_counter() - asked)
                tokens.append(token)
            timings.setdefault("first_token", time.perf_counter() - asked)
            payload["answer"] = _only_valid_citations("".join(tokens), passages)
            await _keep(cache, key, payload, keep_s)
            timings["total"] = time.perf_counter() - clock
            return QueryResponse(
                **payload,
                usage=usage.current().as_dict(),
                timings=_rounded(timings),
                degraded=retrieval.degraded,
            )
        except Exception as exc:
            cache.abandon(key)
            await give_back(caller, questions=1)  # the model work failed: the pass gets it back
            if (mapped := quota_error(exc, caller)) is not None:
                raise mapped from exc
            raise
        except BaseException:
            cache.abandon(key)
            raise
        finally:
            ticket.release()

    # Streamed: the response starts now, so the app can show each stage as it finishes.
    # Charging, rate limits and admission above stay real HTTP errors; anything that fails
    # from here on travels as an `error` event.
    started = False

    async def events() -> AsyncIterator[str]:
        nonlocal started
        started = True
        tokens: list[str] = []
        finished: asyncio.Queue[dict] = asyncio.Queue()

        def on_stage(name: str, seconds: float, skipped: bool) -> None:
            finished.put_nowait({"stage": name, "s": round(seconds, 3), "skipped": skipped})

        def stage(name: str, seconds: float, skipped: bool = False) -> str:
            return _sse("stage", {"stage": name, "s": round(seconds, 3), "skipped": skipped})

        try:
            work = asyncio.create_task(
                _retrieve(answerer, session, body.question, document_ids, on_stage)
            )
            try:
                while True:  # relay each stage as it finishes, until retrieval is done
                    nxt = asyncio.ensure_future(finished.get())
                    await asyncio.wait({nxt, work}, return_when=asyncio.FIRST_COMPLETED)
                    if not nxt.done():
                        nxt.cancel()
                        break
                    yield _sse("stage", nxt.result())
                while not finished.empty():
                    yield _sse("stage", finished.get_nowait())
                retrieval, passages, payload = work.result()
            except Exception as exc:
                cache.abandon(key)
                await give_back(caller, questions=1)
                mapped = quota_error(exc, caller)
                if isinstance(exc, HTTPException):
                    detail = exc.detail
                elif mapped is not None:
                    detail = mapped.detail
                elif isinstance(exc, ModelTimeout):
                    detail = TIMEOUT_DETAIL
                else:
                    raise
                yield _sse("error", {"detail": detail})
                return
            finally:
                work.cancel()  # a no-op once it finished; stops it if the client left
            timings = dict(retrieval.timings)
            yield _sse("passages", payload["passages"])
            asked = time.perf_counter()
            try:
                async for token in answerer.stream(body.question, retrieval.passages, body.style):
                    if "first_token" not in timings:
                        timings["first_token"] = time.perf_counter() - asked
                        yield stage("answer", timings["first_token"])
                    tokens.append(token)
                    yield _sse("token", token)
            except Exception as exc:
                # Headers went out with the first stage, so the failure travels as an event.
                mapped = quota_error(exc, caller)
                if not isinstance(exc, ModelTimeout) and mapped is None:
                    raise
                cache.abandon(key)
                await give_back(caller, questions=1)
                yield _sse("error", {"detail": mapped.detail if mapped else TIMEOUT_DETAIL})
                return
            if "first_token" not in timings:  # an empty answer
                timings["first_token"] = time.perf_counter() - asked
                yield stage("answer", timings["first_token"])
            answer = _only_valid_citations("".join(tokens), passages)
            kept_at = time.perf_counter()
            kept = await _keep(cache, key, payload | {"answer": answer}, keep_s)
            timings["remember"] = time.perf_counter() - kept_at
            yield stage("remember", timings["remember"], skipped=not kept)
            timings["total"] = time.perf_counter() - clock
            done = {"queries": retrieval.queries, "candidates": retrieval.candidates}
            # Tokens are already on the wire, so a streamed answer cannot be rewritten; the final
            # event names the citations that are real, and the cached copy is the cleaned one.
            done |= {"citations": _cited(answer), "usage": usage.current().as_dict()}
            done |= {"timings": _rounded(timings), "degraded": retrieval.degraded}
            yield _sse("done", done)
        except BaseException:
            cache.abandon(key)  # includes a client leaving mid-stream: never cache half an answer
            raise
        finally:
            ticket.release()

    def end() -> None:
        """Runs after the response. If the client left before streaming began, the generator
        never ran, so its slot and its leadership are given up here."""
        ticket.release()  # idempotent
        if not started:
            cache.abandon(key)  # only then: a finished stream's key may have a new leader

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
        background=BackgroundTask(end),
    )


async def _retrieve(answerer, session, question, document_ids, on_stage=None):
    """Retrieval, then the passages as the API returns them, with the page images attached."""
    retrieval = await answerer.retrieve(session, question, document_ids, on_stage=on_stage)
    if not retrieval.passages:
        raise HTTPException(404, "no indexed content matched; is the document ready?")
    passages = [PassageOut.from_passage(p) for p in retrieval.passages]
    await _attach_images(session, passages)
    await end_read(session)  # generation can take tens of seconds; hold no locks through it
    payload = {
        "passages": [p.model_dump(mode="json") for p in passages],
        "queries": retrieval.queries,
        "candidates": retrieval.candidates,
    }
    return retrieval, passages, payload


TIMEOUT_DETAIL = "the model didn't answer in time; try again"


def _rounded(timings: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 3) for k, v in timings.items()}


def _serve_cached(cached: dict, stream: bool, clock: float):
    zero = usage.current().as_dict()
    timings = {"total": round(time.perf_counter() - clock, 3)}
    if not stream:
        return QueryResponse(**cached, usage=zero, cached=True, timings=timings)

    async def events() -> AsyncIterator[str]:
        yield _sse("passages", cached["passages"])
        yield _sse("token", cached["answer"])
        done = {"queries": cached["queries"], "candidates": cached["candidates"]}
        yield _sse("done", done | {"usage": zero, "cached": True, "timings": timings})

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )


_CITATION = re.compile(r"\[(\d{1,3})\]")


def _only_valid_citations(answer: str, passages: list[PassageOut]) -> str:
    """Removes `[n]` markers that name no passage the model was shown: a fabricated citation
    points a reader at evidence that does not exist."""
    real = {p.n for p in passages}
    return _CITATION.sub(lambda m: m.group() if int(m.group(1)) in real else "", answer)


def _cited(answer: str) -> list[int]:
    return sorted({int(n) for n in _CITATION.findall(answer)})


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@router.post("/documents/{document_id}/summary", dependencies=[ModelLimit])
async def summary(
    document_id: uuid.UUID,
    request: Request,
    caller: CallerDep,
    settings: SettingsDep,
    answerer: AnswererDep,
    admission: AdmissionDep,
    session: SessionDep,
    refresh: bool = False,
) -> dict:
    """Map-reduce summary of a ready document; cached on the document until `refresh=true`."""
    doc = await _ready(session, caller, settings, document_id)
    if doc.summary is None or refresh:
        await _charged(
            request, caller, settings, admission, summarize_document(session, doc, answerer.llm)
        )
    return {"document_id": doc.id, "summary": doc.summary}


@router.post("/documents/{document_id}/graph", dependencies=[ModelLimit])
async def graph(
    document_id: uuid.UUID,
    request: Request,
    caller: CallerDep,
    settings: SettingsDep,
    answerer: AnswererDep,
    admission: AdmissionDep,
    session: SessionDep,
    refresh: bool = False,
) -> dict:
    """Entity-relation graph of a ready document; cached until `refresh=true`."""
    doc = await _ready(session, caller, settings, document_id)
    # `graph` is a deferred column; async SQLAlchemy forbids the implicit load, so ask for it.
    graph = await session.scalar(select(Document.graph).where(Document.id == doc.id))
    if graph is None or refresh:
        graph = await _charged(
            request, caller, settings, admission, build_graph(session, doc, answerer.llm)
        )
    return graph


async def _charged(request: Request, caller: Caller, settings: Settings, admission, work):
    """Runs one question's worth of model work, charged to a demo pass and refunded on failure."""
    try:
        await spend(request, caller, settings, questions=1)
        ticket = admission.enter()
    except BaseException:
        work.close()  # never awaited: close it so it isn't reported as a leak
        raise
    try:
        return await work
    except Exception as exc:
        await give_back(caller, questions=1)
        if (mapped := quota_error(exc, caller)) is not None:
            raise mapped from exc
        raise
    finally:
        ticket.release()


async def _ready(
    session: AsyncSession, caller: Caller, settings: Settings, document_id: uuid.UUID
) -> Document:
    doc = await readable_document(session, caller, settings, document_id)
    if doc.status is not DocStatus.ready:
        raise HTTPException(409, f"document is {doc.status.value}, not ready")
    return doc
