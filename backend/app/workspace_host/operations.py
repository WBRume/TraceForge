"""Allowlisted workspace operations and shared request validation."""

import base64
import hashlib
import re
import shutil
import tempfile
import time
from contextlib import ExitStack, nullcontext
from dataclasses import asdict
from functools import lru_cache, partial
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from uuid import UUID

from pydantic import ValidationError, validate_call

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError

from . import repo_generations
from .host import WorkspaceHost
from .layout import inside, relative, segment
from .repository import allowed_url, git, git_result, validate_commit


class DiskOperations:
    def __init__(self, host: WorkspaceHost):
        self.host = host
        self.layout = host.layout

    def repository(self, task_id: str, path: str) -> Path:
        root = self.layout.task(task_id)
        if path not in {entry["relative"] for entry in self.host.require_state(task_id)["entries"]}:
            raise GitWorktreeError("仓库不属于当前任务。", status_code=400)
        return inside(root, root / relative(path), equal=True)

    def refs(self, url: str) -> list:
        from app.domains.management.services.git_ref_service import parse_ls_remote_output

        output = git(self.layout.root, "ls-remote", "--heads", "--tags", "--", allowed_url(self.layout, url))
        return parse_ls_remote_output(output)

    def collaboration(self, task_id: str, action: str, data: dict):
        from .collaboration import execute

        return execute(self, task_id, action, data)

    def checkout_state(self, task_id: str) -> dict:
        from app.domains.task.services.task_repository_details import read_commit_info

        return {
            entry["relative"]: {
                "head": read_commit_info(str(worktree), git(worktree, "rev-parse", "HEAD")),
                "branch": git(worktree, "rev-parse", "--abbrev-ref", "HEAD"),
            }
            for _, worktree, entry in self.host._entries(task_id, self.host.require_state(task_id))
        }

    def checkpoint(self, task_id: str, value: str) -> Path:
        from .client import compensation_name

        path = self.layout.scoped("snapshots", value)
        parts = path.relative_to(self.layout.root / "snapshots").parts
        if (
            len(parts) not in {3, 4}
            or not parts[1].startswith(task_id + "_")
            or not parts[2].startswith("turn-")
            or (len(parts) == 4 and not compensation_name(parts[3]))
        ):
            raise GitWorktreeError("快照不属于当前任务。", status_code=400)
        return path

    def create_snapshot(
        self,
        task_id: str,
        workspace_id: str,
        workspace_name: str,
        task_name: str,
        provider: Literal["opencode", "none", "claude", "dsh"],
        session_id: str | None = None,
        initial: str | None = None,
        pinned: dict | None = None,
        seed_initial: bool = False,
    ) -> dict:
        from app.domains.task.services import task_session_snapshot_service as snapshots

        if session_id:
            segment(session_id)
        if pinned:
            # Pinned collaboration snapshots also have node-owned Git stores.
            for part in pinned.get("partitions", []):
                self.layout.scoped("snapshots", part["git_dir"])
                relative(part["relative"])
        state = self.host.require_state(task_id)
        seed_initial = seed_initial and provider == "none" and not (initial or pinned or session_id) and state["ready"]
        with ExitStack() as leases:
            backend = self.host.storage.snapshots(list(self.host._entries(task_id, state)), leases)
            return snapshots._create_checkpoint_sync(
                str(self.layout.task(task_id)),
                [entry["relative"] for entry in state["entries"]],
                provider,
                session_id,
                segment(workspace_id),
                workspace_name,
                task_id,
                task_name,
                initial_checkpoint=str(self.checkpoint(task_id, initial)) if initial else None,
                pinned_worktree=pinned,
                root_override=str(self.layout.root / "snapshots"),
                seed_initial=seed_initial,
                seed_worktree=backend.seed if seed_initial else None,
            )

    def snapshot(
        self,
        task_id: str,
        action: Literal["exists", "cleanup", "restore", "restore_provider", "backup_provider", "restore_backup"],
        checkpoint: str,
        provider: Literal["opencode", "none", "claude", "dsh"] = "none",
        session_id: str | None = None,
        backup: str | None = None,
        preserve_backup: bool = False,
    ):
        from app.domains.task.services import task_session_snapshot_service as snapshots

        root = self.checkpoint(task_id, checkpoint)
        if action == "exists":
            return (root / "worktree.json").is_file()
        if action == "cleanup":
            if root.is_dir():
                snapshots._cleanup_checkpoint_sync(str(root))
            return None
        if action == "restore":
            root_parent = root.parent if not root.name.startswith("turn-") else root
            current = (
                self.checkpoint(task_id, backup) if backup else inside(root_parent, root_parent / "current-worktree")
            )
            if current.parent != root_parent or current == root:
                raise GitWorktreeError("恢复备份路径无效。", status_code=400)
            entries = list(self.host._entries(task_id, self.host.require_state(task_id)))
            admins = {str(worktree): str(self.host.storage.admin_parent(base)) for base, worktree, _ in entries}
            previous = {
                str(worktree): repo_generations.previous_admin_dirs(self.layout, base, entry)
                for base, worktree, entry in entries
                if entry.get("previous_bases")
            }
            with ExitStack() as leases:
                backend = self.host.storage.snapshots(entries, leases)
                return snapshots._restore_worktree_sync(
                    str(root),
                    str(self.layout.task(task_id)),
                    str(current),
                    managed_git_dirs=admins,
                    previous_git_dirs=previous or None,
                    preserve_backup=preserve_backup,
                    clone_file=backend.clone_file,
                )
        if session_id:
            segment(session_id)
        if action == "restore_backup":
            return snapshots._restore_provider_backup_sync(str(root))
        if action == "backup_provider":
            return snapshots._backup_current_provider_sync(
                str(root), provider, str(self.layout.task(task_id)), session_id
            )
        return snapshots._restore_provider_sync(str(root), provider, str(self.layout.task(task_id)), session_id)

    def documents(
        self,
        task_id: str,
        action: Literal["list", "read", "save"],
        roots: list[str],
        initial: str | None = None,
        section: str | None = None,
        path: str | None = None,
        content: str | None = None,
    ) -> dict:
        from app.domains.task.services.task_workspace import documents

        root = self.layout.task(task_id)
        for name in [*roots, *([path] if path else [])]:
            inside(root, root / relative(name), equal=True)
        task = SimpleNamespace(
            id=task_id,
            project_path=str(root),
            workspace=SimpleNamespace(plan_doc_roots=roots),
            task_meta_json={
                "initial_workspace_checkpoint": str(self.checkpoint(task_id, initial)) if initial else None
            },
        )
        if action == "list":
            return documents.list_plan_docs(task)
        if action == "read":
            return documents.read_plan_doc(task, section, path=path)
        if content is None:
            raise GitWorktreeError("缺少文档内容。", status_code=400)
        return documents.save_plan_doc(task, section, content, path=path)

    def patch(self, task_id: str, path: str, url: str | None, branch: str, baseline: str | None = None) -> dict | None:
        from app.domains.task.services.git_patch_service import GitPatchError, _generate_patch_snapshot_for_repo

        try:
            snapshot = _generate_patch_snapshot_for_repo(
                str(self.repository(task_id, path)),
                base_repo_url=url,
                base_branch_hint=branch,
                base_commit_hint=baseline,
                task_id=task_id,
            )
        except GitPatchError as exc:
            if "No changes" in str(exc):
                return None
            raise
        return asdict(snapshot)

    def initialize(
        self,
        task_id: str,
        action: Literal["verify", "fetch", "reset", "clean"],
        repositories: list[str],
        protected: list[str],
        repository: dict | None = None,
    ):
        from app.domains.task.services.initialization import worktree

        root = str(self.layout.task(task_id))
        for path in repositories:
            self.repository(task_id, path)
        if action == "verify":
            return None
        if action == "clean":
            return worktree.clean_root(root, [{"rel_path": path} for path in repositories], protected)
        if not repository or repository.get("rel_path") not in repositories:
            raise GitWorktreeError("初始化仓库不存在。", status_code=400)
        repo = self.repository(task_id, repository["rel_path"])
        base = next(
            base for base, path, _ in self.host._entries(task_id, self.host.require_state(task_id)) if path == repo
        )
        if action == "fetch":
            allowed_url(self.layout, repository["url"])
            if self.host.pool:
                result = worktree.fetch(root, repository, shared=True)
                validate_commit(str(repo), result["target"], guard_links=True)
                return result
            with self.layout.repository_use(base):
                with self.layout.repository_lock(base):
                    result = worktree.fetch(root, repository)
                validate_commit(str(repo), result["target"], guard_links=True)
            return result
        target = repository.get("target")
        if (
            not isinstance(target, str)
            or len(target) not in {40, 64}
            or any(c not in "0123456789abcdef" for c in target)
        ):
            raise GitWorktreeError("任务初始化缺少固定的目标提交。", status_code=400)
        with nullcontext() if self.host.pool else self.layout.repository_lock(base):
            return worktree.reset(root, repository)

    def skills(self, task_id: str, root: str, files: list[dict[str, str]], preserve: bool) -> list[str]:
        from app.domains.skill.services.runtime import materialization as runtime

        if root not in {".opencode/skills", ".claude/skills", ".agents/skills", ".dsh/skills"}:
            raise GitWorktreeError("技能目录无效。", status_code=400)
        task = self.layout.task(task_id)
        target = inside(task, task / root)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".skills-", dir=target.parent) as directory:
            staging = Path(directory) / "skills"
            staging.mkdir()
            folders = set()
            for entry in files:
                path = relative(entry["path"])
                if not path.startswith(root + "/"):
                    raise GitWorktreeError("技能文件超出技能目录。", status_code=400)
                destination = inside(staging, staging / path.removeprefix(root + "/"))
                body = base64.b64decode(entry["content"], validate=True)
                if hashlib.sha256(body).hexdigest() != entry["sha256"]:
                    raise GitWorktreeError("技能文件校验失败。", status_code=422)
                folders.add(destination.relative_to(staging).parts[0])
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(body)
            if preserve:
                installed = runtime._read_runtime_manifest(str(staging))
                preserved = runtime._preserve_existing_runtime_skill_dirs(
                    source_dir=str(target),
                    target_dir=str(staging),
                    current_skill_ids={item["skill_id"] for item in installed},
                    used_folders=folders,
                )
                if preserved:
                    runtime._write_runtime_manifest(str(staging), installed + preserved)
            old = Path(directory) / "previous"
            if target.exists():
                target.rename(old)
            try:
                staging.rename(target)
            except OSError:
                if old.exists():
                    old.rename(target)
                raise
        return [str(target)]

    def skill_file(
        self,
        task_id: str,
        root: str,
        action: Literal["manifest", "tree", "read", "write"],
        folder: str | None = None,
        path: str | None = None,
        content: str = "",
    ) -> dict:
        from app.domains.skill.services import task_skill_runtime_service as runtime
        from app.domains.skill.services.runtime.materialization import _read_runtime_manifest

        if root not in {".opencode/skills", ".claude/skills", ".agents/skills", ".dsh/skills"}:
            raise GitWorktreeError("技能目录无效。", status_code=400)
        owner = self.layout.task(task_id)
        target = inside(owner, owner / root)
        if action == "manifest":
            folders = (
                [
                    child.name
                    for child in target.iterdir()
                    if child.is_dir() and not child.is_symlink() and not child.name.startswith(".")
                ]
                if target.is_dir()
                else []
            )
            return {"items": _read_runtime_manifest(str(target)), "folders": sorted(folders, key=str.casefold)}
        if not folder or "/" in relative(folder) or folder == ".":
            raise GitWorktreeError("技能副本标识无效。", status_code=400)
        directory = inside(target, target / folder)
        if action == "tree":
            return {"tree": runtime.runtime_skill_tree(str(directory))}
        if not path:
            raise GitWorktreeError("文件路径不能为空。", status_code=400)
        name = relative(path)
        inside(directory, directory / name)
        if action == "read":
            return runtime.runtime_skill_read(str(directory), name)
        return runtime.runtime_skill_write(str(directory), name, content)

    def rules(self, task_id: str, entries: list[str]) -> list[dict[str, str]]:
        from app.domains.task.services.task_doc_scan import iter_task_rule_docs

        root = self.layout.task(task_id)
        for name in entries:
            inside(root, root / relative(name), equal=True)
        return [
            {"path": path.relative_to(root).as_posix(), "content": path.read_text(encoding="utf-8", errors="ignore")}
            for path in iter_task_rule_docs(root, entries)
        ]

    def archive_snapshots(self, task_id: str, workspace_id: str) -> None:
        root = self.layout.root / "snapshots"
        for workspace in root.glob(segment(workspace_id) + "_*"):
            for task in inside(root, workspace).glob(segment(task_id) + "_*"):
                shutil.rmtree(inside(root, task))
        updates = inside(root, root / "repository-updates" / segment(task_id))
        if updates.is_dir():
            shutil.rmtree(updates)
        collaboration = inside(root, root / "collaboration" / task_id)
        if collaboration.is_dir():
            shutil.rmtree(collaboration)

    def remove_asset(self, task_id: str, asset_id: str, version_id: str, name: str) -> None:
        from .asset_files import remove

        remove(self.host, task_id, asset_id, version_id, name)

    def spec_materialize(self, task_id: str, asset_id: str, version_id: str, name: str) -> str:
        from .asset_files import materialize_spec

        return materialize_spec(self.host, task_id, asset_id, version_id, name)

    def claude_catalog(self, task_id: str) -> dict:
        from app.agents.adapters.claude_code.models import model_catalog

        return model_catalog(str(self.layout.task(task_id)))

    def human_delta(
        self,
        task_id: str,
        repository: str,
        source_type: Literal["COMMIT", "MR", "FILE_PATH"],
        baseline: str,
        source_ref: str = "",
        paths: list[str] | None = None,
    ) -> str:
        worktree = self.repository(task_id, repository)
        base = next(
            base for base, path, _ in self.host._entries(task_id, self.host.require_state(task_id)) if path == worktree
        )
        refs = [baseline] if source_type == "FILE_PATH" else [baseline, source_ref]
        if any(not re.fullmatch(r"[a-fA-F0-9]{4,64}", sha) for sha in refs):
            raise GitWorktreeError("证据中缺少有效的 Git 提交标识。", status_code=422)

        def missing():
            return any(git_result(base, "cat-file", "-e", sha + "^{commit}").returncode for sha in refs)

        with nullcontext() if self.host.pool else self.layout.repository_lock(base):
            if missing():
                if self.host.pool:
                    with self.layout.lock("repo-fetch-all", base.name):
                        if missing():
                            git(
                                base,
                                "fetch",
                                "--no-tags",
                                "--no-recurse-submodules",
                                "--no-write-fetch-head",
                                "--refmap=",
                                "--",
                                "origin",
                                "+refs/heads/*:refs/workspace/fetch/delta/*",
                            )
                else:
                    git(base, "fetch", "--no-tags", "--no-recurse-submodules", "origin")
            for sha in refs:
                git(base, "rev-parse", "--verify", sha + "^{commit}")
        if source_type == "FILE_PATH":
            selected = [relative(path) for path in paths or []]
            if not selected:
                raise GitWorktreeError("文件证据缺少仓库相对路径。", status_code=422)
            return git(worktree, "--literal-pathspecs", "diff", "--binary", "--find-renames", baseline, "--", *selected)
        return git(base, "diff", "--binary", "--find-renames", f"{baseline}..{source_ref}", "--")

    def prune(self, task_id: str, workspace_id: str, keep: list[str], update_id: str | None = None) -> None:
        from app.domains.task.services.task_session_snapshot_service import _cleanup_checkpoint_sync

        protected = set()
        for item in keep:
            path = self.checkpoint(task_id, item.replace("\\", "/"))
            protected.add(path if path.name.startswith("turn-") else path.parent)
        root = self.layout.root / "snapshots"
        cutoff = time.time() - settings.WORKSPACE_UNDO_TTL_HOURS * 3600
        for workspace in root.glob(segment(workspace_id) + "_*"):
            for task in inside(root, workspace).glob(segment(task_id) + "_*"):
                for checkpoint in inside(root, task).glob("turn-*"):
                    path = self.checkpoint(task_id, str(checkpoint))
                    if path not in protected and path.is_dir() and path.stat().st_mtime < cutoff:
                        _cleanup_checkpoint_sync(str(path))
        from . import candidates

        updates = inside(root, root / "repository-updates" / task_id)
        for path in updates.iterdir() if updates.is_dir() else ():
            candidate_cutoff = time.time() - settings.WORKSPACE_UPDATE_CANDIDATE_TTL_HOURS * 3600
            if (
                path.name != update_id
                and path.is_dir()
                and not path.is_symlink()
                and path.stat().st_mtime < candidate_cutoff
            ):
                candidates.discard(self.host, task_id, inside(updates, path), keep_journal=True)

    def repository_update(
        self,
        task_id: str,
        action: Literal[
            "prepare",
            "compare",
            "list",
            "detail",
            "resolve",
            "conflicts",
            "finish",
            "install",
            "discard",
            "adapt_create",
            "adapt_check",
            "adapt_inspect",
        ],
        operation_id: UUID,
        candidate: str = "candidate",
        repository: dict | None = None,
        options: dict | None = None,
    ):
        from app.domains.task.services.repository_updates import files

        from . import candidates

        updates = self.layout.root / "snapshots" / "repository-updates" / task_id
        directory = inside(self.layout.root / "snapshots", updates / str(operation_id))
        if action == "discard":
            candidates.discard(self.host, task_id, directory, keep_journal=bool((options or {}).get("keep_journal")))
            return None
        if candidate != "candidate" and not (candidate.startswith("a-") and UUID(candidate[2:]).hex == candidate[2:]):
            raise GitWorktreeError("代码更新候选目录无效。", status_code=422)
        candidate_root = inside(directory, directory / candidate)
        if action == "adapt_inspect":
            if not candidate_root.is_dir():
                raise GitWorktreeError("候选代码目录不存在。", status_code=404)
            return str(candidate_root)
        original = self.repository(task_id, repository["rel_path"])
        staging = inside(candidate_root, candidate_root / repository["rel_path"])
        base = next(
            base
            for base, worktree, _ in self.host._entries(task_id, self.host.require_state(task_id))
            if worktree == original
        )
        if action == "adapt_create":
            if self.host.pool and repository.get("linked_candidate"):
                candidates.adapt(self.host, base, staging, repository)
                return str(candidate_root)
            preview = inside(directory, directory / "candidate" / repository["rel_path"])
            if staging.is_dir():
                shutil.rmtree(staging)
            files.create_adaptation(preview, staging, repository["target"])
            return str(candidate_root)
        if action == "adapt_check":
            files.validate_adaptation(staging, repository)
            return None
        if action == "prepare":
            allowed_url(self.layout, repository["url"])
            if self.host.pool:
                return candidates.prepare(self.host, base, original, staging, repository)
        lock_repo = partial(self.layout.repository_lock, base)
        args = (action, original, staging, repository, {**(options or {}), "retry": True})
        if self.host.pool:
            return files.execute(*args, lock_repo=lock_repo)
        with lock_repo() if action in {"finish", "install"} else nullcontext():
            return files.execute(*args)


HOST_OPERATIONS = {
    "workspace.create": "create_workspace",
    "workspace.prepare": "prepare_repository",
    "workspace.prepare_batch": "prepare_workspace",
    "workspace.rollback_creation": "rollback_workspace_creation",
    "workspace.archive": "archive_workspace",
    "workspace.preview_prepare": "prepare_preview",
    "workspace.preview_result": "preview_result",
    "workspace.preview_release": "release_preview",
    "workspace.scan_repository": "scan_repository",
    "task.register": "register",
    "task.materialize": "materialize",
    "task.activate": "activate",
    "task.hibernate": "hibernate",
    "task.release": "release",
    "node.collect": "collect",
}
DISK_OPERATIONS = {
    "workspace.refs": "refs",
    "task.inspect": "checkout_state",
    "task.snapshot_create": "create_snapshot",
    "task.snapshot": "snapshot",
    "task.documents": "documents",
    "task.patch": "patch",
    "task.initialize": "initialize",
    "task.skills": "skills",
    "task.skill_file": "skill_file",
    "task.rules": "rules",
    "task.archive_snapshots": "archive_snapshots",
    "task.asset_remove": "remove_asset",
    "task.spec_materialize": "spec_materialize",
    "task.human_delta": "human_delta",
    "task.claude_catalog": "claude_catalog",
    "task.prune": "prune",
    "task.repository_update": "repository_update",
    "task.collaboration": "collaboration",
}


@lru_cache(maxsize=64)
def _validated(owner: type, key: str):
    return validate_call(getattr(owner, key))


def dispatch(host: WorkspaceHost, name: str, payload: dict):
    from .collaboration import STORE_ACTIONS

    if name in HOST_OPERATIONS:
        instance, method = host, HOST_OPERATIONS[name]
    elif name in DISK_OPERATIONS:
        instance, method = DiskOperations(host), DISK_OPERATIONS[name]
    else:
        raise GitWorktreeError("工作区操作不存在。", status_code=404)
    function = _validated(type(instance), method)
    try:
        if name.startswith("task."):
            task_id = payload.get("task_id")
            if not isinstance(task_id, str):
                raise GitWorktreeError("任务标识缺失。", status_code=400)
            task_id = segment(task_id)
            if name == "task.collaboration" and payload.get("action") in STORE_ACTIONS:
                with host.layout.lock("collaboration-store", task_id, shared=True):
                    return function(instance, **payload)
            with host.layout.lock("task", task_id):
                if name in {"task.archive_snapshots", "task.prune"}:
                    with host.layout.lock("collaboration-store", task_id):
                        return function(instance, **payload)
                if name in DISK_OPERATIONS and _requires_live_tree(name, payload):
                    host.activate(task_id)
                if host.pool and _uses_shared_repository(name, payload):
                    state = host.require_state(task_id)
                    with host._use_repositories(base for base, _, _ in host._entries(task_id, state)):
                        return function(instance, **payload)
                return function(instance, **payload)
        return function(instance, **payload)
    except (ValidationError, KeyError) as exc:
        raise GitWorktreeError("工作区操作参数不符合契约。", status_code=422) from exc


def _requires_live_tree(name: str, payload: dict) -> bool:
    if name in {"task.archive_snapshots", "task.prune", "task.asset_remove"}:
        return False
    if name == "task.snapshot":
        return payload.get("action") not in {"cleanup", "exists"}
    if name == "task.repository_update":
        return payload.get("action") != "discard"
    if name == "task.human_delta":
        return payload.get("source_type") == "FILE_PATH"
    return True


def _uses_shared_repository(name: str, payload: dict) -> bool:
    if name == "task.initialize":
        return payload.get("action") in {"fetch", "reset"}
    if name == "task.snapshot":
        return _requires_live_tree(name, payload)
    return name in {
        "task.inspect",
        "task.patch",
        "task.human_delta",
        "task.snapshot_create",
        "task.repository_update",
        "task.collaboration",
    }
