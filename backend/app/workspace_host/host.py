"""In-process workspace host used by both deployment transports."""

import os
import shutil
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError, task_branch_name

from . import cold
from .layout import Layout, inside, read_json, segment, write_json
from .repository import allowed_url, ensure_repo, fetch_ref, git, git_result, revision, validate_commit
from .storage import STRATEGIES


class RepositorySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relative: str = "."
    url: str
    ref: str = ""
    ref_type: Literal["BRANCH", "TAG"] = "BRANCH"


class WorkspaceHost:
    def __init__(self, root: str, strategy: str, node_id: str, template_limit: int):
        self.layout = Layout(root)
        self.strategy = strategy
        self.node_id = segment(node_id)
        self.storage = STRATEGIES[strategy](self.layout, template_limit)
        self.pool = self.storage.pool

    def identity(self) -> dict:
        return {
            "node_id": self.node_id,
            "strategy": self.strategy,
            "data_root": self.layout.root.as_posix(),
            "path_style": "windows" if os.name == "nt" else "posix",
        }

    def health(self) -> dict:
        capacity = shutil.disk_usage(self.layout.root)
        return {**self.identity(), "capacity": {"total": capacity.total, "used": capacity.used, "free": capacity.free}}

    def workspace(self, workspace_path: str) -> Path:
        workspace = self.layout.scoped("workspaces", workspace_path)
        if workspace.parent != self.layout.root / "workspaces":
            raise GitWorktreeError("工作区必须是托管工作区目录的直接子目录。", status_code=400)
        return workspace

    def _prepare(self, workspace: Path, spec: RepositorySpec, *, checkout: bool) -> dict:
        url = allowed_url(self.layout, spec.url)
        rel = "." if spec.relative == "." else segment(spec.relative)
        base = self.storage.base(workspace, rel, url)
        with self.layout.lock("repo", str(base)):
            created = ensure_repo(url, base, bare=self.storage.bare)
            ref, sha = fetch_ref(base, spec.ref, spec.ref_type)
            validate_commit(str(base), sha, guard_links=True)
            self.storage.prepare(base, sha, checkout=checkout, created=created)
        return {"base": str(base), "relative": rel, "ref": ref, "sha": sha, "ref_type": spec.ref_type}

    def prepare_repository(self, workspace_path: str, repository: RepositorySpec) -> str:
        workspace = self.workspace(workspace_path)
        return self._prepare(workspace, repository, checkout=True)["sha"]

    def create_workspace(self, workspace_path: str, url: str | None = None) -> None:
        workspace = self.workspace(workspace_path)
        if url:
            self._prepare(workspace, RepositorySpec(url=url), checkout=True)
        workspace.mkdir(parents=True, exist_ok=True)

    def archive_workspace(self, workspace_path: str, workspace_id: str, *, restore: bool = False) -> None:
        workspace = self.workspace(workspace_path)
        trash = self.layout.scoped("trash", self.layout.root / "trash" / ("workspace-" + segment(workspace_id)))
        source, destination = (trash, workspace) if restore else (workspace, trash)
        if source.exists():
            source.rename(destination)
            os.utime(destination, None)

    def _entries(self, task_id: str, state: dict):
        root = self.layout.task(task_id)
        for entry in state["entries"]:
            base = self.layout.scoped(self.storage.repository_namespace, entry["base"])
            worktree = inside(root, root / entry["relative"], equal=True)
            yield base, worktree, entry

    def _verify_control(self, base: Path, worktree: Path) -> None:
        control = inside(worktree, worktree / ".git")
        if not control.is_file() or control.stat().st_size > 4096:
            raise GitWorktreeError("任务 Git 工作树控制文件无效。")
        prefix, separator, name = control.read_text(encoding="utf-8").strip().partition(": ")
        if prefix != "gitdir" or not separator:
            raise GitWorktreeError("任务 Git 工作树控制文件无效。")
        candidate = Path(name)
        if not candidate.is_absolute():
            candidate = Path(os.path.abspath(worktree / name))
        directory = inside(self.storage.admin_parent(base), candidate)
        gitdir = inside(directory, directory / "gitdir").read_text(encoding="utf-8").strip()
        common = inside(directory, directory / "commondir").read_text(encoding="utf-8").strip()
        if (directory / gitdir).resolve() != control or (directory / common).resolve() != directory.parent.parent:
            raise GitWorktreeError("任务 Git 控制文件的归属不匹配。")

    def _add_worktree(self, task_id: str, base: Path, worktree: Path, sha: str) -> None:
        branch = task_branch_name(task_id)
        if worktree.exists():
            self._verify_control(base, worktree)
            if git(worktree, "symbolic-ref", "HEAD") != f"refs/heads/{branch}" or revision(worktree, "HEAD") != sha:
                raise GitWorktreeError("已有任务工作树与固定的 Git 提交不一致。")
            return
        worktree.parent.mkdir(parents=True, exist_ok=True)
        if git_result(base, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
            if revision(base, branch) != sha:
                raise GitWorktreeError("已有任务分支与固定的 Git 提交不一致。")
            git(base, "worktree", "add", "--no-checkout", "--force", str(worktree), branch)
        else:
            git(base, "worktree", "add", "--no-checkout", "-b", branch, str(worktree), sha)

    def register(self, task_id: str, workspace_path: str, repositories: list[RepositorySpec]) -> list[dict]:
        workspace = self.workspace(workspace_path)
        path = self.layout.task_state(task_id)
        sources = [spec.model_dump() for spec in repositories]
        state = read_json(path)
        if state is None:
            entries = [self._prepare(workspace, spec, checkout=False) for spec in repositories]
            if len({entry["base"] for entry in entries}) != len(entries):
                raise GitWorktreeError("同一任务不能重复绑定同一个 Git 底库。", status_code=400)
            relatives = {entry["relative"] for entry in entries}
            if len(relatives) != len(entries) or ("." in relatives and len(relatives) > 1):
                raise GitWorktreeError("任务仓库目录重叠。", status_code=400)
            state = {"workspace": str(workspace), "sources": sources, "entries": entries, "ready": False}
            write_json(path, state)
        if (state["workspace"], state["sources"]) != (str(workspace), sources):
            raise GitWorktreeError("任务已注册到不同的工作区仓库。")
        result = []
        from app.domains.task.services.task_repository_details import read_commit_info

        for base, worktree, entry in self._entries(task_id, state):
            if not state["ready"]:
                self._add_worktree(task_id, base, worktree, entry["sha"])
            result.append({**entry, "path": str(worktree), "commit": read_commit_info(str(base), entry["sha"])})
        return result

    def materialize(self, task_id: str) -> None:
        path = self.layout.task_state(task_id)
        state = self.require_state(task_id)
        if state["ready"]:
            return
        self.layout.task(task_id).mkdir(exist_ok=True)
        for base, worktree, entry in self._entries(task_id, state):
            self._verify_control(base, worktree)
            if self.pool:
                # A failed attempt can have left a partial tree. Provisioning
                # owns these files exclusively until all repositories are ready.
                for child in worktree.iterdir():
                    if child.name == ".git":
                        continue
                    if child.is_symlink() or not child.is_dir():
                        child.unlink()
                    else:
                        shutil.rmtree(child)
            self.storage.populate(base, worktree, entry["sha"])
        write_json(path, {**state, "ready": True})

    def require_state(self, task_id: str) -> dict:
        state = read_json(self.layout.task_state(task_id))
        if state is None:
            raise GitWorktreeError("此节点未注册任务工作区。", status_code=404)
        return state

    def _remove_worktree(self, base: Path, worktree: Path) -> None:
        if worktree.exists():
            self._verify_control(base, worktree)
            git(base, "worktree", "remove", "--force", "--", str(worktree))

    def release(self, task_id: str) -> None:
        path = self.layout.task_state(task_id)
        state = read_json(path)
        if state is None:
            return
        for base, worktree, _ in self._entries(task_id, state):
            self._remove_worktree(base, worktree)
            git(base, "update-ref", "-d", f"refs/heads/{task_branch_name(task_id)}")
            git(base, "update-ref", "-d", cold.cold_ref(task_id))
        root = self.layout.task(task_id)
        trash = self.layout.scoped("trash", self.layout.root / "trash" / task_id)
        if root.exists():
            root.rename(trash)
            os.utime(trash, None)
        cold.extra_path(self.layout, task_id).unlink(missing_ok=True)
        path.unlink(missing_ok=True)

    def hibernate(self, task_id: str, idle_seconds: float = 0) -> bool:
        manifest = self.layout.task_state(task_id)
        state = self.require_state(task_id)
        if not state["ready"] or not state["entries"]:
            return False
        entries = list(self._entries(task_id, state))
        checkpoints = state.get("cold")
        if not checkpoints:
            now = time.time()
            if now - manifest.stat().st_mtime < idle_seconds or now - state.get("woke_at", 0) < 60:
                return False
            for base, worktree, _ in entries:
                self._verify_control(base, worktree)
            checkpoints = {}
            for base, worktree, entry in entries:
                ref = git_result(worktree, "symbolic-ref", "--quiet", "HEAD")
                checkpoints[entry["relative"]] = {
                    "commit": cold.capture(self.layout, task_id, base, worktree),
                    "ref": ref.stdout.decode().strip() if ref.returncode == 0 else None,
                }
            cold.capture_extras(self.layout, task_id, self.layout.task(task_id), list(checkpoints))
            write_json(manifest, {**state, "cold": checkpoints})
        for base, worktree, _ in entries:
            self._remove_worktree(base, worktree)
        root = self.layout.task(task_id)
        if root.exists():
            shutil.rmtree(root)
        return True

    def activate(self, task_id: str) -> str:
        state = self.require_state(task_id)
        if not state["ready"]:
            raise GitWorktreeError("任务工作区仍在准备。")
        path = self.layout.task_state(task_id)
        root = self.layout.task(task_id)
        entries = list(self._entries(task_id, state))
        if checkpoints := state.get("cold"):
            for base, worktree, _ in entries:
                self._remove_worktree(base, worktree)
            if root.exists():
                shutil.rmtree(root)
            root.mkdir()
            for base, worktree, entry in entries:
                saved = checkpoints[entry["relative"]]
                branch = f"refs/heads/{task_branch_name(task_id)}"
                # Older activation journals only stored the commit ID.
                checkpoint, ref = (saved, branch) if isinstance(saved, str) else (saved["commit"], saved["ref"])
                head = revision(base, checkpoint + "^1")
                if ref == branch:
                    self._add_worktree(task_id, base, worktree, head)
                else:
                    worktree.parent.mkdir(parents=True, exist_ok=True)
                    git(base, "worktree", "add", "--no-checkout", "--detach", str(worktree), head)
                    # Non-task branches may have moved while this directory
                    # was cold. Keep the saved commit without moving that ref.
                self.storage.populate(base, worktree, head, historical=True)
                cold.restore(self.layout, base, worktree, checkpoint)
            cold.restore_extras(self.layout, task_id, root)
            write_json(path, {**state, "cold": None, "woke_at": time.time()})
        if not root.is_dir():
            raise GitWorktreeError("任务工作目录不存在。", status_code=404)
        for base, worktree, _ in entries:
            self._verify_control(base, worktree)
        os.utime(path, None)
        return str(root)

    def collect(self) -> None:
        cutoff = time.time() - settings.WORKSPACE_TRASH_TTL_HOURS * 3600
        for path in (self.layout.root / "trash").iterdir():
            if not path.is_symlink() and path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(self.layout.scoped("trash", path))
        receipt_cutoff = time.time() - settings.WORKSPACE_AGENT_RECEIPT_TTL_HOURS * 3600
        for path in (self.layout.root / "receipts").glob("*.json"):
            if path.is_symlink() or path.stat().st_mtime >= receipt_cutoff:
                continue
            try:
                with self.layout.operation_lock(path.stem, timeout=0):
                    if path.exists() and path.stat().st_mtime < receipt_cutoff:
                        path.unlink()
            except GitWorktreeError:
                continue
