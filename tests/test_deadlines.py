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


async def test_an_overloaded_model_is_also_tried_last(fake_gemini):
    llm = _llm()
    fake_gemini.script["model-a"] = [overloaded()]
    await llm.generate("first")
    fake_gemini.calls.clear()
    await llm.generate("second")
    assert _models(fake_gemini) == ["model-b"]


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
