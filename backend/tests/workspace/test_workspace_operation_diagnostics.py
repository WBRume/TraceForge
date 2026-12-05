import time
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import settings
from app.core import git_progress, workspace_output
from app.core.git_failures import failure_code, redact
from app.domains.task.services.git_worktree_service import GitWorktreeError
from app.domains.workflow.services import workspace_failure
from app.workspace_host import api, client
from app.workspace_host.layout import Layout


@pytest.mark.parametrize(
    ("status", "code", "seconds"),
    [
        ("PENDING", "WORKSPACE_AGENT_REPLY_TIMEOUT", 285),
        ("FAILED", "GIT_CLONE_TIMEOUT", 900),
        ("COMPLETED", None, None),
    ],
)
def test_read_timeout_checks_same_receipt_and_preserves_confirmed_git_failure(monkeypatch, status, code, seconds):
    operation = str(uuid4())
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            raise httpx.ReadTimeout("read expired", request=request)
        return httpx.Response(
            200,
            json={
                "status": status,
                "failure": {
                    "code": "GIT_CLONE_TIMEOUT",
                    "message": "clone timed out",
                    "operation_id": operation,
                    "timeout_seconds": 900,
                    "status_code": 504,
                },
                "result": ["ready"],
            },
        )

    with httpx.Client(base_url="http://node.test", transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(client, "_configured_http", lambda: http)
        monkeypatch.setattr(settings, "WORKSPACE_AGENT_TIMEOUT_SECONDS", 300)
        payload = {"operation_id": operation}
        if code:
            with pytest.raises(GitWorktreeError) as failure:
                client._request("POST", "v1/operations", payload)
            assert failure.value.code == code
            assert failure.value.operation_id == operation
            assert failure.value.timeout_seconds == pytest.approx(seconds, abs=0.2)
        else:
            assert client._request("POST", "v1/operations", payload) == {"result": ["ready"]}
    assert calls == [("POST", "/v1/operations"), ("GET", f"/v1/operations/{operation}")]


@pytest.mark.parametrize(
    ("error_type", "code"),
    [(httpx.ConnectTimeout, "WORKSPACE_AGENT_CONNECT_TIMEOUT"), (httpx.ConnectError, "WORKSPACE_AGENT_UNREACHABLE")],
)
def test_connect_failure_does_not_produce_pending_receipt(monkeypatch, error_type, code):
    calls = []

    def respond(request):
        calls.append(request.method)
        raise error_type("could not connect", request=request)

    with httpx.Client(base_url="http://node.test", transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(client, "_configured_http", lambda: http)
        with pytest.raises(GitWorktreeError) as failure:
            client._request("POST", "v1/operations", {"operation_id": str(uuid4())})
    assert failure.value.code == code
    assert failure.value.operation_id is None
    assert calls == ["POST", "POST"]


def test_same_operation_lock_timeout_leaves_original_receipt_pending(tmp_path, monkeypatch):
    layout = Layout(str(tmp_path.resolve()))
    host = SimpleNamespace(node_id="test-node", layout=layout)
    operation = api.Operation(operation_id=uuid4(), name="workspace.prepare_batch", node_id=host.node_id, payload={})

    def busy(*_, **__):
        raise GitWorktreeError("busy", status_code=503, code="WORKSPACE_RESOURCE_BUSY", timeout_seconds=300)

    monkeypatch.setattr(layout, "operation_lock", busy)
    with pytest.raises(HTTPException) as failure:
        api._execute(host, operation)
    assert failure.value.detail["code"] == "WORKSPACE_OPERATION_UNCONFIRMED"
    assert failure.value.detail["operation_id"] == str(operation.operation_id)


def test_agent_persists_terminal_failure_after_response_disconnect(tmp_path, monkeypatch):
    host = SimpleNamespace(node_id="test-node", layout=Layout(str(tmp_path.resolve())))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(host=host)))
    operation = api.Operation(operation_id=uuid4(), name="workspace.prepare_batch", node_id=host.node_id, payload={})
    calls = []

    def execute(*_):
        calls.append(1)
        raise GitWorktreeError(
            "git clone timeout", status_code=504, code="GIT_CLONE_TIMEOUT", timeout_seconds=900, repository="dsh"
        )

    monkeypatch.setattr(api, "dispatch", execute)
    for _ in range(2):
        with pytest.raises(HTTPException) as failure:
            api._execute(host, operation)
        assert failure.value.detail["repository"] == "dsh"
        assert failure.value.status_code == 504
    reply = api.operation_status(operation.operation_id, request)
    assert reply["status"] == "FAILED"
    assert reply["failure"]["timeout_seconds"] == 900
    assert reply["failure"]["code"] == "GIT_CLONE_TIMEOUT"
    assert calls == [1]


def test_remote_preparation_output_stop_and_replay_are_independent(tmp_path, monkeypatch):
    host = SimpleNamespace(node_id="node", layout=Layout(str(tmp_path.resolve())), pool=False)
    monkeypatch.setattr(api, "local_host", lambda: host)
    monkeypatch.setattr(settings, "WORKSPACE_AGENT_TOKEN", SecretStr("test-token"))
    monkeypatch.setattr(workspace_output, "_redis", lambda: False)
    entered = Event()
    calls = []

    def run(*_):
        calls.append(1)
        activity = git_progress.current()
        activity.repository(1, 1, "remote-repo", "https://example.com/git", "main")
        activity.announce("Receiving objects: 1% (1/100)")
        entered.set()
        while True:
            activity.checkpoint()
            time.sleep(0.05)

    monkeypatch.setattr(api, "dispatch", run)
    operation_id = str(uuid4())
    payload = {"operation_id": operation_id, "node_id": "node", "name": "workspace.prepare_batch", "payload": {}}
    collection = "/v1/workspace-preparations"
    resource = f"{collection}/{operation_id}"
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(api.app, headers=headers) as http:
        assert http.post(collection, json=payload).status_code == 202
        assert entered.wait(5)
        active = http.get(resource).json()
        assert active == {"status": "ACTIVE", "repository": [1, 1, "remote-repo", "main"]}
        assert "Receiving objects: 1% (1/100)" in http.get(f"{resource}/output").json()["lines"]
        assert http.delete(resource).status_code == 200
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and http.get(resource).json()["status"] == "ACTIVE":
            time.sleep(0.05)
        assert http.get(resource).json()["status"] == "CANCELLED"
        assert http.get(f"/v1/operations/{operation_id}").json()["status"] == "CANCELLED"
        assert http.post(collection, json=payload).json()["status"] == "CANCELLED"
        assert http.get(f"{resource}/output").json()["lines"][-1] == "Workspace preparation stopped."
        assert calls == [1]


@pytest.mark.parametrize(
    ("detail", "code"),
    [
        ("Authentication failed", "GIT_AUTH_FAILED"),
        ("couldn't find remote ref refs/heads/master", "GIT_REF_NOT_FOUND"),
        ("Repository not found", "GIT_REPOSITORY_NOT_FOUND"),
        ("unable to access: Could not resolve host", "GIT_REMOTE_UNREACHABLE"),
        ("fatal: No space left on device", "WORKSPACE_DISK_FULL"),
    ],
)
def test_git_diagnostics_classify_actual_git_output(detail, code):
    assert failure_code(detail) == code


def test_historical_pending_receipt_resolves_to_confirmation_without_guessing_timeout():
    operation = str(uuid4())
    result = {
        "repositories": [{"repo_name": "dsh", "branch_name": "master"}],
        "repository_materialization": {"repositories": [{"repo_name": "dsh", "state": "FAILED"}]},
    }
    issue = workspace_failure.from_job(
        result, f"dsh: 工作区操作结果待确认，请继续同一操作（{operation}）。", stage="FAILED"
    )
    assert issue.operation_id == operation
    assert issue.code == "WORKSPACE_OPERATION_UNCONFIRMED"
    assert issue.stage == "MATERIALIZE_REPOS"
    assert (issue.repository, issue.branch) == ("dsh", "master")
    assert issue.timeout_seconds is None
    assert "secret" not in redact("fatal: https://alice:secret@example.test/repo?token=secret")
