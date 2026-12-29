"""Execute a bound projection only after checking live metadata on its read transaction."""
from __future__ import annotations

import ipaddress
import re
import sqlite3
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time as clock_time, timedelta
from decimal import Decimal
from itertools import combinations
from uuid import UUID

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.data import engine, introspect, tally_readonly as ro
from app.data.guard import QueryLimits, SqlRejected

from ..contracts import Period, Refusal, digest, number, require
from ..tsm.binding import FactBinding
from ..tsm.predicates import reject_float
from .calendar import locate, native_instant
from .projection import (
    Link, Projection, Relation, check_source, columns, compile_bound, fixed_width_text, policies, storage, verify_schema,
)


def _reflect(sync, rel):
    inspector = inspect(sync)
    entries = inspector.get_columns(rel.name, schema=rel.schema)
    return {str(c["name"]): introspect.column_entry(c, sync.dialect) for c in entries}


async def _metadata(conn, source, rel: Relation, required: set[str], *, numeric=None) -> None:
    """Inspect only bound objects. Failure to read metadata or SELECT privileges is fatal."""
    kind = source.kind
    params = {"schema": rel.schema, "name": rel.name}
    if kind in ro.LOCAL:
        obj = (await conn.execute(text("SELECT type FROM main.sqlite_schema WHERE name = :name"),
                                  {"name": rel.name})).scalar_one_or_none()
        require(obj == ("view" if rel.view else "table"), "schema_changed", "数据库表或视图已变化。")
        rows = await conn.execute(text("SELECT name, type FROM pragma_table_xinfo(:name, 'main')"),
                                  {"name": rel.name})
        live = {k: {"type": v} for k, v in rows}
    else:
        live = await conn.run_sync(_reflect, rel)
        if kind in ro.POSTGRES:
            permissions = await conn.execute(text("""
                SELECT a.attname, has_column_privilege(c.oid, a.attnum, 'SELECT'),
                       row_security_active(c.oid), c.relkind IN ('v', 'm')
                FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
                WHERE n.nspname=COALESCE(CAST(:schema AS text), current_schema()) AND c.relname=:name
                AND a.attnum>0 AND NOT a.attisdropped
                AND (CAST(:schema AS text) IS NOT NULL OR pg_catalog.pg_table_is_visible(c.oid))
            """), params)
            granted = {col for col, ok, restricted, view in permissions if ok and not restricted and view == rel.view}
        elif kind in ro.MYSQL:
            permissions = await conn.execute(text("""
                SELECT c.COLUMN_NAME, c.PRIVILEGES, t.ENGINE, t.TABLE_TYPE
                FROM information_schema.COLUMNS c JOIN information_schema.TABLES t
                ON c.TABLE_SCHEMA=t.TABLE_SCHEMA AND c.TABLE_NAME=t.TABLE_NAME
                WHERE c.TABLE_SCHEMA=COALESCE(:schema,DATABASE()) AND c.TABLE_NAME=:name
            """), params)
            granted = {col for col, rights, provider, table_type in permissions
                       if "select" in {r.strip() for r in rights.lower().split(",")}
                       and ((rel.view and table_type == "VIEW")
                            or (not rel.view and provider == "InnoDB" and table_type == "BASE TABLE"))}
        elif kind == "oracle":
            # ALL_TAB_COLUMNS alone can be visible through non-SELECT grants.
            permissions = await conn.execute(text("""
                SELECT column_name FROM all_tab_columns c
                WHERE c.owner=COALESCE(:schema, USER) AND c.table_name=:name AND (
                  c.owner=USER OR EXISTS (
                    SELECT 1 FROM all_tab_privs p WHERE p.table_schema=c.owner AND p.table_name=c.table_name
                    AND p.privilege='SELECT' AND (p.grantee IN (USER,'PUBLIC')
                    OR p.grantee IN (SELECT role FROM session_roles))))
            """), {"schema": rel.schema.upper() if rel.schema else None,
                   "name": rel.name if rel.quoted else rel.name.upper()})
            granted = {c if c in rel.quoted_columns else c.lower() for c, in permissions}
        else:
            raise ro.ReadUnavailable
        require(required <= granted, "source_permission", "无法证明当前只读账号有完整投影权限。", status=403)
    require(required <= live.keys(), "schema_changed", "数据库缺少绑定列。")
    for col in required:
        actual = live[col]["type"]
        if not (numeric and numeric.mode == "bounded_decimal" and binary_type(actual)):
            storage(actual)
        declared = "".join(actual.upper().split())
        cached = "".join(rel.types[col].upper().split())
        require((declared == cached or kind in ro.LOCAL and {declared, cached} == {"INT", "INTEGER"})
                and bool(live[col].get("quote_name")) == (col in rel.quoted_columns),
                "schema_changed", "数据库列类型或标识符已改变，请重新同步并确认绑定。")


def binary_type(physical):
    return isinstance(physical, str) and bool(re.fullmatch(
        r"(?:FLOAT[48]?|REAL|DOUBLE(?: PRECISION)?|BINARY_FLOAT|BINARY_DOUBLE)"
        r"(?:\(\d+(?:, *\d+)?\))?(?: UNSIGNED)?", physical.strip(), re.I))


def validate_knowledge_type(dialect, physical):
    require(storage(physical) == "timestamp" or dialect == "sqlite" and storage(physical) == "text",
            "unsupported_as_of", "知识时点须使用可核验的时间戳。")


def validate_revision_type(physical, dialect, *, increments=False):
    # A VARCHAR declaration provides no ordinal ordering, even if every
    # current value looks numeric. SQLite also needs a per-value type check.
    family = storage(physical)
    if not increments and dialect in {"postgres", "mysql"} and family in {"timestamp", "date"}:
        return
    require(family == "number" and physical.upper() != "MONEY",
            "revision_sequence" if increments else "revision_conflict", "修订列须具备可核验的精确次序。")


def validate_fact_types(builder, types):
    """Do not rely on lossy implicit native casts for calendar or arithmetic inputs."""
    binding = builder.binding
    day = types[binding.day_column]
    family = storage(day)
    local = builder.dialect == "sqlite"
    if binding.known_at_column and builder.branch.scan.as_of:
        validate_knowledge_type(builder.dialect, types[binding.known_at_column])
    if builder.fact.revision_mode in {"latest", "increments"}:
        validate_revision_type(types[binding.revision_column], builder.dialect,
                               increments=builder.fact.revision_mode == "increments")
    if binding.day_kind == "business_date":
        require(family == "date" or local and family == "text", "native_clock", "请使用业务日列。")
    else:
        require(family == "timestamp" or local and family == "text"
                or builder.dialect == "oracle" and family == "date",
                "native_clock", "发生时刻的物理类型不符。")
        if not local:
            zoned = native_instant(builder.dialect, day)
            require(zoned == (binding.day_kind == "instant"), "native_clock", "时间戳与已批准的转换方式不符。")
    validate_term_types(builder, types, {t: binding.term_columns[t] for t in builder.branch.scan.projected_terms})


def validate_relation_types(builder, edge, types, dialect):
    for left, right in edge.join_keys:
        require(storage(builder.control_types[left]) == storage(types[right]),
                "physical_type", "关联键须具备相同的物理类型，不能隐式转换。")
    if edge.revision_col:
        validate_revision_type(types[edge.revision_col], dialect)
    if edge.known_at_col:
        validate_knowledge_type(dialect, types[edge.known_at_col])
    selected = {t: edge.exposed_terms[t] for t in builder.detail_terms() if t in edge.exposed_terms}
    validate_term_types(builder, types, selected)


def validate_term_types(builder, types, columns):
    """Bind fact and joined terms to the checked projection, never to a same-named neighbor."""
    for term, col in columns.items():
        kind = builder.graph.glossary.terms[term].value_kind
        if binary_type(types[col]):
            require(kind == "number" and builder.graph.numeric.mode == "bounded_decimal",
                    "binary_precision", "只有绑定精度的计量值允许二进制浮点列。")
        elif kind == "number":
            family = storage(types[col])
            require(family in {"number", "text"}, "physical_type", "数值字段须为数值或精确数值文本。")
            if not builder.physical(term) and (family == "text" or types[col].upper() == "MONEY"):
                builder.verified_types[term] = types[col]
        elif fixed_width_text(types[col]):
            builder.verified_types[term] = types[col]


def _wire(value, physical, kind):
    if value is None:
        return None
    reject_float(value)
    family = storage(physical)
    if physical.upper() == "UUID" and isinstance(value, UUID):
        return str(value)
    if family == "text" and physical.upper().startswith("TIME") and isinstance(value, clock_time):
        return value.isoformat()
    if kind in ro.MYSQL and physical.upper().startswith("TIME") and isinstance(value, timedelta):
        require(timedelta(0) <= value < timedelta(days=1), "physical_type", "TIME 不是一天内的时刻。")
        return (datetime.min + value).time().isoformat()
    if family == "number":
        require(type(value) in (int, Decimal), "physical_type", "要求精确整数或十进制驱动值。")
        number(value)
        return str(value) if isinstance(value, Decimal) else value
    if family == "boolean" and kind in ro.LOCAL and type(value) is int and value in (0, 1):
        return bool(value)
    if family == "timestamp" and kind in ro.MYSQL and physical.upper().startswith("TIMESTAMP"):
        require(type(value) is datetime and value.tzinfo is None, "native_clock", "驱动的 UTC 时刻类型不明确。")
        value = value.replace(tzinfo=UTC)  # The connection sets its session to +00:00.
    if (family == "date" and (type(value) is date or kind == "oracle" and type(value) is datetime)
            or family == "timestamp" and type(value) is datetime):
        return value.isoformat()
    require(family == "text" and isinstance(value, str) or family == "boolean" and type(value) is bool
            or family in {"date", "timestamp"} and kind in ro.LOCAL and isinstance(value, str),
            "physical_type", "驱动值与绑定的列类型不一致。")
    return value


def _sqlite_day(link):
    def day(value):
        try:
            return locate(value, link.date_kind, link._calendar)[0].isoformat()
        except Refusal:
            # An invalid date is a candidate, never a false predicate. The authorized
            # rows are checked after RLS, so hidden rows cannot change the outcome.
            return None
    return day


@dataclass(frozen=True)
class BoundRead:
    """Typed source plan scoped to a single checked connection. Never accepts SQL."""
    conn: AsyncConnection
    branches: dict[str, Link]
    periods: tuple[Period, ...]
    expected_hash: str
    started: float

    async def collect(self, source, principal, limits: QueryLimits) -> engine.QueryResult:
        conn, branches, periods = self.conn, self.branches, self.periods
        require(ro.claim_read(conn, source, limits.timeout_seconds),
                "readonly_unavailable", "只读连接或事务已失效。")
        # Recompile from typed inputs on dispatch, never accept a caller's SQL.
        plan = _checked_plan(source, branches, periods, principal, self.expected_hash)
        collected = engine.RowCollector(limits)
        for index, (name, link) in enumerate(branches.items()):
            rel = plan.relations[name]
            required = set(columns(link)) | {p.column for p in policies(source, rel, principal)}
            await _metadata(conn, source, rel, required)
            if source.kind in ro.LOCAL and periods and isinstance(link, FactBinding) and link.date_kind != "business_date":
                driver = await engine._driver(conn)
                await driver.create_function(f"tg_day_{index}", 1, _sqlite_day(link), deterministic=True)
        cursor = await conn.stream(text(plan.sql), plan.params)
        try:
            names = list(cursor.keys())
            width = sum(len(columns(link)) for link in branches.values())
            require([n.lower() for n in names] == ["tg_branch", *(f"tg_{i}" for i in range(1, width+1))],
                    "invalid_shape", "返回列名、顺序或宽度与编译计划不一致。")
            async for row in cursor:
                require(type(row[0]) is int and row[0] in plan.layout and len(row) == len(names),
                        "invalid_shape", "数据库返回了计划之外的结果。")
                key, positions = plan.layout[row[0]]
                values = [row[0]] + [None] * width
                for col, i in positions.items():
                    values[i] = _wire(row[i], plan.relations[key].types[col], source.kind)
                if not collected.take(values):
                    break
                if collected.size > limits.max_bytes:
                    collected.truncated = True
                    break
        finally:
            await cursor.close()
        return engine.QueryResult(columns=names, rows=collected.rows, row_count=len(collected.rows),
                                  truncated=collected.truncated, sql=plan.sql,
                                  elapsed_ms=int((time.monotonic() - self.started) * 1000))


def _checked_plan(source, branches, periods, principal, expected_hash) -> Projection:
    check_source(source, principal)
    for link in branches.values():
        require(link.source_id == source.id and (not link.snapshot_id or link.snapshot_id == getattr(source, "snapshot_id", None)),
                "source_changed", "来源与绑定投影不符。")
        verify_schema(source.schema_cache, source, link, windowed=bool(periods))
    plan = compile_bound(source, branches, periods, principal)
    require(digest([plan.sql, plan.params]) == expected_hash, "projection_changed", "派发后投影已变化。")
    return plan


@asynccontextmanager
async def independent_sessions(sources, bindings, timeout):
    """Check all proof pairs before any facts or controls are read, on the actual read connections."""
    if len(bindings) < 2:
        yield {}
        return
    sessions = {}
    try:
        async with AsyncExitStack() as stack:
            try:
                for sid, source in sources.items():
                    seconds = min(timeout, engine.query_timeout(source))
                    conn = await stack.enter_async_context(ro.connection(source, seconds))
                    sessions[sid] = ro.ReadSession(conn, source, seconds)
                for left, right in combinations(bindings, 2):
                    require(not await same_relation(sessions[left.source_id], left.table,
                                                    sessions[right.source_id], right.table),
                            "control_scope", "实收、应报与按日控制数必须来自独立的物理表。")
            except (Refusal, engine.SnapshotTampered, TimeoutError):
                raise
            except Exception:
                raise Refusal("invalid_control", "无法核对控制表的物理身份。") from None
            yield sessions
    except TimeoutError:
        raise Refusal("read_timeout", "只读查询超时，未使用部分结果。") from None
    except engine.SnapshotTampered:
        raise Refusal("snapshot_changed", "快照完整性核验失败。") from None


async def execute(source, branches, periods, principal, limits: QueryLimits, expected_hash: str, *, session=None):
    _checked_plan(source, branches, periods, principal, expected_hash)
    started = time.monotonic()
    try:
        context = (nullcontext(session.checked_connection(source.id, ro.dialect(source))) if session
                   else ro.connection(source, limits.timeout_seconds))
        async with context as conn:
            read = BoundRead(conn, branches, periods, expected_hash, started)
            return await engine.run_query(source, read, limits=limits, principal=principal)
    except (Refusal, SqlRejected):
        raise
    except TimeoutError:
        raise Refusal("read_timeout", "只读查询超时，未使用部分结果。") from None
    except engine.SnapshotTampered:
        raise Refusal("snapshot_changed", "快照完整性核验失败。") from None
    except Exception:
        raise Refusal("read_unavailable", "无法完成严格只读事务、元数据检查或完整查询，未改用其他路径。") from None


async def verify_table(batch, table, required, *, declared=None, numeric=None, allow_views=False,
                       require_view=False):
    """Validate every physical input (including proof tables) on the consumption transaction."""
    from app.data.names import name_key
    from .pushdown import split_table

    source = batch.source
    conn = batch.checked_connection(source.id, ro.dialect(source))
    schema, name = split_table(table)
    masked = {name_key(c.split(".")[-1]) for c in engine.masked_columns(source.options)}
    require(required and not any(name_key(c) in masked for c in required),
            "masked_input", "不允许读取受保护的字段。", status=403)
    cache = getattr(source, "schema_cache", None) or {}
    if cache or source.kind not in ro.LOCAL:
        from app.data import catalog
        key = catalog.resolve_table_name(cache, table)
        entry = (cache.get("tables") or {}).get(key)
        require(entry and not cache.get("failed"), "table_missing", "请同步结构并核对绑定。")
        namespace = entry.get("schema") or key.rpartition(".")[0] or None
        require(key.split(".")[-1] == name and (not schema or namespace == schema)
                and (schema or not namespace or namespace == "main" or key == table),
                "table_mismatch", "来源命名空间不一致。")
        entries = entry["columns"]
        types = {c["name"]: c.get("type") for c in entries}
        rel = Relation(schema, name, types, bool(entry.get("is_view")), bool(entry.get("quote_name")),
                       frozenset(c["name"] for c in entries if c.get("quote_name")))
        require(required <= types.keys(), "schema_changed", "绑定字段已改变。")
        await _metadata(conn, source, rel, required, numeric=numeric)
    else:
        require(schema in {None, "main"}, "table_mismatch", "只允许读取主库中的表。")
        obj = (await conn.execute(text("SELECT type FROM main.sqlite_schema WHERE name=:name"),
                                  {"name": name})).scalar_one_or_none()
        require(obj in {"table", "view"}, "table_missing", "未找到事实表或视图。")
        rows = await conn.execute(text("SELECT name, type FROM pragma_table_xinfo(:name, 'main')"),
                                  {"name": name})
        types = dict(rows.all())
        rel = Relation(schema, name, types, obj == "view", False, frozenset())
        require(required <= types.keys(), "schema_changed", "缺少绑定字段。")
    require((allow_views or not rel.view) and (not require_view or rel.view),
            "view_policy", "表与视图授权或已生效证明不一致。")
    for col in required:
        actual = types[col]
        if not (numeric and numeric.mode == "bounded_decimal" and binary_type(actual)):
            storage(actual)
        expected = (declared or {}).get(col)
        if expected:
            require(_normalized(expected) == _normalized(actual), "schema_changed", "绑定字段类型已改变。")
    return types


@dataclass(frozen=True)
class _PostgresRelation:
    started: datetime
    port: int
    database_oid: int
    relation_oid: int
    # Different interfaces and sockets can reach the very same postmaster.
    host: str = field(compare=False, repr=False)


async def _sqlite_tables(conn, schema, name, *, fact):
    """Require base-table evidence, including for an opt-in effective fact view."""
    require(schema in (None, "main"), "invalid_control", "无法核对控制表命名空间。")

    async def kind(table):
        result = await conn.execute(text("""
            SELECT s.type, t.type FROM main.sqlite_master s JOIN pragma_table_list(:name) t
              ON t.schema='main' AND s.name=t.name
            WHERE s.name=:name COLLATE NOCASE AND s.type IN ('table','view')
        """), {"name": table})
        declared, actual = result.one()
        require(declared == actual, "invalid_control", "虚拟表或影子表不能证明控制独立性。")
        return actual

    if await kind(name) == "table":
        return {name.casefold()}
    require(fact, "invalid_control", "控制数、水位和应报清单必须来自独立的实体表。")

    # SQLite resolves nested views while preparing the statement. Collect the
    # actual dependencies without running a business query or trusting view SQL.
    reads = set()

    def authorize(action, table, column, database, context):
        if action == sqlite3.SQLITE_READ:
            if database != "main" or not table:
                return sqlite3.SQLITE_DENY
            reads.add(table)
        return sqlite3.SQLITE_OK

    driver = await engine._driver(conn)
    quoted = conn.dialect.identifier_preparer.quote_identifier(name)
    await driver.set_authorizer(authorize)
    try:
        await conn.exec_driver_sql(f"EXPLAIN SELECT * FROM main.{quoted}")
    finally:
        await driver.set_authorizer(None)
    bases = {table.casefold() for table in reads if await kind(table) == "table"}
    require(bases, "invalid_control", "无法核对事实视图的底层表。")
    return bases


async def _view_bases(batch, dialect, dependencies, path):
    """A fact view can be attested only against a separate base table."""
    bases = set()
    for schema, name in dependencies:
        require((schema, name) not in path and len(path) < 32, "invalid_control", "视图依赖不能闭合。")
        item = await _relation_identity(batch, dialect, schema, name, fact=True, path=path | {(schema, name)})
        bases.update(item if isinstance(item, frozenset) else [item])
    require(bases, "invalid_control", "无法核对事实视图的底层表。")
    return frozenset(bases)


async def _relation_identity(batch, dialect, schema, name, *, fact=False, path=frozenset()):
    conn = batch.checked_connection(batch.source.id, dialect)
    if dialect == "sqlite":
        return batch.file_identity, await _sqlite_tables(conn, schema, name, fact=fact)
    if dialect == "postgres":
        row = await conn.execute(text("""
            SELECT pg_postmaster_start_time(),
                   COALESCE(inet_server_port(), CAST(current_setting('port') AS integer)),
                   d.oid, c.oid, host(inet_server_addr()), CAST(c.relkind AS text)
            FROM pg_catalog.pg_database AS d
            JOIN pg_catalog.pg_namespace AS n ON n.nspname = COALESCE(CAST(:schema AS text), current_schema())
            JOIN pg_catalog.pg_class AS c ON c.relnamespace = n.oid AND c.relname = :name
            WHERE d.datname = current_database() AND NOT c.relhassubclass
              AND (CAST(:schema AS text) IS NOT NULL OR pg_catalog.pg_table_is_visible(c.oid))
        """), {"schema": schema, "name": name})
        started, port, db_oid, rel_oid, address, kind = row.one()
        if fact and kind == "v":
            dependencies = await conn.execute(text("""
                SELECT DISTINCT n.nspname, c.relname FROM pg_catalog.pg_rewrite r
                JOIN pg_catalog.pg_depend d ON d.classid = 'pg_catalog.pg_rewrite'::regclass AND d.objid = r.oid
                JOIN pg_catalog.pg_class c ON d.refclassid = 'pg_catalog.pg_class'::regclass AND c.oid = d.refobjid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE r.ev_class = :oid AND c.oid <> r.ev_class
            """), {"oid": rel_oid})
            return await _view_bases(batch, dialect, dependencies, path)
        require(kind == "r" and isinstance(started, datetime)
                and all(type(n) is int and n > 0 for n in (port, db_oid, rel_oid)),
                "invalid_control", "无法确认 PostgreSQL 控制表身份。")
        ip = ipaddress.ip_address(address) if address is not None else None
        host = "localhost" if ip is None or ip.is_loopback else str(ip)
        return _PostgresRelation(started, port, db_oid, rel_oid, host)
    if dialect == "mysql":
        row = await conn.execute(text("""
            SELECT @@server_uuid, @@port, TABLE_SCHEMA, TABLE_TYPE FROM information_schema.TABLES
            WHERE TABLE_SCHEMA=COALESCE(:schema,DATABASE()) AND TABLE_NAME=:name
        """), {"schema": schema, "name": name})
        server, port, namespace, kind = row.one()
        if fact and kind == "VIEW":
            dependencies = await conn.execute(text("""
                SELECT DISTINCT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEW_TABLE_USAGE
                WHERE VIEW_SCHEMA = :schema AND VIEW_NAME = :name
            """), {"schema": namespace, "name": name})
            return await _view_bases(batch, dialect, dependencies, path)
        require(kind == "BASE TABLE" and server and port is not None and namespace,
                "invalid_control", "无法确认 MySQL 控制表身份。")
        return server.casefold(), port, namespace.casefold(), name.casefold()
    from .pushdown import SQL
    identifier = SQL("oracle").identifier
    row = await conn.execute(text("""
        SELECT SYS_CONTEXT('USERENV', 'DB_UNIQUE_NAME'), OWNER, OBJECT_TYPE FROM ALL_OBJECTS
        WHERE OWNER=COALESCE(:schema,SYS_CONTEXT('USERENV','CURRENT_SCHEMA')) AND OBJECT_NAME=:name
          AND SUBOBJECT_NAME IS NULL AND OBJECT_TYPE IN ('TABLE','VIEW','MATERIALIZED VIEW','SYNONYM')
    """), {"schema": identifier(schema), "name": identifier(name)})
    # An Oracle materialized view can also have a TABLE entry. Require a
    # single unambiguous object, not merely the presence of a TABLE row.
    database, namespace, kind = row.one()
    require(kind == "TABLE" and database and namespace, "invalid_control", "无法确认 Oracle 控制表身份。")
    return database, namespace.casefold(), name.casefold()


async def same_relation(left, left_table, right, right_table):
    """Resolve both relations on the checked sessions. Unresolved identity cannot prove independence."""
    from .pushdown import split_table

    try:
        dialect, other = ro.dialect(left.source), ro.dialect(right.source)
        left_schema, left_name = split_table(left_table)
        right_schema, right_name = split_table(right_table)
        a = await _relation_identity(left, dialect, left_schema, left_name, fact=True)
        b = await _relation_identity(right, other, right_schema, right_name)
        if dialect != other:
            return False
        if dialect == "sqlite":
            return a[0] == b[0] and not a[1].isdisjoint(b[1])
        if isinstance(a, frozenset):
            return b in a
        return a == b
    except engine.SnapshotTampered:
        raise Refusal("snapshot_changed", "已打开的数据库文件被替换。") from None
    except Exception:
        raise Refusal("invalid_control", "无法确认控制表与事实表的物理身份。") from None


def _normalized(t):
    t = "".join(t.upper().split())
    name, paren, suffix = t.partition("(")
    aliases = {"INT": "INTEGER", "INT2": "SMALLINT", "INT4": "INTEGER", "INT8": "BIGINT",
               "FLOAT8": "DOUBLEPRECISION", "DOUBLE": "DOUBLEPRECISION", "BOOL": "BOOLEAN",
               "BPCHAR": "CHAR", "CHARACTER": "CHAR", "CHARACTERVARYING": "VARCHAR",
               "DEC": "DECIMAL", "FIXED": "DECIMAL"}
    return aliases.get(name, name) + paren + suffix


@dataclass
class SQLiteNumericRange:
    """Conservative bound from the pre-filter validation scan. Never retain input values."""

    bits: int | None = 0  # None means an exact rational lies off the scaled integer grid.

    def observe(self, scaled):
        if self.bits is not None:
            self.bits = (max(self.bits, scaled.numerator.bit_length()) if scaled.denominator == 1 else None)

    def needs_stream(self, rows):
        require(self.bits is None or type(self.bits) is int and 0 <= self.bits <= 2048,
                "replay_proof", "SQLite 精确数值范围凭据无效。")
        # Each independent SUM (including an AVG numerator) sees at most rows
        # inputs. Bound every intermediate sum, even when signs cancel.
        return self.bits is None or ((1 << self.bits) - 1) * rows >= 1 << 63


async def register_v2_functions(batch, graph, *, bounds=None):
    """Connection-local deterministic SQLite functions. No database state is changed."""
    from functools import lru_cache
    from .aggregate import ingest_numeric
    from .calendar import cut, instant_key
    from .facts import boolean_value
    from ..contracts import exact

    conn = batch.checked_connection(batch.source.id, "sqlite")
    driver = await engine._driver(conn)
    scale = 10 ** (graph.numeric.decimal_scale or 0)
    cal = graph.binding.calendar
    failures = []

    def numeric(raw):
        if type(raw) is int:
            return raw * scale
        value = ingest_numeric(raw, graph.numeric) * scale
        require(value.denominator == 1, "numeric_precision", "请为精确小数文本绑定列类型。")
        return value.numerator

    def compare(value, literal):
        right = number(literal) * scale
        return int(value > right) - int(value < right)

    def validate_number(raw):
        value = raw if type(raw) is int else ingest_numeric(raw, graph.numeric)
        if bounds is not None:
            bounds.observe(value * scale)
        return 1

    def closure(raw):
        if isinstance(raw, str) and len(raw) == 10:
            day = locate(raw, "business_date", cal)[0]
            raw = cut(day + timedelta(days=1), cal)
        return instant_key(raw, cal)

    def nullable(fn):
        def call(*args):
            if None in args:
                return None
            try:
                return fn(*args)
            except Refusal as exc:
                failures.append(exc)
                raise
        return lru_cache(maxsize=2048, typed=True)(call)

    for name, size, function in (
        ("tg_num", 1, numeric), ("tg_cmp", 2, compare), ("tg_bool", 1, boolean_value),
        ("tg_validate_num", 1, validate_number),
        ("tg_key_num", 1, lambda raw: exact(ingest_numeric(raw, graph.numeric))),
        ("tg_key_bool", 1, lambda raw: str(boolean_value(raw)).lower()),
        ("tg_instant", 1, lambda raw: locate(raw, "instant", cal)[0].isoformat()),
        ("tg_local_time", 1, lambda raw: locate(raw, "local_time", cal)[0].isoformat()),
        ("tg_known", 1, lambda raw: instant_key(raw, cal)),
        ("tg_closure", 1, closure),
    ):
        await driver.create_function(name, size, nullable(function), deterministic=True)
    return failures
