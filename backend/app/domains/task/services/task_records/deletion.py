"""Shared task cleanup for task deletion and workspace deletion."""

import asyncio
import errno
import os
import re
import shutil
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.distributed_lock import LockAcquireTimeout, lock_task
from app.core.logging import get_logger
from app.core.offload import run_db_txn, run_db_txn_with_bind, run_file_job
from app.domains.ai.models.ai_job import AiJobChannel, SddAiJob
from app.domains.ai.services.jobs.attempts import mark_task_chat_jobs_cancelled
from app.domains.ai.services.jobs.constants import FINAL_STATUSES
from app.domains.ai.services.jobs.registry import runtime
from app.domains.auth.models.user import Workspace
from app.domains.local_resource import service as local_resources
from app.domains.local_resource.client import ResourceClient
from app.domains.task.models.deletion import TaskDeletionCleanup
from app.domains.task.models.task import SddTask
from app.domains.task.services.task_cli_paths import _safe_rmtree, _task_state_root
from app.workspace_host import client as workspace_host

logger = get_logger(__name__, category="task_execution")


def enqueue(db: Session, task: SddTask) -> None:
    profile = None
    if local_resources.is_local(task):
        binding = local_resources.binding(db, task.id)
        profile = local_resources.runtime_profile(db, binding, require_access=False)
        profile = {key: profile[key] for key in ("id", "host_id", "resource_service_url", "encrypted_credentials")}
    elif host := workspace_host.task_profile(task):
        profile = {"workspace_host": host}
    db.add(
        TaskDeletionCleanup(
            task_id=task.id, workspace_id=task.workspace_id, resource_profile=profile, retry_at=datetime.utcnow()
        )
    )


def enqueue_workspace(db: Session, workspace) -> None:
    db.add(
        TaskDeletionCleanup(
            task_id=workspace.id,
            workspace_id=workspace.id,
            resource_profile={"workspace_host": workspace.workspace_host, "workspace_path": workspace.project_path},
            retry_at=datetime.utcnow(),
        )
    )


def ensure_execution_stopped(db: Session, task_id: str) -> None:
    if (
        db.query(SddAiJob.id)
        .filter(
            SddAiJob.task_id == task_id,
            SddAiJob.channel == AiJobChannel.TASK_CHAT,
            SddAiJob.status.notin_(FINAL_STATUSES),
        )
        .with_for_update()
        .first()
    ):
        raise ValueError("任务执行正在停止，请稍后重试删除")


async def stop_task_execution(db_bind, workspace_id: str, task_id: str) -> None:
    from app.engine.session.registry import list_task_engines

    cancelled_ids = await run_db_txn_with_bind(
        db_bind,
        lambda db: mark_task_chat_jobs_cancelled(
            db, workspace_id=workspace_id, task_id=task_id, message="Task deletion requested"
        ),
    )
    for engine in list_task_engines(task_id):
        await engine.stop()

    # A worker on another process can still own an attempt. Keep the task and
    # its binding available for cancellation to converge before deleting them.
    await run_db_txn_with_bind(db_bind, lambda db: ensure_execution_stopped(db, task_id))
    for job_id in cancelled_ids:
        runtime.clear_cancel(job_id)


def _rmdir_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def _remove_owned_directory(path: Path) -> None:
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Cleanup path resolves outside its expected location: {path}")

    def remove_readonly_file(remove, filename, exc_info):
        error = exc_info[1]
        if os.name != "nt" or not isinstance(error, PermissionError) or remove != os.unlink:
            raise error
        info = os.stat(filename, follow_symlinks=False)
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise error
        os.chmod(filename, info.st_mode | stat.S_IWRITE)
        os.unlink(filename)

    try:
        shutil.rmtree(path, onerror=remove_readonly_file)
    except FileNotFoundError:
        if path.exists():
            raise


def record_trash_expiry(target: str) -> None:
    from app.workspace_host.layout import write_json

    path = Path(target)
    owner = path.parent / ".expiry"
    if owner.resolve() != owner:
        raise ValueError("Task trash metadata must stay inside the workspace")
    owner.mkdir(exist_ok=True)
    write_json(owner / f"{path.name}.json", {"saved_at": time.time()})


def _legacy_workspace_roots(db: Session) -> list[str]:
    return [row[0] for row in db.query(Workspace.project_path).filter(Workspace.project_path.isnot(None))]


def _expire_trash(roots: list[str]) -> None:
    from app.workspace_host.layout import read_json

    cutoff = time.time() - settings.WORKSPACE_TRASH_TTL_HOURS * 3600
    for raw in {*roots, os.getcwd()}:
        path = Path(raw)
        if not path.is_absolute() or path.parent == path or path.resolve() != path:
            continue
        trash = path / ".delete"
        expiry = trash / ".expiry"
        if expiry.resolve() != expiry:
            continue
        for record in expiry.glob("*.json"):
            if record.is_symlink():
                continue
            saved = read_json(record)
            if saved is not None and saved["saved_at"] < cutoff:
                _remove_owned_directory(trash / record.stem)
                record.unlink(missing_ok=True)


def _cleanup_files(workspace_id: str, task_id: str) -> None:
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", identity) for identity in (workspace_id, task_id)):
        raise ValueError("Invalid task or workspace identity")
    cli = Path(_task_state_root(workspace_id, task_id))
    if cli.parent.resolve() != cli.parent.parent.resolve() / cli.parent.name:
        raise ValueError("CLI workspace directory resolves outside the CLI state root")
    _safe_rmtree(str(cli))
    _rmdir_if_empty(cli.parent)
    _remove_owned_directory(Path(settings.TASK_EVIDENCE_ATTACHMENT_ROOT).resolve() / task_id)

    snapshots = Path(settings.TASK_SESSION_SNAPSHOT_ROOT).resolve()
    collaboration = Path(settings.COLLABORATION_SNAPSHOT_ROOT or snapshots / "collaboration").resolve()
    _remove_owned_directory(collaboration / task_id)
    # Names can change. The ID prefix identifies the task's snapshot stores.
    for workspace_dir in snapshots.iterdir() if snapshots.is_dir() else ():
        if not workspace_dir.name.startswith(f"{workspace_id}_") or workspace_dir.resolve() != workspace_dir:
            continue
        for task_dir in workspace_dir.iterdir():
            if task_dir.name.startswith(f"{task_id}_"):
                _remove_owned_directory(task_dir)
        _rmdir_if_empty(workspace_dir)


def _pending(db: Session) -> list[str]:
    return list(
        db.scalars(
            select(TaskDeletionCleanup.task_id)
            .where(TaskDeletionCleanup.retry_at <= datetime.utcnow())
            .order_by(TaskDeletionCleanup.retry_at, TaskDeletionCleanup.task_id)
            .limit(20)
        )
    )


def _load(db: Session, task_id: str) -> tuple[str, dict | None] | None:
    row = db.get(TaskDeletionCleanup, task_id)
    profile = row.resource_profile if row else None
    if profile and profile.get("workspace_path"):
        pending_children = (
            db.query(TaskDeletionCleanup.task_id)
            .filter(TaskDeletionCleanup.workspace_id == row.workspace_id, TaskDeletionCleanup.task_id != task_id)
            .first()
        )
        if pending_children:
            row.retry_at = datetime.utcnow() + timedelta(seconds=10)
            return None
    return (row.workspace_id, row.resource_profile) if row and row.retry_at <= datetime.utcnow() else None


def _finish(db: Session, task_id: str, *, retry: bool) -> None:
    row = db.get(TaskDeletionCleanup, task_id)
    if row:
        if retry:
            row.retry_at = datetime.utcnow() + timedelta(seconds=10)
        else:
            db.delete(row)


def _release_desktop(task_id: str, profile: dict) -> None:
    ResourceClient(profile, timeout=15).operation(task_id, "release", {}, f"release-{task_id}")


def _release_host(task_id: str, workspace_id: str, profile: dict) -> None:
    host = profile["workspace_host"]
    if path := profile.get("workspace_path"):
        workspace_host.call("workspace.archive", profile=host, workspace_id=workspace_id, workspace_path=path)
        return
    workspace_host.call("task.release", profile=host, task_id=task_id, operation_key=task_id)
    workspace_host.call("task.archive_snapshots", profile=host, task_id=task_id, workspace_id=workspace_id)


async def _finalize(task_id: str) -> None:
    try:
        async with lock_task(task_id, blocking_timeout=0.5):
            intent = await run_db_txn(lambda db: _load(db, task_id))
            if intent is None:
                return
            workspace_id, profile = intent
            try:
                if profile and profile.get("workspace_host"):
                    await run_file_job(_release_host, task_id, workspace_id, profile)
                if not profile or not profile.get("workspace_path"):
                    await run_file_job(_cleanup_files, workspace_id, task_id)
                if profile and "host_id" in profile:
                    await run_file_job(_release_desktop, task_id, profile)
            except Exception as exc:
                logger.warning("Task deletion cleanup deferred: task={}, error={}", task_id, str(exc))
                await run_db_txn(lambda db: _finish(db, task_id, retry=True))
            else:
                await run_db_txn(lambda db: _finish(db, task_id, retry=False))
    except LockAcquireTimeout:
        return


async def run_worker() -> None:
    loop = asyncio.get_running_loop()
    next_expiry = loop.time() + settings.WORKSPACE_MAINTENANCE_INTERVAL_SECONDS
    while True:
        try:
            task_ids = await run_db_txn(_pending)
            # Bound concurrency so unreachable desktop hosts do not delay local cleanup.
            for offset in range(0, len(task_ids), 4):
                await asyncio.gather(*(_finalize(task_id) for task_id in task_ids[offset : offset + 4]))
            if loop.time() >= next_expiry:
                next_expiry = loop.time() + settings.WORKSPACE_MAINTENANCE_INTERVAL_SECONDS
                roots = await run_db_txn(_legacy_workspace_roots)
                await run_file_job(_expire_trash, roots)
        except Exception:
            logger.exception("Task deletion cleanup scan failed")
        await asyncio.sleep(2)
