import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.api.demo import give_back, spend
from app.api.deps import (
    AnswererDep,
    CallerDep,
    ModelLimit,
    QueueDep,
    ReadLimit,
    SessionDep,
    SettingsDep,
    WorkspaceDep,
)
from app.core.middleware import current_request_id
from app.db.models import AnalysisKind, AnalysisRun, DocStatus, Document, RunStatus

router = APIRouter(prefix="/analyses", tags=["analyses"])
# Pass questions an analysis costs: a study guide is several model calls over the whole document.
_ANALYSIS_COST = 3


class AnalysisRequest(BaseModel):
    kind: AnalysisKind
    document_ids: list[uuid.UUID] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def _arity(self) -> "AnalysisRequest":
        need = 2 if self.kind is AnalysisKind.comparison else 1
        if len(self.document_ids) != need:
            raise ValueError(f"{self.kind.value} analysis takes exactly {need} document id(s)")
        return self


class AnalysisOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: AnalysisKind
    document_ids: list[uuid.UUID]
    status: RunStatus
    result: dict | None
    usage: dict | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


@router.post(
    "", status_code=status.HTTP_202_ACCEPTED, response_model=AnalysisOut, dependencies=[ModelLimit]
)
async def create(
    body: AnalysisRequest,
    request: Request,
    workspace: WorkspaceDep,
    caller: CallerDep,
    settings: SettingsDep,
    _: AnswererDep,  # 400 now, rather than a failed job later, if no key is available
    session: SessionDep,
    queue: QueueDep,
) -> AnalysisRun:
    """Queues an analysis of ready documents. Poll GET /analyses/{id} for the result."""
    docs = list(
        await session.scalars(
            select(Document).where(
                Document.id.in_(body.document_ids),
                Document.workspace_id.in_(caller.readable(settings)),
            )
        )
    )
    missing = set(body.document_ids) - {d.id for d in docs}
    if missing:
        raise HTTPException(404, f"unknown document(s): {', '.join(map(str, missing))}")
    not_ready = [str(d.id) for d in docs if d.status is not DocStatus.ready]
    if not_ready:
        raise HTTPException(409, f"document(s) not ready: {', '.join(not_ready)}")
    await spend(request, caller, settings, questions=_ANALYSIS_COST)
    run = AnalysisRun(workspace_id=workspace, kind=body.kind, document_ids=body.document_ids)
    session.add(run)
    await session.commit()
    try:
        await queue.enqueue_job(
            "analyze",
            str(run.id),
            caller.key,
            request_id=current_request_id(),
            _job_id=f"analyze:{run.id}",
        )
    except Exception:
        # Otherwise the run stays queued and a client polling it waits forever.
        run.status, run.error = RunStatus.failed, "the analysis could not be queued; try again"
        await session.commit()
        await give_back(caller, questions=_ANALYSIS_COST)
        raise
    return run


@router.get("", response_model=list[AnalysisOut], dependencies=[ReadLimit])
async def list_runs(
    workspace: WorkspaceDep, session: SessionDep, document_id: uuid.UUID | None = None
) -> list[AnalysisRun]:
    stmt = (
        select(AnalysisRun)
        .where(AnalysisRun.workspace_id == workspace)
        .order_by(AnalysisRun.created_at.desc())
    )
    if document_id:
        stmt = stmt.where(AnalysisRun.document_ids.any(document_id))
    return list(await session.scalars(stmt))


@router.get("/{run_id}", response_model=AnalysisOut, dependencies=[ReadLimit])
async def get_run(run_id: uuid.UUID, workspace: WorkspaceDep, session: SessionDep) -> AnalysisRun:
    run = await session.get(AnalysisRun, run_id)
    if run is None or run.workspace_id != workspace:
        raise HTTPException(404, "analysis not found")
    return run
