"""Resolve and lease node-owned project views for requirement previews."""

import asyncio
from contextlib import asynccontextmanager
from uuid import NAMESPACE_URL, uuid5

from app.config import settings
from app.core.background_tasks import retain_background_task
from app.core.logging import get_logger
from app.core.offload import run_git_job
from app.domains.auth.models.user import Workspace
from app.domains.workspace_asset.services.common.errors import WorkspaceAssetError
from app.workspace_host import client as workspace_host

logger = get_logger(__name__, category="workspace_asset")


def specification(db, workspace_id: str) -> dict | None:
    workspace = db.get(Workspace, workspace_id)
    if not workspace or not workspace.workspace_host:
        return None
    rows = list(workspace.repositories)
    if any(not row.base_commit_sha for row in rows):
        raise WorkspaceAssetError("工作区仓库尚未准备完成。", status_code=409)
    repositories = [
        {"relative": row.repo_slug, "url": row.repo_url, "ref": row.branch_name, "ref_type": row.ref_type or "BRANCH"}
        for row in rows
    ]
    if not repositories and workspace.git_repo_url:
        repositories = [{"relative": ".", "url": workspace.git_repo_url}]
    return {
        "profile": workspace.workspace_host,
        "workspace_path": workspace.project_path,
        "repositories": repositories,
        "pins": {row.repo_slug: row.base_commit_sha for row in rows},
    }


@asynccontextmanager
async def checkout(prepared, job_id, run_token, *, split: bool):
    source = prepared.get("workspace_preview")
    if not source:
        yield prepared["project_path"], None
        return
    remote = settings.WORKSPACE_HOST_MODE == "remote"
    if remote and prepared["backend_name"] != "opencode":
        raise WorkspaceAssetError("远程节点的需求预览需要 OpenCode。", status_code=409)
    preview_id = str(uuid5(NAMESPACE_URL, f"requirements:{job_id}:{run_token or 'initial'}"))
    preparation = asyncio.create_task(
        run_git_job(
            workspace_host.call,
            "workspace.preview_prepare",
            operation_key=preview_id,
            preview_id=preview_id,
            remote_tools=remote,
            split=split,
            **source,
        )
    )
    try:
        result = await asyncio.shield(preparation)
        options = (
            {"binding": result["binding"], "profile": source["profile"], "preview_id": preview_id} if remote else None
        )
        yield result["path"], options
    finally:
        cleanup = retain_background_task(asyncio.create_task(_release(preparation, preview_id, source["profile"])))
        await asyncio.shield(cleanup)


async def _release(preparation: asyncio.Task, preview_id: str, profile: dict) -> None:
    try:
        await preparation
    except Exception:
        # A timed-out request can still have created a checkout on the node.
        pass
    try:
        await run_git_job(
            workspace_host.call,
            "workspace.preview_release",
            profile=profile,
            preview_id=preview_id,
            operation_key=preview_id,
        )
    except (OSError, ValueError) as exc:
        logger.warning("Preview checkout release deferred for {}: {}", preview_id, exc)
