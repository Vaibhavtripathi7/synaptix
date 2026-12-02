"""Deadlines and the cold-model breaker: a model that hangs costs one deadline, not minutes.

Measured on 2026-12-01: one expansion call sat 344.7 s on gemini-3-flash-preview after
gemini-3.5-flash returned 503, because nothing bounded an attempt."""

import time

import pytest
from pydantic import SecretStr

from app.core.settings import get_settings
from app.llm import client as client_module
from tests.fake_gemini import ANSWER, overloaded

CHAIN = ["model-a", "model-b", "model-c"]


def _llm(**overrides) -> client_module.Gemini:
    settings = get_settings().model_copy(
        update={
            "llm_model": CHAIN[0],
            "llm_fallback_models": CHAIN[1:],
            "google_api_key": SecretStr("AIzaTEST-deadlines"),
            "gemini_backend": "api_key",
            "llm_wait_on_rate_limit": False,
        }
        | overrides
    )
    return client_module.Gemini(settings)


def _models(fake) -> list[str]:
    return [c.model for c in fake.calls]


async def test_a_hung_model_fails_over_within_its_deadline(fake_gemini):
    fake_gemini.hang = {"model-a"}
    started = time.perf_counter()
    assert await _llm().generate("hello", timeout_s=0.2) == ANSWER
    assert time.perf_counter() - started < 1.0
    assert _models(fake_gemini) == ["model-a", "model-b"]


async def test_every_model_hung_raises_within_the_bound(fake_gemini):
    fake_gemini.hang = set(CHAIN)
    started = time.perf_counter()
    with pytest.raises(client_module.ModelTimeout):
        await _llm().generate("hello", timeout_s=0.2)
    assert time.perf_counter() - started < 1.2
    assert _models(fake_gemini) == CHAIN


async def test_a_model_that_hung_is_tried_last_next_time(fake_gemini):
    llm = _llm()
    fake_gemini.hang = {"model-a"}
    await llm.generate("first", timeout_s=0.2)
    fake_gemini.hang = set()
    fake_gemini.calls.clear()
    await llm.generate("second", timeout_s=0.2)
    assert _models(fake_gemini) == ["model-b"]


async def test_an_overloaded_model_is_retried_once_before_failing_over(fake_gemini, monkeypatch):
    """A 503 is Google's "spikes are usually temporary", and it fails fast, so one retry costs
    about a second; failing over costs the fallbacks' deadlines (2026-12-02: 16 s)."""
    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", fake_sleep)
    fake_gemini.script["model-a"] = [overloaded()]
    assert await _llm().generate("hello") == ANSWER
    assert _models(fake_gemini) == ["model-a", "model-a"]
    assert slept == [1.0]


async def test_an_overloaded_model_is_not_put_last(fake_gemini, monkeypatch):
    """Only a hang makes a model cold: a 503 is cheap to try again."""

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(client_module.asyncio, "sleep", no_wait)
    llm = _llm()
    fake_gemini.script["model-a"] = [overloaded(), overloaded()]
    await llm.generate("first")
    fake_gemini.calls.clear()
    await llm.generate("second")
    assert _models(fake_gemini) == ["model-a"]


async def test_a_cold_model_is_tried_first_again_after_the_cold_window(fake_gemini):
    llm = _llm(llm_cold_s=0.0)
    fake_gemini.hang = {"model-a"}
    await llm.generate("first", timeout_s=0.2)
    fake_gemini.hang = set()
    fake_gemini.calls.clear()
    await llm.generate("second", timeout_s=0.2)
    assert _models(fake_gemini) == ["model-a"]


async def test_a_hung_stream_fails_over_before_the_first_token(fake_gemini):
    fake_gemini.hang = {"model-a"}
    tokens = [t async for t in _llm().stream("hello", timeout_s=0.2)]
    assert "".join(tokens) == ANSWER
    assert _models(fake_gemini) == ["model-a", "model-b"]


async def test_a_worker_waits_out_a_per_minute_limit_more_than_once(fake_gemini, monkeypatch):
    """Two documents embedding at once can hit the free tier's 100 texts a minute twice in a
    row; failing the document after its OCR succeeded throws that work away (2026-12-01)."""
    from tests.fake_gemini import quota_error

    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", fake_sleep)
    llm = _llm(llm_wait_on_rate_limit=True)
    model = get_settings().embedding_model
    fake_gemini.script[model] = [quota_error("Minute", retry_s=5), quota_error("Minute", retry_s=5)]
    vectors = await llm.embed(["a chunk of text"])
    assert len(vectors) == 1
    assert slept == [6.0, 6.0]
