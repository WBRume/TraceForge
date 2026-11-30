"""Lossless Git state capture and incremental recovery of a cold task."""

import os
import shutil
import stat
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError

from .layout import Layout, inside
from .repository import git, git_bytes, git_result, validate_commit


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


def preflight(worktree: Path) -> None:
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        if Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise GitWorktreeError("任务仓库正在进行 Git 操作，暂不能休眠。")
    if git(worktree, "ls-files", "-u"):
        raise GitWorktreeError("任务仓库存在未合并的索引项，暂不能休眠。")


def _quote_hash_path(path: bytes) -> bytes:
    # hash-object accepts Git's C-style quoting on its newline-delimited stdin.
    if all(32 <= byte < 127 and byte not in (34, 92) for byte in path):
        return path + b"\n"
    return (
        b'"'
        + b"".join(
            bytes((byte,)) if 32 <= byte < 127 and byte not in (34, 92) else f"\\{byte:03o}".encode() for byte in path
        )
        + b'"\n'
    )


def _raw_overlay(worktree: Path, canonical: str, env: dict, since: int, inherited: list[str]) -> tuple[str, list[str]]:
    inherited_paths = set(inherited)
    files = []
    for row in git_bytes(worktree, "ls-tree", "-r", "-z", canonical).split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, kind, oid = header.split()
        if kind != b"blob":
            continue
        relative = os.fsdecode(name)
        info = (worktree / relative).lstat()
        recent = info.st_ctime_ns >= since if os.name != "nt" else info.st_mtime_ns >= since
        if not recent and relative not in inherited_paths:
            continue
        # The canonical tree already stores symlink targets as raw bytes.
        if stat.S_ISLNK(info.st_mode) and mode == b"120000":
            continue
        if not stat.S_ISREG(info.st_mode):
            raise GitWorktreeError("捕获休眠快照时工作区文件类型发生变化。")
        files.append((name, mode, oid))

    updates = bytearray()
    exact_paths = []
    if files:
        oids = git_bytes(
            worktree,
            "hash-object",
            "-w",
            "--stdin-paths",
            "--no-filters",
            data=b"".join(_quote_hash_path(name) for name, _, _ in files),
        ).splitlines()
        if len(oids) != len(files):
            raise GitWorktreeError("休眠原始文件的 Git 对象数量不匹配。")
    else:
        oids = []
    for (name, mode, oid), raw_oid in zip(files, oids, strict=True):
        if raw_oid != oid:
            updates.extend(mode + b" " + raw_oid + b"\t" + name + b"\0")
        else:
            # Even equal blobs may differ from the bytes written by checkout filters.
            exact_paths.append(os.fsdecode(name))
    if updates:
        git_bytes(worktree, "update-index", "-z", "--index-info", data=bytes(updates), env=env)
    return git(worktree, "write-tree", env=env), exact_paths


def capture(layout: Layout, base: Path, worktree: Path, since: int, inherited: list[str]) -> tuple[str, list[str]]:
    head = git(worktree, "rev-parse", "HEAD")
    index = git(worktree, "write-tree")
    live_index = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    with tempfile.TemporaryDirectory(prefix=".cold-index-", dir=layout.root / "state") as temp:
        temporary_index = Path(temp, "index")
        env = {"GIT_INDEX_FILE": str(temporary_index)}
        if live_index.is_file():
            shutil.copyfile(live_index, temporary_index)
        else:
            git(worktree, "read-tree", index, env=env)
        git(worktree, "update-index", "--no-split-index", env=env)
        git(worktree, "add", "-A", "--", ".", env=env)
        tree = git(worktree, "write-tree", env=env)
        raw, exact_paths = _raw_overlay(worktree, tree, env, since, inherited)
    staged = _commit(base, index, [head], "TraceForge hibernated index")
    overlay = _commit(base, raw, [], "TraceForge hibernated raw bytes")
    checkpoint = _commit(base, tree, [head, staged, overlay], "TraceForge hibernated worktree")
    validate_commit(str(base), checkpoint, guard_links=True)
    return checkpoint, exact_paths


def _changed_paths(base: Path, left: str, right: str) -> list[str]:
    output = git_bytes(base, "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", left, right)
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def restore(
    layout: Layout,
    base: Path,
    worktree: Path,
    checkpoint: str,
    *,
    exact_paths: list[str],
    cache_stats: bool = False,
) -> list[str]:
    head = git(base, "rev-parse", checkpoint + "^1")
    index = git(base, "rev-parse", checkpoint + "^2^{tree}")
    index_path = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    overlay = git_result(base, "rev-parse", "--verify", "--quiet", checkpoint + "^3^{tree}")
    canonical = checkpoint + "^{tree}"
    raw = overlay.stdout.decode().strip() if overlay.returncode == 0 else canonical
    changed = _changed_paths(base, canonical, raw) if overlay.returncode == 0 else _changed_paths(base, head, raw)
    if overlay.returncode == 0:
        git(worktree, "read-tree", "--reset", "-u", canonical)
    if overlay.returncode != 0 or changed or exact_paths:
        with _raw_git(layout, base, worktree) as (scratch, cmd, env):
            if index_path.is_file():
                shutil.copyfile(index_path, scratch / "index")
            if overlay.returncode != 0 or changed:
                git(worktree, *cmd, "read-tree", "--reset", "-u", raw, env=env)
            if exact_paths:
                # Reset only the scratch index's stat data so checkout-index writes these blobs.
                git(worktree, *cmd, "read-tree", raw, env=env)
                paths = b"".join(os.fsencode(name) + b"\0" for name in exact_paths)
                git_bytes(worktree, *cmd, "checkout-index", "--force", "-z", "--stdin", data=paths, env=env)
    with layout.repository_lock(base):
        git(worktree, "reset", "--mixed", "--no-refresh", head)
    git(worktree, "read-tree", index)
    if cache_stats:
        from .reflink import _stamp_index

        dirty = set(_changed_paths(base, index, canonical))
        dirty.update(changed)
        git(worktree, "update-index", "--index-version", "2")
        _stamp_index(index_path, index_path, worktree, git(base, "rev-parse", "--show-object-format"), skip=dirty)
    return changed + exact_paths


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
