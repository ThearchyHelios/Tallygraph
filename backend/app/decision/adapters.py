"""AgentLab 主平台决策端口适配器。

集中承载全部 `app.*` 依赖，通过 `DecisionPorts` 注入纯内核 `agentlab_harness.decision`：
- `PlatformFactSource`：语义指标、数据源 SQL、数据目录、实体约束、口径工作流与问数轮次；
- `PlatformCatalogPort`：带权限隔离的指标与实体目录；
- `PlatformLLMPort`：复用 `app.providers.factory` + 128K `wrap_budget_fallback`；
- `PlatformJobRunner`：复用主平台 `app.core.bg_jobs.platform_jobs`；
- `PlatformApprovalPort`：审批待办 `Task`、证据封存 `artifact_store` 与可选能力写回 `ActionRecord`。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import select

from agentlab_harness.decision.ports import (
    DecisionPorts,
    EntityInfo,
    GroundingPayload,
    MetricInfo,
    TableSample,
    TurnContext,
)
from agentlab_harness.decision.schema import utc_iso
from agentlab_harness.decision.semantics import classify_metric_decisionability
from app.decision.repository import DatabaseDecisionRepository
from app.decision.turn_context import _numeric_stats, _safe_float, describe_turn_context

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.S | re.I)


def _hash_payload(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _coerce_scalar(val: Any) -> Any:
    if isinstance(val, bool) or val is None:
        return val
    if isinstance(val, (int, float)):
        return val
    s = str(val).strip()
    if not s:
        return s
    try:
        f = float(s)
        if f.is_integer() and "." not in s:
            return int(f)
        return f
    except ValueError:
        return val


def _extract_message_text(resp: Any) -> str:
    raw = getattr(resp, "content", resp)
    if isinstance(raw, list):
        parts: list[str] = []
        for blk in raw:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, Mapping) and blk.get("type") in (None, "text") and blk.get("text"):
                parts.append(str(blk["text"]))
        text = "\n".join(parts)
    else:
        text = raw if isinstance(raw, str) else str(raw or "")
    return _THINK_TAG_RE.sub("", text).strip()


def _extract_json_block(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    candidate = fenced.group(1) if fenced else raw
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _pick_primary_column(
    col_stats: dict[str, dict[str, Any]],
    *,
    cat_entry: dict[str, Any] | None = None,
) -> tuple[str | None, str, str, bool]:
    """结合数据目录说明选出代表性数值列（不含演示数据集专有列名）。"""
    if not col_stats:
        return None, "", "", True
    cols_meta = (cat_entry or {}).get("columns") if isinstance(cat_entry, Mapping) else {}
    if not isinstance(cols_meta, Mapping):
        cols_meta = {}

    best_col: str | None = None
    best_score = -10_000.0
    best_label = ""
    best_unit = ""
    best_is_additive = True

    for cname, st in col_stats.items():
        clow = cname.lower()
        if clow.endswith(("id", "_id", "code", "year", "month", "day", "week", "flag", "status")):
            continue
        if st.get("max", 0) <= 0:
            continue
        cinfo = cols_meta.get(cname) if isinstance(cols_meta.get(cname), Mapping) else {}
        desc_obj = cinfo.get("description") if isinstance(cinfo, Mapping) else None
        desc_txt = str(desc_obj.get("value") if isinstance(desc_obj, Mapping) else (desc_obj or "")).strip()
        measure_obj = cinfo.get("measure") if isinstance(cinfo, Mapping) else None
        measure_val = str(measure_obj.get("value") if isinstance(measure_obj, Mapping) else (measure_obj or "")).strip().lower()
        unit_obj = cinfo.get("unit") if isinstance(cinfo, Mapping) else None
        unit_txt = str(unit_obj.get("value") if isinstance(unit_obj, Mapping) else (unit_obj or "")).strip()

        score = 10.0
        if any(k in clow for k in ("total", "sum", "revenue", "sales", "amount", "gmv", "footfall", "visitor", "volume", "orders")):
            score += 30.0
        if "total" in clow or "合计" in desc_txt or "总" in desc_txt:
            score += 20.0
        if any(k in clow for k in ("rate", "ratio", "pct", "share", "override", "diff")):
            score -= 18.0
        score += math.log10(max(1.0, abs(float(st.get("mean") or 0.0)) + 1.0))

        is_stock = measure_val in ("stock", "snapshot", "balance", "rate", "ratio") or any(
            k in clow for k in ("rate", "ratio", "pct", "avg", "mean", "on_hand", "stock", "price")
        )
        if not unit_txt:
            if any(k in clow for k in ("rev", "sales", "amount", "cost", "profit", "price", "gmv", "cny")):
                unit_txt = "元"
            elif any(k in clow for k in ("rate", "ratio", "pct", "share")):
                unit_txt = "%"
            elif any(k in clow for k in ("footfall", "visitor", "people", "guest", "user", "customer")):
                unit_txt = "人"

        if score > best_score:
            best_score = score
            best_col = cname
            best_label = desc_txt[:24] if desc_txt else cname
            best_unit = unit_txt
            best_is_additive = not is_stock

    return best_col, best_label, best_unit, best_is_additive


class PlatformFactSource:
    """基于主平台数据源、受管语义口径、业务本体与问数轮次的事实取证实现。"""

    async def resolve(
        self,
        refs: list[str],
        *,
        fact_bindings: dict[str, str] | None = None,
        as_of_iso: str | None = None,
        principal: Any = None,
    ) -> GroundingPayload:
        from app.api import deps
        from app.core.artifact_store import load as load_artifact
        from app.data.engine import QueryLimits, masked_columns, run_query
        from app.data.entities import get_entity_by_key
        from app.data.guard import check as check_sql_guard
        from app.data.semantic_metrics import (
            authorized_metric_source_ids,
            compile_metric_sql,
            get_metric,
        )
        from app.db.base import SessionLocal
        from app.db.models import Artifact, DataSource, Run, Workflow

        now_iso = as_of_iso or utc_iso()
        out = GroundingPayload()
        pairs: list[tuple[str | None, str]] = []
        for fkey, uri in (fact_bindings or {}).items():
            if uri and str(uri).strip():
                pairs.append((str(fkey).strip(), str(uri).strip()))
        for uri in (refs or []):
            s = str(uri or "").strip()
            if s and s.lower().startswith(("metric://", "sql://", "entity://", "caliber://")):
                pairs.append((None, s))
        if not pairs:
            return out

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None

            for explicit_fact_key, uri in pairs:
                parsed = urlparse(uri)
                scheme = (parsed.scheme or "").lower()
                qs = parse_qs(parsed.query)

                if scheme == "entity":
                    ent_key = (parsed.netloc or parsed.path.lstrip("/")).strip()
                    if not ent_key:
                        continue
                    ent = await get_entity_by_key(db, ent_key)
                    if ent is None:
                        out.unresolved_refs.append({"ref": uri, "reason": f"未找到标准业务实体 `{ent_key}`"})
                        continue
                    confirmed_hard: list[str] = []
                    min_ttl: int | None = None
                    for cr in (ent.constraint_rules or []):
                        if not isinstance(cr, dict):
                            continue
                        if str(cr.get("status") or "") not in ("confirmed", "verified"):
                            continue
                        expr = str(cr.get("expression") or "").strip()
                        if expr and str(cr.get("severity") or "hard").lower() == "hard":
                            confirmed_hard.append(expr)
                        ttl_raw = cr.get("freshness_ttl_seconds")
                        if ttl_raw is not None:
                            try:
                                ttl_val = int(ttl_raw)
                                if ttl_val > 0:
                                    min_ttl = ttl_val if min_ttl is None else min(min_ttl, ttl_val)
                            except (TypeError, ValueError):
                                pass
                    for expr in confirmed_hard:
                        if expr not in out.ontology_hard_constraints:
                            out.ontology_hard_constraints.append(expr)
                    if min_ttl is not None:
                        out.ontology_freshness_ttl = (
                            min_ttl
                            if out.ontology_freshness_ttl is None
                            else min(out.ontology_freshness_ttl, min_ttl)
                        )
                    confirmed_actions: list[dict[str, Any]] = []
                    for ab in (getattr(ent, "action_bindings", None) or []):
                        if not isinstance(ab, dict):
                            continue
                        if str(ab.get("status") or "") not in ("confirmed", "verified"):
                            continue
                        cap = str(
                            ab.get("capability_name")
                            or ab.get("capability")
                            or ab.get("action_capability")
                            or ab.get("name")
                            or ""
                        ).strip()
                        if not cap:
                            continue
                        act_rec = {
                            "entity_key": ent.key,
                            "entity_label": ent.label,
                            "capability": cap,
                            "rollback_capability": str(ab.get("rollback_capability") or "").strip() or None,
                            "args_template": dict(ab.get("arg_mapping") or ab.get("args_template") or ab.get("args") or {}),
                            "min_autonomy_level": str(ab.get("min_autonomy_level") or "").strip() or None,
                            "approval_role": str(ab.get("approval_role") or "").strip() or None,
                            "description": str(
                                ab.get("description") or ab.get("note") or ab.get("label") or f"本体实体「{ent.label}」执行动作 {cap}"
                            ).strip(),
                        }
                        confirmed_actions.append(act_rec)
                        if not any(
                            x.get("capability") == cap and x.get("entity_key") == ent.key
                            for x in out.ontology_action_bindings
                        ):
                            out.ontology_action_bindings.append(act_rec)
                    out.evidence_refs.append(
                        {
                            "claim": (
                                f"注入业务实体「{ent.label}」（{ent.key} v{ent.version}）已确认硬约束 {len(confirmed_hard)} 条"
                                + (f"、可执行动作 {len(confirmed_actions)} 项" if confirmed_actions else "")
                            ),
                            "source": uri,
                            "snapshot_time": now_iso,
                            "formula_or_query": f"entity={ent.key} version={ent.version}",
                            "artifact_sha256": _hash_payload(
                                {
                                    "entity": ent.key,
                                    "version": ent.version,
                                    "constraints": confirmed_hard,
                                    "actions": [a["capability"] for a in confirmed_actions],
                                }
                            ),
                            "causal_grade": "deterministic_formula",
                        }
                    )
                    out.grounded_count += 1
                    continue

                if scheme == "caliber":
                    wf_id = (parsed.netloc or parsed.path.lstrip("/")).strip()
                    metric_id = (qs.get("metric", [None])[0] or "").strip() or None
                    fact_key = explicit_fact_key or (qs.get("fact", [None])[0]) or metric_id or wf_id
                    if not wf_id:
                        continue
                    try:
                        wf = await db.get(Workflow, wf_id)
                        if wf is None or wf.published_version is None:
                            out.unresolved_refs.append({"ref": uri, "reason": f"受管口径工作流 `{wf_id}` 不存在或尚未发布"})
                            continue
                        if restricted and not await deps.can_read_workflow(eff_principal, wf.id):
                            out.unresolved_refs.append({"ref": uri, "reason": f"当前账号无权读取受管口径工作流 `{wf.name}`"})
                            continue
                        run_row = (
                            await db.execute(
                                select(Run)
                                .where(Run.workflow_id == wf.id, Run.status == "succeeded")
                                .order_by(Run.finished_at.desc(), Run.created_at.desc())
                                .limit(1)
                            )
                        ).scalar_one_or_none()
                        if run_row is None:
                            out.unresolved_refs.append({"ref": uri, "reason": f"受管口径工作流「{wf.name}」尚无成功运行快照"})
                            continue
                        arts = list(
                            (
                                await db.execute(
                                    select(Artifact).where(Artifact.run_id == run_row.id).order_by(Artifact.created_at.desc())
                                )
                            ).scalars()
                        )
                        found_val: Any = None
                        found_art_id: str | None = None
                        found_label = metric_id or wf.name
                        for art in arts:
                            payload = load_artifact(art.id)
                            if not isinstance(payload, dict):
                                continue
                            metrics_map = payload.get("metrics")
                            if isinstance(metrics_map, dict) and metrics_map:
                                pick_key = metric_id if (metric_id and metric_id in metrics_map) else next(iter(metrics_map.keys()))
                                entry = metrics_map.get(pick_key)
                                raw_v = entry.get("value") if isinstance(entry, dict) else entry
                                if raw_v is not None:
                                    found_val = _coerce_scalar(raw_v)
                                    found_art_id = art.id
                                    found_label = str(
                                        (entry.get("label") or entry.get("name") or pick_key) if isinstance(entry, dict) else pick_key
                                    )
                                    break
                        if found_val is None:
                            out.unresolved_refs.append({"ref": uri, "reason": f"受管口径工作流「{wf.name}」最新运行未产出可提取指标值"})
                            continue
                        out.facts[fact_key] = found_val
                        out.fact_timestamps[fact_key] = now_iso
                        out.evidence_refs.append(
                            {
                                "claim": f"受管口径工作流「{wf.name}」指标「{found_label}」正式值 = {found_val}（映射至事实 `{fact_key}`）",
                                "source": uri,
                                "snapshot_time": now_iso,
                                "formula_or_query": f"workflow={wf.id} v{wf.published_version} run={run_row.id}",
                                "artifact_sha256": found_art_id,
                                "causal_grade": "deterministic_formula",
                            }
                        )
                        out.grounded_count += 1
                    except Exception as exc:  # noqa: BLE001
                        out.unresolved_refs.append({"ref": uri, "reason": f"读取受管口径工作流失败：{exc}"})
                    continue

                if scheme == "metric":
                    metric_key = (parsed.netloc or parsed.path.lstrip("/")).strip()
                    fact_key = explicit_fact_key or (qs.get("fact", [None])[0]) or metric_key
                    date_from = qs.get("date_from", [None])[0]
                    date_to = qs.get("date_to", [None])[0]
                    try:
                        metric = await get_metric(db, metric_key)
                        if metric is None or metric.status != "enabled":
                            out.unresolved_refs.append({"ref": uri, "reason": f"语义指标 `{metric_key}` 不存在或未启用"})
                            continue
                        if allowed_sids is not None and metric.source_id not in allowed_sids:
                            out.unresolved_refs.append({"ref": uri, "reason": f"当前账号无权读取指标 `{metric_key}` 所属数据源"})
                            continue
                        ds = await db.get(DataSource, metric.source_id)
                        if ds is None or not getattr(ds, "enabled", True):
                            out.unresolved_refs.append({"ref": uri, "reason": f"指标 `{metric_key}` 关联数据源不存在或已停用"})
                            continue
                        compiled_sql, _ = compile_metric_sql(
                            metric,
                            source=ds,
                            date_from=date_from,
                            date_to=date_to,
                            group_by=[],
                            group_by_date=False,
                            filters={},
                            limit=5,
                        )
                        safe_sql = check_sql_guard(str(compiled_sql), readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
                        qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=5), principal=eff_principal)
                        rows = list(qres.rows or [])
                        cols = list(qres.columns or [])
                        ds_masked = {c.lower() for c in masked_columns(getattr(ds, "options", None))}
                        if ds_masked:
                            masked_idx = {i for i, c in enumerate(cols) if str(c).lower() in ds_masked}
                            rows = [
                                [None if i in masked_idx else v for i, v in enumerate(r)]
                                if isinstance(r, (list, tuple))
                                else {k: (None if str(k).lower() in ds_masked else v) for k, v in r.items()}
                                for r in rows
                            ]
                        val = None
                        if rows:
                            first = rows[0]
                            if isinstance(first, dict):
                                val = next((v for v in first.values() if v is not None), None)
                            elif isinstance(first, (list, tuple)) and first:
                                val = first[0]
                        if val is None:
                            out.unresolved_refs.append({"ref": uri, "reason": f"语义指标 `{metric_key}` 查询返回空值"})
                            continue
                        coerced = _coerce_scalar(val)
                        out.facts[fact_key] = coerced
                        out.fact_timestamps[fact_key] = now_iso
                        out.evidence_refs.append(
                            {
                                "claim": f"语义指标「{metric.name}」实测值 = {coerced}{metric.unit or ''}（映射至事实 `{fact_key}`）",
                                "source": uri,
                                "snapshot_time": now_iso,
                                "formula_or_query": safe_sql,
                                "artifact_sha256": _hash_payload({"metric": metric_key, "sql": safe_sql, "columns": cols, "rows": rows[:5]}),
                                "causal_grade": "deterministic_formula",
                            }
                        )
                        out.grounded_count += 1
                    except Exception as exc:  # noqa: BLE001
                        out.unresolved_refs.append({"ref": uri, "reason": f"指标查询失败：{exc}"})
                    continue

                if scheme == "sql":
                    ds_name = unquote(parsed.netloc or "").strip()
                    path_fact = unquote(parsed.path.lstrip("/") or "").strip()
                    fact_key = explicit_fact_key or (qs.get("fact", [None])[0]) or path_fact or None
                    sql_text = (qs.get("sql", [""])[0] or "").strip()
                    if not ds_name or not sql_text:
                        out.unresolved_refs.append({"ref": uri, "reason": "sql:// 指针必须包含数据源名与 ?sql= 只读查询"})
                        continue
                    try:
                        ds = (
                            await db.execute(select(DataSource).where((DataSource.name == ds_name) | (DataSource.id == ds_name)))
                        ).scalar_one_or_none()
                        if ds is None or not getattr(ds, "enabled", True):
                            out.unresolved_refs.append({"ref": uri, "reason": f"数据源 `{ds_name}` 不存在或已停用"})
                            continue
                        if allowed_sids is not None and ds.id not in allowed_sids:
                            out.unresolved_refs.append({"ref": uri, "reason": f"当前账号无权访问数据源 `{ds_name}`"})
                            continue
                        safe_sql = check_sql_guard(sql_text, readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
                        qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=5), principal=eff_principal)
                        rows = list(qres.rows or [])
                        cols = list(qres.columns or [])
                        ds_masked = {c.lower() for c in masked_columns(getattr(ds, "options", None))}
                        if ds_masked:
                            masked_idx = {i for i, c in enumerate(cols) if str(c).lower() in ds_masked}
                            rows = [
                                [None if i in masked_idx else v for i, v in enumerate(r)]
                                if isinstance(r, (list, tuple))
                                else {k: (None if str(k).lower() in ds_masked else v) for k, v in r.items()}
                                for r in rows
                            ]
                        if not rows:
                            out.unresolved_refs.append({"ref": uri, "reason": f"只读查询在 `{ds_name}` 返回 0 行"})
                            continue

                        catalog_warns: list[str] = []
                        catalog_errors: list[str] = []
                        try:
                            from agentlab_harness.diagnostics import diagnose_sql

                            diag_rep = await diagnose_sql(
                                db,
                                alias=fact_key or "FACT",
                                source=ds,
                                sql=safe_sql,
                                columns=[str(c) for c in cols],
                                rows=[list(r) if isinstance(r, (list, tuple)) else list(r.values()) for r in rows[:20]],
                            )
                            for d_item in (diag_rep.diagnostics or []):
                                d_rec = {
                                    "ref": uri,
                                    "datasource": ds.name,
                                    "severity": str(d_item.severity),
                                    "code": str(d_item.code),
                                    "message": str(d_item.message),
                                }
                                out.catalog_diagnostics.append(d_rec)
                                if str(d_item.severity).lower() == "error":
                                    catalog_errors.append(f"[{d_item.code}] {d_item.message}")
                                else:
                                    catalog_warns.append(f"[{d_item.code}] {d_item.message}")
                        except Exception:  # noqa: BLE001
                            pass

                        if catalog_errors:
                            out.unresolved_refs.append(
                                {
                                    "ref": uri,
                                    "reason": f"数据目录防错拦截（禁止违规口径进入决策）：{'；'.join(catalog_errors)}",
                                }
                            )
                            continue

                        first = rows[0]
                        row_dict = (
                            dict(first)
                            if isinstance(first, dict)
                            else {str(cols[i] if i < len(cols) else f"col_{i}"): first[i] for i in range(len(first))}
                        )
                        if fact_key:
                            val = row_dict.get(fact_key)
                            if val is None and row_dict:
                                val = next(iter(row_dict.values()))
                            coerced = _coerce_scalar(val)
                            out.facts[fact_key] = coerced
                            out.fact_timestamps[fact_key] = now_iso
                            claim = f"数据源「{ds.name}」实测 `{fact_key}` = {coerced}"
                        else:
                            for ck, cv in row_dict.items():
                                if cv is not None:
                                    out.facts[ck] = _coerce_scalar(cv)
                                    out.fact_timestamps[ck] = now_iso
                            claim = f"数据源「{ds.name}」实测抽取 {len(row_dict)} 项业务事实（{', '.join(list(row_dict.keys())[:4])}）"
                        if catalog_warns:
                            claim += f"（数据目录提醒：{catalog_warns[0]}）"
                        out.evidence_refs.append(
                            {
                                "claim": claim,
                                "source": f"sql://{ds.name}",
                                "snapshot_time": now_iso,
                                "formula_or_query": sql_text,
                                "artifact_sha256": _hash_payload({"datasource": ds.name, "sql": sql_text, "row": row_dict}),
                                "causal_grade": "deterministic_formula",
                            }
                        )
                        out.grounded_count += 1
                    except Exception as exc:  # noqa: BLE001
                        out.unresolved_refs.append({"ref": uri, "reason": f"SQL 实测拉取失败：{exc}"})
                    continue

        return out

    async def describe_turn(self, turn_id: str, *, principal: Any = None) -> TurnContext | None:
        from app.api import deps
        from app.data.semantic_metrics import authorized_metric_source_ids
        from app.db.base import SessionLocal

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None
            return await describe_turn_context(db, turn_id, allowed_sids=allowed_sids)

    async def sample_table(
        self,
        datasource: str,
        table: str,
        *,
        limit: int = 300,
        principal: Any = None,
    ) -> TableSample | None:
        from app.api import deps
        from app.data import catalog as data_catalog
        from app.data.engine import QueryLimits, masked_columns, run_query
        from app.data.guard import check as check_sql_guard
        from app.data.semantic_metrics import authorized_metric_source_ids
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None
            ds = (
                await db.execute(select(DataSource).where((DataSource.name == datasource) | (DataSource.id == datasource)))
            ).scalar_one_or_none()
            if ds is None or (allowed_sids is not None and ds.id not in allowed_sids):
                return None
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table):
                return None
            sample_sql = f"SELECT * FROM {table} LIMIT {max(10, min(500, int(limit)))}"
            safe_sql = check_sql_guard(sample_sql, readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
            qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=limit), principal=eff_principal)
            cols = [str(c) for c in (qres.columns or [])]
            rows = list(qres.rows or [])
            masks = {c.lower() for c in masked_columns(ds.options)}
            col_stats: dict[str, dict[str, Any]] = {}
            for ci, cname in enumerate(cols):
                if cname.lower() in masks:
                    continue
                vals = [
                    v
                    for r in rows
                    if isinstance(r, (list, tuple)) and ci < len(r) and (v := _safe_float(r[ci])) is not None
                ]
                if len(vals) >= 2:
                    st = _numeric_stats(vals)
                    if st:
                        col_stats[cname] = st
            visible_cols = [c for c in cols if c.lower() not in masks]
            row_dicts: list[dict[str, Any]] = []
            for r in rows[:200]:
                if isinstance(r, (list, tuple)):
                    row_dicts.append(
                        {
                            cols[i]: r[i]
                            for i in range(min(len(cols), len(r)))
                            if cols[i].lower() not in masks
                        }
                    )
                elif isinstance(r, Mapping):
                    row_dicts.append({k: v for k, v in r.items() if str(k).lower() not in masks})
            cat_entry = await data_catalog.read_entry(db, ds.id, table)
            p_col, p_label, p_unit, p_add = _pick_primary_column(col_stats, cat_entry=cat_entry)
            return TableSample(
                datasource=ds.name,
                table=table,
                sampled_rows=len(rows),
                has_catalog=cat_entry is not None,
                columns=visible_cols,
                rows=row_dicts,
                numeric_columns=col_stats,
                catalog_columns=dict((cat_entry or {}).get("columns") or {}) if isinstance(cat_entry, Mapping) else {},
                primary_column=p_col,
                primary_label=p_label,
                primary_unit=p_unit,
                primary_is_additive=p_add,
            )


class PlatformCatalogPort:
    """基于主平台语义指标与标准实体的目录查询实现。"""

    async def list_metrics(self, *, principal: Any = None) -> list[MetricInfo]:
        from app.api import deps
        from app.data.semantic_metrics import authorized_metric_source_ids, list_metrics
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None
            rows = await list_metrics(db, status="enabled")
            ds_rows = list((await db.execute(select(DataSource))).scalars())
            ds_name_by_id = {d.id: d.name for d in ds_rows}
            out: list[MetricInfo] = []
            for m in rows:
                if allowed_sids is not None and m.source_id not in allowed_sids:
                    continue
                cls = classify_metric_decisionability(
                    key=m.key,
                    name=m.name,
                    description=getattr(m, "description", "") or "",
                    table_name=getattr(m, "table_name", "") or "",
                    unit=m.unit or "",
                    explicit_role=getattr(m, "decision_role", None),
                )
                out.append(
                    MetricInfo(
                        key=m.key,
                        name=m.name,
                        unit=m.unit or "",
                        description=getattr(m, "description", "") or "",
                        table_name=getattr(m, "table_name", "") or "",
                        source_id=m.source_id,
                        datasource=ds_name_by_id.get(m.source_id),
                        aliases=[str(a) for a in (m.aliases or [])],
                        decision_role=cls["decision_role"],
                        actionable=bool(cls["actionable"]),
                    )
                )
            return out

    async def list_tables(self, *, principal: Any = None) -> list[dict[str, str]]:
        """列出当前主体有权读取的数据源及其目录物理表（供表格型输入导入使用）。"""
        from app.api import deps
        from app.data import catalog as data_catalog
        from app.data.introspect import introspect
        from app.data.semantic_metrics import authorized_metric_source_ids
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None
            ds_rows = list((await db.execute(select(DataSource))).scalars())
            tables: list[dict[str, str]] = []
            seen: set[tuple[str, str]] = set()
            for ds in ds_rows:
                if allowed_sids is not None and ds.id not in allowed_sids:
                    continue
                try:
                    cat_map = await data_catalog.read_catalog(db, ds.id)
                except Exception:  # noqa: BLE001
                    cat_map = {}
                for tname, entry in (cat_map or {}).items():
                    clean_t = str(tname or "").strip()
                    if not clean_t or (ds.name, clean_t) in seen:
                        continue
                    seen.add((ds.name, clean_t))
                    notes = (entry.get("notes") if isinstance(entry, Mapping) else getattr(entry, "notes", None)) or {}
                    title_item = notes.get("summary") if isinstance(notes, Mapping) else None
                    label = str((title_item.get("value") if isinstance(title_item, Mapping) else "") or clean_t).strip()[:40]
                    tables.append({"datasource": ds.name, "table": clean_t, "label": label or clean_t})
                if not cat_map:
                    cached_tables = (ds.schema_cache or {}).get("tables") if isinstance(ds.schema_cache, Mapping) else None
                    if isinstance(cached_tables, Mapping) and cached_tables:
                        for tname in list(cached_tables.keys())[:40]:
                            clean_t = str(tname or "").strip()
                            if clean_t and (ds.name, clean_t) not in seen:
                                seen.add((ds.name, clean_t))
                                tables.append({"datasource": ds.name, "table": clean_t, "label": clean_t})
                    elif isinstance(cached_tables, list) and cached_tables:
                        for tbl in cached_tables[:40]:
                            tname = str((tbl.get("name") if isinstance(tbl, Mapping) else getattr(tbl, "name", "")) or "").strip()
                            if tname and (ds.name, tname) not in seen:
                                seen.add((ds.name, tname))
                                tables.append({"datasource": ds.name, "table": tname, "label": tname})
                    else:
                        try:
                            schema = await introspect(ds)
                            raw_tbls = schema.get("tables") if isinstance(schema, Mapping) else getattr(schema, "tables", None)
                            if isinstance(raw_tbls, Mapping):
                                for tname in list(raw_tbls.keys())[:40]:
                                    clean_t = str(tname or "").strip()
                                    if clean_t and (ds.name, clean_t) not in seen:
                                        seen.add((ds.name, clean_t))
                                        tables.append({"datasource": ds.name, "table": clean_t, "label": clean_t})
                            else:
                                for tbl in (raw_tbls or [])[:40]:
                                    tname = str((tbl.get("name") if isinstance(tbl, Mapping) else getattr(tbl, "name", "")) or "").strip()
                                    if tname and (ds.name, tname) not in seen:
                                        seen.add((ds.name, tname))
                                        tables.append({"datasource": ds.name, "table": tname, "label": tname})
                        except Exception:  # noqa: BLE001
                            pass
            return tables

    async def list_entities(self, *, principal: Any = None) -> list[EntityInfo]:
        from app.api import deps
        from app.data.entities import list_entities
        from app.data.semantic_metrics import authorized_metric_source_ids
        from app.db.base import SessionLocal

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None
            all_ents = await list_entities(db)
            out: list[EntityInfo] = []
            for ent in all_ents:
                sids = [
                    str(b.get("source_id"))
                    for b in (ent.bindings or [])
                    if isinstance(b, Mapping) and b.get("source_id")
                ]
                if allowed_sids is not None and sids and not (set(sids) & allowed_sids):
                    continue
                out.append(
                    EntityInfo(
                        key=ent.key,
                        label=ent.label,
                        description=getattr(ent, "description", "") or "",
                        constraint_count=len(
                            [c for c in (ent.constraint_rules or []) if isinstance(c, dict) and c.get("status") in ("confirmed", "verified")]
                        ),
                        action_count=len(
                            [a for a in (getattr(ent, "action_bindings", None) or []) if isinstance(a, dict) and a.get("status") in ("confirmed", "verified")]
                        ),
                        source_ids=sids,
                    )
                )
            return out

    async def get_metric_history(
        self,
        metric_key: str,
        *,
        limit: int = 60,
        principal: Any = None,
    ) -> MetricInfo | None:
        from app.api import deps
        from app.data.engine import QueryLimits, run_query
        from app.data.guard import check as check_sql_guard
        from app.data.semantic_metrics import authorized_metric_source_ids, compile_metric_sql, get_metric
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None
            m = await get_metric(db, metric_key)
            if m is None or m.status != "enabled":
                return None
            if allowed_sids is not None and m.source_id not in allowed_sids:
                return None
            ds = await db.get(DataSource, m.source_id)
            if ds is None:
                return None
            has_date = bool(getattr(m, "date_column", None))
            compiled_sql, _ = compile_metric_sql(
                m,
                source=ds,
                group_by_date=has_date,
                limit=limit if has_date else 5,
            )
            safe_sql = check_sql_guard(str(compiled_sql), readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
            qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=limit), principal=eff_principal)
            rows = list(qres.rows or [])
            cols = list(qres.columns or [])
            num_vals: list[float] = []
            if rows:
                val_idx = len(cols) - 1 if len(cols) >= 1 else 0
                for r in rows:
                    raw_v = (
                        r[val_idx]
                        if isinstance(r, (list, tuple)) and val_idx < len(r)
                        else (list(r.values())[-1] if isinstance(r, dict) and r else None)
                    )
                    fv = _safe_float(raw_v)
                    if fv is not None:
                        num_vals.append(fv)
            st = _numeric_stats(num_vals)
            cls = classify_metric_decisionability(
                key=m.key,
                name=m.name,
                description=getattr(m, "description", "") or "",
                table_name=getattr(m, "table_name", "") or "",
                unit=m.unit or "",
                explicit_role=getattr(m, "decision_role", None),
            )
            return MetricInfo(
                key=m.key,
                name=m.name,
                unit=m.unit or "",
                description=getattr(m, "description", "") or "",
                table_name=getattr(m, "table_name", "") or "",
                source_id=m.source_id,
                datasource=ds.name,
                aliases=[str(a) for a in (m.aliases or [])],
                decision_role=cls["decision_role"],
                actionable=bool(cls["actionable"]),
                stats=st,
            )

    async def forecast_metric(
        self,
        metric_key: str,
        *,
        horizon: int = 1,
        principal: Any = None,
    ) -> Any:
        """复用平台 `app.analysis.forecast.forecast_series` 对受管语义指标生成 P10/P50/P90 区间预测。"""
        from agentlab_harness.decision.ports import ForecastInterval
        from app.analysis.common import Env
        from app.analysis.forecast import Z90, forecast_series
        from app.api import deps
        from app.data.engine import QueryLimits, run_query
        from app.data.guard import check as check_sql_guard
        from app.data.semantic_metrics import authorized_metric_source_ids, compile_metric_sql, get_metric
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        eff_principal = principal if principal is not None else deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, eff_principal) if restricted else None
            m = await get_metric(db, metric_key)
            if m is None or m.status != "enabled":
                return None
            if allowed_sids is not None and m.source_id not in allowed_sids:
                return None
            ds = await db.get(DataSource, m.source_id)
            if ds is None:
                return None
            if not getattr(m, "date_column", None):
                return None
            compiled_sql, _ = compile_metric_sql(m, source=ds, group_by_date=True, limit=90)
            safe_sql = check_sql_guard(str(compiled_sql), readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
            qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=90), principal=eff_principal)
            rows = list(qres.rows or [])
            cols = [str(c) for c in (qres.columns or [])]
            if len(rows) < 4 or len(cols) < 2:
                return None
            t_col, v_col = cols[0], cols[-1]
            snap_rows = [
                [r[0], r[-1]] if isinstance(r, (list, tuple)) else [r.get(t_col), r.get(v_col)]
                for r in rows
            ]
            try:
                env = Env(
                    snaps={"Q1": {"columns": [t_col, v_col], "rows": snap_rows}},
                    settings={},
                    today=None,
                )
                fc_res = forecast_series(
                    {"source": "Q1", "period": t_col, "value": v_col, "horizon": max(1, min(12, int(horizon)))},
                    env,
                )
            except Exception:  # noqa: BLE001
                return None
            fc_points = (fc_res.get("data") or {}).get("forecast") or fc_res.get("forecast") or []
            if not fc_points:
                return None
            target_pt = fc_points[min(len(fc_points) - 1, max(0, int(horizon) - 1))]
            p10 = _safe_float(target_pt.get("p10") if isinstance(target_pt, Mapping) else None)
            p50 = _safe_float(target_pt.get("p50") if isinstance(target_pt, Mapping) else None)
            p90 = _safe_float(target_pt.get("p90") if isinstance(target_pt, Mapping) else None)
            if p10 is None or p50 is None or p90 is None or p90 <= p10:
                return None
            est_std = max(1e-6, (p90 - p10) / (2.0 * float(Z90)))
            return ForecastInterval(
                metric_key=m.key,
                horizon=max(1, min(12, int(horizon))),
                p10=round(p10, 4),
                p50=round(p50, 4),
                p90=round(p90, 4),
                mean=round(p50, 4),
                std=round(est_std, 4),
                unit=m.unit or "",
                method="damped_holt",
                note=f"基于 {len(rows)} 期历史序列的区间预测（P10–P90）",
            )


class PlatformLLMPort:
    """复用主平台模型接入工厂与 128K 自动降级兜底的结构化 JSON 调用端口。"""

    async def complete_json(
        self,
        system: str,
        user: str,
        *,
        temperature: float = 0.0,
        timeout_s: float = 35.0,
    ) -> tuple[dict[str, Any] | None, str | None, str]:
        from langchain_core.messages import HumanMessage, SystemMessage
        from app.db.base import SessionLocal
        from app.providers.budget import DEFAULT_FALLBACK_MAX_TOKENS, MAX_OUTPUT_TOKENS, wrap_budget_fallback
        from app.providers.factory import ModelSpec, build_chat_model, resolve_provider
        from app.providers.mock_model import MockChatModel

        try:
            async with SessionLocal() as db:
                provider = await resolve_provider(db, None, None)
        except Exception as exc:  # noqa: BLE001
            return None, None, f"解析模型接入失败：{exc}"
        if provider is None or getattr(provider, "kind", "") == "mock":
            return None, None, "当前工作区未启用外部语言模型接入"

        model_id = str(provider.default_model or provider.name or "configured_llm")
        try:
            spec = ModelSpec(provider=provider.name, temperature=temperature, max_tokens=MAX_OUTPUT_TOKENS)
            model = build_chat_model(provider, spec)
            if isinstance(model, MockChatModel):
                return None, None, "当前工作区仅启用演示模型"
            model = wrap_budget_fallback(
                model,
                spec,
                model_id,
                fallback=DEFAULT_FALLBACK_MAX_TOKENS,
                provider=provider,
            )
        except Exception as exc:  # noqa: BLE001
            return None, model_id, f"初始化模型失败：{exc}"

        try:
            resp = await asyncio.wait_for(
                model.ainvoke([SystemMessage(content=system), HumanMessage(content=user)]),
                timeout=timeout_s,
            )
            content = _extract_message_text(resp)
            if not content:
                return None, model_id, f"模型「{model_id}」未返回有效正文"
            parsed = _extract_json_block(content)
            if parsed is None:
                return None, model_id, f"模型「{model_id}」输出非标准 JSON"
            return parsed, model_id, f"已由模型「{model_id}」完成语义推理"
        except asyncio.TimeoutError:
            return None, model_id, f"模型「{model_id}」调用超时（{int(timeout_s)} 秒）"
        except Exception as exc:  # noqa: BLE001
            return None, model_id, f"模型「{model_id}」调用异常（{type(exc).__name__}）"


class PlatformJobRunner:
    """将决策长任务统一托管至主平台 `platform_jobs`（消除重复任务管理器）。"""

    async def submit(
        self,
        kind: str,
        fn: Callable[[Any], Awaitable[Any]],
        *,
        dedupe_key: str,
        owner: str,
        title: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from app.core.bg_jobs import platform_jobs

        href = str((meta or {}).get("href") or "/decisions")
        return platform_jobs.submit(
            kind=kind,
            title=title or f"企业决策任务 · {kind}",
            worker=fn,
            owner=owner or None,
            dedupe_key=dedupe_key,
            href=href,
            meta=meta,
        )

    async def get(self, job_id: str) -> dict[str, Any] | None:
        from app.core.bg_jobs import platform_jobs

        return platform_jobs.get_job(job_id, include_result=True)

    async def cancel(self, job_id: str) -> bool:
        from app.core.bg_jobs import platform_jobs

        return bool(platform_jobs.cancel(job_id))


class PlatformApprovalPort:
    """主平台审批待办（Task）、证据封存（Artifact + Run）与可选能力写回适配器。"""

    async def request_approval(
        self,
        *,
        decision: Any,
        option: Any,
        actor: str,
        title_prefix: str = "决策审批",
        approval_policy: dict[str, Any] | None = None,
        approvers: list[dict[str, Any]] | None = None,
    ) -> str | None:
        if not getattr(decision, "run_id", None):
            return None
        from sqlalchemy import func, select
        from app.api import deps
        from app.db.base import SessionLocal
        from app.db.models import Run, Task, TaskAssignment
        from app.db.models_identity import User
        from app.process import tasks as proc_tasks

        try:
            principal_mode = str(getattr(deps.current_principal(), "mode", "off") or "off")
        except Exception:  # noqa: BLE001
            principal_mode = "off"
        sod_enforced = principal_mode != "off"
        sod_note = "" if sod_enforced else "单人模式，未做职责分离"

        eff_approvers = [a for a in (approvers or []) if isinstance(a, dict) and (a.get("principal") or a.get("kind"))]
        decision_groups = [str(g).strip() for g in (getattr(decision, "approver_groups", None) or []) if str(g).strip()]
        decision_policy_kind = str(getattr(decision, "approval_policy", "any") or "any")

        if approval_policy and isinstance(approval_policy, dict) and approval_policy.get("kind"):
            eff_policy = dict(approval_policy)
        elif decision_policy_kind == "all":
            eff_policy = {"kind": "all"}
        elif len(eff_approvers) > 1 and ("联合" in (decision.required_approver_role or "") or "会签" in (decision.required_approver_role or "")):
            eff_policy = {"kind": "all"}
        else:
            eff_policy = {"kind": "any"}

        assigned_summary = (
            "、".join(decision_groups) + " 用户组"
            if (not eff_approvers and decision_groups)
            else ("指定审批人" if eff_approvers else "管理员组")
        )

        async with SessionLocal() as db:
            run_row = await db.get(Run, decision.run_id)
            if run_row is None:
                return None
            short_summary = str(option.summary or decision.decision_domain or decision.decision_id).strip()[:52]
            task = Task(
                run_id=decision.run_id,
                node_id="decision_gate6",
                kind="approve",
                title=f"{title_prefix}：{short_summary}（{option.option_id}）",
                policy=eff_policy,
                status="pending",
                correlation_key=f"decision:{decision.decision_id}:{option.option_id}",
                form={
                    "format": "agentlab.decision_approval/1",
                    "decision_id": decision.decision_id,
                    "decision_domain": decision.decision_domain,
                    "option_id": option.option_id,
                    "recommended_option_id": decision.recommended_option_id,
                    "baseline_option_id": decision.baseline_option_id,
                    "autonomy_level": decision.autonomy_level,
                    "summary": option.summary,
                    "required_approver_role": decision.required_approver_role,
                    "approver_groups": decision_groups,
                    "assigned_summary": assigned_summary,
                    "sod_enforced": sod_enforced,
                    "sod_note": sod_note,
                    "projected_metrics": option.projected_metrics,
                    "metric_deltas_vs_baseline": option.metric_deltas_vs_baseline,
                    "trade_offs": option.trade_offs,
                    "action_plan": [s.model_dump() for s in option.action_plan],
                    "evidence_refs": [e.model_dump() for e in decision.evidence_refs[:8]],
                    "options": [
                        {
                            "option_id": o.option_id,
                            "summary": o.summary,
                            "is_baseline": o.is_baseline,
                            "feasible": o.feasible,
                            "projected_metrics": o.projected_metrics,
                            "constraint_violations": o.constraint_violations,
                            "trade_offs": o.trade_offs,
                        }
                        for o in decision.options
                    ],
                    "valid_until": decision.valid_until,
                    "rollback_or_followup": decision.rollback_or_followup,
                    "ui_schema": dict(decision.ui_schema),
                    "contention_warnings": [w.model_dump() for w in decision.contention_warnings],
                    "method_id": decision.method_used.method_id if decision.method_used else None,
                    "initiated_by": actor,
                },
            )
            db.add(task)
            await db.flush()
            targets: list[tuple[str, str, str]] = []
            if eff_approvers:
                for ap in eff_approvers:
                    p_kind = str(ap.get("kind") or "user")
                    p_name = str(ap.get("principal") or ap.get("name") or "").strip()
                    p_src = str(ap.get("source") or f"slot:{decision.required_approver_role or 'approver'}")
                    if p_kind == "group" and p_name:
                        targets += await proc_tasks._expand(db, task, "group", p_name, p_src)
                    elif p_name:
                        targets.append(("user", p_name, p_src))
            elif decision_groups:
                for gname in decision_groups:
                    targets += await proc_tasks._expand(db, task, "group", gname, f"group:{gname}")
            if not targets:
                admin_users = list(
                    (
                        await db.execute(
                            select(User.username)
                            .where(
                                User.role == "admin",
                                User.disabled.is_(False),
                                func.coalesce(User.kind, "person") != "service",
                            )
                            .order_by(User.username)
                        )
                    ).scalars()
                )
                if admin_users:
                    targets = [("user", uname, "default:admin") for uname in admin_users]
                else:
                    targets = [("group", "admin", "default:admin_group")]

            deduped_targets = list(dict.fromkeys(targets))
            # 会签（all）模式下若发起人也在已展开名单中且存在其他审批人，则自动剔除发起人避免职责分离死锁
            if sod_enforced and eff_policy.get("kind") == "all" and actor:
                non_self = [t for t in deduped_targets if not (t[0] == "user" and t[1] == actor)]
                if non_self:
                    deduped_targets = non_self

            for p_kind, p_name, p_src in deduped_targets:
                db.add(
                    TaskAssignment(
                        task_id=task.id,
                        principal_kind=p_kind,
                        principal=p_name,
                        source=p_src,
                        status="pending",
                    )
                )
            await db.commit()
            try:
                await proc_tasks.announce(task.id)
            except Exception:  # noqa: BLE001
                pass
            return task.id

    async def seal_decision(
        self,
        *,
        request: Any,
        output: Any,
        facts_snapshot: dict[str, Any],
        policy_snapshot: dict[str, Any],
        assumptions_snapshot: dict[str, Any],
        markdown: str,
    ) -> tuple[str | None, str | None, str | None]:
        from app.core.artifact_store import put_json
        from app.db.base import init_db
        from agentlab_harness.snapshot import persist_and_seal_harness_run

        await init_db()
        run_id = f"dec_{uuid.uuid4().hex[:16]}"
        session_id = request.session_id or f"decision:{output.decision_id}"
        d1_payload = {
            "kind": "decision_evaluation",
            "decision_id": output.decision_id,
            "request_id": output.request_id,
            "method_used": output.method_used.model_dump() if output.method_used else None,
            "status": output.status,
            "facts": facts_snapshot,
            "policy": policy_snapshot,
            "assumptions": assumptions_snapshot,
            "options": [o.model_dump() for o in output.options],
            "simulation_summary": output.simulation_summary.model_dump() if output.simulation_summary else None,
            "preflight_checks": [c.model_dump() for c in output.preflight_checks],
        }
        d1_art = await put_json(
            d1_payload,
            kind="decision_artifact",
            run_id=run_id,
            node_id="agent1",
            meta={"decision_id": output.decision_id, "status": output.status},
        )
        for ev in output.evidence_refs:
            if not ev.artifact_alias:
                ev.artifact_alias = "D1"
            if not ev.artifact_sha256:
                ev.artifact_sha256 = d1_art

        evidence_catalog = {
            "D1": {
                "kind": "decision",
                "alias": "D1",
                "artifact": d1_art,
                "method_id": output.method_used.method_id if output.method_used else "unmatched",
                "status": output.status,
                "recommended_option_id": output.recommended_option_id,
            }
        }
        report_doc = {
            "kind": "decision_report",
            "markdown": markdown,
            "decision_id": output.decision_id,
            "status": output.status,
            "stats": {
                "options_count": len(output.options),
                "preflight_passed": sum(1 for c in output.preflight_checks if c.passed),
                "numbers_cited": len(output.evidence_refs),
                "uncited_numbers": 0,
                "unresolved": 0,
            },
            "violations": [c.message for c in output.preflight_checks if not c.passed],
        }
        tier = "formal" if all(c.passed for c in output.preflight_checks) else "withheld"
        seal = await persist_and_seal_harness_run(
            run_id=run_id,
            session_id=session_id,
            turn_id=output.decision_id,
            title=f"Decision · {output.decision_domain or output.decision_id}",
            mode="governed",
            question=request.trigger_event or f"Decision evaluation for {output.decision_domain}",
            raw_answer=markdown,
            compiled_markdown=markdown,
            report_doc=report_doc,
            tier=tier,
            evidence_catalog=evidence_catalog,
            diagnostics=[],
            caliber_matches={},
            started_by=request.actor,
        )
        return run_id, str(seal.get("manifest_hash") or ""), d1_art

    async def dispatch_action_step(
        self,
        *,
        decision: Any,
        option_id: str,
        step: Any,
        step_index: int,
        environment: str,
        explicit_idem_key: str | None,
        actor: str,
        idempotency_key: str,
        action_key: str,
        payload_hash: str,
    ) -> dict[str, Any]:
        from app.capabilities.registry import endpoint_request
        from app.db.base import SessionLocal, utcnow
        from app.db.models import ActionRecord, Capability, Run

        eff_state = "simulated" if environment == "simulated" else "confirmed"
        action_id: str | None = None
        connector_mode = "simulated" if environment == "simulated" else "ledger_only"
        error_text: str | None = None
        response_status: int | None = 200
        response_body: Any = None
        existing_rec_id: str | None = None
        existing_state: str | None = None

        if decision.run_id:
            async with SessionLocal() as chk_db:
                existing = await chk_db.scalar(select(ActionRecord).where(ActionRecord.idem_key == idempotency_key))
                if existing is not None:
                    if existing.payload_hash != payload_hash:
                        raise ValueError(
                            f"幂等键 `{idempotency_key}` 已绑定其他动作参数（payload_hash 不一致），拒绝重复复用"
                        )
                    if existing.state in ("confirmed", "simulated", "unknown"):
                        return {
                            "action_record_id": existing.id,
                            "capability": step.capability,
                            "args": step.args,
                            "rollback_capability": step.rollback_capability,
                            "state": existing.state,
                            "connector_mode": (existing.receipt or {}).get("connector_mode", connector_mode)
                            if isinstance(existing.receipt, dict)
                            else connector_mode,
                            "environment": existing.environment or environment,
                            "idempotency_key": idempotency_key,
                            "payload_hash": payload_hash,
                            "simulated": existing.state == "simulated",
                            "error": existing.error,
                            "response_status": existing.response_status,
                            "summary": existing.error or step.description or f"动作 `{step.capability}` 幂等重放（{existing.state}）",
                        }
                    existing_rec_id = existing.id
                    existing_state = existing.state

        import os as _os

        live_flag = _os.environ.get("AGENTLAB_DECISION_LIVE_WRITEBACK", "").strip().lower() in ("1", "true", "yes", "on")
        if environment in ("test", "prod", "live") and live_flag:
            ep_env = "test" if environment == "test" else "prod"
            async with SessionLocal() as cap_db:
                cap_row = await cap_db.get(Capability, step.capability)
                if cap_row is not None:
                    connector_mode = "live_capability"
                    try:
                        ep_res = await endpoint_request(
                            cap_db,
                            cap_row,
                            dict(step.args),
                            environment=ep_env,
                            idem_key=idempotency_key,
                            on_behalf=actor,
                            run_id=decision.run_id,
                            node_id="decision_gate6",
                        )
                        response_status = ep_res.status
                        response_body = ep_res.body
                        if ep_res.unknown:
                            eff_state = "unknown"
                            error_text = ep_res.error or "外部系统响应超时或网络中断，结果未知"
                        elif ep_res.error or (ep_res.status is not None and ep_res.status >= 400):
                            eff_state = "failed"
                            error_text = ep_res.error or f"外部能力返回 HTTP {ep_res.status}"
                        else:
                            eff_state = "simulated" if ep_res.environment == "simulated" else "confirmed"
                    except Exception as exc:  # noqa: BLE001
                        eff_state = "failed"
                        response_status = None
                        error_text = f"外部能力执行异常：{exc}"

        if decision.run_id:
            async with SessionLocal() as db:
                run_row = await db.get(Run, decision.run_id)
                if run_row is not None:
                    existing = (
                        await db.get(ActionRecord, existing_rec_id)
                        if existing_rec_id
                        else await db.scalar(select(ActionRecord).where(ActionRecord.idem_key == idempotency_key))
                    )
                    if existing is not None:
                        if existing.payload_hash != payload_hash:
                            raise ValueError(
                                f"幂等键 `{idempotency_key}` 已绑定其他动作参数（payload_hash 不一致），拒绝重复复用"
                            )
                        if existing_state == "failed":
                            existing.attempt = int(existing.attempt or 1) + 1
                            existing.state = eff_state
                            existing.error = error_text
                            existing.response_status = response_status
                            existing.receipt = {
                                "simulated": eff_state == "simulated",
                                "connector_mode": connector_mode,
                                "decision_id": decision.decision_id,
                                "option_id": option_id,
                                "response": response_body,
                                "summary": error_text or step.description or f"已按 {environment} 环境更新动作 `{step.capability}`",
                            }
                            await db.commit()
                        else:
                            eff_state = existing.state
                        action_id = existing.id
                    else:
                        rec = ActionRecord(
                            action_key=action_key,
                            attempt=1,
                            idem_key=idempotency_key,
                            run_id=decision.run_id,
                            node_id="decision_gate6",
                            exec_no=step_index,
                            capability=step.capability,
                            environment=environment,
                            payload_hash=payload_hash,
                            preview=step.args,
                            state=eff_state,
                            error=error_text,
                            request_at=utcnow(),
                            response_status=response_status,
                            receipt={
                                "simulated": eff_state == "simulated",
                                "connector_mode": connector_mode,
                                "decision_id": decision.decision_id,
                                "option_id": option_id,
                                "response": response_body,
                                "summary": error_text or step.description or f"已按 {environment} 环境记录动作 `{step.capability}`",
                            },
                        )
                        db.add(rec)
                        await db.commit()
                        action_id = rec.id

        return {
            "action_record_id": action_id,
            "capability": step.capability,
            "args": step.args,
            "rollback_capability": step.rollback_capability,
            "state": eff_state,
            "connector_mode": connector_mode,
            "environment": environment,
            "idempotency_key": idempotency_key,
            "payload_hash": payload_hash,
            "simulated": eff_state == "simulated",
            "error": error_text,
            "response_status": response_status,
            "summary": error_text or step.description or f"已按 {environment} 环境记录动作 `{step.capability}`",
        }


async def platform_net_resolver(endpoint_url: str, allow_intranet: bool = False) -> tuple[str, Any]:
    """复用主平台 SSRF 防护解析安全 URL 与固定 IP 传输层。"""
    from app.tools.net import _pinned_transport, resolve_safe_url

    safe_url, pinned_ip = await resolve_safe_url(endpoint_url, allow_intranet=allow_intranet)
    pins: dict[str, str] = {}
    host = (urlparse(safe_url).hostname or "").split("%", 1)[0].strip().lower()
    if host and pinned_ip:
        pins[host] = pinned_ip
    return safe_url, _pinned_transport(pins)


def build_platform_ports(*, repository: Any = None) -> DecisionPorts:
    """组装注入给纯决策内核的主平台端口集合。"""
    from app.api import deps

    return DecisionPorts(
        fact_source=PlatformFactSource(),
        catalog=PlatformCatalogPort(),
        llm=PlatformLLMPort(),
        repository=repository or DatabaseDecisionRepository(),
        jobs=PlatformJobRunner(),
        approval=PlatformApprovalPort(),
        net_resolver=platform_net_resolver,
        principal_provider=deps.current_principal,
    )


__all__ = [
    "PlatformApprovalPort",
    "PlatformCatalogPort",
    "PlatformFactSource",
    "PlatformJobRunner",
    "PlatformLLMPort",
    "build_platform_ports",
    "platform_net_resolver",
]
