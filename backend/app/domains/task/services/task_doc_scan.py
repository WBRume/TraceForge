"""Scan configured project rules for task context."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from app.config import settings

TASK_DOC_EXTENSIONS = {".md", ".markdown"}


def _split_csv(raw: str | None) -> list[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def rule_doc_scan_paths() -> list[str]:
    """Project-relative files/directories scanned into task context."""
    return _split_csv(settings.TASK_RULE_DOC_SCAN_PATHS)


def iter_task_rule_docs(project_path: Path, entries: list[str] | None = None) -> Iterable[Path]:
    """Yield markdown files from configured rule/document scan entries.

    Files are yielded if their extension is markdown.  Directories are
    recursed and only markdown files are yielded.  Duplicates across
    overlapping entries are removed.
    """
    project_root = Path(project_path).resolve()
    seen: set[str] = set()
    for rel in rule_doc_scan_paths() if entries is None else entries:
        rel = rel.replace("\\", "/")
        if not rel:
            continue
        candidate = project_root.joinpath(*rel.split("/")).resolve()
        if not candidate.is_relative_to(project_root) or not candidate.exists():
            continue
        if candidate.is_file():
            if candidate.suffix.lower() not in TASK_DOC_EXTENSIONS:
                continue
            key = str(candidate).lower()
            if key not in seen:
                seen.add(key)
                yield candidate
            continue
        if candidate.is_dir():
            for path in candidate.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in TASK_DOC_EXTENSIONS:
                    continue
                resolved = path.resolve()
                if not resolved.is_relative_to(project_root):
                    continue
                key = str(resolved).lower()
                if key not in seen:
                    seen.add(key)
                    yield resolved
