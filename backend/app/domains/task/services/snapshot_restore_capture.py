"""Use a witnessed task cut for compensation and restore verification."""

import os
from pathlib import Path

from app.domains.task.services import snapshot_restore_files
from app.domains.task.services import task_snapshot_store as files


def begin(root: str, object_store: str, *, managed: bool):
    if managed:
        from app.domains.workspace_collaboration import change_journal

        return change_journal.get(Path(root), object_store)
    return None


def _git_controls(payload):
    return {
        (repo["repo_rel_path"], repo["git_dir"], repo["head"], repo["branch"], repo["index_sha256"])
        for repo in payload["repositories"]
    }


def backup(cut, root: str, destination: str, desired: dict):
    from app.domains.task.services import task_git_snapshot_store as git_store

    if cut is not None:
        from app.domains.workspace_collaboration.incremental_capture import capture_worktree

        previous = cut.payload or (cut.seed[1] if cut.seed else None)
        changed = cut.journal.drain()
        # Restoration owns the watcher cursor. No collaboration or failed
        # restore can reuse the pre-mutation cut after this point.
        cut.payload = cut.repositories = cut.seed = None
        cut.stable_checkpoint = None
        if (
            previous
            and previous["policy"] == desired["policy"]
            and set(desired["tracked"]).issubset(previous["tracked"])
        ):
            capture = capture_worktree(Path(root), Path(destination), previous, changed, stable=True)
            if capture is not None:
                payload, _, _ = capture
                if _git_controls(payload) == _git_controls(previous):
                    return payload, "journal"
    return git_store.capture(
        root,
        [repo["repo_rel_path"] for repo in desired["repositories"]],
        destination,
        desired["object_store"],
        desired["policy"],
        set(desired["tracked"]),
    ), "inventory"


def verify(cut, root: str, saved: dict, current: dict, changed: set[str], installed: dict) -> bool:
    if cut is None:
        return False
    hints = cut.journal.drain()
    if hints is None:
        return False
    saved_dirs = set(saved["directories"])
    old_dirs = set(current["directories"])
    directories = saved_dirs ^ old_dirs
    controls = {
        ".git" if repo["repo_rel_path"] == "." else repo["repo_rel_path"] + "/.git"
        for repo in [*saved["repositories"], *current["repositories"]]
    }
    for name in hints.keys() - changed - directories - controls:
        if files.excluded(name, saved["policy"]) and name not in saved["modes"] and name not in current["modes"]:
            continue
        full = files.safe_path(root, name)
        if name in saved_dirs & old_dirs and os.path.isdir(full) and not os.path.islink(full) and hints[name] == {2}:
            continue
        if Path(name).name.startswith(".restore-") and not os.path.lexists(full):
            continue
        return False
    for name, seal in installed.items():
        if snapshot_restore_files.stamp(files.safe_path(root, name)) != seal:
            raise ValueError("Restored file changed during verification")
    for name in changed - installed.keys():
        full = files.safe_path(root, name)
        if os.path.lexists(full) and not (name in saved_dirs and os.path.isdir(full) and not os.path.islink(full)):
            raise ValueError("Restored deletion differs from checkpoint")
    for name in saved_dirs - old_dirs:
        full = files.safe_path(root, name)
        if not os.path.isdir(full) or os.path.islink(full) or files.is_junction(full):
            raise ValueError("Restored directory differs from checkpoint")
    return True
