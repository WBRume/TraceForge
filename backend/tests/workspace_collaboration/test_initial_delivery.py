import pytest

from app.domains.task.models.task import TaskStatus
from app.domains.workspace_collaboration import initial_delivery, service
from app.domains.workspace_collaboration.models import CollaborationState
from tests.workspace_collaboration.test_service import acknowledge, enable_request, enabled
from tests.workspace_collaboration.test_service import environment as repository_environment

environment = repository_environment


def test_enable_rejects_preparing_input_before_it_changes_collaboration(environment):
    from app.domains.task.services import chat_submission_service

    db, task, _ = environment
    task.status = TaskStatus.ROUND_COMPLETED
    db.commit()
    receipt = chat_submission_service._accept_sync(db, task.id, "u", "before-enable", "Continue", {})
    db.commit()

    with pytest.raises(service.CollaborationError) as error:
        enabled(environment)
    assert error.value.code == "WRITER_ACTIVE"
    db.rollback()
    assert db.get(CollaborationState, task.id) is None
    assert chat_submission_service._load_preparation(db, receipt["id"]) is not None
    assert receipt["id"] in chat_submission_service._reconcile_sync(db, task.id)


def test_full_receipts_and_idempotent_enable(environment):
    db, task, _ = environment
    state = enabled(environment)
    again = service.enable(db, task, "u", enable_request(db, task))
    assert again["snapshot_id"] == state["snapshot_id"]
    assert again["initial_delivery"] == state["initial_delivery"]
    assert initial_delivery.read(db, task.id, state["snapshot_id"]) == state["initial_delivery"]
    assert all(
        not repo["files"] and not repo["deleted"] for repo in again["initial_delivery"]["target"]["repositories"]
    )
    with pytest.raises(service.CollaborationError, match="exactly one"):
        acknowledge(environment, state, repository_results=[{"task_repository_id": "api", "status": "ALIGNED"}])


def test_enable_requires_exact_commits_before_establishing_a_binding(environment):
    db, task, _ = environment
    request = enable_request(db, task)
    request.checkout[0].base_commit_sha = "f" * 40
    with pytest.raises(service.CollaborationError) as error:
        service.enable(db, task, "u", request)
    assert error.value.code == "CHECKOUT_BASE_MISMATCH"
    assert db.get(CollaborationState, task.id) is None
