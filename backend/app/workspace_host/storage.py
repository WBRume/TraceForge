"""Checkout strategies for a node-owned repository and task layout."""

from pathlib import Path

from .layout import Layout
from .reflink import TemplatePool, check_volume
from .repository import git, repo_key


class WorktreeStorage:
    repository_namespace = "workspaces"
    bare = False
    pool = None

    def __init__(self, layout: Layout, _template_limit: int):
        self.layout = layout

    def base(self, workspace: Path, relative: str, _url: str) -> Path:
        return self.layout.scoped(self.repository_namespace, workspace / relative)

    @staticmethod
    def admin_parent(base: Path) -> Path:
        return base / ".git" / "worktrees"

    @staticmethod
    def prepare(base: Path, sha: str, *, checkout: bool, created: bool) -> None:
        if checkout:
            git(base, "checkout", "--detach", sha)
            if created:
                git(base, "reset", "--hard", sha)

    @staticmethod
    def populate(base: Path, worktree: Path, sha: str, *, historical: bool = False) -> None:
        if not historical:
            git(worktree, "reset", "--hard", sha)


class ReflinkStorage:
    repository_namespace = "repos"
    bare = True

    def __init__(self, layout: Layout, template_limit: int):
        check_volume(layout)
        self.layout = layout
        self.pool = TemplatePool(layout, template_limit)

    def base(self, workspace: Path, relative: str, url: str) -> Path:
        return self.layout.scoped(self.repository_namespace, self.layout.root / "repos" / (repo_key(url) + ".git"))

    @staticmethod
    def admin_parent(base: Path) -> Path:
        return base / "worktrees"

    @staticmethod
    def prepare(base: Path, sha: str, *, checkout: bool, created: bool) -> None:
        # There is no checkout at a shared bare base.
        pass

    def populate(self, base: Path, worktree: Path, sha: str, *, historical: bool = False) -> None:
        self.pool.populate(base, worktree, sha, historical=historical)


STRATEGIES = {"worktree": WorktreeStorage, "xfs_reflink": ReflinkStorage}
