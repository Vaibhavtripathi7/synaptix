import hashlib
from dataclasses import dataclass
from typing import Annotated

from arq import ArqRedis
from fastapi import Depends, Header, HTTPException, Request
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import Admission, RateLimiter
from app.core.settings import Settings, get_settings
from app.core.validation import GEMINI_KEY, WORKSPACE_TOKEN
from app.db.session import get_session
from app.passes import hash_code, valid_pass
from app.rag.answer import Answerer, MissingKeyError, answerer_for
from app.rag.cache import AnswerCache
from app.storage import Storage


def _storage(request: Request) -> Storage:
    return request.app.state.storage


def _queue(request: Request) -> ArqRedis:
    return request.app.state.queue


def _workspace(x_workspace: Annotated[str | None, Header()] = None) -> str:
    """Resolves the caller's workspace from its token.

    The token is a bearer capability (holding it means owning the library), so it must be long
    and random; the UI generates 256 bits. Only its SHA-256 is stored, so a copy of the database
    grants access to nothing."""
    if not x_workspace or not WORKSPACE_TOKEN.fullmatch(x_workspace):
        raise HTTPException(
            401, "send an X-Workspace token: 32 to 256 characters of A-Z, a-z, 0-9, - and _"
        )
    return hashlib.sha256(x_workspace.encode()).hexdigest()


def _gemini_key(x_gemini_key: Annotated[str | None, Header()] = None) -> SecretStr | None:
    """The caller's own Gemini key, if they sent one. Wrapped right away so every repr masks
    it, including arq's job log lines, which print job arguments."""
    key = (x_gemini_key or "").strip()
    if not key:
        return None
    if not GEMINI_KEY.fullmatch(key):
        raise HTTPException(400, "the X-Gemini-Key header is not a well-formed Gemini API key")
    return SecretStr(key)


PASS_EXPIRED = "this demo link has expired or was revoked; add your own Gemini key to continue"


@dataclass(frozen=True, slots=True)
class Caller:
    """Who is asking, who pays, and what they may read.

    `key` is the key that pays: the caller's own, or the demo key when a valid pass stands in for
    one (`on_demo_key`). `pass_hash` is set for a valid pass, which also opens the sample
    library for reading, whoever pays."""

    workspace: str
    key: SecretStr | None
    pass_hash: str | None = None
    on_demo_key: bool = False
    upload_pages: int = 0  # the pass's page cap for uploads on the demo key

    def readable(self, settings: Settings) -> tuple[str, ...]:
        if self.pass_hash and settings.demo_workspace:
            return (self.workspace, settings.demo_workspace)
        return (self.workspace,)


async def _caller(
    workspace: Annotated[str, Depends(_workspace)],
    key: Annotated[SecretStr | None, Depends(_gemini_key)],
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    x_demo_pass: Annotated[str | None, Header()] = None,
) -> Caller:
    """Resolved once per request. The demo key is chosen only here, and only for a valid pass
    with no key of the caller's own."""
    if not x_demo_pass:
        return Caller(workspace, key)
    found = (
        await valid_pass(session, hash_code(x_demo_pass))
        if WORKSPACE_TOKEN.fullmatch(x_demo_pass)
        else None
    )
    if found is None:
        raise HTTPException(403, PASS_EXPIRED)
    if key is None and settings.demo_gemini_key is not None:
        return Caller(
            workspace, settings.demo_gemini_key, found.code_hash, True, found.max_upload_pages
        )
    return Caller(workspace, key, found.code_hash)


def _answerer(caller: Annotated[Caller, Depends(_caller)]) -> Answerer:
    try:
        return answerer_for(caller.key.get_secret_value() if caller.key else None)
    except MissingKeyError as exc:
        raise HTTPException(400, str(exc)) from None


def _limit(bucket: str):
    """Dependency factory: charge one request to `bucket` for this workspace and client IP."""

    async def check(request: Request, workspace: Annotated[str, Depends(_workspace)]) -> None:
        limiter: RateLimiter = request.app.state.limiter
        await limiter.check(workspace, bucket, getattr(request.state, "client_ip", None))

    return Depends(check)


def _admission(request: Request) -> Admission:
    return request.app.state.admission


def _answer_cache(request: Request) -> AnswerCache:
    return request.app.state.answer_cache


SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
StorageDep = Annotated[Storage, Depends(_storage)]
QueueDep = Annotated[ArqRedis, Depends(_queue)]
WorkspaceDep = Annotated[str, Depends(_workspace)]
GeminiKeyDep = Annotated[SecretStr | None, Depends(_gemini_key)]
CallerDep = Annotated[Caller, Depends(_caller)]
# Resolving the answerer also proves a key is available, so jobs are never queued without one.
AnswererDep = Annotated[Answerer, Depends(_answerer)]
AdmissionDep = Annotated[Admission, Depends(_admission)]
AnswerCacheDep = Annotated[AnswerCache, Depends(_answer_cache)]
ModelLimit = _limit("model")
UploadLimit = _limit("upload")
ReadLimit = _limit("read")
