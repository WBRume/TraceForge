"""Lossless Git state capture and incremental recovery of a cold task."""

import os
import shutil
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError

from .layout import Layout, inside
from .repository import git, git_result, validate_commit


def cold_ref(task_id: str) -> str:
    return f"refs/traceforge/hibernated/{task_id}"


@contextmanager
def _raw_git(layout: Layout, base: Path, worktree: Path):
    """Use a private config/index with content filters disabled and shared objects."""
    algorithm = git(base, "rev-parse", "--show-object-format")
    objects = git(base, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix=".raw-", dir=layout.root / "state") as temporary:
        scratch = Path(temporary)
        git(scratch, "init", "--bare", "--object-format=" + algorithm)
        config = ["-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.fileMode=true"]
        for key in ("core.symlinks", "core.fileMode"):
            value = git_result(worktree, "config", "--get", key)
            if value.returncode == 0:
                config.extend(("-c", f"{key}={value.stdout.decode().strip()}"))
        (scratch / "info" / "attributes").write_text(
            "* -text -filter -ident -working-tree-encoding -eol -crlf\n", encoding="ascii"
        )
        excludes = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        if excludes.is_file():
            shutil.copyfile(excludes, scratch / "info" / "exclude")
        command = [*config, "--git-dir", str(scratch), "--work-tree", str(worktree)]
        yield scratch, command, {"GIT_OBJECT_DIRECTORY": objects}


def _commit(base: Path, tree: str, parents: list[str], message: str) -> str:
    args = [part for parent in parents for part in ("-p", parent)]
    return git(
        base,
        "-c",
        "user.name=TraceForge",
        "-c",
        "user.email=workspace@traceforge.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit-tree",
        tree,
        *args,
        "-m",
        message,
    )


def capture(layout: Layout, task_id: str, base: Path, worktree: Path) -> str:
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        if Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise GitWorktreeError("任务仓库正在进行 Git 操作，暂不能休眠。")
    head = git(worktree, "rev-parse", "HEAD")
    index = git(worktree, "write-tree")
    with _raw_git(layout, base, worktree) as (_, cmd, env):
        git(worktree, *cmd, "read-tree", index, env=env)
        git(worktree, *cmd, "add", "-A", "--", ".", env=env)
        git(worktree, *cmd, "add", "--renormalize", "--", ".", env=env)
        tree = git(worktree, *cmd, "write-tree", env=env)
    staged = _commit(base, index, [head], "TraceForge hibernated index")
    checkpoint = _commit(base, tree, [head, staged], "TraceForge hibernated worktree")
    validate_commit(str(base), checkpoint, guard_links=True)
    git(base, "update-ref", cold_ref(task_id), checkpoint)
    return checkpoint


def restore(layout: Layout, base: Path, worktree: Path, checkpoint: str) -> None:
    head = git(base, "rev-parse", checkpoint + "^1")
    index = git(base, "rev-parse", checkpoint + "^2^{tree}")
    index_path = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    with _raw_git(layout, base, worktree) as (scratch, cmd, env):
        if index_path.is_file():
            shutil.copyfile(index_path, scratch / "index")
        git(worktree, *cmd, "read-tree", "--reset", "-u", checkpoint + "^{tree}", env=env)
    git(worktree, "reset", "--mixed", "--no-refresh", head)
    git(worktree, "read-tree", index)


def extra_path(layout: Layout, task_id: str) -> Path:
    return layout.scoped("state", layout.root / "state" / f"{task_id}.tar.gz")


def capture_extras(layout: Layout, task_id: str, root: Path, repositories: list[str]) -> None:
    if "." in repositories:
        return
    exclusions = set(settings.TASK_SESSION_SNAPSHOT_EXCLUDED_DIRS) | {".git"}
    target = extra_path(layout, task_id)
    temporary = target.with_suffix(".part")

    def include(member):
        parts = member.name.split("/")
        if any(part in exclusions for part in parts):
            return None
        if member.issym():
            link = root / member.name
            resolved = link.resolve()
            if not resolved.is_relative_to(root) or any(part == ".git" for part in resolved.relative_to(root).parts):
                raise GitWorktreeError("任务根目录存在越界符号链接，暂不能休眠。")
        if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
            return None
        return member

    try:
        with tarfile.open(temporary, "w:gz", dereference=False) as output:
            for child in root.iterdir():
                if child.name not in repositories:
                    output.add(child, arcname=child.name, filter=include)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def restore_extras(layout: Layout, task_id: str, root: Path) -> None:
    archive = extra_path(layout, task_id)
    if archive.is_file():
        with tarfile.open(archive) as source:
            if hasattr(tarfile, "data_filter"):
                source.extractall(root, filter="data")
            else:
                for member in source.getmembers():
                    target = inside(root, root / member.name)
                    if member.issym() or member.islnk():
                        inside(root, target.parent / member.linkname)
                source.extractall(root)
