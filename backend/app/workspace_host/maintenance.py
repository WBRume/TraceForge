"""Reclaim inactive workspaces with the same task lock as chat and collaboration."""

import asyncio
import time
from datetime import datetime, timedelta

from sqlalchemy import and_, or_
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.distributed_lock import LockAcquireTimeout, lock_task
from app.core.logging import get_logger
from app.core.offload import run_db_txn, run_file_job
from app.domains.ai.models.ai_job import SddAiJob
from app.domains.ai.services.jobs.store import blocking_attempt_predicate
from app.domains.asset.models.asset import SddAssetVersion
from app.domains.auth.models.user import Workspace
from app.domains.task.models.chat_submission import TaskChatSubmission
from app.domains.task.models.session_turn import (
    TaskSessionOperation,
    TaskSessionOperationStatus,
    TaskSessionTurn,
    TaskSessionTurnStatus,
)
from app.domains.task.models.task import SddTask, TaskStatus
from app.domains.task.services.repository_updates.storage import BLOCKED
from app.domains.workspace_collaboration.models import CollaborationState
from app.domains.workspace_collaboration.session import driver_connected

from . import client

logger = get_logger(__name__, category="task_execution")
_FINISHED = {TaskStatus.COMPLETED, TaskStatus.FAILED}


def _cutoff():
    return datetime.utcnow() - timedelta(hours=settings.WORKSPACE_HIBERNATE_IDLE_HOURS)


def _batch(db, cursor: str) -> list[str]:
    return [
        row[0]
        for row in db.query(SddTask.id)
        .join(Workspace, Workspace.id == SddTask.workspace_id)
        .filter(
            Workspace.workspace_host["node_id"].as_string() == settings.WORKSPACE_NODE_ID,
            Workspace.workspace_host["strategy"].as_string() == settings.WORKSPACE_STORAGE_STRATEGY,
            SddTask.id > cursor,
            SddTask.execution_location == "SERVER",
            SddTask.status.notin_([TaskStatus.RUNNING, TaskStatus.PROVISIONING]),
            (SddTask.status.in_(_FINISHED)) | (SddTask.updated_at <= _cutoff()),
        )
        .order_by(SddTask.id)
        .limit(20)
    ]


def _eligible(db, task_id: str):
    task = db.get(SddTask, task_id)
    if not task or not (profile := client.task_profile(task)):
        return None
    if task.status in {TaskStatus.RUNNING, TaskStatus.PROVISIONING}:
        return None
    finished = task.status in _FINISHED
    if not finished and (not settings.WORKSPACE_HIBERNATE_ENABLED or task.updated_at > _cutoff()):
        return None
    metadata = task.task_meta_json or {}
    if (initializing := metadata.get("initialization")) and initializing.get("state") != "COMPLETED":
        return None
    if (metadata.get("repository_update") or {}).get("state") in BLOCKED:
        return None
    collaboration = db.get(CollaborationState, task_id)
    if driver_connected(collaboration) or (
        collaboration and collaboration.sync_phase not in {"READY", "DELIVERY_PENDING"}
    ):
        return None
    if db.query(SddAiJob.id).filter(SddAiJob.task_id == task_id, blocking_attempt_predicate()).first():
        return None
    if db.query(TaskChatSubmission.id).filter_by(active_task_id=task_id).first():
        return None
    operations = db.query(TaskSessionOperation).filter_by(task_id=task_id)
    if operations.filter(
        TaskSessionOperation.status.in_([TaskSessionOperationStatus.REVERTING, TaskSessionOperationStatus.FAILED])
    ).first():
        return None
    keep = [metadata.get(key) for key in ("initial_workspace_checkpoint", "workspace_snapshot_checkpoint")]
    keep.extend(item["checkpoint"] for item in metadata.get("repository_update_history", []) if item.get("checkpoint"))
    keep.extend(_undo_checkpoints(db, task, metadata, operations))
    update_id = (metadata.get("repository_update") or {}).get("id")
    return profile, task.workspace_id, finished, [path for path in keep if path], update_id


def _undo_checkpoints(db, task, metadata, operations) -> list[str]:
    finalizing = operations.filter(TaskSessionOperation.finalize_after.isnot(None))
    turns = db.query(TaskSessionTurn.checkpoint_path).filter(
        TaskSessionTurn.task_id == task.id,
        TaskSessionTurn.checkpoint_path.isnot(None),
        or_(
            and_(
                TaskSessionTurn.status == TaskSessionTurnStatus.ACTIVE,
                TaskSessionTurn.session_generation == task.session_generation,
                TaskSessionTurn.session_revision > int(metadata.get("repository_update_revision", -1)),
            ),
            TaskSessionTurn.status == TaskSessionTurnStatus.REVERTING,
            TaskSessionTurn.operation_id.in_(finalizing.with_entities(TaskSessionOperation.operation_id)),
        ),
    )
    backups = finalizing.with_entities(TaskSessionOperation.current_state_backup_path)
    return [path for (path,) in turns.union_all(backups) if path]


async def _maintain(task_id: str) -> None:
    try:
        async with lock_task(task_id, blocking_timeout=0.1):
            candidate = await run_db_txn(lambda db: _eligible(db, task_id))
            if not candidate:
                return
            profile, workspace_id, finished, keep, update_id = candidate
            cold = False
            if settings.WORKSPACE_HIBERNATE_ENABLED:
                cold = await run_file_job(
                    client.call,
                    "task.hibernate",
                    profile=profile,
                    task_id=task_id,
                    idle_seconds=0 if finished else settings.WORKSPACE_HIBERNATE_IDLE_HOURS * 3600,
                )
            if cold or finished:
                await run_file_job(
                    client.call,
                    "task.prune",
                    profile=profile,
                    task_id=task_id,
                    workspace_id=workspace_id,
                    keep=keep,
                    update_id=update_id,
                )
    except LockAcquireTimeout:
        return
    except Exception as exc:
        logger.warning("Workspace maintenance deferred for task {}: {}", task_id, exc)


async def run_worker() -> None:
    cursor = ""
    next_references = datetime.min
    while True:
        try:
            task_ids = await run_db_txn(lambda db, after=cursor: _batch(db, after))
            for task_id in task_ids:
                await _maintain(task_id)
            cursor = task_ids[-1] if len(task_ids) == 20 else ""
            if next_references <= datetime.utcnow():
                references_at = time.time_ns()
                urls, assets, pins = await run_db_txn(_node_references)
                await run_file_job(
                    client.call,
                    "node.collect",
                    bound_urls=urls,
                    asset_refs=assets,
                    repo_pins=pins,
                    references_at=references_at,
                )
                next_references = datetime.utcnow() + timedelta(hours=1)
            else:
                await run_file_job(client.call, "node.collect")
        except Exception:
            logger.exception("Workspace maintenance scan failed")
        await asyncio.sleep(settings.WORKSPACE_MAINTENANCE_INTERVAL_SECONDS)


def _node_references(db) -> tuple[list[str], list[str], dict[str, list[str]]]:
    from .repository import repo_key

    workspaces = (
        db.query(Workspace)
        .options(selectinload(Workspace.repositories))
        .filter(
            Workspace.workspace_host["node_id"].as_string() == settings.WORKSPACE_NODE_ID,
            Workspace.workspace_host["strategy"].as_string() == settings.WORKSPACE_STORAGE_STRATEGY,
        )
    )
    urls = {
        url
        for workspace in workspaces
        for url in [workspace.git_repo_url, *(row.repo_url for row in workspace.repositories)]
        if url
    }
    prefix = f"workspace-asset://{settings.WORKSPACE_NODE_ID}/"
    assets = db.query(SddAssetVersion.original_path).filter(SddAssetVersion.original_path.startswith(prefix))
    pins: dict[str, set[str]] = {}
    for workspace in workspaces:
        for row in workspace.repositories:
            if row.repo_url and row.base_commit_sha:
                pins.setdefault(repo_key(row.repo_url), set()).add(row.base_commit_sha)
    return sorted(urls), [path for (path,) in assets], {key: sorted(values) for key, values in pins.items()}
