"""Answer cache, with coalescing of identical questions in flight on one replica.

Keys include the workspace's library version, a random token deleted whenever the documents the
workspace can search change. The next request on the database path mints a new one, so answers
from before the change are never looked up again and a hit needs no database read. The token is
random rather than a counter because this Redis evicts, and a counter that restarted at zero
would collide with old keys.

Redis errors count as misses. Versions expire after _VERSION_TTL_S, which bounds how long a
failed invalidation can keep serving answers from before a change. The one exception is the
sample library shared by invite links: its version is pinned (no expiry), because those
documents change only when the operator re-ingests one, which invalidates it like any other.

This must not be the job queue's Redis: it runs allkeys-lru and would evict queued jobs."""

import asyncio
import hashlib
import json
import secrets
import uuid

import structlog
from redis.exceptions import RedisError

from app.core.metrics import ANSWER_CACHE
from app.core.settings import Settings

log = structlog.get_logger()

_FORMAT = 1  # bump when the cached payload's shape changes
_VERSION_TTL_S = 600


def cache_key(
    workspace: str,
    version: str,
    document_ids: list[uuid.UUID] | None,
    question: str,
    style: str,
    settings: Settings,
) -> str:
    material = {
        "format": _FORMAT,
        "workspace": workspace,
        "version": version,
        "docs": sorted({str(i) for i in document_ids}) if document_ids else "*",
        "question": " ".join(question.casefold().split()).rstrip(" ?.!"),
        "style": style,
        "config": [
            settings.llm_model,
            settings.embedding_model,
            settings.reranker,
            settings.retrieval_k,
            settings.rerank_top_n,
            settings.context_tokens,
        ],
    }
    return "ans:" + hashlib.sha256(json.dumps(material).encode()).hexdigest()


class AnswerCache:
    def __init__(self, redis, ttl_s: int) -> None:
        self._redis, self._ttl = redis, ttl_s
        self._leaders: dict[str, asyncio.Future] = {}

    async def version(self, scope: str) -> str | None:
        """The library version of `scope` (a workspace), or None if it was never minted, has
        expired, or was invalidated."""
        if not self._ttl:
            return None
        try:
            raw = await self._redis.get(f"lib:{scope}")
        except (RedisError, OSError) as exc:
            log.warning("cache.unavailable", error=str(exc))
            return None
        return raw.decode() if raw else None

    async def mint_version(self, scope: str, *, pinned: bool = False) -> str:
        """Sets a new version unless a concurrent request got there first, and returns whichever
        version won. Counts a miss, since callers only get here when there was no version. A
        pinned version never expires."""
        token = secrets.token_hex(8)
        if not self._ttl:
            return token
        ANSWER_CACHE.labels("miss").inc()
        key = f"lib:{scope}"
        try:
            # NX with GET (Redis 7) sets and reads in one atomic step: the old value if another
            # request already set one, None if this token won.
            ttl = None if pinned else _VERSION_TTL_S
            current = await self._redis.set(key, token, nx=True, get=True, ex=ttl)
            if pinned and current:
                await self._redis.persist(key)  # one minted unpinned earlier now stays
        except (RedisError, OSError) as exc:
            log.warning("cache.unavailable", error=str(exc))
            return token
        return current.decode() if current else token

    async def get(self, key: str) -> dict | None:
        if not self._ttl:
            return None
        try:
            raw = await self._redis.get(key)
        except (RedisError, OSError) as exc:
            ANSWER_CACHE.labels("error").inc()
            log.warning("cache.unavailable", error=str(exc))
            return None
        ANSWER_CACHE.labels("hit" if raw else "miss").inc()
        return json.loads(raw) if raw else None

    async def follow(self, key: str) -> asyncio.Future | None:
        """Returns the future to wait on if another request on this replica is computing `key`.
        Otherwise registers the caller as leader and returns None.

        The caller's lookup can miss just before a leader stores its answer and stands down.
        Leaders store first, so reading again after registering finds that answer, and the caller
        gets it as an already settled future."""
        if (leader := self._leaders.get(key)) is not None:
            ANSWER_CACHE.labels("coalesced").inc()
            return leader
        self._leaders[key] = leader = asyncio.get_running_loop().create_future()
        if not self._ttl:
            return None
        try:
            raw = await self._redis.get(key)
        except (RedisError, OSError) as exc:
            ANSWER_CACHE.labels("error").inc()
            log.warning("cache.unavailable", error=str(exc))
            return None
        except BaseException:
            self.abandon(key)  # cancelled: the caller won't reach its own abandon()
            raise
        if raw is None:
            return None
        ANSWER_CACHE.labels("coalesced").inc()
        self._settle(key, json.loads(raw))
        return leader

    async def put(self, key: str, value: dict, *, ttl_s: int | None = None) -> None:
        """Stores the leader's answer and hands it to everyone who waited on it."""
        if self._ttl:
            try:
                await self._redis.set(key, json.dumps(value), ex=ttl_s or self._ttl)
            except (RedisError, OSError) as exc:
                log.warning("cache.unavailable", error=str(exc))
        self._settle(key, value)

    async def invalidate(self, workspace: str) -> None:
        await invalidate_library(self._redis, workspace)

    def abandon(self, key: str) -> None:
        """The leader failed: waiters stop waiting and compute for themselves."""
        self._settle(key, None)

    def _settle(self, key: str, value: dict | None) -> None:
        """Ends the leadership of `key`, handing `value` to everyone waiting on it."""
        if (leader := self._leaders.pop(key, None)) and not leader.done():
            leader.set_result(value)


async def invalidate_library(redis, workspace: str) -> None:
    """Call after committing a change to what `workspace` can search. Before the commit, another
    request could mint a fresh version while still reading the old state."""
    try:
        await redis.delete(f"lib:{workspace}")
    except (RedisError, OSError) as exc:
        ANSWER_CACHE.labels("invalidation_failed").inc()
        log.warning("cache.invalidation_failed", workspace=workspace, error=str(exc))
