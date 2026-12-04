"""Agent guide registration and serialization."""

from .compiler import compile_spec
from .contracts import PlaybookError
from .models import PlaybookSpec


def register_spec(db, ws_id, document):
    compiled = compile_spec(document)
    spec = compiled["spec"]
    meta = spec["metadata"]
    existing = (
        db.query(PlaybookSpec).filter_by(workspace_id=ws_id, spec_key=meta["id"], version=meta["version"]).first()
    )
    if existing:
        if existing.spec_digest != compiled["spec_digest"]:
            raise PlaybookError("SPEC_VERSION_IMMUTABLE", status=409)
        return existing
    row = PlaybookSpec(
        workspace_id=ws_id,
        spec_key=meta["id"],
        version=meta["version"],
        spec_digest=compiled["spec_digest"],
        bundle_digest="not-required",
        spec_json=compiled,
        validation_state="SCHEMA_VALID",
    )
    db.add(row)
    db.flush()
    return row


def serialize_spec(row):
    spec = row.spec_json["spec"]
    return {
        "id": row.id,
        "spec_key": row.spec_key,
        "version": row.version,
        "title": spec["metadata"]["title"],
        "validation_state": row.validation_state,
        "workspace_id": row.workspace_id,
        "execution_mode": spec["execution"].get("mode", "PHYSICAL_VERIFICATION"),
        "inputs": spec.get("inputs", {}),
        "match": spec.get("match", {}),
        "environment": spec.get("environment", {}),
        "source_case_refs": spec["metadata"].get("sourceCaseRefs", []),
    }
