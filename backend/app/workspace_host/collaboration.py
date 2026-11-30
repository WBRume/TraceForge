"""Run existing collaboration content operations with a node-owned object store."""

import base64
from types import SimpleNamespace

from app.domains.task.services.git_worktree_service import GitWorktreeError
from app.domains.workspace_collaboration import content, review, workspace_review

from .layout import inside, segment


def execute(disk, task_id: str, action: str, data: dict):
    task_root = disk.layout.task(task_id)
    snapshots = disk.layout.root / "snapshots"
    store = content.ObjectStore(task_id, root=str(inside(snapshots, snapshots / "collaboration" / task_id)))
    repositories = data.get("repositories", [])
    for entry in repositories:
        disk.repository(task_id, entry["rel_path"])
    if action == "bind":
        checkpoint = disk.checkpoint(task_id, data["checkpoint"])
        return store.bind(str(checkpoint), str(task_root), snapshot_root=str(snapshots))
    if action == "capture":
        return content.capture_task(task_root, store, repositories, stable=data["stable"])
    if action == "committed":
        return review.committed_inventory(str(task_root), repositories, store)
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
    if action == "attach":
        return store.attach_snapshot(repositories, segment(data["snapshot_id"]))
    if action == "record":
        return store.snapshot_record(segment(data["snapshot_id"]))
    return _objects(store, action, data)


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
    if action == "validate":
        try:
            store.validate_objects(data["entries"])
        except FileNotFoundError:
            return False
        return True
    if action == "input_journals":
        return store.input_journals(data["submission_id"])
    raise GitWorktreeError("未知协同存储操作。", status_code=422)
