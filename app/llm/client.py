"""Async wrapper over google-genai: one place for auth, retries, concurrency, structured output."""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from typing import TypeVar

import structlog
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from app.core import usage
from app.core.metrics import LLM_CALLS, LLM_LATENCY, LLM_TOKENS
from app.core.settings import Settings

T = TypeVar("T", bound=BaseModel)
Content = str | list[str | types.Part]
log = structlog.get_logger()

_FAILOVER_CODES = {429, 503}  # quota exhausted / model overloaded: try the next model
# How many per-minute limits in a row a worker waits out on one model before giving up on it.
# Two documents embedding at once hit the free tier's 100 texts a minute twice running
# (2026-12-01); failing then threw away an ingest whose OCR had already succeeded.
_RATE_LIMIT_WAITS = 3
# A 503 ("high demand, spikes are usually temporary") fails fast, so one retry on the same model
# costs about this long; failing over to a model that then hangs costs its whole deadline
# (2026-12-02: lite 503'd once, and the fallbacks timed out for 16 s before lite answered).
_OVERLOAD_RETRY_S = 1.0

# The cold-model breaker. A model that just hung is tried last until the time stored here, so the
# next call (often the next stage of the same question) doesn't wait on it again. Only hangs
# count: a 503 fails fast and is cheap to try again. Per process and shared by every key's
# client: a provider's trouble isn't a key's.
_cold: dict[str, float] = {}


class ModelTimeout(TimeoutError):
    """Every model in the chain missed its deadline."""

    def __init__(self, op: str) -> None:
        super().__init__(f"no model answered {op} in time")
        self.op = op


def reset_breaker() -> None:
    _cold.clear()


def _warm_first(chain: list[str]) -> list[str]:
    now = time.monotonic()
    return sorted(chain, key=lambda m: _cold.get(m, 0.0) > now)  # stable: keeps chain order


def _rate_limit_wait(exc: errors.APIError) -> float | None:
    """Seconds to wait when a 429 is a per-minute limit (transient, worth waiting out).
    None for daily quotas and anything else, which should fail over instead."""
    detail = json.dumps(exc.details, default=str) if exc.details else ""
    if "PerMinute" not in detail:
        return None
    m = re.search(r'"retryDelay": "(\d+)s"', detail)
    return float(m.group(1)) + 1 if m else 30.0


class Gemini:
    def __init__(self, settings: Settings) -> None:
        http = types.HttpOptions(
            timeout=120_000,
            # Transient transport errors are retried in place; 429/503 fail over instead.
            retry_options=types.HttpRetryOptions(
                attempts=3, initial_delay=1, max_delay=8, http_status_codes=[408, 500, 502, 504]
            ),
        )
        if settings.gemini_backend == "vertex":
            self._client = genai.Client(
                vertexai=True,
                project=settings.gcp_project,
                location=settings.gcp_location,
                http_options=http,
            )
        else:
            if settings.google_api_key is None:
                raise RuntimeError("SYNAPTIX_GOOGLE_API_KEY is required for the api_key backend")
            self._client = genai.Client(
                api_key=settings.google_api_key.get_secret_value(), http_options=http
            )
        self._chains = {
            False: [settings.llm_model, *settings.llm_fallback_models],
            True: [settings.llm_model_strong, *settings.llm_fallback_models],
        }
        self._routes = settings.llm_chains
        self._embedding_model = settings.embedding_model
        self._embedding_dim = settings.embedding_dim
        self._sem = asyncio.Semaphore(settings.llm_concurrency)
        self._max_output = settings.llm_max_output_tokens
        self._wait_on_rate_limit = settings.llm_wait_on_rate_limit
        self._attempt_timeout = settings.llm_attempt_timeout_s
        self._cold_s = settings.llm_cold_s

    @staticmethod
    def image(png: bytes) -> types.Part:
        return types.Part.from_bytes(data=png, mime_type="image/png")

    def _config(
        self,
        system: str | None,
        temperature: float,
        max_tokens: int | None,
        schema: type[BaseModel] | None,
        think: bool,
    ) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
            max_output_tokens=min(max_tokens or self._max_output, self._max_output),
            response_mime_type="application/json" if schema else None,
            response_schema=schema,
            # Models think by default; extraction-style calls run at the lowest thinking level.
            thinking_config=None if think else types.ThinkingConfig(thinking_level="minimal"),
        )

    async def _call(
        self,
        chain: list[str],
        call: Callable[[str], Awaitable[T]],
        op: str,
        timeout_s: float | None = None,
    ) -> tuple[str, T]:
        """Runs `call(model)` down the chain and returns (the model that answered, its result).

        Each attempt gets `timeout_s` (default `llm_attempt_timeout_s`); a model that misses it
        fails over and goes cold. An overloaded model (503) is retried once, a second later,
        before failing over. A per-minute rate limit is waited out once on
        the same model up to _RATE_LIMIT_WAITS times (backpressure: the caller holds the
        concurrency slot while it waits), outside the deadline; a daily quota fails over. Every
        attempt is timed and counted."""
        timeout_s = self._attempt_timeout if timeout_s is None else timeout_s
        chain = _warm_first(chain)
        for i, model in enumerate(chain):
            last = i == len(chain) - 1
            waits = 0
            retried = False
            while True:
                started = time.perf_counter()
                deadline = asyncio.timeout(timeout_s)
                try:
                    async with deadline:
                        result = await call(model)
                except TimeoutError:
                    if not deadline.expired():
                        raise  # not ours: something inside the call timed out on its own
                    LLM_LATENCY.labels(model, op).observe(time.perf_counter() - started)
                    LLM_CALLS.labels(model, op, "timeout").inc()
                    self._chill(model)
                    log.warning("llm.timeout", model=model, op=op, after_s=timeout_s)
                    if last:
                        raise ModelTimeout(op) from None
                    break
                except errors.APIError as exc:
                    LLM_LATENCY.labels(model, op).observe(time.perf_counter() - started)
                    wait = (
                        _rate_limit_wait(exc)
                        if exc.code == 429 and self._wait_on_rate_limit
                        else None
                    )
                    if wait and waits < _RATE_LIMIT_WAITS:
                        LLM_CALLS.labels(model, op, "rate_limited").inc()
                        log.info("llm.rate_limited", model=model, wait_s=wait)
                        await asyncio.sleep(wait)
                        waits += 1
                        continue
                    if exc.code == 503 and not retried:
                        LLM_CALLS.labels(model, op, "retried").inc()
                        log.info("llm.overloaded_retry", model=model, op=op)
                        await asyncio.sleep(_OVERLOAD_RETRY_S)
                        retried = True
                        continue
                    if exc.code not in _FAILOVER_CODES or last:
                        LLM_CALLS.labels(model, op, "error").inc()
                        raise
                    LLM_CALLS.labels(model, op, "failover").inc()
                    log.warning("llm.failover", model=model, code=exc.code, next=chain[i + 1])
                    break
                LLM_LATENCY.labels(model, op).observe(time.perf_counter() - started)
                LLM_CALLS.labels(model, op, "ok").inc()
                return model, result
        raise AssertionError("unreachable")

    def _chill(self, model: str) -> None:
        _cold[model] = time.monotonic() + self._cold_s

    @staticmethod
    def _record(model: str, meta: types.GenerateContentResponseUsageMetadata | None) -> None:
        """Adds one call's tokens to the metrics and to the current request's ledger."""
        if meta is None:
            return
        counts = {
            "input": meta.prompt_token_count or 0,
            "output": meta.candidates_token_count or 0,
            "thinking": meta.thoughts_token_count or 0,
            "cached": meta.cached_content_token_count or 0,
        }
        for kind, n in counts.items():
            if n:
                LLM_TOKENS.labels(model, kind).inc(n)
        if ledger := usage.current():
            ledger.add(model, **counts)

    def _chain(self, strong: bool, route: str | None) -> list[str]:
        return self._routes.get(route) or self._chains[strong]

    async def _generate(
        self,
        content: Content,
        config,
        strong: bool,
        op: str,
        timeout_s: float | None,
        route: str | None,
    ):
        async with self._sem:
            model, resp = await self._call(
                self._chain(strong, route),
                lambda m: self._client.aio.models.generate_content(
                    model=m, contents=content, config=config
                ),
                op,
                timeout_s,
            )
        self._record(model, resp.usage_metadata)
        return resp

    async def generate(
        self,
        content: Content,
        *,
        system: str | None = None,
        strong: bool = False,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        think: bool = False,
        timeout_s: float | None = None,
        route: str | None = None,
    ) -> str:
        config = self._config(system, temperature, max_tokens, None, think)
        resp = await self._generate(content, config, strong, "generate", timeout_s, route)
        return resp.text or ""

    async def generate_structured(
        self,
        content: Content,
        schema: type[T],
        *,
        system: str | None = None,
        strong: bool = False,
        temperature: float = 0.1,
        think: bool = False,
        timeout_s: float | None = None,
        route: str | None = None,
    ) -> T:
        config = self._config(system, temperature, None, schema, think)
        resp = await self._generate(content, config, strong, "structured", timeout_s, route)
        parsed = resp.parsed
        if isinstance(parsed, schema):
            return parsed
        return schema.model_validate_json(resp.text or "{}")

    async def stream(
        self,
        content: Content,
        *,
        system: str | None = None,
        strong: bool = False,
        temperature: float = 0.2,
        think: bool = True,
        timeout_s: float | None = None,
        route: str | None = None,
    ) -> AsyncIterator[str]:
        """Streams the answer. `timeout_s` bounds each attempt up to its first chunk."""
        config = self._config(system, temperature, None, None, think)

        async def open_stream(model: str):
            it = await self._client.aio.models.generate_content_stream(
                model=model, contents=content, config=config
            )
            # Quota/overload errors surface on the first read, so read it inside the failover.
            return it, await anext(it, None)

        async with self._sem:
            model, (it, first) = await self._call(
                self._chain(strong, route), open_stream, "stream", timeout_s
            )
            meta = None  # the latest counts seen; the final chunk carries the stream's totals
            chunk = first
            try:
                while chunk is not None:
                    meta = chunk.usage_metadata or meta
                    if chunk.text:
                        yield chunk.text
                    chunk = await anext(it, None)
            finally:  # also when the consumer stops early: those tokens were still spent
                self._record(model, meta)

    async def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        """Embeds in batches of 64 (API cap is 100). Truncates to the configured dimension
        (Matryoshka), which is why one column width serves both providers."""
        cfg = types.EmbedContentConfig(
            task_type="RETRIEVAL_QUERY" if query else "RETRIEVAL_DOCUMENT",
            output_dimensionality=self._embedding_dim,
        )
        out: list[list[float]] = []
        for i in range(0, len(texts), 64):
            batch = texts[i : i + 64]
            async with self._sem:
                _, resp = await self._call(
                    [self._embedding_model], partial(self._embed_batch, batch, cfg), "embed"
                )
            out.extend(e.values for e in resp.embeddings)
        if ledger := usage.current():
            ledger.embedded_texts += len(texts)
        return out

    def _embed_batch(self, batch: list[str], cfg: types.EmbedContentConfig, model: str):
        return self._client.aio.models.embed_content(model=model, contents=batch, config=cfg)
