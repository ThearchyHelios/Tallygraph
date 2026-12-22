"""Permanent Database Isolation & Destructive-Operation Runtime Guard (`safety.py`).

Hard architectural defense against accidental `Base.metadata.drop_all`, `DROP DATABASE`,
or destructive test cleanup hitting a development, production, or unowned database.

Key guarantees (NEVER uses Python `assert`, which `-O` can strip):
1. Inspects the ACTUAL open database connection (`PRAGMA database_list` for SQLite;
   `SELECT current_database()` for PostgreSQL) — NOT merely env vars, filenames, or path prefixes.
2. Resolves `os.path.realpath` to defeat symlinks and path aliases targeting protected directories
   (including `<PROJECT_DIR>/data`).
3. Requires BOTH in-process ownership registration AND a matching on-disk `.agentlab_ephemeral_test_db`
   ownership sentinel (`token`, `pid`, `db_realpath`) created by this process for SQLite, or a unique
   run-owned database registration created by this process for PostgreSQL.
4. Normal application development and deployment paths (`create_all`, migrations, regular CRUD) are
   completely unaffected; only destructive schema/database wipes are guarded.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any
import uuid

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine, make_url

# IMPORTANT: Never import `app.core.config` at top level! `tests/conftest.py` imports this module
# BEFORE setting `AGENTLAB_DATA_DIR`, and importing `app.core.config` would trigger `get_settings()`.
PROJECT_DIR = Path(__file__).resolve().parents[3]
DATA_DIR_MARKER = ".agentlab-data"
EPHEMERAL_TEST_MARKER = ".agentlab_ephemeral_test_db"


class ProtectedDatabaseError(RuntimeError):
    """Raised whenever a destructive DB operation targets a non-ephemeral or unowned database."""


# Process-local registry of explicitly created, owned ephemeral test DB resources.
# Maps realpath(db_file) -> {"token": str, "pid": int, "dir_realpath": str, "dev": int, "ino": int}
_OWNED_SQLITE_DBS: dict[str, dict[str, Any]] = {}

# Maps (database_name, host, port) -> {"token": str, "pid": int}
_OWNED_PG_DBS: dict[tuple[str, str, int], dict[str, Any]] = {}

# Extra simulated protected directories registered in tests (never touches real data/ in negative tests!)
_EXTRA_PROTECTED_DIRS: set[str] = set()


def _project_data_realpath() -> str:
    return os.path.realpath(str(PROJECT_DIR / "data"))


def _is_under_protected_dir(real_path: str) -> bool:
    rp = os.path.realpath(real_path)
    protected = [_project_data_realpath(), *sorted(_EXTRA_PROTECTED_DIRS)]
    for pdir in protected:
        pdir_r = os.path.realpath(pdir)
        if rp == pdir_r or rp.startswith(pdir_r + os.sep):
            return True
    return False


def add_protected_dir_for_test(path: str | Path) -> str:
    """Register a simulated protected directory for isolated negative self-tests."""
    rp = os.path.realpath(str(path))
    _EXTRA_PROTECTED_DIRS.add(rp)
    return rp


def remove_protected_dir_for_test(path: str | Path) -> None:
    _EXTRA_PROTECTED_DIRS.discard(os.path.realpath(str(path)))


def register_owned_sqlite_test_db(db_path: str | Path) -> str:
    """Create & register a process-owned ephemeral SQLite test DB with an on-disk ownership sentinel.

    Refuses to register any path resolving inside `<PROJECT_DIR>/data` or any registered protected directory,
    or any pre-existing directory carrying the deployment marker `.agentlab-data` without an existing test marker.
    """
    raw_p = Path(db_path)
    parent = raw_p.parent
    parent.mkdir(parents=True, exist_ok=True)
    real_parent = os.path.realpath(str(parent))
    real_db = os.path.realpath(str(raw_p))

    if _is_under_protected_dir(real_db) or _is_under_protected_dir(real_parent):
        raise ProtectedDatabaseError(
            f"Refusing to register protected path as ephemeral test DB: {real_db}"
        )

    deploy_marker = Path(real_parent) / DATA_DIR_MARKER
    test_marker = Path(real_parent) / EPHEMERAL_TEST_MARKER
    if deploy_marker.exists() and not test_marker.exists():
        raise ProtectedDatabaseError(
            f"Refusing to register deployment data directory ({real_parent}) as ephemeral test DB"
        )

    token = uuid.uuid4().hex
    st = os.stat(real_parent)
    meta = {
        "token": token,
        "pid": os.getpid(),
        "db_realpath": real_db,
        "dir_realpath": real_parent,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    test_marker.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(test_marker, 0o600)
    except OSError:
        pass

    _OWNED_SQLITE_DBS[real_db] = {
        **meta,
        "dev": st.st_dev,
        "ino": st.st_ino,
    }
    return token


def register_owned_pg_test_db(url_str: str, *, database_name: str | None = None) -> str:
    """Register a freshly created, unique PostgreSQL test database owned by this process."""
    parsed = make_url(url_str)
    db_name = str(database_name or parsed.database or "").strip()
    if not db_name:
        raise ProtectedDatabaseError("Refusing to register unnamed PostgreSQL test database")
    host = (parsed.host or "localhost").strip().lower()
    port = int(parsed.port or 5432)
    token = uuid.uuid4().hex
    _OWNED_PG_DBS[(db_name, host, port)] = {
        "token": token,
        "pid": os.getpid(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    return token


def assert_owned_pg_database_drop_allowed(url_str: str, database_name: str) -> None:
    """Verify a PostgreSQL `DROP DATABASE` targets ONLY a database created & owned by THIS process."""
    parsed = make_url(url_str)
    host = (parsed.host or "localhost").strip().lower()
    port = int(parsed.port or 5432)
    entry = _OWNED_PG_DBS.get((database_name, host, port))
    if entry is None or entry.get("pid") != os.getpid():
        raise ProtectedDatabaseError(
            f"Refusing DROP DATABASE on unowned PostgreSQL database '{database_name}' ({host}:{port})"
        )


def _verify_sqlite_connection(conn: Connection, *, operation: str) -> None:
    rows = conn.execute(text("PRAGMA database_list")).fetchall()
    main_file = ""
    for row in rows:
        # PRAGMA database_list returns (seq, name, file)
        if len(row) >= 3 and str(row[1]) == "main":
            main_file = str(row[2] or "").strip()
            break
    # Pure in-memory SQLite (`""` or `:memory:`) is always safe
    if not main_file or main_file == ":memory:":
        return

    real_db = os.path.realpath(main_file)
    real_parent = os.path.realpath(str(Path(real_db).parent))

    if _is_under_protected_dir(real_db) or _is_under_protected_dir(real_parent):
        raise ProtectedDatabaseError(
            f"BLOCKED destructive operation '{operation}' targeting protected database path: {real_db}"
        )

    owned = _OWNED_SQLITE_DBS.get(real_db)
    if owned is None:
        raise ProtectedDatabaseError(
            f"BLOCKED destructive operation '{operation}' targeting unowned SQLite database: {real_db} "
            "(not registered via register_owned_sqlite_test_db in this process)"
        )

    # Double-check actual directory inode + on-disk sentinel token (defeats symlink swaps / stale paths)
    marker = Path(real_parent) / EPHEMERAL_TEST_MARKER
    if not marker.is_file():
        raise ProtectedDatabaseError(
            f"BLOCKED destructive operation '{operation}': missing ephemeral ownership sentinel next to {real_db}"
        )
    try:
        disk_meta = json.loads(marker.read_text(encoding="utf-8"))
        st = os.stat(real_parent)
    except Exception as exc:  # noqa: BLE001
        raise ProtectedDatabaseError(
            f"BLOCKED destructive operation '{operation}': unreadable ownership sentinel ({exc})"
        ) from exc

    if (
        disk_meta.get("token") != owned["token"]
        or disk_meta.get("pid") != os.getpid()
        or os.path.realpath(str(disk_meta.get("db_realpath") or "")) != real_db
        or st.st_dev != owned["dev"]
        or st.st_ino != owned["ino"]
    ):
        raise ProtectedDatabaseError(
            f"BLOCKED destructive operation '{operation}': ownership sentinel mismatch for {real_db}"
        )


def _verify_pg_connection(conn: Connection, *, operation: str) -> None:
    current_db = str(conn.execute(text("SELECT current_database()")).scalar() or "").strip()
    url = conn.engine.url
    host = (url.host or "localhost").strip().lower()
    port = int(url.port or 5432)
    entry = _OWNED_PG_DBS.get((current_db, host, port))
    if entry is None or entry.get("pid") != os.getpid():
        raise ProtectedDatabaseError(
            f"BLOCKED destructive operation '{operation}' on unowned PostgreSQL database '{current_db}' ({host}:{port})"
        )


def assert_destructive_db_op_allowed(bind: Any, *, operation: str = "drop_all") -> None:
    """Inspect the ACTUAL open SQLAlchemy Engine/Connection and refuse destructive ops on non-owned DBs."""
    if bind is None:
        raise ProtectedDatabaseError(f"BLOCKED destructive operation '{operation}': missing DB bind")

    if isinstance(bind, Connection):
        dialect = bind.dialect.name
        if dialect == "sqlite":
            _verify_sqlite_connection(bind, operation=operation)
        elif dialect == "postgresql":
            _verify_pg_connection(bind, operation=operation)
        else:
            raise ProtectedDatabaseError(f"BLOCKED destructive operation '{operation}' on unsupported dialect '{dialect}'")
        return

    if isinstance(bind, Engine):
        with bind.connect() as conn:
            assert_destructive_db_op_allowed(conn, operation=operation)
        return

    # Support AsyncEngine / AsyncConnection if mistakenly passed directly
    sync_eng = getattr(bind, "sync_engine", None)
    if isinstance(sync_eng, Engine):
        assert_destructive_db_op_allowed(sync_eng, operation=operation)
        return

    raise ProtectedDatabaseError(
        f"BLOCKED destructive operation '{operation}': cannot verify ownership of bind type {type(bind).__name__}"
    )


def assert_sqlite_path_owned_for_test(db_path: str | Path, *, operation: str = "test_direct_write") -> None:
    """Verify a direct `sqlite3.connect(path)` test write targets an explicitly owned ephemeral DB."""
    real_db = os.path.realpath(str(db_path))
    if _is_under_protected_dir(real_db):
        raise ProtectedDatabaseError(
            f"BLOCKED '{operation}' targeting protected SQLite path: {real_db}"
        )
    owned = _OWNED_SQLITE_DBS.get(real_db)
    if owned is None:
        raise ProtectedDatabaseError(
            f"BLOCKED '{operation}' targeting unowned SQLite path: {real_db}"
        )


def install_destructive_metadata_guard(metadata: Any) -> None:
    """Wrap `Base.metadata.drop_all` so NO caller (test, script, or ad-hoc CLI) can wipe a protected DB."""
    orig = getattr(metadata, "drop_all", None)
    if orig is None or getattr(orig, "_agentlab_safety_guarded", False):
        return

    def guarded_drop_all(bind: Any = None, *args: Any, **kwargs: Any) -> Any:
        assert_destructive_db_op_allowed(bind, operation="Base.metadata.drop_all")
        return orig(bind, *args, **kwargs)

    guarded_drop_all._agentlab_safety_guarded = True  # type: ignore[attr-defined]
    metadata.drop_all = guarded_drop_all
