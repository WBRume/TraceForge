"""Standalone ASGI service. No TraceForge API workers or database sessions."""

import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError
from app.domains.workspace_collaboration.content import HASH, MAX_OBJECT_BYTES

from . import asset_files, binary, collaboration, preview, repo_gc
from .client import local_host
from .layout import read_json, write_json
from .operations import dispatch

logger = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 96 * 1024**2


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: UUID
    node_id: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=80)
    payload: dict


def authorize(authorization: Annotated[str, Header()] = "") -> None:
    expected = "Bearer " + settings.WORKSPACE_AGENT_TOKEN.get_secret_value()
    if not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(401, "工作区代理凭证无效。", headers={"WWW-Authenticate": "Bearer"})


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.WORKSPACE_AGENT_TOKEN.get_secret_value():
        raise ValueError("WORKSPACE_AGENT_TOKEN is required by workspace-agent")
    app.state.host = await run_in_threadpool(local_host)
    preview.tool_api.state.host = app.state.host
    if not app.state.host.pool:
        yield
        return
    worker = asyncio.create_task(repo_gc.run_worker(app.state.host), name="workspace_repo_maintenance")
    try:
        yield
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


app = FastAPI(
    title="TraceForge workspace-agent",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(authorize)],
)
app.mount("/preview-tools", preview.tool_api)


@app.get("/v1/health")
def health(request: Request):
    return request.app.state.host.health()


@app.put("/v1/tasks/{task_id}/objects/{sha256}")
async def put_object(task_id: str, sha256: str, request: Request):
    if not HASH.fullmatch(sha256):
        raise HTTPException(422, "协同对象标识无效。")
    try:
        host = request.app.state.host
        with binary.temporary_file(host.layout.transfers) as source:
            await binary.receive(request, source, MAX_OBJECT_BYTES)
            return await run_in_threadpool(collaboration.put_file, host, task_id, sha256, source)
    except ValueError as exc:
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc


@app.get("/v1/tasks/{task_id}/objects/{sha256}")
def get_object(task_id: str, sha256: str, request: Request):
    if not HASH.fullmatch(sha256):
        raise HTTPException(422, "协同对象标识无效。")
    try:
        return binary.DownloadResponse(collaboration.download(request.app.state.host, task_id, sha256))
    except FileNotFoundError as exc:
        raise HTTPException(404, "协同对象不存在。") from exc
    except ValueError as exc:
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc


@app.put("/v1/tasks/{task_id}/assets/{asset_id}/{version_id}/{name}")
async def put_asset(task_id: str, asset_id: str, version_id: str, name: str, request: Request):
    return await _receive_asset(request, asset_files.put, task_id, asset_id, version_id, name)


@app.put("/v1/tasks/{task_id}/asset-copies/{name}")
async def copy_asset_for_agent(task_id: str, name: str, request: Request):
    return await _receive_asset(request, asset_files.cli_copy, task_id, name)


async def _receive_asset(request: Request, operation, *keys):
    try:
        host = request.app.state.host
        with binary.temporary_file(host.layout.transfers) as source:
            await binary.receive(request, source, asset_files.MAX_ASSET_BYTES)
            return await run_in_threadpool(operation, host, *keys, source)
    except ValueError as exc:
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc


@app.get("/v1/tasks/{task_id}/assets/{asset_id}/{version_id}/{name}")
def get_asset(task_id: str, asset_id: str, version_id: str, name: str, request: Request):
    try:
        source = asset_files.read(request.app.state.host, task_id, asset_id, version_id, name)
        return binary.DownloadResponse(binary.download_file(source))
    except FileNotFoundError as exc:
        raise HTTPException(404, "资产版本文件不存在。") from exc
    except ValueError as exc:
        raise HTTPException(getattr(exc, "status_code", 422), str(exc)) from exc


@app.post("/v1/operations")
async def operation(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "工作区请求超出大小限制。")
        body.extend(chunk)
    try:
        value = Operation.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "工作区请求不符合协议。") from None
    return await run_in_threadpool(_execute, request.app.state.host, value)


@app.get("/v1/operations/{operation_id}")
def operation_status(operation_id: UUID, request: Request):
    host = request.app.state.host
    receipt = read_json(host.layout.root / "receipts" / f"{operation_id}.json")
    if receipt is None:
        raise HTTPException(404, "工作区操作回执不存在。")
    if "result" in receipt:
        return {"status": "COMPLETED", "result": receipt["result"]}
    return {"status": "PENDING"}


def _execute(host, value: Operation):
    if value.node_id != host.node_id:
        raise HTTPException(409, "工作区节点不匹配。")
    identifier = str(value.operation_id)
    digest = hashlib.sha256(
        json.dumps([value.name, value.payload], ensure_ascii=True, sort_keys=True).encode()
    ).hexdigest()
    path = host.layout.root / "receipts" / f"{identifier}.json"
    try:
        with host.layout.operation_lock(identifier, timeout=settings.WORKSPACE_AGENT_TIMEOUT_SECONDS):
            receipt = read_json(path)
            if receipt is not None:
                if not hmac.compare_digest(receipt["digest"], digest):
                    raise HTTPException(409, "操作 UUID 已用于其他工作区请求。")
                if "result" in receipt:
                    return {"result": receipt["result"]}
            else:
                write_json(path, {"digest": digest})
            result = jsonable_encoder(dispatch(host, value.name, value.payload))
            # Pure content reads can return tens of MiB. Keep their identity
            # fence but let Git serve the immutable objects again on replay.
            if value.name != "task.collaboration" or value.payload.get("action") != "read":
                write_json(path, {"digest": digest, "result": result})
            return {"result": result}
    except GitWorktreeError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except (ValueError, OSError) as exc:
        logger.warning("Workspace operation %s failed (%s)", value.name, type(exc).__name__)
        raise HTTPException(getattr(exc, "status_code", 409), str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Workspace operation %s failed", value.name)
        raise HTTPException(500, "工作区操作失败。") from exc
