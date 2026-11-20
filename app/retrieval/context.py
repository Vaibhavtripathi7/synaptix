"""Turns reranked hits into citation-numbered passages within a token budget.

Small-to-big: a chunk is precise for retrieval, but the answer often needs its whole section. A
short section replaces its chunks; otherwise each chunk stands alone. Passages stay in relevance
order and carry the metadata the answer cites."""

import uuid
from dataclasses import dataclass

from app.db.models import ElementKind
from app.ingest.chunk import count_tokens
from app.llm.untrusted import Fence
from app.retrieval.hybrid import Hit

_EXPAND_UNDER_TOKENS = 1200  # a section this small is cheaper than losing its context


@dataclass(slots=True)
class Passage:
    n: int  # citation number as it appears in the answer: [n]
    chunk_ids: list[uuid.UUID]
    document_id: uuid.UUID
    title: str
    heading_path: list[str]
    page_start: int
    page_end: int
    kind: ElementKind
    text: str
    score: float


def build_context(hits: list[Hit], budget_tokens: int) -> list[Passage]:
    passages: list[Passage] = []
    used_sections: dict[uuid.UUID, Passage] = {}
    spent = 0
    for h in hits:
        c = h.chunk
        sec = c.section
        if sec is not None and sec.id in used_sections:
            used_sections[sec.id].chunk_ids.append(c.id)  # already covered by the section
            continue
        expand = (
            sec is not None
            and c.kind is ElementKind.text
            and count_tokens(sec.content) <= _EXPAND_UNDER_TOKENS
        )
        text = sec.content if expand else c.content
        cost = count_tokens(text)
        if spent + cost > budget_tokens:
            if passages:
                break
            # Never return an empty context: fall back to the chunk alone. It then covers only
            # itself, not the section, so it must not take the section's pages or later hits.
            expand, text, cost = False, c.content, c.token_count
        spent += cost
        p = Passage(
            n=len(passages) + 1,
            chunk_ids=[c.id],
            document_id=c.document_id,
            title=c.document.title or c.document.filename,
            heading_path=sec.heading_path if sec else [],
            page_start=sec.page_start if expand else c.page_start,
            page_end=sec.page_end if expand else c.page_end,
            kind=c.kind,
            text=text,
            score=h.rerank_score if h.rerank_score is not None else h.score,
        )
        passages.append(p)
        if expand:
            used_sections[sec.id] = p
    return passages


def render(passages: list[Passage], fence: Fence) -> str:
    """Numbered passages for a prompt, each inside the call's fence, since the text, title and
    heading path all come from an uploaded document. The fence is a required argument, so no
    caller can put document text in a prompt without one."""
    parts = []
    for p in passages:
        where = " > ".join(p.heading_path) or p.title
        pages = (
            f"p.{p.page_start}" if p.page_start == p.page_end else f"pp.{p.page_start}-{p.page_end}"
        )
        label = f"passage [{p.n}]: {p.title}; {where}; {pages}; {p.kind.value}"
        parts.append(fence.wrap(p.text, label))
    return "\n\n".join(parts)
