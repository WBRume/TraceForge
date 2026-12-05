"""Real clones, readiness visibility, partial failures and retry recovery."""

import asyncio
import subprocess
import time
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy.orm import sessionmaker

from app.core import git_progress, workspace_output
from app.domains.ai.models.ai_job import AiJobStatus
from app.domains.ai.models.job_history import JobEvent
from app.domains.ai.services import queue_service
from app.domains.auth.models.user import User, Workspace
from app.domains.management.models.management import SddManagementRepository
from app.domains.task.services import git_worktree_service as git
from app.domains.workflow.models.provision_job import ProvisionJobStatus, ProvisionJobType
from app.domains.workflow.services import provision_job_service as provision
from app.domains.workspace.models.workspace_repository import WorkspaceRepositoryState
from app.domains.workspace.services import workspace_service
from app.workspace_host import client as workspace_host
from tests.ai.jobs.domain_job_test_utils import run_provision_job


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def workspace_job(db, tmp_path, monkeypatch):
    user = User(id="creator", email="creator@example.com", hashed_password="x", display_name="Creator")
    db.add(user)
    for index in range(2):
        source = tmp_path / f"source-{index}"
        source.mkdir()
        _git(source, "init", "-b", "main")
        _git(source, "config", "user.email", "git@example.com")
        _git(source, "config", "user.name", "Git test")
        (source / "code.txt").write_text("main", encoding="utf-8")
        _git(source, "add", ".")
        _git(source, "commit", "-m", "main")
        _git(source, "checkout", "-b", "feature/selected")
        (source / "code.txt").write_text("selected", encoding="utf-8")
        _git(source, "commit", "-am", "selected")
        _git(source, "tag", "v1")
        _git(source, "checkout", "main")
        db.add(
            SddManagementRepository(
                id=f"repo-{index}",
                name=f"repo-{index}",
                git_url=str(source),
                repo_type="CUSTOM",
                default_branch="main",
            )
        )
    db.commit()
    monkeypatch.setattr(provision, "SessionLocal", sessionmaker(bind=db.get_bind(), autoflush=False))
    job = provision.create_job(
        db,
        job_type=ProvisionJobType.CREATE_WORKSPACE,
        creator_id=user.id,
        context_json={
            "name": "Two repos",
            "project_path": str(tmp_path / "workspace"),
            "project_name": "Project",
            "product_name": "Product",
            "repositories": [
                {"repository_id": f"repo-{index}", "branch_name": "feature/selected"} for index in range(2)
            ],
        },
    )
    return user, job


@pytest.mark.parametrize("failed_repos", [{"repo-1"}, {"repo-0", "repo-1"}, set()])
def test_workspace_published_only_after_all_clones_succeed(db, workspace_job, monkeypatch, failed_repos):
    user, job = workspace_job
    prepare = git.prepare_workspace_repository
    progress = []
    real_progress = provision.mark_progress

    def observe_progress(job_id, **kwargs):
        progress.append(kwargs)
        real_progress(job_id, **kwargs)

    def prepare_or_fail(repo_url, base_dir, branch_name, **kwargs):
        # Polling during either clone must never publish this workspace.
        assert workspace_service.list_user_workspaces(db, user) == []
        assert workspace_service.list_user_workspace_summaries(db, user) == []
        if Path(base_dir).name in failed_repos:
            raise git.GitWorktreeError("Git command timed out after 180s")
        return prepare(repo_url, base_dir, branch_name, **kwargs)

    monkeypatch.setattr(git, "prepare_workspace_repository", prepare_or_fail)
    monkeypatch.setattr(provision, "mark_progress", observe_progress)
    asyncio.run(run_provision_job(provision, job.id))
    db.refresh(job)
    workspace_id = job.workspace_id
    assert workspace_id
    assert any("1/2: repo-0" in item["message"] for item in progress)
    assert any("2/2: repo-1" in item["message"] and item["progress"] > 40 for item in progress)

    if failed_repos:
        assert job.status == ProvisionJobStatus.FAILED
        failure = provision.serialize_job(job)["failure"]
        assert failure["code"] == "GIT_OPERATION_TIMEOUT"
        assert failure["timeout_seconds"] == 180
        assert failure["stage"] == "MATERIALIZE_REPOS"
        assert workspace_service.list_user_workspaces(db, user) == []
        assert workspace_service.list_user_workspace_summaries(db, user) == []
        outcomes = job.result_json["repository_materialization"]["repositories"]
        assert {r["repo_name"] for r in outcomes if r["state"] == "FAILED"} == failed_repos
        # Retry reuses the original workspace and safely keeps successful clones.
        job = provision.retry_job(db, source_job=job, creator_id=user.id)
        monkeypatch.setattr(git, "prepare_workspace_repository", prepare)
        asyncio.run(run_provision_job(provision, job.id))
        db.refresh(job)

    assert job.status == ProvisionJobStatus.SUCCESS
    assert job.workspace_id == workspace_id
    assert db.query(Workspace).count() == 1
    assert [w.id for w in workspace_service.list_user_workspaces(db, user)] == [workspace_id]
    assert [w["id"] for w in workspace_service.list_user_workspace_summaries(db, user)] == [workspace_id]
    for row in job.result_json["repositories"]:
        assert row["state"] == "READY"
        assert row["base_commit_sha"] == _git(Path(row["base_dir"]), "rev-parse", "HEAD")
        assert (Path(row["base_dir"]) / "code.txt").read_text() == "selected"


@pytest.mark.parametrize("batch_fails", [False, True])
def test_hosted_workspace_progress_waits_for_repository_batch(db, workspace_job, monkeypatch, batch_fails):
    user, job = workspace_job
    profile = {"node_id": "test-host", "strategy": "xfs_reflink", "data_root": "/workspace-data", "path_style": "posix"}
    job.context_json = {**job.context_json, "project_path": "/workspace-data/workspaces/two-repos"}
    db.commit()
    monkeypatch.setattr(workspace_host, "current_profile", lambda: profile)

    def prepare_batch(action, **kwargs):
        assert action == "workspace.prepare_batch"
        assert len(kwargs["repositories"]) == 2
        with provision.SessionLocal() as read_db:
            snapshot = provision.get_job(read_db, job.id)
            assert snapshot.status == ProvisionJobStatus.RUNNING
            assert snapshot.stage == "MATERIALIZE_REPOS"
            assert snapshot.progress == 40
            assert snapshot.execution.completion_json is None
            workspace = read_db.get(Workspace, snapshot.workspace_id)
            assert len(workspace.repositories) == 2
            assert all(
                row.base_dir is None and row.state == WorkspaceRepositoryState.PENDING for row in workspace.repositories
            )
        if batch_fails:
            raise git.GitWorktreeError(
                "Repository fixture is unavailable", code="GIT_REMOTE_UNREACHABLE", repository="repo-1"
            )
        return [
            {"relative": row["relative"], "sha": str(index) * 40} for index, row in enumerate(kwargs["repositories"], 1)
        ]

    monkeypatch.setattr(workspace_host, "call", prepare_batch)
    asyncio.run(run_provision_job(provision, job.id))
    db.refresh(job)
    history = db.query(JobEvent).filter_by(job_id=job.id).order_by(JobEvent.version).all()
    snapshots = [entry.payload_json for entry in history]
    progress = [snapshot["progress"] for snapshot in snapshots]
    assert progress == sorted(progress)
    assert all(value < 100 for value in progress[:-1])
    if batch_fails:
        assert job.status == ProvisionJobStatus.FAILED
        assert job.stage == "FAILED"
        assert job.progress == 40
        assert provision.serialize_job(job)["failure"]["repository"] == "repo-1"
        assert provision.serialize_job(job)["failure"]["code"] == "GIT_REMOTE_UNREACHABLE"
        assert not any(snapshot["stage"] == "RESULT_COMMITTED" for snapshot in snapshots)
        assert workspace_service.list_user_workspaces(db, user) == []
    else:
        assert job.status == ProvisionJobStatus.SUCCESS
        assert job.progress == 100
        assert any(snapshot["stage"] == "RESULT_COMMITTED" and snapshot["progress"] == 95 for snapshot in snapshots)
        assert [workspace.id for workspace in workspace_service.list_user_workspaces(db, user)] == [job.workspace_id]
        assert all(repository["state"] == "READY" for repository in job.result_json["repositories"])


def test_old_false_success_is_hidden_by_repository_state(db, workspace_job):
    user, job = workspace_job
    result = provision._create_workspace_sync(job_id=job.id, creator_id=user.id, context=job.context_json)
    workspace = db.get(Workspace, result["workspace_id"])
    for row in workspace.repositories:
        row.state = WorkspaceRepositoryState.FAILED
    job.execution.status = ProvisionJobStatus.SUCCESS
    db.commit()
    assert workspace_service.list_user_workspaces(db, user) == []
    assert workspace_service.list_user_workspace_summaries(db, user) == []


def test_legacy_workspace_without_job_remains_visible(db, workspace_job):
    user, _ = workspace_job
    workspace = workspace_service.create_workspace(db, user, "Legacy workspace")
    assert [w.id for w in workspace_service.list_user_workspaces(db, user)] == [workspace.id]


def test_stop_cancels_local_workspace_and_keeps_preexisting_files(db, workspace_job, monkeypatch):
    user, job = workspace_job
    root = Path(job.context_json["project_path"])
    root.mkdir()
    sentinel = root / "keep.txt"
    sentinel.write_text("private", encoding="utf-8")
    entered = Event()
    monkeypatch.setattr(workspace_output, "_redis", lambda: False)
    real_prepare = git.prepare_workspace_repository

    def pause_second(repo_url, base_dir, branch, **kwargs):
        if Path(base_dir).name == "repo-0":
            return real_prepare(repo_url, base_dir, branch, **kwargs)
        Path(base_dir).mkdir()
        activity = git_progress.current()
        activity.announce("Receiving objects: 1% (1/100)")
        entered.set()
        while True:
            activity.checkpoint()
            time.sleep(0.1)

    monkeypatch.setattr(git, "prepare_workspace_repository", pause_second)
    job_id, user_id = job.id, user.id

    async def stop():
        run = asyncio.create_task(run_provision_job(provision, job_id))
        assert await asyncio.to_thread(entered.wait, 10)
        with provision.SessionLocal() as session:
            item = queue_service.get_queue_job(session, source="provision", job_id=job_id, user_id=user_id)
            before = session.query(JobEvent).filter_by(job_id=job_id).count()
            output = queue_service.get_workspace_output(
                session, source="provision", job_id=job_id, user_id=user_id, after=""
            )
            assert any("Receiving objects" in line for line in output.lines)
            unchanged = queue_service.get_workspace_output(
                session, source="provision", job_id=job_id, user_id=user_id, after=output.revision
            )
            assert unchanged.lines is None
            with pytest.raises(LookupError):
                queue_service.get_workspace_output(
                    session, source="provision", job_id=job_id, user_id="other", after=""
                )
            assert session.query(JobEvent).filter_by(job_id=job_id).count() == before
            assert item.actions.can_stop
            queue_service.stop_queue_job(
                session, source="provision", job_id=job_id, user_id=user_id, expected_version=item.version
            )
        await asyncio.wait_for(run, 10)

    asyncio.run(stop())
    db.expire_all()
    assert job.status == AiJobStatus.CANCELLED
    assert job.workspace_id is None
    assert db.query(Workspace).count() == 0
    assert list(root.iterdir()) == [sentinel]
    assert not list(root.parent.glob(".tolfane-provision-*"))


def test_uncertain_hosted_workspace_retry_uses_same_operation_and_workspace(db, workspace_job, monkeypatch):
    from uuid import NAMESPACE_URL, uuid5

    user, job = workspace_job
    profile = {"node_id": "test-host", "strategy": "xfs_reflink", "data_root": "/workspace-data", "path_style": "posix"}
    job.context_json = {**job.context_json, "project_path": "/workspace-data/workspaces/two-repos"}
    db.commit()
    monkeypatch.setattr(workspace_host, "current_profile", lambda: profile)
    keys = []

    def prepare(action, **kwargs):
        keys.append((kwargs["workspace_id"], kwargs["operation_key"]))
        operation_id = str(uuid5(NAMESPACE_URL, f"workspace:{action}:{kwargs['operation_key']}"))
        if len(keys) == 1:
            raise git.GitWorktreeError(
                "API wait expired",
                code="WORKSPACE_AGENT_REPLY_TIMEOUT",
                operation_id=operation_id,
                timeout_seconds=285,
                status_code=504,
            )
        if len(keys) == 2:
            raise git.GitWorktreeError("Node disconnected", code="WORKSPACE_AGENT_UNREACHABLE", status_code=503)
        if len(keys) == 3:
            raise git.GitWorktreeError(
                "Clone timed out", code="GIT_CLONE_TIMEOUT", operation_id=operation_id, timeout_seconds=900
            )
        return [{"relative": repo["relative"], "sha": "a" * 40} for repo in kwargs["repositories"]]

    monkeypatch.setattr(workspace_host, "call", prepare)
    asyncio.run(run_provision_job(provision, job.id))
    db.refresh(job)
    assert job.status == ProvisionJobStatus.FAILED
    assert provision.serialize_job(job)["failure"]["code"] == "WORKSPACE_AGENT_REPLY_TIMEOUT"
    retry = job
    for code in ("WORKSPACE_AGENT_UNREACHABLE", "GIT_CLONE_TIMEOUT"):
        retry = provision.retry_job(db, source_job=retry, creator_id=user.id)
        asyncio.run(run_provision_job(provision, retry.id))
        db.refresh(retry)
        assert provision.serialize_job(retry)["failure"]["code"] == code

    recovered = provision.retry_job(db, source_job=retry, creator_id=user.id)
    asyncio.run(run_provision_job(provision, recovered.id))
    db.refresh(recovered)
    assert recovered.status == ProvisionJobStatus.SUCCESS
    assert recovered.workspace_id == job.workspace_id
    assert keys == [(job.workspace_id, job.id)] * 3 + [(job.workspace_id, recovered.id)]


@pytest.mark.parametrize("ref,ref_type", [("missing", "BRANCH"), ("v1", "TAG")])
def test_selected_ref_is_verified(workspace_job, tmp_path, ref, ref_type):
    source, destination = tmp_path / "source-0", tmp_path / "checkout"
    if ref == "missing":
        with pytest.raises(git.GitWorktreeError, match="does not exist on origin"):
            git.prepare_workspace_repository(str(source), str(destination), ref, ref_type=ref_type)
    else:
        sha = git.prepare_workspace_repository(str(source), str(destination), ref, ref_type=ref_type)
        assert sha == _git(source, "rev-parse", "v1")
        assert (destination / "code.txt").read_text() == "selected"


def test_failed_clone_cleanup_does_not_block_retry(workspace_job, tmp_path, monkeypatch):
    source, destination = tmp_path / "source-0", tmp_path / "retry-clone"
    real_run = git._run_git_checked

    def timed_out_clone(args, **kwargs):
        assert args[0] == "clone"
        (Path(args[-1]) / ".git").mkdir(parents=True)
        raise git.GitWorktreeError("clone timed out")

    monkeypatch.setattr(git, "_run_git_checked", timed_out_clone)
    monkeypatch.setattr(git.shutil, "rmtree", lambda *args, **kwargs: None)
    with pytest.raises(git.GitWorktreeError, match="timed out"):
        git.ensure_base_repository(str(source), str(destination))
    assert not destination.exists()
    assert list(tmp_path.glob("retry-clone.clone-*"))

    monkeypatch.setattr(git, "_run_git_checked", real_run)
    sha = git.prepare_workspace_repository(str(source), str(destination), "main")
    assert sha == _git(source, "rev-parse", "main")
    assert (destination / "code.txt").read_text() == "main"


@pytest.mark.parametrize("args,expected_timeout", [(["clone", "remote", "path"], 720), (["status"], None)])
def test_clone_timeout_is_configurable_and_isolated(monkeypatch, args, expected_timeout):
    from app.config import settings
    from app.core import subprocess_runner

    monkeypatch.setattr(settings, "GIT_CLONE_TIMEOUT_SECONDS", 720)
    calls = []

    def run_git(command, **kwargs):
        calls.append(kwargs["timeout_seconds"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess_runner, "run_git", run_git)
    git._run_git_raw(args)
    assert calls == [expected_timeout]
