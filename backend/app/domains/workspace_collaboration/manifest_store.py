"""Store immutable inventories once; snapshot headers retain each historical event."""

import hashlib
import json

import zstandard
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import CollaborationManifest, CollaborationSnapshot


def store_repositories(db: Session, task_id: str, repositories: list[dict]) -> str:
    raw = encode_repositories(repositories)
    digest = hashlib.sha256(raw).hexdigest()
    return _store_inventory(db, task_id, digest, lambda: zstandard.ZstdCompressor(level=3).compress(raw))


def encode_repositories(repositories: list[dict]) -> bytes:
    return json.dumps(repositories, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def pack_repositories(repositories: list[dict]) -> tuple[str, bytes]:
    raw = encode_repositories(repositories)
    return hashlib.sha256(raw).hexdigest(), zstandard.ZstdCompressor(level=3).compress(raw)


def store_packed(db: Session, task_id: str, digest: str, packed: bytes) -> str:
    _verified_bytes(digest, packed)
    return _store_inventory(db, task_id, digest, lambda: packed)


def _store_inventory(db: Session, task_id: str, digest: str, pack) -> str:
    # Collaboration mutations already hold the task row lock. Insert the content
    # before its referencing snapshot, in the same caller-owned transaction.
    table = CollaborationManifest.__table__
    existing = db.execute(
        select(table.c.content_digest).where(table.c.task_id == task_id, table.c.content_digest == digest)
    ).first()
    if existing is None:
        db.execute(
            table.insert().values(
                task_id=task_id,
                content_digest=digest,
                repositories_zstd=pack(),
            )
        )
    return digest


def _read_repositories(db: Session, snapshot: CollaborationSnapshot) -> list[dict]:
    row = db.get(CollaborationManifest, (snapshot.task_id, snapshot.content_digest))
    if row is None:
        raise ValueError("Collaboration snapshot inventory is missing")
    return json.loads(_verified_bytes(snapshot.content_digest, row.repositories_zstd))


def _verified_bytes(digest: str, packed: bytes) -> bytes:
    raw = zstandard.ZstdDecompressor().decompress(packed)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Collaboration snapshot inventory digest differs")
    return raw


def read_manifest(db: Session, snapshot: CollaborationSnapshot) -> dict:
    return {
        **{key: value for key, value in snapshot.manifest_json.items() if key != "checkout_delivery"},
        "repositories": _read_repositories(db, snapshot),
    }
