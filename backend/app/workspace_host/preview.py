"""Isolated, pinned repository views for requirement preview attempts."""

import hmac
import secrets
import shutil
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.agents.domain_tools import DomainTool, DomainToolError, DomainToolRun
from app.agents.domain_tools.contracts import RequirementSubmission
from app.agents.tool_transports.mcp import dispatch, handle_request
from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError

from . import candidates
from .layout import inside, read_json, segment, write_json

tool_api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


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


def prepare(host, workspace_path: str, preview_id: str, specs, pins, *, remote_tools: bool, split: bool) -> dict:
    record, directory = _record(host, preview_id)
    with host.layout.lock("preview", preview_id):
        current = read_json(record)
        token = current["token"] if current else secrets.token_urlsafe(32)
        binding = _binding(preview_id, token) if remote_tools else None
        if current and current.get("ready"):
            return {"path": directory.as_posix(), "binding": binding}
        if current:
            _discard(host, record, directory, current)
        workspace = host.workspace(workspace_path)
        with host._prepare_group(workspace, specs, checkout=False, pins=pins) as entries:
            payload = {
                "token": token,
                "expires": time.time() + 24 * 3600,
                "entries": entries,
                "split": split,
                "ready": False,
            }
            write_json(record, payload)
            try:
                directory.mkdir(exist_ok=True)
                for entry in entries:
                    base = Path(entry["base"])
                    checkout = inside(directory, directory / entry["relative"], equal=True)
                    candidates.register(host, base, checkout, entry["sha"])
                    candidates.populate(host, base, checkout, entry["sha"])
                write_json(record, {**payload, "ready": True})
            except BaseException:
                _discard(host, record, directory, payload)
                raise
        return {"path": directory.as_posix(), "binding": binding}


def _discard(host, record: Path, directory: Path, state: dict) -> None:
    for entry in state["entries"]:
        base = host.layout.scoped(host.storage.repository_namespace, entry["base"])
        candidates.remove(host, base, inside(directory, directory / entry["relative"], equal=True))
    if directory.is_dir():
        shutil.rmtree(directory)
    record.unlink(missing_ok=True)
    record.with_suffix(".result").unlink(missing_ok=True)


def release(host, preview_id: str) -> None:
    record, directory = _record(host, preview_id)
    with host.layout.lock("preview", preview_id):
        state = read_json(record)
        if state:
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
            release(host, record.stem)


def _validate_split(value):
    if len(value.items) < 2:
        raise DomainToolError("需求拆分至少需要两个独立条目")


class PreviewTools(DomainToolRun):
    def __init__(self, host, preview_id: str, directory: Path, path: Path, state: dict):
        super().__init__(
            DomainTool(
                "submit_requirements",
                "正在生成需求草案",
                RequirementSubmission,
                _validate_split if state["split"] else None,
            ),
            should_cancel=lambda: not path.with_suffix(".json").exists() or time.time() >= state["expires"],
        )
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
