"""Managed originals and Agent-readable copies of task documents."""

import hashlib
import os
import time
from pathlib import Path
from uuid import uuid4

from .binary import chunks
from .layout import inside, segment

MAX_ASSET_BYTES = 64 * 1024 * 1024


def original(host, task_id: str, asset_id: str, version_id: str, name: str) -> Path:
    root = host.layout.root / "assets"
    return inside(root, root / segment(task_id) / segment(asset_id) / segment(version_id) / segment(name))


def _write(path: Path, source, *, immutable: bool) -> int:
    source.seek(0)
    if immutable and path.is_file():
        checksum = hashlib.sha256()
        for block in chunks(source):
            checksum.update(block)
        entry = hashlib.sha256()
        with path.open("rb") as saved:
            for block in chunks(saved):
                entry.update(block)
        if entry.digest() != checksum.digest():
            raise ValueError("资产版本已存在且文件内容不同。")
        return path.stat().st_size
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}-{uuid4().hex}.part")
    try:
        size = 0
        with temporary.open("xb") as output:
            for block in chunks(source):
                size += len(block)
                if size > MAX_ASSET_BYTES:
                    raise ValueError("资产文件超过 64 MiB 限制。")
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        return size
    finally:
        temporary.unlink(missing_ok=True)


def put(host, task_id: str, asset_id: str, version_id: str, name: str, source) -> dict:
    path = original(host, task_id, asset_id, version_id, name)
    with host.layout.lock("task-assets", task_id, shared=True):
        host.require_state(task_id)
        with host.layout.lock("asset-version", task_id, asset_id, version_id):
            return {"size": _write(path, source, immutable=True)}


def read(host, task_id: str, asset_id: str, version_id: str, name: str):
    with host.layout.lock("task-assets", segment(task_id), shared=True):
        host.require_state(task_id)
        return original(host, task_id, asset_id, version_id, name).open("rb")


def remove(host, task_id: str, asset_id: str, version_id: str, name: str) -> None:
    with host.layout.lock("task-assets", segment(task_id), shared=True):
        with host.layout.lock("asset-version", task_id, asset_id, version_id):
            file = original(host, task_id, asset_id, version_id, name)
            file.unlink(missing_ok=True)
            try:
                file.parent.rmdir()
            except OSError:
                pass


def cli_copy(host, task_id: str, name: str, source) -> dict:
    with host.layout.lock("task", segment(task_id)):
        root = Path(host.activate(task_id))
        path = inside(root, root / ".sdd" / "diagnosis" / segment(name))
        _write(path, source, immutable=False)
        return {"path": path.as_posix()}


def materialize_spec(host, task_id: str, asset_id: str, version_id: str, name: str) -> str:
    root = host.layout.task(task_id)
    target = inside(root, root / ".sdd" / "spec" / segment(version_id) / segment(name))
    with read(host, task_id, asset_id, version_id, name) as source:
        _write(target, source, immutable=True)
    return target.as_posix()


def archive(host, task_id: str) -> None:
    root = host.layout.root / "assets"
    source = inside(root, root / segment(task_id))
    trash = host.layout.root / "trash"
    target = inside(trash, trash / f"assets-{task_id}")
    with host.layout.lock("task-assets", task_id):
        if source.is_dir() and not target.exists():
            source.rename(target)
            os.utime(target, None)


def collect(host, live: list[str]) -> None:
    root = host.layout.root / "assets"
    prefix = f"workspace-asset://{host.node_id}/"
    keep = {name.removeprefix(prefix) for name in live if name.startswith(prefix)}
    cutoff = time.time() - 24 * 3600
    for file in root.glob("*/*/*/*"):
        rel = file.relative_to(root)
        if file.is_symlink() or not file.is_file() or rel.as_posix() in keep or file.stat().st_mtime >= cutoff:
            continue
        task_id, asset_id, version_id, name = rel.parts
        if name.startswith(".") and name.endswith(".part"):
            with host.layout.lock("task-assets", segment(task_id), shared=True):
                with host.layout.lock("asset-version", task_id, asset_id, version_id):
                    file.unlink(missing_ok=True)
        else:
            remove(host, task_id, asset_id, version_id, name)
