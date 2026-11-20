"""Hybrid search: dense ANN (pgvector, cosine) and keyword search (Postgres full-text), each
ranked separately and fused with reciprocal rank fusion, which needs no calibration between
the two kinds of score."""

import uuid
from dataclasses import dataclass, field

from sqlalchemy import Text, cast, func, select, text
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import Chunk

RRF_K = 60


@dataclass(slots=True)
class Hit:
    chunk: Chunk
    score: float = 0.0
    dense_rank: int | None = None
    sparse_rank: int | None = None
    rerank_score: float | None = None
    queries: set[int] = field(default_factory=set)  # which query variants retrieved it


async def hybrid_search(
    session: AsyncSession,
    queries: list[tuple[str, list[float]]],
    *,
    document_ids: list[uuid.UUID],
    k: int,
    dense: bool = True,
    sparse: bool = True,
) -> list[Hit]:
    """Runs dense and keyword retrieval for every (text, vector) query variant and fuses all
    the rankings with RRF. Returns the top k hits, with each chunk's section loaded.

    `document_ids` is required, and callers resolve it within one workspace, so there is no
    search-everything mode that could leak across workspaces."""
    if not document_ids:
        return []
    fused: dict[uuid.UUID, Hit] = {}

    def absorb(rows: list[Chunk], q_idx: int, attr: str) -> None:
        for rank, chunk in enumerate(rows, start=1):
            hit = fused.setdefault(chunk.id, Hit(chunk))
            hit.score += 1.0 / (RRF_K + rank)
            hit.queries.add(q_idx)
            if getattr(hit, attr) is None or rank < getattr(hit, attr):
                setattr(hit, attr, rank)

    base = (
        select(Chunk)
        .options(selectinload(Chunk.section), selectinload(Chunk.document))
        .where(Chunk.document_id.in_(document_ids))
    )
    # HNSW finds the ef_search nearest vectors in the whole table and only then applies the
    # WHERE. A small workspace's chunks may not be among them, and dense search would return
    # nothing. An iterative scan keeps walking the graph until enough rows pass the filter, in
    # strict order because the ranks feed RRF.
    await session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))

    for q_idx, (query_text, vector) in enumerate(queries):
        if dense:
            ann = base.order_by(Chunk.embedding.cosine_distance(vector)).limit(k)
            absorb(list(await session.scalars(ann)), q_idx, "dense_rank")
        if not sparse:
            continue

        # OR, not AND. websearch_to_tsquery ANDs every term, so a natural-language question only
        # matched chunks containing all of its words: zero chunks for a typical question, and a
        # measured keyword hit rate of 0.19. Like BM25, any term may match and ranking sorts out
        # the rest, so the parsed terms are rejoined with |.
        tsq = cast(
            func.replace(cast(func.plainto_tsquery("english", query_text), Text), "&", "|"), TSQUERY
        )
        keyword = (
            base.where(Chunk.tsv.op("@@")(tsq))
            .order_by(func.ts_rank_cd(Chunk.tsv, tsq).desc())
            .limit(k)
        )
        absorb(list(await session.scalars(keyword)), q_idx, "sparse_rank")

    return sorted(fused.values(), key=lambda h: h.score, reverse=True)[:k]
