"""Stage local provision files and record ownership before publishing them."""

import hashlib
import os
from pathlib import Path

from app.core.filesystem import remove_owned_directory
from app.domains.task.services import git_worktree_service as git
from app.workspace_host.layout import inside, read_json, write_json


class WorkspaceFiles:
    def __init__(self, path: str, workspace_id: str):
        self.root = Path(path).expanduser().resolve()
        if self.root == self.root.parent:
            raise git.GitWorktreeError("工作区目录不能是文件系统根目录。", status_code=400)
        identity = hashlib.sha256(workspace_id.encode()).hexdigest()[:24]
        self.stage = inside(self.root.parent, self.root.parent / f".tolfane-provision-{identity}")
        self.manifest = self.stage / "published.json"

    def _records(self) -> list[dict]:
        return read_json(inside(self.stage, self.manifest), [])

    def _prepare_stage(self, name: str) -> Path:
        self.stage.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.manifest.exists():
            if any(self.stage.iterdir()):
                raise git.GitWorktreeError("工作区准备临时目录已被占用。", code="WORKSPACE_PATH_CONFLICT")
            write_json(self.manifest, [])
        child = inside(self.stage, self.stage / name)
        if child.exists():
            remove_owned_directory(child)
        return child

    @staticmethod
    def _identity(path: Path) -> list[int]:
        info = path.stat(follow_symlinks=False)
        return [info.st_dev, info.st_ino]

    def _publish(self, source: Path, target: Path, *, empty_only: bool = False) -> None:
        inside(self.root, target, equal=True)
        if os.path.lexists(target):
            raise git.GitWorktreeError("工作区目录已被占用。", code="WORKSPACE_PATH_CONFLICT")
        records = self._records()
        records.append({"path": str(target), "identity": self._identity(source), "empty_only": empty_only})
        write_json(self.manifest, records)
        source.rename(target)

    def _owns(self, path: Path) -> bool:
        return any(item["path"] == str(path) and item["identity"] == self._identity(path) for item in self._records())

    def prepare_root(self) -> None:
        if not self.root.is_dir():
            staged = self._prepare_stage("root")
            staged.mkdir()
            self._publish(staged, self.root, empty_only=True)

    def prepare_unbound(self, url: str | None) -> None:
        if url and self.root.exists():
            if self._owns(self.root):
                git.ensure_workspace_repo_matches_remote(str(self.root), url)
                return
            raise git.GitWorktreeError("工作区目录已被占用。", code="WORKSPACE_PATH_CONFLICT")
        existing = self.root.is_dir()
        if not url and existing and git.is_git_repository(str(self.root)):
            return
        staged = self._prepare_stage("root")
        try:
            if url:
                git.clone_workspace_repository(str(staged), url)
            else:
                git.init_git_repository(str(staged))
            if existing:
                self._publish(staged / ".git", self.root / ".git")
            else:
                self._publish(staged, self.root)
        finally:
            if staged.exists():
                remove_owned_directory(staged)

    def prepare_repository(self, row) -> str:
        target = inside(self.root, Path(row.base_dir).expanduser().resolve())
        if target.parent != self.root:
            raise git.GitWorktreeError("仓库目录必须是工作区的直接子目录。", status_code=400)
        stage = None
        if not target.exists():
            parent = self._prepare_stage("repositories")
            parent.mkdir()
            stage = parent / target.name
        try:
            sha = git.prepare_workspace_repository(
                row.repo_url, str(stage or target), row.branch_name, ref_type=row.ref_type or "BRANCH"
            )
            if stage:
                self._publish(stage, target)
            return sha
        finally:
            if stage and stage.exists():
                remove_owned_directory(stage)

    def rollback(self) -> None:
        for owned in reversed(self._records()):
            path = inside(self.root, owned["path"], equal=True)
            if not path.is_dir() or self._identity(path) != owned["identity"]:
                continue
            if owned["empty_only"]:
                if not any(path.iterdir()):
                    path.rmdir()
            else:
                remove_owned_directory(path)
        self.finish()

    def finish(self) -> None:
        if self.manifest.is_file():
            remove_owned_directory(self.stage)
