"""Real Git smoke and regression checks for managed workspace nodes."""

import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError
from app.workspace_host.host import WorkspaceHost
from app.workspace_host.operations import dispatch
from app.workspace_host.repository import LFS_ERROR, SUBMODULE_ERROR, git, git_bytes, revision


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return revision(repo, "HEAD")


def repository(host):
    repo = host.layout.root / "imports" / "example"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "cow@example.test")
    git(repo, "config", "user.name", "Workspace Host Test")
    (repo / ".gitignore").write_bytes(b"ignored/\n")
    (repo / "README.md").write_bytes(b"baseline\n")
    (repo / "unchanged.bin").write_bytes(b"shared block".ljust(128 * 1024, b"?"))
    commit(repo, "baseline")
    return repo


def spec(host, repo, ref="main"):
    return {
        "workspace_path": str(host.layout.root / "workspaces" / "test"),
        "repositories": [{"relative": "example", "url": str(repo), "ref": ref}],
    }


def task(host, repo, task_id, ref="main"):
    dispatch(host, "task.register", {"task_id": task_id, **spec(host, repo, ref)})
    dispatch(host, "task.materialize", {"task_id": task_id})
    return host.layout.task(task_id) / "example"


@pytest.fixture(params=["worktree", "xfs_reflink"])
def host(request, tmp_path):
    if request.param == "xfs_reflink" and not os.environ.get("TRACEFORGE_TEST_XFS"):
        pytest.skip("set TRACEFORGE_TEST_XFS on Linux XFS")
    return WorkspaceHost(str(tmp_path / "data"), request.param, "test-node", 2)


def test_history_hydrates_from_current_pool_and_retains_git_states(host):
    repo = repository(host)
    initial = revision(repo, "HEAD")
    old, active = [task(host, repo, name) for name in ("old", "active")]
    assert git(old, "status", "--short") == ""
    git(old, "config", "user.email", "cow@example.test")
    git(old, "config", "user.name", "Workspace Host Test")
    (old / "committed.txt").write_bytes(b"committed\n")
    head = commit(old, "task commit")
    (old / "README.md").write_bytes(b"staged version\n")
    git(old, "add", "README.md")
    (old / "README.md").write_bytes(b"working version\r\n")
    (old / "untracked.txt").write_bytes(b"untracked\x00")
    (old.parent / "input.md").write_bytes(b"task root")
    (old / "ignored").mkdir()
    (old / "ignored" / "build").touch()
    index = git(old, "write-tree")
    status = git_bytes(old, "status", "--porcelain=v1", "-z")
    assert dispatch(host, "task.hibernate", {"task_id": "old"})
    assert not old.exists()
    for number in range(3):
        branch = f"branch-{number}"
        git(repo, "checkout", "-B", branch, "main")
        (repo / "README.md").write_bytes(branch.encode())
        commit(repo, branch)
        new = task(host, repo, "new-" + str(number), ref=branch)
        assert git(new, "status", "--short") == ""
        assert (new / "README.md").read_bytes() == branch.encode()
    templates = set((host.layout.root / "templates").glob("*/*/.ready"))
    if host.pool:
        assert len(templates) == 2
        assert all(item.parent.name != initial for item in templates)
    assert revision(active, "HEAD") == initial
    assert git(active, "status", "--short") == ""
    dispatch(host, "task.activate", {"task_id": "old"})
    assert set((host.layout.root / "templates").glob("*/*/.ready")) == templates
    assert revision(old, "HEAD") == head
    assert git(old, "write-tree") == index
    assert git_bytes(old, "status", "--porcelain=v1", "-z") == status
    assert (old / "README.md").read_bytes() == b"working version\r\n"
    assert (old / "untracked.txt").read_bytes() == b"untracked\x00"
    assert (old.parent / "input.md").read_bytes() == b"task root"
    assert not (old / "ignored").exists()


def test_parallel_tasks_share_one_template_without_sharing_writes(host):
    repo = repository(host)
    with ThreadPoolExecutor(max_workers=3) as executor:
        one, two, three = executor.map(lambda name: task(host, repo, name), ("one", "two", "three"))
    if host.pool:
        assert len(list((host.layout.root / "templates").glob("*/*/.ready"))) == 1
    edited = one / "unchanged.bin"
    assert edited.stat().st_ino != (two / "unchanged.bin").stat().st_ino
    times = edited.stat()
    with edited.open("r+b") as handle:
        handle.write(b"x")
    if os.name != "nt":
        os.utime(edited, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert "unchanged.bin" in git(one, "status", "--short")
    assert git(two, "status", "--short") == git(three, "status", "--short") == ""


def test_undo_checkpoint_survives_a_reallocated_git_admin_directory(host):
    repo = repository(host)
    old = task(host, repo, "old")
    original = (old / "README.md").read_bytes()
    git_dir = git(old, "rev-parse", "--absolute-git-dir")
    checkpoint = dispatch(
        host,
        "task.snapshot_create",
        {
            "task_id": "old",
            "workspace_id": "workspace",
            "workspace_name": "Workspace",
            "task_name": "Task",
            "provider": "none",
        },
    )["root"]
    (old / "README.md").write_bytes(b"unsaved work\n")
    assert dispatch(host, "task.hibernate", {"task_id": "old"})
    replacement = task(host, repo, "replacement")
    assert git(replacement, "rev-parse", "--absolute-git-dir") == git_dir
    dispatch(host, "task.activate", {"task_id": "old"})
    assert git(old, "rev-parse", "--absolute-git-dir") != git_dir
    dispatch(host, "task.snapshot", {"task_id": "old", "action": "restore", "checkpoint": checkpoint})
    assert (old / "README.md").read_bytes() == original
    assert git(old, "status", "--porcelain") == ""


def test_task_cannot_use_another_tasks_git_admin_directory(host):
    repo = repository(host)
    one = task(host, repo, "one")
    two = task(host, repo, "two")
    control = one / ".git"
    control.unlink()
    control.write_bytes((two / ".git").read_bytes())
    with pytest.raises(GitWorktreeError, match="归属不匹配"):
        dispatch(host, "task.activate", {"task_id": "one"})
    assert git(two, "status", "--porcelain") == ""


@pytest.mark.parametrize("kind", ["attributes", "pointer", "config", "submodule"])
def test_unsupported_repository_is_refused_at_binding_and_task_creation(tmp_path, kind):
    host = WorkspaceHost(str(tmp_path / "data"), "worktree", "test-node", 2)
    repo = repository(host)
    params = spec(host, repo)
    binding = {"workspace_path": params["workspace_path"], "repository": params["repositories"][0]}
    dispatch(host, "workspace.prepare", binding)
    if kind == "submodule":
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{revision(repo, 'HEAD')},foreign")
        git(repo, "commit", "-m", "gitlink")
    else:
        filename, content = {
            "attributes": (".gitattributes", "*.bin filter=lfs -text"),
            "config": (".lfsconfig", "[lfs]\nurl = https://example.test"),
            "pointer": ("pointer.bin", "version https://git-lfs.github.com/spec/v1\nsize 42\n"),
        }[kind]
        (repo / filename).write_text(content, encoding="ascii")
        commit(repo, "unsupported dependency")
    expected = SUBMODULE_ERROR if kind == "submodule" else LFS_ERROR
    with pytest.raises(GitWorktreeError, match=expected):
        dispatch(host, "workspace.prepare", binding)
    with pytest.raises(GitWorktreeError, match=expected):
        dispatch(host, "task.register", {"task_id": "unsupported", **params})
    assert not host.layout.task("unsupported").exists()


def test_agent_auth_scope_and_idempotent_replay(tmp_path, monkeypatch):
    from app.workspace_host.api import app

    monkeypatch.setattr(settings, "WORKSPACE_DATA_ROOT", str(tmp_path / "node"))
    monkeypatch.setattr(settings, "WORKSPACE_NODE_ID", "test-node")
    monkeypatch.setattr(settings, "WORKSPACE_AGENT_TOKEN", SecretStr("test-bearer"))
    monkeypatch.setattr(settings, "WORKSPACE_AGENT_RECEIPT_TTL_HOURS", 1)
    with TestClient(app) as http:
        assert http.get("/v1/health").status_code == 401
        http.headers["Authorization"] = "Bearer test-bearer"
        assert http.get("/v1/health").json()["strategy"] == "worktree"
        payload = {"workspace_path": str(tmp_path / "node" / "workspaces" / "valid")}
        first_id = "12340000-0000-4000-8000-000000000001"
        command = {"operation_id": first_id, "node_id": "test-node", "name": "workspace.create", "payload": payload}
        assert http.post("/v1/operations", json=command).status_code == 200
        assert http.post("/v1/operations", json=command).json() == {"result": None}
        assert http.post("/v1/operations", json={**command, "payload": {**payload, "url": None}}).status_code == 409
        command["operation_id"] = "12340000-0000-4000-8000-000000000002"
        assert (
            http.post("/v1/operations", json={**command, "payload": {"workspace_path": str(tmp_path)}}).status_code
            == 400
        )
        command["operation_id"] = "12340000-0000-4000-8000-000000000003"
        bad = {**command, "payload": {**payload, "unexpected": True}}
        assert http.post("/v1/operations", json=bad).status_code == 422
        assert len(list((tmp_path / "node" / "locks").iterdir())) == 1

        expired = tmp_path / "node" / "receipts" / f"{first_id}.json"
        os.utime(expired, (0, 0))
        collect = {
            "operation_id": "56780000-0000-4000-8000-000000000001",
            "node_id": "test-node",
            "name": "node.collect",
            "payload": {},
        }
        assert http.post("/v1/operations", json=collect).status_code == 200
        assert not expired.exists()


def test_xfs_mode_refuses_non_xfs(tmp_path):
    if os.environ.get("TRACEFORGE_TEST_XFS"):
        pytest.skip("running on the XFS test volume")
    with pytest.raises(ValueError, match="XFS"):
        WorkspaceHost(str(tmp_path / "unsupported"), "xfs_reflink", "test-node", 2)
