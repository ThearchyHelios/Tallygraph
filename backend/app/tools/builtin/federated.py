"""内置工具 db_federated_query：跨数据源安全只读联邦关联查询。"""
from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from app.data import table_versions
from app.data.engine import masked_columns, query_timeout, run_query
from app.data.federated import FEDERATED_MAX_ROWS, FederatedEngine, FederatedError, FederatedTable, alias_problem
from app.data.guard import QueryLimits, SqlRejected, check, first_verb
from app.db.base import SessionLocal
from app.db.models import DataSource
from app.tools.registry import ToolContext, Versions, register

_FEDERATED_INPUT_BYTES = 64 * 1024 * 1024


class FederatedInputItem(BaseModel):
    alias: str = Field(description="联邦查询中引用的表别名，如 t1、targets")
    datasource: str = Field(description="数据源名称或 ID，如 pg_prod 或本地上传表格名称")
    sql: str = Field(description="在该数据源上执行的只读 SELECT 查询（单路上限 50000 行）")


class FederatedQueryArgs(BaseModel):
    inputs: list[FederatedInputItem] = Field(
        min_length=1,
        max_length=16,
        description="各数据源子查询列表，每项指定 alias、datasource 与只读 sql",
    )
    join_sql: str = Field(description="基于各路 alias 执行关联或聚合分析的只读 SELECT 语句")
    limit: int | None = Field(default=None, ge=1, le=10000, description="联邦查询最终返回的最大行数")


async def _resolve_datasource(ds_ref: str, ctx: ToolContext) -> tuple[DataSource, Any]:
    """按名称或 ID 查找数据源并解析上传快照或记录表视图，返回 (原始登记行, 可查询源视图)。"""
    async with SessionLocal() as session:
        stmt = select(DataSource).where(or_(DataSource.name == ds_ref, DataSource.id == ds_ref))
        row = (await session.execute(stmt)).scalars().first()
        if row is None:
            raise FederatedError(f"找不到数据源「{ds_ref}」")
        opts = row.options or {}
        origin = opts.get("origin")
        if origin == "upload":
            pins = ctx.data_versions if isinstance(ctx.data_versions, dict) else None
            pinned_entry = pins.get(row.id) if pins else None
            pinned_sid = pinned_entry.get("snapshot") if isinstance(pinned_entry, dict) else None
            view = await table_versions.resolve_source(session, row, pinned=pinned_sid)
            return row, view
        if origin == "records":
            from app.records import views as records_views

            pins = ctx.data_versions if isinstance(ctx.data_versions, dict) else None
            entry = pins.get(row.id) if pins else None
            if ctx.data_versions is Versions.UNSET and ctx.run_id and entry is None:
                view = await records_views.resolve(session, row)
            else:
                view = await records_views.resolve(session, row, entry if isinstance(entry, dict) else None)
            return row, view
        return row, row


async def _scrub_masked_columns(
    payload: dict[str, Any],
    mask_cols: list[str],
    source: Any,
) -> tuple[list[list[Any]], list[str]]:
    """对结果集中命中 masked_columns（含 SQL 派生列）的单元格统一脱敏为 '***'。"""
    columns: list[str] = list(payload.get("columns") or [])
    rows: list[list[Any]] = [list(r) for r in (payload.get("rows") or [])]
    if not mask_cols or not columns:
        return rows, []

    mask_lower = {c.lower() for c in mask_cols}
    masked_indices: set[int] = {
        idx for idx, col in enumerate(columns) if col.lower() in mask_lower
    }

    # 进一步识别经 AS 别名或表达式派生的遮罩列
    try:
        from app.engine.masking import mask_query_result

        done = await asyncio.to_thread(
            mask_query_result,
            payload,
            mask_cols,
            getattr(source, "kind", "sqlite"),
            None,
            schema=getattr(source, "schema_cache", None),
        )
        if done.whole:
            masked_indices = set(range(len(columns)))
        elif done.columns:
            derived_lower = {c.lower() for c in done.columns}
            for idx, col in enumerate(columns):
                if col.lower() in derived_lower:
                    masked_indices.add(idx)
    except Exception:  # noqa: BLE001
        pass

    if not masked_indices:
        return rows, []

    scrubbed_rows = [
        ["***" if idx in masked_indices else val for idx, val in enumerate(row)]
        for row in rows
    ]
    matched_names = [columns[idx] for idx in sorted(masked_indices)]
    return scrubbed_rows, matched_names


@register(
    name="db_federated_query",
    category="数据",
    description=(
        "跨多个数据源执行只读联邦 SQL 关联查询（支持 PostgreSQL、MySQL、StarRocks、Doris、Oracle、"
        "SQLite、Parquet 及本地上传 Excel 表格跨源 JOIN 与窗口聚合）。每路子查询最多拉取 50000 行。"
    ),
    args_schema=FederatedQueryArgs,
)
async def db_federated_query(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    args = FederatedQueryArgs(**kwargs)

    seen_aliases: set[str] = set()
    for item in args.inputs:
        if reason := alias_problem(item.alias):
            return {"error": f"输入别名「{item.alias}」无效：{reason}"}
        low = item.alias.lower()
        if low in seen_aliases:
            return {"error": f"输入别名「{item.alias}」重复"}
        seen_aliases.add(low)

    # 先校验关联 SQL 的只读合法性，避免无谓拉取上游数据
    try:
        checked_join = check(args.join_sql, readonly=True, source_name="跨源联邦查询", dialect="sqlite")
        if first_verb(checked_join, dialect="sqlite") not in ("select", "with"):
            return {"error": "SQL 被拒绝：跨源联邦查询只允许 SELECT 语句"}
    except SqlRejected as exc:
        return {"error": f"SQL 被拒绝：{exc}"}

    fed_tables: list[FederatedTable] = []
    source_summaries: list[dict[str, Any]] = []

    for item in args.inputs:
        try:
            raw_row, source = await _resolve_datasource(item.datasource, ctx)
        except Exception as exc:  # noqa: BLE001
            return {"error": f"数据源「{item.datasource}」不可用：{exc}"}

        dialect = (getattr(source, "kind", None) or "sqlite").lower()
        try:
            stmt = check(item.sql, readonly=True, source_name=source.name, dialect=dialect)
            if first_verb(stmt, dialect=dialect) not in ("select", "with"):
                return {"error": f"输入「{item.alias}」被拒绝：跨源联邦子查询只允许 SELECT 语句"}
        except SqlRejected as exc:
            return {"error": f"输入「{item.alias}」SQL 被拒绝：{exc}"}

        in_limits = QueryLimits(
            max_rows=FEDERATED_MAX_ROWS,
            max_bytes=_FEDERATED_INPUT_BYTES,
            timeout_seconds=query_timeout(source),
        )
        try:
            res = await run_query(source, item.sql, limits=in_limits)
        except SqlRejected as exc:
            return {"error": f"输入「{item.alias}」SQL 被拒绝：{exc}"}
        except Exception as exc:  # noqa: BLE001
            return {"error": f"输入「{item.alias}」（数据源「{source.name}」）查询失败：{exc}"}

        payload = res.to_payload()
        payload["sql"] = item.sql
        mask_cols = masked_columns(getattr(raw_row, "options", None))
        scrubbed_rows, masked_hit = await _scrub_masked_columns(payload, mask_cols, source)

        fed_tables.append(
            FederatedTable(
                alias=item.alias,
                columns=list(res.columns),
                rows=scrubbed_rows,
                column_types=dict(res.column_types or {}),
                source=source.name,
            )
        )
        entry_meta: dict[str, Any] = {
            "alias": item.alias,
            "datasource": source.name,
            "row_count": len(scrubbed_rows),
            "truncated": res.truncated,
        }
        if masked_hit:
            entry_meta["masked_columns"] = masked_hit
        source_summaries.append(entry_meta)

    out_limits = QueryLimits(
        **({"max_rows": int(args.limit)} if args.limit else {}),
    )
    engine = FederatedEngine()
    try:
        fed_result = await engine.run(fed_tables, args.join_sql, limits=out_limits)
    except (FederatedError, SqlRejected) as exc:
        return {"error": f"联邦关联查询被拒绝：{exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"联邦关联查询失败：{exc}"}

    out = fed_result.to_payload()
    out["inputs"] = source_summaries
    return out
