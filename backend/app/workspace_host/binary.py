"""Bounded transfer of node-owned binary resources."""

import os
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import anyio
import httpx
from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError

from .client import agent_http

CHUNK_BYTES = 256 * 1024


def transfer_directory(directory: Path | None = None) -> Path:
    root = directory if directory is not None else Path(settings.WORKSPACE_TRANSFER_TEMP_DIR)
    root.mkdir(mode=0o750, parents=True, exist_ok=True)
    return root


def temporary_file(directory: Path | None = None) -> BinaryIO:
    return tempfile.TemporaryFile(dir=transfer_directory(directory))


@dataclass(frozen=True)
class Download:
    body: Iterable[bytes]
    size: int | None = None


class DownloadResponse(StreamingResponse):
    def __init__(self, source, *, media_type: str = "application/octet-stream", headers: dict | None = None):
        self._resources = ExitStack()
        with self._resources:
            download = self._resources.enter_context(source)
            headers = dict(headers or {})
            if download.size is not None:
                headers["Content-Length"] = str(download.size)
            super().__init__(download.body, media_type=media_type, headers=headers)
            self._resources = self._resources.pop_all()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self._resources.close)


def chunks(source: BinaryIO) -> Iterator[bytes]:
    return iter(lambda: source.read(CHUNK_BYTES), b"")


@contextmanager
def download_file(source: BinaryIO):
    with source:
        yield Download(chunks(source), os.fstat(source.fileno()).st_size)


async def receive(request: Request, target: BinaryIO, limit: int) -> int:
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise GitWorktreeError("文件超过传输大小限制。", status_code=413)
        await run_in_threadpool(target.write, chunk)
    target.seek(0)
    return size


def send(profile: dict, route: str, source: BinaryIO) -> dict:
    try:
        response = agent_http(profile).put(
            route, content=chunks(source), headers={"Content-Type": "application/octet-stream"}
        )
        _check(response)
        return response.json()
    except httpx.TransportError as exc:
        raise GitWorktreeError("工作区文件传输中断，请重试。", status_code=503) from exc


@contextmanager
def download(profile: dict, route: str, limit: int):
    try:
        with agent_http(profile).stream("GET", route, headers={"Accept-Encoding": "identity"}) as response:
            if response.is_error:
                response.read()
                _check(response)
            length = None if response.headers.get("Content-Encoding") else response.headers.get("Content-Length")
            size = int(length) if length is not None else None
            if size is not None and not 0 <= size <= limit:
                raise GitWorktreeError("节点文件超过传输大小限制。", status_code=413)
            yield Download(_bounded_chunks(response, limit), size)
    except httpx.TransportError as exc:
        raise GitWorktreeError("工作区文件传输中断，请重试。", status_code=503) from exc


def _bounded_chunks(response: httpx.Response, limit: int) -> Iterator[bytes]:
    size = 0
    try:
        for chunk in response.iter_bytes(chunk_size=CHUNK_BYTES):
            size += len(chunk)
            if size > limit:
                raise GitWorktreeError("节点文件超过传输大小限制。", status_code=413)
            yield chunk
    except httpx.TransportError as exc:
        raise GitWorktreeError("工作区文件传输中断，请重试。", status_code=503) from exc


def fetch(profile: dict, route: str, limit: int) -> BinaryIO:
    target = temporary_file()
    try:
        with download(profile, route, limit) as transfer:
            for chunk in transfer.body:
                target.write(chunk)
        target.seek(0)
        return target
    except BaseException:
        target.close()
        raise


def _check(response: httpx.Response) -> None:
    if not response.is_error:
        return
    if response.status_code == 404:
        raise FileNotFoundError("工作区文件不存在。")
    try:
        detail = str(response.json().get("detail") or "工作区节点文件请求失败。")
    except (ValueError, AttributeError):
        detail = "工作区节点文件请求失败。"
    status = response.status_code if response.status_code != 401 else 503
    raise GitWorktreeError(detail, status_code=status)
