"""Validate inside the model's tool loop; never interpret assistant prose as data."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.agents.tools import AgentToolDefinition, AgentToolResult
from app.protocols.tools import SUBMISSION_REPLY, WORKSPACE_REPLY, FieldIssue, SubmissionAccepted, ToolFailure

T = TypeVar("T", bound=BaseModel)


class DomainToolError(ValueError):
    """A correctable business validation error, safe to return to the agent."""


class DomainRunUnavailable(DomainToolError):
    """This invocation has ended; changing tool arguments cannot recover it."""


class Milestone(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    call_id: str
    sequence: int
    tool: str
    stage: Literal["started", "validating", "repairing", "accepted", "persisted", "failed"]
    message: str
    timestamp: float
    issues: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class DomainToolLookup(Generic[T]):
    response_model: type[BaseModel]
    read: Callable[[T], BaseModel | None]


@dataclass(frozen=True)
class DomainTool(Generic[T]):
    name: str
    description: str
    input_model: type[T]
    validate: Callable[[T], Awaitable[None] | None] | None = None
    lookup: DomainToolLookup[T] | None = None

    def definition(self) -> AgentToolDefinition:
        if self.lookup:
            description = " 可先读取上下文；提交修改成功后结束本回合。"
            schema = TypeAdapter(SubmissionAccepted | ToolFailure | self.lookup.response_model).json_schema()
        else:
            description = " 成功后本次提交结束；校验失败时依据工具错误修正并再次调用。"
            schema = SUBMISSION_REPLY.json_schema()
        return AgentToolDefinition(
            self.name,
            self.description + description,
            self.input_model.model_json_schema(),
            schema,
        )


def tool_reply(value: BaseModel) -> AgentToolResult:
    return AgentToolResult(data=value.model_dump(mode="json"), is_error=isinstance(value, ToolFailure))


class DomainToolRun(Generic[T]):
    """One terminal submission. Scope IDs and credentials are platform-owned.

    Acceptance is distinct from persistence: callers commit only after the
    provider has stopped and the existing attempt/version fences still hold.
    Repeated identical submissions return the same receipt without side effects.
    """

    def __init__(self, tool: DomainTool[T], *, on_milestone=None, should_cancel=None):
        self.tool = tool
        self.run_id = uuid.uuid4().hex
        self.on_milestone = on_milestone
        self.should_cancel = should_cancel
        self.value: T | None = None
        self.failure: Exception | None = None
        self.events: list[Milestone] = []
        self._digest: str | None = None
        self._receipt: AgentToolResult | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self.project_path: str = ""
        self.repository_view: dict | None = None
        self.keep_session = False
        self.workspace_reader: Callable[[dict], Awaitable[dict]] | None = None
        self._calls: dict[str, tuple[str, AgentToolResult]] = {}

    def failure_reply(self, code, category, action, call_id, *, issues=None, message=None):
        return tool_reply(
            ToolFailure(
                code=code,
                category=category,
                action=action,
                message=(message or code)[:2000],
                run_id=self.run_id,
                call_id=call_id,
                issues=issues or [],
                diagnostic_id=uuid.uuid4().hex if category == "internal" else None,
            )
        )

    @property
    def definitions(self) -> tuple[AgentToolDefinition, ...]:
        from .workspace import READ_TOOL

        return READ_TOOL, self.tool.definition()

    async def emit(self, stage, message, *, call_id="", issues=None):
        event = Milestone(
            run_id=self.run_id,
            call_id=call_id,
            sequence=len(self.events) + 1,
            tool=self.tool.name,
            stage=stage,
            message=message,
            timestamp=time.time(),
            issues=issues or [],
        )
        self.events.append(event)
        if self.on_milestone:
            result = self.on_milestone(event)
            if inspect.isawaitable(result):
                await result

    def ensure_active(self):
        if self._closed or (self.should_cancel and self.should_cancel()):
            raise DomainRunUnavailable("DOMAIN_RUN_REVOKED")
        if self.failure:
            raise DomainRunUnavailable("DOMAIN_RUN_FAILED")

    async def invoke(self, name: str, arguments: dict, call_id: str) -> AgentToolResult:
        async with self._lock:
            try:
                self.ensure_active()
                digest = self.call_digest(name, arguments)
                prior = self._calls.get(call_id)
                if prior:
                    if prior[0] != digest:
                        return self.failure_reply("CALL_ID_CONFLICT", "conflict", "stop", call_id)
                    return prior[1]
                if len(self._calls) >= 100:
                    self.failure = DomainRunUnavailable("DOMAIN_TOOL_CALL_LIMIT")
                    raise self.failure
                if name == "read_workspace":
                    from .workspace import read_workspace

                    output = (
                        await self.workspace_reader(arguments)
                        if self.workspace_reader
                        else await asyncio.to_thread(read_workspace, self.project_path, arguments)
                    )
                    self.ensure_active()
                    reply = self.workspace_reply(output)
                    self._calls[call_id] = digest, reply
                    return reply
                if name != self.tool.name:
                    raise DomainToolError("UNKNOWN_DOMAIN_TOOL")
                reply = await self._invoke_submission(arguments, call_id, digest)
                self._calls[call_id] = digest, reply
                return reply
            except DomainRunUnavailable as exc:
                return self.failure_reply(str(exc), "revoked", "stop", call_id)
            except (ValidationError, DomainToolError) as exc:
                reply = await self.rejection(name, exc, call_id)
                self._calls[call_id] = digest, reply
                return reply
            except Exception as exc:
                # Operational/programming failures must fail the turn, never be
                # downgraded to a valid artifact or an endless model repair loop.
                self.failure = exc
                await self.emit("failed", "业务工具执行失败", call_id=call_id)
                return self.failure_reply("DOMAIN_EXECUTION_FAILED", "internal", "report_defect", call_id)

    async def _invoke_submission(self, arguments: dict, call_id: str, digest: str) -> AgentToolResult:
        if self._receipt:
            if digest == self._digest:
                return self._receipt
            return self.failure_reply("DOMAIN_RESULT_ALREADY_ACCEPTED", "conflict", "stop", call_id)
        if not self.tool.lookup or arguments.get("action") != "read":
            await self.emit("validating", "正在校验业务产物", call_id=call_id)
        value = self.tool.input_model.model_validate(arguments, strict=True)
        if self.tool.lookup:
            context = self.tool.lookup.read(value)
            if context is not None:
                self.ensure_active()
                return tool_reply(context)
        if self.tool.validate:
            checked = self.tool.validate(value)
            if inspect.isawaitable(checked):
                await checked
        self.ensure_active()
        self.value = value
        self._digest = digest
        self._receipt = tool_reply(SubmissionAccepted(run_id=self.run_id, call_id=call_id, receipt_id=uuid.uuid4().hex))
        await self.emit("accepted", "业务产物已通过校验，等待保存", call_id=call_id)
        return self._receipt

    @staticmethod
    def call_digest(name, arguments):
        return hashlib.sha256(json.dumps([name, arguments], sort_keys=True, allow_nan=False).encode()).hexdigest()

    @staticmethod
    def workspace_reply(output):
        try:
            return tool_reply(WORKSPACE_REPLY.validate_python(output))
        except ValidationError as exc:
            raise RuntimeError("Invalid workspace tool output") from exc

    async def rejection(self, name, exc, call_id):
        if isinstance(exc, ValidationError):
            fields = [
                FieldIssue(path=list(error["loc"]), code=error["type"], message=error["msg"])
                for error in exc.errors(include_input=False)[:100]
            ]
            issues = [f"{'.'.join(map(str, issue.path))}: {issue.message}" for issue in fields]
            code, category, action = "VALIDATION_FAILED", "input", "correct_arguments"
        else:
            fields = []
            issues = [str(exc)[:2000]]
            code, category, action = "BUSINESS_CONDITION", "condition", "read_context"
            if name == "read_workspace":
                code = str(exc)
            else:
                code, action = "ARTIFACT_REJECTED", "correct_arguments"
        if name != "read_workspace":
            await self.emit("repairing", "产物校验未通过，正在修正", call_id=call_id, issues=issues)
        return self.failure_reply(code, category, action, call_id, issues=fields, message="; ".join(issues))

    def require_result(self) -> T:
        if self.failure:
            raise self.failure
        self.ensure_active()
        if self.value is None:
            raise DomainToolError(f"DOMAIN_RESULT_MISSING: call {self.tool.name} before finishing")
        return self.value

    def close(self):
        self._closed = True
