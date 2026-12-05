"""Derived identities for immutable Git objects, independent of byte ownership."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


class Fingerprints:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS fingerprints (oid TEXT PRIMARY KEY, sha TEXT, content TEXT, size INTEGER)"
            )
            yield db

    def lookup(self, oids: list[str]) -> dict:
        if not oids:
            return {}
        with self._connect() as db:
            result = {}
            for offset in range(0, len(oids), 400):
                batch = oids[offset : offset + 400]
                query = (
                    "SELECT oid,sha,size,content FROM fingerprints WHERE oid IN (" + ",".join("?" for _ in batch) + ")"
                )
                result.update((oid, (sha, size, content)) for oid, sha, size, content in db.execute(query, batch))
            return result

    def remember(self, entries) -> None:
        if entries:
            with self._connect() as db:
                db.executemany(
                    "INSERT OR IGNORE INTO fingerprints VALUES (?,?,?,?)",
                    {(oid, sha, content, size) for _directory, oid, sha, content, size in entries},
                )
