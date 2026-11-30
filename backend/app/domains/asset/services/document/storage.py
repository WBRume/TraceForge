"""任务资产文件存储：.sdd/assets 版本目录、原文件落盘与 CLI 工作区副本。"""

from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from app.config import settings
from app.core.logging import get_logger
from app.domains.asset.models.asset import SddAsset
from app.domains.task.models.task import SddTask
from app.workspace_host import asset_files, binary
from app.workspace_host import client as workspace_host
from app.workspace_host.layout import segment

logger = get_logger(__name__)
MANAGED_PREFIX = "workspace-asset://"


def document_display_name(file_name: str | None, fallback_ext: str = ".md") -> str:
    """Keep the upload's basename for display, independent of its storage name."""
    base = (file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    if not base or base in {".", ".."}:
        return f"document{fallback_ext}"
    stem, ext = os.path.splitext(base)
    return stem[: 255 - len(ext)] + ext if len(ext) < 255 else base[:255]


def normalize_filename(file_name: str | None, fallback_ext: str = ".md") -> str:
    base = os.path.basename(file_name or "").strip()
    if not base:
        base = f"document{fallback_ext}"
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", base).rstrip("._")
    stem, ext = os.path.splitext(sanitized)
    if ext and not stem.strip("._"):
        return f"document{ext}"
    return sanitized.lstrip("._") or f"document{fallback_ext}"


def task_assets_root(task: SddTask) -> str:
    from app.domains.local_resource.service import is_local

    if is_local(task):
        from app.config import _resolve_backend_path

        root = _resolve_backend_path("storage/local-resource-assets", fallback="storage/local-resource-assets")
        root = os.path.join(root, task.workspace_id, task.id)
        os.makedirs(root, exist_ok=True)
        return root
    raw_project_path = str(task.project_path or "").strip()
    if not raw_project_path:
        raise ValueError("Task project path is missing")
    root = os.path.abspath(os.path.join(raw_project_path, ".sdd", "assets"))
    os.makedirs(root, exist_ok=True)
    return root


def version_dir(task: SddTask, asset: SddAsset, version_id: str) -> str:
    path = os.path.join(
        task_assets_root(task),
        asset.id,
        version_id,
    )
    os.makedirs(path, exist_ok=True)
    return path


def write_original_file(
    task: SddTask,
    asset: SddAsset,
    version_id: str,
    file_name: str,
    file_content: bytes,
) -> str:
    if profile := workspace_host.task_profile(task):
        safe = _managed_filename(file_name)
        keys = tuple(segment(key) for key in (task.id, asset.id, version_id, safe))
        source = io.BytesIO(file_content)
        if settings.WORKSPACE_HOST_MODE == "remote":
            binary.send(profile, _original_route(keys), source)
        else:
            workspace_host.require_profile(profile)
            asset_files.put(workspace_host.local_host(), *keys, source)
        return MANAGED_PREFIX + "/".join((profile["node_id"], *keys))
    storage_dir = version_dir(task, asset, version_id)
    safe_name = normalize_filename(file_name)
    target_path = os.path.abspath(os.path.join(storage_dir, safe_name))
    # Never overwrite another version, even if version allocation regresses.
    created = False
    try:
        with open(target_path, "xb") as f:
            created = True
            f.write(file_content)
    except BaseException:
        if created:
            remove_original_file(target_path)
        raise
    return target_path


def remove_original_file(path: str) -> None:
    """Remove only this write's original; cleanup failures must not mask a DB failure."""
    if path.startswith(MANAGED_PREFIX):
        try:
            profile, keys = _managed_reference(path)
            task_id, asset_id, version_id, name = keys
            workspace_host.call(
                "task.asset_remove",
                profile=profile,
                task_id=task_id,
                asset_id=asset_id,
                version_id=version_id,
                name=name,
                operation_key=f"{task_id}:{asset_id}:{version_id}",
            )
        except (OSError, ValueError):
            logger.exception("Failed to remove uncommitted managed document original: {}", path)
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Failed to remove uncommitted document original: {}", path)
        return
    try:
        os.rmdir(os.path.dirname(path))
    except OSError:
        pass  # Keep any directory that is no longer empty.


def write_cli_workspace_copy(task: SddTask, file_name: str, file_content: bytes) -> str:
    """将文件副本写入任务 CLI 工作区 .sdd/diagnosis/，供 AI 会话直接读取。"""
    from app.domains.local_resource.service import is_local, materialize_file

    if is_local(task):
        return materialize_file(task, ".sdd/diagnosis/" + normalize_filename(file_name), file_content)
    if profile := workspace_host.task_profile(task):
        name = _managed_filename(file_name)
        payload = io.BytesIO(file_content)
        if settings.WORKSPACE_HOST_MODE == "remote":
            return binary.send(profile, f"v1/tasks/{segment(task.id)}/asset-copies/{name}", payload)["path"]
        workspace_host.require_profile(profile)
        return asset_files.cli_copy(workspace_host.local_host(), task.id, name, payload)["path"]
    base_dir = str(getattr(task, "project_path", "") or "").strip() or os.getcwd()
    cli_dir = os.path.abspath(os.path.join(base_dir, ".sdd", "diagnosis"))
    os.makedirs(cli_dir, exist_ok=True)
    cli_path = os.path.join(cli_dir, file_name)
    with open(cli_path, "wb") as f:
        f.write(file_content)
    return cli_path


def _managed_filename(file_name: str) -> str:
    stem, ext = os.path.splitext(normalize_filename(file_name))
    stem = stem.lstrip("-._")[:120].rstrip(".") or "document"
    return stem + ext[:24].rstrip(".")


def _managed_reference(path: str) -> tuple[dict, tuple[str, str, str, str]]:
    node, task_id, asset_id, version_id, name = (segment(part) for part in path.removeprefix(MANAGED_PREFIX).split("/"))
    profile = workspace_host.require_profile(None)
    if profile["node_id"] != node:
        raise ValueError("资产版本属于其他工作区节点。")
    return profile, (task_id, asset_id, version_id, name)


def _original_route(keys: tuple[str, str, str, str]) -> str:
    return f"v1/tasks/{keys[0]}/assets/" + "/".join(keys[1:])


def open_original(path: str):
    if not path.startswith(MANAGED_PREFIX):
        return open(path, "rb")
    profile, keys = _managed_reference(path)
    if settings.WORKSPACE_HOST_MODE == "remote":
        return binary.fetch(profile, _original_route(keys), asset_files.MAX_ASSET_BYTES)
    return asset_files.read(workspace_host.local_host(), *keys)


def download_original(path: str):
    profile, keys = _managed_reference(path)
    if settings.WORKSPACE_HOST_MODE == "remote":
        return binary.download(profile, _original_route(keys), asset_files.MAX_ASSET_BYTES)
    return binary.download_file(asset_files.read(workspace_host.local_host(), *keys))


def materialize_spec(path: str) -> str:
    profile, (task_id, asset_id, version_id, name) = _managed_reference(path)
    return workspace_host.call(
        "task.spec_materialize", profile=profile, task_id=task_id, asset_id=asset_id, version_id=version_id, name=name
    )


@contextmanager
def local_original(path: str):
    """Supply a disposable path to parsers that require a local file."""
    if not path.startswith(MANAGED_PREFIX):
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="traceforge-asset-", dir=binary.transfer_directory()) as temporary:
        target = Path(temporary, path.rsplit("/", 1)[-1])
        with open_original(path) as source, target.open("wb") as output:
            shutil.copyfileobj(source, output, length=binary.CHUNK_BYTES)
        yield str(target)
