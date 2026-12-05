"""Relay a job's private MCP endpoint to the worker that owns its tools."""

import asyncio
import hmac
import logging
import secrets
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.concurrency import run_in_threadpool

from app.agents.domain_tools.runtime import DomainToolError
from app.agents.domain_tools.workspace import ReadWorkspace, read_workspace
from app.agents.tool_transports.mcp import handle_request
from app.agents.tool_transports.protocol import RpcRequest
from app.config import settings
from app.core.background_tasks import retain_background_task
from app.domains.task.services.git_worktree_service import GitWorktreeError

from . import preview
from .host import RepositorySpec

router = APIRouter(prefix="/v1/domain-tool-runs")
tool_api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
logger = logging.getLogger(__name__)


class RepositoryView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: dict
    workspace_path: str
    repositories: list[RepositorySpec]
    pins: dict[str, str]


class RelayStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    view: RepositoryView | None = None
    task_id: str | None = None


class RelayReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    status: Literal[200, 400, 500]
    body: dict


def tool_url(run_id: str) -> str:
    url = settings.WORKSPACE_AGENT_TOOL_URL.rstrip("/")
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or "@" in parts.netloc
        or parts.query
        or parts.fragment
    ):
        raise GitWorktreeError("请配置 OpenCode 可访问的 WORKSPACE_AGENT_TOOL_URL。", status_code=503)
    return f"{url}/domain-tools/{run_id}"


class ToolRelay:
    def __init__(self, socket: WebSocket, reader_root: str | None):
        self.socket = socket
        self.reader_root = reader_root
        self.token = secrets.token_urlsafe(32)
        self.pending: dict[str, asyncio.Future[RelayReply | None]] = {}
        self.closed = False

    async def call(self, message: RpcRequest) -> JSONResponse:
        if self.closed:
            raise HTTPException(410, "Tool invocation ended")
        if len(self.pending) >= 16:
            raise HTTPException(429, "Too many tool calls in progress")
        call_id = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[call_id] = future
        try:
            async with asyncio.timeout(settings.WORKSPACE_AGENT_TIMEOUT_SECONDS):
                await self.socket.send_json({"id": call_id, "request": message.model_dump(mode="json")})
                reply = await future
        except TimeoutError as exc:
            raise HTTPException(504, "Tool worker did not reply") from exc
        except (OSError, RuntimeError, WebSocketDisconnect) as exc:
            raise HTTPException(410, "Tool invocation ended") from exc
        finally:
            self.pending.pop(call_id, None)
        if reply is None:
            raise HTTPException(410, "Tool invocation ended")
        return JSONResponse(reply.body, status_code=reply.status, headers={"Cache-Control": "private, no-store"})

    def accept_reply(self, reply: RelayReply) -> None:
        future = self.pending.get(reply.id)
        if future is not None and not future.done():
            future.set_result(reply)

    def close(self) -> None:
        self.closed = True
        for future in self.pending.values():
            if not future.done():
                future.set_result(None)


def _prepare(host, run_id: str, start: RelayStart) -> tuple[str, str | None]:
    identity = host.identity()
    view = start.view
    if start.node_id != identity["node_id"] or (view and view.profile != identity):
        raise GitWorktreeError("工具作业与工作区执行节点不匹配。", status_code=409)
    task_root = host.layout.task(start.task_id).as_posix() if start.task_id else None
    workspace = preview.prepare(
        host,
        view.workspace_path if view else None,
        run_id,
        view.repositories if view else [],
        view.pins if view else {},
        relay=True,
    )["path"]
    return workspace, workspace if view else task_root


async def _release(host, run_id: str, preparation: asyncio.Task) -> None:
    try:
        await preparation
    except Exception:
        pass
    try:
        await run_in_threadpool(preview.release, host, run_id)
    except (OSError, ValueError):
        logger.exception("Domain tool directory release deferred for %s", run_id)


@router.websocket("/{run_id}")
async def connect(socket: WebSocket, run_id: UUID):
    await socket.accept()
    run_key = str(run_id)
    host = socket.app.state.host
    relays = socket.app.state.domain_tool_relays
    try:
        async with asyncio.timeout(5):
            start = RelayStart.model_validate_json(await socket.receive_text())
        url = tool_url(run_key)
        with host.layout.lock(preview.RELAY_LOCK, run_key, timeout=0):
            preparation = asyncio.create_task(run_in_threadpool(_prepare, host, run_key, start))
            try:
                directory, reader_root = await asyncio.shield(preparation)
                relay = relays[run_key] = ToolRelay(socket, reader_root)
                await socket.send_json(
                    {
                        "directory": directory,
                        "node_reader": reader_root is not None,
                        "binding": {"type": "http", "url": url, "headers": {"Authorization": "Bearer " + relay.token}},
                    }
                )
                while True:
                    relay.accept_reply(RelayReply.model_validate_json(await socket.receive_text()))
            finally:
                if relay := relays.pop(run_key, None):
                    relay.close()
                cleanup = retain_background_task(asyncio.create_task(_release(host, run_key, preparation)))
                await asyncio.shield(cleanup)
    except WebSocketDisconnect:
        pass
    except GitWorktreeError as exc:
        logger.warning("Domain tool relay setup failed for %s: %s", run_key, exc)
        await socket.close(1011, "Workspace tool lease unavailable")
    except (ValidationError, TimeoutError):
        await socket.close(1008, "Invalid tool relay parameters")


@tool_api.post("/{run_id}")
async def invoke(run_id: UUID, request: Request):
    relay = request.app.state.domain_tool_relays.get(str(run_id))
    auth = request.headers.get("authorization", "").encode()
    if relay is None or relay.closed or not hmac.compare_digest(auth, ("Bearer " + relay.token).encode()):
        raise HTTPException(401, "Invalid invocation credential")
    return await handle_request(request, relay.call)


@router.post("/{run_id}/workspace")
def read_run_workspace(run_id: UUID, data: ReadWorkspace, request: Request):
    relay = request.app.state.domain_tool_relays.get(str(run_id))
    if relay is None or relay.closed or not relay.reader_root:
        raise HTTPException(410, "Tool invocation ended")
    try:
        with request.app.state.host.layout.lock("preview", str(run_id)):
            if relay.closed:
                raise HTTPException(410, "Tool invocation ended")
            return read_workspace(relay.reader_root, data.model_dump())
    except DomainToolError as exc:
        raise HTTPException(422, str(exc)) from exc
