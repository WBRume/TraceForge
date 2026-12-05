"""Lease a pinned repository view for a local execution."""

import asyncio
from contextlib import asynccontextmanager

from app.core.background_tasks import retain_background_task
from app.core.logging import get_logger
from app.core.offload import run_git_job

from . import client as workspace_host

logger = get_logger(__name__)


@asynccontextmanager
async def checkout(source: dict, preview_id: str):
    preparation = asyncio.create_task(
        run_git_job(
            workspace_host.call,
            "workspace.preview_prepare",
            operation_key=preview_id,
            preview_id=preview_id,
            **source,
        )
    )
    try:
        result = await asyncio.shield(preparation)
        yield result["path"]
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
