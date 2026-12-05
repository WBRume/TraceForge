"""问题定位任务「一键总结问题案例」执行器。

汇总会话 → 调用强类型总结工具提交结构化结果 → 反填定位结果卡片并
广播。与正常聊天不同：不向会话写入 AI 回复气泡。会话来源优先 fork 原会话
（只读），无法分叉时明确失败，不以截断文本替代原始上下文。
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.orm import Session

from app.agents import current_agent_attempt
from app.agents.domain_tools import DomainTool
from app.agents.domain_tools.contracts import DiagnosisSubmission
from app.agents.selection import backend_supports_fork, fork_session_for_backend, resolve_task_backend
from app.config import settings
from app.core.logging import bind_ai_context, bind_task_context, get_logger
from app.core.offload import run_db_txn
from app.domains.ai.models.ai_job import AiJobStatus, SddAiJob
from app.domains.ai.schemas.job_result import JobArtifact
from app.domains.ai.services.jobs import attempts as attempt_ops
from app.domains.ai.services.jobs import state
from app.domains.ai.services.jobs.constants import JOB_KIND_DIAGNOSIS_SUMMARY
from app.domains.ai.services.jobs.domain_turn import (
    lock_domain_attempt,
    persisted_milestones,
    run_domain_turn,
    stage_domain_success,
)
from app.domains.ai.services.jobs.fencing import AgentAttemptFencedError, attempt_is_current_sync
from app.domains.ai.services.jobs.registry import runtime
from app.domains.task.models.task import SddTask
from app.domains.task.services import diagnosis_result_service
from app.workspace_host import client as workspace_host
from app.workspace_host import preview_client

logger = get_logger(__name__, category="ai_session")


def _resolve_task_project_path(task, *, managed: bool) -> str:
    """解析任务 CLI 工作目录（与正常会话引擎一致）。"""
    from sqlalchemy.orm import object_session

    from app.domains.local_resource.service import is_local, local_path

    if is_local(task):
        return local_path(object_session(task), task)
    project_path = str(getattr(task, "project_path", None) or "").strip() or "."
    if managed:
        return project_path
    try:
        os.makedirs(project_path, exist_ok=True)
    except Exception:
        pass
    return project_path


def _prepare_diagnosis_summary_sync(
    db: Session,
    job_id: str,
    run_token: str | None = None,
) -> dict[str, Any] | None:
    """诊断总结准备段（线程内执行，由 run_db_txn 包装）。

    一次性完成 job/task 加载、会话来源校验、project_path 解析与
    任务粘性 backend 解析，返回纯数据（prompt 文本 + 各字段）。
    """
    job = db.query(SddAiJob).filter(SddAiJob.id == job_id).first()
    if not job:
        return None
    if not attempt_is_current_sync(db, job_id=job_id, run_token=run_token):
        raise AgentAttemptFencedError(f"Diagnosis summary attempt is no longer current: {job_id}")
    task = db.query(SddTask).filter(SddTask.id == job.task_id).first()
    if not task or getattr(task, "task_type", None) != "DIAGNOSIS":
        raise ValueError("Only diagnosis tasks support diagnosis summary")
    job_context = job.context_json if isinstance(job.context_json, dict) else {}
    source_session_id = str(job_context.get("source_session_id") or job.session_id or task.session_id or "").strip()
    from app.domains.task.models.chat_submission import TaskChatSubmission

    if (
        db.query(TaskChatSubmission.id)
        .filter(
            TaskChatSubmission.task_id == task.id,
            TaskChatSubmission.chat_message_id.isnot(None),
            TaskChatSubmission.status != "SUCCEEDED",
        )
        .first()
    ):
        # Provider history can contain failed turns that the filtered database
        # transcript excludes. Do not reintroduce them through a native fork.
        source_session_id = ""
    if not source_session_id:
        raise ValueError("诊断总结需要可用的已完成排查会话，不能使用缺失或失败的会话上下文")
    task_backend = resolve_task_backend(db, task.id) if task.id else None
    preview = None
    profile = workspace_host.task_profile(task)
    if profile and task_backend == "opencode" and settings.WORKSPACE_HOST_MODE == "remote":
        preview = {
            "profile": profile,
            "workspace_path": task.workspace.project_path,
            "repositories": [],
            "pins": {},
        }
    return {
        "job_id": str(job.id),
        "run_token": run_token or str(job.run_token or "") or None,
        "task_id": task.id,
        "workspace_id": task.workspace_id,
        "creator_id": str(job.creator_id or ""),
        "source_session_id": source_session_id,
        "project_path": _resolve_task_project_path(task, managed=preview is not None),
        "prompt": diagnosis_result_service.build_diagnosis_summary_prompt(task),
        "task_backend": task_backend,
        "workspace_preview": preview,
    }


@asynccontextmanager
async def _summary_session(prepared: dict[str, Any]):
    source_session_id = prepared["source_session_id"]
    if preview := prepared["workspace_preview"]:
        preview_id = str(uuid5(NAMESPACE_URL, f"diagnosis:{prepared['job_id']}:{prepared['run_token']}"))
        async with preview_client.checkout(preview, preview_id, remote_tools=True, tool_kind="diagnosis") as (_, tools):
            # The managed binder forks the source session into the leased directory.
            yield source_session_id, tools
        return
    summary_session_id = await fork_session_for_backend(
        prepared["task_backend"],
        source_session_id,
        source_dir=prepared["project_path"],
        target_dir=prepared["project_path"],
        task_id=prepared["task_id"],
    )
    yield summary_session_id, None


async def execute_diagnosis_summary_job(job_id: str) -> bool | None:
    """问题定位任务「一键总结问题案例」执行器。

    汇总会话 → 调用强类型总结工具提交结构化结果 → 反填定位结果卡片并广播。
    与正常聊天不同：不向会话写入 AI 回复气泡。
    准备段/结果落库段经 DB executor；CLI 调用期间不持有任何 session。
    """
    if await attempt_ops.is_job_cancelled_or_final(job_id):
        return False
    attempt = current_agent_attempt()
    run_token = attempt.run_token if attempt else None
    prepared = await run_db_txn(lambda db: _prepare_diagnosis_summary_sync(db, job_id, run_token))
    if prepared is None:
        return None
    task_id = prepared["task_id"]
    creator_id = prepared["creator_id"]

    with (
        bind_task_context(
            task_id=task_id,
            workspace_id=prepared["workspace_id"],
            user_id=creator_id,
        ),
        bind_ai_context(
            job_id=job_id,
            task_id=task_id,
            session_id=None,
            event_type="diagnosis_summary",
        ),
    ):
        await state.update_job_state(
            job_id,
            status=AiJobStatus.RUNNING,
            progress=40,
            message="正在汇总会话并生成定位结果",
            context_patch={"job_kind": JOB_KIND_DIAGNOSIS_SUMMARY},
        )
        task_backend = prepared["task_backend"]
        if not backend_supports_fork(task_backend):
            raise ValueError("当前 Agent 后端不支持诊断会话分叉")
        await state.update_job_state(
            job_id, progress=55, message="正在准备总结会话", context_patch={"summary_session_mode": "fork_read_only"}
        )

        try:
            async with _summary_session(prepared) as (session_id, managed_tools):
                result = await run_domain_turn(
                    prepared["prompt"],
                    prepared["project_path"],
                    session_id=session_id,
                    tool=DomainTool("submit_diagnosis", "正在总结问题案例", DiagnosisSubmission),
                    managed_tools=managed_tools,
                    max_attempts=1,
                    should_cancel=lambda: runtime.is_cancel_requested(job_id),
                    backend_name=task_backend,
                    fork_session=task_backend == "claude-code",
                    permission_mode="read-only",
                )
        except RuntimeError:
            if await attempt_ops.is_job_cancelled_or_final(job_id):
                logger.info("Diagnosis summary run cancelled; discard result: job={}", job_id)
                return False
            raise

        # 用户已停止（或任务已终态）时丢弃结果：不能反填定位结果卡片、不能广播
        if await attempt_ops.is_job_cancelled_or_final(job_id):
            logger.info("Diagnosis summary cancelled after run; discard result: job={}", job_id)
            return True

        payload = result["artifact"]

        def _persist_diagnosis_result_sync(db: Session) -> dict[str, Any]:
            job = lock_domain_attempt(db, job_id, run_token)
            latest_task = db.query(SddTask).filter(SddTask.id == task_id).first()
            if not latest_task:
                raise ValueError("Task disappeared during diagnosis summary")
            result_record = diagnosis_result_service.write_diagnosis_result(
                db,
                task=latest_task,
                payload=payload,
                actor_user_id=creator_id,
            )
            if result_record is None:
                raise ValueError("Diagnosis result is no longer writable")
            stage_domain_success(
                job,
                message="定位结果已生成",
                result={
                    "summary_excerpt": str(payload.summary or payload.root_cause)[:1200],
                    "summary_source": "diagnosis_summary",
                },
                artifact=JobArtifact(kind="diagnosis_result", id=str(result_record.id)),
                context_patch={"domain_milestones": persisted_milestones(result["domain_milestones"])},
                session_id=result.get("session_id"),
                agent_backend=task_backend,
            )
            return {
                "task_id": str(latest_task.id),
                "source_chat_message_id": str(result_record.source_chat_message_id or "") or None,
            }

        summary_state = await run_db_txn(_persist_diagnosis_result_sync)
        if summary_state["source_chat_message_id"]:
            await diagnosis_result_service.publish_diagnosis_result_message(
                task_id=summary_state["task_id"],
                message_id=summary_state["source_chat_message_id"],
            )

        await state.update_job_state(
            job_id,
            status=AiJobStatus.SUCCESS,
            progress=100,
            finalize=True,
            process_started=result.get("process_started"),
            termination_confirmed_dead=result.get("termination_confirmed_dead"),
        )
        return True
