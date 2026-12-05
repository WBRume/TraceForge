"""Real Git smoke and regression checks for managed workspace nodes."""

import base64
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
from app.workspace_host import cold, collaboration, preview, reflink, repo_cold, repo_gc, repo_generations
from app.workspace_host.host import RepositorySpec, WorkspaceHost
from app.workspace_host.layout import read_json, write_json
from app.workspace_host.operations import dispatch
from app.workspace_host.repository import LFS_ERROR, SUBMODULE_ERROR, fetch_ref, git, git_bytes, git_result, revision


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
    if request.param == "xfs_reflink" and not os.environ.get("TEST_XFS_ROOT"):
        pytest.skip("set TEST_XFS_ROOT on Linux XFS")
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


def test_task_baselines_project_and_restore_independent_worktrees(host):
    from app.domains.task.services import task_git_snapshot_store as snapshots
    from app.domains.workspace_collaboration import change_journal

    repo = repository(host)
    one, two = (task(host, repo, name) for name in ("baseline-one", "baseline-two"))
    original = (one / "README.md").read_bytes()
    (one.parent / "task-only.txt").write_bytes(b"task one\n")

    def checkpoint(name):
        return dispatch(
            host,
            "task.snapshot_create",
            {
                "task_id": name,
                "workspace_id": "workspace",
                "workspace_name": "workspace",
                "task_name": name,
                "provider": "none",
                "seed_initial": True,
            },
        )

    first, second = checkpoint("baseline-one"), checkpoint("baseline-two")
    assert "task-only.txt" in snapshots.entries(first["worktree"])
    assert "task-only.txt" not in snapshots.entries(second["worktree"])
    if host.pool:
        assert len(list((host.layout.root / "templates").glob("*/*/snapshot-*/seed.json"))) == 1
    (one / "README.md").write_bytes(b"changes to undo\n")
    (one / "new.txt").write_bytes(b"addition\n")
    dispatch(host, "task.snapshot", {"task_id": "baseline-one", "action": "restore", "checkpoint": first["root"]})
    assert (one / "README.md").read_bytes() == (two / "README.md").read_bytes() == original
    assert not (one / "new.txt").exists()
    assert (one.parent / "task-only.txt").read_bytes() == b"task one\n"
    change_journal.close_all()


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


@pytest.mark.asyncio
async def test_hosted_diagnosis_tool_persists_one_result_then_revokes(host, monkeypatch):
    from app.agents.domain_tools.runtime import DomainRunUnavailable

    monkeypatch.setattr(settings, "WORKSPACE_AGENT_TOOL_URL", "http://node.test")
    preview_id = "diagnosis"
    dispatch(
        host,
        "workspace.preview_prepare",
        {
            "workspace_path": str(host.layout.root / "workspaces" / "empty"),
            "preview_id": preview_id,
            "pins": {},
            "repositories": [],
            "remote_tools": True,
            "tool_kind": "diagnosis",
        },
    )
    record, root = preview._record(host, preview_id)
    tools = preview.PreviewTools(host, preview_id, root, record.with_suffix(".result"), read_json(record))
    assert [tool.name for tool in tools.definitions] == ["read_workspace", "submit_diagnosis"]
    payload = {"summary": "summary", "root_cause": "cause", "evidence": ["log"], "fix_steps": ["fix"]}
    assert not (await tools.invoke("submit_diagnosis", payload, "one")).is_error
    assert dispatch(host, "workspace.preview_result", {"preview_id": preview_id})["root_cause"] == "cause"

    dispatch(host, "workspace.preview_release", {"preview_id": preview_id})
    with pytest.raises(DomainRunUnavailable, match="DOMAIN_RUN_REVOKED"):
        tools.ensure_active()
    assert not root.exists()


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


class IdleNode:
    def busy(self):
        return False


def test_xfs_rotation_preserves_active_cold_and_unreferenced_objects(host, monkeypatch):
    if not host.pool:
        pytest.skip("bare GC is specific to XFS")
    source = repository(host)
    workspace = dispatch(host, "workspace.prepare_batch", {**spec(host, source), "workspace_id": "workspace"})
    gone = task(host, source, "cold")
    (gone / "local.txt").write_bytes(b"worktree bytes")
    assert dispatch(host, "task.hibernate", {"task_id": "cold"})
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
    host.collect(bound_urls=[str(source)], repo_pins={base.stem: [entry["sha"]]}, references_at=2)
    assert loose.is_file()
    assert repo_generations.current(host.layout, base.stem) == base
    host.collect(bound_urls=[], repo_pins={}, references_at=1)
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_HEAVY_PACKS", 1)
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_MIN_FREE_MIB", 0)
    assert list((base / "objects" / "pack").glob("*.pack"))
    build = repo_gc._build
    extra = git(
        base,
        "-c",
        "user.name=GC",
        "-c",
        "user.email=gc@example.invalid",
        "commit-tree",
        entry["sha"] + "^{tree}",
        "-p",
        entry["sha"],
        "-m",
        "pin arrived after staging",
    )

    def add_pin(source_base, staged_base, pins, refs, job):
        build(source_base, staged_base, pins, refs, job)
        host.collect(bound_urls=[str(source)], repo_pins={base.stem: [entry["sha"], extra]}, references_at=3)

    monkeypatch.setattr(repo_gc, "_build", add_pin)
    with host.layout.repository_use(base):
        repo_gc.run_once(host, Event(), IdleNode())
    current = repo_generations.current(host.layout, base.stem)
    assert current != base
    assert git_result(current, "cat-file", "-e", oid).returncode != 0
    assert git_result(base, "cat-file", "-e", oid).returncode == 0
    assert git(base, "cat-file", "blob", staged) == "staged by an active task"
    assert revision(current, "refs/workspace/maintenance/" + entry["sha"]) == entry["sha"]
    assert revision(current, "refs/workspace/maintenance/" + extra) == extra
    assert git(checkout, "status", "--porcelain") == "A  staged.txt"
    new = task(host, source, "new")
    assert Path(git(new, "rev-parse", "--path-format=absolute", "--git-common-dir")) == current
    dispatch(host, "task.activate", {"task_id": "cold"})
    assert (gone / "local.txt").read_bytes() == b"worktree bytes"
    assert Path(git(gone, "rev-parse", "--path-format=absolute", "--git-common-dir")) == base
    request_path = host.layout.root / "state" / "repo-gc" / "references.json"
    references = read_json(request_path)
    assert references["version"] == 3
    assert not repo_gc._retire(host, base.stem, base, request_path, references)
    for task_id in ("active", "cold"):
        dispatch(host, "task.release", {"task_id": task_id})
    git(base, "update-ref", "refs/heads/late-user-ref", extra)
    assert not repo_gc._retire(host, base.stem, base, request_path, references)
    git(base, "update-ref", "-d", "refs/heads/late-user-ref")
    late = git(
        base,
        "-c",
        "user.name=GC",
        "-c",
        "user.email=gc@example.invalid",
        "commit-tree",
        extra + "^{tree}",
        "-p",
        extra,
        "-m",
        "fixed pin reported after publication",
    )
    host.collect(bound_urls=[str(source)], repo_pins={base.stem: [late]}, references_at=4)
    assert not repo_gc._retire(host, base.stem, base, request_path, read_json(request_path))
    spec_for_scan = spec(host, source)
    scan = host.scan_repository(
        spec_for_scan["workspace_path"], RepositorySpec(**spec_for_scan["repositories"][0]), since=0, pinned=late
    )
    assert scan["commit"] == late
    host.collect(bound_urls=[str(source)], repo_pins={base.stem: [entry["sha"], extra]}, references_at=5)
    references = read_json(request_path)
    assert repo_gc._retire(host, base.stem, base, request_path, references)
    assert not base.exists()
    assert revision(current, workspace[0]["sha"]) == workspace[0]["sha"]


def test_xfs_expiry_keeps_issued_preview_until_release(host, monkeypatch):
    if not host.pool:
        pytest.skip("native preview ownership is specific to XFS")
    source = repository(host)
    monkeypatch.setattr(repo_generations, "boot_id", lambda: "current-boot")
    response = dispatch(host, "workspace.preview_prepare", {**spec(host, source), "preview_id": "long", "pins": {}})
    record, checkout = preview._record(host, "long")
    write_json(record, {**read_json(record), "expires": 0})
    preview.collect(host)
    assert checkout.is_dir()
    assert (Path(response["path"]) / "example" / "README.md").is_file()
    dispatch(host, "workspace.preview_release", {"preview_id": "long"})
    assert not checkout.exists()


def test_xfs_incremental_pack_keeps_unreferenced_blobs_readable(host, monkeypatch):
    if not host.pool:
        pytest.skip("bare GC is specific to XFS")
    source = repository(host)
    worktree = task(host, source, "reader")
    base = Path(host.require_state("reader")["entries"][0]["base"])
    packs = base / "objects" / "pack"
    for pack in packs.glob("*.pack"):
        pack.with_suffix(".keep").touch()
    objects = []
    small_packs = []
    for contents in (b"still needed by native Git", b"no published reference yet"):
        blob = git_bytes(base, "hash-object", "-w", "--stdin", data=contents).strip()
        pack = git_bytes(base, "pack-objects", str(packs / "pack"), data=blob + b"\n").decode().strip()
        objects.append((blob.decode(), contents))
        small_packs.append(packs / f"pack-{pack}.pack")
    host.collect(bound_urls=[str(source)], repo_pins={})
    timer = host.layout.root / "state" / "repo-gc" / f"{base.stem}.json"
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_LIGHT_SECONDS", 10)
    with host.layout.repository_use(base):
        repo_gc.run_once(host, Event(), IdleNode())
        state = read_json(timer)
        assert state["redundant"]
        assert all(pack.exists() for pack in small_packs)
        write_json(timer, {**state, "next_at": 0})
        repo_gc.run_once(host, Event(), IdleNode())
    assert not any(pack.exists() for pack in small_packs)
    assert all(git_bytes(worktree, "cat-file", "blob", blob) == contents for blob, contents in objects)
    assert repo_generations.current(host.layout, base.stem) == base


def test_loose_maintenance_handles_watermark_above_batch_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_LIGHT_BATCH_MIB", 64)
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_LIGHT_LOOSE_OBJECTS", 1000)
    calls = []

    def record(_cwd, *args):
        calls.append(args)

    repo_gc._light(tmp_path, [], 60, 192 * 1024**2, {}, record)
    assert calls == [("-c", "maintenance.loose-objects.batchSize=20", "maintenance", "run", "--task=loose-objects")]


def test_xfs_gc_disabled_still_archives_an_unbound_repository(host, monkeypatch):
    if not host.pool:
        pytest.skip("bare GC is specific to XFS")
    source = repository(host)
    checkout = task(host, source, "unused")
    base = Path(host.require_state("unused")["entries"][0]["base"])
    dispatch(host, "task.release", {"task_id": "unused"})
    assert not checkout.exists()
    host.collect(bound_urls=[], repo_pins={})
    monkeypatch.setattr(settings, "WORKSPACE_UNUSED_REPO_TTL_HOURS", 0)
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_INTERVAL_HOURS", 0)
    repo_gc.run_once(host, Event(), IdleNode())
    assert not base.exists()


def test_xfs_cold_task_survives_two_generation_retirements_and_undo(host, monkeypatch):
    if not host.pool:
        pytest.skip("bare GC is specific to XFS")
    source = repository(host)
    task_id = "retained"
    checkout = task(host, source, task_id)
    first = Path(host.require_state(task_id)["entries"][0]["base"])
    original = revision(checkout, "HEAD")
    pool = host.layout.root / "templates" / first.stem
    template_file = pool / original / "tree" / "unchanged.bin"
    template_inode = template_file.stat().st_ino

    git(checkout, "config", "user.email", "test@example.test")
    git(checkout, "config", "user.name", "Undo test")
    (checkout / "committed.txt").write_text("historical commit")
    previous = commit(checkout, "commit only referenced by Undo")
    (checkout / "README.md").write_text("staged only in the saved index")
    git(checkout, "add", "README.md")
    staged = git(checkout, "rev-parse", ":README.md")
    (checkout / "README.md").write_text("unstaged at Undo checkpoint")
    checkpoint = dispatch(
        host,
        "task.snapshot_create",
        {
            "task_id": task_id,
            "workspace_id": "workspace",
            "workspace_name": "Workspace",
            "task_name": "Task",
            "provider": "none",
        },
    )
    git(checkout, "reset", "--hard", original)
    (checkout / "cold-only.txt").write_text("kept outside Undo checkpoint")
    assert dispatch(host, "task.hibernate", {"task_id": task_id})
    # Existing pre-journal workspaces stored only the cold checkpoint map.
    path = host.layout.task_state(task_id)
    state = read_json(path)
    state.pop("cold_phase")
    write_json(path, state)

    gc = host.layout.root / "state" / "repo-gc"
    missing_pin = "1" * len(original)
    host.collect(bound_urls=[str(source)], repo_pins={first.stem: [original, missing_pin, "invalid"]})
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_HEAVY_PACKS", 1)
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_MIN_FREE_MIB", 0)
    old = first
    for _ in range(2):
        timer = gc / f"{first.stem}.json"
        write_json(timer, {**read_json(timer, {}), "next_at": 0, "last_heavy": 0})
        repo_gc.run_once(host, Event(), IdleNode())
        current = repo_generations.current(host.layout, first.stem)
        assert current != old
        assert read_json(path)["entries"][0]["base"] == str(old)
        if old == first:
            legacy = host.layout.root / "templates" / current.stem
            legacy.mkdir()
            (pool / original).rename(legacy / original)
        write_json(gc / "cleanup.json", {"next": 0})
        with monkeypatch.context() as iteration:
            iteration.setattr(settings, "WORKSPACE_REPO_GC_INTERVAL_HOURS", 0)
            repo_gc.run_once(host, Event(), IdleNode())
        assert not old.exists()
        assert not checkout.exists()
        assert repo_generations.route(host.layout, first.stem)["retired"] is None
        assert not (current / "objects" / "info" / "alternates").exists()
        assert read_json(path)["entries"][0]["base"] == str(current)
        assert template_file.stat().st_ino == template_inode
        old = current

    def fail_build(*_args):
        pytest.fail("same commit must use the existing logical template")

    monkeypatch.setattr(host.pool, "_build", fail_build)
    task(host, source, "new-generation")
    dispatch(host, "task.activate", {"task_id": task_id})
    assert (checkout / "cold-only.txt").is_file()
    dispatch(host, "task.snapshot", {"task_id": task_id, "action": "restore", "checkpoint": checkpoint["root"]})
    assert revision(checkout, "HEAD") == previous
    assert git(checkout, "rev-parse", ":README.md") == staged
    assert (checkout / "README.md").read_text() == "unstaged at Undo checkpoint"
    assert not (checkout / "cold-only.txt").exists()


def rotate_repository(host, source, base, monkeypatch):
    key = repo_generations.key_for(base.name)
    host.collect(bound_urls=[str(source)], repo_pins={})
    with monkeypatch.context() as config:
        config.setattr(settings, "WORKSPACE_REPO_GC_HEAVY_PACKS", 1)
        config.setattr(settings, "WORKSPACE_REPO_GC_MIN_FREE_MIB", 0)
        timer = host.layout.root / "state" / "repo-gc" / f"{key}.json"
        write_json(timer, {**read_json(timer, {}), "next_at": 0, "last_heavy": 0})
        repo_gc.run_once(host, Event(), IdleNode())
    assert repo_generations.route(host.layout, key)["retired"] == base.name
    return repo_generations.current(host.layout, key)


def drain_repository(host, monkeypatch):
    with monkeypatch.context() as config:
        config.setattr(settings, "WORKSPACE_REPO_GC_INTERVAL_HOURS", 0)
        write_json(host.layout.root / "state" / "repo-gc" / "cleanup.json", {"next": 0})
        repo_gc.run_once(host, Event(), IdleNode())


def test_xfs_cold_migration_only_packs_missing_objects_and_reads_each_index_once(host, monkeypatch):
    if not host.pool:
        pytest.skip("generation migration is specific to XFS")
    source = repository(host)
    main = revision(source, "HEAD")
    git(source, "switch", "-c", "feature")
    (source / "feature.txt").write_bytes(b"feature content\n")
    feature = commit(source, "feature before squash")
    checkout = task(host, source, "cold", "feature")
    entry = host.require_state("cold")["entries"][0]
    old = Path(entry["base"])
    git(checkout, "config", "user.email", "test@example.test")
    git(checkout, "config", "user.name", "Migration test")
    (checkout / "extra.txt").write_bytes(b"task content\n")
    task_head = commit(checkout, "private task commit")
    args = {
        "task_id": "cold",
        "workspace_id": "workspace",
        "workspace_name": "Workspace",
        "task_name": "Task",
        "provider": "none",
    }
    first = dispatch(host, "task.snapshot_create", args)
    git(checkout, "commit", "--allow-empty", "-m", "second checkpoint head")
    second_head = revision(checkout, "HEAD")
    second = dispatch(host, "task.snapshot_create", args)
    assert first["worktree"]["repositories"][0]["index_sha256"] == second["worktree"]["repositories"][0]["index_sha256"]
    # An identical index can also be referenced from an undo compensation.
    compensation = Path(second["root"]) / "current-worktree"
    compensation.mkdir()
    metadata = second["worktree"]
    saved_repo = metadata["repositories"][0]
    index = compensation / "index.bin"
    index.write_bytes(Path(saved_repo["index_copy"]).read_bytes())
    write_json(compensation / "worktree.json", {**metadata, "repositories": [{**saved_repo, "index_copy": str(index)}]})

    assert dispatch(host, "task.hibernate", {"task_id": "cold"})
    git(source, "switch", "main")
    git(source, "branch", "-D", "feature")
    git(old, "update-ref", "-d", "refs/heads/feature")
    git(old, "update-ref", "-d", "refs/remotes/origin/feature")
    (host.layout.root / "templates" / old.stem / feature / ".ready").unlink()
    current = rotate_repository(host, source, old, monkeypatch)
    (source / "squashed.txt").write_bytes(b"another published change\n")
    advanced = commit(source, "squash result")
    fetch_ref(current, "main", "BRANCH", layout=host.layout)
    assert git_result(old, "cat-file", "-e", advanced).returncode != 0
    assert all(git_result(current, "cat-file", "-e", oid).returncode for oid in (feature, task_head, second_head))
    # This loose blob is present but unreachable from all destination refs.
    git_bytes(current, "hash-object", "-w", "--stdin", data=b"feature content\n")
    before = set(git(current, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines())
    assert main in before

    scans = []
    scan_index = repo_cold._index_objects

    def count_index(*args):
        scans.append(args[2])
        return scan_index(*args)

    copy_missing = repo_cold.copy_missing

    def copy_using_destination_tips(source, destination, roots, run, *, anchors):
        assert advanced in anchors
        copy_missing(source, destination, roots, run, anchors=anchors)

    monkeypatch.setattr(repo_cold, "_index_objects", count_index)
    monkeypatch.setattr(repo_cold, "copy_missing", copy_using_destination_tips)
    drain_repository(host, monkeypatch)
    assert len(scans) == 1
    assert not old.exists()
    assert host.require_state("cold")["entries"][0]["base"] == str(current)
    packed = {
        line.split()[0]
        for index in (current / "objects" / "pack").glob("cold-*.idx")
        for line in git(current, "verify-pack", "-v", str(index)).splitlines()
        if line.partition(" ")[2].startswith(("commit ", "tree ", "blob ", "tag "))
    }
    assert {feature, task_head, second_head} <= packed
    assert packed.isdisjoint(before)
    git(current, "fsck", "--connectivity-only", "--no-dangling")


def test_xfs_retirement_preserves_divergent_user_refs_across_next_rotation(host, monkeypatch):
    if not host.pool:
        pytest.skip("generation migration is specific to XFS")
    source = repository(host)
    checkout = task(host, source, "old")
    old = Path(host.require_state("old")["entries"][0]["base"])
    main = revision(checkout, "HEAD")
    current = rotate_repository(host, source, old, monkeypatch)
    author = ("-c", "user.name=Test", "-c", "user.email=test@example.test")
    old_tip = git(old, *author, "commit-tree", main + "^{tree}", "-p", main, "-m", "old-only tip")
    git(old, *author, "tag", "-a", "release", "-m", "old annotated tag", old_tip)
    old_tag = git(old, "rev-parse", "refs/tags/release")
    git(source, *author, "tag", "-a", "release", "-m", "replacement tag", main)
    fetch_ref(current, "release", "TAG", layout=host.layout)
    current_tag = git(current, "rev-parse", "refs/tags/release")
    for ref in ("refs/heads/manual", "refs/heads/nested"):
        git(old, "update-ref", ref, old_tip)
    git(current, "update-ref", "refs/heads/manual", main)
    git(current, "update-ref", "refs/heads/nested/new", main)
    assert git_result(current, "cat-file", "-e", old_tip).returncode
    dispatch(host, "task.release", {"task_id": "old"})
    drain_repository(host, monkeypatch)
    assert not old.exists()
    assert not repo_generations.route(host.layout, old.stem)["retired"]
    archive = repo_cold.refs_at(current, ("refs/workspace/retired",))
    assert sorted(archive.values()) == sorted([old_tip, old_tip, old_tag])
    assert revision(current, "refs/heads/manual") == main
    assert revision(current, "refs/heads/nested/new") == main
    assert git(current, "rev-parse", "refs/tags/release") == current_tag != old_tag
    next_base = rotate_repository(host, source, current, monkeypatch)
    drain_repository(host, monkeypatch)
    assert not current.exists()
    assert repo_cold.refs_at(next_base, ("refs/workspace/retired",)) == archive
    assert revision(next_base, old_tag) == old_tip


def test_managed_review_objects_can_be_read_without_rehydrating_task(host, monkeypatch):
    source = repository(host)
    task_id = "review"
    checkout = task(host, source, task_id)
    old = Path(host.require_state(task_id)["entries"][0]["base"])
    worktree_git_dir = git(checkout, "rev-parse", "--absolute-git-dir")
    store = collaboration.object_store(host, task_id).git_objects
    raw = {
        "legacy.txt": b"cached when the linked Git directory still existed\n",
        "old-only.txt": b"cached and only present in the retired object database\n",
    }
    legacy = {}
    for name, data in raw.items():
        oid = git_bytes(checkout, "hash-object", "-w", "--stdin", data=data).decode().strip()
        sha = hashlib.sha256(data).hexdigest()
        store.register([(worktree_git_dir, oid, sha, sha, len(data))])
        legacy[name] = (sha, oid)

    args = {
        "task_id": task_id,
        "action": "committed",
        "data": {"repositories": [{"rel_path": "example", "base_commit_sha": revision(checkout, "HEAD")}]},
    }
    inventory = dispatch(host, "task.collaboration", args)
    with monkeypatch.context() as cache:

        def no_rehash(*_args, **_kwargs):
            pytest.fail("unchanged committed inventory must reuse durable object mappings")

        cache.setattr("app.domains.task.services.task_git_snapshot_store.read_blobs", no_rehash)
        assert dispatch(host, "task.collaboration", args) == inventory
    sha = next(f["sha256"] for f in inventory[0]["files"] if f["path"] == "README.md")
    assert Path(store.known([sha])[sha][0]).is_relative_to(store.root)
    assert dispatch(host, "task.hibernate", {"task_id": task_id})
    assert not Path(worktree_git_dir).exists()

    def check_read(expected_sha, expected):
        found = dispatch(
            host, "task.collaboration", {"task_id": task_id, "action": "read", "data": {"sha256": expected_sha}}
        )
        assert base64.b64decode(found) == expected
        with collaboration.open_file(host, task_id, expected_sha) as output:
            assert output.read() == expected
        with collaboration.download(host, task_id, expected_sha) as download:
            assert download.size == len(expected)
            assert b"".join(download.body) == expected
        assert not checkout.exists()

    check_read(sha, b"baseline\n")
    check_read(legacy["legacy.txt"][0], raw["legacy.txt"])
    if host.pool:
        current = rotate_repository(host, source, old, monkeypatch)
        assert git_result(current, "cat-file", "-e", legacy["old-only.txt"][1]).returncode
        drain_repository(host, monkeypatch)
        assert not old.exists()
        with monkeypatch.context() as config:
            config.setattr(settings, "WORKSPACE_TRASH_TTL_HOURS", 0)
            drain_repository(host, monkeypatch)
        assert not list((host.layout.root / "trash").glob(f"repo-{old.name}-*"))
        assert git_result(current, "cat-file", "-e", legacy["old-only.txt"][1]).returncode
    check_read(sha, b"baseline\n")
    check_read(legacy["old-only.txt"][0], raw["old-only.txt"])
    with store.connect() as db:
        assert all(Path(row[0]).is_relative_to(store.root) for row in db.execute("SELECT git_dir FROM objects"))


def test_xfs_cold_migration_can_retry_after_destination_refs_were_written(host, monkeypatch):
    if not host.pool:
        pytest.skip("bare GC is specific to XFS")
    source = repository(host)
    task_id = "interrupted"
    checkout = task(host, source, task_id)
    manifest = host.layout.task_state(task_id)
    old = Path(read_json(manifest)["entries"][0]["base"])
    assert dispatch(host, "task.hibernate", {"task_id": task_id})
    host.collect(bound_urls=[str(source)], repo_pins={})
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_HEAVY_PACKS", 1)
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_MIN_FREE_MIB", 0)
    repo_gc.run_once(host, Event(), IdleNode())
    current = repo_generations.current(host.layout, old.stem)
    first_checkpoint = revision(old, cold.cold_ref(task_id))
    cleanup = host.layout.root / "state" / "repo-gc" / "cleanup.json"
    monkeypatch.setattr(settings, "WORKSPACE_REPO_GC_INTERVAL_HOURS", 0)

    def fail_binding(path, value):
        if path == manifest:
            raise OSError("interrupted before publishing task binding")
        write_json(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(repo_cold, "write_json", fail_binding)
        write_json(cleanup, {"next": 0})
        repo_gc.run_once(host, Event(), IdleNode())
    assert read_json(manifest)["entries"][0]["base"] == str(old)
    assert revision(current, cold.cold_ref(task_id)) == first_checkpoint
    dispatch(host, "task.activate", {"task_id": task_id})
    (checkout / "changed.txt").write_text("changed between migration attempts")
    write_json(manifest, {**read_json(manifest), "woke_at": 0})
    assert dispatch(host, "task.hibernate", {"task_id": task_id})
    new_checkpoint = revision(old, cold.cold_ref(task_id))
    assert new_checkpoint != first_checkpoint
    write_json(cleanup, {"next": 0})
    repo_gc.run_once(host, Event(), IdleNode())
    assert not old.exists()
    assert revision(current, cold.cold_ref(task_id)) == new_checkpoint
    dispatch(host, "task.activate", {"task_id": task_id})
    assert (checkout / "changed.txt").read_text() == "changed between migration attempts"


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
    if os.environ.get("TEST_XFS_ROOT"):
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
