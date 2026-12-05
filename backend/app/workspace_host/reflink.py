"""Strict XFS clones and the per-repository template pool."""

import hashlib
import os
import re
import shutil
import struct
import tempfile
from contextlib import contextmanager
from pathlib import Path

from app.core.subprocess_runner import run_process
from app.domains.task.services.git_worktree_service import GitWorktreeError

from . import repo_generations
from .layout import Layout, inside, write_json
from .repo_objects import commits
from .repository import git, git_bytes

FICLONE = 0x40049409


def _mount(path: Path) -> tuple[str, str]:
    matches = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount, fs = line.split(" - ", 1)
        fields = mount.split()
        name = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        if path.is_relative_to(name):
            matches.append((len(name), fields[0], fs.split()[0]))
    _, mount_id, filesystem = max(matches)
    return mount_id, filesystem


def _check_git_stat(directory: Path) -> None:
    with tempfile.TemporaryDirectory(prefix=".git-stat-", dir=directory) as temporary:
        root = Path(temporary)
        git(root, "init", "--quiet", "--object-format=sha1")
        probe = root / "probe.bin"
        probe.write_bytes(b"\x00old")
        os.utime(probe, (1, 1))
        git(root, "-c", "core.splitIndex=false", "add", "--", probe.name, env={"GIT_INDEX_VERSION": "2"})
        probe.write_bytes(b"\x00new")
        os.utime(probe, (1, 1))

        # Give the indexed ctime the same second and a different nanosecond.
        # The old mtime keeps Git's timestamp race heuristic out of this check.
        path = root / ".git" / "index"
        index = bytearray(path.read_bytes()[:-20])
        seconds, nanoseconds = divmod(probe.stat().st_ctime_ns, 10**9)
        struct.pack_into(">2I", index, 12, seconds & 0xFFFFFFFF, nanoseconds ^ 1)
        path.write_bytes(index + hashlib.sha1(index, usedforsecurity=False).digest())
        modified = git(
            root,
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.checkStat=default",
            "-c",
            "core.trustctime=true",
            "diff-files",
            "--name-only",
            "--",
            probe.name,
        )
        if modified != probe.name:
            raise ValueError("xfs_reflink 需要支持纳秒级文件时间比较的 Git（USE_NSEC）。")


def check_volume(layout: Layout) -> None:
    if os.name != "posix" or not Path("/proc/self/mountinfo").is_file():
        raise ValueError("xfs_reflink 仅支持 Linux XFS。")
    import fcntl

    mount_id, filesystem = _mount(layout.root)
    if filesystem != "xfs":
        raise ValueError("xfs_reflink 要求 WORKSPACE_DATA_ROOT 位于启用 Reflink 的 XFS。")
    probe = b"FICLONE probe"
    with tempfile.TemporaryFile(dir=layout.root / "templates") as original:
        original.write(probe * 512)
        original.flush()
        for name in ("repos", "templates", "tasks", "snapshots", "assets", "previews", "trash"):
            target = layout.root / name
            if _mount(target) != (mount_id, "xfs"):
                raise ValueError(f"xfs_reflink 目录必须在同一 XFS 挂载点：{target}")
            with tempfile.TemporaryFile(dir=target) as cloned:
                try:
                    fcntl.ioctl(cloned.fileno(), FICLONE, original.fileno())
                except OSError as exc:
                    raise ValueError(f"xfs_reflink FICLONE 自检失败：{target}") from exc
                if cloned.read(len(probe)) != probe:
                    raise ValueError("xfs_reflink FICLONE 校验失败。")
    _check_git_stat(layout.root / "templates")


def clone_tree(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    if _mount(source) != _mount(target):
        raise GitWorktreeError("工作树与模板必须位于同一个 XFS 挂载点。")
    result = run_process(
        ["cp", "-a", "--reflink=always", "--no-preserve=ownership", "--", str(source) + "/.", str(target)]
    )
    if result.returncode:
        raise GitWorktreeError(f"XFS Reflink 失败：{result.stderr.strip()[-600:]}")


def _stamp_index(source: Path, target: Path, checkout: Path, algorithm: str, *, skip: set[str] | None = None) -> None:
    """Install a private index with this clone's stat data, without hashing its files.

    The pool writes a standard v2 index. Preserve flags, modes and object IDs,
    discard optional extensions, and let Git write an ordinary current mtime.
    """
    index = bytearray(source.read_bytes())
    digest_size = hashlib.new(algorithm).digest_size
    signature, version, count = struct.unpack_from(">4sII", index)
    if signature != b"DIRC" or version != 2:
        raise GitWorktreeError("Reflink 模板索引格式无效。")
    offset = 12
    for _ in range(count):
        start = offset + 40 + digest_size + 2
        end = index.index(0, start)
        name = os.fsdecode(bytes(index[start:end]))
        following = offset + ((end - offset + 1 + 7) // 8) * 8
        if skip and name in skip:
            offset = following
            continue
        path = checkout / name
        if not path.is_relative_to(checkout) or ".." in path.parts:
            raise GitWorktreeError("Reflink 模板索引路径无效。")
        info = path.lstat()
        values = (
            *divmod(info.st_ctime_ns, 10**9),
            *divmod(info.st_mtime_ns, 10**9),
            info.st_dev,
            info.st_ino,
        )
        struct.pack_into(">6I", index, offset, *(value & 0xFFFFFFFF for value in values))
        struct.pack_into(">3I", index, offset + 28, info.st_uid, info.st_gid, info.st_size & 0xFFFFFFFF)
        offset = following
    index = index[:offset]
    index.extend(hashlib.new(algorithm, index).digest())
    lock = target.with_name(target.name + ".lock")
    with lock.open("xb") as handle:
        try:
            handle.write(index)
            handle.close()
            lock.replace(target)
        finally:
            lock.unlink(missing_ok=True)


class TemplatePool:
    def __init__(self, layout: Layout, limit: int):
        self.layout = layout
        self.limit = limit

    @staticmethod
    def _ready(pool: Path) -> list[Path]:
        if not pool.is_dir():
            return []
        return [
            entry
            for entry in pool.iterdir()
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", entry.name)
            and not entry.is_symlink()
            and (entry / ".ready").is_file()
        ]

    def _pool(self, name: str) -> Path:
        root = self.layout.root / "templates"
        return inside(root, root / name)

    def _legacy_names(self, repo: Path, key: str):
        routes = repo_generations.route(self.layout, key)
        names = {repo.name, routes["current"], routes["retired"]} - {None, f"{key}.git"}
        return sorted(name for name in names if repo_generations.key_for(name) == key)

    def ready_commits(self, repo: Path) -> set[str]:
        key = repo_generations.key_for(repo.name)
        return {
            item.name
            for pool in (self._pool(key), *(self._pool(Path(name).stem) for name in self._legacy_names(repo, key)))
            for item in self._ready(pool)
        }

    def adopt_legacy(self, repo: Path) -> None:
        key = repo_generations.key_for(repo.name)
        with self.layout.lock("template-pool", key):
            self._adopt_legacy(repo, key, self._pool(key))

    def _adopt_legacy(self, repo: Path, key: str, pool: Path) -> None:
        for name in self._legacy_names(repo, key):
            legacy = self._pool(Path(name).stem)
            if not legacy.is_dir():
                continue
            with self.layout.lock("template-pool", name):
                for source in self._ready(legacy):
                    target = inside(pool, pool / source.name)
                    if target.exists():
                        continue
                    pool.mkdir(exist_ok=True)
                    with self.layout.lock("template", name, source.name):
                        source.rename(target)

    def _build(self, repo: Path, key: str, pool: Path, target: Path, donors: list[Path]) -> None:
        algorithm = git(repo, "rev-parse", "--show-object-format")
        donor = min(
            donors,
            key=lambda item: git_bytes(repo, "diff", "--no-renames", "--name-only", "-z", item.name, target.name).count(
                b"\0"
            ),
            default=None,
        )
        with tempfile.TemporaryDirectory(prefix=".building-", dir=pool) as directory:
            temporary = Path(directory) / "template"
            tree = temporary / "tree"
            tree.mkdir(parents=True)
            index = temporary / "index"
            if donor:
                with self.layout.lock("template", key, donor.name, shared=True):
                    clone_tree(donor / "tree", tree)
                    _stamp_index(donor / "index", index, tree, algorithm)
            cmd = ["--git-dir", str(repo), "--work-tree", str(tree), "-c", "core.splitIndex=false"]
            env = {"GIT_INDEX_FILE": str(index), "GIT_INDEX_VERSION": "2"}
            git(repo, *cmd, "read-tree", "--reset", "-u", target.name, env=env)
            git(repo, *cmd, "update-index", "--index-version", "2", env=env)
            write_json(temporary / "meta.json", {"commit": target.name, "donor": donor.name if donor else None})
            (temporary / ".ready").touch()
            temporary.rename(target)

    def _evict(self, pool: Path, key: str, target: Path) -> None:
        remainder = [item for item in self._ready(pool) if item != target]
        excess = len(remainder) + 1 - self.limit
        if excess > 0:
            for item in sorted(remainder, key=lambda item: (item / ".ready").stat().st_mtime_ns)[:excess]:
                with self.layout.lock("template", key, item.name):
                    shutil.rmtree(item)

    @contextmanager
    def existing(self, repo: Path, sha: str):
        """Read a published template without rebuilding an evicted commit."""
        key = repo_generations.key_for(repo.name)
        pool = self._pool(key)
        target = inside(pool, pool / sha)
        with self.layout.lock("template", key, sha, shared=True):
            yield target if (target / ".ready").is_file() else None

    @contextmanager
    def lease(self, repo: Path, sha: str, *, historical: bool = False):
        key = repo_generations.key_for(repo.name)
        pool = self._pool(key)
        pool.mkdir(exist_ok=True)
        # A cache hit avoids the builder gate. All copies hold a read lease
        # until their private index is installed, so eviction cannot race them.
        target = inside(pool, pool / sha)
        if not historical:
            with self.layout.lock("template", key, sha, shared=True):
                if (target / ".ready").is_file():
                    os.utime(target / ".ready", None)
                    yield target
                    return
        with self.layout.lock("template-pool", key):
            self._adopt_legacy(repo, key, pool)
            ready = self._ready(pool)
            available = commits(repo, {item.name for item in ready})
            donors = [item for item in ready if item.name in available]
            if historical:
                latest = max(donors, key=lambda item: (item / "meta.json").stat().st_mtime_ns, default=None)
                if latest is not None:
                    target = latest
            if not (target / ".ready").exists():
                if target.exists():
                    shutil.rmtree(target)
                self._build(repo, key, pool, target, donors)
            self._evict(pool, key, target)
            pin = self.layout.lock("template", key, target.name, shared=True)
            pin.__enter__()
        try:
            os.utime(target / ".ready", None)
            yield target
        finally:
            pin.__exit__(None, None, None)

    def populate(self, repo: Path, worktree: Path, sha: str, *, historical: bool = False) -> None:
        with self.lease(repo, sha, historical=historical) as template:
            clone_tree(template / "tree", worktree)
            algorithm = git(repo, "rev-parse", "--show-object-format")
            index = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
            inside(repo / "worktrees", index)
            _stamp_index(template / "index", index, worktree, algorithm)
