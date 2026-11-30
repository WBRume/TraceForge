"""Bind business tools through the provider-independent Agent contract."""

from contextlib import asynccontextmanager
from contextvars import ContextVar
from inspect import isawaitable

from .runtime import DomainToolRun

active_domain_run: ContextVar[DomainToolRun | None] = ContextVar("active_domain_run", default=None)


@asynccontextmanager
async def bound_request(backend, request):
    run = active_domain_run.get()
    if run is None:
        yield request
        return
    async with backend.bind_tools(request, run) as scoped:
        yield scoped


async def invoke_domain(run, operation, *, project_path):
    run_token = active_domain_run.set(run)
    run.project_path = project_path
    try:
        await run.emit("started", run.tool.description)
        try:
            result = await operation()
            return result, await _managed_result(run) if run.managed_tools else run.require_result()
        except Exception:
            await run.emit("failed", "本次业务产物未能完成")
            raise
    finally:
        run.close()
        active_domain_run.reset(run_token)


async def _managed_result(run):
    from app.core.offload import run_file_job
    from app.workspace_host import client as workspace_host

    run.ensure_active()
    tools = run.managed_tools
    payload = await run_file_job(
        workspace_host.call, "workspace.preview_result", profile=tools["profile"], preview_id=tools["preview_id"]
    )
    value = run.tool.input_model.model_validate(payload, strict=True)
    if run.tool.validate:
        outcome = run.tool.validate(value)
        if isawaitable(outcome):
            await outcome
    run.ensure_active()
    await run.emit("accepted", "业务产物已通过校验，等待保存")
    return value
