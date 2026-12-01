"""Operator commands, run on the server.

    uv run python -m app.admin create alex [--questions 15] [--uploads 1] [--days 7]
    uv run python -m app.admin list
    uv run python -m app.admin revoke alex
    uv run python -m app.admin sample <document id> --source TEXT --licence TEXT --question TEXT...

`create` prints the invite link once; the code is not stored and can't be shown again."""

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import select

from app import passes
from app.core.settings import get_settings
from app.db.models import DemoPass, Document
from app.db.session import SessionLocal


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.admin")
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create", help="make a invite link and print its link")
    c.add_argument("label")
    c.add_argument("--questions", type=int, default=15)
    c.add_argument("--uploads", type=int, default=1)
    c.add_argument("--upload-pages", type=int, default=20)
    c.add_argument("--days", type=int, default=7)
    sub.add_parser("list", help="passes with what they have used")
    r = sub.add_parser("revoke", help="stop a pass working")
    r.add_argument("label")
    s = sub.add_parser("sample", help="mark a document as part of the sample library")
    s.add_argument("document_id", type=uuid.UUID)
    s.add_argument("--source", required=True)
    s.add_argument("--licence", required=True)
    s.add_argument("--question", action="append", required=True, dest="questions")
    return p


async def run(argv: list[str]) -> None:
    args = _parser().parse_args(argv)
    async with SessionLocal() as session:
        match args.command:
            case "create":
                code = await passes.create_pass(
                    session,
                    args.label,
                    questions=args.questions,
                    uploads=args.uploads,
                    upload_pages=args.upload_pages,
                    days=args.days,
                )
                print(f"{get_settings().public_url.rstrip('/')}/app/?pass={code}")
            case "list":
                rows = await session.scalars(select(DemoPass).order_by(DemoPass.created_at))
                for p in rows:
                    state = "revoked" if p.revoked else f"expires {p.expires_at:%Y-%m-%d %H:%M}"
                    print(
                        f"{p.label:24s} questions {p.questions_used}/{p.questions_allowed}"
                        f"  uploads {p.uploads_used}/{p.uploads_allowed}  {state}"
                    )
            case "revoke":
                print(f"revoked {await passes.revoke(session, args.label)}")
            case "sample":
                doc = await session.get(Document, args.document_id)
                if doc is None:
                    sys.exit(f"no document {args.document_id}")
                sample = {"source": args.source, "licence": args.licence}
                doc.meta = {**doc.meta, "sample": sample | {"questions": args.questions}}
                await session.commit()
                print(f"{doc.filename}: sample with {len(args.questions)} suggested questions")


def main() -> None:
    asyncio.run(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
