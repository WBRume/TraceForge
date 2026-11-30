"""Bounded transfer of node-owned binary resources."""

import tempfile
from collections.abc import Iterator
from typing import BinaryIO

import httpx
from fastapi import Request
from starlette.concurrency import run_in_threadpool

from app.domains.task.services.git_worktree_service import GitWorktreeError

from .client import agent_http

CHUNK_BYTES = 256 * 1024


def chunks(source: BinaryIO) -> Iterator[bytes]:
    return iter(lambda: source.read(CHUNK_BYTES), b"")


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


def fetch(profile: dict, route: str, limit: int) -> BinaryIO:
    target = tempfile.TemporaryFile()  # noqa: SIM115 - the caller streams and closes the file
    try:
        with agent_http(profile).stream("GET", route) as response:
            if response.is_error:
                response.read()
                _check(response)
            size = 0
            for chunk in response.iter_bytes(chunk_size=CHUNK_BYTES):
                size += len(chunk)
                if size > limit:
                    raise GitWorktreeError("节点文件超过传输大小限制。", status_code=413)
                target.write(chunk)
        target.seek(0)
        return target
    except BaseException as exc:
        target.close()
        if isinstance(exc, httpx.TransportError):
            raise GitWorktreeError("工作区文件传输中断，请重试。", status_code=503) from exc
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
