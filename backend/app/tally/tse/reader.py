"""Compile typed projections and execute through the host's guarded read-only engine.

A single statement per source reads both endpoints and all its facts. Disjoint slots
in the UNION keep driver types (especially DECIMAL) and avoid fact-to-fact joins.
The actual statement, principal domain and snapshot vector are sealed at dispatch.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any, Iterable, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.data import catalog, engine, rls, table_versions
from app.data.guard import QueryLimits
from app.data.names import name_key
from app.data.semantic_metrics import _format_col_ref, _format_table_ref
from app.db.base import new_id
from app.db.models import DataSource, SourceSnapshot

from ..contracts import Json, Period, Refusal, digest, require
from ..tsm.binding import EvidenceBinding, FactBinding, Tables

Link = FactBinding | EvidenceBinding


def columns(link: Link) -> list[str]:
    if isinstance(link, EvidenceBinding):
        names = [link.event_id, link.subject, link.start, link.end, link.status, link.known_at, link.origin, link.asset,
                 link.revision, link.cancelled]
    else:
        names = [link.date_column, *link.key, link.revision, link.tie_breaker, link.cancelled, link.known_at,
                 *(r.column for r in link.roles.values()), *(r.parent_column for r in link.roles.values()),
                 *link.fields.values(), *(p.column for p in link.predicates)]
    return sorted({c for c in names if c})


def source_identity(source: DataSource) -> str:
    # No credentials in release definitions or receipts.
    return digest([source.id, source.kind, source.origin, source.host, source.port, source.username,
                   source.database if source.origin != "upload" else "", source.options or {}])


def domain(source: DataSource, principal: Any) -> str:
    return digest([source_identity(source), rls.rls_cache_tag(source, principal)])


def by_source(links: dict[str, Link]) -> dict[str, dict[str, Link]]:
    out = defaultdict(dict)
    for name, item in links.items():
        out[item.source_id][name] = item
    return dict(out)


def verify_schema(schema: Json, source: DataSource, link: Link) -> str:
    table = catalog.resolve_table_name(schema, link.table)
    require(table and table in schema.get("tables", {}), "table_missing",
            "数据目录没有对应表。请先同步结构并核对绑定。")
    metadata = schema["tables"][table]
    available = {str(c["name"]): str(c.get("type", "")) for c in metadata.get("columns", []) if c.get("name")}
    masked = {name_key(c.split(".")[-1]) for c in engine.masked_columns(source.options)}
    required = columns(link)
    require(set(required) <= available.keys(), "source_columns", "所需字段不在已同步的来源结构中，请核对绑定和大小写。")
    require(not any(name_key(c) in masked for c in required), "masked_input", "当前实现需使用受遮罩保护的字段。")
    return digest([table, metadata.get("schema"), {c: available[c] for c in required}])


async def describe_sources(session: AsyncSession, links: dict[str, Link], principal: Any,
                           *, pins: dict[str, str] | None = None) -> Json:
    """Only host metadata. No opening customer databases during describe/bind/plan."""
    vector = {}
    for source_id, branches in by_source(links).items():
        row = await session.get(DataSource, source_id, populate_existing=True)
        require(row and row.enabled and row.readonly and row.origin in {"manual", "upload"},
                "source_unavailable", "需要已启用的只读数据库或版本化上传源。")
        fixed = {l.snapshot_id for l in branches.values() if l.snapshot_id}
        if pins and source_id in pins:
            fixed.add(pins[source_id])
        require(len(fixed) <= 1, "version_conflict", "同一来源不能混用不同快照。")
        snapshot_id = next(iter(fixed), None) or row.current_snapshot_id
        schema = row.schema_cache or {}
        sha = None
        if row.origin == "upload":
            snap = await session.get(SourceSnapshot, snapshot_id, populate_existing=True) if snapshot_id else None
            require(snap and snap.source_id == row.id and not snap.retired_at and snap.db_sha256,
                    "snapshot_expired", "指定的来源快照不存在或留存已到期。")
            schema, sha = snap.schema_cache or {}, snap.db_sha256
        else:
            require(not snapshot_id, "unversioned_source", "手工连接不能指定上传快照。")
        schemas = {}
        for name, link in branches.items():
            if link.revision and rls.has_rls_policies(row):
                # An ordinary per-row predicate cannot attest visibility of a full revision chain.
                raise Refusal("revision_visibility", "行权限下不能证明完整修订链。请绑定获批的上游生效视图。")
            schemas[name] = verify_schema(schema, row, link)
        vector[source_id] = {"snapshot": snapshot_id, "sha": sha, "kind": row.kind, "schemas": schemas,
                             "source": source_identity(row), "domain": domain(row, principal)}
    return {"vector": vector, "queries": len(vector)}


async def describe_tables(session: AsyncSession, path: Tables, principal: Any, *,
                          pins: dict[str, str] | None = None) -> Json:
    result = await describe_sources(session, path.facts, principal, pins=pins)
    if len(result["vector"]) > 1:
        require(path.consistency_basis and all(v["snapshot"] for v in result["vector"].values())
                and all(f.snapshot_id for f in path.facts.values()), "unproven_consistency",
                "跨库对齐需要批准的固定快照组合及一致性依据。")
    return result


def compile_projection(source: Any, branches: dict[str, Link], periods: Iterable[Period]) -> tuple[str, Json]:
    slots = [(name, col) for name, link in branches.items() for col in columns(link)]
    require(0 < len(slots) <= 800, "projection_width", "投影字段超出限制。")
    parts, layout = [], {}
    windows = list(periods)
    for branch_id, (key, link) in enumerate(branches.items()):
        projected = [f"{branch_id} AS tg_branch"]
        layout[branch_id] = (key, {})
        for i, (branch, col) in enumerate(slots, 1):
            if key == branch:
                field = _format_col_ref(source, link.table, col)
                layout[branch_id][1][col] = i
            else:
                field = "NULL"
            projected.append(f"{field} AS tg_{i}")
        statement = f"SELECT {', '.join(projected)} FROM {_format_table_ref(source, link.table)}"
        # Only a certified business-date column on an already effective view / physical rows.
        # Revision chains, clocks and scalar filters stay in their original semantic order.
        if (windows and isinstance(link, FactBinding) and not link.key and not link.revision
                and link.date_kind == "business_date" and source.kind in {"sqlite", "mysql", "postgres"}):
            clock = _format_col_ref(source, link.table, link.date_column)
            statement += " WHERE " + " OR ".join(
                f"({clock} >= '{p.start.isoformat()}' AND {clock} < '{p.end.isoformat()}')" for p in windows)
        parts.append(statement)
    return " UNION ALL ".join(parts), layout


class Meter(Protocol):
    async def begin(self, coordinate: str, *, queries: int, request_hash: str) -> None: ...
    async def received(self, coordinate: str, *, queries: int, rows: int, evidence: Json) -> None: ...


async def read(session: AsyncSession, links: dict[str, Link], vector: Json, principal: Any,
               *, periods: Iterable[Period], row_budget: int, timeout: int, action: str,
               meter: Meter, attempt: int = 1, projection=None) -> tuple[dict[str, list[Json]], list[Json]]:
    rows: dict[str, list[Json]] = {k: [] for k in links}
    receipts: list[Json] = []
    remaining = row_budget
    for sid, branches in by_source(links).items():
        expected = vector[sid]
        src = await session.get(DataSource, sid, populate_existing=True)
        require(src and src.enabled and src.readonly and domain(src, principal) == expected["domain"],
                "source_changed", "派发前数据源或访问范围发生变化，请重新规划。", status=409)
        source = await table_versions.resolve_source(session, src, expected["snapshot"])
        require({k: verify_schema(source.schema_cache, src, v) for k, v in branches.items()} == expected["schemas"],
                "schema_changed", "来源字段结构已发生变化。")
        if projection is not None:
            # Validate the complete pinned binding above, then read just its requested subset.
            projected = {k: projection[k] for k in branches}
            require(all(link.model_copy(update={"fields": branches[k].fields}) == branches[k]
                        and set(columns(link)) <= set(columns(branches[k])) for k, link in projected.items()),
                    "projection", "执行投影超出已授权的字段与身份。")
            branches = projected
        sql, layout = compile_projection(source, branches, periods)
        started, query_id = datetime.now(UTC), new_id()
        require(remaining > 0, "row_budget", "行数预算不足。")
        limits = QueryLimits(max_rows=remaining, max_bytes=32_000_000,
                             timeout_seconds=min(timeout, engine.query_timeout(source)))
        await meter.begin(query_id, queries=1, request_hash=digest([sql, expected]))
        result = await engine.run_query(source, sql, limits=limits, principal=principal)
        await meter.received(query_id, queries=1, rows=result.row_count, evidence={
            "statement_hash": digest(result.sql), "elapsed_ms": result.elapsed_ms,
            "snapshot": expected["snapshot"], "truncated": result.truncated})
        require(not result.truncated, "truncated", "受管查询结果被截断，不能用局部数据代替完整总体。")
        remaining -= result.row_count
        require(len(result.columns) == 1 + sum(len(columns(link)) for link in branches.values()),
                "invalid_shape", "返回列数与编译计划不一致。")
        for i, raw in enumerate(result.rows):
            name, positions = layout[int(raw[0])]
            row = {k: raw[j] for k, j in positions.items()}
            rows[name].append({"row": row, "query_id": query_id, "index": i})
        # Seal the same plain JSON that will be read back from the event ledger.
        # Keep integer branch keys only for the in-memory row decoder above.
        receipt_layout = {str(index): [name, positions] for index, (name, positions) in layout.items()}
        receipts.append({"execution_id": action, "query_id": query_id, "attempt": attempt, "source_id": sid,
                         "node": "projection", "started": started.isoformat(), "ended": datetime.now(UTC).isoformat(),
                         "elapsed_ms": result.elapsed_ms, "row_count": result.row_count, "truncated": result.truncated,
                         "snapshot": expected["snapshot"], "domain": expected["domain"],
                         "statement_hash": digest(result.sql), "compiled_hash": digest(sql),
                         "columns": result.columns, "content": digest(result.rows), "layout": receipt_layout})
    return rows, receipts
