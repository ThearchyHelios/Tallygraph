"""Compile a typed, pinned source projection. Business SQL has no caller-supplied fragments."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC
from functools import lru_cache

from pydantic import TypeAdapter, ValidationError

from app.data import catalog, engine, guard, rls, tally_readonly as ro
from app.data.names import name_key
from app.data.sql_identifiers import _format_col_ref, _format_table_ref

from ..contracts import Json, Period, Refusal, digest, require
from ..tsm.binding import Column, DayBinding, EvidenceBinding, FactBinding, TimeKind
from ..tsm.predicates import check_clock, storage as semantic_storage
from .calendar import cut, resolve

Link = FactBinding | EvidenceBinding
_identifier = TypeAdapter(Column)


class ProbeBinding(FactBinding):
    """An unwindowed probe can share one projection across multiple temporal roles."""
    clocks: dict[Column, TimeKind]


@lru_cache(maxsize=256)
def storage(physical):
    """Driver aliases absent from older semantic declarations. TIME is never a date."""
    if isinstance(physical, str):
        spec = " ".join(physical.upper().split())
        # MySQL reflection includes a non-default collation in the column type.
        # Preserve the entire spelling for schema checks. Text comparisons use
        # the explicit binary key regardless of the declared collation.
        if re.fullmatch(r"(?:(?:VAR)?CHAR\(\d+\)|(?:TINY|MEDIUM|LONG)?TEXT)"
                        r"(?: CHARACTER SET [A-Z0-9_]+)? COLLATE [A-Z0-9_]+", spec):
            return "text"
        if spec == "MONEY" or re.fullmatch(
            r"INT[248](?:\(\d+\))?(?: UNSIGNED)?|(?:DEC|FIXED)(?:\(\d+(?:, *-?\d+)?\))?(?: UNSIGNED)?", spec
        ):
            return "number"
        if re.fullmatch(r"UUID|(?:BPCHAR|CHARACTER)(?:\(\d+(?: CHAR| BYTE)?\))?|"
                        r"TIME(?:\([0-6]\))?(?: WITH(?:OUT)? TIME ZONE)?", spec):
            return "text"
    return semantic_storage(physical)


def fixed_width_text(physical: str | None) -> bool:
    """Only fixed-width character declarations carry right-hand space padding."""
    return (physical or "").partition("(")[0].strip().upper() in {"CHAR", "CHARACTER", "BPCHAR", "NCHAR"}


def integer_type(physical: str | None) -> bool:
    spec = " ".join((physical or "").upper().split())
    return bool(re.fullmatch(r"(?:INT[248]?|INTEGER|SMALLINT|BIGINT|TINYINT|MEDIUMINT)"
                             r"(?:\(\d+\))?(?: UNSIGNED)?", spec))


def boolean_encoding(physical: str | None) -> str | None:
    """Only compile booleans when the release fixes an unambiguous physical encoding."""
    spec = " ".join((physical or "").upper().split())
    if spec in {"BOOLEAN", "BOOL"}:
        return "boolean"
    if integer_type(spec):
        return "int"
    try:
        if spec and storage(spec) == "text" and spec != "UUID" and not spec.startswith("TIME"):
            return "text"
    except Refusal:
        # Compilation may choose the reference evaluator. Dispatch still has to
        # verify the live column against the storage whitelist before reading it.
        return None
    return None


def columns(link: Link) -> list[str]:
    if isinstance(link, EvidenceBinding):
        names = [link.event_id, link.subject, link.start, link.end, link.status, link.known_at, link.origin, link.asset,
                 link.revision, link.cancelled]
    else:
        names = [link.date_column, *link.key, link.revision, link.tie_breaker, link.cancelled, link.known_at,
                 *(r.column for r in link.roles.values()), *(r.parent_column for r in link.roles.values()),
                 *link.fields.values(), *(p.column for p in link.predicates)]
    return sorted({c for c in names if c})


def check_source(source, principal):
    try:
        ro.check_source(source)
    except ro.ReadUnavailable:
        raise Refusal("readonly_unavailable", "无法确认此来源的只读事务、超时或连接配置，已拒绝读取。") from None
    require(principal is not None, "principal_required", "缺少读取主体。", status=403)
    policies = (source.options or {}).get(rls.RLS_POLICIES_OPTION, [])
    require(isinstance(policies, list) and all(
        isinstance(r, dict) and isinstance(r.get("column"), str) and r["column"].strip()
        and isinstance(r.get("table", "*"), str) and isinstance(r.get("enforce_all", False), bool)
        and isinstance(r.get("match_username", False), bool)
        and isinstance(r.get("bypass_roles", []), list)
        and all(isinstance(v, str) for v in r.get("bypass_roles", []))
        and all(isinstance(r.get(k, {}), dict) for k in ("user_map", "group_map"))
        for r in policies), "policy_invalid", "无法确认行权限配置。", status=403)
    for policy in policies:
        values = [policy.get("allow_values", []), *policy.get("user_map", {}).values(),
                  *policy.get("group_map", {}).values()]
        require(all(type(item) in (bool, int, str) for value in values
                    for item in (value if isinstance(value, list) else [value])),
                "policy_invalid", "行权限的成员类型无法核验。", status=403)


@dataclass(frozen=True)
class Relation:
    schema: str | None
    name: str
    types: dict[str, str]
    view: bool
    quoted: bool
    quoted_columns: frozenset[str]


def relation(schema: Json, source, link: Link) -> Relation:
    table = catalog.resolve_table_name(schema, link.table)
    require(table and table in schema.get("tables", {}) and not schema.get("failed"),
            "table_missing", "数据目录没有对应表。请先同步结构并核对绑定。")
    meta = schema["tables"][table]
    prefix, _, name = table.rpartition(".")
    namespace = meta.get("schema") or prefix or None
    require((not prefix or prefix == namespace) and link.table in {table, f"{namespace}.{name}" if namespace else name}
            and (source.kind not in ro.LOCAL or namespace in (None, "main")),
            "table_mismatch", "数据表与已批准的命名空间不一致。")
    if namespace:
        try:
            require(_identifier.validate_python(namespace) == namespace, "table_mismatch", "来源命名空间不规范。")
        except ValidationError:
            raise Refusal("table_mismatch", "来源命名空间不规范。") from None
    entries = meta.get("columns") or []
    types = {c["name"]: c.get("type") for c in entries if c.get("name")}
    require(len(types) == len(entries) and set(columns(link)) <= types.keys(), "source_columns",
            "所需字段不在已同步的来源结构中或名称不唯一，请核对绑定。")
    return Relation(namespace, name, types, bool(meta.get("is_view")), bool(meta.get("quote_name")),
                    frozenset(c["name"] for c in entries if c.get("quote_name")))


def verify_schema(schema: Json, source, link: Link, *, windowed: bool = True) -> str:
    rel = relation(schema, source, link)
    masked = {name_key(c.split(".")[-1]) for c in engine.masked_columns(source.options)}
    required = columns(link)
    require(not any(name_key(c) in masked for c in required), "masked_input", "当前实现需使用受遮罩保护的字段。")
    if rls.has_rls_policies(source) and (isinstance(link, EvidenceBinding) or link.revision or link.key):
        raise Refusal("revision_visibility", "行权限下不能证明完整修订链或键唯一。请绑定获批的上游生效视图。")
    families = {c: storage(rel.types[c]) for c in required}
    timestamps = {c for c, f in families.items() if f == "timestamp" or source.kind == "oracle" and f == "date"}

    def validate_clock(col, mode):
        physical = rel.types[col]
        if source.kind == "oracle" and families[col] == "date":
            physical = "TIMESTAMP WITHOUT TIME ZONE"  # Oracle DATE includes a time of day.
        check_clock(physical, mode, link._calendar)
        if source.kind in ro.MYSQL and physical.upper().startswith("TIMESTAMP"):
            require(mode == "instant", "native_clock", "MySQL TIMESTAMP 须声明按实际时刻转换。")
        if source.kind in ro.POSTGRES and families[col] == "timestamp" and mode == "instant":
            require(" WITH TIME ZONE" in physical.upper() or physical.upper().startswith("TIMESTAMPTZ"),
                    "native_clock", "PostgreSQL 实际时刻需使用明确带时区的列。")
        if source.kind == "oracle":
            require(mode == "local_time", "native_clock", "此驱动无法证明 Oracle 时间戳偏移，请提供已核对的本地时刻。")
        timestamps.discard(col)

    if isinstance(link, ProbeBinding):
        require(not windowed and link.clocks.keys() == timestamps,
                "clock_required", "无窗口探针须逐列绑定投影中的原生时间戳。")
        for col, mode in link.clocks.items():
            validate_clock(col, mode)
    elif isinstance(link, FactBinding):
        # Unwindowed column projections use date_column for the first slot only.
        # A typed day, a physical timestamp or an actual window always needs its clock.
        if windowed or isinstance(link, DayBinding) or link.date_kind != "business_date" or link.date_column in timestamps:
            validate_clock(link.date_column, link.date_kind)
            if source.kind not in ro.LOCAL:
                require(families[link.date_column] != "text", "native_clock", "数据库统计窗口须使用原生日期或时间戳列。")
        if isinstance(link, DayBinding):
            require(all(rel.types[k] == v for k, v in link._physical.items() if k in required),
                    "domain_drift", "已确认字段类型与来源不一致。")
        if link.known_at_kind:
            validate_clock(link.known_at, link.known_at_kind)
    elif link.time_kind:
        for col in (link.start, link.end, link.known_at):
            validate_clock(col, link.time_kind)
    require(not timestamps, "clock_required", "每个时间戳必须有明确的转换方式与日历时区。")
    return digest([rel.schema, rel.name, rel.view, rel.quoted,
                   {c: [rel.types[c], c in rel.quoted_columns] for c in required},
                   type(link).__name__, link.wire(),
                   link._calendar.wire() if link._calendar else None])


def policies(source, rel: Relation, principal):
    """Reuse the source's policy evaluation. Bind scalar values separately from SQL."""
    for policy in rls._active_policies(source, principal):
        target = policy.table.lower()
        if target not in {"*", rel.name.lower(), f"{rel.schema}.{rel.name}".lower()}:
            require(rel.schema or target.rsplit(".", 1)[-1] != rel.name.lower(),
                    "policy_invalid", "无法判明行权限适用的命名空间。", status=403)
            continue
        require(policy.column in rel.types and "." not in policy.column
                and all(type(v) in (str, int, bool) for v in policy.allowed_values),
                "policy_invalid", "行权限的列或取值类型不明确。", status=403)
        yield policy


def _window(source, link: FactBinding, periods: tuple[Period, ...], branch: int) -> str:
    col = _format_col_ref(source, link.table, link.date_column)
    value, invalid = col, f"{col} IS NULL"
    if source.kind in ro.LOCAL:
        if link.date_kind == "business_date":
            # Retain malformed dates for fail-closed validation instead of filtering them away.
            invalid += f" OR date({col}, '+0 days') IS NOT {col}"
        else:
            value = f"tg_day_{branch}({col})"
            invalid = f"{value} IS NULL"

    def boundary(day):
        if source.kind in ro.LOCAL:
            return f"'{day.isoformat()}'"
        if link.date_kind == "business_date":
            return f"DATE '{day.isoformat()}'"
        edge = cut(day, link._calendar)
        if link.date_kind == "instant":
            edge = edge.astimezone(UTC)
            if source.kind in ro.POSTGRES:
                return f"TIMESTAMP WITH TIME ZONE '{edge.isoformat(' ')}'"
        return f"TIMESTAMP '{edge.replace(tzinfo=None).isoformat(' ')}'"

    if link.date_kind != "business_date":
        for period in periods:
            resolve(period, link._calendar)
    spans = [f"({value} >= {boundary(p.start)} AND {value} < {boundary(p.end)})" for p in periods]
    within = "(" + " OR ".join([*spans, invalid]) + ")"
    if not link.key or isinstance(link, DayBinding):
        return within
    # A global key may move across periods. Seed by either endpoint, then return
    # all versions of those keys in the SAME statement, including cancellations.
    keys = ", ".join(_format_col_ref(source, link.table, k) for k in link.key)
    table = _format_table_ref(source, link.table)
    # Keep the direct window term as well: SQL IN would discard a NULL key.
    return f"({within} OR ({keys}) IN (SELECT {keys} FROM {table} WHERE {within}))"


@dataclass(frozen=True)
class Projection:
    sql: str
    layout: Json
    params: Json
    relations: dict[str, Relation]


def compile_bound(source, branches: dict[str, Link], periods: tuple[Period, ...], principal) -> Projection:
    require(source.kind in ro.SUPPORTED, "readonly_unavailable", "此方言的只读能力未经确认。")
    slots = [(name, col) for name, link in branches.items() for col in columns(link)]
    require(0 < len(slots) <= 800, "projection_width", "投影字段超出限制。")
    parts, layout, params = [], {}, {}
    relations = {key: relation(source.schema_cache, source, link) for key, link in branches.items()}
    for branch_id, (key, link) in enumerate(branches.items()):
        rel = relations[key]
        projected = [f"{branch_id} AS tg_branch"]
        layout[branch_id] = (key, {})
        for i, (branch, col) in enumerate(slots, 1):
            field = "NULL"
            if key == branch:
                field = _format_col_ref(source, link.table, col)
                layout[branch_id][1][col] = i
            elif source.kind in ro.POSTGRES:
                # PostgreSQL may infer TEXT for two leading untyped NULLs in a UNION.
                # Only allowlisted, complete physical declarations may appear here.
                physical = " ".join(relations[branch].types[col].upper().split())
                storage(physical)
                field = f"CAST(NULL AS {physical})"
            projected.append(f"{field} AS tg_{i}")
        statement = f"SELECT {', '.join(projected)} FROM {_format_table_ref(source, link.table)}"
        filters = []
        if periods and isinstance(link, FactBinding):
            filters.append(_window(source, link, periods, branch_id))
        for policy in policies(source, rel, principal):
            names = []
            for value in policy.allowed_values:
                token = f"r{len(params)}"
                params[token] = value
                names.append(":" + token)
            col = _format_col_ref(source, link.table, policy.column)
            filters.append(f"{col} IN ({', '.join(names)})" if names else "1 = 0")
        if filters:
            statement += " WHERE " + " AND ".join(filters)
        parts.append(statement)
    sql = guard.check(" UNION ALL ".join(parts), readonly=True, dialect=source.kind)
    return Projection(sql, layout, params, relations)
