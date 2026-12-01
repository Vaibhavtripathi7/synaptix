"""Invite links ("passes" in the code).

A pass is a random code in a link. Holding it lets a browser ask questions and upload a small
PDF on the server's demo Gemini key, up to an allowance, until it expires. Like workspace tokens,
only the code's SHA-256 is stored. Charging is one conditional UPDATE, so concurrent requests
can't overspend an allowance, and a failed model call is refunded."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DemoPass


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


async def create_pass(
    session: AsyncSession,
    label: str,
    *,
    questions: int = 15,
    uploads: int = 1,
    upload_pages: int = 20,
    days: int = 7,
) -> str:
    """Stores a new pass and returns its code: the only time the code exists in the clear."""
    code = secrets.token_urlsafe(24)
    session.add(
        DemoPass(
            code_hash=hash_code(code),
            label=label,
            questions_allowed=questions,
            uploads_allowed=uploads,
            max_upload_pages=upload_pages,
            expires_at=datetime.now(UTC) + timedelta(days=days),
        )
    )
    await session.commit()
    return code


def _usable():
    return (DemoPass.revoked.is_(False), DemoPass.expires_at > func.now())


async def valid_pass(session: AsyncSession, code_hash: str) -> DemoPass | None:
    """The pass, if it exists, isn't revoked and hasn't expired."""
    return await session.scalar(select(DemoPass).where(DemoPass.code_hash == code_hash, *_usable()))


async def charge(
    session: AsyncSession, code_hash: str, *, questions: int = 0, uploads: int = 0
) -> bool:
    """Spends from the allowance if all of it is left; False (and nothing spent) otherwise."""
    stmt = (
        update(DemoPass)
        .where(
            DemoPass.code_hash == code_hash,
            *_usable(),
            DemoPass.questions_used + questions <= DemoPass.questions_allowed,
            DemoPass.uploads_used + uploads <= DemoPass.uploads_allowed,
        )
        .values(
            questions_used=DemoPass.questions_used + questions,
            uploads_used=DemoPass.uploads_used + uploads,
        )
        .returning(DemoPass.id)
    )
    spent = (await session.execute(stmt)).first() is not None
    await session.commit()
    return spent


async def refund(
    session: AsyncSession, code_hash: str, *, questions: int = 0, uploads: int = 0
) -> None:
    """Gives back what a failed request was charged. Never below zero."""
    await session.execute(
        update(DemoPass)
        .where(DemoPass.code_hash == code_hash)
        .values(
            questions_used=func.greatest(DemoPass.questions_used - questions, 0),
            uploads_used=func.greatest(DemoPass.uploads_used - uploads, 0),
        )
    )
    await session.commit()


async def revoke(session: AsyncSession, label: str) -> int:
    """Revokes every pass with this label; returns how many."""
    result = await session.execute(
        update(DemoPass)
        .where(DemoPass.label == label, DemoPass.revoked.is_(False))
        .values(revoked=True)
    )
    await session.commit()
    return result.rowcount
