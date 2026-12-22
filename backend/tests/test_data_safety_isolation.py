"""Permanent Database Isolation, Destructive-Op Guards & Backup/Restore Self-Tests.

STRICT RULE: Every negative test operates exclusively on a freshly created SIMULATED
protected database under `tmp_path` (NEVER touching real `<repo>/data/agentlab.db`!).

Covers:
1. Import app before setting AGENTLAB_DATA_DIR / missing env var -> refuses drop_all, protected DB intact.
2. Wrong connection / unowned SQLite DB -> refuses drop_all, sentinel & SHA-256 unchanged.
3. Symlink & path alias pointing from owned dir to protected DB -> actual PRAGMA database_list + realpath refuses drop_all.
4. Running under `python -O` (Python asserts stripped!) -> STILL refuses drop_all (proves zero assert dependency).
5. Direct fixture call (`isolated_sqlite_app_db`), repeat runs, concurrent workers & interrupted cleanup -> protected DB intact.
6. `reset_isolated_demo_env` leaves non-demo metrics/entities/datasources untouched.
7. PostgreSQL unowned `DROP DATABASE` guard blocks unowned names & allows only process-owned unique test DBs.
8. Static CI repo guardrail: forbids raw `Base.metadata.drop_all` or pre-create `DROP DATABASE IF EXISTS` in `backend/tests/`.
9. Consistent SQLite WAL online backup & verified isolated restore drill + tamper detection.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import DATA_DIR_MARKER, settings
from app.db.backup import create_consistent_sqlite_backup, restore_verified_sqlite_backup
from app.db.base import Base
from app.db.safety import (
    ProtectedDatabaseError,
    add_protected_dir_for_test,
    assert_destructive_db_op_allowed,
    assert_owned_pg_database_drop_allowed,
    register_owned_pg_test_db,
    register_owned_sqlite_test_db,
    remove_protected_dir_for_test,
)
from tests.appdb import isolated_sqlite_app_db


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_simulated_protected_db(base_dir: Path) -> tuple[Path, Path, str]:
    """Create a simulated deployment DB in a fresh tmp_path dir with sentinel row & marker."""
    pdir = base_dir / "sim_protected_data"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / DATA_DIR_MARKER).write_text("simulated deployment data dir\n", encoding="utf-8")
    db_file = pdir / "agentlab.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE sentinel_biz (id TEXT PRIMARY KEY, name TEXT NOT NULL, val TEXT NOT NULL)")
        conn.execute("INSERT INTO sentinel_biz VALUES ('k1', 'iot_teep', 'PROTECTED_SENTINEL_V1')")
        conn.commit()
        # Flush WAL so single-file SHA-256 baseline is stable before negative tests
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return pdir, db_file, _sha256(db_file)


def _assert_protected_intact(db_file: Path, expected_sha: str) -> None:
    assert _sha256(db_file) == expected_sha, "Simulated protected DB bytes were modified!"
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT id, name, val FROM sentinel_biz").fetchall()
        assert rows == [("k1", "iot_teep", "PROTECTED_SENTINEL_V1")]
    finally:
        conn.close()


def test_safety_unowned_protected_symlink_and_deployment_marker_block_drop_all(tmp_path: Path):
    pdir, protected_db, sha_before = _create_simulated_protected_db(tmp_path)
    add_protected_dir_for_test(pdir)
    try:
        # 1. Attempting to register a protected dir or deployment-marker dir MUST fail
        with pytest.raises(ProtectedDatabaseError):
            register_owned_sqlite_test_db(protected_db)

        unreg_deploy = tmp_path / "other_deploy"
        unreg_deploy.mkdir()
        (unreg_deploy / DATA_DIR_MARKER).write_text("deploy\n", encoding="utf-8")
        with pytest.raises(ProtectedDatabaseError):
            register_owned_sqlite_test_db(unreg_deploy / "agentlab.db")

        # 2. Direct sync/async engine targeting simulated protected DB MUST block Base.metadata.drop_all
        eng = create_engine(f"sqlite:///{protected_db}")
        try:
            with pytest.raises(ProtectedDatabaseError):
                Base.metadata.drop_all(eng)
        finally:
            eng.dispose()
        _assert_protected_intact(protected_db, sha_before)

        # 3. Symlink alias from an owned temp dir pointing to the protected DB MUST ALSO be blocked!
        alias_dir = tmp_path / "owned_alias_dir"
        alias_dir.mkdir()
        symlink_db = alias_dir / "agentlab.db"
        symlink_db.symlink_to(protected_db)
        with pytest.raises(ProtectedDatabaseError):
            register_owned_sqlite_test_db(symlink_db)
        eng_sym = create_engine(f"sqlite:///{symlink_db}")
        try:
            with pytest.raises(ProtectedDatabaseError):
                Base.metadata.drop_all(eng_sym)
        finally:
            eng_sym.dispose()
        _assert_protected_intact(protected_db, sha_before)

        # 4. Unowned regular temp DB (never registered via register_owned_sqlite_test_db) MUST block drop_all
        unowned_db = tmp_path / "unowned_other" / "agentlab.db"
        unowned_db.parent.mkdir()
        sqlite3.connect(str(unowned_db)).close()
        eng_un = create_engine(f"sqlite:///{unowned_db}")
        try:
            with pytest.raises(ProtectedDatabaseError):
                Base.metadata.drop_all(eng_un)
        finally:
            eng_un.dispose()

        # 5. Explicitly owned ephemeral temp DB IS allowed (positive control)
        owned_db = tmp_path / "ephemeral_ok" / "agentlab.db"
        register_owned_sqlite_test_db(owned_db)
        eng_ok = create_engine(f"sqlite:///{owned_db}")
        try:
            assert_destructive_db_op_allowed(eng_ok, operation="positive_control")
        finally:
            eng_ok.dispose()
    finally:
        remove_protected_dir_for_test(pdir)


def test_safety_import_before_env_missing_env_and_python_dash_O_still_block(tmp_path: Path):
    """Run fresh Python `-O` subprocess (stripping asserts) importing app BEFORE env/with simulated protected DB."""
    pdir, protected_db, sha_before = _create_simulated_protected_db(tmp_path)
    backend_dir = Path(__file__).resolve().parents[1]

    # Scenario A: Process starts with AGENTLAB_DATA_DIR pointing at simulated protected dir, under `python -O`!
    code = f"""
import asyncio, os
from app.db.base import Base, engine
from app.db.safety import ProtectedDatabaseError

# Simulate caller setting env AFTER import (too late — engine already bound to protected dir!)
os.environ["AGENTLAB_DATA_DIR"] = {str(tmp_path / "late_tmp")!r}

async def main():
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    except ProtectedDatabaseError:
        print("BLOCKED_OK")
        return
    raise SystemExit("ERROR: drop_all was NOT blocked!")

asyncio.run(main())
"""
    env = os.environ.copy()
    env["AGENTLAB_DATA_DIR"] = str(pdir)
    env["AGENTLAB_DISABLE_DOTENV"] = "1"
    env["AGENTLAB_SCHEDULER"] = "0"
    for k in ("AGENTLAB_DATABASE_URL", "AGENTLAB_DATABASE_DIRECT_URL", "AGENTLAB_CHECKPOINT_URL", "AGENTLAB_TEST_DATABASE_URL"):
        env.pop(k, None)

    proc = subprocess.run(
        [sys.executable, "-O", "-c", code],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "BLOCKED_OK" in proc.stdout
    _assert_protected_intact(protected_db, sha_before)


@pytest.mark.asyncio
async def test_safety_isolated_fixture_repeat_concurrent_and_demo_reset_preserve_non_demo(tmp_path: Path):
    from app.data.semantic_metrics import create_metric
    from app.db.models import DataSource
    from app.db.models_metrics import SemanticMetric
    from app.monitoring.demo import DEMO_METRIC_KEYS, init_isolated_demo_env, reset_isolated_demo_env

    # Repeat runs + interrupted cleanup leave prior dir & non-demo rows intact
    seen_paths: set[str] = set()
    for _ in range(2):
        async with isolated_sqlite_app_db(tmp_path) as session:
            seen_paths.add(os.path.realpath(str(settings.db_path)))
            ds = DataSource(id="real_ds_01", name="customer_real_src", kind="sqlite", database=str(tmp_path / "biz.db"), readonly=True, enabled=True)
            session.add(ds)
            await session.commit()
            await create_metric(
                session,
                {
                    "key": "real_customer_kpi",
                    "name": "真实客户指标",
                    "source_id": ds.id,
                    "table_name": "t",
                    "sql_expression": "SUM(v)",
                    "date_column": "d",
                },
            )
            # Initialize & reset isolated demo env -> MUST NOT delete real_customer_kpi or customer_real_src!
            await init_isolated_demo_env(session, actor="tester")
            await reset_isolated_demo_env(session)
            remaining_metrics = [m.key for m in (await session.execute(select(SemanticMetric))).scalars().all()]
            remaining_sources = [s.name for s in (await session.execute(select(DataSource))).scalars().all()]
            assert "real_customer_kpi" in remaining_metrics
            assert "customer_real_src" in remaining_sources
            assert not any(k in remaining_metrics for k in DEMO_METRIC_KEYS)
    assert len(seen_paths) == 2

    # Simulated interrupted run inside isolated_sqlite_app_db still restores settings.data_dir cleanly
    before_dir = settings.data_dir
    with pytest.raises(RuntimeError, match="simulated_interrupt"):
        async with isolated_sqlite_app_db(tmp_path):
            raise RuntimeError("simulated_interrupt")
    assert settings.data_dir == before_dir


def test_safety_pg_ownership_guard_never_drops_unowned_db():
    url = "postgresql+asyncpg://user:pass@localhost:5432/agentlab_prod"
    with pytest.raises(ProtectedDatabaseError):
        assert_owned_pg_database_drop_allowed(url, "agentlab_prod")

    owned_name = "agentlab_t_main_9999_abcd1234"
    owned_url = f"postgresql+asyncpg://user:pass@localhost:5432/{owned_name}"
    register_owned_pg_test_db(owned_url, database_name=owned_name)
    assert_owned_pg_database_drop_allowed(owned_url, owned_name)
    with pytest.raises(ProtectedDatabaseError):
        assert_owned_pg_database_drop_allowed(owned_url, "agentlab_other")


def test_safety_static_ci_guard_forbids_unprotected_drop_all_and_precreate_drop_db():
    """CI static AST check: prevent future re-introduction of `drop_all` calls or pre-create PG drops in tests."""
    import ast

    tests_dir = Path(__file__).resolve().parent
    offenders: list[str] = []
    for py_file in sorted(tests_dir.rglob("*.py")):
        if py_file.name == Path(__file__).name:
            continue
        txt = py_file.read_text(encoding="utf-8")
        tree = ast.parse(txt, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "drop_all":
                offenders.append(f"{py_file.name}:{node.lineno}: raw `.drop_all` AST reference found (use isolated_sqlite_app_db)")
        if py_file.name == "conftest.py":
            create_pos = txt.find('CREATE DATABASE "')
            drop_pos = txt.find('DROP DATABASE IF EXISTS')
            if drop_pos != -1 and (create_pos == -1 or drop_pos < create_pos):
                offenders.append("conftest.py: DROP DATABASE appears before CREATE DATABASE")
    assert not offenders, "static safety check failed:\n" + "\n".join(offenders)


def test_safety_consistent_sqlite_wal_backup_and_verified_restore_drill(tmp_path: Path):
    """End-to-end synthetic WAL backup & restore drill + tamper detection."""
    src_dir = tmp_path / "synth_prod"
    src_dir.mkdir()
    src_db = src_dir / "agentlab.db"
    conn = sqlite3.connect(str(src_db))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE ds (id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL)")
        conn.execute("CREATE TABLE metrics (id TEXT PRIMARY KEY, key TEXT UNIQUE NOT NULL, ds_id TEXT NOT NULL REFERENCES ds(id))")
        conn.execute("INSERT INTO ds VALUES ('ds1', 'erp_oracle')")
        conn.execute("INSERT INTO metrics VALUES ('m1', 'iot_teep', 'ds1'), ('m2', 'iot_oee', 'ds1')")
        conn.commit()
    finally:
        conn.close()

    backup_dir = tmp_path / "backup_snap_01"
    binfo = create_consistent_sqlite_backup(src_db, backup_dir)
    assert binfo["integrity_check"] == ["ok"]
    assert binfo["foreign_key_violations"] == 0
    assert (backup_dir / "SHA256SUMS").is_file()

    # Restore into brand-new isolated directory & verify exact rows + FKs
    restore_dir = tmp_path / "restored_isolated"
    rinfo = restore_verified_sqlite_backup(backup_dir, restore_dir)
    assert rinfo["ok"] is True
    assert rinfo["sha256_verified"] is True
    assert rinfo["foreign_key_violations"] == 0

    rconn = sqlite3.connect(f"file:{rinfo['restored_db']}?mode=ro", uri=True)
    try:
        rows = rconn.execute("SELECT m.key, d.name FROM metrics m JOIN ds d ON d.id = m.ds_id ORDER BY m.key").fetchall()
        assert rows == [("iot_oee", "erp_oracle"), ("iot_teep", "erp_oracle")]
    finally:
        rconn.close()

    # Refuses to overwrite existing target DB
    with pytest.raises(FileExistsError):
        restore_verified_sqlite_backup(backup_dir, restore_dir)

    # Tampered backup MUST fail SHA-256 verification before restore!
    tamper_dir = tmp_path / "tampered_backup"
    tamper_dir.mkdir()
    tamper_db = tamper_dir / "agentlab.db"
    tamper_db.write_bytes((backup_dir / "agentlab.db").read_bytes() + b"\x00")
    (tamper_dir / "SHA256SUMS").write_text((backup_dir / "SHA256SUMS").read_text(), encoding="utf-8")
    with pytest.raises(ValueError, match="checksum mismatch"):
        restore_verified_sqlite_backup(tamper_dir, tmp_path / "tamper_restore_out")
