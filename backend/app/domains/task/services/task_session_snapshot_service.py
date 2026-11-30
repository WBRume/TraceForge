"""Filesystem checkpoints used by task-session undo.

Blocking work runs on the bounded offload executors. Scoped worktree manifests
reference immutable objects shared by a task's turns. Successful undo removes
turns and collects unreferenced objects; failures retain compensation manifests.
Provider state is checkpointed separately.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterable
from typing import Any

from loguru import logger

from app.config import settings
from app.domains.task.services import task_snapshot_store as store


class TaskSessionSnapshotError(RuntimeError):
    def __init__(self, message: str, *, code: str = "SNAPSHOT_ERROR") -> None:
        super().__init__(message)
        self.code = code


def _task_root(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise TaskSessionSnapshotError("Task worktree path is empty", code="WORKTREE_PATH_MISSING")
    path = os.path.abspath(raw)
    if os.path.dirname(path) == path:
        raise TaskSessionSnapshotError("Refusing to snapshot a filesystem root", code="WORKTREE_PATH_INVALID")
    return path


def _run_git(cwd: str, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    from app.core.subprocess_runner import (
        GIT_REPOSITORY_ENV_VARS,
        ProcessTimeoutError,
        check_completed,
        run_git,
    )

    try:
        result = run_git(
            ["-c", "protocol.file.allow=always", *args],
            cwd=cwd,
            timeout_seconds=float(getattr(settings, "GIT_COMMAND_TIMEOUT_SECONDS", 180) or 180),
            unset_env=GIT_REPOSITORY_ENV_VARS,
        )
    except ProcessTimeoutError as exc:
        if check:
            raise TaskSessionSnapshotError(
                f"git {' '.join(args[:3])} timed out after {exc.timeout_seconds:g}s",
                code="WORKTREE_GIT_TIMEOUT",
            ) from exc
        return subprocess.CompletedProcess(args=["git", *args], returncode=-1, stdout="", stderr=str(exc))
    if check and result.returncode != 0:
        check_completed(
            result,
            error=TaskSessionSnapshotError,
            message_prefix=f"git {' '.join(args[:3])} failed",
            code="WORKTREE_GIT_ERROR",
        )
    return result


def _is_control_entry(name: str) -> bool:
    return name.lower() == ".git"


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_manifest(root: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for current, dirs, files in os.walk(root, topdown=True):
        dirs[:] = [name for name in dirs if not _is_control_entry(name)]
        for name in files:
            if _is_control_entry(name):
                continue
            path = os.path.join(current, name)
            if os.path.islink(path):
                digest = hashlib.sha256(os.readlink(path).encode("utf-8", errors="surrogatepass")).hexdigest()
                size = 0
            else:
                digest = _sha256_file(path)
                size = os.path.getsize(path)
            rel = os.path.relpath(path, root).replace("\\", "/")
            result[rel] = {"sha256": digest, "size": int(size)}
    return dict(sorted(result.items()))


def _candidate_repo_paths(task_root: str, repo_rel_paths: Iterable[str]) -> list[str]:
    values = [task_root]
    for rel in repo_rel_paths:
        raw = str(rel or "").strip()
        if raw:
            values.append(os.path.abspath(os.path.join(task_root, raw)))
    output: list[str] = []
    seen: set[str] = set()
    for candidate in values:
        normalized = os.path.normcase(os.path.abspath(candidate))
        if os.path.commonpath([os.path.normcase(task_root), normalized]) != os.path.normcase(task_root):
            raise TaskSessionSnapshotError("Repository escapes task root", code="WORKTREE_PATH_INVALID")
        if normalized in seen or not os.path.isdir(candidate):
            continue
        top = _run_git(candidate, ["rev-parse", "--show-toplevel"], check=False)
        if top.returncode < 0:
            raise TaskSessionSnapshotError("Repository discovery failed", code="SNAPSHOT_GIT_ERROR")
        if top.returncode != 0 or os.path.normcase(os.path.abspath(top.stdout.strip())) != normalized:
            continue
        seen.add(normalized)
        output.append(os.path.abspath(candidate))
    return output


def _git_state(task_root: str, repo_path: str, metadata_dir: str) -> dict[str, Any]:
    identity = _run_git(
        repo_path,
        [
            "rev-parse",
            "--path-format=absolute",
            "--absolute-git-dir",
            "--git-path",
            "index",
            "HEAD",
            "--abbrev-ref",
            "HEAD",
        ],
        check=False,
    )
    values = identity.stdout.splitlines()
    if identity.returncode == 0 and len(values) == 4:
        git_dir, index_path, head, branch = values
        branch = None if branch == "HEAD" else branch
    else:
        # Unborn repositories have no HEAD object; retain the established path.
        head_result = _run_git(repo_path, ["rev-parse", "--verify", "HEAD"], check=False)
        head = head_result.stdout.strip() if head_result.returncode == 0 else None
        branch_result = _run_git(repo_path, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
        branch = branch_result.stdout.strip() if branch_result.returncode == 0 else None
        git_dir = _run_git(repo_path, ["rev-parse", "--git-dir"]).stdout.strip()
        index_path = _run_git(repo_path, ["rev-parse", "--git-path", "index"]).stdout.strip()
    if not os.path.isabs(git_dir):
        git_dir = os.path.abspath(os.path.join(repo_path, git_dir))
    if not os.path.isabs(index_path):
        index_path = os.path.abspath(os.path.join(repo_path, index_path))
    index_copy = None
    if os.path.isfile(index_path):
        index_copy = os.path.join(metadata_dir, f"index-{len(os.listdir(metadata_dir))}.bin")
        shutil.copy2(index_path, index_copy)
    return {
        "repo_rel_path": os.path.relpath(repo_path, task_root).replace("\\", "/"),
        "repo_path": repo_path,
        "head": head,
        "branch": branch,
        "detached": branch is None,
        "git_dir": git_dir,
        "index_path": index_path,
        "index_copy": index_copy,
        "index_sha256": _sha256_file(index_path) if os.path.isfile(index_path) else None,
    }


def _write_json(path: str, payload: dict[str, Any]) -> None:
    store.write_json(path, payload)


def _tracked_paths(task_root: str, repositories: list[str]) -> set[str]:
    tracked: set[str] = set()
    for repo in repositories:
        # NUL separators preserve spaces, tabs, and newlines in filenames.
        output = _run_git(repo, ["ls-files", "--cached", "-z"]).stdout
        for name in output.split("\0"):
            if name:
                tracked.add(os.path.relpath(os.path.join(repo, name), task_root).replace("\\", "/"))
    return tracked


def _snapshot_policy() -> dict[str, Any]:
    return {
        "excluded_dirs": list(settings.TASK_SESSION_SNAPSHOT_EXCLUDED_DIRS),
        "excluded_suffixes": list(store.DEFAULT_EXCLUDED_SUFFIXES),
    }


def _capture_worktree(
    task_root: str,
    repo_rel_paths: list[str],
    checkpoint_root: str,
    object_store: str,
    policy: dict[str, Any],
    extra_tracked: set[str] | None = None,
) -> dict[str, Any]:
    metadata_dir = os.path.join(checkpoint_root, "git")
    os.makedirs(metadata_dir, exist_ok=True)
    repo_paths = _candidate_repo_paths(task_root, repo_rel_paths)
    tracked = _tracked_paths(task_root, repo_paths) | (extra_tracked or set())
    payload = {
        "version": 2,
        "task_root": task_root,
        "object_store": object_store,
        "policy": policy,
        "tracked": sorted(tracked),
        "manifest": store.capture(task_root, policy, tracked, object_store),
        "repositories": [_git_state(task_root, path, metadata_dir) for path in repo_paths],
    }
    _write_json(os.path.join(checkpoint_root, "worktree.json"), payload)
    return payload


def _create_worktree_checkpoint_sync(task_root: str, repo_rel_paths: list[str], checkpoint_root: str) -> dict[str, Any]:
    task_root = _task_root(task_root)
    object_store = os.path.abspath(os.path.dirname(checkpoint_root))
    with store.store_lock(object_store):
        return _capture_worktree(task_root, repo_rel_paths, checkpoint_root, object_store, _snapshot_policy())


def _claude_store_dir(project_path: str) -> str:
    override = str(os.environ.get("CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    home = os.path.abspath(override) if override else os.path.join(os.path.expanduser("~"), ".claude")
    key = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(project_path or ""))
    return os.path.join(home, "projects", key)


def _locate_claude_file(store_dir: str, session_id: str) -> str | None:
    sid = str(session_id or "").strip()
    if not sid or not os.path.isdir(store_dir):
        return None
    wanted = f"{sid}.jsonl"
    for current, _dirs, files in os.walk(store_dir):
        if wanted in files:
            return os.path.join(current, wanted)
    return None


def _dsh_root() -> str:
    try:
        from app.agents.adapters.dsh.dsh_adapter import dsh_sessions_root

        return dsh_sessions_root()
    except Exception:
        configured = str(getattr(settings, "DSH_SESSION_ROOT", "") or "").strip()
        return os.path.abspath(configured) if configured else os.path.join(os.path.expanduser("~"), ".dsh", "sessions")


def _provider_checkpoint_sync(
    provider: str, project_path: str, session_id: str | None, checkpoint_root: str
) -> dict[str, Any]:
    provider = str(provider or "").strip().lower()
    sid = str(session_id or "").strip() or None
    provider_dir = os.path.join(checkpoint_root, "provider")
    os.makedirs(provider_dir, exist_ok=True)
    from app.agents.session_checkpoint import session_checkpoint_adapter

    adapter = session_checkpoint_adapter(provider)
    kind, source = adapter.kind, adapter.locate(project_path, sid)

    copied = None
    if source and os.path.isfile(source):
        copied = os.path.join(provider_dir, os.path.basename(source))
        shutil.copy2(source, copied)
    elif source and os.path.isdir(source):
        copied = os.path.join(provider_dir, "session")
        shutil.copytree(source, copied)
    source_sha256 = None
    source_size = None
    record_boundary: dict[str, Any] | None = None
    if source and os.path.isfile(source):
        source_sha256 = _sha256_file(source)
        source_size = os.path.getsize(source)
        with open(source, "rb") as handle:
            content = handle.read()
        record_boundary = {
            "kind": "newline-delimited",
            "byte_end": int(source_size),
            "line_end": content.count(b"\n"),
            "ends_with_newline": content.endswith(b"\n"),
        }
    elif source and os.path.isdir(source):
        record_boundary = {
            "kind": "session-directory",
            "files": sorted(_file_manifest(source)),
        }
    payload = {
        "provider": provider,
        "kind": kind,
        "session_id": sid,
        "source": source,
        "source_exists": bool(source),
        "copy": copied,
        "source_sha256": source_sha256,
        "source_size": source_size,
        "record_boundary": record_boundary,
    }
    if copied and os.path.isfile(copied) and _sha256_file(copied) != source_sha256:
        raise ValueError("Provider changed during checkpoint capture")
    if copied and os.path.isdir(copied):
        payload["files"] = _file_manifest(copied)
        if payload["files"] != _file_manifest(source):
            raise ValueError("Provider changed during checkpoint capture")
    _write_json(os.path.join(checkpoint_root, "provider.json"), payload)
    return payload


def _atomic_copy_file(source: str, target: str) -> None:
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".restore-", dir=os.path.dirname(target))
    os.close(fd)
    try:
        shutil.copy2(source, temp_path)
        os.replace(temp_path, target)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _restore_provider_sync(
    checkpoint_root: str, provider: str, project_path: str, current_session_id: str | None
) -> None:
    with open(os.path.join(checkpoint_root, "provider.json"), encoding="utf-8") as handle:
        metadata = json.load(handle)
    from app.agents.session_checkpoint import session_checkpoint_adapter

    adapter = session_checkpoint_adapter(provider)
    if adapter.kind != metadata.get("kind"):
        raise ValueError("Provider checkpoint kind differs")
    adapter.restore(metadata, project_path, current_session_id or metadata.get("session_id"))


def _locate_provider_source_sync(
    provider: str,
    project_path: str,
    session_id: str | None,
) -> tuple[str, str | None]:
    from app.agents.session_checkpoint import session_checkpoint_adapter

    adapter = session_checkpoint_adapter(provider)
    return adapter.kind, adapter.locate(project_path, str(session_id or "").strip() or None)


def _backup_current_provider_sync(
    checkpoint_root: str,
    provider: str,
    project_path: str,
    session_id: str | None,
) -> dict[str, Any]:
    """Save the live provider state so a later restore step can compensate."""
    kind, source = _locate_provider_source_sync(provider, project_path, session_id)
    backup_dir = os.path.join(checkpoint_root, "current-provider")
    os.makedirs(backup_dir, exist_ok=True)
    copied = None
    if source and os.path.isfile(source):
        copied = os.path.join(backup_dir, os.path.basename(source))
        shutil.copy2(source, copied)
    elif source and os.path.isdir(source):
        copied = os.path.join(backup_dir, "session")
        shutil.copytree(source, copied)
    metadata = {
        "provider": str(provider or "").strip().lower(),
        "kind": kind,
        "session_id": str(session_id or "").strip() or None,
        "source": source,
        "source_exists": bool(source),
        "copy": copied,
    }
    if copied and os.path.isfile(copied):
        metadata["source_sha256"] = _sha256_file(copied)
    elif copied and os.path.isdir(copied):
        metadata["files"] = _file_manifest(copied)
    _write_json(os.path.join(checkpoint_root, "current-provider.json"), metadata)
    return metadata


def _restore_provider_backup_sync(checkpoint_root: str) -> None:
    metadata_path = os.path.join(checkpoint_root, "current-provider.json")
    if not os.path.isfile(metadata_path):
        return
    with open(metadata_path, encoding="utf-8") as handle:
        metadata = json.load(handle)
    from app.agents.session_checkpoint import session_checkpoint_adapter

    session_checkpoint_adapter(metadata["provider"]).restore(metadata, "", metadata.get("session_id"))


def _restore_worktree_sync(
    checkpoint_root: str,
    task_root: str,
    current_backup_path: str,
    *,
    managed_git_dirs: dict[str, str] | None = None,
    previous_git_dirs: dict[str, set[str]] | None = None,
    preserve_backup: bool = False,
) -> None:
    task_root = _task_root(task_root)
    with open(os.path.join(checkpoint_root, "worktree.json"), encoding="utf-8") as handle:
        metadata = json.load(handle)
    if metadata.get("version") == 4:
        from app.domains.task.services import task_git_snapshot_store

        task_git_snapshot_store.restore(
            checkpoint_root,
            task_root,
            current_backup_path,
            managed_git_dirs=managed_git_dirs,
            previous_git_dirs=previous_git_dirs,
            preserve_backup=preserve_backup,
        )
        return
    if metadata.get("version") != 2:
        raise TaskSessionSnapshotError("Unsupported checkpoint version", code="WORKTREE_CHECKPOINT_VERSION")
    object_store = metadata["object_store"]
    with store.store_lock(object_store):
        # Validate before any destructive action, including compensation backup.
        for relative in metadata["manifest"]:
            store.safe_path(task_root, relative)
        store.validate_objects(object_store, metadata["manifest"])
        if previous_git_dirs:
            from app.domains.task.services.task_git_snapshot_store import _restore_and_validate_git_controls

            _restore_and_validate_git_controls(
                checkpoint_root, task_root, metadata, managed_git_dirs, previous_git_dirs
            )
        repo_rels = [repo["repo_rel_path"] for repo in metadata["repositories"]]
        current = _capture_worktree(
            task_root,
            repo_rels,
            current_backup_path,
            object_store,
            metadata["policy"],
            set(metadata["tracked"]),
        )
        store.restore(task_root, object_store, current["manifest"], metadata["manifest"])
        # Restore only Git metadata. checkout/reset --hard/clean would modify
        # excluded paths and destroy dependencies that were intentionally omitted.
        for repo in metadata["repositories"]:
            repo_path = repo["repo_path"]
            branch, head = repo.get("branch"), repo.get("head")
            if branch:
                ref = f"refs/heads/{branch}"
                _run_git(repo_path, ["symbolic-ref", "HEAD", ref])
                _run_git(repo_path, ["update-ref", ref, head] if head else ["update-ref", "-d", ref])
            elif head:
                _run_git(repo_path, ["update-ref", "--no-deref", "HEAD", head])
            index_copy, index_path = repo.get("index_copy"), repo.get("index_path")
            if index_copy:
                _atomic_copy_file(index_copy, index_path)
            elif index_path and os.path.isfile(index_path):
                os.remove(index_path)
        # Scope is frozen at creation; ignored/build files are not verified.
        actual = store.capture(task_root, metadata["policy"], set(metadata["tracked"]), None)
        if actual != metadata["manifest"]:
            raise TaskSessionSnapshotError("Restored files differ from checkpoint", code="WORKTREE_VERIFY_FAILED")
        for repo in metadata["repositories"]:
            actual_head = _run_git(repo["repo_path"], ["rev-parse", "--verify", "HEAD"], check=False)
            head = actual_head.stdout.strip() if actual_head.returncode == 0 else None
            branch_result = _run_git(repo["repo_path"], ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
            branch = branch_result.stdout.strip() if branch_result.returncode == 0 else None
            if head != repo["head"] or branch != repo["branch"]:
                raise TaskSessionSnapshotError("Restored Git identity differs", code="WORKTREE_VERIFY_FAILED")
            index_path = repo.get("index_path")
            index_hash = _sha256_file(index_path) if index_path and os.path.isfile(index_path) else None
            if index_hash != repo["index_sha256"]:
                raise TaskSessionSnapshotError("Restored Git index differs", code="WORKTREE_VERIFY_FAILED")


def _restore_git_metadata(repositories: list[dict]) -> None:
    """Restore real indexes independently of the private snapshot index."""
    for repo in repositories:
        repo_path = repo["repo_path"]
        branch, head = repo.get("branch"), repo.get("head")
        if branch:
            ref = f"refs/heads/{branch}"
            _run_git(repo_path, ["symbolic-ref", "HEAD", ref])
            _run_git(repo_path, ["update-ref", ref, head] if head else ["update-ref", "-d", ref])
        elif head:
            _run_git(repo_path, ["update-ref", "--no-deref", "HEAD", head])
        index_copy, index_path = repo.get("index_copy"), repo.get("index_path")
        if index_copy:
            if _sha256_file(index_copy) != repo["index_sha256"]:
                raise ValueError("Snapshot Git index is corrupt")
            _atomic_copy_file(index_copy, index_path)
        elif index_path and os.path.isfile(index_path):
            os.remove(index_path)


def _directory_label(identity: str, name: str) -> str:
    # IDs are stable and authoritative; names are bounded human-readable labels.
    identity = str(identity or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", identity):
        raise TaskSessionSnapshotError("Invalid snapshot owner id", code="SNAPSHOT_OWNER_INVALID")
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).strip(" .")[:40].rstrip(" .")
    return f"{identity}_{label or 'unnamed'}"


def _cleanup_checkpoint_sync(path: str) -> None:
    path = os.path.abspath(path)
    if not os.path.basename(path).startswith("turn-"):
        raise TaskSessionSnapshotError("Invalid checkpoint cleanup path", code="SNAPSHOT_PATH_INVALID")
    object_store = os.path.dirname(path)
    with store.store_lock(object_store):
        if os.path.isdir(path):
            shutil.rmtree(path)
        store.collect(object_store)
        from app.domains.task.services import task_git_snapshot_store

        task_git_snapshot_store.collect(object_store)


def _checkpoint_store_root(
    task_root, root_override, initial_checkpoint, workspace_id, workspace_name, task_id, task_name
):
    configured_root = str(root_override or settings.TASK_SESSION_SNAPSHOT_ROOT or "").strip()
    if not configured_root:
        raise TaskSessionSnapshotError("Task session snapshot root is not configured", code="SNAPSHOT_ROOT_MISSING")
    root = os.path.abspath(configured_root)
    try:
        normalized_task_root = os.path.normcase(os.path.realpath(task_root))
        normalized_snapshot_root = os.path.normcase(os.path.realpath(root))
        if os.path.commonpath([normalized_task_root, normalized_snapshot_root]) == normalized_task_root:
            raise TaskSessionSnapshotError(
                "Task session snapshot root must be outside the task worktree",
                code="SNAPSHOT_ROOT_INSIDE_WORKTREE",
            )
    except ValueError:
        # Different Windows drives are necessarily outside one another.
        pass
    if initial_checkpoint:
        # Pin storage to creation-time ownership, even after display-name edits.
        initial_checkpoint = os.path.abspath(initial_checkpoint)
        if os.path.commonpath([os.path.normcase(root), os.path.normcase(initial_checkpoint)]) != os.path.normcase(root):
            raise TaskSessionSnapshotError("Initial checkpoint is outside snapshot root", code="SNAPSHOT_PATH_INVALID")
        with open(os.path.join(initial_checkpoint, "worktree.json"), encoding="utf-8") as handle:
            initial = json.load(handle)
        if initial.get("version") != 4 or os.path.normcase(initial["task_root"]) != os.path.normcase(task_root):
            raise TaskSessionSnapshotError("Initial checkpoint identity differs", code="SNAPSHOT_IDENTITY_CHANGED")
        root = os.path.dirname(initial_checkpoint)
        if os.path.normcase(initial["object_store"]) != os.path.normcase(root):
            raise TaskSessionSnapshotError("Initial checkpoint store differs", code="SNAPSHOT_IDENTITY_CHANGED")
        for part in initial["partitions"]:
            if not os.path.isfile(os.path.join(part["git_dir"], "index")):
                raise TaskSessionSnapshotError("Initial snapshot index is missing", code="SNAPSHOT_INDEX_MISSING")
    else:
        root = os.path.join(root, _directory_label(workspace_id, workspace_name), _directory_label(task_id, task_name))
    return root


def _create_checkpoint_sync(
    task_root: str,
    repo_rel_paths: list[str],
    provider: str,
    session_id: str | None,
    workspace_id: str,
    workspace_name: str,
    task_id: str,
    task_name: str,
    initial_checkpoint: str | None = None,
    pinned_worktree: dict | None = None,
    *,
    root_override: str | None = None,
) -> dict[str, Any]:
    if root_override is None:
        from app.workspace_host import client as workspace_host

        owner = workspace_host.owner_for_path(task_root, "tasks")
        if owner:
            if owner != task_id:
                raise TaskSessionSnapshotError("Snapshot owner differs from task", code="SNAPSHOT_OWNER_INVALID")
            return workspace_host.call(
                "task.snapshot_create",
                task_id=task_id,
                workspace_id=workspace_id,
                workspace_name=workspace_name,
                task_name=task_name,
                provider=provider,
                session_id=session_id,
                initial=initial_checkpoint,
                pinned=pinned_worktree,
            )
    task_root = _task_root(task_root)
    root = _checkpoint_store_root(
        task_root, root_override, initial_checkpoint, workspace_id, workspace_name, task_id, task_name
    )
    os.makedirs(root, exist_ok=True)
    operation_root = tempfile.mkdtemp(prefix="turn-", dir=root)
    try:
        from app.domains.task.services import task_git_snapshot_store

        with store.store_lock(root):
            if pinned_worktree is None:
                worktree = task_git_snapshot_store.capture(
                    task_root, repo_rel_paths, operation_root, root, _snapshot_policy()
                )
            else:
                worktree = task_git_snapshot_store.retain_checkpoint(
                    pinned_worktree, task_root, root, operation_root, _snapshot_policy()
                )
        provider_state = _provider_checkpoint_sync(provider, task_root, session_id, operation_root)
        return {
            "root": operation_root,
            "worktree": worktree,
            "provider": provider_state,
        }
    except Exception:
        try:
            _cleanup_checkpoint_sync(operation_root)
        except Exception:
            logger.exception("Snapshot cleanup failed after capture error: {}", operation_root)
        raise


async def create_checkpoint(
    task_root: str,
    repo_rel_paths: list[str],
    provider: str,
    session_id: str | None,
    *,
    workspace_id: str,
    workspace_name: str,
    task_id: str,
    task_name: str,
    initial_checkpoint: str | None = None,
    pinned_worktree: dict | None = None,
) -> dict[str, Any]:
    from app.core.offload import run_db
    from app.domains.local_resource import snapshots as remote
    from app.domains.local_resource.service import task_profile

    if await run_db(task_profile, task_id):
        return await remote.create(task_id, provider, session_id, initial_checkpoint=initial_checkpoint)
    import asyncio

    from app.core.offload import run_git_job

    operation = asyncio.create_task(
        run_git_job(
            _create_checkpoint_sync,
            task_root,
            repo_rel_paths,
            provider,
            session_id,
            workspace_id,
            workspace_name,
            task_id,
            task_name,
            initial_checkpoint,
            pinned_worktree,
        )
    )
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        # Cancelling an executor future does not stop its filesystem writes.
        # Keep the task lock until the worker really finishes; never publish the result.
        result = await asyncio.gather(operation, return_exceptions=True)
        if result and isinstance(result[0], dict):
            await cleanup_checkpoint(result[0]["root"])
        raise


def hosted_snapshot(checkpoint: str, action: str, **kwargs):
    from app.workspace_host import client as workspace_host

    owner = workspace_host.owner_for_path(checkpoint, "snapshots")
    if not owner:
        return False, None
    if kwargs.get("backup"):
        kwargs["backup"] = kwargs["backup"].replace("\\", "/")
    return True, workspace_host.call(
        "task.snapshot", task_id=owner, action=action, checkpoint=checkpoint.replace("\\", "/"), **kwargs
    )


async def restore_provider(
    checkpoint_root: str, provider: str, project_path: str, current_session_id: str | None
) -> None:
    from app.core.offload import run_git_job
    from app.domains.local_resource import snapshots as remote

    if checkpoint_root.startswith(remote.PREFIX):
        return await remote.action(
            checkpoint_root, "restore_provider", provider=provider, session_id=current_session_id
        )
    hosted, _ = await run_git_job(
        hosted_snapshot, checkpoint_root, "restore_provider", provider=provider, session_id=current_session_id
    )
    if not hosted:
        await run_git_job(_restore_provider_sync, checkpoint_root, provider, project_path, current_session_id)
    return None


async def backup_current_provider(
    checkpoint_root: str,
    provider: str,
    project_path: str,
    session_id: str | None,
) -> dict[str, Any]:
    from app.core.offload import run_git_job
    from app.domains.local_resource import snapshots as remote

    if checkpoint_root.startswith(remote.PREFIX):
        return await remote.action(checkpoint_root, "backup_provider", provider=provider, session_id=session_id)
    hosted, result = await run_git_job(
        hosted_snapshot, checkpoint_root, "backup_provider", provider=provider, session_id=session_id
    )
    if hosted:
        return result
    return await run_git_job(
        _backup_current_provider_sync,
        checkpoint_root,
        provider,
        project_path,
        session_id,
    )


async def restore_provider_backup(checkpoint_root: str) -> None:
    from app.core.offload import run_git_job
    from app.domains.local_resource import snapshots as remote

    if checkpoint_root.startswith(remote.PREFIX):
        return await remote.action(checkpoint_root, "restore_provider_backup")
    hosted, _ = await run_git_job(hosted_snapshot, checkpoint_root, "restore_backup")
    if not hosted:
        await run_git_job(_restore_provider_backup_sync, checkpoint_root)
    return None


def _fork_dsh_session_sync(session_id: str, target_cwd: str) -> str | None:
    """Fork the already-restored DSH prefix to a cold provider identity.

    The DSH Web Host keeps a live Agent in memory after ``session.cancel`` and
    has no public unload endpoint in the deployed API.  A new persisted
    identity is the only provider-side isolation available to TraceForge: the
    next prompt resolves it as a cold session and resumes the restored prefix.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return None
    from app.agents.adapters.dsh import session_files
    from app.agents.errors import SessionLogNotFoundError

    try:
        source_path, _source_suffix = session_files.locate_session_log(_dsh_root(), sid)
    except SessionLogNotFoundError:
        # A task may have a session id before its first provider event.  In
        # that case there is no persisted DSH session to fork.
        return None
    new_id = f"session-tf-revert-{uuid.uuid4().hex}"
    try:
        session_files.fork_session_log(
            _dsh_root(),
            sid,
            new_session_id=new_id,
            target_cwd=str(target_cwd or ""),
            contiguous_prefix=True,
        )
        target_path, _target_suffix = session_files.locate_session_log(_dsh_root(), new_id)
        source_dir = os.path.dirname(source_path)
        target_dir = os.path.dirname(target_path)
        # ``fork_session_log`` is the existing safe log/header implementation;
        # copy the remaining session sidecars as well so attachments and other
        # provider metadata survive the identity switch.
        for entry in os.listdir(source_dir):
            # Never copy an alternate physical session log into the target
            # directory.  A stale .jsonl alongside .jsonl.zstd would be
            # selected first by locate_session_log and reintroduce corruption.
            if entry in {"session.jsonl", "session.jsonl.zstd"}:
                continue
            source_entry = os.path.join(source_dir, entry)
            target_entry = os.path.join(target_dir, entry)
            if os.path.isdir(source_entry):
                shutil.copytree(source_entry, target_entry)
            else:
                shutil.copy2(source_entry, target_entry)
    except Exception as exc:
        raise TaskSessionSnapshotError(
            "Restored DSH session could not be isolated",
            code="DSH_SESSION_FORK_FAILED",
        ) from exc
    return new_id


def _cleanup_dsh_session_sync(session_id: str) -> None:
    """Remove one exact TraceForge-created DSH fork, if it exists."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    from app.agents.adapters.dsh import session_files

    try:
        log_path, _suffix = session_files.locate_session_log(_dsh_root(), sid)
    except Exception:
        return
    shutil.rmtree(os.path.dirname(log_path), ignore_errors=False)


async def fork_dsh_session(session_id: str, target_cwd: str, *, checkpoint_root: str | None = None) -> str | None:
    from app.core.offload import run_file_job
    from app.domains.local_resource import snapshots as remote

    if checkpoint_root and checkpoint_root.startswith(remote.PREFIX):
        return (await remote.action(checkpoint_root, "fork_dsh", provider="dsh", session_id=session_id))["session_id"]
    return await run_file_job(_fork_dsh_session_sync, session_id, target_cwd)


async def cleanup_dsh_session(session_id: str, *, checkpoint_root: str | None = None) -> None:
    from app.core.offload import run_file_job
    from app.domains.local_resource import snapshots as remote

    if checkpoint_root and checkpoint_root.startswith(remote.PREFIX):
        return await remote.action(checkpoint_root, "cleanup_dsh", provider="dsh", session_id=session_id)
    await run_file_job(_cleanup_dsh_session_sync, session_id)
    return None


async def restore_worktree(checkpoint_root: str, task_root: str, current_backup_path: str) -> None:
    from app.core.offload import run_git_job
    from app.domains.local_resource import snapshots as remote

    if checkpoint_root.startswith(remote.PREFIX):
        return await remote.action(checkpoint_root, "restore_worktree", backup_path=current_backup_path)
    hosted, _ = await run_git_job(hosted_snapshot, checkpoint_root, "restore", backup=current_backup_path)
    if not hosted:
        await run_git_job(_restore_worktree_sync, checkpoint_root, task_root, current_backup_path)
    return None


async def cleanup_checkpoint(path: str | None) -> None:
    from app.domains.local_resource import snapshots as remote

    if path and path.startswith(remote.PREFIX):
        return await remote.action(path, "cleanup")
    if path:
        from app.core.offload import run_file_job

        hosted, _ = await run_file_job(hosted_snapshot, path, "cleanup")
        if not hosted:
            await run_file_job(_cleanup_checkpoint_sync, path)
    return None


async def checkpoint_exists(checkpoint_root: str) -> bool:
    from app.core.offload import run_file_job
    from app.domains.local_resource import snapshots as remote

    if checkpoint_root.startswith(remote.PREFIX):
        return bool((await remote.action(checkpoint_root, "exists"))["exists"])
    hosted, result = await run_file_job(hosted_snapshot, checkpoint_root, "exists")
    if hosted:
        return result
    return await run_file_job(os.path.isfile, os.path.join(checkpoint_root, "worktree.json"))
