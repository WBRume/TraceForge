"""Real Git smoke and regression checks for managed workspace nodes."""

import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError
from app.workspace_host import cold, preview, reflink
from app.workspace_host.host import RepositorySpec, WorkspaceHost
from app.workspace_host.layout import read_json, write_json
from app.workspace_host.operations import dispatch
from app.workspace_host.repository import LFS_ERROR, SUBMODULE_ERROR, git, git_bytes, git_result, revision


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return revision(repo, "HEAD")


def repository(host, name="example"):
    repo = host.layout.root / "imports" / name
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


def test_multi_repository_prepare_rolls_back_lfs_failure(host):
    first, second = repository(host), repository(host, "other")
    (second / ".lfsconfig").write_text("[lfs]\nurl = https://example.test\n", encoding="ascii")
    commit(second, "unsupported LFS")
    configuration = spec(host, first)
    configuration["repositories"].append({"relative": "other", "url": str(second), "ref": "main"})
    with pytest.raises(GitWorktreeError, match=LFS_ERROR):
        dispatch(host, "workspace.prepare_batch", {**configuration, "workspace_id": "workspace"})
    assert not list((host.layout.root / "repos").iterdir())
    assert not list((host.layout.root / "workspaces").iterdir())
    assert not list((host.layout.root / "templates").iterdir())


def test_multi_repository_setup_and_cold_restore_are_retryable(host, monkeypatch):
    first, second = repository(host), repository(host, "other")
    (second / ".gitattributes").write_bytes(b"README.md text eol=crlf\n")
    commit(second, "repository checkout uses CRLF")
    git(second, "tag", "v1")
    configuration = spec(host, first)
    configuration["repositories"].append({"relative": "other", "url": str(second), "ref": "v1", "ref_type": "TAG"})
    task_id = "multi"
    root = host.layout.task(task_id)
    populate = host.storage.populate

    def fail_second(base, worktree, sha, **kwargs):
        if worktree.name == "other":
            raise GitWorktreeError("second checkout failed")
        populate(base, worktree, sha, **kwargs)

    entries = dispatch(host, "task.register", {**configuration, "task_id": task_id})
    with monkeypatch.context() as patch:
        patch.setattr(host.storage, "populate", fail_second)
        with pytest.raises(GitWorktreeError, match="second checkout failed"):
            dispatch(host, "task.materialize", {"task_id": task_id})
    assert not host.layout.task_state(task_id).exists()
    assert not root.exists()
    assert all(not os.path.exists(entry["base"]) for entry in entries)

    dispatch(host, "task.register", {**configuration, "task_id": task_id})
    dispatch(host, "task.materialize", {"task_id": task_id})
    (root / "input.md").write_bytes(b"root input")
    (root / "example" / "README.md").write_bytes(b"first repo\r\n")
    (root / "other" / "README.md").write_bytes(b"second repo\n")
    assert dispatch(host, "task.hibernate", {"task_id": task_id})
    with monkeypatch.context() as patch:
        patch.setattr(host.storage, "populate", fail_second)
        with pytest.raises(GitWorktreeError, match="second checkout failed"):
            dispatch(host, "task.activate", {"task_id": task_id})
    assert not root.exists()
    assert host.require_state(task_id)["cold_phase"] == "COLD"
    dispatch(host, "task.activate", {"task_id": task_id})
    assert (root / "example" / "README.md").read_bytes() == b"first repo\r\n"
    assert (root / "other" / "README.md").read_bytes() == b"second repo\n"
    assert (root / "input.md").read_bytes() == b"root input"


def test_xfs_multi_repository_candidates_share_their_bare_repository(host):
    if not host.pool:
        pytest.skip("linked Reflink candidates require XFS")
    first, second = repository(host), repository(host, "other")
    git(second, "tag", "v1")
    configuration = spec(host, first)
    configuration["repositories"].append({"relative": "other", "url": str(second), "ref": "v1", "ref_type": "TAG"})
    entries = dispatch(host, "task.register", {**configuration, "task_id": "multi"})
    dispatch(host, "task.materialize", {"task_id": "multi"})
    root = host.layout.task("multi")
    operation = uuid4()
    adaptation = f"a-{uuid4().hex}"
    args = {"task_id": "multi", "operation_id": operation}
    for source, entry in zip((first, second), entries, strict=True):
        slug = entry["relative"]
        (root / slug / "agent.txt").write_bytes(b"agent change")
        (source / "upstream.txt").write_bytes(b"upstream change")
        target = commit(source, "upstream")
        if source == second:
            git(source, "tag", "-f", "v1", target)
        repo = {
            "rel_path": slug,
            "url": str(source),
            "branch": entry["ref"],
            "ref_type": entry["ref_type"],
            "baseline": entry["sha"],
        }
        prepared = dispatch(host, "task.repository_update", {**args, "action": "prepare", "repository": repo})
        assert prepared["target"] == target
        assert prepared["linked_candidate"] is True
        adapted = dispatch(
            host,
            "task.repository_update",
            {**args, "action": "adapt_create", "candidate": adaptation, "repository": {**repo, **prepared}},
        )
        destination = host.layout.root / "snapshots" / "repository-updates" / "multi" / str(operation)
        preview = destination / "candidate" / slug
        assert (preview / "agent.txt").read_bytes() == b"agent change"
        assert (preview / "upstream.txt").read_bytes() == b"upstream change"
        adapted_repo = Path(adapted) / slug
        assert (adapted_repo / "upstream.txt").read_bytes() == b"upstream change"
        assert not (adapted_repo / "agent.txt").exists()
        for worktree in (preview, adapted_repo):
            assert (worktree / ".git").is_file()
            assert git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir") == entry["base"]
    dispatch(host, "task.repository_update", {**args, "action": "discard"})
    assert not destination.exists()
    assert all((root / entry["relative"] / "agent.txt").is_file() for entry in entries)


def test_delayed_archive_preserves_a_recreated_workspace(host):
    path = host.layout.root / "workspaces" / "same-name"
    common = {"workspace_path": str(path)}
    dispatch(host, "workspace.create", {**common, "workspace_id": "old"})
    (path / "old.txt").touch()
    dispatch(host, "workspace.archive", {**common, "workspace_id": "old"})
    dispatch(host, "workspace.create", {**common, "workspace_id": "new"})
    (path / "new.txt").touch()
    dispatch(host, "workspace.archive", {**common, "workspace_id": "old", "legacy_owner": True})
    assert (path / "new.txt").is_file()
    assert (host.layout.root / "trash" / "workspace-old" / "old.txt").is_file()


def test_legacy_cold_capture_batches_raw_paths_and_skips_raw_stat(host, monkeypatch):
    repo = repository(host)
    (repo / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")
    (repo / "raw.txt").write_bytes(b"exact\n")
    commit(repo, "text attributes")
    checkout = task(host, repo, "legacy")
    state_path = host.layout.task_state("legacy")
    state = read_json(state_path)
    state.pop("raw_since_ns")
    write_json(state_path, state)
    paths = {f"nested file {index}.txt": b"line\n" for index in range(80)}
    if os.name != "nt":
        paths['line\nbreak\tand"quote\\.txt'] = b"LF\n"
    paths["中文.txt"] = b"translated\r\n"
    paths["raw.txt"] = b"exact\r\n"
    for name, data in paths.items():
        (checkout / name).write_bytes(data)

    hash_calls = []
    run = cold.git_bytes

    def record(root, *args, **options):
        if args[0] == "hash-object":
            hash_calls.append(args)
        return run(root, *args, **options)

    monkeypatch.setattr(cold, "git_bytes", record)
    stamp = reflink._stamp_index
    omitted = []

    def stamp_stats(*args, **kwargs):
        omitted.extend(kwargs.get("skip", ()))
        return stamp(*args, **kwargs)

    monkeypatch.setattr(reflink, "_stamp_index", stamp_stats)
    assert dispatch(host, "task.hibernate", {"task_id": "legacy"})
    assert hash_calls == [("hash-object", "-w", "--stdin-paths", "--no-filters")]
    dispatch(host, "task.activate", {"task_id": "legacy"})
    for name, data in paths.items():
        assert (checkout / name).read_bytes() == data
    if host.pool:
        assert "raw.txt" in omitted
    assert git(checkout, "status", "--porcelain", "--", "raw.txt") == ""


def test_dashboard_releases_mutation_lock_while_scanning(host, monkeypatch):
    from app.domains.dashboard.services import diorama_repository

    repo = repository(host)
    config = spec(host, repo)
    entries = dispatch(host, "workspace.prepare_batch", {**config, "workspace_id": "workspace"})
    base = Path(entries[0]["base"])
    started, finish = Event(), Event()

    def scan(path, sha, since):
        started.set()
        assert finish.wait(10)
        return {"head": sha}

    monkeypatch.setattr(diorama_repository, "scan_committed_tree", scan)
    with ThreadPoolExecutor(1) as worker:
        future = worker.submit(
            host.scan_repository, config["workspace_path"], RepositorySpec(**config["repositories"][0]), 0
        )
        try:
            assert started.wait(10)
            with host.layout.repository_lock(base, timeout=0):
                assert base.is_dir()
            with (
                pytest.raises(GitWorktreeError, match="资源正忙"),
                host.layout.repository_use(base, shared=False, timeout=0),
            ):
                pytest.fail("repository lifetimes cannot overlap maintenance")
        finally:
            finish.set()
        assert future.result(timeout=10)["head"] == entries[0]["sha"]


def test_failed_release_revokes_preview_and_collector_retries(host, monkeypatch):
    repo = repository(host)
    config = spec(host, repo)
    monkeypatch.setattr(settings, "WORKSPACE_AGENT_TOOL_URL", "http://node.test")
    result = dispatch(
        host, "workspace.preview_prepare", {**config, "preview_id": "preview", "pins": {}, "remote_tools": True}
    )
    record, root = preview._record(host, "preview")
    state = read_json(record)
    tools = preview.PreviewTools(host, "preview", root, record.with_suffix(".result"), state)
    tools.ensure_active()
    assert result["binding"]["headers"]["Authorization"].endswith(state["token"])

    def fail(*_args, **_kwargs):
        raise OSError("directory busy")

    with monkeypatch.context() as patch:
        patch.setattr(preview.candidates, "remove", fail)
        with pytest.raises(OSError, match="directory busy"):
            preview.release(host, "preview")
    revoked = read_json(record)
    assert not revoked["ready"] and revoked["token"] is None and revoked["expires"] == 0
    from app.agents.domain_tools.runtime import DomainRunUnavailable

    with pytest.raises(DomainRunUnavailable, match="DOMAIN_RUN_REVOKED"):
        tools.ensure_active()
    preview.collect(host)
    assert not root.exists() and not record.exists()

    dispatch(host, "workspace.preview_release", {"preview_id": "late"})
    with pytest.raises(GitWorktreeError, match="预览作业已释放"):
        dispatch(host, "workspace.preview_prepare", {**config, "preview_id": "late", "pins": {}})


def test_release_preserves_existing_task_archive(host):
    params = {"task_id": "old", "workspace_path": str(host.layout.root / "workspaces" / "empty"), "repositories": []}
    dispatch(host, "task.register", params)
    dispatch(host, "task.materialize", {"task_id": "old"})
    (host.layout.task("old") / "new.txt").touch()
    trash = host.layout.root / "trash"
    (trash / "old").mkdir()
    (trash / "old" / "before.txt").touch()
    for _ in range(2):
        dispatch(host, "task.release", {"task_id": "old"})
    assert (trash / "old" / "before.txt").is_file()
    assert len(list(trash.glob("old-*/new.txt"))) == 1
    assert not host.layout.task_state("old").exists()


def test_active_xfs_bare_gc_prunes_old_dangling_objects_and_keeps_pins(host):
    if not host.pool:
        pytest.skip("bare GC is specific to XFS")
    source = repository(host)
    checkout = task(host, source, "active")
    entry = host.require_state("active")["entries"][0]
    base = Path(entry["base"])
    (checkout / "staged.txt").write_bytes(b"staged by an active task\n")
    git(checkout, "add", "staged.txt")
    staged = git(checkout, "rev-parse", ":staged.txt")
    oid = git_bytes(base, "hash-object", "-w", "--stdin", data=b"orphan for scheduled GC\n").decode().strip()
    loose = base / "objects" / oid[:2] / oid[2:]
    past = time.time() - 30 * 24 * 3600
    os.utime(loose, (past, past))
    os.utime(base / "objects" / staged[:2] / staged[2:], (past, past))
    host.collect(bound_urls=[str(source)], repo_pins={base.stem: [entry["sha"]]})
    assert loose.is_file()
    timer = host.layout.root / "state" / "repo-gc" / f"{base.stem}.json"
    write_json(timer, {"next_at": 0})
    with host.layout.repository_use(base):
        host.collect(bound_urls=[str(source)], repo_pins={})
        assert loose.is_file()
    host.collect(bound_urls=[str(source)], repo_pins={base.stem: [entry["sha"]]})
    assert git_result(base, "cat-file", "-e", oid).returncode != 0
    assert git(base, "cat-file", "blob", staged) == "staged by an active task"
    assert revision(base, "refs/traceforge/maintenance/" + entry["sha"]) == entry["sha"]
    assert git(checkout, "status", "--porcelain") == "A  staged.txt"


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


def test_cold_task_objects_and_journal_use_node_storage(tmp_path, monkeypatch):
    from app.workspace_host import binary
    from app.workspace_host.api import app

    monkeypatch.setattr(settings, "WORKSPACE_DATA_ROOT", str(tmp_path / "node"))
    monkeypatch.setattr(settings, "WORKSPACE_NODE_ID", "test-node")
    monkeypatch.setattr(settings, "WORKSPACE_AGENT_TOKEN", SecretStr("test-bearer"))
    open_spool = binary.temporary_file
    spool_paths = []

    def track_spool(path=None):
        spool_paths.append(path)
        return open_spool(path)

    monkeypatch.setattr(binary, "temporary_file", track_spool)
    with TestClient(app, headers={"Authorization": "Bearer test-bearer"}) as http:
        host = app.state.host
        tree = task(host, repository(host), "test-task")
        assert dispatch(host, "task.hibernate", {"task_id": "test-task"})
        raw = (b"a" * 7999 + b"\r\n") * 40
        digest = hashlib.sha256(raw).hexdigest()
        url = f"/v1/tasks/test-task/objects/{digest}"
        assert http.put(url, content=raw).json() == {"sha256": digest, "size": len(raw)}
        download = http.get(url)
        assert download.content == raw
        assert download.headers["content-length"] == str(len(raw))
        asset_url = "/v1/tasks/test-task/assets/asset/version/spec.md"
        assert http.put(asset_url, content=b"# original\n").status_code == 200
        assert http.get(asset_url).content == b"# original\n"
        assert spool_paths == [host.layout.transfers, host.layout.transfers]
        assert http.put(url, content=b"invalid").status_code == 422

        def journal(action, **extra):
            return http.post(
                "/v1/operations",
                json={
                    "operation_id": str(uuid4()),
                    "node_id": "test-node",
                    "name": "task.collaboration",
                    "payload": {
                        "task_id": "test-task",
                        "action": action,
                        "data": {"operation_id": "handoff-1", **extra},
                    },
                },
            )

        assert journal("write_journal", value={"status": "applying"}).status_code == 200
        assert journal("read_journal").json() == {"result": {"status": "applying"}}
        assert not tree.exists()
