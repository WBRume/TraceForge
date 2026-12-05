"""
Unified queue query/management routes.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.agents.supervision import process_supervisor
from app.core.logging import audit_log
from app.core.offload import run_db, run_db_txn
from app.dependencies import get_current_user, get_db, require_admin
from app.domains.ai.schemas.queue import (
    OrphanedJobCleanupConfirmationRequest,
    OrphanedJobItem,
    OrphanedJobListResponse,
    OrphanedJobProtectionRequest,
    OrphanedJobProtectionResponse,
    OrphanedJobRecoveryResponse,
    OrphanedJobRetryTerminationRequest,
    QueueActionValue,
    QueueJobActionResponse,
    QueueJobCommand,
    QueueJobItem,
    QueueJobListResponse,
    QueueSourceValue,
    QueueStatusValue,
    QueueViewValue,
    WorkspaceJobOutput,
)
from app.domains.ai.services import queue_service
from app.domains.auth.models.user import User

router = APIRouter(prefix="/queue/jobs", tags=["Queue"])


def _orphaned_item(job) -> OrphanedJobItem:
    return OrphanedJobItem(
        job_id=job.id,
        workspace_id=job.workspace_id,
        task_id=job.task_id,
        queue_key=str(job.queue_key or ""),
        status=job.status.value if hasattr(job.status, "value") else str(job.status),
        attempt_count=int(job.attempt_count or 0),
        max_attempts=int(job.max_attempts or 1),
        worker_id=job.worker_id,
        worker_boot_id=job.worker_boot_id,
        run_token=job.run_token,
        process_pid=job.process_pid,
        process_started_at=job.process_started_at,
        process_group_id=job.process_group_id,
        first_failure_at=job.first_failure_at,
        orphaned_at=job.orphaned_at,
        last_reap_attempt_at=job.last_reap_attempt_at,
        last_reap_verified_at=job.last_reap_verified_at,
        next_reap_at=job.next_reap_at,
        reap_failure_count=int(job.reap_failure_count or 0),
        last_reap_error=job.last_reap_error,
        failure_code=job.failure_code,
        terminal_reason=job.terminal_reason,
        manual_intervention_required=bool(job.manual_intervention_required),
        manual_intervention_operator_id=job.manual_intervention_operator_id,
        manual_intervention_reason=job.manual_intervention_reason,
        manual_intervention_evidence=job.manual_intervention_evidence,
    )


@router.get("/orphaned", response_model=OrphanedJobListResponse)
def list_orphaned_queue_jobs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rows, total = queue_service.list_orphaned_jobs(
        db,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
    )
    return OrphanedJobListResponse(
        items=[_orphaned_item(row) for row in rows],
        total=total,
    )


@router.post("/orphaned/{job_id}/protect", response_model=OrphanedJobProtectionResponse)
def protect_orphaned_queue_job(
    job_id: str,
    request: OrphanedJobProtectionRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        queue_service.protect_orphaned_job(
            db,
            job_id=job_id,
            operator_id=current_user.id,
            reason=request.reason,
            evidence=request.evidence,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return OrphanedJobProtectionResponse(
        job_id=job_id,
        message="Orphaned job protected for manual recovery",
    )


async def _recover_orphaned_job(
    *,
    job_id: str,
    operator_id: str,
    reason: str,
    evidence: str | None,
    confirm_cleanup: bool,
) -> OrphanedJobRecoveryResponse:
    from app.agents import EXECUTION_KIND_REMOTE_SESSION
    from app.domains.ai.services.ai_job_convergence_service import evidence_from_stop_result
    from app.domains.ai.services.jobs import attempts as ai_job_attempts
    from app.domains.ai.services.jobs.publishing import publish_converged_job
    from app.domains.ai.services.jobs.reaper import stop_remote_session

    try:
        if confirm_cleanup:
            adopted = await run_db_txn(
                lambda db: queue_service.begin_orphaned_cleanup_confirmation(
                    db,
                    job_id=job_id,
                    operator_id=operator_id,
                    reason=reason,
                    evidence=str(evidence or ""),
                )
            )
        else:
            adopted = await run_db_txn(
                lambda db: queue_service.begin_orphaned_retry_termination(
                    db,
                    job_id=job_id,
                    operator_id=operator_id,
                    reason=reason,
                )
            )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    result = None
    remote = adopted.get("execution_kind") == EXECUTION_KIND_REMOTE_SESSION
    if remote:
        # A remote session has no local PID to verify. Both administrator
        # recovery actions require an actual provider stop acknowledgement.
        result = await stop_remote_session(adopted)
    elif confirm_cleanup:
        result = await process_supervisor.verify_persisted_cleanup(
            adopted.get("process_pid"),
            adopted.get("process_started_at"),
            adopted.get("process_group_id"),
        )
    else:
        previous_token = str(adopted.get("previous_run_token") or "")
        # Persisted identity validation is mandatory for an administrator
        # retry.  An in-memory attempt is only a fallback for rows that have
        # no persisted PID or when the first attempt did not settle the tree.
        if adopted.get("process_pid"):
            result = await process_supervisor.stop_persisted(
                adopted.get("process_pid"),
                adopted.get("process_started_at"),
                reason,
                process_group_id=adopted.get("process_group_id"),
            )
        if previous_token and (result is None or not result.confirmed_dead):
            managed_result = await process_supervisor.stop_attempt(previous_token, reason)
            if managed_result is not None and (result is None or managed_result.confirmed_dead):
                result = managed_result

    confirmed_dead = bool(result.stop_acknowledged) if remote else bool(result is not None and result.confirmed_dead)
    error_code = getattr(result, "failure_code" if remote else "error_code", None)
    stop_evidence = (
        evidence_from_stop_result(result, remote_session_started=True, execution_kind=EXECUTION_KIND_REMOTE_SESSION)
        if remote
        else None
    )
    payload = await run_db(
        ai_job_attempts.finish_termination_sync,
        adopted["job_id"],
        adopted["run_token"],
        confirmed_dead=confirmed_dead,
        reason=(result.error_message if result and result.error_message else reason),
        failure_code=(
            error_code
            if error_code
            else ("MANUAL_CLEANUP_UNVERIFIED" if confirm_cleanup else "MANUAL_TERMINATION_UNCONFIRMED")
        ),
        evidence=stop_evidence,
        recovered_result=result.recovered_result if remote and result else None,
        expected_termination_attempt=adopted["termination_attempt"],
    )
    if payload:
        await publish_converged_job(payload)
    audit_log(
        action=("orphaned_job_cleanup_confirmed" if confirm_cleanup else "orphaned_job_retry_termination"),
        outcome="success" if confirmed_dead and payload else "failed",
        resource_type="ai_job",
        resource_id=adopted["job_id"],
        operator_id=operator_id,
        workspace_id=adopted.get("workspace_id"),
        task_id=adopted.get("task_id"),
        reason=reason,
        evidence=evidence,
        failure_code=error_code,
    )
    if not payload:
        raise HTTPException(status_code=409, detail="Orphaned job recovery lost its state fence")
    if not confirmed_dead:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Process cleanup could not be verified; job remains ORPHANED",
                "status": payload.get("status"),
                "error_code": error_code,
            },
        )
    return OrphanedJobRecoveryResponse(
        job_id=adopted["job_id"],
        status=str(payload.get("status") or ""),
        confirmed_dead=True,
        message=(
            "External cleanup confirmed and orphaned job converged"
            if confirm_cleanup
            else "Termination confirmed and orphaned job converged"
        ),
    )


@router.post(
    "/orphaned/{job_id}/retry-termination",
    response_model=OrphanedJobRecoveryResponse,
)
async def retry_orphaned_queue_job_termination(
    job_id: str,
    request: OrphanedJobRetryTerminationRequest,
    current_user: User = Depends(require_admin),
):
    return await _recover_orphaned_job(
        job_id=job_id,
        operator_id=current_user.id,
        reason=request.reason,
        evidence=None,
        confirm_cleanup=False,
    )


@router.post(
    "/orphaned/{job_id}/confirm-cleanup",
    response_model=OrphanedJobRecoveryResponse,
)
async def confirm_orphaned_queue_job_cleanup(
    job_id: str,
    request: OrphanedJobCleanupConfirmationRequest,
    current_user: User = Depends(require_admin),
):
    return await _recover_orphaned_job(
        job_id=job_id,
        operator_id=current_user.id,
        reason=request.reason,
        evidence=request.evidence,
        confirm_cleanup=True,
    )


@router.get("", response_model=QueueJobListResponse)
def list_queue_jobs(
    view: QueueViewValue = Query(default="mine"),
    workspace_id: str | None = Query(default=None),
    source: QueueSourceValue | None = Query(default=None),
    status: QueueStatusValue | None = Query(default=None),
    job_type: str | None = Query(default=None),
    creator_id: str | None = Query(default=None),
    created_after: datetime | None = Query(default=None),
    created_before: datetime | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    items, total = queue_service.list_queue_jobs(
        db,
        user_id=current_user.id,
        view=view,
        workspace_id=workspace_id,
        source=source,
        status=status,
        job_type=job_type,
        creator_id=creator_id,
        created_after=created_after,
        created_before=created_before,
        page=page,
        page_size=page_size,
    )
    return QueueJobListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{source}/{job_id}", response_model=QueueJobItem)
def get_queue_job(
    source: QueueSourceValue,
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return queue_service.get_queue_job(
            db,
            source=source,
            job_id=job_id,
            user_id=current_user.id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{source}/{job_id}/output", response_model=WorkspaceJobOutput)
def get_workspace_output(
    source: QueueSourceValue,
    job_id: str,
    response: Response,
    after: str = Query(default="", max_length=64),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return queue_service.get_workspace_output(
            db, source=source, job_id=job_id, user_id=current_user.id, after=after
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{source}/{job_id}/{action}", response_model=QueueJobActionResponse)
async def act_queue_job(
    source: QueueSourceValue,
    job_id: str,
    action: QueueActionValue,
    command: QueueJobCommand,
    current_user: User = Depends(get_current_user),
):
    try:
        if action == "stop":
            payload = await run_db_txn(
                lambda db: queue_service.stop_queue_job(
                    db,
                    source=source,
                    job_id=job_id,
                    user_id=current_user.id,
                    expected_version=command.expected_version,
                )
            )
        else:
            payload = await run_db_txn(
                lambda db: queue_service.retry_queue_job(
                    db,
                    source=source,
                    job_id=job_id,
                    user_id=current_user.id,
                    expected_version=command.expected_version,
                )
            )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if action == "retry" and source == "provision" and payload.get("new_job_id"):
        # Database work runs in a worker thread; dispatch on the request's event loop.
        queue_service.start_provision_job(str(payload["new_job_id"]), str(payload["provision_job_type"]))
    if action == "retry" and source == "bootstrap" and payload.get("queue_key"):
        from app.domains.ai.services.jobs.registry import runtime as ai_job_runtime

        ai_job_runtime.schedule_queue(str(payload["queue_key"]))
    return QueueJobActionResponse(
        contract_version=2,
        command_id=command.command_id,
        outcome=payload.get("outcome", "accepted"),
        ok=True,
        action=action,
        source=source,
        job_id=str(payload.get("job_id") or job_id),
        message=str(payload.get("message") or ""),
        new_job_id=str(payload.get("new_job_id") or "") or None,
    )
