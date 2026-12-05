import asyncio

import pytest

from app.domains.workspace_asset.services.requirements.preview import hosted
from app.workspace_host import preview_client

PREPARED = {"workspace_preview": {"profile": {}}, "backend_name": "opencode"}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, TimeoutError, asyncio.CancelledError])
async def test_hosted_checkout_releases_on_every_exit(monkeypatch, failure):
    operations = []

    async def call(_fn, operation, **kwargs):
        operations.append((operation, kwargs["preview_id"]))
        return {"path": "/node/preview", "binding": {}}

    monkeypatch.setattr(preview_client, "run_git_job", call)

    async def run():
        async with hosted.checkout(PREPARED, "job", "attempt", split=False) as (path, _):
            assert path == "/node/preview"
            if failure:
                raise failure()

    if failure:
        with pytest.raises(failure):
            await run()
    else:
        await run()
    assert [operation for operation, _ in operations] == ["workspace.preview_prepare", "workspace.preview_release"]
    assert operations[0][1] == operations[1][1]


@pytest.mark.asyncio
async def test_cancellation_during_prepare_waits_for_release_in_order(monkeypatch):
    started, prepared = asyncio.Event(), asyncio.Event()
    operations = []

    async def call(_fn, operation, **kwargs):
        operations.append(operation)
        if operation == "workspace.preview_prepare":
            started.set()
            await prepared.wait()
            return {"path": "/node/preview", "binding": {}}
        return None

    monkeypatch.setattr(preview_client, "run_git_job", call)

    async def run():
        async with hosted.checkout(PREPARED, "job", "attempt", split=False):
            pytest.fail("cancelled preparation entered the checkout")

    attempt = asyncio.create_task(run())
    await started.wait()
    attempt.cancel()
    await asyncio.sleep(0)
    assert operations == ["workspace.preview_prepare"]
    prepared.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(attempt, 3)
    assert operations == ["workspace.preview_prepare", "workspace.preview_release"]
