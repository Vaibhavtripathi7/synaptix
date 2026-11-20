"""Hybrid search + context building against the live database (skipped when it is not up).
Vectors are synthetic, so this exercises the SQL, fusion and expansion logic, not the models."""

from types import SimpleNamespace

from app.core.settings import get_settings
from app.db.session import SessionLocal
from app.rag import answer as answer_module
from app.rag.answer import Answerer
from app.retrieval.context import build_context
from app.retrieval.hybrid import hybrid_search
from app.retrieval.rerank import NoReranker
from tests.conftest import vec as _vec


class StubEmbedder:
    async def embed_queries(self, texts):
        return [_vec(2) for _ in texts]


async def test_hybrid_fuses_dense_and_sparse_and_expands_to_section(seeded):
    async with SessionLocal() as s:
        # dense query = chunk 2's vector; sparse query matches chunk 0's words
        hits = await hybrid_search(
            s, [("isochrone drawbacks", _vec(2))], document_ids=[seeded], k=10
        )
        by_text = {h.chunk.content[:8]: h for h in hits}
        assert by_text["Dijkstra"].dense_rank == 1
        assert by_text["The isoc"].sparse_rank == 1
        assert by_text["The isoc"].score > by_text["Genetic "].score  # in both lists vs one

        passages = build_context(hits, budget_tokens=500)
        # all three chunks share one short section -> one expanded passage covering them
        assert len(passages) == 1
        assert passages[0].text.startswith("Short section body")
        assert len(passages[0].chunk_ids) == 3
        assert passages[0].heading_path == ["Test Doc", "Methods"]


async def test_a_section_over_budget_falls_back_to_its_chunk_alone(seeded):
    """When even the first passage's section doesn't fit, its chunk is used alone. It must not
    then stand for the section: later hits from it would be folded in without their text, and a
    citation would highlight blocks the model never saw."""
    async with SessionLocal() as s:
        hits = await hybrid_search(
            s, [("isochrone drawbacks", _vec(2))], document_ids=[seeded], k=10
        )
        first = hits[0].chunk
        passages = build_context(hits, budget_tokens=1)  # below even the short section
    assert [p.chunk_ids for p in passages] == [[first.id]]
    assert (passages[0].page_start, passages[0].page_end) == (first.page_start, first.page_end)
    assert passages[0].text == first.content


async def test_answerer_retrieve_with_stub_models(seeded):
    """Covers the retrieve() -> search() -> context path without any model calls."""
    settings = get_settings().model_copy(update={"query_expansion": False})
    answerer = Answerer(llm=None, embedder=StubEmbedder(), reranker=NoReranker(), settings=settings)
    async with SessionLocal() as s:
        r = await answerer.retrieve(s, "isochrone drawbacks", [seeded])
    assert r.queries == ["isochrone drawbacks"]
    assert r.candidates == 3 and len(r.passages) == 1
    assert r.passages[0].n == 1


async def test_a_failed_expansion_falls_back_to_the_question_and_is_logged(seeded, monkeypatch):
    """Expansion is optional, so its failure must not fail the search. It must still show up
    in the logs, or a broken expansion would quietly cost recall on every question."""

    class FailingLLM:
        async def generate_structured(self, *args, **kwargs):
            raise RuntimeError("model outage")

    warnings = []
    monkeypatch.setattr(
        answer_module, "log", SimpleNamespace(warning=lambda event, **kw: warnings.append(event))
    )
    settings = get_settings().model_copy(update={"query_expansion": True})
    answerer = Answerer(FailingLLM(), StubEmbedder(), NoReranker(), settings)
    async with SessionLocal() as s:
        r = await answerer.retrieve(s, "isochrone drawbacks", [seeded])
    assert r.queries == ["isochrone drawbacks"] and r.passages
    assert warnings == ["query.expansion_failed"]


async def test_keyword_search_matches_questions_not_just_exact_term_sets(seeded):
    """A question's words are rarely all in one chunk. AND semantics made sparse retrieval
    return nothing for natural-language questions (measured hit rate 0.19); it must rank chunks
    that contain *some* of the terms."""
    async with SessionLocal() as s:
        question = "What are the drawbacks of the isochrone approach for weather routing?"
        hits = await hybrid_search(
            s, [(question, _vec(99))], document_ids=[seeded], k=10, dense=False
        )
    ranked = sorted((h for h in hits if h.sparse_rank), key=lambda h: h.sparse_rank)
    assert ranked, "no keyword hits for a question no single chunk fully contains"
    assert ranked[0].chunk.content.startswith("The isochrone method has drawbacks")


async def test_search_with_several_query_variants(seeded):
    """Query expansion sends three variants. A local once shadowed the `sparse` flag, so every
    variant after the first crashed, and only multi-variant searches exposed it."""
    async with SessionLocal() as s:
        variants = [
            ("isochrone drawbacks", _vec(2)),
            ("isochrone limits", _vec(1)),
            ("grid", _vec(0)),
        ]
        hits = await hybrid_search(s, variants, document_ids=[seeded], k=10)
    assert hits and all(h.queries for h in hits)
    assert max(len(h.queries) for h in hits) > 1, "variants must fuse, not just run"
