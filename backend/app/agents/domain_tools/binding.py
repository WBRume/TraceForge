"""Select the tool endpoint and preserve the invocation's workspace read boundary."""

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import websockets
from websockets.exceptions import WebSocketException

from app.agents import current_agent_attempt
from app.agents.errors import AgentConfigurationError, AgentError
from app.agents.tool_transports.mcp import dispatch, respond, serve_tools
from app.agents.tool_transports.protocol import RpcRequest
from app.config import settings
from app.core.offload import run_db, run_file_job
from app.workspace_host import client as workspace_host
from app.workspace_host import preview_client

from .runtime import DomainToolError
from .workspace import ReadWorkspace


@dataclass(frozen=True)
class ToolEndpoint:
    binding: dict
    directory: str | None = None


def is_loopback(url: str) -> bool:
    return urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}


@asynccontextmanager
async def local_tools(tools):
    async with AsyncExitStack() as stack:
        if view := getattr(tools, "repository_view", None):
            previous = tools.project_path
            tools.project_path = await stack.enter_async_context(preview_client.checkout(view, tools.run_id))
            stack.callback(setattr, tools, "project_path", previous)
        binding = await stack.enter_async_context(serve_tools(tools))
        yield ToolEndpoint(binding)


def opencode_tools(server_url: str, tools):
    if settings.WORKSPACE_HOST_MODE == "remote":
        return node_tools(tools)
    if not is_loopback(server_url):
        raise AgentConfigurationError("远程 OpenCode 的业务工具需要通过 workspace-agent 接入。")
    return local_tools(tools)


def _node_read(profile, run_id, arguments):
    request = ReadWorkspace.model_validate(arguments, strict=True)
    client = workspace_host.agent_http(profile)
    response = client.post(f"v1/domain-tool-runs/{run_id}/workspace", json=request.model_dump())
    if response.status_code == 422:
        raise DomainToolError(str(response.json()["detail"]))
    response.raise_for_status()
    return response.json()


async def _read_node_workspace(profile, run_id, arguments):
    return await run_file_job(_node_read, profile, run_id, arguments)


def _task_profile(task_id):
    from app.database import SessionLocal
    from app.domains.task.models.task import SddTask

    with SessionLocal() as db:
        return workspace_host.task_profile(db.get(SddTask, task_id))


def _node_scope(view, project_path, expected_profile, expected_task):
    profile = workspace_host.require_profile(view["profile"] if view else expected_profile)
    task_id = None if view else workspace_host.owner_for_path(project_path, "tasks")
    if expected_task and task_id and task_id != expected_task:
        raise AgentConfigurationError("工具读取目录与当前作业不匹配。")
    return profile, task_id


def _node_socket_url(run_id: str) -> str:
    parsed = urlsplit(settings.WORKSPACE_AGENT_URL.rstrip("/"))
    scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme)
    if not scheme or not parsed.hostname or "@" in parsed.netloc or parsed.query or parsed.fragment:
        raise AgentConfigurationError("请配置 workspace-agent 的 HTTP(S) 基址。")
    return urlunsplit((scheme, parsed.netloc, parsed.path + f"/v1/domain-tool-runs/{run_id}", "", ""))


async def _answer_calls(socket, tools) -> None:
    async for frame in socket:
        call = json.loads(frame)
        rpc = RpcRequest.model_validate(call["request"])
        reply = await respond(rpc, partial(dispatch, tools))
        await socket.send(json.dumps({"id": call["id"], "status": reply.status_code, "body": json.loads(reply.body)}))


@asynccontextmanager
async def node_tools(tools):
    attempt = current_agent_attempt()
    expected_task = attempt.task_id if attempt else None
    expected_profile = await run_db(_task_profile, expected_task) if expected_task else None
    profile, task_id = await run_file_job(
        _node_scope, tools.repository_view, tools.project_path, expected_profile, expected_task
    )
    run_id = str(UUID(tools.run_id))
    async with AsyncExitStack() as stack:
        try:
            socket = await stack.enter_async_context(
                websockets.connect(
                    _node_socket_url(run_id),
                    additional_headers={"Authorization": "Bearer " + settings.WORKSPACE_AGENT_TOKEN.get_secret_value()},
                    open_timeout=min(5, settings.WORKSPACE_AGENT_TIMEOUT_SECONDS),
                    max_size=4 * 1024**2,
                )
            )
            await socket.send(
                json.dumps({"node_id": profile["node_id"], "view": tools.repository_view, "task_id": task_id})
            )
            async with asyncio.timeout(settings.WORKSPACE_AGENT_TIMEOUT_SECONDS):
                ready = json.loads(await socket.recv())
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise AgentError("托管节点工具连接失败，请检查 workspace-agent 和工具基址。") from exc

        previous_reader = tools.workspace_reader
        if ready["node_reader"]:
            tools.workspace_reader = partial(_read_node_workspace, profile, run_id)
        replies = asyncio.create_task(_answer_calls(socket, tools))
        try:
            yield ToolEndpoint(ready["binding"], ready["directory"])
            if replies.done():
                await replies
                raise AgentError("托管节点工具连接已断开。")
        finally:
            tools.workspace_reader = previous_reader
            replies.cancel()
            await asyncio.gather(replies, return_exceptions=True)
