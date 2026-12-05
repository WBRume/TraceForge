"""Run existing collaboration content operations with a node-owned object store."""

import base64
import os
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from app.domains.task.services.git_worktree_service import GitWorktreeError
from app.domains.workspace_collaboration import content, review, workspace_review

from . import binary, repo_generations
from .layout import inside, read_json, segment

STORE_ACTIONS = frozenset(
    {
        "put",
        "read",
        "has",
        "describe",
        "validate",
        "read_journal",
        "write_journal",
        "input_journals",
        "attach_content",
        "record",
        "bind",
    }
)


def _store_root(host, task_id):
    snapshots = host.layout.root / "snapshots"
    return inside(snapshots, snapshots / "collaboration" / segment(task_id))


@contextmanager
def _legacy_directories(host, task_id):
    state = host.require_state(task_id)
    bases = {base for base, _, _ in host._entries(task_id, state)}
    if host.pool:
        for key in {repo_generations.key_for(base.name) for base in bases}:
            route = repo_generations.route(host.layout, key)
            for name in filter(None, (route["current"], route["retired"])):
                bases.add(repo_generations.generation(host.layout, key, name))
        guard = host._use_repositories(bases)
    else:
        guard = host.layout.lock("workspace-path", os.path.normcase(state["workspace"]), shared=True)
    with guard:
        directories = (base if host.storage.bare else inside(base, base / ".git") for base in sorted(bases))
        yield (str(directory) for directory in directories if (directory / "objects").is_dir())


def object_store(host, task_id: str) -> content.ObjectStore:
    host.require_state(task_id)
    return content.ObjectStore(
        task_id,
        root=str(_store_root(host, task_id)),
        managed=True,
        legacy_sources=partial(_legacy_directories, host, task_id),
        artifacts=host.storage.commit_artifacts,
    )


def preserve_generation(host, base, job):
    from app.domains.task.services.task_git_snapshot_store import shadow_git

    def run(directory, args, data=b""):
        return job(Path(directory), "--git-dir=.", *args, data=data) if job else shadow_git(directory, args, data)

    source = str(base)
    for path in (host.layout.root / "state").glob("*.json"):
        if not any(source in entry.get("previous_bases", ()) for entry in read_json(path, {}).get("entries", ())):
            continue
        task_id = path.stem
        if not (_store_root(host, task_id) / "git-objects.sqlite3").is_file():
            continue
        with host.layout.lock("collaboration-store", segment(task_id), shared=True, timeout=0):
            if (_store_root(host, task_id) / "git-objects.sqlite3").is_file() and path.is_file():
                object_store(host, task_id).git_objects.seal_generation(base, run)


def put_file(host, task_id: str, sha256: str, source) -> dict:
    with host.layout.lock("collaboration-store", segment(task_id), shared=True):
        store = object_store(host, task_id)
        return {"sha256": sha256, "size": store.git_objects.put_file(source, sha256)}


def open_file(host, task_id: str, sha256: str):
    output = binary.temporary_file(host.layout.transfers)
    try:
        with host.layout.lock("collaboration-store", segment(task_id), shared=True):
            object_store(host, task_id).git_objects.copy_to(sha256, output)
        return output
    except BaseException:
        output.close()
        raise


@contextmanager
def download(host, task_id: str, sha256: str):
    with (
        host.layout.lock("collaboration-store", segment(task_id), shared=True),
        object_store(host, task_id).git_objects.download(sha256) as transfer,
    ):
        yield transfer


def execute(disk, task_id: str, action: str, data: dict):
    task_root = disk.layout.task(task_id)
    snapshots = disk.layout.root / "snapshots"
    store = object_store(disk.host, task_id)
    repositories = data.get("repositories", [])
    for entry in repositories:
        disk.repository(task_id, entry["rel_path"])
    if action == "bind":
        checkpoint = disk.checkpoint(task_id, data["checkpoint"])
        return store.bind(str(checkpoint), str(task_root), snapshot_root=str(snapshots))
    if action in {"capture", "capture_initial"}:
        return _capture(task_root, store, repositories, action, data)
    if action == "committed":
        return review.committed_inventory(str(task_root), repositories, store, canonical=data.get("canonical", False))
    if action == "checkpoint":
        root = disk.checkpoint(task_id, data["checkpoint"])
        task = SimpleNamespace(project_path=str(task_root))
        return review._checkpoint_inventory(root / "worktree.json", task, repositories, store)
    if action == "workspace_review":
        checkpoint = data.get("checkpoint")
        manifest = disk.checkpoint(task_id, checkpoint) / "worktree.json" if checkpoint else None
        return workspace_review.capture_diff(
            task_root, store, data["repository_paths"], data["generation"], data["revision"], manifest, data["running"]
        )
    if action == "tracked":
        root = disk.repository(task_id, data["relative"])
        modes = content._tracked_modes(root, data.get("paths"))
        return {
            "modes": modes,
            "placeholders": sorted(content.windows_link_placeholder_paths(root)) if data["links"] else [],
        }
    if action == "apply":
        for manifest in (data["baseline"], data["target"]):
            if manifest.get("task_id") != task_id:
                raise GitWorktreeError("协同快照不属于当前任务。", status_code=400)
            for entry in manifest["repositories"]:
                disk.repository(task_id, entry["rel_path"])
        return content.apply_manifest(
            task_root, data["baseline"], data["target"], store, data["operation_id"], recover=data["recover"]
        )
    if action == "attach_content":
        return content.attach_capture(store.root, data["content_key"], segment(data["snapshot_id"]))
    if action == "record":
        return store.snapshot_record(segment(data["snapshot_id"]))
    return _objects(store, action, data)


def _capture(task_root, store, repositories, action, data):
    from app.domains.workspace_collaboration import initial_delivery

    if action == "capture_initial":
        return initial_delivery.capture(task_root, store, repositories, segment(data["snapshot_id"]))
    return content.capture_task(task_root, store, repositories, stable=data["stable"])


def _objects(store, action, data):
    if action == "read":
        try:
            return base64.b64encode(store.read(data["sha256"])).decode()
        except FileNotFoundError:
            return None
    if action == "put":
        return store.put(base64.b64decode(data["body"], validate=True), data.get("sha256"))
    if action == "has":
        return sorted(store.has_many(data["hashes"]))
    if action == "describe":
        return store.object_sizes(data["hashes"])
    if action == "validate":
        try:
            store.validate_objects(data["entries"])
        except FileNotFoundError:
            return False
        return True
    if action == "input_journals":
        return store.input_journals(data["submission_id"])
    if action == "read_journal":
        return store.read_journal(data["operation_id"])
    if action == "write_journal":
        return store.journal(data["operation_id"], data["value"])
    raise GitWorktreeError("未知协同存储操作。", status_code=422)
