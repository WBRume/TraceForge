"""Check the Alembic registry and offline PostgreSQL migration chain."""

import io
import subprocess
import sys
from pathlib import Path

from alembic.config import Config

from alembic import command


def test_postgres_migrations_run_from_default_versions_directory(monkeypatch):
    monkeypatch.chdir(Path(__file__).parents[1])
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    assert config.get_main_option("version_locations") is None

    command.upgrade(config, "head", sql=True)
    upgrade = output.getvalue()
    assert "CREATE EXTENSION IF NOT EXISTS pg_jieba" in upgrade
    assert "CREATE TABLE search_pg_passages" in upgrade
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_canvas_requirement_roots ON "
        "sdd_requirements (workspace_id, created_at DESC, id DESC) WHERE parent_requirement_id IS NULL"
    ) in upgrade
    assert "ALTER CONSTRAINT case_playbook_links_source_run_id_fkey NOT ENFORCED" in upgrade

    output.seek(0)
    output.truncate()
    command.downgrade(config, "head:base", sql=True)
    downgrade = output.getvalue()
    assert "ALTER CONSTRAINT case_playbook_links_source_run_id_fkey ENFORCED" in downgrade
    assert "DROP TABLE search_pg_passages" in downgrade


def test_alembic_registers_every_declared_domain_table():
    script = """
import ast
import runpy
from contextlib import nullcontext
from pathlib import Path
from alembic import context
from alembic.config import Config

context.config = Config('alembic.ini')
context.is_offline_mode = lambda: True
context.configure = lambda **kwargs: None
context.begin_transaction = nullcontext
context.run_migrations = lambda: None
namespace = runpy.run_path('alembic/env.py')
registered = set(namespace['target_metadata'].tables)
declared = set()
for path in Path('app/domains').rglob('*.py'):
    if path.stem != 'models' and 'models' not in path.parts:
        continue
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8-sig'))):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == '__tablename__' for target in node.targets
        ):
            declared.add(ast.literal_eval(node.value))
assert declared <= registered, sorted(declared - registered)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
