import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domains.ai.models.ai_job import AiJobChannel, AiJobStatus
from app.domains.ai.services.jobs import constants, store
from app.domains.task.models.chat import ChatMessage
from app.domains.task.models.session_turn import (
    TaskSessionOperation,
    TaskSessionOperationStatus,
    TaskSessionTurn,
    TaskSessionTurnStatus,
)
from app.domains.task.models.task import TaskStatus
from app.domains.task.services import task_session_service as service
from app.domains.websocket.ws import public_share_manager
from app.workspace_host import maintenance
from tests.task.test_task_session_interrupt_resume import _build_session, _seed_task


@pytest.fixture
def undo_db():
    factory = _build_session()
    with factory() as db:
        task, job = _seed_task(db, job_status=AiJobStatus.INTERRUPTED)
        task.session_id, task.session_generation, task.session_revision = "session-1", 1, 0
        message = ChatMessage(
            id="message-1",
            task_id=task.id,
            workspace_id=task.workspace_id,
            creator_id="user-1",
            role="user",
            content="change",
            session_generation=1,
        )
        turn = TaskSessionTurn(
            id="turn-1",
            task_id=task.id,
            workspace_id=task.workspace_id,
            user_message_id=message.id,
            ai_job_id=job.id,
            session_generation=1,
            session_revision=0,
            turn_index=1,
            provider="opencode",
            provider_session_id="session-1",
            checkpoint_path="/test/checkpoint",
            status=TaskSessionTurnStatus.ACTIVE,
        )
        job.session_turn_id, job.session_generation, job.session_revision = turn.id, 1, 0
        job.provider_execution_json = {
            "version": 1,
            "session_id": "session-1",
            "prompt_id": "msg-owned",
            "deadline": time.time() + 300,
            "phase": "submitted",
        }
        message.session_turn_id = turn.id
        db.add_all([message, turn])
        db.commit()
        yield db, task, job, turn
    factory.kw["bind"].dispose()


def prepare(db, operation_id="same-undo"):
    return service._prepare_undo_sync(
        db, task_id="task-1", message_id="message-1", actor_user_id="user-1", operation_id=operation_id
    )


@pytest.mark.parametrize(
    "kind",
    [constants.JOB_KIND_THREAD_AI_REPLY, constants.JOB_KIND_RESOLUTION_PROPOSAL, constants.JOB_KIND_RESOLUTION_REWRITE],
)
def test_finished_task_with_active_asset_thread_cannot_hibernate(undo_db, kind):
    db, task, old_job, _turn = undo_db
    task.status = TaskStatus.COMPLETED
    task.task_meta_json = {
        "workspace_host": {"path_style": "posix", "node_id": "node", "data_root": "/data", "strategy": "worktree"}
    }
    old_job.status = AiJobStatus.SUCCESS
    db.flush()
    assert maintenance._eligible(db, task.id)[2] is True
    job = store.create_asset_thread_job(
        db,
        workspace_id=task.workspace_id,
        task_id=task.id,
        asset_id="asset-1",
        thread_id="thread-1",
        creator_id="user-1",
        prompt_text=None,
        job_kind=kind,
    )
    assert job.task_id == task.id and job.channel == AiJobChannel.ASSET_THREAD
    assert maintenance._eligible(db, task.id) is None
    for status in (AiJobStatus.RUNNING, AiJobStatus.TERMINATING, AiJobStatus.ORPHANED):
        job.status = status
        db.flush()
        assert maintenance._eligible(db, task.id) is None
    job.status = AiJobStatus.SUCCESS
    db.flush()
    assert maintenance._eligible(db, task.id)[2] is True


def test_interrupted_turn_uses_durable_input_boundary_before_fencing(undo_db):
    db, task, job, turn = undo_db
    context = prepare(db)
    assert context["target"].provider_message_ids_json["provider_user_message_id"] == "msg-owned"
    assert context["target"].provider_message_ids_json["provider_message_ids"] == ["msg-owned"]
    assert turn.operation_id == "same-undo"
    assert task.session_revision == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("session_id", "other-session"),
        ("session_turn_id", "other-turn"),
        ("session_generation", 2),
        ("task_id", "other-task"),
        ("session_revision", 4),
    ],
)
def test_unrelated_checkpoint_is_rejected_without_changing_state(undo_db, field, value):
    db, task, job, turn = undo_db
    setattr(job, field, value)
    db.commit()
    with pytest.raises(service.TaskSessionUndoError) as error:
        prepare(db)
    assert error.value.code == "UNDO_PROVIDER_BOUNDARY_MISSING"
    assert task.session_revision == 0
    assert turn.status == TaskSessionTurnStatus.ACTIVE
    assert db.query(TaskSessionOperation).count() == 0


@pytest.mark.parametrize("failed", [True, False])
def test_same_failed_or_interrupted_operation_can_resume_without_new_operation(undo_db, failed):
    db, task, job, turn = undo_db
    first = prepare(db)
    if failed:
        service._fail_undo_sync(db, task_id=task.id, operation_id="same-undo")
    with pytest.raises(service.TaskSessionUndoError) as error:
        prepare(db, "unrelated-undo")
    assert error.value.code == "UNDO_RECOVERY_REQUIRED"
    second = prepare(db)
    assert second["recovering"] is True
    assert second["current_backup"] != first["current_backup"]
    assert second["target"].provider_message_ids_json == first["target"].provider_message_ids_json
    assert db.query(TaskSessionOperation).count() == 1


@pytest.mark.parametrize("failed", [False, True])
def test_history_exposes_same_recovery_operation_after_reload(undo_db, failed):
    from app.domains.task.services.conversation.history import get_task_history

    db, task, job, turn = undo_db
    prepare(db)
    if failed:
        service._fail_undo_sync(db, task_id=task.id, operation_id="same-undo")
    db.expire_all()
    message = get_task_history(db, task.id, task.workspace_id)["messages"][0]
    assert message["can_undo"] is True
    assert message["undo_operation_id"] == "same-undo"
    # A suffix turn is not a valid recovery target even if it shares the operation.
    operation = db.query(TaskSessionOperation).one()
    operation.target_turn_id = None
    db.commit()
    message = get_task_history(db, task.id, task.workspace_id)["messages"][0]
    assert message["can_undo"] is False
    assert message["undo_operation_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("already_reverted", [False, True])
async def test_recovery_reverts_exact_input_or_verifies_already_removed(monkeypatch, already_reverted):
    adapter = SimpleNamespace(
        wait_until_idle=AsyncMock(), revert_message=AsyncMock(return_value=True), close=AsyncMock()
    )
    prefix = [{"id": "msg-kept", "type": "user"}]
    adapter.list_messages = AsyncMock(
        side_effect=[prefix if already_reverted else [*prefix, {"id": "msg-owned"}], prefix]
    )
    monkeypatch.setattr("app.domains.local_resource.service.provider_for_task", lambda task_id: adapter)
    turn = SimpleNamespace(
        id="turn",
        provider="opencode",
        provider_session_id="session",
        provider_message_ids_json={"provider_user_message_id": "msg-owned", "provider_message_ids": ["msg-owned"]},
    )
    await service._restore_provider_for_suffix(
        SimpleNamespace(id="task", session_id="session"), turn, [turn], recovering=True
    )
    if already_reverted:
        adapter.revert_message.assert_not_awaited()
        adapter.list_messages.assert_awaited_once_with("session")
    else:
        adapter.revert_message.assert_awaited_once_with("session", "msg-owned")
    adapter.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_opencode_undo_verifies_top_level_message_ids_after_revert(monkeypatch):
    adapter = SimpleNamespace(
        wait_until_idle=AsyncMock(),
        revert_message=AsyncMock(return_value=True),
        list_messages=AsyncMock(return_value=[{"id": "msg-owned", "type": "user"}]),
        close=AsyncMock(),
    )
    monkeypatch.setattr("app.domains.local_resource.service.provider_for_task", lambda task_id: adapter)
    turn = SimpleNamespace(
        id="turn",
        provider="opencode",
        provider_session_id="session",
        provider_message_ids_json={"provider_user_message_id": "msg-owned"},
    )
    with pytest.raises(service.TaskSessionUndoError) as error:
        await service._restore_provider_for_suffix(SimpleNamespace(id="task", session_id="session"), turn, [turn])
    assert error.value.code == "UNDO_PROVIDER_VERIFY_FAILED"
    adapter.list_messages.assert_awaited_once_with("session")
    adapter.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_file_restore_failure_then_same_operation_retry_finishes(undo_db, monkeypatch):
    db, task, job, turn = undo_db

    @asynccontextmanager
    async def lock(*args, **kwargs):
        yield

    monkeypatch.setattr(service, "get_lock_provider", AsyncMock(return_value=SimpleNamespace(backend_name="redis")))
    monkeypatch.setattr(service, "lock_task", lock)
    monkeypatch.setattr(service, "_stop_engine_and_wait", AsyncMock(return_value=True))
    monkeypatch.setattr(service.skill_runtime_trace_service, "wait_for_pending_writes", AsyncMock())
    snapshots = service.task_session_snapshot_service
    for method in ["backup_current_provider", "restore_provider_backup", "cleanup_checkpoint"]:
        monkeypatch.setattr(snapshots, method, AsyncMock())
    monkeypatch.setattr(snapshots, "checkpoint_exists", AsyncMock(return_value=False))
    restore = AsyncMock(side_effect=[OSError("disk temporarily unavailable"), None])
    monkeypatch.setattr(snapshots, "restore_worktree", restore)
    provider = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "_restore_provider_for_suffix", provider)
    monkeypatch.setattr(service.manager, "send_message_to_room", AsyncMock())
    public_share = AsyncMock()
    monkeypatch.setattr(public_share_manager, "notify_task_shares_history_changed", public_share)
    kwargs = {"task_id": "task-1", "message_id": "message-1", "actor_user_id": "user-1", "operation_id": "same-undo"}
    with pytest.raises(service.TaskSessionUndoError):
        await service.undo_task_message(db, **kwargs)
    public_share.assert_not_awaited()
    result = await service.undo_task_message(db, **kwargs)
    assert result["status"] == "REVERTED"
    db.expire_all()
    assert db.query(TaskSessionOperation).one().status == TaskSessionOperationStatus.REVERTED
    assert db.get(TaskSessionTurn, "turn-1").status == TaskSessionTurnStatus.REVERTED
    assert db.get(ChatMessage, "message-1") is None
    assert provider.await_args_list[1].kwargs["recovering"] is True
    assert restore.await_args_list[0].args[2] != restore.await_args_list[1].args[2]
    duplicate = await service.undo_task_message(db, **kwargs)
    assert duplicate == result
    public_share.assert_awaited_once_with(task.id)
    assert provider.await_count == 2
    assert restore.await_count == 2


@pytest.mark.asyncio
async def test_managed_undo_restores_before_provider_and_fences_ambiguous_revert(undo_db, monkeypatch):
    db, task, _job, turn = undo_db
    task.task_meta_json = {
        "workspace_host": {"path_style": "posix", "node_id": "node", "data_root": "/data", "strategy": "worktree"}
    }
    turn.checkpoint_path = "/data/snapshots/workspace/task/turn-1"
    db.commit()

    @asynccontextmanager
    async def lock(*args, **kwargs):
        yield

    monkeypatch.setattr(service, "get_lock_provider", AsyncMock(return_value=SimpleNamespace(backend_name="redis")))
    monkeypatch.setattr(service, "lock_task", lock)
    monkeypatch.setattr(service, "_stop_engine_and_wait", AsyncMock(return_value=True))
    monkeypatch.setattr(service.skill_runtime_trace_service, "wait_for_pending_writes", AsyncMock())
    node = AsyncMock(side_effect=[True, None])
    monkeypatch.setattr(service, "run_git_job", node)
    provider = AsyncMock(side_effect=[TimeoutError("revert acknowledgement lost"), None])
    monkeypatch.setattr(service, "_restore_provider_for_suffix", provider)
    monkeypatch.setattr(service.manager, "send_message_to_room", AsyncMock())
    public_share = AsyncMock()
    monkeypatch.setattr(public_share_manager, "notify_task_shares_history_changed", public_share)
    kwargs = {
        "task_id": task.id,
        "message_id": "message-1",
        "actor_user_id": "user-1",
        "operation_id": "hosted",
        "defer_finalization": True,
    }
    with pytest.raises(service.TaskSessionUndoError, match="撤回尚未完成"):
        await service.undo_task_message(db, **kwargs)
    public_share.assert_not_awaited()
    operation = db.query(TaskSessionOperation).one()
    assert operation.phase == "REVERTING_PROVIDER"
    assert "\\" not in operation.current_state_backup_path
    assert [call.kwargs["action"] for call in node.await_args_list] == ["exists", "restore"]

    assert (await service.undo_task_message(db, **kwargs))["status"] == "REVERTED"
    public_share.assert_awaited_once_with(task.id)
    assert node.await_count == 2
    assert provider.await_args_list[1].kwargs["recovering"] is True
