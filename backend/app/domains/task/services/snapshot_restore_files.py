"""Apply a snapshot through verified, bounded Git blob streams."""

import hashlib
import os
import tempfile
from collections import defaultdict
from collections.abc import Callable
from functools import partial
from typing import BinaryIO

from app.core.subprocess_runner import git_stdout
from app.domains.task.services import task_snapshot_store as files

CloneFile = Callable[[str, dict, BinaryIO], bool]


def _copy_blob(source: BinaryIO, item: dict, output: BinaryIO) -> None:
    oid, size = item["oid"], item["size"]
    if source.readline(128) != f"{oid} blob {size}\n".encode():
        raise ValueError("Snapshot blob identity differs")
    algorithm = "sha1" if len(oid) == 40 else "sha256"
    checksum = hashlib.new(algorithm, f"blob {size}\0".encode(), usedforsecurity=False)
    remaining = size
    while remaining:
        block = source.read(min(remaining, 256 * 1024))
        if not block:
            raise ValueError("Snapshot blob is incomplete")
        checksum.update(block)
        output.write(block)
        remaining -= len(block)
    if source.read(1) != b"\n" or checksum.hexdigest() != oid:
        raise ValueError("Snapshot blob checksum differs")


def _install(root: str, saved: dict, name: str, item: dict, write: Callable[[BinaryIO], None]) -> None:
    path = files.safe_path(root, name)
    if os.path.isdir(path):
        os.rmdir(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".restore-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w+b") as handle:
            write(handle)
            if item["mode"] == "120000" and name not in saved.get("link_placeholders", []):
                handle.seek(0)
                os.symlink(
                    os.fsdecode(handle.read()), path, target_is_directory=name in saved.get("directory_links", [])
                )
                return
        os.chmod(temporary, saved["modes"][name])
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def stamp(path: str) -> tuple[int, ...]:
    info = os.lstat(path)
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def apply(root: str, saved: dict, desired: dict, changed: set[str], clone: CloneFile | None = None):
    groups = defaultdict(list)
    cloned = 0
    installed = {}
    for name in sorted(changed & desired.keys()):
        item = desired[name]
        if clone is not None and item["mode"] != "120000":
            # Probe and clone into a private destination. It is committed only
            # after the adapter has validated the source and the cloned extent.
            path = files.safe_path(root, name)
            if not os.path.isdir(path):
                parent = os.path.dirname(path)
                os.makedirs(parent, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=".restore-", dir=parent)
                try:
                    with os.fdopen(fd, "w+b") as handle:
                        if clone(name, item, handle):
                            os.chmod(temporary, saved["modes"][name])
                            os.replace(temporary, path)
                            installed[name] = stamp(path)
                            cloned += 1
                            continue
                finally:
                    if os.path.exists(temporary):
                        os.remove(temporary)
        groups[item["git_dir"]].append((name, item))
    for directory, paths in groups.items():
        for offset in range(0, len(paths), 512):
            batch = paths[offset : offset + 512]
            commands = "".join(item["oid"] + "\n" for _, item in batch).encode()
            with git_stdout(
                ["--git-dir=.", "-c", "core.longpaths=true", "cat-file", "--batch"], cwd=directory, request=commands
            ) as source:
                for name, item in batch:
                    _install(root, saved, name, item, partial(_copy_blob, source, item))
                    installed[name] = stamp(files.safe_path(root, name))
                if source.read(1):
                    raise ValueError("Unexpected snapshot blob output")
    return cloned, installed
