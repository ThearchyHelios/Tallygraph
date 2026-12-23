"""Run the in-container checks against isolated databases, including a cold restart."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app import ops
from app.db import base
from tests.appdb import fresh_postgres_database, is_postgres

BACKEND = Path(__file__).resolve().parents[1]
READY = {"ok": True, "application": "postgresql", "checkpoints": "postgresql"}
START = """
import asyncio
from app.main import app

async def main():
    async with app.router.lifespan_context(app):
        pass

asyncio.run(main())
"""


def _run(folder: Path, *args: str, url="", checkpoints="", required=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith('AGENTLAB_')}
    env.update(
        AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_DATA_DIR=str(folder), PYTHONPATH=str(BACKEND),
        AGENTLAB_DATABASE_URL=url, AGENTLAB_CHECKPOINT_URL=checkpoints, AGENTLAB_SCHEDULER="0",
        AGENTLAB_REQUIRE_POSTGRES="1" if required else "0",
    )
    return subprocess.run([sys.executable, *args], cwd=folder, env=env, text=True, capture_output=True, timeout=60)


def _probe(tmp_path, expected_stage=None, **params):
    result = _run(tmp_path, "-m", "app.db.check_postgres", **params)
    assert result.returncode == int(expected_stage is not None)
    assert not result.stderr
    expected = {"ok": False, "stage": expected_stage} if expected_stage else READY
    assert json.loads(result.stdout) == expected


@pytest.mark.parametrize("mode,required", [("builtin", False), ("sqlite", True)])
def test_prevent_accidental_sqlite_restart(tmp_path, mode, required):
    ops.write_state(tmp_path, mode)
    result = _run(tmp_path, "-c", START, required=required)
    assert result.returncode != 0
    assert "AGENTLAB_DATABASE_URL" in result.stderr
    assert not (tmp_path / "agentlab.db").exists()
    assert not (tmp_path / "checkpoints.db").exists()
    # Standalone administration remains usable even if the URL is missing.
    state = _run(tmp_path, "-m", "app.ops", "state", "--data", str(tmp_path))
    assert state.returncode == 0 and state.stdout.strip() == mode


@pytest.mark.parametrize("mode", ["sqlite", "migrating"])
def test_explicit_sqlite_and_unfinished_migration_remain_usable(monkeypatch, tmp_path, mode):
    ops.write_state(tmp_path, mode)
    monkeypatch.setattr(base.settings, "database_url", "")
    monkeypatch.setattr(base.settings, "require_postgres", False)
    monkeypatch.setattr(base.settings, "data_dir", tmp_path)
    base.check_database_mode()


def test_diagnostic_has_no_sqlite_fallback_or_connection_details(tmp_path):
    _probe(tmp_path, "configuration", required=False)
    _probe(tmp_path, "configuration", url="invalid://sample:do-not-print@example.invalid/diagnostic")
    _probe(tmp_path, "application", url="postgresql://sample:do-not-print@127.0.0.1:1/diagnostic")
    assert not (tmp_path / "agentlab.db").exists()


@pytest.mark.skipif(not is_postgres(), reason="requires isolated PostgreSQL")
def test_check_prepared_schema_and_checkpoints_without_writing_customer_data(tmp_path):
    import psycopg
    from app.db.urls import libpq_conninfo

    ops.write_state(tmp_path, "builtin")
    with fresh_postgres_database("ready") as url, fresh_postgres_database("ckpt") as separate:
        _probe(tmp_path, "application", url=url)
        started = _run(tmp_path, "-c", START, url=url)
        assert started.returncode == 0, started.stderr[-1500:]
        _probe(tmp_path, url=url)
        _probe(tmp_path, "checkpoints", url=url, checkpoints=separate)
        with psycopg.connect(libpq_conninfo(separate)) as conn:
            assert conn.execute("SELECT to_regclass('checkpoints')").fetchone() == (None,)
        restarted = _run(tmp_path, "-c", START, url=url, checkpoints=separate)
        assert restarted.returncode == 0, restarted.stderr[-1500:]
        _probe(tmp_path, url=url, checkpoints=separate)
        for db in (url, separate):
            with psycopg.connect(libpq_conninfo(db)) as conn:
                for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                    assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
                if db == url:
                    assert conn.execute("SELECT count(*) FROM modeling_workspaces").fetchone() == (0,)
    assert not (tmp_path / "agentlab.db").exists()
    assert not (tmp_path / "checkpoints.db").exists()
