"""可观测性管理员接口：OpenTelemetry 追踪导出与 Prometheus 指标暴露。

- `GET /api/telemetry/traces`：返回 OTLP 兼容 JSON Spans 列表，支持按 `run_id` 过滤与条数限制；
- `GET /api/telemetry/metrics`：输出标准 Prometheus `text/plain; version=0.0.4` 指标文本
  （运行总数、LLM token 消耗、估算成本 USD、SQL 执行耗时直方图计数）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Response
from sqlalchemy import func, select

from app.api.deps import ensure_role, require_role
from app.core.telemetry import collector, render_prometheus_metrics
from app.db.base import SessionLocal
from app.db.models import Run
from app.providers.catalog import estimate_cost

router = APIRouter(
    prefix="/api/telemetry",
    tags=["telemetry"],
)


@router.get("/traces")
async def get_telemetry_traces(
    run_id: str | None = Query(default=None, description="按运行编号过滤 Span"),
    limit: int = Query(default=200, ge=1, le=2000, description="最多返回的 Span 条数"),
) -> dict[str, Any]:
    """返回内存中保留的 OTLP 兼容 JSON Spans 列表（管理员专用）。"""
    ensure_role("admin")
    return collector.export_otlp(run_id=run_id, limit=limit)


async def _load_db_aggregates() -> tuple[
    dict[tuple[str, str], int],
    dict[tuple[str, str, str], int],
    dict[tuple[str, str], float],
]:
    db_runs: dict[tuple[str, str], int] = {}
    db_tokens: dict[tuple[str, str, str], int] = {}
    db_cost: dict[tuple[str, str], float] = {}
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(Run.status, Run.run_class, func.count()).group_by(Run.status, Run.run_class)
            )
        ).all()
        for status, run_class, cnt in rows:
            db_runs[(str(status or "unknown"), str(run_class or "exploratory"))] = int(cnt or 0)

        usage_rows = (
            await session.execute(select(Run.usage).where(Run.usage.is_not(None)).limit(5000))
        ).scalars()
        for usage in usage_rows:
            if not isinstance(usage, dict):
                continue
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            if in_tok <= 0 and out_tok <= 0:
                continue
            by_model = usage.get("by_model")
            if isinstance(by_model, dict) and by_model:
                for model_name, m_usage in by_model.items():
                    if not isinstance(m_usage, dict):
                        continue
                    m_in = int(m_usage.get("input_tokens") or 0)
                    m_out = int(m_usage.get("output_tokens") or 0)
                    sys_name = str(m_usage.get("provider") or "llm")
                    mod = str(model_name or "unknown")
                    db_tokens[("input", sys_name, mod)] = db_tokens.get(("input", sys_name, mod), 0) + m_in
                    db_tokens[("output", sys_name, mod)] = db_tokens.get(("output", sys_name, mod), 0) + m_out
                    est = m_usage.get("cost_usd")
                    if est is None:
                        est = estimate_cost(mod, m_in, m_out) or 0.0
                    db_cost[(sys_name, mod)] = db_cost.get((sys_name, mod), 0.0) + float(est or 0.0)
            else:
                mod = str(usage.get("model") or "aggregate")
                sys_name = str(usage.get("provider") or "llm")
                db_tokens[("input", sys_name, mod)] = db_tokens.get(("input", sys_name, mod), 0) + in_tok
                db_tokens[("output", sys_name, mod)] = db_tokens.get(("output", sys_name, mod), 0) + out_tok
                est = usage.get("cost_usd")
                if est is None:
                    est = estimate_cost(mod, in_tok, out_tok) or 0.0
                db_cost[(sys_name, mod)] = db_cost.get((sys_name, mod), 0.0) + float(est or 0.0)
    return db_runs, db_tokens, db_cost


@router.get("/metrics")
async def get_telemetry_metrics() -> Response:
    """导出标准 Prometheus `text/plain; version=0.0.4` 指标文本（管理员专用）。"""
    ensure_role("admin")
    db_runs, db_tokens, db_cost = await _load_db_aggregates()
    payload = render_prometheus_metrics(
        db_runs=db_runs,
        db_tokens=db_tokens,
        db_cost_usd=db_cost,
    )
    return Response(
        content=payload,
        media_type="text/plain; version=0.0.4; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
