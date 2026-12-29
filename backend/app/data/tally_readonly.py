"""Dedicated Tally projection connections. No general SQL execution entry point.

One connection per dispatch. Refuse unverified setup, close by rollback and discard
the session (including timeout settings and any SQLite projection functions).
"""
from __future__ import annotations

import asyncio
import os
import stat
import time
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from typing import Any, AsyncIterator
from urllib.parse import unquote

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from . import engine

LOCAL = {"sqlite", "parquet"}
POSTGRES = {"postgres", "postgresql"}
MYSQL = {"mysql", "mariadb"}
SUPPORTED = LOCAL | POSTGRES | MYSQL | {"oracle"}


class ReadUnavailable(Exception):
    """The provider cannot establish the requested read contract."""


@dataclass(frozen=True)
class _SQLiteFile:
    path: str
    fd: int
    fingerprint: engine.Fingerprint

    @classmethod
    @contextmanager
    def open(cls, url):
        # Parquet sources also use SQLite, on a separate backing file.
        database = make_url(url).database
        if not database or not database.startswith("file:"):
            raise ReadUnavailable
        path = unquote(database[5:])
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            raise engine.SnapshotTampered from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ReadUnavailable
            opened = cls(path, fd, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
            opened.check()
            yield opened
        finally:
            os.close(fd)

    @property
    def identity(self):
        return self.fingerprint[:2]

    def url(self, verified_upload: engine.Fingerprint | None) -> str:
        # Live files need SQLite's shared lock even when no journal is visible
        # at this path. Only a hash-verified upload may bypass locking.
        url = f"sqlite+aiosqlite:///file:/dev/fd/{self.fd}?mode=ro&uri=true"
        if verified_upload is None:
            return url
        if self.fingerprint != verified_upload:
            raise engine.SnapshotTampered
        return url + "&immutable=1"

    def check(self):
        # A descriptor URI cannot follow journals by source pathname. Refuse
        # WAL (including a temporarily missing sidecar), rollback journals
        # and any change to the pinned file or its registered path.
        st = os.fstat(self.fd)
        if ((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != self.fingerprint
                or engine._fingerprint(self.path) != self.fingerprint
                or os.pread(self.fd, 2, 18) != b"\x01\x01"
                or any(os.path.lexists(path + suffix)
                       for path in {self.path, os.path.realpath(self.path)} for suffix in ("-wal", "-journal"))):
            raise engine.SnapshotTampered


class _TallySQLiteConnection(engine._DqsOffConnection):
    """Order canonical rational key strings exactly, including on an uploaded roster."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        parse = lru_cache(maxsize=2048)(Fraction)

        def compare(left, right):
            a, b = parse(left), parse(right)
            return (a > b) - (a < b)

        self.create_collation("TG_FRACTION", compare)


def check_source(source: Any) -> None:
    opts = {} if source.options is None else source.options
    if (source.kind not in SUPPORTED or source.origin not in {"manual", "upload"}
            or source.readonly is not True or source.enabled is not True
            or not isinstance(opts, dict) or engine.query_timeout_problem(opts)
            or engine.mask_columns_problem(opts) or getattr(source, "prelude", None)
            or getattr(source, "attach", None) or getattr(source, "forbid_schemas", None)):
        raise ReadUnavailable
    if source.kind in LOCAL:
        if opts.keys() - engine._NON_DRIVER_OPTIONS:
            raise ReadUnavailable
        if source.origin != "upload" and (not source.database or source.database == ":memory:"):
            raise ReadUnavailable
    else:
        # Driver overrides may change the target, execute session commands or
        # change how the driver represents values. Accept only reviewed options.
        allowed = {"charset"} if source.kind in MYSQL else {"service_name", "sid"} if source.kind == "oracle" else set()
        if opts.keys() - engine._NON_DRIVER_OPTIONS - allowed:
            raise ReadUnavailable
    if source.origin == "upload" and source.kind != "sqlite":
        raise ReadUnavailable


async def _setup(conn: AsyncConnection, kind: str, deadline: float) -> None:
    ms = int(1000 * (deadline - time.monotonic()))
    if ms <= 0:
        raise TimeoutError
    execute = conn.exec_driver_sql
    if kind in LOCAL:
        driver = await engine._driver(conn)
        await driver.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        await execute(f"PRAGMA busy_timeout={ms}")
        await execute("PRAGMA query_only=ON")
        if ((await execute("PRAGMA query_only")).scalar_one() != 1
                or (await execute("PRAGMA busy_timeout")).scalar_one() != ms):
            raise ReadUnavailable
        await execute("BEGIN")
        await execute("SELECT 1 FROM main.sqlite_master LIMIT 1")
    elif kind in POSTGRES:
        await execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        await execute(f"SET LOCAL statement_timeout = {ms}")
        await execute("SET LOCAL TIME ZONE 'UTC'")
        settings = await execute("SELECT current_setting('transaction_read_only'), "
                                 "current_setting('TimeZone'), setting::bigint "
                                 "FROM pg_catalog.pg_settings WHERE name='statement_timeout' AND unit='ms'")
        if tuple(settings.one()) != ("on", "UTC", ms):
            raise ReadUnavailable
    elif kind in MYSQL:
        maria = conn.dialect.is_mariadb
        await execute("SET SESSION time_zone = '+00:00'")
        if maria:
            await execute(f"SET SESSION max_statement_time = {ms / 1000:.3f}")
        else:
            await execute(f"SET SESSION max_execution_time = {ms}")
        # @@session.transaction_read_only reflects session defaults, not a
        # one-shot START TRANSACTION modifier. This connection is never reused.
        await execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        await execute("START TRANSACTION READ ONLY")
        settings = await execute(
            "SELECT @@session.tx_read_only, @@session.time_zone, ROUND(@@session.max_statement_time * 1000)"
            if maria else "SELECT @@session.transaction_read_only, @@session.time_zone, @@session.max_execution_time"
        )
        if tuple(settings.one()) != (1, "+00:00", ms):
            raise ReadUnavailable
    elif kind == "oracle":
        driver = await engine._driver(conn)
        driver.call_timeout = ms
        if driver.call_timeout != ms:
            raise ReadUnavailable
        # Must be the first transaction statement. Any failure aborts the dispatch.
        await execute("SET TRANSACTION READ ONLY")
    else:
        raise ReadUnavailable


def claim_read(conn: AsyncConnection, source: Any, seconds: float) -> bool:
    """Allow one business query on the exact transaction checked by connection()."""
    if conn.closed or conn.invalidated or not conn.in_transaction():
        return False
    expected = (id(source), seconds, asyncio.current_task(), conn.get_transaction())
    return conn.info.pop("tally_readonly", None) == expected


@asynccontextmanager
async def connection(source: Any, seconds: float) -> AsyncIterator[AsyncConnection]:
    check_source(source)
    if type(seconds) not in (int, float) or not 0 < seconds <= engine.query_timeout(source):
        raise ReadUnavailable
    deadline = time.monotonic() + seconds
    async with asyncio.timeout(seconds), AsyncExitStack() as stack:
        pin = None
        if source.origin == "upload":
            sha = getattr(source, "expected_sha256", None)
            if not (sha and getattr(source, "immutable", False) is True and getattr(source, "snapshot_id", None)):
                raise ReadUnavailable
            pin = await engine._verify_snapshot(source, sha)
        url, options = engine.engine_args(source)
        opened = None
        if source.kind in LOCAL:
            opened = stack.enter_context(_SQLiteFile.open(url))
            url = opened.url(verified_upload=pin)
            options["connect_args"]["factory"] = _TallySQLiteConnection
        db = create_async_engine(url, poolclass=NullPool, hide_parameters=True, **options)
        try:
            async with db.connect() as conn:
                try:
                    await _setup(conn, source.kind, deadline)
                    if pin and engine._fingerprint(source.database) != pin:
                        raise ReadUnavailable
                    info = conn.info
                    if opened:
                        opened.check()
                        info["tally_file"] = opened
                    info["tally_readonly"] = (id(source), seconds, asyncio.current_task(), conn.get_transaction())
                    try:
                        yield conn
                    finally:
                        info.pop("tally_readonly", None)
                    if opened:
                        opened.check()
                    if pin and engine._fingerprint(source.database) != pin:
                        raise ReadUnavailable
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                finally:
                    await conn.rollback()
        finally:
            await db.dispose()


def dialect(source: Any) -> str:
    if source.kind in LOCAL:
        return "sqlite"
    if source.kind in POSTGRES:
        return "postgres"
    if source.kind in MYSQL:
        return "mysql"
    if source.kind == "oracle":
        return "oracle"
    raise ReadUnavailable


class ReadSession:
    """Inspect metadata before the one-shot business read claims this transaction."""

    def __init__(self, conn: AsyncConnection, source: Any, seconds: float):
        if conn.info.get("tally_readonly") != (id(source), seconds, asyncio.current_task(), conn.get_transaction()):
            raise ReadUnavailable
        self.source = source
        self.conn = conn
        self._file = conn.info["tally_file"] if source.kind in LOCAL else None
        self._transaction = conn.get_transaction()
        self._task = asyncio.current_task()

    @property
    def file_identity(self) -> tuple[int, int] | None:
        return self._file.identity if self._file else None

    def checked_connection(self, source_id: str, provider: str) -> AsyncConnection:
        conn = self.conn
        if (source_id != self.source.id or provider != dialect(self.source)
                or conn.closed or conn.invalidated or not conn.in_transaction()
                or conn.get_transaction() is not self._transaction or asyncio.current_task() is not self._task):
            raise ReadUnavailable
        if self._file:
            self._file.check()
        return conn


class ReadBatch(ReadSession):
    """Keep proof, schema checks and aggregates on one verified snapshot per source."""

    def __init__(self, conn: AsyncConnection, source: Any, seconds: float):
        super().__init__(conn, source, seconds)
        if not claim_read(conn, source, seconds):
            raise ReadUnavailable


@asynccontextmanager
async def batch(source: Any, seconds: float) -> AsyncIterator[ReadBatch]:
    """Supports resolved upload snapshots and live read-only relational connections."""
    timeout = min(seconds, engine.query_timeout(source))
    async with connection(source, timeout) as conn:
        yield ReadBatch(conn, source, timeout)
