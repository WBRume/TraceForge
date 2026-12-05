"""Standalone ASGI service. No Tolfane API workers or database sessions."""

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
from app.core import git_progress
from app.core.git_failures import redact, storage_failure_code
from app.domains.task.services.git_worktree_service import GitWorktreeError
from app.domains.workspace_collaboration.content import HASH, MAX_OBJECT_BYTES

from . import asset_files, binary, collaboration, provision, repo_gc, tool_relay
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
    app.state.provision = provision.ProvisionOperations(app.state.host, _execute)
    app.state.domain_tool_relays = tool_relay.tool_api.state.domain_tool_relays = {}
    worker = (
        asyncio.create_task(repo_gc.run_worker(app.state.host), name="workspace_repo_maintenance")
        if app.state.host.pool
        else None
    )
    try:
        yield
    finally:
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await run_in_threadpool(app.state.provision.close)


app = FastAPI(
    title="Tolfane workspace-agent",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(authorize)],
)
app.include_router(tool_relay.router)
app.mount("/domain-tools", tool_relay.tool_api)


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


async def _read_operation(request: Request) -> Operation:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "工作区请求超出大小限制。")
        body.extend(chunk)
    try:
        return Operation.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "工作区请求不符合协议。") from None


@app.post("/v1/operations")
async def operation(request: Request):
    value = await _read_operation(request)
    return await run_in_threadpool(_execute, request.app.state.host, value)


@app.post("/v1/workspace-preparations", status_code=202)
async def start_preparation(request: Request):
    value = await _read_operation(request)
    return await run_in_threadpool(request.app.state.provision.start, value, _operation_digest(value))


@app.get("/v1/workspace-preparations/{operation_id}")
def preparation_status(operation_id: UUID, request: Request):
    return request.app.state.provision.status(str(operation_id))


@app.delete("/v1/workspace-preparations/{operation_id}")
def stop_preparation(operation_id: UUID, request: Request):
    return request.app.state.provision.stop(str(operation_id))


@app.get("/v1/workspace-preparations/{operation_id}/output")
def preparation_output(operation_id: UUID, request: Request):
    return request.app.state.provision.output(str(operation_id))


@app.get("/v1/operations/{operation_id}")
def operation_status(operation_id: UUID, request: Request):
    host = request.app.state.host
    receipt = read_json(provision.receipt_path(host, str(operation_id)))
    if receipt is None:
        raise HTTPException(404, "工作区操作回执不存在。")
    return provision.receipt_status(receipt)


def _error_details(exc: ValueError | OSError, operation_id: str) -> dict:
    code = getattr(exc, "code", None)
    if isinstance(exc, OSError):
        code = storage_failure_code(exc)
    return {
        "code": code,
        "message": redact(str(exc))[:1000],
        "status_code": getattr(exc, "status_code", 409),
        "operation_id": operation_id,
        "timeout_seconds": getattr(exc, "timeout_seconds", None),
        "repository": getattr(exc, "repository", None),
    }


def _run_operation(host, value, path, digest):
    identifier = str(value.operation_id)
    try:
        activity = git_progress.current()
        if activity is not None:
            activity.checkpoint(force=True)
        if value.name in provision.OPERATIONS and provision.cancellation_path(host, identifier).exists():
            raise git_progress.GitProgressCancelled("Workspace preparation cancelled")
        return jsonable_encoder(dispatch(host, value.name, value.payload))
    except provision.PreparationInterrupted:
        raise
    except git_progress.GitProgressCancelled as exc:
        if activity:
            activity.announce("Workspace preparation stopped.")
        write_json(path, {"digest": digest, "cancelled": True})
        raise HTTPException(409, "工作区准备已取消。") from exc
    except HTTPException:
        raise
    except (ValueError, OSError) as exc:
        failure = _error_details(exc, identifier)
        if value.name in provision.OPERATIONS:
            write_json(path, {"digest": digest, "failure": failure})
            if activity:
                activity.announce(failure["code"] or "Workspace preparation failed.")
        logger.warning(
            "Workspace operation %s id=%s failed: %s", value.name, identifier, failure["code"] or type(exc).__name__
        )
        raise HTTPException(failure["status_code"], failure) from exc
    except Exception as exc:
        logger.exception("Workspace operation %s id=%s failed", value.name, identifier)
        failure = _error_details(
            GitWorktreeError("工作区执行节点处理失败。", status_code=500, code="WORKSPACE_PROVISION_FAILED"),
            identifier,
        )
        if value.name in provision.OPERATIONS:
            write_json(path, {"digest": digest, "failure": failure})
        raise HTTPException(500, failure) from exc


def _operation_digest(value: Operation) -> str:
    return hashlib.sha256(
        json.dumps([value.name, value.payload], ensure_ascii=True, sort_keys=True).encode()
    ).hexdigest()


def _execute(host, value: Operation):
    if value.node_id != host.node_id:
        raise HTTPException(409, "工作区节点不匹配。")
    identifier = str(value.operation_id)
    digest = _operation_digest(value)
    path = provision.receipt_path(host, identifier)
    try:
        with host.layout.operation_lock(identifier, timeout=settings.WORKSPACE_AGENT_TIMEOUT_SECONDS):
            receipt = read_json(path)
            if receipt is not None:
                if not hmac.compare_digest(receipt["digest"], digest):
                    raise HTTPException(409, "操作 UUID 已用于其他工作区请求。")
                if "result" in receipt:
                    return {"result": receipt["result"]}
                if "failure" in receipt:
                    failure = receipt["failure"]
                    raise HTTPException(failure["status_code"], failure)
                if receipt.get("cancelled"):
                    raise HTTPException(409, "工作区准备已取消。")
            else:
                write_json(path, {"digest": digest})
            result = _run_operation(host, value, path, digest)
            # Pure content reads can return tens of MiB. Keep their identity
            # fence but let Git serve the immutable objects again on replay.
            if value.name != "task.collaboration" or value.payload.get("action") != "read":
                write_json(path, {"digest": digest, "result": result})
            return {"result": result}
    except GitWorktreeError as exc:
        if value.name in provision.OPERATIONS and exc.code == "WORKSPACE_RESOURCE_BUSY":
            exc = GitWorktreeError(
                "等待同一工作区操作释放锁超时，结果待确认。",
                status_code=exc.status_code,
                code="WORKSPACE_OPERATION_UNCONFIRMED",
                timeout_seconds=exc.timeout_seconds,
            )
        raise HTTPException(exc.status_code, _error_details(exc, identifier)) from exc
    except git_progress.GitProgressCancelled as exc:
        # A queued operation was stopped while waiting on the receipt lock.
        raise HTTPException(409, "工作区准备已取消。") from exc
    except OSError as exc:
        failure = _error_details(exc, identifier)
        raise HTTPException(failure["status_code"], failure) from exc
