"""问题定位任务「一键总结问题案例」API 测试。

覆盖：POST /diagnosis-summary 创建后台总结任务、GET 状态查询
（前端轮询收敛）、进行中任务幂等、非诊断任务拒绝。
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.domains.ai.models.ai_job import AiJobChannel, AiJobStatus, SddAiJob
from app.domains.ai.services.jobs import (
    provider_turn as ai_provider_turn,
)
from app.domains.ai.services.jobs import (
    publishing as ai_publishing,
)
from app.domains.ai.services.jobs import (
    store as ai_store,
)
from app.domains.ai.services.jobs.executors import (
    diagnosis_summary as ai_diagnosis_summary,
)
from app.domains.task.models.task import TaskStatus, TaskType
from app.domains.task.routers import task as task_router
from app.domains.task.services import diagnosis_result_service
from tests.ai.jobs.ai_job_test_utils import patch_ai_job_db
from tests.workspace_asset.test_workspace_asset_boundary import _build_db, _seed_workspace, _session


def _build_app(SessionLocal, user, monkeypatch=None):
    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(task_router.router, prefix="/api")
    app.dependency_overrides[task_router.get_db] = _override_db
    app.dependency_overrides[task_router.get_current_user] = lambda: user
    if monkeypatch is not None:
        patch_ai_job_db(monkeypatch, SessionLocal)
        monkeypatch.setattr("app.domains.ai.services.jobs.registry.runtime.schedule_queue", lambda *_args: None)

        # 触发总结的入口现在持有 lock_task（与会话创建路径串行化）；
        # 单测环境无 Redis，替换为空锁（模式与 test_agent_api.py 一致）。
        @asynccontextmanager
        async def _fake_lock_task(_task_id):
            yield

        # lock_task 由各子路由模块各自绑定，需逐模块替换
        for _module_name in ("crud", "session_runs", "session_control", "spec_docs", "change_proposals", "diagnosis"):
            monkeypatch.setattr(f"app.domains.task.routers.task.{_module_name}.lock_task", _fake_lock_task)
    return app


def _seed_diagnosis_task(db, workspace_id="ws-summary", task_id="task-summary"):
    user, workspace, task = _seed_workspace(db, workspace_id=workspace_id, task_id=task_id)
    task.task_type = TaskType.DIAGNOSIS.value
    task.task_meta_json = {"phenomenon": "接口偶发超时", "priority": "P1"}
    db.commit()
    return user, workspace, task


def test_trigger_diagnosis_summary_creates_job_and_polls_status(monkeypatch):
    engine, SessionLocal = _build_db()
    try:
        with _session(SessionLocal) as db:
            user, workspace, task = _seed_diagnosis_task(db)
        client = TestClient(_build_app(SessionLocal, user, monkeypatch))
        ws_id, task_id = workspace.id, task.id

        resp = client.post(f"/api/workspaces/{ws_id}/tasks/{task_id}/diagnosis-summary")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["task_id"] == task_id
        job_id = data["job_id"]
        assert job_id

        with _session(SessionLocal) as db:
            job = db.query(SddAiJob).filter(SddAiJob.id == job_id).first()
            assert job is not None
            assert job.channel == AiJobChannel.TASK_CHAT
            assert job.queue_key == f"DIAGNOSIS_SUMMARY:{task_id}"
            assert job.status == AiJobStatus.PENDING
            ctx = job.context_json if isinstance(job.context_json, dict) else {}
            assert ctx.get("job_kind") == "DIAGNOSIS_SUMMARY"

        # 进行中的总结任务幂等：重复触发返回同一 job
        resp2 = client.post(f"/api/workspaces/{ws_id}/tasks/{task_id}/diagnosis-summary")
        assert resp2.status_code == 200
        assert resp2.json()["job_id"] == job_id

        # 状态查询（前端轮询收敛）
        status_resp = client.get(f"/api/workspaces/{ws_id}/tasks/{task_id}/diagnosis-summary/{job_id}")
        assert status_resp.status_code == 200, status_resp.text
        assert status_resp.json()["job_id"] == job_id
        assert status_resp.json()["status"] == AiJobStatus.PENDING.value
        assert datetime.fromisoformat(status_resp.json()["created_at"]).utcoffset() == timedelta(0)

        with _session(SessionLocal) as db:
            job = db.get(SddAiJob, job_id)
            job.status = AiJobStatus.INTERRUPTED
            job.error_message = "Summary worker interrupted"
            job.version += 1
            unrelated = SddAiJob(
                workspace_id=ws_id,
                task_id=task_id,
                channel=AiJobChannel.TASK_CHAT,
                queue_key="unrelated",
                creator_id=job.creator_id,
            )
            db.add(unrelated)
            db.commit()
            unrelated_id = unrelated.id

        interrupted = client.get(f"/api/workspaces/{ws_id}/tasks/{task_id}/diagnosis-summary/{job_id}").json()
        assert interrupted["status"] == AiJobStatus.INTERRUPTED.value
        assert interrupted["version"] > status_resp.json()["version"]
        assert interrupted["error_message"] == "Summary worker interrupted"
        assert (
            client.get(f"/api/workspaces/{ws_id}/tasks/{task_id}/diagnosis-summary/{unrelated_id}").status_code == 404
        )
    finally:
        engine.dispose()


def test_diagnosis_summary_rejected_after_case_adopted():
    engine, SessionLocal = _build_db()
    try:
        with _session(SessionLocal) as db:
            user, workspace, task = _seed_diagnosis_task(
                db,
                workspace_id="ws-summary-adopted",
                task_id="task-summary-adopted",
            )
            ws_id, task_id = workspace.id, task.id
        client = TestClient(_build_app(SessionLocal, user))

        # 确认采纳 → 一键生成案例草稿
        adopt_resp = client.post(
            f"/api/workspaces/{ws_id}/tasks/{task_id}/case-draft",
            json={},
        )
        assert adopt_resp.status_code == 201, adopt_resp.text

        # 案例已被采纳后禁止再次一键总结
        resp = client.post(f"/api/workspaces/{ws_id}/tasks/{task_id}/diagnosis-summary")
        assert resp.status_code == 409, resp.text
        assert "already adopted" in resp.json()["detail"]
    finally:
        engine.dispose()


def test_diagnosis_summary_job_marker_blocks_auto_fill():
    engine, SessionLocal = _build_db()
    try:
        with _session(SessionLocal) as db:
            user, workspace, task = _seed_diagnosis_task(
                db,
                workspace_id="ws-summary-marker",
                task_id="task-summary-marker",
            )
            assert ai_store.has_diagnosis_summary_job(db, task.id) is False
            job = ai_store.create_diagnosis_summary_job(
                db,
                workspace_id=workspace.id,
                task_id=task.id,
                creator_id=user.id,
            )
            assert job is not None
            assert ai_store.has_diagnosis_summary_job(db, task.id) is True
    finally:
        engine.dispose()


@pytest.mark.parametrize("summary_still_owns_attempt", [False, True])
def test_diagnosis_summary_queue_reclaims_only_released_attempts(monkeypatch, summary_still_owns_attempt):
    engine, SessionLocal = _build_db()
    try:
        with _session(SessionLocal) as db:
            user, workspace, task = _seed_diagnosis_task(
                db,
                workspace_id="ws-summary-interrupted",
                task_id="task-summary-interrupted",
            )
            task.status = TaskStatus.INTERRUPTED
            task.session_id = "source-session"
            interrupted = SddAiJob(
                id="interrupted-chat-job",
                workspace_id=workspace.id,
                task_id=task.id,
                channel=AiJobChannel.TASK_CHAT,
                queue_key=f"TASK_CHAT:{task.id}",
                status=AiJobStatus.INTERRUPTED,
                creator_id=user.id,
                session_id="source-session",
            )
            db.add(interrupted)
            prior_summary = ai_store.create_diagnosis_summary_job(
                db,
                workspace_id=workspace.id,
                task_id=task.id,
                creator_id=user.id,
            )
            prior_summary.status = AiJobStatus.INTERRUPTED
            if summary_still_owns_attempt:
                prior_summary.run_token = "attempt-still-owned"
            db.commit()
            summary = ai_store.create_diagnosis_summary_job(
                db,
                workspace_id=workspace.id,
                task_id=task.id,
                creator_id=user.id,
            )
            assert summary.context_json["source_session_id"] == "source-session"
            queue_key = summary.queue_key
            summary_id = summary.id

        patch_ai_job_db(monkeypatch, SessionLocal)
        assert ai_store.take_next_pending_job_id_sync(queue_key) == (None if summary_still_owns_attempt else summary_id)
    finally:
        engine.dispose()


@pytest.mark.parametrize("managed", [False, True])
def test_diagnosis_summary_forks_source_session_read_only(monkeypatch, tmp_path, managed):
    engine, SessionLocal = _build_db()
    captured = {}
    operations = []
    submission = {"summary": "summary", "root_cause": "cause", "evidence": ["log"], "fix_steps": ["fix"]}
    try:
        with _session(SessionLocal) as db:
            user, workspace, task = _seed_diagnosis_task(
                db,
                workspace_id="ws-summary-fork",
                task_id="task-summary-fork",
            )
            task.session_id = "source-session"
            task.project_path = str(tmp_path)
            if managed:
                workspace.project_path = "/node/workspaces/example"
                task.task_meta_json = {**task.task_meta_json, "workspace_host": {"node_id": "test-node"}}
            db.commit()
            summary = ai_store.create_diagnosis_summary_job(
                db,
                workspace_id=workspace.id,
                task_id=task.id,
                creator_id=user.id,
            )
            summary_id = summary.id

        async def _fake_run(prompt, project_path, **kwargs):
            assert project_path == str(tmp_path)
            captured.update(kwargs)
            from app.agents.domain_tools.invocation import active_domain_run

            run = active_domain_run.get()
            if managed:
                assert run.managed_tools["directory"] == "/node/preview"
            else:
                await run.invoke(run.tool.name, submission, "one")
            return {"text": "Submitted", "session_id": "forked-session"}

        async def _fake_fork(*_args, **_kwargs):
            assert not managed, "The managed binder owns the fork"
            return "forked-session"

        def _call_node(operation, **payload):
            operations.append((operation, payload["preview_id"]))
            if operation == "workspace.preview_prepare":
                assert payload["tool_kind"] == "diagnosis"
                assert payload["workspace_path"] == "/node/workspaces/example"
                assert payload["repositories"] == []
                return {"path": "/node/preview", "binding": {}}
            if operation == "workspace.preview_result":
                return submission
            assert operation == "workspace.preview_release"
            return None

        async def _ignore_broadcast(*_args, **_kwargs):
            return None

        patch_ai_job_db(monkeypatch, SessionLocal)
        monkeypatch.setattr(diagnosis_result_service, "SessionLocal", SessionLocal)
        monkeypatch.setattr(ai_diagnosis_summary, "resolve_task_backend", lambda *_args: "opencode")
        monkeypatch.setattr(ai_diagnosis_summary, "backend_supports_fork", lambda *_args: True)
        monkeypatch.setattr(ai_diagnosis_summary, "fork_session_for_backend", _fake_fork)
        if managed:
            monkeypatch.setattr(settings, "WORKSPACE_HOST_MODE", "remote")
            monkeypatch.setattr(ai_diagnosis_summary.workspace_host, "call", _call_node)
        monkeypatch.setattr(ai_provider_turn, "run_cli_single_turn", _fake_run)
        monkeypatch.setattr(ai_publishing, "broadcast_job_payload", _ignore_broadcast)
        asyncio.run(ai_diagnosis_summary.execute_diagnosis_summary_job(summary_id))

        assert captured["session_id"] == ("source-session" if managed else "forked-session")
        assert captured["fork_session"] is False
        assert captured["permission_mode"] == "read-only"
        if managed:
            assert [name for name, _ in operations] == [
                "workspace.preview_prepare",
                "workspace.preview_result",
                "workspace.preview_release",
            ]
            assert len({preview_id for _, preview_id in operations}) == 1
    finally:
        engine.dispose()


def test_diagnosis_summary_rejected_for_development_task():
    engine, SessionLocal = _build_db()
    try:
        with _session(SessionLocal) as db:
            user, workspace, task = _seed_workspace(db, workspace_id="ws-summary-dev", task_id="task-summary-dev")
            task.task_type = TaskType.DEVELOPMENT.value
            db.commit()
        client = TestClient(_build_app(SessionLocal, user))
        resp = client.post(f"/api/workspaces/{workspace.id}/tasks/{task.id}/diagnosis-summary")
        assert resp.status_code == 403
    finally:
        engine.dispose()
