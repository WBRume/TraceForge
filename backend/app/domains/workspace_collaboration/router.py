"""Authenticated collaboration API; local paths never cross this boundary."""

from __future__ import annotations

import tempfile

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app.core.distributed_lock import LockAcquireTimeout, lock_task
from app.dependencies import get_current_user, get_db
from app.domains.auth.models.user import User, WorkspacePermission
from app.domains.task.models.task import SddTask
from app.domains.workspace.services import workspace_service
from app.workspace_host import binary

from . import content, export, history, service, session
from .schemas import (
    DeliveryReceipt,
    DisableRequest,
    EnableRequest,
    Fence,
    HandoffRequest,
    LeaseRequest,
    MissingObjectsRequest,
)

router = APIRouter(prefix="/workspaces/{ws_id}/tasks/{task_id}/collaboration", tags=["Workspace collaboration"])


def _task(
    db: Session, ws_id: str, task_id: str, user: User | str, *, write: bool = False, allow_baselined: bool = False
) -> SddTask:
    user_id = user if isinstance(user, str) else user.id
    if not workspace_service.get_workspace_member(db, ws_id, user_id):
        raise HTTPException(403, "No access to this workspace")
    task = db.query(SddTask).filter_by(id=task_id, workspace_id=ws_id).first()
    if task is None:
        raise HTTPException(404, "Task not found")
    if write:
        if not workspace_service.user_has_permission(db, ws_id, user_id, WorkspacePermission.START_TASK):
            raise HTTPException(403, "No permission to collaborate on this task")
        if task.baselined_at is not None and not allow_baselined:
            raise HTTPException(403, "Baselined task is read-only")
    return task


def _invoke(db: Session, function, *args, **kwargs):
    try:
        result = function(db, *args, **kwargs)
        db.commit()
        return result
    except service.CollaborationError as exc:
        if exc.code == "RECOVERY_REQUIRED":
            db.commit()
        else:
            db.rollback()
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from exc
    except (ValueError, OSError) as exc:
        db.rollback()
        raise HTTPException(409, {"code": "COLLABORATION_CONTENT_ERROR", "message": str(exc)}) from exc


async def _locked(
    db: Session,
    ws_id: str,
    task_id: str,
    user: User,
    function,
    *args,
    write: bool = True,
    allow_baselined: bool = False,
):
    user_id = user.id
    bind = db.get_bind()
    db.close()

    def execute():
        with Session(bind=bind) as transaction:
            task = _task(transaction, ws_id, task_id, user_id, write=write, allow_baselined=allow_baselined)
            return _invoke(transaction, function, task, user_id, *args)

    try:
        async with lock_task(task_id):
            return await run_in_threadpool(execute)
    except LockAcquireTimeout as exc:
        raise HTTPException(409, {"code": "TASK_BUSY", "message": "Task is being updated; retry shortly"}) from exc


@router.get("")
def state(ws_id: str, task_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _invoke(
        db,
        lambda session, task: service.get_state(session, task, include_driver_profile=True),
        _task(db, ws_id, task_id, user),
    )


@router.post("/enable")
async def enable(
    ws_id: str, task_id: str, data: EnableRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    return await _locked(db, ws_id, task_id, user, service.enable, data)


@router.get("/review/diff")
async def review_diff(
    ws_id: str,
    task_id: str,
    scope: str = "cumulative",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from . import review

    return await _locked(
        db, ws_id, task_id, user, lambda session, task, user_id: review.diff(session, task, user_id, scope), write=False
    )


@router.post("/lease")
def lease(
    ws_id: str, task_id: str, data: LeaseRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    # Existing delivery connections may finish and leave after the task is frozen.
    task = _task(db, ws_id, task_id, user, write=True, allow_baselined=True)
    return _invoke(db, service.renew_lease, task, user.id, data)


@router.post("/claim-driver")
async def claim_driver(
    ws_id: str, task_id: str, data: EnableRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    return await _locked(db, ws_id, task_id, user, service.claim_driver, data)


@router.get("/handoffs")
def handoffs(ws_id: str, task_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _task(db, ws_id, task_id, user)
    return _invoke(db, service.handoff_history, task_id)


@router.get("/human-changes")
def human_changes(
    ws_id: str,
    task_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _task(db, ws_id, task_id, user)
    return history.list_changes(db, task_id, page, page_size)


@router.get("/human-changes/{handoff_id}")
def human_change(
    ws_id: str,
    task_id: str,
    handoff_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _task(db, ws_id, task_id, user)
    return _invoke(db, history.change_detail, task_id, handoff_id)


class ReleaseRequest(LeaseRequest):
    operation_id: str = Field(min_length=1, max_length=128)


@router.post("/release-driver")
async def release_driver(
    ws_id: str,
    task_id: str,
    data: ReleaseRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await _locked(db, ws_id, task_id, user, session.release_driver, data, allow_baselined=True)


class LatestSnapshotRequest(BaseModel):
    base_snapshot_id: str | None = Field(default=None, max_length=128)


@router.post("/latest-snapshot")
async def latest_snapshot(
    ws_id: str,
    task_id: str,
    data: LatestSnapshotRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await _locked(db, ws_id, task_id, user, session.download, data.base_snapshot_id, write=False)


@router.get("/snapshots/{snapshot_id}")
def snapshot(
    ws_id: str,
    task_id: str,
    snapshot_id: str,
    base_snapshot_id: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _task(db, ws_id, task_id, user)
    target = _invoke(db, service.get_snapshot, task_id, snapshot_id)
    if base_snapshot_id:
        from .delta import between

        try:
            base = service.get_snapshot(db, task_id, base_snapshot_id)
        except service.CollaborationError as exc:
            if exc.status_code != 404:
                raise
        else:
            return between(base, target)
    return target


@router.get("/snapshots/{snapshot_id}/pages")
def snapshot_page(
    ws_id: str,
    task_id: str,
    snapshot_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=2048, ge=1, le=4096),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _task(db, ws_id, task_id, user)
    try:
        manifest = service.get_snapshot(db, task_id, snapshot_id)
    except service.CollaborationError as exc:
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from exc
    repositories = []
    position = 0
    for repo in manifest["repositories"]:
        files = repo["files"]
        start = max(0, offset - position)
        end = max(0, offset + limit - position)
        repositories.append({**repo, "files": files[start:end]})
        position += len(files)
    return {
        "manifest": {**manifest, "repositories": repositories},
        "next_offset": offset + limit if offset + limit < position else None,
    }


@router.post("/objects/missing")
def missing(
    ws_id: str,
    task_id: str,
    data: MissingObjectsRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _task(db, ws_id, task_id, user)
    store = content.ObjectStore(db.get(SddTask, task_id))
    try:
        available = store.has_many(data.hashes)
        return {"missing": [value for value in data.hashes if value not in available]}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _object_upload_store(db: Session, ws_id: str, task_id: str, user: User, data: LeaseRequest):
    _task(db, ws_id, task_id, user, write=True)
    active = service._state(db, task_id)
    if active is None:
        raise HTTPException(409, {"code": "COLLABORATION_DISABLED", "message": "Enable collaboration first"})
    try:
        service._check_driver(active, user.id, data)
        return content.ObjectStore(db.get(SddTask, task_id))
    except service.CollaborationError as exc:
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from exc


@router.put("/objects/{sha256}")
async def upload_object(
    ws_id: str,
    task_id: str,
    sha256: str,
    request: Request,
    client_id: str,
    instance_id: str,
    lease_epoch: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    identity = LeaseRequest(client_id=client_id, instance_id=instance_id, lease_epoch=lease_epoch)
    store = await run_in_threadpool(_object_upload_store, db, ws_id, task_id, user, identity)
    db.close()
    try:
        with tempfile.TemporaryFile() as source:
            await binary.receive(request, source, content.MAX_OBJECT_BYTES)
            return await run_in_threadpool(store.put_file, source, sha256)
    except ValueError as exc:
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc


@router.get("/objects/{sha256}")
def download_object(
    ws_id: str, task_id: str, sha256: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    task = _task(db, ws_id, task_id, user)
    store = content.ObjectStore(task)
    db.close()
    try:
        source = store.open_file(sha256)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Collaboration object not found") from exc
    except ValueError as exc:
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc
    return StreamingResponse(
        binary.chunks(source),
        media_type="application/octet-stream",
        headers={"ETag": '"' + sha256 + '"', "Cache-Control": "private, immutable"},
        background=BackgroundTask(source.close),
    )


@router.post("/review/export")
def export_review(
    ws_id: str,
    task_id: str,
    data: export.ExportRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _task(db, ws_id, task_id, user)
    store = content.ObjectStore(task)
    db.close()
    try:
        archive = export.archive(store, data.files)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except OverflowError as exc:
        raise HTTPException(413, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc
    return StreamingResponse(
        iter(lambda: archive.read(1024 * 1024), b""),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="task-files.zip"', "Cache-Control": "private, no-store"},
        background=BackgroundTask(archive.close),
    )


@router.post("/handoff")
async def handoff(
    ws_id: str,
    task_id: str,
    data: HandoffRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    result = await _locked(db, ws_id, task_id, user, service.handoff, data)
    if data.submission_id:
        from app.domains.task.services.chat_submission_service import schedule

        schedule(data.submission_id)
    return result


@router.post("/receipt")
def receipt(
    ws_id: str,
    task_id: str,
    data: DeliveryReceipt,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _task(db, ws_id, task_id, user, write=True, allow_baselined=True)
    return _invoke(db, service.receipt, task, user.id, data)


@router.post("/disable")
def disable(
    ws_id: str,
    task_id: str,
    data: DisableRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _task(db, ws_id, task_id, user, write=True, allow_baselined=True)
    return _invoke(db, service.disable, task, user.id, data, data.operation_id)


class CancelRequest(Fence):
    operation_id: str = Field(min_length=1, max_length=128)
    submission_id: str


@router.post("/cancel-preparation")
async def cancel(
    ws_id: str, task_id: str, data: CancelRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    return await _locked(db, ws_id, task_id, user, service.cancel_preparation, data, data.submission_id)


class PreparationFailureRequest(CancelRequest):
    error_message: str = Field(min_length=1, max_length=1000)


@router.post("/fail-preparation")
async def fail_preparation(
    ws_id: str,
    task_id: str,
    data: PreparationFailureRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await _locked(
        db, ws_id, task_id, user, service.cancel_preparation, data, data.submission_id, data.error_message
    )


class RecoverRequest(Fence):
    operation_id: str = Field(min_length=1, max_length=128)


@router.post("/recover-input")
async def recover_input(
    ws_id: str,
    task_id: str,
    data: RecoverRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    result = await _locked(db, ws_id, task_id, user, service.recover_input, data, data.operation_id)
    if result.get("pending_submission_id"):
        from app.domains.task.services.chat_submission_service import schedule

        schedule(result["pending_submission_id"])
    return result


@router.post("/recover-output")
async def recover_output(
    ws_id: str,
    task_id: str,
    data: RecoverRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await _locked(db, ws_id, task_id, user, service.recover_output, data)
