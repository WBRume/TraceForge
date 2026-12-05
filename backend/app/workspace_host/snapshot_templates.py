"""Seed task-owned rollback trees from immutable, leased checkout artifacts."""

import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter
from typing import BinaryIO

from loguru import logger

from app.domains.task.services import task_git_snapshot_store as git_store
from app.domains.task.services import task_snapshot_store as files

from . import repo_generations
from .layout import read_json, write_json
from .reflink import FICLONE, clone_tree


def _stat_key(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _under(relative: str, name: str) -> str:
    return name if relative == "." else relative + "/" + name


def _names(directory: Path, command: list[str]) -> set[str]:
    return {os.fsdecode(name) for name in git_store.git(str(directory), command).split(b"\0") if name}


class WorktreeSnapshots:
    clone_file = None

    def seed(self, root, checkpoint, store, policy):
        return None


class ReflinkSnapshots:
    def __init__(self, layout, pool, entries, leases: ExitStack):
        self.layout, self.pool, self.entries, self.leases = layout, pool, entries, leases
        self._restore_artifacts = {}

    def _artifact(self, base: Path, template: Path, policy: dict) -> Path:
        digest = hashlib.sha256(json.dumps([git_store.VERSION, policy], sort_keys=True).encode()).hexdigest()[:24]
        artifact = template / ("snapshot-" + digest)
        if (artifact / "seed.json").is_file():
            return artifact
        key = repo_generations.key_for(base.name)
        with self.layout.lock("template-snapshot", key, template.name, digest):
            if not (artifact / "seed.json").is_file():
                with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=template) as temporary:
                    building = Path(temporary) / "artifact"
                    self._build(base, template, building, policy)
                    building.rename(artifact)
        return artifact

    @staticmethod
    def _build(base: Path, template: Path, artifact: Path, policy: dict) -> None:
        started = perf_counter()
        root = str(template / "tree")
        repos, directories, leaves = git_store.scan(root, policy)
        if repos:
            raise ValueError("Snapshot template contains Git control paths")
        tracked = _names(base, ["ls-tree", "-r", "--name-only", "-z", template.name])
        for name in tracked - leaves.keys():
            leaves[name] = os.lstat(files.safe_path(root, name))
        fmt = git_store.git(str(base), ["rev-parse", "--show-object-format"]).decode().strip()
        shadow = git_store.Shadow(root, str(artifact), ".", None, object_format=fmt)
        part = shadow.capture(sorted(leaves), "refs/workspace/template")
        entries = git_store.tree_entries(part, root, paths=files.validate_relative_path)
        write_json(
            artifact / "seed.json",
            {
                "tree": part["tree"],
                "shadow": Path(shadow.directory).name,
                "tracked": sorted(tracked),
                "directories": directories,
                "modes": {name: stat.S_IMODE(info.st_mode) for name, info in leaves.items()},
                "files": {name: [item["oid"], item["mode"], _stat_key(leaves[name])] for name, item in entries.items()},
            },
        )
        logger.info(
            "Snapshot template built: commit={} files={} elapsed_ms={:.1f}",
            template.name,
            len(entries),
            (perf_counter() - started) * 1000,
        )

    def seed(self, root: str, checkpoint: str, store: str, policy: dict) -> dict | None:
        if not self.entries or (Path(store) / "shadow").exists():
            return None
        started = perf_counter()
        with ExitStack() as templates:
            sources = []
            for base, worktree, entry in self.entries:
                template = templates.enter_context(self.pool.existing(base, entry["sha"]))
                if template is None or not self._matching_index(worktree, entry["sha"]):
                    return None
                artifact = self._artifact(base, template, policy)
                sources.append((worktree, entry["relative"], artifact))
            return self._seed(root, checkpoint, store, policy, sources, started)

    @staticmethod
    def _matching_index(worktree: Path, sha: str) -> bool:
        head = git_store.git(str(worktree), ["rev-parse", "HEAD"]).decode().strip()
        return head == sha and not _names(worktree, ["diff-index", "--cached", "--name-only", "-z", sha])

    def _seed(self, root, checkpoint, store, policy, sources, started):
        from app.domains.task.services.task_session_snapshot_service import _git_state

        token = hashlib.sha256(os.path.abspath(checkpoint).encode()).hexdigest()
        ref = "refs/workspace/" + token
        metadata = Path(checkpoint) / "git"
        metadata.mkdir(exist_ok=True)
        payload = {
            "version": git_store.VERSION,
            "task_root": root,
            "object_store": store,
            "policy": policy,
            "tracked": [],
            "partitions": [],
            "directories": [],
            "modes": {},
            "directory_links": [],
            "link_placeholders": [],
            "repositories": [],
        }
        scoped = frozenset(relative for _, relative, _ in sources)
        if "." not in scoped:
            repos, directories, leaves = git_store.scan(root, policy, sealed=scoped)
            if repos:
                return None
            payload["directories"].extend(directories)
            if leaves:
                payload["partitions"].append(git_store.Shadow(root, store, ".", None).capture(sorted(leaves), ref))
                payload["modes"].update((name, stat.S_IMODE(info.st_mode)) for name, info in leaves.items())
        overlay_count = 0
        try:
            for worktree, relative, artifact in sources:
                seed = read_json(artifact / "seed.json")
                shadow = git_store.Shadow(root, store, relative, str(worktree))
                clone_tree(artifact / "shadow" / seed["shadow"], Path(shadow.directory))
                shadow.cold = False
                files.write_json(os.path.join(shadow.directory, "owner.json"), {"root": root, "relative": relative})
                dirty = _names(worktree, ["diff-files", "--name-only", "-z"]) | _names(
                    worktree, ["ls-files", "--others", "-z"]
                )
                modes, directories = seed["modes"], set(seed["directories"])
                existing, removed = self._overlay(worktree, policy, dirty, modes, directories)
                part = {
                    "relative": relative,
                    "git_dir": shadow.directory,
                    "tree": seed["tree"],
                    "ref": ref,
                    "link_placeholders": [],
                }
                if existing or removed:
                    part = shadow.capture_paths(part, existing, removed, ref)
                else:
                    shadow.run(["update-ref", ref, part["tree"]])
                    part["checkout_template"] = True
                shadow.run(["update-ref", "-d", "refs/workspace/template"])
                overlay_count += len(existing) + len(removed)
                payload["partitions"].append(part)
                payload["tracked"].extend(_under(relative, name) for name in seed["tracked"])
                payload["directories"].extend(_under(relative, name) for name in sorted(directories))
                payload["modes"].update((_under(relative, name), mode) for name, mode in modes.items())
                payload["repositories"].append(_git_state(root, str(worktree), str(metadata)))
            files.write_json(os.path.join(checkpoint, "worktree.json"), payload)
        except BaseException:
            shutil.rmtree(Path(store) / "shadow", ignore_errors=True)
            raise
        logger.info(
            "Snapshot template seeded: repositories={} overlay_files={} elapsed_ms={:.1f}",
            len(sources),
            overlay_count,
            (perf_counter() - started) * 1000,
        )
        return payload

    @staticmethod
    def _overlay(worktree, policy, dirty, modes, directories):
        existing, removed = [], []
        for name in sorted(dirty):
            if files.excluded(name, policy) and name not in modes:
                continue
            full = Path(files.safe_path(str(worktree), name))
            try:
                info = full.lstat()
            except (FileNotFoundError, NotADirectoryError):
                info = None
            if info is not None and (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                existing.append(name)
                modes[name] = stat.S_IMODE(info.st_mode)
            elif name in modes:
                removed.append(name)
                modes.pop(name)
            elif info is not None and not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Unsupported snapshot file: {name}")
            for parent in full.parents:
                if parent == worktree:
                    break
                relative = parent.relative_to(worktree).as_posix()
                if parent.is_dir() and not files.excluded(relative, policy):
                    directories.add(relative)
                else:
                    directories.discard(relative)
        return existing, removed

    def clone_file(self, name: str, item: dict, output: BinaryIO) -> bool:
        for base, _, entry in self.entries:
            relative = entry["relative"]
            if relative != "." and not name.startswith(relative + "/"):
                continue
            if relative not in self._restore_artifacts:
                template = self.leases.enter_context(self.pool.existing(base, entry["sha"]))
                self._restore_artifacts[relative] = self._load_restore_artifact(template)
            source = self._restore_artifacts[relative]
            return source is not None and self._clone(
                source, name if relative == "." else name[len(relative) + 1 :], item, output
            )
        return False

    @staticmethod
    def _load_restore_artifact(template):
        from app.domains.task.services.task_session_snapshot_service import _snapshot_policy

        if template is not None:
            digest = hashlib.sha256(
                json.dumps([git_store.VERSION, _snapshot_policy()], sort_keys=True).encode()
            ).hexdigest()[:24]
            seed = read_json(template / ("snapshot-" + digest) / "seed.json")
            if seed is not None:
                return template / "tree", seed["files"]
        return None

    @staticmethod
    def _clone(source, relative, item, output):
        import fcntl

        root, entries = source
        saved = entries.get(relative)
        if not saved or saved[:2] != [item["oid"], item["mode"]] or saved[2][2] != item["size"]:
            return False
        target = files.safe_path(str(root), relative)
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False
        with os.fdopen(fd, "rb") as candidate:
            if _stat_key(os.fstat(candidate.fileno())) != saved[2]:
                return False
            try:
                fcntl.ioctl(output.fileno(), FICLONE, candidate.fileno())
            except OSError as exc:
                if exc.errno in {errno.EXDEV, errno.ENOTTY, errno.EOPNOTSUPP}:
                    return False
                raise
            if _stat_key(os.fstat(candidate.fileno())) != saved[2] or os.fstat(output.fileno()).st_size != item["size"]:
                raise ValueError("Snapshot template changed during restore")
        return True
