"""OpenCode 2.x server adapter using /api routes and native session events.

Subscribe before enqueuing a prompt. A step ending is not a turn ending;
durable idle messages settle execution even when its terminal event was missed.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

import httpx

from app.agents.activity_watchdog import AgentActivityWatchdog
from app.agents.adapters.opencode.execution import ExecutionMonitor, owned_stop_phase, withdraw_owned_prompt
from app.agents.adapters.opencode.workspace_permissions import same_directory, workspace_permissions
from app.agents.contract import (
    EXECUTION_KIND_REMOTE_SESSION,
    AgentBackend,
    AgentCapabilities,
    AgentEventSink,
    AgentInputImage,
    AgentRunRequest,
    AgentRunResult,
    AgentStopResult,
    TokenUsage,
    record_attempt_remote_stop,
)
from app.agents.errors import (
    AgentCancelledError,
    AgentError,
    AgentExecutionDetached,
    AgentInteractionClosedError,
    AgentInteractionDeliveryUncertain,
    AgentPromptRejectedError,
    AgentSteeringClosedError,
    AgentTimeoutError,
    SessionForkError,
)
from app.agents.events import AgentEvent
from app.agents.http_transport import agent_ssl_context
from app.agents.tools import AgentToolContext


class OpenCodeAdapter(AgentBackend):
    @asynccontextmanager
    async def bind_tools(self, request: AgentRunRequest, tools: AgentToolContext):
        from app.agents.tool_transports.mcp import serve_tools

        from .tool_binding import scoped_request

        if managed := getattr(tools, "managed_tools", None):
            async with scoped_request(
                self,
                request,
                managed["binding"],
                tool_names=[tool.name for tool in tools.definitions],
                scoped_directory=request.project_path,
            ) as scoped:
                yield scoped
            return
        async with serve_tools(tools) as binding:
            async with scoped_request(
                self, request, binding, tool_names=[tool.name for tool in tools.definitions]
            ) as scoped:
                yield scoped

    def get_runtime_control(self):
        from app.agents.runtime_control import runtime_control_for

        return runtime_control_for(self)

    name = "opencode"
    capabilities = AgentCapabilities(
        supports_resume=True,
        supports_streaming_text=True,
        supports_tool_events=True,
        supports_fork=True,
        supports_steering=True,
        supports_image_input=True,
        hitl_modes=["turn_based", "long_connection"],
        supports_usage=True,
        skill_layouts=["opencode"],
        preferred_mode="server",
        # 服务端执行：不创建本地受监管子进程，必须显式声明（doc 6.3）。
        execution_kind="REMOTE_SESSION",
    )

    def __init__(
        self,
        server_url: str = "http://127.0.0.1:4097",
        *,
        username: str = "opencode",
        password: str = "",
        runtime_credentials: bool = False,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self._auth = (username, password) if password else None
        self._client: httpx.AsyncClient | None = None
        self._runtime_credentials = runtime_credentials
        self._retired_clients: list[httpx.AsyncClient] = []
        self._running = False
        self._run_id: str | None = None
        self._session_id: str | None = None
        self._native_created = None
        self._interrupted = False
        self._message_ids: set[str] = set()
        self._user_message_id: str | None = None
        self._watchdog: AgentActivityWatchdog | None = None
        self._pending_asks: set[str] = set()
        self._execution_checkpoint: dict[str, Any] = {}
        self._persist_stop_admission: Callable[[dict], Awaitable[None]] | None = None
        self._observer_task: asyncio.Task | None = None
        self._stopped_input = False

    async def _ensure_client(self) -> httpx.AsyncClient:
        from app.core.feature_settings import feature_settings

        if self._runtime_credentials and self.server_url == feature_settings.OPENCODE_SERVER_URL.rstrip("/"):
            password = feature_settings.OPENCODE_SERVER_PASSWORD
            auth = (feature_settings.OPENCODE_SERVER_USERNAME, password) if password else None
            if auth != self._auth:
                self._auth = auth
                if self._client is not None:
                    # Existing event streams finish on their original connection.
                    self._retired_clients.append(self._client)
                    self._client = None
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                trust_env=False,
                verify=agent_ssl_context(),
                auth=self._auth,
            )
        return self._client

    def _session_url(self, session_id: str, path: str = "") -> str:
        return f"{self.server_url}/api/session/{session_id}{path}"

    @staticmethod
    def _is_json_response(response: httpx.Response) -> bool:
        content_type = str(response.headers.get("content-type") or "").lower()
        return response.status_code == 204 or "json" in content_type

    async def probe(self) -> str:
        client = await self._ensure_client()
        try:
            response = await client.get(self.server_url + "/api/info")
        except Exception as exc:
            raise AgentError(f"OpenCode server unreachable: {exc}") from exc
        if response.status_code in (401, 403):
            raise AgentError(
                f"OpenCode server at {self.server_url} rejected authentication "
                f"(HTTP {response.status_code}); check OPENCODE_SERVER_USERNAME/OPENCODE_SERVER_PASSWORD"
            )
        if response.status_code != 200 or not self._is_json_response(response):
            raise AgentError(f"OpenCode /api/info returned an unexpected response (HTTP {response.status_code})")
        try:
            version = str(response.json().get("version", ""))
        except Exception as exc:
            raise AgentError("OpenCode /api/info returned invalid JSON") from exc
        if not version.startswith("2."):
            raise AgentError(f"OpenCode 2.x is required (server reported version {version or 'unknown'})")
        return f"OpenCode server is reachable at {self.server_url} (HTTP {response.status_code})"

    async def _create_session(self, request: AgentRunRequest) -> str:
        client = await self._ensure_client()
        body: dict[str, Any] = {}
        if request.project_path:
            body["location"] = {"directory": request.project_path}
            body["permissions"] = workspace_permissions(
                request.project_path, request.provider_options.get("additional_workspace_directories", ())
            )
        if request.model:
            body["model"] = self._model_ref(request.model)
        response = await client.post(f"{self.server_url}/api/session", json=body)
        if response.status_code != 200:
            raise AgentError(f"OpenCode create session failed: HTTP {response.status_code} {response.text[:300]}")
        data = response.json().get("data")
        session_id = data.get("id") if isinstance(data, dict) else None
        if not session_id:
            raise AgentError("OpenCode create session returned no session id")
        self._native_created = (data.get("time") or {}).get("created")
        return session_id

    async def native_session(self, session_id: str) -> dict | None:
        client = await self._ensure_client()
        response = await client.get(self._session_url(quote(session_id, safe="")))
        if response.status_code == 404 and self._is_json_response(response):
            error = response.json()
            if isinstance(error, dict) and error.get("_tag") == "SessionNotFoundError":
                return None
        response.raise_for_status()
        session = response.json()["data"]
        if session.get("id") != session_id:
            raise AgentError("OpenCode returned a different session")
        location = session.get("location") or {}
        return {
            "directory": location.get("directory") or session.get("directory"),
            "created": (session.get("time") or {}).get("created"),
        }

    async def session_running(self, session_id: str) -> bool:
        client = await self._ensure_client()
        active = await client.get(f"{self.server_url}/api/session/active")
        inbox = await client.get(self._session_url(session_id, "/inbox"))
        active.raise_for_status()
        inbox.raise_for_status()
        return session_id in active.json()["data"] or bool(inbox.json()["data"])

    async def _ensure_workspace_permissions(
        self, session_id: str, project_path: str, additional_directories=()
    ) -> None:
        if not project_path:
            return
        rules = workspace_permissions(project_path, additional_directories)
        client = await self._ensure_client()
        response = await client.get(self._session_url(session_id))
        self._check_response(response, "session directory")
        session = response.json().get("data")
        if not isinstance(session, dict):
            raise AgentError("OpenCode session returned no directory binding")
        location = session.get("location") or {}
        directory = location.get("directory") if isinstance(location, dict) else None
        if not directory or not same_directory(directory, project_path):
            raise AgentError("OpenCode session directory does not match the task directory")
        self._native_created = (session.get("time") or {}).get("created")
        # Append the boundary after existing rules so earlier broad approvals
        # cannot reopen other tasks. Retain unrelated per-session restrictions.
        permissions = session.get("permissions") or []
        permissions = [rule for rule in permissions if rule not in rules] + rules
        if permissions == session.get("permissions"):
            return
        response = await client.patch(self._session_url(session_id), json={"permissions": permissions})
        self._check_response(response, "task directory permissions")

    async def _available_models(self, params: dict[str, str]) -> list[dict[str, Any]]:
        client = await self._ensure_client()
        # OpenCode 2.x integration.list awaits Plugin.awaitActivation for this
        # location. model.list is only a snapshot: even a nonempty built-in list
        # can precede configured providers, model filters and defaults. Cross the
        # read-only activation barrier before taking the catalogue snapshot.
        response = await client.get(f"{self.server_url}/api/integration", params=params)
        self._check_response(response, "initialize model integrations")
        response = await client.get(f"{self.server_url}/api/model", params=params)
        self._check_response(response, "list models")
        return [model for model in response.json()["data"] if model.get("enabled", True)]

    async def model_catalog(self, *, project_path: str = "", session_id: str | None = None) -> dict:
        from app.agents.model_selection import model_option

        client = await self._ensure_client()
        params = {"location[directory]": project_path} if project_path else {}
        models = await self._available_models(params)
        models.sort(key=lambda m: (m.get("time") or {}).get("released", 0), reverse=True)
        options = [
            model_option(f"{m['providerID']}/{m['id']}", f"{m.get('name') or m['id']} · {m['providerID']}")
            for m in models
            if m.get("enabled", True)
        ]
        default = None
        session_agent = None
        if session_id:
            response = await client.get(self._session_url(session_id))
            self._check_response(response, "session model")
            session = response.json().get("data", {})
            selected = session.get("model") or {}
            session_agent = session.get("agent")
            if selected.get("id") and selected.get("providerID"):
                default = f"{selected['providerID']}/{selected['id']}"
        if not default:
            response = await client.get(f"{self.server_url}/api/config", params=params)
            self._check_response(response, "model configuration")
            documents = response.json()
            agent = "build"
            for document in documents if isinstance(documents, list) else []:
                config = document.get("info") or {}
                agent = config.get("default_agent") or agent
                selected = config.get("model")
                if isinstance(selected, str) and selected:
                    default = selected
                elif isinstance(selected, dict) and selected.get("providerID"):
                    model_id = selected.get("id") or selected.get("model")
                    if model_id:
                        default = f"{selected['providerID']}/{model_id}"
            response = await client.get(f"{self.server_url}/api/agent", params=params)
            self._check_response(response, "default agent model")
            active_agent = next(
                (item for item in response.json()["data"] if item["id"] == (session_agent or agent)), {}
            )
            selected = active_agent.get("model") or {}
            if selected.get("id") and selected.get("providerID"):
                default = f"{selected['providerID']}/{selected['id']}"
            # OpenCode's catalogue defaults to the newest available model if
            # no valid deployment/agent default is configured.
            if default not in {item["value"] for item in options}:
                default = options[0]["value"] if options else None
        return {"options": options, "default_model": default}

    async def _send_prompt(self, session_id: str, request: AgentRunRequest) -> None:
        client = await self._ensure_client()
        if request.session_id and request.on_steering_delivered:
            from .execution import STEERING_PREFIX

            inbox = await client.get(self._session_url(session_id, "/inbox"))
            inbox.raise_for_status()
            await self._remove_pending_steers(
                session_id, {row["id"] for row in inbox.json()["data"] if row["id"].startswith(STEERING_PREFIX)}
            )
        prompt_text = request.prompt
        normalized_mode = str(request.permission_mode or "").strip().lower()
        if normalized_mode in {"read-only", "readonly"}:
            # 只读运行：不再切换到 plan agent——plan agent 的“调研→计划”行为
            # 会把结论写进计划消息而非直接输出，破坏「仅输出 JSON 总结」契约。
            # 改为注入只读约束前缀（与 dsh adapter 的做法一致）。
            prompt_text = (
                "[只读会话约束] 只能分析、读取和总结；禁止创建、修改、删除文件，"
                "禁止执行会改变项目或外部系统状态的命令。\n\n" + prompt_text
            )
        policy = request.provider_options.get("execution_policy")
        if (policy is not None and policy.get("enforcement") != "ADVISORY_GUARD") and request.provider_options.get(
            "dedicated_backend_host"
        ) is not True:
            raise AgentError("SOP_DEDICATED_BACKEND_HOST_REQUIRED")
        if request.model:
            response = await client.post(
                self._session_url(session_id, "/model"), json={"model": self._model_ref(request.model)}
            )
            self._check_response(response, "switch model")
        if normalized_mode == "plan":
            response = await client.post(self._session_url(session_id, "/agent"), json={"agent": "plan"})
            self._check_response(response, "switch agent")
        if policy is not None and policy.get("enforcement") != "ADVISORY_GUARD":
            from app.agents.tool_transports.protocol import MCP_VERSION

            # Runtime MCP credentials remain restricted to a dedicated host.
            location = {"location[directory]": request.project_path} if request.project_path else {}
            configured = await client.put(
                f"{self.server_url}/api/experimental/mcp/traceforge_playbook",
                params=location,
                json={
                    "config": {
                        "type": "remote",
                        "url": policy["mcp_config"]["url"],
                        "headers": policy["mcp_config"]["headers"],
                        "oauth": False,
                        "codemode": False,
                        "protocol": MCP_VERSION,
                    },
                },
            )
            self._check_response(configured, "configure MCP")
            listed = await client.get(f"{self.server_url}/api/mcp", params=location)
            self._check_response(listed, "MCP status")
            if not any(
                item.get("name") == "traceforge_playbook" and item.get("status", {}).get("status") == "connected"
                for item in listed.json().get("data", [])
            ):
                raise AgentError("SOP_MCP_NOT_CONNECTED")
            allowed = ["read_source", "propose_hypotheses", "propose_experiment"]
            if policy["tier"] == "WORKSPACE_WRITE":
                allowed.append("propose_patch")
            permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
            permissions.extend(
                {"action": f"traceforge_playbook_{tool}", "resource": "*", "effect": "allow"} for tool in allowed
            )
            configured = await client.patch(self._session_url(session_id), json={"permissions": permissions})
            self._check_response(configured, "session permissions")
        if request.provider_options.get("domain_mcp"):
            permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
            permissions.extend(
                {"action": f"traceforge_domain_{tool}", "resource": "*", "effect": "allow"}
                for tool in request.provider_options["domain_tool_names"]
            )
            configured = await client.patch(self._session_url(session_id), json={"permissions": permissions})
            self._check_response(configured, "domain permissions")
        body = self._prompt_payload(prompt_text, request.images)
        if self._user_message_id:
            body["id"] = self._user_message_id
        response = await client.post(self._session_url(session_id, "/prompt"), json=body)
        if response.status_code in {400, 413, 415, 422}:
            raise AgentPromptRejectedError(f"OpenCode 拒绝了消息输入（HTTP {response.status_code}）")
        response.raise_for_status()
        self._check_response(response, "prompt")
        data = response.json().get("data", {})
        if not isinstance(data, dict) or not data.get("id"):
            raise AgentError("OpenCode prompt returned no inbox message id")
        if self._user_message_id and self._user_message_id != str(data["id"]):
            raise AgentExecutionDetached("OpenCode returned a different input ID; submission must be reconciled")
        self._user_message_id = str(data["id"])
        self._message_ids.add(self._user_message_id)

    async def _remove_pending_steers(self, session_id: str, provider_ids: set[str]) -> None:
        client = await self._ensure_client()
        for provider_id in provider_ids:
            await self._cancel_inbox_input(client, session_id, provider_id)

    async def _cancel_inbox_input(self, client: httpx.AsyncClient, session_id: str, provider_id: str) -> None:
        response = await client.delete(
            self._session_url(session_id, "/inbox/" + quote(provider_id, safe="")), timeout=5
        )
        response.raise_for_status()

    @staticmethod
    def _prompt_payload(text: str, images: tuple[AgentInputImage, ...]) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text}
        if images:
            body["files"] = [
                {"name": image.filename, "uri": f"data:{image.media_type};base64,{image.base64_data()}"}
                for image in images
            ]
        return body

    async def steer(self, message_id: str, content: str, *, images: tuple[AgentInputImage, ...] = ()) -> None:
        monitor = self._execution_monitor
        if not self._running or not monitor or self._interrupted:
            raise AgentSteeringClosedError("OpenCode is outside the active prompt")
        await monitor.steer(message_id, content, images=images)

    def accepts_steering(self) -> bool:
        monitor = self._execution_monitor
        return bool(self._running and not self._interrupted and monitor and monitor.steering_open)

    @staticmethod
    def _model_ref(model: str) -> dict[str, str]:
        provider, separator, name = model.partition("/")
        return {"providerID": provider if separator else "opencode", "id": name if separator else model}

    @classmethod
    def _check_response(cls, response: httpx.Response, operation: str) -> None:
        if response.status_code == 204 or (response.status_code == 200 and cls._is_json_response(response)):
            return
        if response.status_code >= 500 or response.status_code in {408, 429}:
            response.raise_for_status()
        raise AgentError(f"OpenCode {operation} failed: HTTP {response.status_code} {response.text[:300]}")

    async def _fetch_final_message(self, session_id: str) -> dict[str, Any]:
        messages = await self.list_messages(session_id)
        # Do not return an earlier turn when the current prompt produced no answer.
        if self._user_message_id:
            from .execution import turn_messages

            messages = turn_messages(messages, self._user_message_id)
        assistants = [
            item
            for item in messages
            if item.get("type") == "assistant" and item.get("agent") not in {"title", "summary"}
        ]
        if not assistants:
            return {}
        last = assistants[-1]
        content = [part for item in assistants for part in item.get("content", []) if isinstance(part, dict)]
        return {
            **last,
            "text": "\n".join(
                str(part.get("text", "")) for part in last.get("content", []) if part.get("type") == "text"
            ),
            "content": content,
        }

    async def revert_message(self, session_id: str, message_id: str, part_id: str | None = None) -> bool:
        if part_id:
            raise AgentError("OpenCode v2 revert requires a whole-message boundary")
        client = await self._ensure_client()
        response = await client.post(
            self._session_url(session_id, "/revert/stage"), json={"messageID": message_id, "files": False}
        )
        self._check_response(response, "stage revert")
        response = await client.post(self._session_url(session_id, "/revert/commit"))
        self._check_response(response, "commit revert")
        return True

    async def list_messages(self, session_id: str) -> list[dict[str, Any]]:
        client = await self._ensure_client()
        messages: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": 200, "order": "asc"}
        cursors: set[str] = set()
        while True:
            response = await client.get(self._session_url(session_id, "/message"), params=params)
            self._check_response(response, "list messages")
            data = response.json()
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("data"), list)
                or not isinstance(data.get("cursor"), dict)
            ):
                raise AgentError("OpenCode v2 message listing returned an invalid page")
            messages.extend(item for item in data["data"] if isinstance(item, dict))
            cursor = data["cursor"].get("next")
            if not cursor:
                return messages
            if cursor in cursors:
                raise AgentError("OpenCode message pagination repeated a cursor")
            cursors.add(cursor)
            params = {"limit": 200, "cursor": cursor}

    async def wait_until_idle(self, session_id: str, timeout_seconds: float = 30.0) -> None:
        client = await self._ensure_client()
        deadline = time.monotonic() + max(0.1, timeout_seconds)
        while time.monotonic() < deadline:
            response = await client.get(f"{self.server_url}/api/session/active")
            self._check_response(response, "active sessions")
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
                raise AgentError("OpenCode active sessions response is invalid")
            if session_id not in payload["data"]:
                return
            await asyncio.sleep(0.1)
        raise AgentError("OpenCode session did not become idle before undo")

    def _to_token_usage(self, tokens: dict[str, Any] | None) -> TokenUsage | None:
        if not isinstance(tokens, dict):
            return None
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        input_tokens = tokens.get("input")
        output_tokens = tokens.get("output")
        reasoning = tokens.get("reasoning")
        cache_read = cache.get("read")
        cache_write = cache.get("write")
        if input_tokens is None and output_tokens is None:
            return None
        known = [v for v in (input_tokens, output_tokens, reasoning, cache_read, cache_write) if v is not None]
        return TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_write,
            total_tokens=sum(known) if known else None,
            raw=tokens,
        )

    @staticmethod
    def _normalize_finish_reason(finish: str | None) -> str | None:
        if not finish:
            return None
        return {
            "stop": "completed",
            "length": "max-tokens",
            "max_tokens": "max-tokens",
            "max-tokens": "max-tokens",
            "cancelled": "aborted",
            "aborted": "aborted",
            "error": "error",
        }.get(finish, finish)

    @staticmethod
    def _text(value: Any) -> str:
        return str(value or "").strip()

    async def _emit_final_tool_results(self, content, on_event: AgentEventSink) -> None:
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool":
                continue
            state = block.get("state") if isinstance(block.get("state"), dict) else {}
            status = self._text(state.get("status"))
            if status not in ("completed", "error"):
                continue
            output = self._tool_state_output_text(state)
            if status == "error" and state.get("error") is not None:
                error_text = state.get("error")
                if isinstance(error_text, dict):
                    error_text = error_text.get("message") or error_text.get("name") or str(error_text)
                output = f"{output}\n{self._text(error_text)}".strip()
            await on_event(
                AgentEvent(
                    type="tool_result",
                    payload={
                        "tool_use_id": self._text(block.get("id")),
                        "output": output,
                        "is_error": status == "error",
                    },
                    provider="opencode",
                    raw=block,
                )
            )

    async def _emit_missing_final_events(
        self,
        final: dict[str, Any],
        seen_types: set[str],
        on_event: AgentEventSink,
    ) -> None:
        """SSE 流缺失/断连时，从最终 assistant message 补齐 thinking/tool/usage。

        OpenCode 的最终 message 包含 reasoning 文本、tool state（input/content/
        structured/result/error）与 tokens；这些足够重建统一事件，避免 UI 拿到
        只有最终文本、没有中间过程的情况。
        """
        content = final.get("content") or []
        if not isinstance(content, list):
            return

        if "thinking" not in seen_types:
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "reasoning":
                    continue
                text = self._text(block.get("text"))
                if text:
                    await on_event(
                        AgentEvent(
                            type="thinking",
                            payload={"text": text},
                            provider="opencode",
                            raw=block,
                        )
                    )

        if "tool_use" not in seen_types:
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool":
                    continue
                state = block.get("state") if isinstance(block.get("state"), dict) else {}
                await on_event(
                    AgentEvent(
                        type="tool_use",
                        payload={
                            "tool_use_id": self._text(block.get("id")),
                            "tool_name": self._text(block.get("name") or block.get("tool")) or "unknown",
                            "tool_input": state.get("input", {}),
                        },
                        provider="opencode",
                        raw=block,
                    )
                )

        if "tool_result" not in seen_types:
            await self._emit_final_tool_results(content, on_event)

        if "usage" not in seen_types:
            usage = self._to_token_usage(final.get("tokens"))
            if usage is not None:
                payload = {k: v for k, v in usage.__dict__.items() if k != "raw"}
                await on_event(
                    AgentEvent(
                        type="usage",
                        payload=payload,
                        provider="opencode",
                        raw=final.get("tokens") or {},
                    )
                )

    @staticmethod
    def _tool_state_output_text(state: dict[str, Any]) -> str:
        """从 OpenCode tool state 中提取可读输出。"""
        parts: list[str] = []
        structured = state.get("structured")
        if isinstance(structured, dict):
            entries = structured.get("entries")
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        path = OpenCodeAdapter._text(entry.get("path"))
                        if path:
                            parts.append(path)
            else:
                try:
                    parts.append(json.dumps(structured, ensure_ascii=False, default=str)[:4000])
                except Exception:
                    parts.append(str(structured))
        content = state.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict):
                    text = item.get("text")
                    if text:
                        parts.append(OpenCodeAdapter._text(text))
        result = state.get("result")
        if result is not None:
            try:
                parts.append(json.dumps(result, ensure_ascii=False, default=str)[:4000])
            except Exception:
                parts.append(str(result))
        joined = "\n".join(p for p in parts if p)
        if joined:
            return joined
        try:
            return json.dumps(state, ensure_ascii=False, default=str)[:4000]
        except Exception:
            return str(state)

    async def _consume_sse(
        self,
        session_id: str,
        request: AgentRunRequest,
        on_event: AgentEventSink,
    ) -> tuple[dict[str, Any], set[str]]:
        monitor = getattr(self, "_execution_monitor", None)
        if monitor is None:
            monitor = ExecutionMonitor(self, session_id, request, on_event)
            self._execution_monitor = monitor
        self._observer_task = asyncio.current_task()
        try:
            if not self._stopped_input:
                return await monitor.run()
        except asyncio.CancelledError:
            if not self._stopped_input:
                raise
        finally:
            self._observer_task = None
        record_attempt_remote_stop(AgentStopResult(EXECUTION_KIND_REMOTE_SESSION, True))
        raise AgentCancelledError("OpenCode input was stopped")

    async def _emit_run_result(self, consumed, seen_types, session_id, request, started_at, _tracked_event):
        finish_reason = consumed.get("finish_reason")
        success = bool(consumed.get("success"))
        rejection = consumed.get("input_rejection")
        if rejection is None:
            final = await self._fetch_final_message(session_id)
            await self._emit_missing_final_events(final, seen_types, _tracked_event)
        else:
            final = {"text": rejection}
        if not finish_reason:
            finish_reason = self._normalize_finish_reason(final.get("finish")) or ("completed" if success else "error")
        if self._interrupted:
            finish_reason = "interrupted"

        await _tracked_event(
            AgentEvent(
                type="result",
                payload={
                    "success": success,
                    "result": final.get("text", ""),
                    "finish_reason": finish_reason,
                    "session_id": session_id,
                    "usage": (self._to_token_usage(final.get("tokens")) or {}).__dict__
                    if self._to_token_usage(final.get("tokens"))
                    else {},
                    "cost_usd": final.get("cost"),
                },
                provider="opencode",
            )
        )

        return AgentRunResult(
            run_id=request.run_id,
            session_id=session_id,
            success=success,
            finish_reason=finish_reason,
            result_text=final.get("text", ""),
            usage=self._to_token_usage(final.get("tokens")),
            cost_usd=final.get("cost"),
            duration_ms=int((time.monotonic() - started_at) * 1000),
            return_code=None,
            raw_trace=json.dumps(consumed, ensure_ascii=False, default=str),
            metadata={
                "provider_message_ids": sorted(self._message_ids) if rejection is None else [],
                "provider_user_message_id": self._user_message_id if rejection is None else None,
                "provider_assistant_message_id": final.get("id"),
            },
        )

    def _reset_run_state(self, request: AgentRunRequest) -> None:
        self._running = True
        self._run_id = request.run_id
        self._interrupted = False
        self._message_ids = set()
        self._user_message_id = None
        self._pending_asks.clear()
        self._stopped_input = False
        self._execution_checkpoint = dict(request.execution_checkpoint)
        self._execution_monitor = None
        self._persist_stop_admission = None

    async def run(self, request: AgentRunRequest, on_event: AgentEventSink) -> AgentRunResult:
        await self._ensure_client()
        self._reset_run_state(request)

        started_at = time.monotonic()
        watchdog = AgentActivityWatchdog(
            startup_timeout_seconds=request.startup_timeout_seconds,
            idle_timeout_seconds=request.idle_timeout_seconds,
            hard_timeout_seconds=(
                float(request.execution_checkpoint["deadline"]) - time.time()
                if request.execution_checkpoint
                else request.timeout_seconds
            ),
        )
        self._watchdog = watchdog

        async def _tracked_event(event: AgentEvent) -> None:
            watchdog.mark(event.type)
            if event.type == "ask_user" and event.payload.get("ask_user_id"):
                self._pending_asks.add(str(event.payload["ask_user_id"]))
                watchdog.pause_idle()
            await on_event(event)

        session_id = request.session_id or ""
        self._native_created = None
        try:
            if request.session_id:
                session_id = request.session_id
                await self._ensure_workspace_permissions(
                    session_id,
                    request.project_path,
                    request.provider_options.get("additional_workspace_directories", ()),
                )
            else:
                session_id = await self._create_session(request)
            self._session_id = session_id
            monitor = self._execution_monitor = ExecutionMonitor(self, session_id, request, _tracked_event)

            await _tracked_event(
                AgentEvent(
                    type="session_started",
                    payload={
                        "provider_session_id": session_id,
                        "provider": "opencode",
                        "model": request.model,
                        "directory": request.project_path,
                    },
                    provider="opencode",
                )
            )

            consumed, seen_types = None, set()
            if request.execution_checkpoint.get("phase") in {"submitting", "submitted", "rejected"}:
                # An execution may have finished while this backend was down,
                # even if its original deadline has now passed.
                async with asyncio.timeout(30):
                    consumed = await monitor.reconcile()
                seen_types = monitor.seen_types
            try:
                if consumed is None:
                    consumed, seen_types = await watchdog.wait(self._consume_sse(session_id, request, _tracked_event))
            except AgentTimeoutError:
                monitor = self._execution_monitor
                if monitor and monitor.checkpoint["phase"] in {"submitting", "submitted"}:
                    async with asyncio.timeout(30):
                        consumed = await monitor.reconcile()
                    seen_types = monitor.seen_types
                if consumed is None:
                    # A replaced owner must never interrupt its successor.
                    if request.on_execution_checkpoint and self._execution_checkpoint:
                        stopping = {
                            **self._execution_checkpoint,
                            "phase": "stopping",
                            "phase_before_stop": self._execution_checkpoint["phase"],
                        }
                        # Persist the stop intent atomically with the ownership
                        # check. A successor can no longer attach in the gap
                        # between this check and the remote interrupt request.
                        await request.on_execution_checkpoint(stopping)
                        self._execution_checkpoint.update(stopping)
                    stop = await self.interrupt(session_id=session_id)
                    record_attempt_remote_stop(stop)
                    raise

            return await self._emit_run_result(consumed, seen_types, session_id, request, started_at, _tracked_event)

        except Exception as exc:
            if isinstance(exc, AgentExecutionDetached) and not request.on_execution_checkpoint:
                raise AgentError(str(exc)) from exc
            if (
                self._execution_checkpoint
                and request.on_execution_checkpoint
                and not isinstance(exc, (AgentCancelledError, AgentExecutionDetached, AgentTimeoutError))
            ):
                raise AgentExecutionDetached(f"OpenCode observation detached: {exc}") from exc
            if isinstance(exc, AgentError):
                raise
            raise AgentError(f"OpenCode run failed: {exc}") from exc
        finally:
            self._running = False
            self._run_id = None
            self._watchdog = None
            self._pending_asks.clear()

    async def _abort_session(
        self,
        sid: str,
        *,
        connect: bool = False,
        checkpoint: dict | None = None,
        persist_admission: Callable[[dict], Awaitable[None]] | None = None,
    ) -> AgentStopResult:
        """Stop an owned input, interrupting the worker only when required."""
        try:
            target = dict(self._execution_checkpoint if checkpoint is None else checkpoint)
            phase = owned_stop_phase(sid, target) if target else None
            if phase in {"prepared", "rejected"}:
                return self._release_stopped_input()
            if self._client is None and not connect:
                return AgentStopResult(
                    execution_kind=EXECUTION_KIND_REMOTE_SESSION,
                    stop_acknowledged=False,
                    failure_code="REMOTE_STOP_UNCONFIRMED",
                    error_message="OpenCode client is closed; abort not sent",
                )

            from app.domains.ai.services.jobs.agent_dispatch import verify_bound_stop

            async with asyncio.timeout(8):
                await verify_bound_stop(self, sid)
            client = await self._ensure_client() if connect else self._client
            if target and await withdraw_owned_prompt(
                self, client, sid, target, phase, persist_admission or self._persist_stop_admission
            ):
                return self._release_stopped_input()
            response = await client.post(self._session_url(sid, "/interrupt"), params={"resume": "false"})
        except Exception as exc:
            return AgentStopResult(
                execution_kind=EXECUTION_KIND_REMOTE_SESSION,
                stop_acknowledged=False,
                failure_code=getattr(exc, "failure_code", None) or "OPENCODE_ABORT_NETWORK_ERROR",
                error_message=str(exc) or type(exc).__name__,
            )
        if response.status_code == 200 and self._is_json_response(response):
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("interrupted"), bool):
                try:
                    await self.wait_until_idle(sid)
                except (AgentError, httpx.HTTPError, ValueError) as exc:
                    return AgentStopResult(
                        execution_kind=EXECUTION_KIND_REMOTE_SESSION,
                        stop_acknowledged=False,
                        failure_code="REMOTE_STOP_UNCONFIRMED",
                        error_message=str(exc),
                    )
                return AgentStopResult(execution_kind=EXECUTION_KIND_REMOTE_SESSION, stop_acknowledged=True)
        return AgentStopResult(
            execution_kind=EXECUTION_KIND_REMOTE_SESSION,
            stop_acknowledged=False,
            failure_code="OPENCODE_ABORT_REJECTED",
            error_message=f"OpenCode abort returned HTTP {response.status_code}",
        )

    def _release_stopped_input(self) -> AgentStopResult:
        self._stopped_input = True
        if self._observer_task and not self._observer_task.done():
            self._observer_task.cancel()
        return AgentStopResult(EXECUTION_KIND_REMOTE_SESSION, True)

    async def interrupt(self, run_id: str | None = None, *, session_id: str | None = None) -> AgentStopResult:
        sid = session_id or self._session_id
        if not sid:
            return AgentStopResult(
                execution_kind=EXECUTION_KIND_REMOTE_SESSION,
                stop_acknowledged=False,
                failure_code="REMOTE_STOP_UNCONFIRMED",
                error_message="no active OpenCode session to abort",
            )
        self._interrupted = True
        return await self._abort_session(sid)

    async def cancel(self, run_id: str | None = None) -> AgentStopResult:
        sid = self._session_id
        self._interrupted = True
        self._running = False
        if not sid:
            return AgentStopResult(
                execution_kind=EXECUTION_KIND_REMOTE_SESSION,
                stop_acknowledged=False,
                failure_code="REMOTE_STOP_UNCONFIRMED",
                error_message="no active OpenCode session to abort",
            )
        return await self._abort_session(sid)

    async def cancel_persisted_session(
        self,
        session_id: str,
        *,
        checkpoint: dict | None = None,
        persist_admission: Callable[[dict], Awaitable[None]] | None = None,
    ) -> AgentStopResult:
        """Reaper durable stop：目标必须是显式传入的持久化 session id。

        禁止回退到 ``self._session_id``（reaper 每次新建 adapter，内存
        session 必然为空；P1-3 修复）。
        """
        sid = str(session_id or "").strip()
        self._running = False
        if not sid:
            return AgentStopResult(
                execution_kind=EXECUTION_KIND_REMOTE_SESSION,
                stop_acknowledged=False,
                failure_code="REMOTE_STOP_LOCATOR_MISSING",
                error_message="persisted OpenCode session id is required",
            )
        # Reapers create a fresh adapter without running/probing a session first.
        # Durable cleanup must establish its own authenticated transport.
        return await self._abort_session(sid, connect=True, checkpoint=checkpoint, persist_admission=persist_admission)

    def is_running(self, run_id: str | None = None) -> bool:
        return self._running

    async def close(self) -> None:
        self._running = False
        self._run_id = None
        self._session_id = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        for client in self._retired_clients:
            await client.aclose()
        self._retired_clients.clear()

    async def respond_to_ask_user(self, ask_user_id: str, response: str) -> None:
        try:
            await self._respond_to_ask_user(ask_user_id, response)
        except httpx.HTTPError as exc:
            raise AgentError(
                "OpenCode reply could not be confirmed. Refresh the conversation before retrying."
            ) from exc

    async def _respond_to_ask_user(self, ask_user_id: str, response: str) -> None:
        sid = self._session_id
        if not sid or not ask_user_id:
            raise AgentError("OpenCode HITL reply requires active session and ask_user_id")
        client = await self._ensure_client()
        if ask_user_id.startswith(("per", "permission")):
            reply = "reject" if response.strip().lower() in {"reject", "n", "no", "false"} else "once"
            url = self._session_url(sid, f"/permission/{ask_user_id}/reply")
            body = {"decision": reply}
        elif ask_user_id.startswith("frm_"):
            detail = await client.get(self._session_url(sid, f"/form/{ask_user_id}"))
            if detail.status_code == 404 or (
                detail.status_code == 200
                and (
                    detail.json().get("data") is None
                    or (detail.json()["data"].get("state") or {}).get("status", "pending") != "pending"
                )
            ):
                await self._reject_closed_interaction(ask_user_id)
            self._check_response(detail, "get form")
            fields = detail.json().get("data", {}).get("fields", [])
            try:
                answer = json.loads(response)
            except ValueError:
                answer = None
            if not isinstance(answer, dict):
                if len(fields) != 1 or fields[0].get("type") != "string":
                    raise AgentError("OpenCode form requires a JSON object keyed by its field names")
                answer = {fields[0]["key"]: response}
            url = self._session_url(sid, f"/form/{ask_user_id}/reply")
            body = {"answer": answer}
        else:
            raise AgentError("OpenCode v2 requires a permission or form request id")
        try:
            result = await client.post(url, json=body, timeout=30.0)
        except httpx.RequestError as exc:
            raise AgentInteractionDeliveryUncertain("OpenCode reply delivery could not be confirmed.") from exc
        if result.status_code in {404, 409}:
            await self._reject_closed_interaction(ask_user_id)
        if result.status_code == 408 or result.status_code >= 500:
            raise AgentInteractionDeliveryUncertain("OpenCode reply delivery could not be confirmed.")
        self._check_response(result, "HITL reply")
        self._complete_ask(ask_user_id)

    async def get_interaction_resolution(self, ask_user_id: str) -> dict | None:
        """Recover a terminal form state without inventing an answer on cache expiry."""
        client = await self._ensure_client()
        kind = "form" if ask_user_id.startswith("frm_") else "permission"
        response = await client.get(
            self._session_url(
                self._session_id or self._execution_checkpoint.get("session_id", ""), f"/{kind}/{ask_user_id}"
            )
        )
        if response.status_code == 404:
            return {"ask_user_id": ask_user_id, "status": "closed", "answer": None}
        response.raise_for_status()
        detail = response.json().get("data")
        if detail is None:
            return {"ask_user_id": ask_user_id, "status": "closed", "answer": None}
        state = detail.get("state") or {}
        if kind == "permission" or state.get("status", "pending") == "pending":
            return None
        return {"ask_user_id": ask_user_id, "status": state["status"], "answer": state.get("answer")}

    async def ask_user_is_pending(self, ask_user_id: str) -> bool | None:
        sid = self._session_id
        if not sid or not ask_user_id:
            return None
        kind = "form" if ask_user_id.startswith("frm_") else "permission"
        try:
            client = await self._ensure_client()
            response = await client.get(self._session_url(sid, f"/{kind}"), timeout=5.0)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError, AgentError):
            return None
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return None
        return any(isinstance(row, dict) and row.get("id") == ask_user_id for row in rows)

    async def _reject_closed_interaction(self, ask_user_id: str) -> None:
        resolution = await self.get_interaction_resolution(ask_user_id)
        monitor = getattr(self, "_execution_monitor", None)
        if resolution and monitor:
            await monitor.emit(
                AgentEvent(type="ask_user_resolved", payload=resolution, provider="opencode"), f"resolved:{ask_user_id}"
            )
        raise AgentInteractionClosedError(
            "This question has already been answered or closed. Refresh the conversation."
        )

    def _complete_ask(self, ask_user_id: str) -> None:
        if ask_user_id not in self._pending_asks:
            return
        self._pending_asks.discard(ask_user_id)
        if not self._pending_asks and self._watchdog is not None:
            self._watchdog.resume_idle()

    # ── 会话 fork（baseline → 评审线程）────────────────────────
    async def _fork_create(self, client: httpx.AsyncClient, session_id: str) -> str:
        response = await client.post(self._session_url(session_id, "/fork"), json={})
        try:
            self._check_response(response, "fork")
        except AgentError as exc:
            raise SessionForkError(str(exc)) from exc
        new_id = response.json().get("data", {}).get("id")
        if not new_id:
            raise SessionForkError("OpenCode fork returned no session id")
        return str(new_id)

    async def _fork_move(self, client: httpx.AsyncClient, session_id: str, target_dir: str) -> None:
        response = await client.post(self._session_url(session_id, "/move"), json={"directory": target_dir})
        try:
            self._check_response(response, "move")
        except AgentError as exc:
            raise SessionForkError(str(exc)) from exc

    async def delete_session(self, session_id: str) -> bool:
        client = await self._ensure_client()
        response = await client.delete(self._session_url(session_id))
        self._check_response(response, "delete session")
        return True

    async def fork_session(
        self,
        session_id: str,
        *,
        source_dir: str,
        target_dir: str,
    ) -> str:
        """fork baseline 会话：复制完整历史（含工具调用）为独立新会话并挪到线程目录。

        原会话在服务端保持只读；每个评审线程 fork 出自己的会话 id，
        互不串上下文，且无需重读需求文档。
        """
        client = await self._ensure_client()
        new_id = await self._fork_create(client, session_id)
        try:
            # baseline 已直接在任务目录执行时，fork 出的新会话目录与源一致，
            # 无需再 move；仅当源/目标目录不同才迁移。
            if (source_dir or "").replace("\\", "/").rstrip("/") != (target_dir or "").replace("\\", "/").rstrip("/"):
                await self._fork_move(client, new_id, target_dir)
            await self._ensure_workspace_permissions(new_id, target_dir)
        except (AgentError, httpx.HTTPError) as exc:
            # 目录迁移或权限配置失败时清理 fork 产物，避免遗留孤儿会话。
            await self.delete_session(new_id)
            raise SessionForkError(str(exc)) from exc
        return new_id
