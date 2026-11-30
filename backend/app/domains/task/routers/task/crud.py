"""任务 CRUD、关注、仓库、删除、导出与历史路由。"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.distributed_lock import LockAcquireTimeout, lock_task, lock_workspace_repo
from app.core.logging import audit_log
from app.dependencies import get_current_user, get_db
from app.domains.auth.models.user import User, WorkspacePermission
from app.domains.task.models.task import TaskStatus
from app.domains.task.routers.task.deps import (
    TASKS_ROUTE_PREFIX,
    ensure_task_not_baselined,
    get_db_bind,
    get_task_or_404,
    raise_task_lock_conflict,
    raise_workspace_lock_conflict,
    run_route_db_txn,
    verify_workspace_access,
    verify_workspace_permission,
)
from app.domains.task.schemas.task import (
    TaskCreate,
    TaskFollowResponse,
    TaskListResponse,
    TaskResponse,
)
from app.domains.task.schemas.task_inspection import TaskInspectionResponse
from app.domains.task.services.chat_submission_service import SubmissionError
from app.domains.task.services.conversation import history as task_conversation_history
from app.domains.task.services.provisioning import creation as task_provisioning_creation
from app.domains.task.services.task_records import commands as task_task_records_commands
from app.domains.task.services.task_records import deletion as task_deletion
from app.domains.task.services.task_records import queries as task_task_records_queries
from app.domains.task.services.task_session_control_service import TASK_RUNNING_MSG
from app.domains.task.services.task_workspace import repositories as task_task_workspace_repositories
from app.domains.workflow.schemas.provision import (
    ProvisionJobAcceptedResponse,
    ProvisionJobResponse,
)
from app.domains.workflow.services import provision_job_service
from app.domains.workspace_canvas.events import notify_canvas_changed
from app.engine.session import get_engine

router = APIRouter(prefix=TASKS_ROUTE_PREFIX, tags=["Tasks"])


@router.post("", response_model=ProvisionJobAcceptedResponse, status_code=202)
def create_task(
    ws_id: str,
    data: TaskCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if data.execution.location == "LOCAL" and request.headers.get("X-TraceForge-Client") != "desktop":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "LOCAL_TASK_DESKTOP_REQUIRED",
                "message": "本地资源任务仅允许在客户端创建，请使用 TraceForge 客户端",
            },
        )

    verify_workspace_permission(
        ws_id,
        current_user.id,
        db,
        WorkspacePermission.CREATE_TASK,
        "No permission to create tasks",
    )

    try:
        task = task_provisioning_creation.create_task_from_request(db, current_user, ws_id, data, commit=False)
        job = provision_job_service.create_job(
            db,
            job_type=provision_job_service.ProvisionJobType.CREATE_TASK,
            creator_id=current_user.id,
            workspace_id=ws_id,
            task_id=task.id,
            context_json={
                "workspace_id": ws_id,
                "task_id": task.id,
                "task_name": task.name,
                "task_create_request": task_provisioning_creation.request_for_retry(task, data),
            },
            stage="QUEUED",
            message="Task provisioning queued",
        )
        provision_job_service.schedule_job(job.id)
        background_tasks.add_task(notify_canvas_changed, ws_id)
        audit_log(
            action="create_task",
            outcome="accepted",
            resource_type="task",
            resource_id=task.id,
            user_id=current_user.id,
            workspace_id=ws_id,
            task_name=task.name,
            job_id=job.id,
        )
        return provision_job_service.serialize_accepted(job)
    except ValueError as exc:
        audit_log(
            action="create_task",
            outcome="failed",
            resource_type="task",
            user_id=current_user.id,
            workspace_id=ws_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=int(getattr(exc, "status_code", 400)), detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        audit_log(
            action="create_task",
            outcome="failed",
            resource_type="task",
            user_id=current_user.id,
            workspace_id=ws_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/{task_id}/provision-job/cancel", response_model=ProvisionJobResponse)
def cancel_task_provision_job(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """创建人取消任务进行中的资源准备：后台工作流在下一个检查点终止并回滚（清理目录/worktree + 删除任务记录）。"""
    verify_workspace_access(ws_id, current_user.id, db)
    task = get_task_or_404(db, task_id, ws_id)

    if str(task.creator_id or "") != str(current_user.id or ""):
        raise HTTPException(status_code=403, detail="Only the task creator can cancel provisioning")

    job = provision_job_service.get_latest_active_job_for_task(db, task_id)
    if not job:
        raise HTTPException(status_code=409, detail="No active provisioning job for this task")

    if not provision_job_service.request_cancel(db, job, message="Task creation cancelled by user"):
        raise HTTPException(status_code=409, detail="Provision job already finished")

    return ProvisionJobResponse(**provision_job_service.serialize_job(job))


@router.get("", response_model=TaskListResponse)
def list_tasks(
    ws_id: str,
    status: str | None = None,
    task_type: str | None = Query(default=None),
    relation: str | None = Query(default=None),
    requirement_id: str | None = Query(default=None),
    independent: bool = Query(default=False),
    following: bool = Query(default=False),
    search: str | None = Query(default=None, max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    verify_workspace_access(ws_id, current_user.id, db)
    # 多取一条探测是否还有下一页，避免为展示计数额外执行 COUNT 查询。
    items, _ = task_task_records_queries.list_tasks(
        db,
        ws_id,
        status,
        page,
        page_size,
        task_type=task_type,
        relation=relation,
        current_user_id=current_user.id,
        requirement_id=requirement_id,
        independent=independent,
        following=following,
        search=search,
        with_total=False,
        limit=page_size + 1,
    )
    has_more = len(items) > page_size
    if has_more:
        items = items[:page_size]
    following_ids = task_task_records_queries.list_following_task_ids(
        db,
        ws_id,
        current_user.id,
        [task.id for task in items],
    )
    serialized_items = []
    for task in items:
        payload = TaskResponse.model_validate(task).model_dump()
        payload["is_following"] = task.id in following_ids
        serialized_items.append(payload)
    return {
        "items": serialized_items,
        "has_more": has_more,
        "page": page,
        "page_size": page_size,
    }


@router.get("/{task_id}", response_model=TaskResponse)
def get_task(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    verify_workspace_access(ws_id, current_user.id, db)
    task = get_task_or_404(db, task_id, ws_id)
    payload = TaskResponse.model_validate(task).model_dump()
    payload["is_following"] = task.id in task_task_records_queries.list_following_task_ids(
        db, ws_id, current_user.id, [task.id]
    )
    return payload


@router.get("/{task_id}/details", response_model=TaskInspectionResponse)
def get_task_details(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.domains.task.services.task_repository_details import inspect_task_repositories

    verify_workspace_access(ws_id, current_user.id, db)
    task = get_task_or_404(db, task_id, ws_id)
    return inspect_task_repositories(db, task)


@router.get("/{task_id}/follow", response_model=TaskFollowResponse)
def get_task_following(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    verify_workspace_access(ws_id, current_user.id, db)
    task = get_task_or_404(db, task_id, ws_id)
    following = task.id in task_task_records_queries.list_following_task_ids(db, ws_id, current_user.id, [task.id])
    return TaskFollowResponse(task_id=task.id, is_following=following)


@router.put("/{task_id}/follow", response_model=TaskFollowResponse)
def follow_task_messages(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    verify_workspace_access(ws_id, current_user.id, db)
    task = get_task_or_404(db, task_id, ws_id)
    following = task_task_records_commands.set_task_following(db, task=task, user_id=current_user.id, following=True)
    return TaskFollowResponse(task_id=task.id, is_following=following)


@router.delete("/{task_id}/follow", response_model=TaskFollowResponse)
def unfollow_task_messages(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    verify_workspace_access(ws_id, current_user.id, db)
    task = get_task_or_404(db, task_id, ws_id)
    following = task_task_records_commands.set_task_following(db, task=task, user_id=current_user.id, following=False)
    return TaskFollowResponse(task_id=task.id, is_following=following)


@router.get("/{task_id}/repositories")
def get_task_repositories(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    include_checkout: bool = True,
):
    verify_workspace_access(ws_id, current_user.id, db)
    task = get_task_or_404(db, task_id, ws_id)
    repos = task_task_workspace_repositories.get_task_repositories(db, task.id)
    return {
        "task_id": task.id,
        "primary_cli_dir": task_task_workspace_repositories.resolve_task_cli_dir(db, task)
        if include_checkout
        else None,
        "execution_location": getattr(task, "execution_location", "SERVER"),
        "items": [task_task_workspace_repositories.serialize_task_repository(repo) for repo in repos],
        "total": len(repos),
    }


@router.delete("/{task_id}")
async def delete_task(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    await run_route_db_txn(
        db,
        get_db_bind(db),
        lambda session: verify_workspace_permission(
            ws_id,
            current_user.id,
            session,
            WorkspacePermission.DELETE_TASK,
            "No permission to delete tasks",
            task_id=task_id,
            operation="delete",
        ),
    )

    try:
        async with lock_workspace_repo(ws_id), lock_task(task_id):
            db_bind = get_db_bind(db)
            await run_route_db_txn(
                db, db_bind, lambda session: ensure_task_not_baselined(get_task_or_404(session, task_id, ws_id))
            )
            await task_deletion.stop_task_execution(db_bind, ws_id, task_id)
            success = await run_route_db_txn(
                db, db_bind, lambda session: task_task_records_commands.delete_task(session, task_id, ws_id)
            )
    except LockAcquireTimeout as exc:
        if exc.resource_type == "task":
            raise_task_lock_conflict(exc)
        raise_workspace_lock_conflict(exc)
    except ValueError as exc:
        audit_log(
            action="delete_task",
            outcome="failed",
            resource_type="task",
            resource_id=task_id,
            user_id=current_user.id,
            workspace_id=ws_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=int(getattr(exc, "status_code", 409)), detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        audit_log(
            action="delete_task",
            outcome="failed",
            resource_type="task",
            resource_id=task_id,
            user_id=current_user.id,
            workspace_id=ws_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not success:
        raise HTTPException(status_code=404, detail="Task not found")
    await notify_canvas_changed(ws_id)
    audit_log(
        action="delete_task",
        outcome="success",
        resource_type="task",
        resource_id=task_id,
        user_id=current_user.id,
        workspace_id=ws_id,
    )
    return {"msg": "Task deleted successfully"}


@router.get("/{task_id}/export")
def export_task(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    verify_workspace_permission(
        ws_id,
        current_user.id,
        db,
        WorkspacePermission.EXPORT_TASK,
        "No permission to export tasks",
    )

    session_data = task_conversation_history.export_task_session(db, task_id, ws_id)
    if not session_data:
        raise HTTPException(status_code=404, detail="Task not found")
    return session_data


@router.get("/{task_id}/history")
def get_task_history(
    ws_id: str,
    task_id: str,
    page: int = 1,
    page_size: int = 50,
    log_session_turn_id: str | None = Query(default=None, max_length=36),
    log_page: int = Query(default=1, ge=1),
    log_limit: int = Query(default=task_conversation_history.TERMINAL_LOG_HISTORY_LIMIT, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    verify_workspace_access(ws_id, current_user.id, db)
    return task_conversation_history.get_task_history(
        db,
        task_id,
        ws_id,
        page=page,
        page_size=page_size,
        log_limit=log_limit,
        log_session_turn_id=log_session_turn_id,
        log_page=log_page,
    )


@router.delete("/{task_id}/history")
async def clear_task_history(
    ws_id: str,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    await run_route_db_txn(
        db,
        get_db_bind(db),
        lambda session: verify_workspace_permission(
            ws_id,
            current_user.id,
            session,
            WorkspacePermission.MANAGE_TASK_STATUS,
            "No permission to clear task history",
            task_id=task_id,
        ),
    )
    try:
        async with lock_task(task_id):
            task = get_task_or_404(db, task_id, ws_id)
            ensure_task_not_baselined(task)
            engine = get_engine(task_id)
            if (engine and engine.running) or task.status == TaskStatus.RUNNING:
                raise HTTPException(status_code=409, detail=TASK_RUNNING_MSG)
            try:
                return task_conversation_history.clear_task_history(db, task_id, ws_id)
            except SubmissionError as exc:
                raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from exc
    except LockAcquireTimeout as exc:
        raise_task_lock_conflict(exc)
