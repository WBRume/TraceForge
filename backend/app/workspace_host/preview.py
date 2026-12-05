"""Isolated workspaces and domain-tool endpoints for node-owned attempts."""

import hmac
import logging
import secrets
import shutil
import time
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.agents.domain_tools import DomainTool, DomainToolError, DomainToolRun
from app.agents.domain_tools.contracts import DiagnosisSubmission, RequirementSubmission
from app.agents.tool_transports.mcp import dispatch, handle_request
from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError

from . import candidates, repo_generations
from .layout import inside, read_json, segment, write_json

tool_api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
logger = logging.getLogger(__name__)


def _record(host, preview_id: str) -> tuple[Path, Path]:
    key = segment(preview_id)
    state = inside(host.layout.root / "state", host.layout.root / "state" / "previews")
    state.mkdir(exist_ok=True)
    directory = host.layout.scoped("previews", host.layout.root / "previews" / key)
    return inside(state, state / f"{key}.json"), directory


def _binding(preview_id: str, token: str) -> dict:
    url = settings.WORKSPACE_AGENT_TOOL_URL.rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise GitWorktreeError("请配置 OpenCode 可访问的 WORKSPACE_AGENT_TOOL_URL。", status_code=503)
    return {"type": "http", "url": f"{url}/preview-tools/{preview_id}", "headers": {"Authorization": "Bearer " + token}}


def prepare(
    host, workspace_path: str, preview_id: str, specs, pins, *, remote_tools: bool, split: bool, tool_kind: str
) -> dict:
    record, directory = _record(host, preview_id)
    with host.layout.lock("preview", preview_id):
        if record.with_suffix(".released").exists():
            raise GitWorktreeError("预览作业已释放。", status_code=410)
        current = read_json(record)
        token = (current or {}).get("token") or secrets.token_urlsafe(32)
        binding = _binding(preview_id, token) if remote_tools else None
        if current and current.get("ready"):
            if current.get("tool_kind", "requirements") != tool_kind:
                raise GitWorktreeError("预览作业工具类型与已有租约不匹配。", status_code=409)
            return {"path": directory.as_posix(), "binding": binding}
        if current:
            _discard(host, record, directory, current)
        workspace = host.workspace(workspace_path)
        with host._prepare_group(workspace, specs, checkout=False, pins=pins) as entries:
            payload = {
                "token": token,
                "expires": time.time() + 24 * 3600,
                "entries": entries,
                "tool_kind": tool_kind,
                "split": split,
                "ready": False,
            }
            if host.pool:
                for entry in entries:
                    repo_generations.note_binding(host.layout, Path(entry["base"]))
                payload["boot_id"] = repo_generations.boot_id()
            write_json(record, payload)
            try:
                directory.mkdir(exist_ok=True)
                for entry in entries:
                    base = Path(entry["base"])
                    checkout = inside(directory, directory / entry["relative"], equal=True)
                    with host.layout.repository_lock(base) if host.pool else nullcontext():
                        candidates.register(host, base, checkout, entry["sha"])
                    candidates.populate(host, base, checkout, entry["sha"], repo_locked=not host.pool)
                write_json(record, {**payload, "ready": True})
            except BaseException:
                _discard(host, record, directory, payload, repo_locked=not host.pool)
                raise
        return {"path": directory.as_posix(), "binding": binding}


def _discard(host, record: Path, directory: Path, state: dict, *, repo_locked: bool = False) -> None:
    for entry in state["entries"]:
        base = host.layout.scoped(host.storage.repository_namespace, entry["base"])
        candidates.remove(
            host, base, inside(directory, directory / entry["relative"], equal=True), repo_locked=repo_locked
        )
    if directory.is_dir():
        shutil.rmtree(directory)
    record.with_suffix(".result").unlink(missing_ok=True)
    record.unlink(missing_ok=True)


def release(host, preview_id: str, *, expired_only: bool = False) -> None:
    record, directory = _record(host, preview_id)
    with host.layout.lock("preview", preview_id):
        state = read_json(record)
        if expired_only and state and host.pool and state.get("ready"):
            # An issued path belongs to a native Agent run until explicit
            # release. A previous node boot cannot have live processes here.
            boot = repo_generations.boot_id()
            if not boot or state.get("boot_id") in (None, boot):
                return
        if not expired_only:
            # A release can arrive before the server starts a timed-out prepare request.
            grace = max(900, 2 * settings.WORKSPACE_AGENT_TIMEOUT_SECONDS)
            write_json(record.with_suffix(".released"), {"expires": time.time() + grace})
        if state and (not expired_only or state["expires"] <= time.time()):
            write_json(record, {**state, "ready": False, "token": None, "expires": 0})
            _discard(host, record, directory, state)


def result(host, preview_id: str) -> dict:
    record, _ = _record(host, preview_id)
    value = read_json(record.with_suffix(".result"))
    if value is None:
        raise GitWorktreeError("预览作业未收到有效的工具产物。", status_code=422)
    return value


def collect(host) -> None:
    root = host.layout.root / "state" / "previews"
    for record in root.glob("*.json"):
        state = read_json(record)
        if state and state["expires"] <= time.time():
            try:
                release(host, record.stem, expired_only=True)
            except (OSError, ValueError):
                logger.exception("Preview checkout release deferred for %s", record.stem)
    now = time.time()
    for marker in root.glob("*.released"):
        try:
            with host.layout.lock("preview", marker.stem, timeout=0):
                if (released := read_json(marker)) and released["expires"] <= now:
                    marker.unlink(missing_ok=True)
        except GitWorktreeError:
            continue


def _validate_split(value):
    if len(value.items) < 2:
        raise DomainToolError("需求拆分至少需要两个独立条目")


class PreviewTools(DomainToolRun):
    def __init__(self, host, preview_id: str, directory: Path, path: Path, state: dict):
        def revoked():
            current = read_json(path.with_suffix(".json"), {})
            return (
                not current.get("ready") or current.get("token") != state["token"] or current["expires"] <= time.time()
            )

        if state.get("tool_kind") == "diagnosis":
            tool = DomainTool("submit_diagnosis", "正在总结问题案例", DiagnosisSubmission)
        else:
            tool = DomainTool(
                "submit_requirements",
                "正在生成需求草案",
                RequirementSubmission,
                _validate_split if state["split"] else None,
            )
        super().__init__(tool, should_cancel=revoked)
        self.project_path = str(directory)
        self.receipt_path = path
        self.host = host
        self.preview_id = preview_id

    def _save(self, value: dict) -> bool:
        with self.host.layout.lock("preview", self.preview_id):
            self.ensure_active()
            existing = read_json(self.receipt_path)
            if existing is None:
                write_json(self.receipt_path, value)
                return True
            return existing == value

    async def _invoke_submission(self, arguments, call_id, digest):
        reply = await super()._invoke_submission(arguments, call_id, digest)
        if not reply.is_error and not await run_in_threadpool(self._save, self.value.model_dump(mode="json")):
            return self.failure_reply("DOMAIN_RESULT_ALREADY_ACCEPTED", "conflict", "stop", call_id)
        return reply


@tool_api.post("/{preview_id}")
async def preview_tool(preview_id: str, request: Request):
    host = request.app.state.host
    try:
        path, directory = _record(host, preview_id)
    except GitWorktreeError as exc:
        raise HTTPException(404) from exc
    state = read_json(path)
    received = request.headers.get("authorization", "")
    if not state or not state["ready"] or not hmac.compare_digest(received, "Bearer " + state["token"]):
        raise HTTPException(401, "Invalid preview credential")
    if time.time() >= state["expires"]:
        raise HTTPException(410, "The preview attempt has expired")
    tool = PreviewTools(host, preview_id, directory, path.with_suffix(".result"), state)
    return await handle_request(request, lambda message: dispatch(tool, message))
