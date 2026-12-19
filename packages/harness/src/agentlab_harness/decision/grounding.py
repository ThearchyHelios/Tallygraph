"""13k. `decision.grounding` — Stage 2 真实上下文事实拉取与业务本体约束注入（FactGroundingResolver）。

支持将 `context_refs` 与 `fact_bindings` 中的结构化指针解析为真实、带时间戳与 SHA-256 证据指纹的业务事实：
- `metric://<metric_key>[?fact=<fact_key>&date_from=...&date_to=...]`：调用已启用的 `SemanticMetric` 确定性编译并执行只读 SQL；
- `sql://<datasource_name>[/<fact_key>]?sql=<urlencoded_select>`：通过只读守卫引擎执行单条 SELECT 提取标量或首行数值列；
- `entity://<entity_key>`：加载已确认的标准业务实体 `CanonicalEntity`，自动注入硬约束（`constraint_rules`）与新鲜度 TTL。

非平台协议前缀（如外部系统文档引用 `erp://`、`mes://`、`wms://`）保持原样作为证据引用指针，绝不阻断。
独立包模式（无主平台 `app` 依赖）下安全降级跳过平台库查询，保持 100% 独立运行能力。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from pydantic import BaseModel, Field

from agentlab_harness.decision.schema import EvidenceRef, utc_iso


class FactGroundingResult(BaseModel):
    facts: dict[str, Any] = Field(default_factory=dict)
    fact_timestamps: dict[str, str] = Field(default_factory=dict)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    ontology_hard_constraints: list[str] = Field(default_factory=list)
    ontology_action_bindings: list[dict[str, Any]] = Field(default_factory=list)
    ontology_freshness_ttl: int | None = None
    catalog_diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    unresolved_refs: list[dict[str, str]] = Field(default_factory=list)
    grounded_count: int = 0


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


def is_groundable_ref(ref: str) -> bool:
    s = str(ref or "").strip().lower()
    return s.startswith(("metric://", "sql://", "entity://", "caliber://"))


class FactGroundingResolver:
    """将 `metric://`、`sql://`、`entity://` 实时解析为带 SHA-256 证据链的业务事实快照。"""

    async def ground(
        self,
        *,
        context_refs: list[str] | None = None,
        fact_bindings: dict[str, str] | None = None,
        as_of_iso: str | None = None,
    ) -> FactGroundingResult:
        now_iso = as_of_iso or utc_iso()
        out = FactGroundingResult()
        pairs: list[tuple[str | None, str]] = []
        for fkey, uri in (fact_bindings or {}).items():
            if uri and str(uri).strip():
                pairs.append((str(fkey).strip(), str(uri).strip()))
        for uri in (context_refs or []):
            s = str(uri or "").strip()
            if s and is_groundable_ref(s):
                pairs.append((None, s))

        if not pairs:
            return out

        try:
            from app.api import deps
            from app.data.engine import QueryLimits, masked_columns, run_query
            from app.data.entities import get_entity_by_key
            from app.data.guard import check as check_sql_guard
            from app.data.semantic_metrics import (
                authorized_metric_source_ids,
                compile_metric_sql,
                get_metric,
            )
            from app.db.base import SessionLocal
            from app.db.models import DataSource
            from sqlalchemy import select
        except ImportError:  # 独立无主平台依赖时安全跳过
            return out

        principal = deps.current_principal()
        restricted = deps.restricted()
        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, principal) if restricted else None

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
                        EvidenceRef(
                            claim=(
                                f"注入业务实体「{ent.label}」（{ent.key} v{ent.version}）已确认硬约束 {len(confirmed_hard)} 条"
                                + (f"、可执行动作 {len(confirmed_actions)} 项" if confirmed_actions else "")
                            ),
                            source=uri,
                            snapshot_time=now_iso,
                            formula_or_query=f"entity={ent.key} version={ent.version}",
                            artifact_sha256=_hash_payload(
                                {
                                    "entity": ent.key,
                                    "version": ent.version,
                                    "constraints": confirmed_hard,
                                    "actions": [a["capability"] for a in confirmed_actions],
                                }
                            ),
                            causal_grade="deterministic_formula",
                        )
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
                        from app.core.artifact_store import load as load_artifact
                        from app.db.models import Artifact, Run, Workflow

                        wf = await db.get(Workflow, wf_id)
                        if wf is None or wf.published_version is None:
                            out.unresolved_refs.append({"ref": uri, "reason": f"受管口径工作流 `{wf_id}` 不存在或尚未发布"})
                            continue
                        if restricted and not await deps.can_read_workflow(principal, wf.id):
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
                                    found_label = str((entry.get("label") or entry.get("name") or pick_key) if isinstance(entry, dict) else pick_key)
                                    break
                        if found_val is None:
                            out.unresolved_refs.append({"ref": uri, "reason": f"受管口径工作流「{wf.name}」最新运行未产出可提取指标值"})
                            continue
                        out.facts[fact_key] = found_val
                        out.fact_timestamps[fact_key] = now_iso
                        out.evidence_refs.append(
                            EvidenceRef(
                                claim=f"受管口径工作流「{wf.name}」指标「{found_label}」正式值 = {found_val}（映射至事实 `{fact_key}`）",
                                source=uri,
                                snapshot_time=now_iso,
                                formula_or_query=f"workflow={wf.id} v{wf.published_version} run={run_row.id}",
                                artifact_sha256=found_art_id,
                                causal_grade="deterministic_formula",
                            )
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
                        qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=5), principal=principal)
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
                            EvidenceRef(
                                claim=f"语义指标「{metric.name}」实测值 = {coerced}{metric.unit or ''}（映射至事实 `{fact_key}`）",
                                source=uri,
                                snapshot_time=now_iso,
                                formula_or_query=safe_sql,
                                artifact_sha256=_hash_payload({"metric": metric_key, "sql": safe_sql, "columns": cols, "rows": rows[:5]}),
                                causal_grade="deterministic_formula",
                            )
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
                        qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=5), principal=principal)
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

                        # 接入数据目录 7 类防错检查（存量列误加、漏有效记录过滤条件、连接膨胀求和等）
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
                            EvidenceRef(
                                claim=claim,
                                source=f"sql://{ds.name}",
                                snapshot_time=now_iso,
                                formula_or_query=sql_text,
                                artifact_sha256=_hash_payload({"datasource": ds.name, "sql": sql_text, "row": row_dict}),
                                causal_grade="deterministic_formula",
                            )
                        )
                        out.grounded_count += 1
                    except Exception as exc:  # noqa: BLE001
                        out.unresolved_refs.append({"ref": uri, "reason": f"SQL 实测拉取失败：{exc}"})
                    continue

        return out


fact_grounding_resolver = FactGroundingResolver()
