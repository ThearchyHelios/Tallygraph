"""Compile typed projections and execute through the host's guarded read-only engine.

A single statement per source reads both endpoints and all its facts. Disjoint slots
in the UNION keep driver types (especially DECIMAL) and avoid fact-to-fact joins.
The actual statement, principal domain and snapshot vector are sealed at dispatch.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Iterable, Protocol

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.data import engine, rls, table_versions, tally_readonly as ro
from app.data.guard import QueryLimits
from app.db.base import new_id
from app.db.models import DataSource, SourceSnapshot

from ..contracts import Json, Period, Refusal, digest, require
from ..tsm.binding import Calendar, DayBinding, Tables
from . import database, projection as sql_plan
from .calendar import locate
from .projection import Link, check_source, verify_schema


def columns(link: Link) -> list[str]:
    return sql_plan.columns(link)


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


async def describe_sources(session: AsyncSession, links: dict[str, Link], principal: Any,
                           *, pins: dict[str, str] | None = None, windowed: bool = False) -> Json:
    """Only host metadata. No opening customer databases during describe/bind/plan."""
    vector = {}
    for source_id, branches in by_source(links).items():
        row = await session.get(DataSource, source_id, populate_existing=True)
        require(row and row.enabled and row.readonly and row.origin in {"manual", "upload"},
                "source_unavailable", "需要已启用的只读数据库或版本化上传源。")
        check_source(row, principal)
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
        schemas, day_tables = {}, set()
        for name, link in branches.items():
            schemas[name] = verify_schema(schema, row, link, windowed=windowed)
            if isinstance(link, DayBinding):
                table = sql_plan.relation(schema, row, link)
                identity = (table.schema, table.name)
                require(identity not in day_tables, "no_control", "应报清单与实收明细不能指向同一张表。")
                day_tables.add(identity)
        vector[source_id] = {"snapshot": snapshot_id, "sha": sha, "kind": row.kind, "schemas": schemas,
                             "source": source_identity(row), "domain": domain(row, principal)}
    return {"vector": vector, "queries": len(vector)}


async def describe_tables(session: AsyncSession, path: Tables, principal: Any, *,
                          pins: dict[str, str] | None = None) -> Json:
    result = await describe_sources(session, path.facts, principal, pins=pins, windowed=True)
    if len(result["vector"]) > 1:
        require(path.consistency_basis and all(v["snapshot"] for v in result["vector"].values())
                and all(f.snapshot_id for f in path.facts.values()), "unproven_consistency",
                "跨库对齐需要批准的固定快照组合及一致性依据。")
    return result


def compile_projection(source: Any, branches: dict[str, Link], periods: Iterable[Period]) -> tuple[str, Json]:
    """Inspect the structural projection. Execution compiles it with the current principal."""
    require(not rls.has_rls_policies(source), "principal_required", "行权限投影必须绑定读取主体。")
    periods = tuple(periods)
    for link in branches.values():
        verify_schema(source.schema_cache, source, link, windowed=bool(periods))
    plan = sql_plan.compile_bound(source, branches, periods, None)
    return plan.sql, plan.layout


def _project(branches, expected, projection, periods):
    selected = expected.get("selection")
    if selected is not None:
        require(selected["periods"] == [p.wire() for p in periods] and selected["roles"].keys() == branches.keys(),
                "projection_changed", "派发期间或读取分支与计划不同。")
    if projection is not None:
        # The host may drop unused axes. No changes to key, clock, mapping, or predicates.
        result = {k: projection[k] for k in branches}
        require(all(isinstance(link, DayBinding) and link.model_copy(update={"fields": branches[k].fields}) == branches[k]
                    and set(link.fields.values()) <= set(branches[k].fields.values()) for k, link in result.items()),
                "projection", "执行投影超出已授权的字段与身份。")
    elif selected is not None:
        result = {k: link.model_copy(update={
            "roles": {r: link.roles[r] for r in selected["roles"][k]}
        }) for k, link in branches.items()}
    else:
        result = branches
    if selected is not None:
        require(selected["columns"] == {k: digest(columns(v)) for k, v in result.items()},
                "projection_changed", "实读字段与批准计划不同。")
    return result


def _windows(branches, rows, periods):
    proof = {}
    for name, link in branches.items():
        if not isinstance(link, DayBinding):
            continue
        calendar = link._calendar or Calendar()
        dated = [(locate(i["row"][link.date_column], link.date_kind, calendar)[0], i) for i in rows[name]]
        proof[name] = {digest([p.start.isoformat(), p.end.isoformat()]): digest(
            [[i["index"], i["row"]] for day, i in dated if p.start <= day < p.end]) for p in periods}
    return proof


class Meter(Protocol):
    async def begin(self, coordinate: str, *, queries: int, request_hash: str) -> None: ...
    async def received(self, coordinate: str, *, queries: int, rows: int, evidence: Json) -> None: ...


async def read(session: AsyncSession, links: dict[str, Link], vector: Json, principal: Any,
               *, periods: Iterable[Period], row_budget: int, timeout: int, action: str,
               meter: Meter, attempt: int = 1, projection=None) -> tuple[dict[str, list[Json]], list[Json]]:
    periods = tuple(periods)
    require(links and set(vector) == set(by_source(links)) and type(timeout) in (int, float)
            and 0 < timeout <= 300 and type(row_budget) is int and 0 < row_budget <= 250000
            and all(isinstance(p, Period) for p in periods),
            "read_plan", "来源、时限或行数上限与读取契约不一致。")

    async def resolve(sid, branches):
        expected = vector[sid]
        src = await session.get(DataSource, sid, populate_existing=True)
        require(src and src.enabled and src.readonly and domain(src, principal) == expected["domain"],
                "source_changed", "派发前数据源或访问范围发生变化，请重新规划。", status=409)
        check_source(src, principal)
        require(expected["source"] == source_identity(src) and expected["kind"] == src.kind
                and all(not v.snapshot_id or v.snapshot_id == expected["snapshot"] for v in branches.values()),
                "source_changed", "来源或固定版本与批准计划不同。")
        if src.origin == "manual" and src.kind in ro.LOCAL:
            require(not table_versions.under_uploads(src.database) and not table_versions.reaches_app_files(src.database),
                    "source_permission", "手工来源不能指向受管版本或应用库。", status=403)
        if src.origin == "upload":
            require(expected["snapshot"] and expected["sha"], "snapshot_expired", "不能读取未固定的上传版本。")
        else:
            require(not expected["snapshot"] and not expected["sha"], "unversioned_source", "手工来源不能指定上传快照。")
        try:
            source = await table_versions.resolve_source(session, src, expected["snapshot"])
        except table_versions.SnapshotMissing:
            raise Refusal("snapshot_expired", "指定来源版本不可用。") from None
        require(getattr(source, "expected_sha256", None) == expected["sha"],
                "snapshot_changed", "实读快照与批准内容不同。")
        require({k: verify_schema(source.schema_cache, src, v, windowed=bool(periods))
                 for k, v in branches.items()} == expected["schemas"],
                "schema_changed", "来源字段结构已发生变化。")
        return source

    # A study's fact, optional roster and optional dated totals are DayBindings.
    # Source IDs alone cannot establish independence across aliases or sockets.
    daily = [link for link in links.values() if isinstance(link, DayBinding)]
    groups = by_source(links)
    sources = {}
    if len(daily) > 1:
        for link in daily:
            if link.source_id not in sources:
                sources[link.source_id] = await resolve(link.source_id, groups[link.source_id])
    async with database.independent_sessions(sources, daily, timeout) as checked:
        return await _consume(session, groups, vector, principal, periods, row_budget, timeout,
                              action, meter, attempt, projection, resolve, checked)


async def _consume(session, groups, vector, principal, periods, row_budget, timeout,
                   action, meter, attempt, projection, resolve, checked):
    rows: dict[str, list[Json]] = {k: [] for group in groups.values() for k in group}
    receipts: list[Json] = []
    remaining = row_budget
    for sid, branches in groups.items():
        expected = vector[sid]
        source = checked[sid].source if sid in checked else await resolve(sid, branches)
        approved = branches
        branches = _project(approved, expected, projection, periods)
        compiled = sql_plan.compile_bound(source, branches, periods, principal)
        sql, layout = compiled.sql, compiled.layout
        statement = digest([sql, compiled.params])
        started, query_id = datetime.now(UTC), new_id()
        require(remaining > 0, "row_budget", "行数预算不足。")
        limits = QueryLimits(max_rows=remaining, max_bytes=32_000_000,
                             timeout_seconds=min(timeout, engine.query_timeout(source)))
        await meter.begin(query_id, queries=1, request_hash=digest([statement, expected]))
        # begin() checkpoints the action and may release its transaction. Refresh
        # the source again before consuming the business projection.
        current = await session.get(DataSource, sid, populate_existing=True)
        require(current and current.enabled and current.readonly and domain(current, principal) == expected["domain"],
                "source_changed", "派发时来源或权限已改变。", status=409)
        if expected["snapshot"]:
            snapshot = await session.get(SourceSnapshot, expected["snapshot"], populate_existing=True)
            require(snapshot and not snapshot.retired_at and snapshot.source_id == sid
                    and snapshot.db_sha256 == expected["sha"] and snapshot.db_path == source.database,
                    "snapshot_changed", "派发时固定版本已改变。", status=409)
        live_schema = snapshot.schema_cache if expected["snapshot"] else current.schema_cache
        require({k: verify_schema(live_schema, current, v, windowed=bool(periods))
                 for k, v in approved.items()} == expected["schemas"],
                "schema_changed", "派发时的字段或绑定已改变。", status=409)
        result = await database.execute(source, branches, periods, principal, limits, statement,
                                        **({"session": checked[sid]} if sid in checked else {}))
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
                         "columns": result.columns, "content": digest(result.rows), "layout": receipt_layout,
                         "windows": _windows(branches, rows, periods)})
    return rows, receipts


@dataclass
class RowBudget:
    """Optional ceiling shared by all business reads, including simultaneous roster cursors."""

    remaining: int | None = None

    def take(self):
        if self.remaining is not None:
            require(self.remaining > 0, "row_budget", "核验与计算超过行数预算。")
            self.remaining -= 1


class _CountedCursor:
    """Count the rows actually streamed, without materializing a second copy."""
    def __init__(self, cursor, receipt, budget):
        self.cursor, self.receipt, self.budget = cursor, receipt, budget

    async def one(self):
        row = await self.cursor.one()
        self.receipt["rows"] += 1
        self.budget.take()
        return row

    async def __aiter__(self):
        # Use a fixed fetch size for server cursors and SQLite alike.
        async for row in self.cursor.yield_per(512):
            self.receipt["rows"] += 1
            self.budget.take()
            yield row


class V2Dispatch:
    """Meter business statements, including proof inputs, without buffering detail results."""

    def __init__(self, batches, query_budget, function_failures=None, *, meter: Meter | None = None,
                 row_budget: RowBudget | None = None, knowledge_cutoff=None):
        self.batches = batches
        self.knowledge_cutoff = knowledge_cutoff or datetime.now(UTC)
        self.row_budget = row_budget or RowBudget()
        self.function_failures = function_failures or {}
        self.query_budget = query_budget
        self.reads = []
        self.raw_counts = {}
        self.proof_inputs = {}
        self.fact_id = None
        self.meter = meter
        self.open_cursors = 0

    @asynccontextmanager
    async def stream(self, statement):
        require(len(self.reads) < self.query_budget, "query_budget", "核验与计算超过查询预算。")
        # A streaming L3 anti-join holds two ordered cursors simultaneously.
        # Reserve their shared ceiling once and settle both physical receipts.
        start = len(self.reads)
        charge = self.meter and not self.open_cursors
        if charge:
            uid = new_id()
            await self.meter.begin(uid, queries=self.query_budget - start, request_hash=statement.statement_digest)
        receipt = {"source_id": statement.source_id, "nodes": statement.node_ids,
                   "statement_digest": statement.statement_digest, "rows": 0}
        if self.fact_id is not None:
            receipt["fact_id"] = self.fact_id
        self.reads.append(receipt)
        self.open_cursors += 1
        confirmed = False
        try:
            async with engine.stream_tally_query(self.batches[statement.source_id], statement) as cursor:
                try:
                    yield _CountedCursor(cursor, receipt, self.row_budget)
                except Refusal:
                    # A proof can fail after receiving rows. Charge this read
                    # even though there will be no publishable result.
                    confirmed = True
                    # AsyncConnection.stream closes the cursor on normal exit.
                    # An early refusal must also release SQLite's read lock and
                    # finish MySQL's unbuffered result before rollback.
                    await cursor.close()
                    raise
            confirmed = True
        except SQLAlchemyError:
            # SQLite replaces UDF exceptions with a generic OperationalError.
            # Restore the domain refusal here so failed proofs still get receipts.
            if errors := self.function_failures.get(statement.source_id):
                confirmed = True
                raise errors[0] from None
            raise
        finally:
            self.open_cursors -= 1
            if charge and confirmed:
                reads = self.reads[start:]
                await self.meter.received(uid, queries=len(reads), rows=sum(r["rows"] for r in reads),
                                          evidence={"statements": reads})
