"""
Provision job orchestration service.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.agents.errors import AgentCancelledError
from app.core import git_progress
from app.core.distributed_lock import (
    LockAcquireTimeout,
    QueueWaitCancelled,
    lock_task_bootstrap,
    lock_workspace_repo,
    lock_workspace_repo_creation,
    queue_provision_jobs,
    queue_workspace_task_creation,
)
from app.core.logging import audit_log, bind_log_context, get_logger
from app.database import SessionLocal
from app.domains.ai.services.jobs import domain_jobs
from app.domains.ai.services.jobs.constants import ACTIVE_STATUSES
from app.domains.ai.services.jobs.fencing import AgentAttemptFencedError
from app.domains.auth.models.user import User, Workspace
from app.domains.local_resource.client import ResourceError
from app.domains.skill.services.packages import github as skill_packages_github
from app.domains.task.services import git_worktree_service
from app.domains.task.services.provisioning import resources as task_provisioning_resources
from app.domains.task.services.provisioning.offload import run_provision_io
from app.domains.task.services.provisioning.resources import ProvisionJobCancelled
from app.domains.workflow.models.provision_job import (
    ProvisionJobStatus,
    ProvisionJobType,
    SddProvisionJob,
)
from app.domains.workflow.schemas.provision_failure import WorkspaceProvisionFailure
from app.domains.workspace.services import workspace_service

from . import workspace_failure
from .workspace_files import WorkspaceFiles

logger = get_logger(__name__, category="application")
task_logger = get_logger(__name__, category="task_execution")


def _enum_value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)


def _utcnow() -> datetime:
    return datetime.utcnow()


def get_job(db: Session, job_id: str) -> SddProvisionJob | None:
    return db.query(SddProvisionJob).filter(SddProvisionJob.id == str(job_id or "").strip()).first()


def serialize_job(job: SddProvisionJob) -> dict[str, Any]:
    issue = (
        workspace_failure.from_job(job.result_json, job.error_message, stage=job.stage)
        if job.job_type == ProvisionJobType.CREATE_WORKSPACE and _enum_value(job.status) == "FAILED"
        else None
    )
    return {
        "version": int(job.execution.version or 1),
        "attempt_count": int(job.execution.attempt_count or 0),
        "completion": job.execution.completion_json,
        "job_id": job.id,
        "job_type": _enum_value(job.job_type),
        "status": _enum_value(job.status),
        "progress": int(job.progress or 0),
        "stage": str(job.stage or ""),
        "message": job.message,
        "error_message": workspace_failure.message_for_job(issue) if issue else job.error_message,
        "failure": issue.model_dump(exclude_none=True) if issue else None,
        "cancel_requested": bool(getattr(job, "cancel_requested", False)),
        "result_json": dict(job.result_json or {}) if isinstance(job.result_json, dict) else job.result_json,
        "context_json": dict(job.context_json or {}) if isinstance(job.context_json, dict) else job.context_json,
        "workspace_id": job.workspace_id,
        "task_id": job.task_id,
        "creator_id": job.creator_id,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


def serialize_accepted(job: SddProvisionJob) -> dict[str, Any]:
    payload = serialize_job(job)
    return {
        "job_id": payload["job_id"],
        "job_type": payload["job_type"],
        "status": payload["status"],
        "progress": payload["progress"],
        "stage": payload["stage"],
        "message": payload["message"],
        "workspace_id": payload["workspace_id"],
        "task_id": payload["task_id"],
        "created_at": payload["created_at"],
    }


def create_job(
    db: Session,
    *,
    job_type: ProvisionJobType,
    creator_id: str,
    workspace_id: str | None = None,
    task_id: str | None = None,
    context_json: dict[str, Any] | None = None,
    stage: str = "QUEUED",
    message: str | None = None,
    job_id: str | None = None,
) -> SddProvisionJob:
    job = SddProvisionJob(
        job_type=job_type,
        context_json=context_json or {},
        creator_id=str(creator_id or "").strip(),
        workspace_id=(str(workspace_id).strip() if workspace_id else None),
        task_id=(str(task_id).strip() if task_id else None),
    )
    if job_id is not None:
        job.id = job_id
    from app.domains.auth.models.user import generate_uuid

    job.id = job.id or generate_uuid()
    job.execution = domain_jobs.enqueue(
        db,
        job_id=job.id,
        kind="PROVISION",
        creator_id=job.creator_id,
        workspace_id=job.workspace_id,
        resource_id=job.id,
        inputs={"job_type": _enum_value(job_type)},
        task_id=job.task_id,
        message=message,
        stage=stage,
        retry_of_job_id=(context_json or {}).get("retry_of_job_id"),
        command_key=f"rerun:{context_json['retry_of_job_id']}" if (context_json or {}).get("retry_of_job_id") else None,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def schedule_job(job_id: str) -> None:
    domain_jobs.schedule("PROVISION", job_id)


def resume_resource_job(db: Session, job: SddProvisionJob) -> None:
    """Resume through a new execution; retain the original terminal history."""
    successor = retry_job(db, source_job=job, creator_id=job.creator_id)
    schedule_job(successor.id)


def retry_job(
    db: Session,
    *,
    source_job: SddProvisionJob,
    creator_id: str,
    message: str | None = None,
) -> SddProvisionJob:
    from app.domains.ai.models.ai_job import AiJobStatus, SddAiJob

    receipt = db.query(SddAiJob).filter_by(id=source_job.id).populate_existing().with_for_update().one()
    previous = db.query(SddAiJob).filter_by(command_key=f"rerun:{source_job.id}").with_for_update().first()
    if previous:
        return get_job(db, previous.id)
    if receipt.status not in {AiJobStatus.FAILED, AiJobStatus.CANCELLED}:
        raise ValueError("Only ended unsuccessful jobs can be rerun")
    # Serialize retries of the same failed job. The task and successor receipt
    # commit together so a failed retry never leaves an unqueued pending task.
    source_job = (
        db.query(SddProvisionJob)
        .filter(SddProvisionJob.id == source_job.id)
        .populate_existing()
        .with_for_update()
        .one()
    )
    context_json = dict(source_job.context_json or {}) if isinstance(source_job.context_json, dict) else {}
    previous_id = context_json.pop("retry_job_id", None)
    previous = get_job(db, previous_id) if previous_id else None
    if previous:
        return previous
    task_id = source_job.task_id
    if source_job.job_type == ProvisionJobType.CREATE_WORKSPACE:
        context_json.setdefault("workspace_creation_key", source_job.id)
        issue = workspace_failure.from_job(receipt.result_json, receipt.error_message, stage=receipt.stage)
        if _enum_value(receipt.status) == "CANCELLED":
            context_json.pop("workspace_operation_key", None)
        elif issue and issue.code in workspace_failure.UNCONFIRMED:
            context_json.setdefault("workspace_operation_key", source_job.id)
        elif issue and issue.operation_id:
            context_json.pop("workspace_operation_key", None)
    if source_job.job_type == ProvisionJobType.CREATE_TASK:
        from app.domains.auth.models.user import WorkspacePermission
        from app.domains.task.models.task import SddTask
        from app.domains.task.schemas.task import TaskCreate
        from app.domains.task.services.provisioning.creation import create_task_from_request

        task = db.get(SddTask, task_id) if task_id else None
        if not task:
            request = context_json.get("task_create_request")
            if not isinstance(request, dict):
                raise ValueError("此历史任务已清理且未保存创建参数，请重新创建任务；无法直接重试")
            if not workspace_service.user_has_permission(
                db, source_job.workspace_id, creator_id, WorkspacePermission.CREATE_TASK
            ):
                raise PermissionError("No permission to create tasks")
            user = db.get(User, creator_id)
            if not user:
                raise ValueError("User not found")
            task = create_task_from_request(
                db, user, source_job.workspace_id, TaskCreate.model_validate(request), commit=False
            )
        task_id = task.id
        context_json.update(task_id=task.id, task_name=task.name)
    from app.domains.auth.models.user import generate_uuid

    retry_id = generate_uuid()
    source_job.context_json = {**(source_job.context_json or {}), "retry_job_id": retry_id}
    context_json["retry_of_job_id"] = source_job.id
    return create_job(
        db,
        job_type=source_job.job_type,
        creator_id=str(creator_id or "").strip(),
        workspace_id=source_job.workspace_id,
        task_id=task_id,
        context_json=context_json,
        stage="QUEUED",
        message=message or "Provision retry queued",
        job_id=retry_id,
    )


def _set_job_state(
    db: Session,
    job: SddProvisionJob,
    *,
    status: ProvisionJobStatus | None = None,
    progress: int | None = None,
    stage: str | None = None,
    message: str | None = None,
    error_message: str | None = None,
    result_json: dict[str, Any] | None = None,
    workspace_id: str | None = None,
    task_id: str | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> SddProvisionJob:
    db.info["domain_allow_cancel"] = status == ProvisionJobStatus.FAILED or stage in {"CANCELLING", "CANCELLED"}
    execution = domain_jobs.report(
        db,
        job.id,
        status=status,
        progress=progress,
        stage=stage,
        message=message,
        error_message=error_message,
        result=result_json,
        artifacts=[{"kind": "task" if task_id else "workspace", "id": task_id or workspace_id}]
        if status == ProvisionJobStatus.SUCCESS and (task_id or workspace_id)
        else [],
    )
    if workspace_id is not None:
        job.workspace_id = workspace_id
        execution.workspace_id = workspace_id
    if task_id is not None:
        job.task_id = task_id
        execution.task_id = task_id
    db.commit()
    db.refresh(job)
    return job


def mark_running(job_id: str, *, stage: str, progress: int, message: str | None = None) -> None:
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id)
        if not job:
            return
        _set_job_state(
            db,
            job,
            status=ProvisionJobStatus.RUNNING,
            stage=stage,
            progress=progress,
            message=message if message is not None else job.message,
            started_at=job.started_at or _utcnow(),
            error_message=None,
        )
    finally:
        db.close()


def mark_progress(job_id: str, *, stage: str, progress: int, message: str | None = None) -> None:
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id)
        if not job:
            return
        _set_job_state(
            db,
            job,
            stage=stage,
            progress=progress,
            message=message if message is not None else job.message,
        )
    finally:
        db.close()


def mark_success(
    job_id: str,
    *,
    stage: str,
    message: str | None,
    result_json: dict[str, Any] | None = None,
    workspace_id: str | None = None,
    task_id: str | None = None,
) -> None:
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id)
        if not job:
            return
        _set_job_state(
            db,
            job,
            status=ProvisionJobStatus.SUCCESS,
            stage=stage,
            progress=100,
            message=message,
            result_json=result_json or {},
            workspace_id=workspace_id if workspace_id is not None else job.workspace_id,
            task_id=task_id if task_id is not None else job.task_id,
            finished_at=_utcnow(),
        )
    finally:
        db.close()


def mark_failed(
    job_id: str,
    *,
    stage: str,
    message: str | None,
    error_message: str,
    result_json: dict[str, Any] | None = None,
    workspace_error: Exception | WorkspaceProvisionFailure | None = None,
) -> None:
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id)
        if not job:
            return
        if workspace_error is not None:
            # A workspace failure and a concurrent stop must arbitrate before
            # recording completion. A stop still needs filesystem compensation.
            domain_jobs.check_ownership(db, job_id=job_id)
            issue = (
                workspace_error
                if isinstance(workspace_error, WorkspaceProvisionFailure)
                else workspace_failure.describe(workspace_error, stage=job.stage)
            )
            error_message = workspace_failure.message_for_job(issue)
            result_json = {**(result_json or {}), "failure": issue.model_dump(exclude_none=True)}
        _set_job_state(
            db,
            job,
            status=ProvisionJobStatus.FAILED,
            stage=stage,
            progress=max(int(job.progress or 0), 1),
            message=message,
            error_message=str(error_message or "Provisioning failed"),
            result_json=result_json,
            finished_at=_utcnow(),
        )
    finally:
        db.close()


def request_cancel(db: Session, job: SddProvisionJob, *, message: str | None = None) -> bool:
    """标记任务创建 job 为“请求取消”。

    返回 True 表示标记成功（后台工作流会在下一个检查点终止并回滚）；
    返回 False 表示 job 已终态（SUCCESS/FAILED），无可取消内容。
    """
    if not domain_jobs.request_cancel(db, job.id):
        return False
    job.execution.stage = "CANCELLING"
    if message:
        job.execution.message = message
    db.commit()
    db.refresh(job)
    return True


def is_cancel_requested(job_id: str) -> bool:
    """读取取消标记（供工作流检查点调用，短会话避免长事务）。"""
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id)
        if not job or not job.cancel_requested:
            return False
        return job.status in ACTIVE_STATUSES
    finally:
        db.close()


def get_latest_active_job_for_task(db: Session, task_id: str) -> SddProvisionJob | None:
    """按任务查找最新一个未终态的任务创建 job。"""
    return (
        db.query(SddProvisionJob)
        .filter(
            SddProvisionJob.task_id == str(task_id or "").strip(),
            SddProvisionJob.job_type == ProvisionJobType.CREATE_TASK,
            SddProvisionJob.status.in_(list(ACTIVE_STATUSES)),
        )
        .order_by(SddProvisionJob.created_at.desc())
        .first()
    )


def list_active_jobs_for_creator(db: Session, creator_id: str) -> list[SddProvisionJob]:
    """列出创建人名下所有未终态的任务创建 job（用于前端浮窗状态恢复）。"""
    from sqlalchemy import select

    from app.domains.auth.models.user import WorkspaceMember

    return (
        db.query(SddProvisionJob)
        .filter(
            SddProvisionJob.creator_id == str(creator_id or "").strip(),
            SddProvisionJob.workspace_id.in_(
                select(WorkspaceMember.workspace_id).where(WorkspaceMember.user_id == creator_id)
            ),
            SddProvisionJob.job_type == ProvisionJobType.CREATE_TASK,
            SddProvisionJob.status.in_(list(ACTIVE_STATUSES)),
        )
        .order_by(SddProvisionJob.created_at.asc())
        .all()
    )


def serialize_active_job(db: Session, job: SddProvisionJob) -> dict[str, Any]:
    """序列化浮窗所需的 job 摘要（附带任务名，供跨工作区展示）。"""
    from app.domains.task.models.task import SddTask

    payload = serialize_job(job)
    task_name = ""
    task_id = str(payload.get("task_id") or "").strip()
    if task_id:
        task = db.query(SddTask).filter(SddTask.id == task_id).first()
        if task:
            task_name = str(task.name or "")
    if not task_name:
        context = payload.get("context_json")
        if isinstance(context, dict):
            task_name = str(context.get("task_name") or "")
    payload["task_name"] = task_name
    return payload


def _get_job_payload(job_id: str) -> dict[str, Any] | None:
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id)
        if not job:
            return None
        return serialize_job(job)
    finally:
        db.close()


def _create_workspace_sync(*, job_id: str, creator_id: str, context: dict[str, Any]) -> dict[str, Any]:
    db = domain_jobs.business_session(SessionLocal)
    try:
        user = db.query(User).filter(User.id == str(creator_id or "").strip()).first()
        if not user:
            raise ValueError("Workspace creator not found")

        job = get_job(db, job_id)
        workspace = db.get(Workspace, job.workspace_id) if job and job.workspace_id else None
        if workspace and workspace.owner_id != creator_id:
            raise ValueError("Workspace creator does not match provision job")
        workspace = workspace or workspace_service.create_workspace(
            db,
            user,
            str(context.get("name") or "").strip(),
            context.get("description"),
            project_path=context.get("project_path"),
            git_repo_url=context.get("git_repo_url"),
            project_id=context.get("project_id"),
            product_ids=context.get("product_ids") if isinstance(context.get("product_ids"), list) else None,
            repositories=context.get("repositories") if isinstance(context.get("repositories"), list) else None,
            project_name=context.get("project_name"),
            product_name=context.get("product_name"),
            provision_job_id=job_id,
            workspace_creation_key=context.get("workspace_creation_key"),
        )
        repositories = []
        for row in workspace.repositories:
            item = workspace_service.serialize_workspace_repository(row)
            # result_json is stored in a JSON column: convert datetime values.
            item["created_at"] = _json_safe_value(item.get("created_at"))
            repositories.append(item)
        return {
            "workspace_id": workspace.id,
            "workspace_name": workspace.name,
            "project_path": workspace.project_path,
            "project_id": workspace.project_id,
            "repositories": repositories,
        }
    finally:
        db.close()


def _json_safe_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def complete_workspace_in_txn(db, job_id, workspace, repository_result=None):
    repositories = [
        {key: _json_safe_value(value) for key, value in workspace_service.serialize_workspace_repository(row).items()}
        for row in workspace.repositories
    ]
    result = {
        "workspace_id": workspace.id,
        "workspace_name": workspace.name,
        "project_path": workspace.project_path,
        "project_id": workspace.project_id,
        "repositories": repositories,
    }
    if repository_result is not None:
        result["repository_materialization"] = repository_result
    domain_jobs.report(
        db,
        job_id,
        status="SUCCESS",
        progress=100,
        message="Workspace is ready",
        result=result,
        artifacts=[{"kind": "workspace", "id": workspace.id}],
    )


def workspace_operation(context: dict) -> str:
    return "workspace.prepare_batch" if context.get("project_id") or context.get("repositories") else "workspace.create"


def workspace_output_key(job_id: str) -> str:
    return f"job:{job_id}"


def _materialize_hosted_workspace(db, workspace, rows, job_id) -> dict[str, Any]:
    from app.domains.workspace.models.workspace_repository import WorkspaceRepositoryState
    from app.workspace_host import client as workspace_host

    issue = None
    job = get_job(db, job_id) if job_id else None
    job_context = (job.context_json or {}) if job else {}
    operation_key = job_context.get("workspace_operation_key") or job_id or workspace.id
    if not rows and workspace_operation(job_context) == "workspace.create":
        workspace_host.call(
            "workspace.create",
            profile=workspace.workspace_host,
            operation_key=operation_key,
            workspace_path=workspace.project_path,
            workspace_id=workspace.id,
            url=workspace.git_repo_url,
        )
        if job_id:
            complete_workspace_in_txn(db, job_id, workspace)
        db.commit()
        return {"repositories": []}
    try:
        entries = workspace_host.call(
            "workspace.prepare_batch",
            profile=workspace.workspace_host,
            operation_key=operation_key,
            workspace_path=workspace.project_path,
            workspace_id=workspace.id,
            repositories=[
                {
                    "url": row.repo_url,
                    "relative": row.repo_slug,
                    "ref": row.branch_name,
                    "ref_type": row.ref_type or "BRANCH",
                }
                for row in rows
            ],
        )
    except (AgentAttemptFencedError, AgentCancelledError, git_progress.GitProgressCancelled):
        raise
    except Exception as exc:
        entries = []
        subject = next((row for row in rows if row.repo_slug == getattr(exc, "repository", None)), None)
        if subject is None and len(rows) == 1:
            subject = rows[0]
        issue = workspace_failure.describe(
            exc,
            stage="MATERIALIZE_REPOS",
            repository=subject.repo_name if subject else None,
            branch=subject.branch_name if subject else None,
        )
    by_relative = {entry["relative"]: entry for entry in entries}
    if issue is None and (len(entries) != len(rows) or by_relative.keys() != {row.repo_slug for row in rows}):
        issue = workspace_failure.describe(
            git_worktree_service.GitWorktreeError("仓库准备结果不完整。", code="WORKSPACE_RESULT_INCOMPLETE"),
            stage="MATERIALIZE_REPOS",
        )
    error = workspace_failure.message_for_job(issue) if issue else None
    results = {"repositories": []}
    if issue:
        results["failure"] = issue.model_dump(exclude_none=True)
    for row in rows:
        row.base_commit_sha = None if error else by_relative[row.repo_slug]["sha"]
        row.state = WorkspaceRepositoryState.FAILED if error else WorkspaceRepositoryState.READY
        row.error_message = error
        results["repositories"].append(
            {
                "repository_id": row.repository_id,
                "repo_name": row.repo_name,
                "state": row.state.value,
                "base_commit_sha": row.base_commit_sha,
                "base_dir": row.base_dir,
                "error": error,
            }
        )
    if job_id and not error:
        complete_workspace_in_txn(db, job_id, workspace, results)
    db.commit()
    return results


def _materialize_workspace_repos_sync(*, workspace_id: str, job_id: str = "") -> dict[str, Any]:
    from app.domains.workspace.models.workspace_repository import (
        SddWorkspaceRepository,
        WorkspaceRepositoryState,
    )

    db = domain_jobs.business_session(SessionLocal)
    try:
        workspace = db.query(Workspace).filter(Workspace.id == workspace_id).first()
        if not workspace:
            raise ValueError("Workspace is missing")
        rows = (
            db.query(SddWorkspaceRepository)
            .filter(SddWorkspaceRepository.workspace_id == workspace_id)
            .order_by(SddWorkspaceRepository.created_at.asc())
            .all()
        )
        if workspace.workspace_host:
            return _materialize_hosted_workspace(db, workspace, rows, job_id)
        activity = git_progress.current()
        files = WorkspaceFiles(workspace.project_path, workspace.id) if workspace.project_path else None
        results: dict[str, Any] = {"repositories": []}
        if not rows:
            if files:
                url = workspace.git_repo_url
                if activity and url:
                    activity.repository(1, 1, workspace.name, url)
                files.prepare_unbound(url)
            if job_id:
                complete_workspace_in_txn(db, job_id, workspace)
            db.commit()
            _finish_workspace_files(files)
            return results

        if not files:
            raise ValueError("Workspace project path is missing")
        files.prepare_root()
        for index, row in enumerate(rows):
            if activity:
                activity.repository(index + 1, len(rows), row.repo_name, row.repo_url, row.branch_name)
            try:
                head = files.prepare_repository(row)
                row.state = WorkspaceRepositoryState.READY
                row.base_commit_sha = head
                row.error_message = None
                results["repositories"].append(
                    {
                        "repository_id": row.repository_id,
                        "repo_name": row.repo_name,
                        "state": "READY",
                        "base_commit_sha": head,
                        "base_dir": row.base_dir,
                    }
                )
            except (AgentAttemptFencedError, AgentCancelledError, git_progress.GitProgressCancelled):
                raise
            except Exception as exc:
                issue = workspace_failure.describe(
                    exc,
                    stage="MATERIALIZE_REPOS",
                    repository=row.repo_name,
                    branch=row.branch_name,
                )
                row.state = WorkspaceRepositoryState.FAILED
                row.base_commit_sha = None
                row.error_message = workspace_failure.message_for_job(issue)
                results["repositories"].append(
                    {
                        "repository_id": row.repository_id,
                        "repo_name": row.repo_name,
                        "state": "FAILED",
                        "error": row.error_message,
                    }
                )
                results.setdefault("failure", issue.model_dump(exclude_none=True))
            # Persist each outcome so a later timeout does not hide earlier work.
            if job_id and index == len(rows) - 1 and all(item["state"] == "READY" for item in results["repositories"]):
                complete_workspace_in_txn(db, job_id, workspace, results)
            db.commit()
        if not results.get("failure"):
            _finish_workspace_files(files)
        return results
    finally:
        db.close()


def _finish_workspace_files(files: WorkspaceFiles | None) -> None:
    if files:
        try:
            files.finish()
        except OSError as exc:
            logger.warning("Unable to remove workspace provision journal: {}", type(exc).__name__)


def _cancel_workspace_sync(job_id: str) -> None:
    from app.workspace_host import client as workspace_host

    with domain_jobs.business_session(SessionLocal, allow_cancel=True) as db:
        job = get_job(db, job_id)
        if not job or job.execution.completion_json:
            return
        if not job.cancel_requested:
            raise git_worktree_service.GitWorktreeError("执行节点报告工作区准备已取消。")
        workspace = db.get(Workspace, job.workspace_id) if job.workspace_id else None
        if workspace and workspace.owner_id == job.creator_id and workspace.project_path:
            profile = workspace.workspace_host
            if profile:
                context = job.context_json or {}
                workspace_host.stop_preparation(
                    profile=profile,
                    operation=workspace_operation(context),
                    operation_key=context.get("workspace_operation_key") or job.id,
                    output_key=workspace_output_key(job.id),
                )
                workspace_host.call(
                    "workspace.rollback_creation",
                    profile=profile,
                    operation_key=job.id,
                    workspace_path=workspace.project_path,
                    workspace_id=workspace.id,
                )
            else:
                WorkspaceFiles(workspace.project_path, workspace.id).rollback()
        if workspace and workspace.owner_id == job.creator_id:
            job.workspace_id = None
            job.execution.workspace_id = None
            db.delete(workspace)
        domain_jobs.report(
            db, job_id, status="CANCELLED", stage="CANCELLED", message="Workspace creation cancelled by user"
        )
        db.commit()


def _prepare_task_sync(*, workspace_id: str, task_id: str, job_id: str = "") -> dict[str, Any]:
    db = domain_jobs.business_session(SessionLocal)
    try:
        cancel_check = (lambda: is_cancel_requested(job_id)) if job_id else None

        def submit(task):
            domain_jobs.report(
                db,
                job_id,
                status="SUCCESS",
                progress=100,
                message="Task is ready",
                result={"workspace_id": task.workspace_id, "task_id": task.id, "task_name": task.name},
                artifacts=[{"kind": "task", "id": task.id}],
            )

        task = task_provisioning_resources.prepare_task_resources_for_provision(
            db,
            workspace_id=workspace_id,
            task_id=task_id,
            cancel_check=cancel_check,
            before_ready_commit=submit if job_id else None,
            snapshot_progress=(
                lambda: mark_progress(
                    job_id,
                    stage="INITIALIZING_SNAPSHOT",
                    progress=80,
                    message="建立初始工作区快照",
                )
            )
            if job_id
            else None,
        )
        return {
            "workspace_id": task.workspace_id,
            "task_id": task.id,
            "task_name": task.name,
        }
    finally:
        db.close()


def _register_task_sync(*, workspace_id: str, task_id: str, job_id: str) -> None:
    from app.domains.task.services.provisioning.worktrees import register_worktrees

    _ensure_not_cancelled(job_id)
    with domain_jobs.business_session(SessionLocal) as db:
        register_worktrees(db, workspace_id=workspace_id, task_id=task_id)


def _task_is_local(task_id: str) -> bool:
    from app.domains.local_resource.service import is_local
    from app.domains.task.models.task import SddTask

    with domain_jobs.business_session(SessionLocal) as db:
        task = db.get(SddTask, task_id)
        return bool(task and is_local(task))


def _import_skill_sync(*, creator_id: str, context: dict[str, Any], job_id: str = "") -> dict[str, Any]:
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id) if job_id else None
        if job and (job.result_json or {}).get("skill_id"):
            return dict(job.result_json)

        def checkpoint(skill):
            if job:
                domain_jobs.report(
                    db,
                    job.id,
                    status="SUCCESS",
                    result=_imported_skill_result(skill),
                    progress=100,
                    stage="COMPLETED",
                    message="Skill import completed",
                    artifacts=[{"kind": "skill", "id": skill.id, "version": skill.source_commit_sha}],
                )

        user = db.query(User).filter(User.id == str(creator_id or "").strip()).first()
        if not user:
            raise ValueError("Skill import user not found")

        skill = skill_packages_github.import_skill_from_github(
            db,
            user,
            context_workspace_id=str(context.get("context_workspace_id") or "").strip(),
            repo_url=str(context.get("repo_url") or "").strip(),
            skill_name=str(context.get("skill_name") or "").strip(),
            description=context.get("description"),
            dimension_value=str(context.get("dimension") or "WORKSPACE").strip() or "WORKSPACE",
            workspace_id=context.get("workspace_id"),
            follow_official_source=bool(context.get("follow_official_source")),
            before_commit=checkpoint,
        )
        return _imported_skill_result(skill)
    finally:
        db.close()


def _imported_skill_result(skill) -> dict[str, Any]:
    return {
        "skill_id": skill.id,
        "skill_name": skill.name,
        "dimension": _enum_value(skill.dimension),
        "workspace_id": skill.workspace_id,
        "source_repo_url": skill.source_repo_url,
        "source_subdir": skill.source_subdir,
        "source_commit_sha": skill.source_commit_sha,
    }


def _rollback_provision_task_sync(*, workspace_id: str, task_id: str) -> None:
    db = domain_jobs.business_session(SessionLocal, allow_cancel=True)
    try:
        task_provisioning_resources.rollback_provision_task(db, workspace_id=workspace_id, task_id=task_id)
    except Exception as exc:
        task_logger.exception(
            "Task provision rollback failed: workspace_id={}, task_id={}, error={}",
            workspace_id,
            task_id,
            str(exc),
        )
    finally:
        db.close()


async def _rollback_task_resources(*, workspace_id: str, task_id: str, job_id: str = "") -> None:
    if job_id:
        with SessionLocal() as db:
            job = get_job(db, job_id)
            if job and (job.execution.completion_json or {}).get("outcome") == "SUCCESS":
                # A late cancellation cannot compensate an accepted result.
                return
    """任务创建失败/被取消后的终局回滚：清理磁盘资源并删除任务记录。

    失败/取消发生时仓库锁已被释放，重新获取后才注销 worktree。
    本地任务的注册/删除互斥由桌面资源服务负责。
    """
    with domain_jobs.business_session(SessionLocal, allow_cancel=True) as ownership_db:
        domain_jobs.check_ownership(ownership_db, allow_cancel=True)
    use_repo_lock = _workspace_uses_git(workspace_id) and not _task_is_local(task_id)
    if not use_repo_lock:
        await run_provision_io(_rollback_provision_task_sync, workspace_id=workspace_id, task_id=task_id)
        return
    while True:
        try:
            async with lock_workspace_repo(workspace_id):
                await run_provision_io(_rollback_provision_task_sync, workspace_id=workspace_id, task_id=task_id)
            return
        except LockAcquireTimeout:
            # Another task may now be fetching under the registration lock.
            # Keep ownership of this task and wait; the normal 5s lock timeout
            # must neither abandon cleanup nor trigger an unlocked removal.
            if job_id:
                mark_progress(
                    job_id,
                    stage="CANCELLING",
                    progress=95,
                    message="等待仓库操作结束后清理未完成的任务",
                )


def _workspace_uses_git(workspace_id: str) -> bool:
    from app.domains.workspace.models.workspace_repository import SddWorkspaceRepository

    db = domain_jobs.business_session(SessionLocal)
    try:
        workspace = db.query(Workspace).filter(Workspace.id == str(workspace_id or "").strip()).first()
        if not workspace:
            return False
        if git_worktree_service.should_use_git_worktree(workspace.project_path, workspace.git_repo_url):
            return True
        repo_count = (
            db.query(SddWorkspaceRepository).filter(SddWorkspaceRepository.workspace_id == workspace.id).count()
        )
        return repo_count > 0
    finally:
        db.close()


_WORKSPACE_CANCELLED = (AgentCancelledError, git_progress.GitProgressCancelled, QueueWaitCancelled)


def _check_workspace_stop(job_id: str) -> bool:
    with SessionLocal() as db:
        try:
            domain_jobs.check_ownership(db, job_id=job_id)
        except AgentCancelledError:
            return True
    return False


@asynccontextmanager
async def _workspace_creation_lock(context: dict):
    project_path = str(context.get("project_path") or "").strip()
    git_repo_url = str(context.get("git_repo_url") or "").strip()
    project_id = str(context.get("project_id") or "").strip()
    if project_path or git_repo_url or workspace_operation(context) == "workspace.prepare_batch":
        async with lock_workspace_repo_creation(
            project_path=project_path, git_repo_url=git_repo_url or (f"project:{project_id}" if project_id else "")
        ):
            yield
    else:
        yield


async def run_create_workspace_job(job_id: str) -> None:
    payload = _get_job_payload(job_id)
    if not payload:
        return
    context = payload.get("context_json") or {}
    creator_id = str(payload.get("creator_id") or "")
    multi_repo = workspace_operation(context) == "workspace.prepare_batch"
    result: dict[str, Any] | None = None
    reported_progress = None

    def repository_progress(index: int, total: int, name: str, ref: str):
        nonlocal reported_progress
        progress = 40 + int(50 * (index - 1) / total)
        if reported_progress is None or progress >= reported_progress + 5:
            detail = f"Preparing repository {index}/{total}: {name}" + (f" ({ref})" if ref else "")
            mark_progress(
                job_id,
                stage="MATERIALIZE_REPOS" if multi_repo else "CLONING_REPOSITORY",
                progress=progress,
                message=detail,
            )
            reported_progress = progress

    activity = git_progress.GitProgress(
        workspace_output_key(job_id), lambda: _check_workspace_stop(job_id), on_repository=repository_progress
    )

    with bind_log_context(job_id=job_id, user_id=creator_id):
        try:
            try:
                mark_progress(
                    job_id, stage="WAITING_EXECUTION_QUEUE", progress=5, message="Waiting for provision execution slot"
                )
                async with queue_provision_jobs(
                    queue_tag="create_workspace", cancel_check=lambda: is_cancel_requested(job_id)
                ):
                    mark_running(job_id, stage="VALIDATING_INPUT", progress=10, message="Validating workspace request")
                    mark_progress(job_id, stage="WAITING_REPO_LOCK", progress=15, message="Waiting for repository lock")
                    async with _workspace_creation_lock(context):
                        try:
                            mark_progress(job_id, stage="CREATING_WORKSPACE", progress=25, message="Creating workspace")
                            result = await run_provision_io(
                                _create_workspace_sync, job_id=job_id, creator_id=creator_id, context=context
                            )
                            workspace_id = str(result["workspace_id"])
                            mark_progress(
                                job_id,
                                stage="MATERIALIZE_REPOS" if multi_repo else "CLONING_REPOSITORY",
                                progress=40,
                                message="Preparing workspace repositories",
                            )
                            with git_progress.observe(activity):
                                materialization = await run_provision_io(
                                    _materialize_workspace_repos_sync, workspace_id=workspace_id, job_id=job_id
                                )
                            _apply_repository_outcomes(result, materialization)
                            mark_success(
                                job_id,
                                stage="COMPLETED",
                                message="Workspace is ready",
                                result_json=result,
                                workspace_id=workspace_id,
                            )
                        except _WORKSPACE_CANCELLED:
                            await run_provision_io(_cancel_workspace_sync, job_id=job_id)
                            return
                audit_log(
                    action="create_workspace",
                    outcome="success",
                    resource_type="workspace",
                    resource_id=workspace_id,
                    user_id=creator_id,
                    job_id=job_id,
                )
            except (*_WORKSPACE_CANCELLED, AgentAttemptFencedError):
                raise
            except Exception as exc:
                if isinstance(exc, LockAcquireTimeout):
                    reason = (
                        "WORKSPACE_QUEUE_TIMEOUT"
                        if exc.resource_type == "provision_queue"
                        else "WORKSPACE_REPO_LOCK_TIMEOUT"
                    )
                    cause = git_worktree_service.GitWorktreeError(str(exc), status_code=503, code=reason)
                else:
                    materialization = (result or {}).get("repository_materialization") or {}
                    failure = materialization.get("failure")
                    cause = WorkspaceProvisionFailure.model_validate(failure) if failure else exc
                    logger.exception("Workspace provision job failed: job_id={}, error={}", job_id, str(exc))
                mark_failed(
                    job_id,
                    stage="FAILED",
                    message="Workspace provisioning failed",
                    error_message=str(exc),
                    result_json=result,
                    workspace_error=cause,
                )
                audit_log(
                    action="create_workspace",
                    outcome="failed",
                    resource_type="workspace",
                    user_id=creator_id,
                    job_id=job_id,
                    reason=str(exc),
                )
        except _WORKSPACE_CANCELLED:
            async with _workspace_creation_lock(context):
                await run_provision_io(_cancel_workspace_sync, job_id=job_id)


def _apply_repository_outcomes(result: dict, materialization: dict) -> None:
    result["repository_materialization"] = materialization
    outcomes = materialization.get("repositories") or []
    by_repo = {row["repository_id"]: row for row in outcomes}
    repositories = result.get("repositories") or []
    for repository in repositories:
        outcome = by_repo.get(repository["repository_id"], {})
        repository.update(
            state=outcome.get("state", "FAILED"),
            base_commit_sha=outcome.get("base_commit_sha"),
            error_message=outcome.get("error"),
        )
    if len(outcomes) != len(repositories) or any(row.get("state") != "READY" for row in outcomes):
        raise ValueError("Workspace repository preparation failed")


def _ensure_not_cancelled(job_id: str) -> None:
    """取消检查点：命中取消标记时终止工作流（由调用方负责回滚）。"""
    if is_cancel_requested(job_id):
        raise ProvisionJobCancelled("Task creation cancelled by user")


def _mark_job_cancelled(job_id: str) -> None:
    db = domain_jobs.business_session(SessionLocal)
    try:
        job = get_job(db, job_id)
        if not job:
            return
        _set_job_state(
            db,
            job,
            status=ProvisionJobStatus.FAILED,
            stage="CANCELLED",
            progress=max(int(job.progress or 0), 1),
            message="Task creation cancelled by user",
            error_message="Cancelled by user",
            finished_at=_utcnow(),
        )
    finally:
        db.close()


async def run_create_task_job(job_id: str) -> None:
    payload = _get_job_payload(job_id)
    if not payload or not payload.get("task_id"):
        return
    # Separate from the agent task lock: other flows acquire workspace -> task.
    # A duplicate dispatcher must never compensate another dispatcher's files.
    try:
        async with lock_task_bootstrap(str(payload["task_id"])):
            current = _get_job_payload(job_id)
            if not current or current["status"] == "SUCCESS":
                return
            if current["status"] == "FAILED" and current["stage"] != "RESOURCE_UNAVAILABLE":
                return
            await _run_create_task_job(job_id)
    except LockAcquireTimeout:
        task_logger.warning("Task creation already owned or lock lost: job_id={}", job_id)


async def _run_create_task_job(job_id: str) -> None:
    payload = _get_job_payload(job_id)
    if not payload:
        return

    creator_id = str(payload.get("creator_id") or "").strip()
    workspace_id = str(payload.get("workspace_id") or "").strip()
    task_id = str(payload.get("task_id") or "").strip()
    use_repo_lock = _workspace_uses_git(workspace_id) and not _task_is_local(task_id)

    # 排队等待期间也要响应取消：否则 job 会卡在队列里直到等待超时，
    # 用户点击取消没有任何效果（旧实现的“无法取消任务”）。
    def cancel_check():
        return is_cancel_requested(job_id)

    with bind_log_context(job_id=job_id, workspace_id=workspace_id, task_id=task_id, user_id=creator_id):
        try:
            mark_progress(
                job_id,
                stage="WAITING_EXECUTION_QUEUE",
                progress=1,
                message="Waiting for provision execution slot",
            )
            async with queue_provision_jobs(queue_tag="create_task", cancel_check=cancel_check):
                _ensure_not_cancelled(job_id)
                mark_running(job_id, stage="PREPARING_TASK", progress=5, message="Task request accepted")
                if use_repo_lock:
                    mark_progress(
                        job_id, stage="WAITING_TASK_QUEUE", progress=10, message="Waiting in create task queue"
                    )
                    async with queue_workspace_task_creation(workspace_id, cancel_check=cancel_check):
                        _ensure_not_cancelled(job_id)
                        mark_progress(
                            job_id, stage="WAITING_REPO_LOCK", progress=20, message="Waiting for repository lock"
                        )
                        async with lock_workspace_repo(workspace_id):
                            _ensure_not_cancelled(job_id)
                            mark_progress(
                                job_id,
                                stage="PREPARING_WORKTREE",
                                progress=40,
                                message="刷新基线并登记固定提交的任务目录",
                            )
                            await run_provision_io(
                                _register_task_sync,
                                workspace_id=workspace_id,
                                task_id=task_id,
                                job_id=job_id,
                            )
                    _ensure_not_cancelled(job_id)
                    mark_progress(job_id, stage="PREPARING_WORKTREE", progress=55, message="检出任务文件")
                    result = await run_provision_io(
                        _prepare_task_sync, workspace_id=workspace_id, task_id=task_id, job_id=job_id
                    )
                else:
                    mark_progress(
                        job_id,
                        stage="PREPARING_LOCAL_WORKSPACE",
                        progress=35,
                        message="Preparing local workspace",
                    )
                    result = await run_provision_io(
                        _prepare_task_sync,
                        workspace_id=workspace_id,
                        task_id=task_id,
                        job_id=job_id,
                    )

            _ensure_not_cancelled(job_id)
            mark_success(
                job_id,
                stage="COMPLETED",
                message="Task is ready",
                result_json=result,
                workspace_id=workspace_id,
                task_id=task_id,
            )
            audit_log(
                action="create_task",
                outcome="success",
                resource_type="task",
                resource_id=task_id,
                user_id=creator_id,
                workspace_id=workspace_id,
                job_id=job_id,
            )
        except asyncio.CancelledError:
            # Worker completion precedes cleanup; a cancelled executor future
            # must never race removal against a still-running checkout.
            await _rollback_task_resources(workspace_id=workspace_id, task_id=task_id, job_id=job_id)
            _mark_job_cancelled(job_id)
            raise
        except (ProvisionJobCancelled, QueueWaitCancelled, AgentCancelledError):
            await _rollback_task_resources(workspace_id=workspace_id, task_id=task_id, job_id=job_id)
            _mark_job_cancelled(job_id)
            audit_log(
                action="create_task",
                outcome="cancelled",
                resource_type="task",
                resource_id=task_id,
                user_id=creator_id,
                workspace_id=workspace_id,
                job_id=job_id,
                reason="cancelled by user",
            )
        except LockAcquireTimeout as exc:
            if str(exc.resource_type or "").strip() == "provision_queue":
                err = "Provision queue is busy. Please retry later."
            else:
                err = "Workspace repository is busy. Please retry later."
            # Do not expose retry until the previous task's cleanup has finished.
            await _rollback_task_resources(workspace_id=workspace_id, task_id=task_id, job_id=job_id)
            mark_failed(
                job_id,
                stage="FAILED",
                message="Task provisioning failed",
                error_message=err,
            )
            # 失败不留任务：清理磁盘资源并删除任务记录（FAILED 仅允许用户标记）
            task_logger.warning(
                "Task provision lock timeout: job_id={}, workspace_id={}, task_id={}, lock_key={}",
                job_id,
                workspace_id,
                task_id,
                exc.lock_key,
            )
            audit_log(
                action="create_task",
                outcome="failed",
                resource_type="task",
                resource_id=task_id,
                user_id=creator_id,
                workspace_id=workspace_id,
                job_id=job_id,
                reason=err,
            )
        except ResourceError as exc:
            # A timed-out resource command may still be executing. Keep the binding
            # and operation ID so verification can reconcile the same worktree.
            mark_failed(
                job_id,
                stage="RESOURCE_UNAVAILABLE",
                message="本地资源暂不可用；在个人设置重新检测后恢复准备",
                error_message=str(exc),
            )
        except AgentAttemptFencedError:
            raise
        except Exception as exc:
            await _rollback_task_resources(workspace_id=workspace_id, task_id=task_id, job_id=job_id)
            mark_failed(
                job_id,
                stage="FAILED",
                message="Task provisioning failed",
                error_message=str(exc),
            )
            # 失败不留任务：清理磁盘资源并删除任务记录（FAILED 仅允许用户标记）
            task_logger.exception(
                "Task provision job failed: job_id={}, workspace_id={}, task_id={}, error={}",
                job_id,
                workspace_id,
                task_id,
                str(exc),
            )
            audit_log(
                action="create_task",
                outcome="failed",
                resource_type="task",
                resource_id=task_id,
                user_id=creator_id,
                workspace_id=workspace_id,
                job_id=job_id,
                reason=str(exc),
            )


async def run_import_skill_job(job_id: str) -> None:
    payload = _get_job_payload(job_id)
    if not payload:
        return

    context = payload.get("context_json") if isinstance(payload.get("context_json"), dict) else {}
    creator_id = str(payload.get("creator_id") or "").strip()
    workspace_id = str(payload.get("workspace_id") or "").strip()
    repo_url = str(context.get("repo_url") or "").strip()
    skill_name = str(context.get("skill_name") or "").strip()

    with bind_log_context(job_id=job_id, workspace_id=workspace_id or None, user_id=creator_id):
        try:
            mark_progress(
                job_id,
                stage="WAITING_EXECUTION_QUEUE",
                progress=1,
                message="Waiting for skill import execution slot",
            )
            async with queue_provision_jobs(queue_tag="import_skill"):
                mark_running(
                    job_id,
                    stage="VALIDATING_INPUT",
                    progress=5,
                    message="Validating GitHub skill import request",
                )
                mark_progress(
                    job_id,
                    stage="CLONING_REPOSITORY",
                    progress=20,
                    message=f"Importing {skill_name or 'skill'} from GitHub",
                )
                result = await run_provision_io(
                    _import_skill_sync,
                    job_id=job_id,
                    creator_id=creator_id,
                    context=context,
                )

            result_workspace_id = str(result.get("workspace_id") or "").strip()
            skill_id = str(result.get("skill_id") or "").strip()
            mark_success(
                job_id,
                stage="COMPLETED",
                message="Skill import completed",
                result_json=result,
                workspace_id=result_workspace_id or None,
            )
            audit_log(
                action="import_skill",
                outcome="success",
                resource_type="skill",
                resource_id=skill_id or None,
                user_id=creator_id,
                workspace_id=result_workspace_id or None,
                repo_url=repo_url,
                skill_name=result.get("skill_name") or skill_name,
                source="github",
                job_id=job_id,
            )
        except LockAcquireTimeout as exc:
            err = "Provision queue is busy. Please retry later."
            mark_failed(
                job_id,
                stage="FAILED",
                message="Skill import failed",
                error_message=err,
            )
            logger.warning(
                "Skill import provision lock timeout: job_id={}, resource_type={}, lock_key={}",
                job_id,
                exc.resource_type,
                exc.lock_key,
            )
            audit_log(
                action="import_skill",
                outcome="failed",
                resource_type="skill",
                user_id=creator_id,
                workspace_id=workspace_id or None,
                repo_url=repo_url,
                skill_name=skill_name,
                reason=err,
                source="github",
                job_id=job_id,
            )
        except AgentAttemptFencedError:
            raise
        except Exception as exc:
            logger.exception("Skill import provision job failed: job_id={}, error={}", job_id, str(exc))
            mark_failed(
                job_id,
                stage="FAILED",
                message="Skill import failed",
                error_message=str(exc),
            )
            audit_log(
                action="import_skill",
                outcome="failed",
                resource_type="skill",
                user_id=creator_id,
                workspace_id=workspace_id or None,
                repo_url=repo_url,
                skill_name=skill_name,
                reason=str(exc),
                source="github",
                job_id=job_id,
            )
