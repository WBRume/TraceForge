"""In-process workspace host used by both deployment transports."""

import hashlib
import os
import re
import shutil
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from app.config import settings
from app.core import git_progress
from app.core.filesystem import remove_owned_directory
from app.domains.task.services.git_worktree_service import GitWorktreeError, task_branch_name

from . import cold, repo_generations
from .layout import Layout, inside, read_json, segment, write_json
from .repository import allowed_url, ensure_repo, fetch_ref, git, git_result, repo_key, revision, validate_commit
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
        with self._prepare_group(workspace, [spec], checkout=checkout) as entries:
            return entries[0]

    def _repo_location(self, workspace: Path, spec: RepositorySpec) -> tuple[str, str, Path]:
        url = allowed_url(self.layout, spec.url)
        relative = "." if spec.relative == "." else segment(spec.relative)
        return url, relative, self.storage.base(workspace, relative, url)

    @contextmanager
    def _lock_repositories(self, bases):
        with ExitStack() as locks:
            for base in sorted(set(bases)):
                locks.enter_context(self.layout.repository_lock(base))
            yield

    @contextmanager
    def _use_repositories(self, bases):
        with ExitStack() as uses:
            if self.pool:
                for base in sorted(set(bases)):
                    uses.enter_context(self.layout.repository_use(base))
            yield

    def _resolve_commit(self, base, item, pinned, leases):
        if pinned:
            if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", pinned):
                raise GitWorktreeError("仓库固定提交无效。", status_code=422)
            if git_result(base, "cat-file", "-e", pinned + "^{commit}").returncode == 0:
                return base, item.ref, revision(base, pinned)
            if self.pool:
                with ExitStack() as fallback:
                    old = fallback.enter_context(
                        repo_generations.try_retired(self.layout, repo_generations.key_for(base.name))
                    )
                    if old and git_result(old, "cat-file", "-e", pinned + "^{commit}").returncode == 0:
                        leases.enter_context(fallback.pop_all())
                        return old, item.ref, revision(old, pinned)
        ref, sha = fetch_ref(base, item.ref, item.ref_type, layout=self.layout if self.pool else None)
        return base, ref, revision(base, pinned) if pinned else sha

    def _prepare_entry(self, item, url, rel, base, checkout, pinned, owned, leases):
        if self.pool and not base.is_dir():
            with self.layout.lock("repo-clone", base.name):
                created = ensure_repo(url, base, bare=True)
        else:
            created = ensure_repo(url, base, bare=self.storage.bare)
        if created:
            owned.append(base)
        selected, ref, sha = self._resolve_commit(base, item, pinned, leases)
        created = created and selected == base
        base = selected
        validate_commit(str(base), sha, guard_links=True)
        self.storage.prepare(base, sha, checkout=checkout, created=created)
        return {
            "base": str(base),
            "relative": rel,
            "ref": ref,
            "sha": sha,
            "ref_type": item.ref_type,
            "created": created,
        }

    @contextmanager
    def _reserve_bases(self, locations):
        if self.pool:
            with ExitStack() as uses:
                routes = {
                    key: uses.enter_context(repo_generations.reserve(self.layout, key))
                    for key in sorted({repo_key(url) for _, url, _, _ in locations})
                }
                yield [(item, url, rel, routes[repo_key(url)]) for item, url, rel, _ in locations]
        else:
            with self._lock_repositories(base for _, _, _, base in locations):
                yield locations

    @contextmanager
    def _prepare_group(
        self, workspace: Path, specs: list[RepositorySpec], *, checkout: bool, pins: dict[str, str] | None = None
    ):
        locations = [(item, *self._repo_location(workspace, item)) for item in specs]
        bases = {repo_key(url) if self.pool else base for _, url, _, base in locations}
        relatives = {os.path.normcase(rel) for _, _, rel, _ in locations}
        if len(bases) != len(specs):
            raise GitWorktreeError("同一任务不能重复绑定同一个 Git 底库。", status_code=400)
        if len(relatives) != len(specs) or ("." in relatives and len(relatives) > 1):
            raise GitWorktreeError("任务仓库目录重叠。", status_code=400)
        owned = []
        try:
            with self._reserve_bases(locations) as reserved, ExitStack() as fallback:
                try:
                    entries = []
                    for index, (item, url, rel, base) in enumerate(reserved, 1):
                        if (activity := git_progress.current()) is not None:
                            activity.repository(
                                index, len(reserved), workspace.name if rel == "." else rel, url, item.ref
                            )
                        try:
                            entries.append(
                                self._prepare_entry(
                                    item, url, rel, base, checkout, (pins or {}).get(rel), owned, fallback
                                )
                            )
                        except GitWorktreeError as exc:
                            exc.repository = rel
                            raise
                    yield entries
                except BaseException:
                    if not self.pool:
                        for base in reversed(owned):
                            if base.exists():
                                remove_owned_directory(self.layout.scoped(self.storage.repository_namespace, base))
                    raise
        except BaseException:
            if self.pool:
                self._rollback_clones(owned)
            raise

    def _rollback_clones(self, bases):
        from .repo_gc import rollback_clone

        for base in reversed(bases):
            rollback_clone(self, base)

    def prepare_repository(self, workspace_path: str, repository: RepositorySpec) -> str:
        workspace = self.workspace(workspace_path)
        return self._prepare(workspace, repository, checkout=True)["sha"]

    def _workspace_record(self, workspace: Path) -> Path:
        root = inside(self.layout.root / "state", self.layout.root / "state" / "workspaces")
        root.mkdir(exist_ok=True)
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(workspace)))).hexdigest()
        return inside(root, root / f"{key}.json")

    def prepare_workspace(
        self, workspace_path: str, workspace_id: str, repositories: list[RepositorySpec]
    ) -> list[dict]:
        workspace = self.workspace(workspace_path)
        record = self._workspace_record(workspace)
        owner = segment(workspace_id)
        requested = [item.model_dump() for item in repositories]
        with self.layout.lock("workspace-path", os.path.normcase(str(workspace))):
            previous = read_json(record)
            if previous and previous["workspace_id"] != owner:
                raise GitWorktreeError("工作区目录仍属于其他工作区。", status_code=409, code="WORKSPACE_PATH_CONFLICT")
            if previous and previous["sources"] == requested and workspace.is_dir():
                return previous["entries"]
            had_directory = workspace.exists()
            try:
                try:
                    return self._bind_workspace(workspace, repositories, record, owner, requested, not had_directory)
                except repo_generations.RouteChanged:
                    return self._bind_workspace(workspace, repositories, record, owner, requested, not had_directory)
            except BaseException:
                if not had_directory and workspace.is_dir() and not any(workspace.iterdir()):
                    workspace.rmdir()
                raise

    def _bind_workspace(self, workspace, repositories, record, owner, requested, created_directory):
        with self._prepare_group(workspace, repositories, checkout=True) as entries:
            if (activity := git_progress.current()) is not None:
                activity.checkpoint(force=True)
            workspace.mkdir(parents=True, exist_ok=True)
            value = {
                "workspace_id": owner,
                "sources": requested,
                "entries": entries,
                "created_directory": created_directory,
            }
            if self.pool:
                repo_generations.save_workspace(self.layout, record, value)
            else:
                write_json(record, value)
            return entries

    def rollback_workspace_creation(self, workspace_path: str, workspace_id: str) -> None:
        workspace = self.workspace(workspace_path)
        record = self._workspace_record(workspace)
        with self.layout.lock("workspace-path", os.path.normcase(str(workspace))):
            value = read_json(record)
            if not value or value["workspace_id"] != segment(workspace_id):
                return
            if not self.pool:
                for entry in value["entries"]:
                    if entry.get("created"):
                        base = inside(workspace, entry["base"], equal=True)
                        remove_owned_directory(base)
            if value.get("created_directory") and workspace.is_dir() and not any(workspace.iterdir()):
                workspace.rmdir()
            if self.pool:
                repo_generations.save_workspace(self.layout, record, None)
            else:
                record.unlink(missing_ok=True)

    def create_workspace(self, workspace_path: str, url: str | None = None, workspace_id: str | None = None) -> None:
        if workspace_id:
            self.prepare_workspace(workspace_path, workspace_id, [RepositorySpec(url=url)] if url else [])
            return
        workspace = self.workspace(workspace_path)
        if url:
            self._prepare(workspace, RepositorySpec(url=url), checkout=True)
        workspace.mkdir(parents=True, exist_ok=True)

    def archive_workspace(
        self, workspace_path: str, workspace_id: str, *, restore: bool = False, legacy_owner: bool = False
    ) -> None:
        workspace = self.workspace(workspace_path)
        trash = self.layout.scoped("trash", self.layout.root / "trash" / ("workspace-" + segment(workspace_id)))
        record = self._workspace_record(workspace)
        workspace_key = os.path.normcase(str(workspace))
        with (
            self.layout.lock("workspace-path", workspace_key),
            self.layout.lock("workspace-scan", workspace_key, timeout=0),
        ):
            previous = read_json(record)
            if (previous and previous["workspace_id"] != workspace_id) or (not previous and not legacy_owner):
                return
            source, destination = (trash, workspace) if restore else (workspace, trash)
            if source.exists() and not destination.exists():
                source.rename(destination)
                os.utime(destination, None)
            if not restore and not workspace.exists():
                if self.pool:
                    repo_generations.save_workspace(self.layout, record, None)
                else:
                    record.unlink(missing_ok=True)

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
            with self._prepare_group(workspace, repositories, checkout=False) as entries:
                state = {"workspace": str(workspace), "sources": sources, "entries": entries, "ready": False}
                if self.pool:
                    for entry in entries:
                        repo_generations.note_binding(self.layout, Path(entry["base"]))
                write_json(path, state)
                try:
                    return self._register_worktrees(task_id, state)
                except BaseException:
                    self._rollback_task_setup(task_id, state)
                    raise
        if (state["workspace"], state["sources"]) != (str(workspace), sources):
            raise GitWorktreeError("任务已注册到不同的工作区仓库。")
        bases = [base for base, _, _ in self._entries(task_id, state)]
        guard = self._use_repositories(bases) if self.pool else self._lock_repositories(bases)
        with guard:
            return self._register_worktrees(task_id, state)

    def _register_worktrees(self, task_id: str, state: dict) -> list[dict]:
        result = []
        from app.domains.task.services.task_repository_details import read_commit_info

        for base, worktree, entry in self._entries(task_id, state):
            if not state["ready"]:
                with self.layout.repository_lock(base) if self.pool else nullcontext():
                    self._add_worktree(task_id, base, worktree, entry["sha"])
            result.append({**entry, "path": str(worktree), "commit": read_commit_info(str(base), entry["sha"])})
        return result

    def materialize(self, task_id: str) -> None:
        path = self.layout.task_state(task_id)
        state = self.require_state(task_id)
        if state["ready"]:
            return
        try:
            self._populate_task(task_id, state)
            write_json(path, {**state, "ready": True, "raw_since_ns": time.time_ns()})
        except BaseException:
            bases = [base for base, _, _ in self._entries(task_id, state)]
            guard = self._use_repositories(bases) if self.pool else self._lock_repositories(bases)
            with guard:
                self._rollback_task_setup(task_id, state)
            created = [Path(entry["base"]) for entry in state["entries"] if entry.get("created")]
            if self.pool:
                self._rollback_clones(created)
            else:
                for base in created:
                    self._remove_unused_repo(base)
            raise

    def _populate_task(self, task_id: str, state: dict) -> None:
        self.layout.task(task_id).mkdir(exist_ok=True)
        for base, worktree, entry in self._entries(task_id, state):
            with self.layout.repository_use(base):
                self._verify_control(base, worktree)
                if self.pool:
                    # Provisioning owns these files until all repositories are ready.
                    for child in worktree.iterdir():
                        if child.name == ".git":
                            continue
                        if child.is_symlink() or not child.is_dir():
                            child.unlink()
                        else:
                            shutil.rmtree(child)
                    self.storage.populate(base, worktree, entry["sha"])
                else:
                    with self.layout.repository_lock(base):
                        self.storage.populate(base, worktree, entry["sha"])

    def _rollback_task_setup(self, task_id: str, state: dict) -> None:
        for base, worktree, _ in self._entries(task_id, state):
            if (worktree / ".git").is_file():
                self._remove_worktree(base, worktree)
            with self.layout.repository_lock(base) if self.pool else nullcontext():
                git(base, "update-ref", "-d", f"refs/heads/{task_branch_name(task_id)}")
        root = self.layout.task(task_id)
        if root.is_dir():
            shutil.rmtree(root)
        self.layout.task_state(task_id).unlink(missing_ok=True)

    def _repo_referenced(self, base: Path) -> bool:
        state = self.layout.root / "state"
        records = [*state.glob("*.json"), *(state / "workspaces").glob("*.json"), *(state / "previews").glob("*.json")]
        for path in records:
            record = read_json(path, {})
            if any(Path(entry["base"]) == base for entry in record.get("entries", [])):
                return True
        return any(
            line.startswith("worktree ") for line in git(base, "worktree", "list", "--porcelain").splitlines()[1:]
        )

    def _remove_unused_repo(self, base: Path) -> None:
        scoped = self.layout.scoped(self.storage.repository_namespace, base)
        try:
            with (
                self.layout.repository_use(scoped, shared=False, timeout=0),
                self.layout.repository_lock(scoped, timeout=0),
            ):
                if scoped.is_dir() and not self._repo_referenced(scoped):
                    remove_owned_directory(scoped)
        except GitWorktreeError as exc:
            if exc.status_code != 503:
                raise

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
        from . import asset_files, candidates

        path = self.layout.task_state(task_id)
        state = read_json(path)
        if state is None:
            return
        candidates.discard_task(self, task_id)
        for base, worktree, _ in self._entries(task_id, state):
            with self._use_repositories([base]):
                if self.pool:
                    self._remove_worktree(base, worktree)
                with self.layout.repository_lock(base):
                    if not self.pool:
                        self._remove_worktree(base, worktree)
                    git(base, "update-ref", "-d", f"refs/heads/{task_branch_name(task_id)}")
                    git(base, "update-ref", "-d", cold.cold_ref(task_id))
        root = self.layout.task(task_id)
        if root.exists():
            archive = self.layout.root / "trash" / task_id
            if archive.exists() or archive.is_symlink():
                archive = archive.with_name(f"{task_id}-{uuid4().hex}")
            trash = self.layout.scoped("trash", archive)
            root.rename(trash)
            os.utime(trash, None)
        cold.extra_path(self.layout, task_id).unlink(missing_ok=True)
        asset_files.archive(self, task_id)
        path.unlink(missing_ok=True)

    def hibernate(self, task_id: str, idle_seconds: float = 0) -> bool:
        root = self.layout.root / "state" / "hibernate-retries"
        root.mkdir(exist_ok=True)
        retry = inside(root, root / f"{segment(task_id)}.json")
        previous = read_json(retry, {})
        if previous.get("at", 0) > time.time():
            return False
        try:
            result = self._hibernate(task_id, idle_seconds)
        except (GitWorktreeError, OSError):
            count = min(6, previous.get("count", 0) + 1)
            write_json(retry, {"count": count, "at": time.time() + 60 * 2**count})
            raise
        if result:
            retry.unlink(missing_ok=True)
        return result

    def _hibernate(self, task_id: str, idle_seconds: float) -> bool:
        manifest = self.layout.task_state(task_id)
        state = self.require_state(task_id)
        if not state["ready"] or not state["entries"]:
            return False
        entries = list(self._entries(task_id, state))
        with self._use_repositories(base for base, _, _ in entries):
            return self._cool(task_id, idle_seconds, manifest, state, entries)

    def _cool(self, task_id, idle_seconds, manifest, state, entries):
        checkpoints = state.get("cold")
        if not checkpoints:
            now = time.time()
            if now - manifest.stat().st_mtime < idle_seconds or now - state.get("woke_at", 0) < 60:
                return False
            for base, worktree, _ in entries:
                self._verify_control(base, worktree)
                cold.preflight(worktree)
            checkpoints = {}
            for base, worktree, entry in entries:
                ref = git_result(worktree, "symbolic-ref", "--quiet", "HEAD")
                with nullcontext() if self.pool else self.layout.repository_use(base):
                    commit, exact_paths = cold.capture(
                        self.layout,
                        base,
                        worktree,
                        state.get("raw_since_ns", 0),
                        state.get("raw_overlays", {}).get(entry["relative"], []),
                    )
                checkpoints[entry["relative"]] = {
                    "commit": commit,
                    "exact_paths": exact_paths,
                    "ref": ref.stdout.decode().strip() if ref.returncode == 0 else None,
                }
            cold.capture_extras(self.layout, task_id, self.layout.task(task_id), list(checkpoints))
            for base, _, entry in entries:
                with self.layout.repository_lock(base):
                    git(base, "update-ref", cold.cold_ref(task_id), checkpoints[entry["relative"]]["commit"])
            state = {**state, "cold": checkpoints, "cold_phase": "COOLING"}
            write_json(manifest, state)
        self._clear_checkout(self.layout.task(task_id), entries)
        if state.get("cold_phase") != "COLD":
            write_json(manifest, {**state, "cold_phase": "COLD"})
        return True

    def activate(self, task_id: str) -> str:
        state = self.require_state(task_id)
        if not state["ready"]:
            raise GitWorktreeError("任务工作区仍在准备。")
        path = self.layout.task_state(task_id)
        root = self.layout.task(task_id)
        entries = list(self._entries(task_id, state))
        with self._use_repositories(base for base, _, _ in entries):
            return self._wake(task_id, path, root, state, entries)

    def _wake(self, task_id, path, root, state, entries):
        if checkpoints := state.get("cold"):
            write_json(path, {**state, "cold_phase": "WAKING"})
            self._clear_checkout(root, entries)
            try:
                overlays = self._restore_checkout(task_id, root, entries, checkpoints)
            except Exception:
                self._clear_checkout(root, entries)
                write_json(path, {**state, "cold_phase": "COLD"})
                raise
            write_json(
                path,
                {
                    **state,
                    "cold": None,
                    "cold_phase": "HOT",
                    "woke_at": time.time(),
                    "raw_since_ns": time.time_ns(),
                    "raw_overlays": overlays,
                },
            )
        if not root.is_dir():
            raise GitWorktreeError("任务工作目录不存在。", status_code=404)
        for base, worktree, _ in entries:
            self._verify_control(base, worktree)
        os.utime(path, None)
        return str(root)

    def _clear_checkout(self, root: Path, entries: list) -> None:
        for base, worktree, _ in entries:
            # Git removes this worktree's private admin entry. The task lock
            # already serializes it with all other mutations of that checkout.
            with nullcontext() if self.pool else self.layout.repository_lock(base):
                self._remove_worktree(base, worktree)
        if root.exists():
            shutil.rmtree(root)

    def _restore_checkout(self, task_id: str, root: Path, entries: list, checkpoints: dict) -> dict:
        root.mkdir()
        overlays = {}
        branch = f"refs/heads/{task_branch_name(task_id)}"
        for base, worktree, entry in entries:
            saved = checkpoints[entry["relative"]]
            # Older activation journals only stored the commit ID.
            checkpoint, ref = (saved, branch) if isinstance(saved, str) else (saved["commit"], saved["ref"])
            with nullcontext() if self.pool else self.layout.repository_use(base):
                head = revision(base, checkpoint + "^1")
                with self.layout.repository_lock(base):
                    if ref == branch:
                        self._add_worktree(task_id, base, worktree, head)
                    else:
                        worktree.parent.mkdir(parents=True, exist_ok=True)
                        # A non-task branch may have moved while its checkout was cold.
                        git(base, "worktree", "add", "--no-checkout", "--detach", str(worktree), head)
                self.storage.populate(base, worktree, head, historical=True)
                overlays[entry["relative"]] = cold.restore(
                    self.layout,
                    base,
                    worktree,
                    checkpoint,
                    exact_paths=[] if isinstance(saved, str) else saved.get("exact_paths", []),
                    cache_stats=self.pool is not None,
                )
        cold.restore_extras(self.layout, task_id, root)
        return overlays

    def collect(
        self,
        bound_urls: list[str] | None = None,
        asset_refs: list[str] | None = None,
        repo_pins: dict[str, list[str]] | None = None,
        references_at: int | None = None,
    ) -> None:
        if self.pool:
            from . import repo_gc

            repo_gc.request(self, bound_urls, asset_refs, repo_pins, references_at)
            return
        self._collect_cleanup(asset_refs)

    def _collect_cleanup(self, asset_refs: list[str] | None) -> None:
        from . import asset_files, preview

        preview.collect(self)
        if asset_refs is not None:
            asset_files.collect(self, asset_refs)
        cutoff = time.time() - settings.WORKSPACE_TRASH_TTL_HOURS * 3600
        for path in (self.layout.root / "trash").iterdir():
            if not path.is_symlink() and path.is_dir() and path.stat().st_mtime < cutoff:
                remove_owned_directory(self.layout.scoped("trash", path))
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

    def prepare_preview(
        self,
        workspace_path: str,
        preview_id: str,
        repositories: list[RepositorySpec],
        pins: dict[str, str],
        remote_tools: bool = False,
        split: bool = False,
        tool_kind: Literal["requirements", "diagnosis"] = "requirements",
    ) -> dict:
        from . import preview

        return preview.prepare(
            self,
            workspace_path,
            preview_id,
            repositories,
            pins,
            remote_tools=remote_tools,
            split=split,
            tool_kind=tool_kind,
        )

    def preview_result(self, preview_id: str) -> dict:
        from . import preview

        return preview.result(self, preview_id)

    def release_preview(self, preview_id: str) -> None:
        from . import preview

        preview.release(self, preview_id)

    def scan_repository(
        self, workspace_path: str, repository: RepositorySpec, since: int, pinned: str | None = None
    ) -> dict:
        from app.domains.dashboard.services.diorama_repository import scan_committed_tree

        workspace = self.workspace(workspace_path)
        pins = {repository.relative: pinned} if pinned else None
        scope = self.layout.lock("workspace-scan", os.path.normcase(str(workspace)), shared=True)
        if self.pool:
            with scope, self._prepare_group(workspace, [repository], checkout=False, pins=pins) as entries:
                return scan_committed_tree(entries[0]["base"], entries[0]["sha"], since)
        _, _, base = self._repo_location(workspace, repository)
        with scope, self.layout.repository_use(base):
            with self._prepare_group(workspace, [repository], checkout=False, pins=pins) as entries:
                entry = entries[0]
            return scan_committed_tree(entry["base"], entry["sha"], since)
