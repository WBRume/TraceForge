"""Standalone ASGI service. No TraceForge API workers or database sessions."""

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
    yield


app = FastAPI(
    title="TraceForge workspace-agent",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(authorize)],
)


@app.get("/v1/health")
def health(request: Request):
    return request.app.state.host.health()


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
