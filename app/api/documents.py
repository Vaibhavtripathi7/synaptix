import hashlib
import re
import uuid

import pymupdf
from fastapi import APIRouter, HTTPException, Request, UploadFile, status
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.demo import give_back, spend
from app.api.deps import (
    AnswerCacheDep,
    AnswererDep,
    Caller,
    CallerDep,
    QueueDep,
    ReadLimit,
    SessionDep,
    SettingsDep,
    StorageDep,
    UploadLimit,
    WorkspaceDep,
)
from app.api.schemas import DocumentOut, ElementOut
from app.core.middleware import current_request_id
from app.core.settings import Settings
from app.core.validation import clean_filename
from app.db.models import Chunk, DocStatus, Document, Element
from app.db.session import end_read

router = APIRouter(prefix="/documents", tags=["documents"])
_FIGURE_NAME = re.compile(r"p\d+_\d+\.png")


async def owned_document(session: AsyncSession, workspace: str, document_id: uuid.UUID) -> Document:
    """The ownership check for every document route. A document in another workspace is a 404,
    not a 403, so its existence is not disclosed."""
    doc = await session.scalar(
        select(Document).where(Document.id == document_id, Document.workspace_id == workspace)
    )
    if doc is None:
        raise HTTPException(404, "document not found")
    return doc


async def readable_document(
    session: AsyncSession, caller: Caller, settings: Settings, document_id: uuid.UUID
) -> Document:
    """The check for every route that only reads a document: the caller's own, or, with a valid
    pass, one in the sample library. Changing a document still needs `owned_document`."""
    doc = await session.scalar(
        select(Document).where(
            Document.id == document_id, Document.workspace_id.in_(caller.readable(settings))
        )
    )
    if doc is None:
        raise HTTPException(404, "document not found")
    return doc


def _out(doc: Document, caller: Caller) -> DocumentOut:
    return DocumentOut.model_validate(doc).model_copy(
        update={"shared": doc.workspace_id != caller.workspace, "sample": doc.meta.get("sample")}
    )


async def _enforce_quotas(
    session: AsyncSession, workspace: str, incoming: int, settings: Settings
) -> None:
    """Document count and bytes per workspace, and bytes across all workspaces. These are soft
    limits: uploads running at the same time are checked against the same totals, so together
    they can overshoot. The upload rate limit bounds how many can run at once."""
    count, used = (
        await session.execute(
            select(func.count(), func.coalesce(func.sum(Document.size_bytes), 0)).where(
                Document.workspace_id == workspace
            )
        )
    ).one()
    if count >= settings.max_documents_per_workspace:
        raise HTTPException(409, f"workspace holds {count} documents; delete one to add more")
    if used + incoming > settings.max_workspace_bytes:
        raise HTTPException(413, "workspace storage quota reached; delete a document to add more")
    total = await session.scalar(select(func.coalesce(func.sum(Document.size_bytes), 0)))
    if total + incoming > settings.max_total_bytes:
        raise HTTPException(507, "the service is out of storage for new documents; try later")


@router.post(
    "", status_code=status.HTTP_202_ACCEPTED, response_model=DocumentOut, dependencies=[UploadLimit]
)
async def upload(
    file: UploadFile,
    request: Request,
    workspace: WorkspaceDep,
    caller: CallerDep,
    _: AnswererDep,  # fails fast with 400 if no Gemini key is available for the ingest
    session: SessionDep,
    storage: StorageDep,
    queue: QueueDep,
    settings: SettingsDep,
) -> Document:
    """Accepts a PDF, deduplicates it within the workspace, and queues ingestion.
    Re-uploading a known document returns it unchanged unless its last ingest failed."""
    if file.content_type != "application/pdf":
        raise HTTPException(415, "only application/pdf is accepted")
    limit = settings.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"file exceeds {settings.max_upload_mb} MB")
    try:
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            pages = pdf.page_count
    except Exception:
        raise HTTPException(415, "file is not a readable PDF") from None
    if pages > settings.max_pages:
        raise HTTPException(413, f"{pages} pages; the limit is {settings.max_pages}")
    if caller.on_demo_key and pages > caller.upload_pages:
        raise HTTPException(
            413, f"{pages} pages; a demo pass uploads up to {caller.upload_pages} pages"
        )

    digest = hashlib.sha256(data).hexdigest()
    doc = await session.scalar(
        select(Document).where(Document.workspace_id == workspace, Document.content_hash == digest)
    )
    if doc is not None and doc.status is not DocStatus.failed:
        return doc
    if doc is None:
        await _enforce_quotas(session, workspace, len(data), settings)
        doc = Document(
            id=uuid.uuid4(),
            size_bytes=len(data),
            workspace_id=workspace,
            filename=clean_filename(file.filename),
            content_hash=digest,
            storage_key="",
        )
        doc.storage_key = f"{doc.id}/source.pdf"
        session.add(doc)
    # Charged only for an ingest that will run: after dedupe and the quota checks. A refusal here
    # leaves the new row uncommitted, so it is rolled back with the session.
    await spend(request, caller, settings, uploads=1)
    doc.status, doc.error = DocStatus.queued, None
    try:
        await session.commit()
    except IntegrityError:
        # A concurrent upload of the same file won the insert on the unique (workspace, hash)
        # constraint. Return its row.
        await session.rollback()
        await give_back(caller, uploads=1)
        return await session.scalar(
            select(Document).where(
                Document.workspace_id == workspace, Document.content_hash == digest
            )
        )
    try:
        # After the commit, so a request that lost the insert race writes nothing.
        await storage.put(doc.storage_key, data, "application/pdf")
        # The key travels in the job payload and is never written to Postgres. The queue Redis
        # has no persistence and the worker keeps no job results, so it is gone when the job ends.
        await queue.enqueue_job(
            "ingest",
            str(doc.id),
            caller.key,
            request_id=current_request_id(),
            _job_id=f"ingest:{doc.id}",  # arq refuses a duplicate while one is queued or running
        )
    except Exception:
        # Left queued, nothing would ever ingest it, and a re-upload would return it unchanged.
        # Failed, a re-upload retries it and the purge job eventually removes it.
        doc.status, doc.error = DocStatus.failed, "the upload was interrupted; upload it again"
        await session.commit()
        await give_back(caller, uploads=1)
        raise
    return doc


_COMPUTED = ("shared", "sample")


@router.get("", response_model=list[DocumentOut], dependencies=[ReadLimit])
async def list_documents(caller: CallerDep, session: SessionDep, settings: SettingsDep) -> list:
    """The caller's documents, then (with a pass) the sample library's."""
    # The UI polls this. Plain rows of just the returned columns: building ORM entities was
    # most of the per-request cost (docs/capacity.md).
    columns = [getattr(Document, n) for n in DocumentOut.model_fields if n not in _COMPUTED]
    shared = (Document.workspace_id != caller.workspace).label("shared")
    result = await session.execute(
        select(*columns, shared, Document.meta["sample"].label("sample"))
        .where(Document.workspace_id.in_(caller.readable(settings)))
        .order_by(shared, Document.created_at.desc())
    )
    return list(result.all())


@router.get("/{document_id}", response_model=DocumentOut, dependencies=[ReadLimit])
async def get_document(
    document_id: uuid.UUID, caller: CallerDep, session: SessionDep, settings: SettingsDep
) -> DocumentOut:
    return _out(await readable_document(session, caller, settings, document_id), caller)


@router.get("/{document_id}/file", dependencies=[ReadLimit])
async def get_file(
    document_id: uuid.UUID,
    request: Request,
    caller: CallerDep,
    session: SessionDep,
    storage: StorageDep,
    settings: SettingsDep,
) -> Response:
    doc = await readable_document(session, caller, settings, document_id)
    await end_read(session)  # streaming a large file must not hold a transaction
    return await storage.response(
        doc.storage_key, "application/pdf", request.headers.get("range"), filename=doc.filename
    )


@router.get("/{document_id}/figures/{name}", dependencies=[ReadLimit])
async def get_figure(
    document_id: uuid.UUID,
    name: str,
    request: Request,
    caller: CallerDep,
    session: SessionDep,
    storage: StorageDep,
    settings: SettingsDep,
) -> Response:
    # Figure names are always p<page>_<index>.png. Anything else (dot segments, encoded
    # separators) could address another document's object once keys reach a bucket.
    if not _FIGURE_NAME.fullmatch(name):
        raise HTTPException(404, "figure not found")
    await readable_document(session, caller, settings, document_id)
    await end_read(session)
    return await storage.response(
        f"{document_id}/figures/{name}", "image/png", request.headers.get("range")
    )


@router.get(
    "/{document_id}/chunks/{chunk_id}", response_model=list[ElementOut], dependencies=[ReadLimit]
)
async def chunk_elements(
    document_id: uuid.UUID,
    chunk_id: uuid.UUID,
    caller: CallerDep,
    session: SessionDep,
    settings: SettingsDep,
) -> list[Element]:
    """The page elements (with bboxes) a chunk was built from: what a citation highlights."""
    await readable_document(session, caller, settings, document_id)
    chunk = await session.get(Chunk, chunk_id)
    if chunk is None or chunk.document_id != document_id:
        raise HTTPException(404, "chunk not found")
    rows = await session.scalars(
        select(Element).where(Element.id.in_(chunk.element_ids)).order_by(Element.order_idx)
    )
    return list(rows)


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[ReadLimit])
async def delete_document(
    document_id: uuid.UUID,
    workspace: WorkspaceDep,
    session: SessionDep,
    storage: StorageDep,
    cache: AnswerCacheDep,
) -> None:
    doc = await owned_document(session, workspace, document_id)
    await session.delete(doc)
    await session.commit()
    await cache.invalidate(workspace)  # after the commit, so no answer citing it is served
    await storage.delete_prefix(f"{document_id}/")
