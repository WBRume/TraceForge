from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.feature_settings import feature_settings
from app.domains.case_center.models.case import SddCase
from app.domains.search import cli, router, worker
from app.domains.search.models import (
    SearchBackfillRun,
    SearchEmbeddingJob,
    SearchEmbeddingProfile,
    SearchIndexTarget,
    SearchOutbox,
)

from .test_search_contracts import _seed_task
from .test_search_contracts import db_session as db_session


@pytest.fixture
def publish_search_settings(monkeypatch):
    monkeypatch.setattr(feature_settings, "_overrides", feature_settings._overrides)
    return feature_settings.replace


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "backend,key,configured",
    [("postgresql_lexical", "retained-key", False), ("postgresql", "", False), ("postgresql", "vector-key", True)],
)
async def test_capabilities_separate_embedding_config_from_readiness(
    monkeypatch, publish_search_settings, backend, key, configured
):
    publish_search_settings({"SEARCH_ENABLED": True, "SEARCH_BACKEND": backend, "SEARCH_EMBEDDING_API_KEY": key})
    target = {"verified": True, "schema_version": 3, "semantic_indexing_state": "unavailable"}
    monkeypatch.setattr(router, "run_db_txn", AsyncMock(return_value=(target, None)))

    result = await router.capabilities(None, None)

    assert result["embedding_configured"] is configured
    assert result["hybrid_available"] is False


@pytest.mark.asyncio
async def test_explicit_es_without_a_target_keeps_outbox_pending(db_session, monkeypatch, publish_search_settings):
    db = db_session
    _seed_task(db)
    publish_search_settings({"SEARCH_BACKEND": "elasticsearch"})

    async def transaction(fn):
        result = fn(db)
        db.commit()
        return result

    monkeypatch.setattr(worker, "run_db_txn", transaction)
    job = await transaction(lambda db: worker.claim(db, SearchOutbox))
    await worker.process_body(None, job)
    event = db.get(SearchOutbox, job["id"])
    assert event.status == "pending"
    assert event.last_error_code == "SEARCH_NO_TARGET"


@pytest.mark.asyncio
async def test_worker_verification_activation_and_capabilities_share_partition_identity(
    db_session, monkeypatch, publish_search_settings
):
    db = db_session
    task = _seed_task(db)
    case = SddCase(
        id="case-1", workspace_id=task.workspace_id, creator_id=task.creator_id, title="连接池案例", status="APPROVED"
    )
    profile = SearchEmbeddingProfile(
        id="p", endpoint="https://example.invalid", model_id="test", dimension=3, fingerprint="space", status="tested"
    )
    db.add_all([case, profile])
    db.commit()
    publish_search_settings({"SEARCH_BACKEND": "elasticsearch", "SEARCH_ENABLED": True})

    async def transaction(fn):
        value = fn(db)
        db.commit()
        return value

    for module in (cli, worker, router):
        monkeypatch.setattr(module, "run_db_txn", transaction)

    indices, documents = set(), {}

    async def exists(*, index):
        return index in indices

    async def create(*, index, body):
        indices.add(index)

    async def bulk(*, operations):
        for action, doc in zip(operations[::2], operations[1::2], strict=True):
            documents[(action["index"]["_index"], doc["entity_key"])] = {
                k: v for k, v in doc.items() if k not in {"title", "content_text", "symbols"}
            }
        return {"items": [{"index": {"status": 201}} for _ in operations[::2]]}

    async def mget(*, docs, **kwargs):
        return {"docs": [{"found": True, "_source": documents[(d["_index"], d["_id"])]} for d in docs]}

    es = SimpleNamespace(
        indices=SimpleNamespace(
            exists=AsyncMock(side_effect=exists),
            create=AsyncMock(side_effect=create),
            get_alias=AsyncMock(return_value={"old-index": {}}),
            update_aliases=AsyncMock(),
        ),
        bulk=AsyncMock(side_effect=bulk),
        mget=AsyncMock(side_effect=mget),
    )
    name = "traceforge-search-lifecycle"
    result = await cli.create_index(es, name, profile.id)
    target = db.get(SearchIndexTarget, result["target_id"])
    assert target.schema_version == 3
    assert indices == {f"{name}-history", f"{name}-knowledge"}
    while job := await transaction(lambda db: worker.claim(db, SearchOutbox)):
        await worker.process_body(es, job)
    assert {j.entity_key for j in db.query(SearchEmbeddingJob)} == {"case:case-1", f"task:{task.id}"}
    assert (f"{name}-history", f"task:{task.id}") in documents
    assert (f"{name}-knowledge", "case:case-1") in documents

    # Verification waits for vectors in both partitions.
    db.add(SearchBackfillRun(target_id=target.target_id, status="done"))
    db.commit()
    assert not (await cli.verify(es, name))["verified"]
    documents[(f"{name}-knowledge", "case:case-1")].update(semantic_ready=True, embedding_profile_id=profile.id)
    documents[(f"{name}-history", f"task:{task.id}")].update(semantic_ready=True, embedding_profile_id=profile.id)
    db.query(SearchEmbeddingJob).update({"status": "done"})
    db.commit()
    indices.remove(f"{name}-history")
    assert not (await cli.verify(es, name))["verified"]
    indices.add(f"{name}-history")
    assert (await cli.verify(es, name))["verified"]
    await cli.activate(es, name)
    actions = es.indices.update_aliases.call_args.kwargs["actions"]
    assert {a["add"]["index"] for a in actions if "add" in a} == indices
    assert actions[0]["remove"]["index"] == "old-index"
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(search_es=es)))
    capabilities = await router.capabilities(request, SimpleNamespace(id=task.creator_id))
    assert capabilities["ready"] and capabilities["hybrid_available"]
    assert capabilities["embedding_configured"]
    assert capabilities["semantic_types"] == ["task", "message", "case", "playbook"]
