"""What an invite link costs, and the daily backstop across all links.

A request paid with the demo key is charged to its link before any model call and refunded if
the model fails. On top of the per-pass allowances, a day's demo-key spending across every pass
is capped in units (a question is 1, an upload 3), counted per Pacific day because that is when
Google's free tier resets, so passes together can't exhaust the key."""

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from google.genai import errors
from redis.exceptions import RedisError

from app import passes
from app.api.deps import CallerDep, ReadLimit, SessionDep
from app.core.settings import Settings
from app.db.session import SessionLocal

router = APIRouter(tags=["demo"])

NO_QUESTIONS = "this link has no free questions left; add your own Gemini key to keep going"
NO_UPLOADS = "this link has no free uploads left; add your own Gemini key to upload more"
BUDGET_USED = (
    "today's free questions are used up; they reset at 13:30 IST, or add your own Gemini key"
)
OWN_QUOTA = "your Gemini key has reached its quota; try again later or use another key"
_UPLOAD_UNITS = 3
_PACIFIC = ZoneInfo("America/Los_Angeles")


class DemoBudget:
    """Demo-key units spent today, across all passes, in the queue Redis (which never evicts)."""

    def __init__(self, redis) -> None:
        self._redis = redis

    @staticmethod
    def _key() -> str:
        return f"demo:units:{datetime.now(_PACIFIC):%Y-%m-%d}"

    async def take(self, units: int, cap: int) -> bool:
        key = self._key()
        try:
            spent = await self._redis.incrby(key, units)
            await self._redis.expire(key, 2 * 86_400)
            if spent <= cap:
                return True
            await self._redis.decrby(key, units)
        except (RedisError, OSError):
            pass  # fail closed: an unknown spend must not reach the key
        return False


async def spend(
    request: Request, caller, settings: Settings, *, questions: int = 0, uploads: int = 0
) -> None:
    """Charges a demo-key request to its pass and to today's budget; a no-op for anyone paying
    with their own key."""
    if not caller.on_demo_key:
        return
    async with SessionLocal() as s:
        if not await passes.charge(s, caller.pass_hash, questions=questions, uploads=uploads):
            raise HTTPException(403, NO_UPLOADS if uploads else NO_QUESTIONS)
    budget: DemoBudget = request.app.state.demo_budget
    if not await budget.take(questions + uploads * _UPLOAD_UNITS, settings.demo_daily_units):
        await give_back(caller, questions=questions, uploads=uploads)
        raise HTTPException(429, BUDGET_USED, headers={"Retry-After": "3600"})


async def give_back(caller, *, questions: int = 0, uploads: int = 0) -> None:
    """Refunds a pass for a request whose model work failed."""
    if caller.on_demo_key:
        async with SessionLocal() as s:
            await passes.refund(s, caller.pass_hash, questions=questions, uploads=uploads)


def quota_error(exc: BaseException, caller) -> HTTPException | None:
    """A daily quota that ran out on every model, as the caller should hear it."""
    if isinstance(exc, errors.APIError) and exc.code == 429:
        return HTTPException(429, BUDGET_USED if caller.on_demo_key else OWN_QUOTA)
    return None


@router.get("/pass", dependencies=[ReadLimit])
async def pass_status(caller: CallerDep, session: SessionDep) -> dict:
    """What the caller's pass has left. 404 without a pass; an expired one is a 403 earlier."""
    if caller.pass_hash is None:
        raise HTTPException(404, "no invite link on this request")
    p = await passes.valid_pass(session, caller.pass_hash)
    return {
        "label": p.label,
        "questions_left": p.questions_allowed - p.questions_used,
        "questions_allowed": p.questions_allowed,
        "uploads_left": p.uploads_allowed - p.uploads_used,
        "max_upload_pages": p.max_upload_pages,
        "expires_at": p.expires_at,
    }
