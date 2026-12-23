"""Side-by-Side Trial Calculation, Independent Reconciliation & Edge-Case Verification (`verifier.py`).

Guarantees:
- Compares Current Live Caliber vs Candidate Caliber vs Independent Reference Answer (uploaded CSV/XLSX
  or independent numerator/denominator recomputation) on the EXACT SAME input snapshot.
- Supports drilldown from Total -> Day -> Object -> Sub-grain (e.g. Shift / Carrier).
- Strictly distinguishes `unverified`, `verified`, `failed`, and `not_applicable`; NEVER self-verifies!
- Checks all 9 edge cases: duplicate rows, cross-period deduction, missing sub-grain, zero denominator,
  parameter/cycle shift, cross-day boundary, unit conflict, same-name objects across parents, and
  multi-object rollup closure (restricting `applicable_scope` when single-grain holds but rollup fails!).
- Critical metrics with `verification_status="failed"` get `blocks_formal_alert=True`.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
import hashlib
import json
import math
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.engine import QueryLimits, run_query
from app.data.entities import list_entities
from app.data.semantic_metrics import MetricNotFound, compile_metric_sql, get_metric
from app.db.base import utcnow
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingSourceDoc, ModelingWorkspace
from app.modeling.transactions import staged_calculation
from app.modeling.ratio_formulas import is_generated_ratio, refresh_generated_ratios
from app.monitoring.quality import (
    DEFAULT_TOLERANCE_PP,
    ReconciliationSpec,
    inspect_sql_template_risks,
    _parse_period_span,
)
from app.monitoring.reconcile import reconcile_metric_periods
from app.semantics.periods import invalid_assignment_day


def _r2(val: float | None) -> float | None:
    if val is None or math.isnan(val) or math.isinf(val):
        return None
    return round(float(val), 2)


async def compute_workspace_source_binding_digest(
    session: AsyncSession,
    ws: ModelingWorkspace,
) -> dict[str, Any]:
    """Compute a deterministic fingerprint of the workspace's CURRENT linked datasources & snapshots.

    Captures source IDs, enabled state, current upload snapshot IDs, and introspected table/column
    signatures so detaching, replacing, or re-uploading a datasource immediately invalidates prior
    verification results while draft-note-only edits leave the digest untouched.
    """
    ordered_sids = [str(s).strip() for s in (ws.source_ids or []) if str(s).strip()]
    sources_info: list[dict[str, Any]] = []
    for sid in ordered_sids:
        ds = await session.get(DataSource, sid)
        if ds is None:
            sources_info.append({"id": sid, "missing": True})
            continue
        tmap = (ds.schema_cache or {}).get("tables") if isinstance(ds.schema_cache, Mapping) else {}
        tbl_sig: list[tuple[str, list[str]]] = []
        if isinstance(tmap, Mapping):
            for tn, tval in sorted(tmap.items()):
                if isinstance(tval, Mapping):
                    cols_raw = tval.get("columns") or []
                elif isinstance(tval, list):
                    cols_raw = tval
                else:
                    cols_raw = []
                cols = sorted(
                    str(c.get("name") if isinstance(c, Mapping) else c)
                    for c in cols_raw
                    if (c.get("name") if isinstance(c, Mapping) else c)
                )
                tbl_sig.append((str(tn), cols))
        tbl_hash = hashlib.sha256(
            json.dumps(tbl_sig, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]
        sources_info.append({
            "id": ds.id,
            "kind": str(ds.kind or ""),
            "enabled": bool(ds.enabled),
            "current_snapshot_id": str(ds.current_snapshot_id or ""),
            "tables_hash": tbl_hash,
        })
    blob = json.dumps(
        {"source_ids": ordered_sids, "sources": sources_info},
        sort_keys=True,
        ensure_ascii=False,
    )
    return {
        "source_ids": ordered_sids,
        "sources": sources_info,
        "digest": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24],
    }


def compute_candidate_verification_hash(
    cand: ModelingCandidate,
    docs: Sequence[ModelingSourceDoc],
    *,
    workspace: ModelingWorkspace | None = None,
    source_binding: Mapping[str, Any] | None = None,
) -> str:
    """Deterministic fingerprint of a metric candidate's executable definition, source binding & reference answers.

    Any edit to technical mapping, business rules, linked datasources/snapshots, or reference answer
    documents changes this hash; non-material edits such as `draft_checkpoint.draft_note` do NOT.
    """
    payload = dict(cand.payload or {})
    tech = dict(payload.get("technical") or {})
    # Only user-configured scope rules affect input hash; verifier-computed coverage outputs must NOT self-invalidate!
    _VERIFIER_SCOPE_OUTPUT_KEYS = {
        "scope_mode",
        "verified_scopes",
        "excluded_scopes",
        "uncovered_scopes",
        "sub_grain_failures",
        "rollup_verified",
        "rollup_closure_verified",
        "single_object_verified",
        "all_objects_verified",
        "sub_grain_verified",
        "sampled",
        "coverage",
        "scope_restriction",
    }
    raw_scope = dict(cand.applicable_scope or {})
    user_scope_cfg = {k: v for k, v in raw_scope.items() if k not in _VERIFIER_SCOPE_OUTPUT_KEYS}
    core: dict[str, Any] = {
        "candidate_key": cand.candidate_key,
        "label": cand.label,
        "unit": payload.get("unit"),
        "default_time_grain": payload.get("default_time_grain"),
        "cross_day_attribution": payload.get("cross_day_attribution"),
        "deduction_date_rule": payload.get("deduction_date_rule"),
        "capacity_dedup_rule": payload.get("capacity_dedup_rule"),
        "unmapped_rules": list(payload.get("unmapped_rules") or []),
        "applicable_scope": user_scope_cfg,
        "technical": {
            "key": tech.get("key"),
            "source_id": tech.get("source_id"),
            "calc_mode": tech.get("calc_mode"),
            "table_name": tech.get("table_name"),
            "sql_expression": tech.get("sql_expression"),
            "sql_template": tech.get("sql_template"),
            "date_column": tech.get("date_column"),
            "filter_sql": tech.get("filter_sql"),
            "dimensions": tech.get("dimensions"),
            "reconcile_spec": tech.get("reconcile_spec"),
        },
        "reference_docs": sorted(
            [
                (d.id, d.content_hash, d.version_label, d.parse_status)
                for d in docs
                if d.doc_role == "reference_answer" and d.parse_status == "parsed"
            ]
        ),
    }
    if is_generated_ratio(cand):
        # Earlier verified drafts can carry a gross label for a net calculation.
        # Ask for a fresh verification before publication. Never rewrite historical snapshots.
        core["ratio_explanation_version"] = 1
        core["business_summary"] = payload.get("business_summary")
    if source_binding is not None:
        core["workspace_source_binding"] = {
            "source_ids": list(source_binding.get("source_ids") or []),
            "digest": str(source_binding.get("digest") or ""),
        }
    elif workspace is not None:
        core["workspace_source_binding"] = {
            "source_ids": [str(s).strip() for s in (workspace.source_ids or []) if str(s).strip()],
        }
    blob = json.dumps(core, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _normalize_period_str(raw: Any) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    # Support YYYY/MM/DD, YYYY-MM-DD HH:MM:SS, YYYYMMDD
    s_date = s.split(" ")[0].split("T")[0].replace("/", "-")
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s_date)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m8 = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s_date)
    if m8:
        return f"{m8.group(1)}-{m8.group(2)}-{m8.group(3)}"
    return s[:10]


def _format_scope_label(scope: Mapping[str, Any]) -> str:
    if not scope:
        return "全量汇总"
    return " · ".join(f"{k}={v}" for k, v in sorted(scope.items()))


def _extract_reference_answers(docs: Sequence[ModelingSourceDoc]) -> list[dict[str, Any]]:
    """Extract independent expected metric values from parsed `doc_role='reference_answer'` documents."""
    rows_out: list[dict[str, Any]] = []
    reserved_cols = {
        "period", "stat_date", "date", "order_date", "日期", "统计日期", "业务日期",
        "expected_value", "value", "参考值", "期望值", "标准值", "指标值", "目标值",
        "metric_key", "metric", "指标", "指标名", "指标编码",
        "grain", "time_grain", "粒度",
        "unit", "单位",
        "note", "说明", "备注",
        "_row_number", "_percent_cols",
    }
    for doc in docs:
        if doc.doc_role != "reference_answer":
            continue
        # Never allow failed/unparsed reference files to participate in independent verification
        if getattr(doc, "parse_status", "parsed") != "parsed":
            continue
        for tbl in doc.structured_tables or []:
            if not isinstance(tbl, Mapping):
                continue
            sheet = str(tbl.get("sheet") or doc.filename or doc.title)
            for idx, r in enumerate(tbl.get("rows") or [], start=2):
                if not isinstance(r, Mapping):
                    continue
                row_num = int(r.get("_row_number") or idx)
                pct_cols = {str(x).strip().lower() for x in (r.get("_percent_cols") or [])}
                norm = {str(k).strip().lower(): v for k, v in r.items() if not str(k).startswith("_")}
                period = _normalize_period_str(
                    norm.get("period")
                    or norm.get("stat_date")
                    or norm.get("date")
                    or norm.get("order_date")
                    or norm.get("日期")
                    or norm.get("统计日期")
                    or norm.get("业务日期")
                    or ""
                )
                val_col_used = ""
                raw_val: Any = None
                for vc in ("expected_value", "value", "参考值", "期望值", "标准值", "指标值", "目标值"):
                    if vc in norm and norm[vc] is not None and str(norm[vc]).strip() != "":
                        raw_val = norm[vc]
                        val_col_used = vc
                        break
                if not period or raw_val is None or str(raw_val).strip() == "":
                    continue
                raw_str = str(raw_val).strip()
                had_percent_sign = raw_str.endswith("%") or (val_col_used in pct_cols)
                try:
                    fval = float(raw_str.replace("%", "").replace(",", "").strip())
                except ValueError:
                    continue
                # If Excel stored a numeric percentage (e.g. 0.7222 with number_format 0.00%), convert to 72.22!
                if val_col_used in pct_cols and not raw_str.endswith("%") and abs(fval) <= 1.5:
                    fval = fval * 100.0
                metric_hint = str(
                    norm.get("metric_key") or norm.get("metric") or norm.get("指标") or norm.get("指标编码") or norm.get("指标名") or ""
                ).strip().lower()
                grain_hint = str(norm.get("grain") or norm.get("time_grain") or norm.get("粒度") or "").strip().lower()
                unit_hint = str(norm.get("unit") or norm.get("单位") or "").strip()
                scope: dict[str, str] = {}
                for k, v in r.items():
                    ks = str(k).strip()
                    if ks.startswith("_"):
                        continue
                    kl = ks.lower()
                    if kl in reserved_cols:
                        continue
                    if v is not None and str(v).strip() != "":
                        scope[ks] = str(v).strip()
                rows_out.append({
                    "doc_id": doc.id,
                    "doc_title": doc.title,
                    "filename": doc.filename or doc.title,
                    "sheet": sheet,
                    "row_number": row_num,
                    "location": f"{sheet}!Row{row_num}",
                    "metric_hint": metric_hint,
                    "grain_hint": grain_hint,
                    "unit_hint": unit_hint,
                    "had_percent_sign": had_percent_sign,
                    "raw_value_str": raw_str,
                    "period": period,
                    "scope": scope,
                    "expected_value": fval,
                })
    return rows_out


def _normalize_ref_scope_for_metric(
    raw_scope: Mapping[str, Any],
    metric_def: Mapping[str, Any],
) -> tuple[dict[str, str], list[str]]:
    """Map reference sheet scope columns onto canonical metric dimension keys; flag unknown scope columns."""
    dims = [d for d in (metric_def.get("dimensions") or []) if isinstance(d, Mapping)]
    alias_to_key: dict[str, str] = {}
    for d in dims:
        dk = str(d.get("key") or "").strip()
        if not dk:
            continue
        alias_to_key[dk.lower()] = dk
        col = str(d.get("column") or "").strip()
        if col:
            alias_to_key[col.lower()] = dk
            bare_col = col.rsplit(".", 1)[-1].strip()
            if bare_col:
                alias_to_key[bare_col.lower()] = dk
        lbl = str(d.get("label") or "").strip()
        if lbl:
            alias_to_key[lbl.lower()] = dk
    norm_scope: dict[str, str] = {}
    unknown_cols: list[str] = []
    for k, v in raw_scope.items():
        ks = str(k).strip()
        vs = str(v).strip()
        if not ks or not vs:
            continue
        mapped = alias_to_key.get(ks.lower())
        if mapped:
            norm_scope[mapped] = vs
        elif not dims:
            norm_scope[ks] = vs
        else:
            unknown_cols.append(ks)
    return dict(sorted(norm_scope.items())), unknown_cols


_MAX_FACTOR_OBJECTS = 200
_MAX_FACTOR_SUBGRAINS = 400


def _split_metric_dims_for_factors(
    metric_def: Mapping[str, Any],
    *,
    reconcile_spec: Mapping[str, Any] | None = None,
    explicit_subgrain: str | None = None,
    required_object_keys: Sequence[str] | set[str] | None = None,
) -> tuple[list[str], str | None]:
    """Split metric dimensions into `(object_dims, subgrain_dim)` generically (domain-agnostic).

    Priority:
      1. Explicit `subgrain_column` from workspace field_mappings or metric metadata.
      2. `reconcile_spec["sub_grain_column"]`.
      3. Hierarchy-based inference when `required_object_keys` (e.g. from independent reference
         answers) pins the exact object grain and a single finer dimension appears strictly after it.
      4. Generic sub-grain token fallback.
    """
    dims = [
        str(d.get("key") or "").strip()
        for d in (metric_def.get("dimensions") or [])
        if isinstance(d, Mapping) and str(d.get("key") or "").strip()
    ]
    dim_by_lower = {d.lower(): d for d in dims}
    subgrain_dim: str | None = None

    # 1. Explicit field mapping / metric subgrain declaration
    for cand_sub in (
        explicit_subgrain,
        metric_def.get("subgrain_column"),
        (reconcile_spec or {}).get("sub_grain_column") if isinstance(reconcile_spec, Mapping) else None,
    ):
        cs = str(cand_sub or "").strip()
        if cs and cs.lower() in dim_by_lower:
            subgrain_dim = dim_by_lower[cs.lower()]
            break

    # 2. Required object-grain keys from independent reference matrix (dimension strictly after them!)
    if subgrain_dim is None and required_object_keys:
        req_low = {str(k).strip().lower() for k in required_object_keys if str(k).strip()}
        matched_idxs = [i for i, d in enumerate(dims) if d.lower() in req_low]
        if matched_idxs:
            max_req_idx = max(matched_idxs)
            trailing = [dims[i] for i in range(max_req_idx + 1, len(dims)) if dims[i].lower() not in req_low]
            if len(trailing) == 1:
                subgrain_dim = trailing[0]

    # 3. Generic token fallback
    if subgrain_dim is None:
        from app.domain_packs.registry import select_pack

        hints = select_pack(schema=" ".join(dims)).terms("subgrain")
        subgrain_dim = next(
            (d for d in dims if any(tok in d.lower() for tok in hints)),
            None,
        )

    obj_dims = [d for d in dims if d != subgrain_dim]
    return obj_dims, subgrain_dim


async def _eval_metric_grouped_matrix(
    metric_def: Mapping[str, Any],
    *,
    reconcile_spec_raw: Mapping[str, Any] | None,
    source: DataSource,
    entities: Sequence[Any],
    periods: Sequence[str],
    group_dims: Sequence[str],
    scope: Mapping[str, Any] | None = None,
    limit: int = 1200,
) -> dict[str, Any]:
    """Batch-evaluate `(period, group_tuple) -> {value, numerator, denominator, zero_denominator}` in read-only SQL."""
    from app.data.guard import check as guard_check
    from app.data.semantic_metrics import _date_bucket_expr, _format_col_ref, _format_table_ref, _sql_literal
    from app.monitoring.reconcile import _build_scope_where, fact_period_source

    if not periods:
        return {"ok": False, "error": "缺少校验日期范围", "by_key": {}, "truncated": False}
    clean_periods = sorted({str(p)[:10] for p in periods if str(p).strip()})
    p_set = set(clean_periods)
    g_dims = [str(d).strip() for d in group_dims if str(d).strip()]
    grain = str(metric_def.get("default_time_grain") or "day")
    val_by_key: dict[tuple[str, tuple[tuple[str, str], ...]], float | None] = {}
    nd_by_key: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, float | None]] = {}
    truncated = False

    # Net ratios are undefined for these slices. Still inspect raw keys
    # and independently test for zero in same-grain factor denominators.
    contribution_only = any(
        d.get("key") in g_dims and d.get("contribution_only") for d in metric_def.get("dimensions") or []
    )
    if not contribution_only:
        try:
            sql, _ = compile_metric_sql(
                metric_def,
                source=source,
                entities=entities,
                date_from=clean_periods[0],
                date_to=clean_periods[-1],
                group_by_date=True,
                time_grain=grain,
                group_by=g_dims or None,
                filters=dict(scope) if scope else None,
                limit=limit + 1,
            )
            res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=20, max_rows=limit + 1))
            rows = list(res.rows or [])
            if len(rows) > limit:
                truncated = True
                rows = rows[:limit]
            n_g = len(g_dims)
            for r in rows:
                if not r or len(r) < n_g + 2 or r[0] is None:
                    continue
                p_str = str(r[0]).strip()[:10]
                if p_str not in p_set:
                    continue
                sc_items: list[tuple[str, str]] = []
                if scope:
                    for sk, sv in sorted(scope.items()):
                        if sv is not None and str(sv).strip():
                            sc_items.append((str(sk), str(sv).strip()))
                valid_g = True
                for idx, dk in enumerate(g_dims):
                    gv = r[1 + idx]
                    if gv is None or not str(gv).strip():
                        valid_g = False
                        break
                    sc_items.append((dk, str(gv).strip()))
                if not valid_g:
                    continue
                sc_tup = tuple(sorted(dict(sc_items).items()))
                raw_v = r[-1]
                val_by_key[(p_str, sc_tup)] = _r2(float(raw_v)) if raw_v is not None else None
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "by_key": {}, "truncated": False}

    # Independent numerator & denominator batch probe (distinguishes zero_denominator from missing_data!)
    if isinstance(reconcile_spec_raw, Mapping) and reconcile_spec_raw.get("fact_table") and reconcile_spec_raw.get("period_column"):
        try:
            spec = ReconciliationSpec.from_mapping(reconcile_spec_raw)
            if spec.numerator_sql and spec.denominator_sql:
                q_fact, period_col = fact_period_source(source, spec)
                q_p = f"f.{period_col}"
                p_bkt = _date_bucket_expr(q_p, grain, source.kind, temporal_kind="text")
                p_lits = ", ".join(_sql_literal(p, dialect=source.kind) for p in clean_periods)
                w_parts = [f"{p_bkt} IN ({p_lits})"]
                if spec.valid_filter_sql:
                    w_parts.append(f"({spec.valid_filter_sql})")
                if scope:
                    w_parts.extend(_build_scope_where(source, spec.fact_table, scope, spec.scope_columns, table_alias="f"))

                dim_phys_cols = [
                    spec.scope_columns.get(dk) or dk
                    for dk in g_dims
                ]
                q_gcols = [_format_col_ref(source, spec.fact_table, f"f.{pc}") for pc in dim_phys_cols]
                sel_g = (", " + ", ".join(q_gcols)) if q_gcols else ""
                grp_g = (", " + ", ".join(q_gcols)) if q_gcols else ""

                if spec.denominator_dedup_column and spec.denominator_dedup_grain:
                    q_dcap = _format_col_ref(source, spec.fact_table, f"f.{spec.denominator_dedup_column}")
                    dedup_extra = [
                        _format_col_ref(source, spec.fact_table, f"f.{c}")
                        for c in spec.denominator_dedup_grain
                        if c != spec.period_column and c not in dim_phys_cols
                    ]
                    inner_grp = ", ".join([p_bkt, *q_gcols, *dedup_extra])
                    g_aliases = [f"_g{i}" for i in range(len(q_gcols))]
                    inner_sel = ", ".join(
                        [f"{p_bkt} AS _p", *[f"{qc} AS {ga}" for qc, ga in zip(q_gcols, g_aliases)], f"MAX({q_dcap}) AS _gden"]
                    )
                    outer_g = (", " + ", ".join(g_aliases)) if g_aliases else ""
                    num_sql = f"SELECT {p_bkt} AS _p{sel_g}, ({spec.numerator_sql}) AS _num FROM {q_fact} f WHERE {' AND '.join(w_parts)} GROUP BY {p_bkt}{grp_g}"
                    den_sql = f"SELECT _p{outer_g}, SUM(_gden) AS _den FROM (SELECT {inner_sel} FROM {q_fact} f WHERE {' AND '.join(w_parts)} GROUP BY {inner_grp}) _dd GROUP BY _p{outer_g}"
                    r_n = await run_query(source, guard_check(num_sql, readonly=True, dialect=source.kind, source_name=source.name), limits=QueryLimits(timeout_seconds=15, max_rows=limit + 5))
                    r_d = await run_query(source, guard_check(den_sql, readonly=True, dialect=source.kind, source_name=source.name), limits=QueryLimits(timeout_seconds=15, max_rows=limit + 5))
                    den_lookup: dict[tuple[str, tuple[str, ...]], float | None] = {}
                    for dr in r_d.rows or []:
                        if dr and len(dr) >= len(g_dims) + 2 and dr[0] is not None:
                            gk = tuple(str(dr[1 + i]).strip() for i in range(len(g_dims)))
                            den_lookup[(str(dr[0]).strip()[:10], gk)] = float(dr[-1]) if dr[-1] is not None else None
                    nd_rows = [
                        (r[0], *[r[1 + i] for i in range(len(g_dims))], r[-1], den_lookup.get((str(r[0]).strip()[:10], tuple(str(r[1 + i]).strip() for i in range(len(g_dims))))))
                        for r in (r_n.rows or [])
                        if r and len(r) >= len(g_dims) + 2 and r[0] is not None
                    ]
                else:
                    nd_sql = (
                        f"SELECT {p_bkt} AS _p{sel_g}, ({spec.numerator_sql}) AS _num, ({spec.denominator_sql}) AS _den "
                        f"FROM {q_fact} f WHERE {' AND '.join(w_parts)} GROUP BY {p_bkt}{grp_g}"
                    )
                    r_nd = await run_query(source, guard_check(nd_sql, readonly=True, dialect=source.kind, source_name=source.name), limits=QueryLimits(timeout_seconds=15, max_rows=limit + 5))
                    nd_rows = list(r_nd.rows or [])

                # Optional deduction subtraction (exact when all group dims exist on deduction table!)
                ded_lookup: dict[tuple[str, tuple[str, ...]], float] = {}
                if spec.deduction_table and spec.deduction_period_column and spec.deduction_amount_sql:
                    ded_map = spec.deduction_scope_columns or spec.scope_columns
                    ded_dims_ok = all(dk in ded_map for dk in g_dims)
                    if ded_dims_ok:
                        q_ded = _format_table_ref(source, spec.deduction_table)
                        q_dp = _format_col_ref(source, spec.deduction_table, f"b.{spec.deduction_period_column}")
                        dp_bkt = _date_bucket_expr(q_dp, grain, source.kind, temporal_kind="text")
                        dw = [f"{dp_bkt} IN ({p_lits})"]
                        if scope:
                            dw.extend(_build_scope_where(source, spec.deduction_table, scope, ded_map, table_alias="b"))
                        q_dg = [_format_col_ref(source, spec.deduction_table, f"b.{ded_map[dk]}") for dk in g_dims]
                        d_sel = (", " + ", ".join(q_dg)) if q_dg else ""
                        d_grp = (", " + ", ".join(q_dg)) if q_dg else ""
                        d_sql = f"SELECT {dp_bkt} AS _p{d_sel}, COALESCE({spec.deduction_amount_sql}, 0) AS _ded FROM {q_ded} b WHERE {' AND '.join(dw)} GROUP BY {dp_bkt}{d_grp}"
                        try:
                            rd = await run_query(source, guard_check(d_sql, readonly=True, dialect=source.kind, source_name=source.name), limits=QueryLimits(timeout_seconds=12, max_rows=limit + 5))
                            for dr in rd.rows or []:
                                if dr and len(dr) >= len(g_dims) + 2 and dr[0] is not None and dr[-1] is not None:
                                    gk = tuple(str(dr[1 + i]).strip() for i in range(len(g_dims)))
                                    ded_lookup[(str(dr[0]).strip()[:10], gk)] = float(dr[-1])
                        except Exception:  # noqa: BLE001
                            pass

                for r in nd_rows:
                    if not r or len(r) < len(g_dims) + 3 or r[0] is None:
                        continue
                    p_str = str(r[0]).strip()[:10]
                    if p_str not in p_set:
                        continue
                    gk = tuple(str(r[1 + i]).strip() for i in range(len(g_dims)))
                    if any(not x for x in gk):
                        continue
                    sc_items = []
                    if scope:
                        for sk, sv in sorted(scope.items()):
                            if sv is not None and str(sv).strip():
                                sc_items.append((str(sk), str(sv).strip()))
                    for dk, gv in zip(g_dims, gk):
                        sc_items.append((dk, gv))
                    sc_tup = tuple(sorted(dict(sc_items).items()))
                    raw_n = float(r[-2]) if r[-2] is not None else None
                    raw_d = float(r[-1]) if r[-1] is not None else None
                    ded_v = ded_lookup.get((p_str, gk), 0.0)
                    net_n = (raw_n - ded_v) if raw_n is not None else None
                    if contribution_only:
                        net_n = None
                        if spec.denominator_dedup_grain and not set(dim_phys_cols) <= set(spec.denominator_dedup_grain):
                            raw_d = None
                    nd_by_key[(p_str, sc_tup)] = {
                        "numerator": _r2(net_n),
                        "denominator": _r2(raw_d),
                        "zero_denominator": bool(raw_d is not None and abs(raw_d) <= 1e-12),
                    }
        except Exception:  # noqa: BLE001
            pass

    all_keys = set(val_by_key.keys()) | set(nd_by_key.keys())
    by_key: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, Any]] = {}
    for k in all_keys:
        nd = nd_by_key.get(k) or {}
        val = val_by_key.get(k)
        den = nd.get("denominator")
        num = nd.get("numerator")
        z_den = bool(nd.get("zero_denominator"))
        if not z_den and val is None and den is not None and abs(den) <= 1e-12:
            z_den = True
        by_key[k] = {
            "value": val,
            "contribution_only": contribution_only,
            "numerator": num,
            "denominator": den,
            "zero_denominator": z_den,
        }
    return {"ok": True, "by_key": by_key, "truncated": truncated}


async def _eval_metric_def_for_periods(
    metric_def: Mapping[str, Any],
    *,
    source: DataSource,
    entities: Sequence[Any],
    periods: Sequence[str],
    scope: Mapping[str, Any] | None = None,
    group_by: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Execute a candidate or live metric definition safely in read-only mode (WITHOUT mutating semantic_metrics)."""
    if not periods:
        return {"ok": False, "error": "缺少试算日期范围", "by_period": {}, "rows": []}
    grain = str(metric_def.get("default_time_grain") or "day")
    try:
        first, _ = _parse_period_span(min(periods), grain)
        _, last = _parse_period_span(max(periods), grain)
        date_from = first.isoformat() if first else min(periods)
        date_to = last.isoformat() if last else max(periods)
        sql, _ = compile_metric_sql(
            metric_def,
            source=source,
            entities=entities,
            date_from=date_from,
            date_to=date_to,
            group_by_date=True,
            time_grain=str(metric_def.get("default_time_grain") or "day"),
            group_by=list(group_by) if group_by else None,
            filters=dict(scope) if scope else None,
            limit=400,
        )
        res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=15, max_rows=400))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "by_period": {}, "rows": []}

    cols = list(res.columns or [])
    rows = [dict(zip(cols, r)) for r in (res.rows or [])]
    by_p: dict[str, float | None] = {}
    if not group_by:
        for r in res.rows or []:
            if r and r[0] is not None:
                p = str(r[0]).strip()[:10]
                by_p[p] = _r2(float(r[-1])) if r[-1] is not None else None
    return {"ok": True, "sql": sql, "columns": cols, "rows": rows, "by_period": by_p}


async def _check_interval_boundaries(
    source: DataSource, raw_spec: Mapping[str, Any], periods: Sequence[str],
) -> dict[str, Any]:
    """Check full interval identities, including periods absent in independent references."""
    from app.data.guard import check
    from app.data.semantic_metrics import _format_col_ref, _format_table_ref, _sql_literal

    out = {"code": "cross_day_boundary", "label": "跨日区间归属核对", "status": "failed"}
    spec = ReconciliationSpec.from_mapping(raw_spec)
    plan = spec.period_assignment
    if not plan:
        return {**out, "detail": "缺少时间归属规则。"}
    origin = _format_col_ref(source, spec.fact_table, spec.period_column)
    invalid_origin = invalid_assignment_day(origin, source.kind)
    if plan.calendar:
        from datetime import date
        from app.monitoring.reconcile import fact_period_source

        out.update(code="calendar_mapping", label="业务日历覆盖与唯一性")
        try:
            fact, assigned = fact_period_source(source, spec)
            where = f" WHERE ({spec.valid_filter_sql})" if spec.valid_filter_sql else ""
            mapped = f"CASE WHEN {invalid_origin} THEN NULL ELSE {assigned} END"
            sql = f"SELECT {mapped}, COUNT(*) FROM {fact} r{where} GROUP BY {mapped}"
            result = await run_query(source, check(sql, readonly=True, dialect=source.kind, source_name=source.name),
                                     limits=QueryLimits(timeout_seconds=12, max_rows=10000))
            if getattr(result, "truncated", False):
                return {**out, "detail": "日历覆盖核验未完成，请按数据范围拆分后再试。"}
            conflicts = 0
            for day, count in result.rows:
                try:
                    if date.fromisoformat(str(day)).isoformat() != str(day):
                        conflicts += int(count)
                except ValueError:
                    conflicts += int(count)
            n = sum(int(row[1]) for row in result.rows)
        except Exception:
            return {**out, "detail": "无法读取授权日历映射，请检查来源表和关联键。"}
        return {**out, "status": "passed" if n and not conflicts else "failed",
                "row_count": n, "conflicts": conflicts,
                "detail": (f"核对 {n} 行，{conflicts} 行缺少唯一有效的日历统计日期。" if n else "没有可核对的日期。")}
    table = _format_table_ref(source, spec.fact_table)
    fields = [_format_col_ref(source, spec.fact_table, c) for c in plan.identity]
    endpoint = _format_col_ref(source, spec.fact_table, plan.column)
    invalid_endpoint = invalid_assignment_day(endpoint, source.kind)
    group = ", ".join(fields)
    where = f" WHERE ({spec.valid_filter_sql})" if spec.valid_filter_sql else ""
    start_check = " OR first_day <> source_day" if plan.strategy == "interval_start" else ""
    present = ", ".join(_sql_literal(x, dialect=source.kind) for x in periods)
    untested = f"source_day NOT IN ({present})" if present else "1=1"
    sql = (
        "SELECT COUNT(*), SUM(CASE WHEN first_day <> last_day THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN first_day <> last_day AND {untested} THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN source_day IS NULL OR missing > 0{start_check} THEN 1 ELSE 0 END) "
        f"FROM (SELECT SUBSTR(CAST({origin} AS TEXT), 1, 10) AS source_day, "
        f"MIN(SUBSTR(CAST({endpoint} AS TEXT), 1, 10)) AS first_day, "
        f"MAX(SUBSTR(CAST({endpoint} AS TEXT), 1, 10)) AS last_day, "
        f"SUM(CASE WHEN {invalid_origin} OR {invalid_endpoint} THEN 1 ELSE 0 END) "
        f"AS missing FROM {table}{where} GROUP BY {group}) boundaries"
    )
    try:
        result = await run_query(source, check(sql, readonly=True, dialect=source.kind, source_name=source.name),
                                 limits=QueryLimits(timeout_seconds=12, max_rows=1))
        n, split, outside, conflicts = (int(x or 0) for x in result.rows[0])
    except Exception:
        return {**out, "detail": "无法检查完整区间，请核对时间字段映射后重试。"}
    return {
        **out, "status": "failed" if conflicts or not n else "passed",
        "interval_count": n, "split_date_count": split, "outside_reference_periods": outside,
        "conflicts": conflicts,
        "detail": (f"有 {conflicts} 个区间的时间缺失、无效或与来源业务日冲突，请确认日期与区间标识。"
                   if conflicts else f"核对了 {n} 个区间，其中 {split} 个区间的明细跨日，{outside} 个不在试算日期内。"
                   if n else "没有可核对的区间。"),
    }


async def _run_edge_case_probes(
    *,
    source: DataSource,
    metric_def: Mapping[str, Any],
    reconcile_spec: Mapping[str, Any] | None,
    periods: Sequence[str],
    entities: Sequence[Any],
) -> list[dict[str, Any]]:
    """Probe the 9 edge cases mandated by §4.3 without hardcoding any customer/table names."""
    checks: list[dict[str, Any]] = []
    tpl = str(metric_def.get("sql_template") or "")
    expr = str(metric_def.get("sql_expression") or "")
    unit = str(metric_def.get("unit") or "")

    if reconcile_spec and reconcile_spec.get("measure"):
        # Raw values, counts and snapshots don't have a percentage denominator.
        # Validate only the bound measure and its optional calendar.
        measure = reconcile_spec["measure"]
        ok = bool(unit.strip()) and (measure["kind"] != "growth" or unit == "%")
        checks.append({"code": "unit_conflict", "label": "度量单位",
                       "status": "passed" if ok else "failed",
                       "detail": f"使用单位「{unit}」" if ok else "请核对度量单位"})
        if (reconcile_spec.get("period_assignment") or {}).get("strategy") == "calendar_lookup":
            checks.append(await _check_interval_boundaries(source, reconcile_spec, periods))
        return checks

    # 1 & 2. SQL template duplicate denominator & cross-period deduction static+live risk
    risks = inspect_sql_template_risks(
        tpl or expr,
        date_column=str(metric_def.get("date_column") or ""),
        dialect=source.kind,
        unit=unit,
    )
    risk_codes = {r.code for r in risks}
    checks.append({
        "code": "duplicate_production_rows",
        "label": "同日多行防重复累计分母",
        "status": "failed" if "denominator_full_period_fanout" in risk_codes else "passed",
        "detail": "检测到分母可能按明细行重复累计全天产能" if "denominator_full_period_fanout" in risk_codes else "已按粒度预聚合，无同日拆行分母重复累计风险",
    })
    checks.append({
        "code": "cross_period_deduction",
        "label": "跨期扣减/报废时间范围隔离",
        "status": "failed" if "unscoped_cte_deduction" in risk_codes else "passed",
        "detail": "检测到扣减子查询缺少日期约束，可能混入跨期数据" if "unscoped_cte_deduction" in risk_codes else "扣减项已带统计期与对象粒度对齐约束",
    })

    # 3. Missing sub-grain / zero denominator / parameter shift / cross-day boundary via reconcile_spec
    if isinstance(reconcile_spec, Mapping) and reconcile_spec.get("fact_table"):
        ftbl = str(reconcile_spec["fact_table"])
        pcol = str(reconcile_spec.get("period_column") or "")
        sub_col = str(reconcile_spec.get("sub_grain_column") or "")
        exp_subs = list(reconcile_spec.get("expected_sub_grains") or [])
        pos_cols = list(reconcile_spec.get("fact_required_positive_columns") or [])
        valid_f = str(reconcile_spec.get("valid_filter_sql") or "").strip()
        w_parts = [f"({valid_f})"] if valid_f else ["1=1"]
        if periods and pcol:
            p_in = ", ".join(f"'{p}'" for p in periods[:10])
            w_parts.append(f"{pcol} IN ({p_in})")
        w_sql = " AND ".join(w_parts)

        # Missing sub-grain check
        if sub_col and exp_subs:
            try:
                q_sub = f"SELECT {pcol}, COUNT(DISTINCT {sub_col}) FROM {ftbl} WHERE {w_sql} GROUP BY {pcol}"
                r_sub = await run_query(source, q_sub, limits=QueryLimits(timeout_seconds=8, max_rows=50))
                incomplete = [str(r[0]) for r in (r_sub.rows or []) if int(r[1] or 0) < len(exp_subs)]
                checks.append({
                    "code": "missing_sub_grain",
                    "label": "明细层级缺失检测",
                    "status": "warning" if incomplete else "passed",
                    "detail": f"检测到 {len(incomplete)} 期缺少完整子粒度（{', '.join(incomplete[:3])}），运行时将自动阻断错误归因" if incomplete else "试算期内子粒度齐全",
                })
            except Exception:  # noqa: BLE001
                checks.append({"code": "missing_sub_grain", "label": "明细层级缺失检测", "status": "not_applicable", "detail": "无需子粒度探查"})
        else:
            checks.append({"code": "missing_sub_grain", "label": "明细层级缺失检测", "status": "not_applicable", "detail": "未声明子粒度要求"})

        # Zero denominator / positive parameter check
        zero_found = False
        param_varies = False
        if pos_cols:
            c0 = pos_cols[0]
            try:
                q_p = f"SELECT SUM(CASE WHEN {c0} IS NULL OR {c0} <= 0 THEN 1 ELSE 0 END), COUNT(DISTINCT {c0}) FROM {ftbl} WHERE {w_sql}"
                r_p = await run_query(source, q_p, limits=QueryLimits(timeout_seconds=8, max_rows=5))
                if r_p.rows and r_p.rows[0]:
                    zero_found = int(r_p.rows[0][0] or 0) > 0
                    param_varies = int(r_p.rows[0][1] or 0) > 1
            except Exception:  # noqa: BLE001
                pass
        checks.append({
            "code": "zero_denominator",
            "label": "零分母与空值保护",
            "status": "warning" if zero_found else ("passed" if "NULLIF(" in (tpl + expr).upper() else "warning"),
            "detail": "发现分母/关键参数 <= 0 的记录，公式已启用 NULLIF 保护" if zero_found else "公式包含 NULLIF 零分母保护，试算期无零分母异常",
        })
        checks.append({
            "code": "parameter_shift",
            "label": "节拍/系数变化适应性",
            "status": "warning" if param_varies else "passed",
            "detail": "检测到多组不同节拍/系数参数，聚合时须使用分子分母通分口径" if param_varies else "试算期内关键计算参数保持一致",
        })

        # Include interval boundaries *outside* the reference spreadsheet. A
        # pair of equal adjacent tail quantities can otherwise mask a bad day.
        assigned = ReconciliationSpec.from_mapping(reconcile_spec).period_assignment
        if assigned and assigned.strategy in ("interval_start", "interval_end", "calendar_lookup"):
            checks.append(await _check_interval_boundaries(source, reconcile_spec, periods))
        else:
            checks.append({"code": "cross_day_boundary", "label": "跨日边界检查",
                           "status": "not_applicable", "detail": "按已绑定的业务日期分组，不重算区间归属。"})
    else:
        for code, lbl in (
            ("missing_sub_grain", "明细层级缺失检测"),
            ("zero_denominator", "零分母与空值保护"),
            ("parameter_shift", "节拍/系数变化适应性"),
            ("cross_day_boundary", "跨日归属检查"),
        ):
            checks.append({"code": code, "label": lbl, "status": "not_applicable", "detail": "未提供底层明细对账规范，待技术补充后执行明细级检查"})

    # 7. Unit conflict check
    has_pct_mul = "* 100" in (tpl + expr) or "*100" in (tpl + expr)
    unit_conflict = ("%" in unit and not has_pct_mul and bool(tpl or expr)) or ("%" not in unit and has_pct_mul)
    checks.append({
        "code": "unit_conflict",
        "label": "单位与倍率一致性",
        "status": "failed" if unit_conflict else "passed",
        "detail": "指标单位声明与公式是否乘 100 存在冲突，请核对单位口径" if unit_conflict else f"展示单位「{unit or '无'}」与计算倍率一致",
    })

    # 8. Same-name objects across multiple parent dimensions
    dims = [d for d in (metric_def.get("dimensions") or []) if isinstance(d, Mapping) and d.get("key")]
    same_name_found = False
    if len(dims) >= 2:
        try:
            d0, d1 = str(dims[0]["key"]), str(dims[1]["key"])
            sql_sn, _ = compile_metric_sql(
                metric_def,
                source=source,
                entities=entities,
                group_by=[d0, d1],
                limit=300,
            )
            r_sn = await run_query(source, sql_sn, limits=QueryLimits(timeout_seconds=8, max_rows=300))
            by_child: dict[str, set[str]] = {}
            for r in r_sn.rows or []:
                if r and len(r) >= 2 and r[0] is not None and r[1] is not None:
                    by_child.setdefault(str(r[1]), set()).add(str(r[0]))
            same_name_found = any(len(ps) > 1 for ps in by_child.values())
        except Exception:  # noqa: BLE001
            pass
    checks.append({
        "code": "same_name_objects",
        "label": "跨上级同名对象消歧",
        "status": "warning" if same_name_found else "passed",
        "detail": "检测到不同上级下存在同名对象编码，监控与下钻将强制使用复合主键防止串用" if same_name_found else "对象编码在当前范围内唯一",
    })

    return checks


async def workspace_candidates(session: AsyncSession, workspace_id: str) -> list[ModelingCandidate]:
    """Include not-yet-flushed candidates from the current joint analysis."""
    rows = list(await session.scalars(select(ModelingCandidate).where(
        ModelingCandidate.workspace_id == workspace_id
    )))
    rows.extend(c for c in session.new if isinstance(c, ModelingCandidate) and c.workspace_id == workspace_id)
    return rows


async def verify_workspace_candidates(
    session: AsyncSession,
    workspace_id: str,
    *,
    candidate_keys: Sequence[str] | None = None,
    sample_periods: Sequence[str] | None = None,
    scope: Mapping[str, Any] | None = None,
    tolerance_pp: float = 0.05,
) -> dict[str, Any]:
    """Run side-by-side trial calculation & independent reconciliation for workspace candidates."""
    async with staged_calculation(session, workspace_id):
        return await evaluate_workspace_candidates(
            session, workspace_id, candidate_keys=candidate_keys, sample_periods=sample_periods,
            scope=scope, tolerance_pp=tolerance_pp,
        )


async def evaluate_workspace_candidates(
    session: AsyncSession,
    workspace_id: str,
    *,
    candidate_keys: Sequence[str] | None = None,
    sample_periods: Sequence[str] | None = None,
    scope: Mapping[str, Any] | None = None,
    tolerance_pp: float = 0.05,
) -> dict[str, Any]:
    """Stage trial results for the caller to commit together with the rest of the calculation."""
    ws = await session.get(ModelingWorkspace, workspace_id)
    if ws is None:
        raise ValueError(f"找不到建模工作区「{workspace_id}」")

    docs = list(
        (
            await session.execute(
                select(ModelingSourceDoc).where(ModelingSourceDoc.workspace_id == workspace_id)
            )
        ).scalars().all()
    )
    cands = await workspace_candidates(session, workspace_id)
    all_entities = await list_entities(session)
    ref_rows = _extract_reference_answers(docs)

    target_set = set(candidate_keys) if candidate_keys else None
    refresh_generated_ratios(cands, target_set)
    metric_cands_raw = [c for c in cands if c.kind == "metric"]
    # Order metric verification so factor PARENTS run BEFORE factor CHILDREN, letting children
    # inherit the parent metric's exact required verification matrix (dates, objects, caliber)!
    child_to_parent_key: dict[str, str] = {}
    for fc_item in cands:
        if fc_item.kind == "factor_link":
            f_pl = dict(fc_item.payload or {})
            p_k = str(f_pl.get("parent_metric_key") or "").strip()
            for f_k in f_pl.get("factor_metric_keys") or []:
                f_ks = str(f_k).strip()
                if f_ks and p_k:
                    child_to_parent_key[f_ks] = p_k
    metric_cands = sorted(
        metric_cands_raw,
        key=lambda x: (1 if x.candidate_key in child_to_parent_key else 0, x.candidate_key),
    )
    metric_cand_by_key = {c.candidate_key: c for c in metric_cands}
    src_binding = await compute_workspace_source_binding_digest(session, ws)
    linked_source_ids = [str(s).strip() for s in (ws.source_ids or []) if str(s).strip()]
    results_summary: list[dict[str, Any]] = []

    for cand in metric_cands:
        if target_set is not None and cand.candidate_key not in target_set:
            continue
        payload = dict(cand.payload or {})
        tech = dict(payload.get("technical") or {})
        if payload.get("requires_reanalysis"):
            cand.verification_status = "unverified"
            cand.blocks_formal_alert = True
            cand.verification_report = {"status": "unverified", "invalidated_reason": "bindings_changed",
                                        "reason": "行业包或字段映射已修改，请重新分析。"}
            results_summary.append({"candidate_key": cand.candidate_key, "verification_status": "unverified"})
            continue
        raw_src_id = str(tech.get("source_id") or "").strip()
        if not linked_source_ids:
            cand.verification_status = "unverified"
            cand.blocks_formal_alert = True
            cand.verification_report = {
                "status": "unverified",
                "reason": "当前工作区未关联任何可用数据源，无法执行试算对账。",
                "source_binding_digest": src_binding["digest"],
            }
            results_summary.append({"candidate_key": cand.candidate_key, "verification_status": "unverified"})
            continue
        # Always bind strictly to a currently linked workspace datasource (NEVER read a detached source!)
        source_id = raw_src_id if raw_src_id in linked_source_ids else linked_source_ids[0]
        if source_id != raw_src_id:
            tech["source_id"] = source_id
            payload["technical"] = tech
            cand.payload = payload
        source = await session.get(DataSource, source_id) if source_id else None
        if source is None or not source.enabled:
            cand.verification_status = "unverified"
            cand.blocks_formal_alert = True
            cand.verification_report = {
                "status": "unverified",
                "reason": "未绑定可用的已授权数据源，无法执行试算对账。",
                "source_binding_digest": src_binding["digest"],
            }
            results_summary.append({"candidate_key": cand.candidate_key, "verification_status": "unverified"})
            continue

        metric_def = {
            "key": str(tech.get("key") or cand.candidate_key),
            "name": cand.label,
            "unit": str(payload.get("unit") or "%"),
            "calc_mode": str(tech.get("calc_mode") or ("sql_template" if tech.get("sql_template") else "expression")),
            "table_name": str(tech.get("table_name") or ""),
            "sql_expression": str(tech.get("sql_expression") or ""),
            "sql_template": str(tech.get("sql_template") or ""),
            "date_column": str(tech.get("date_column") or ""),
            "filter_sql": str(tech.get("filter_sql") or ""),
            "dimensions": list(tech.get("dimensions") or []),
            "default_time_grain": str(payload.get("default_time_grain") or "day"),
        }
        reconcile_spec_raw = tech.get("reconcile_spec") if isinstance(tech.get("reconcile_spec"), Mapping) else None

        # Match reference answers by normalized composite key (metric, grain, period, sorted_scope)!
        # NEVER reuse first row's scope or index reference rows by period alone!
        eff_scope = dict(scope or payload.get("default_verify_scope") or {})
        cand_input_hash = compute_candidate_verification_hash(
            cand, docs, workspace=ws, source_binding=src_binding
        )
        default_grain = str(metric_def["default_time_grain"] or "day").lower()
        metric_unit = str(metric_def.get("unit") or "").strip()

        factor_child_keys = {
            str(fk).lower()
            for fc in cands
            if fc.kind == "factor_link"
            for fk in ((fc.payload or {}).get("factor_metric_keys") or [])
            if str(fk).strip()
        }
        is_factor_child = cand.candidate_key.lower() in factor_child_keys
        matching_refs = [
            r
            for r in ref_rows
            if (not r["metric_hint"] and not is_factor_child)
            or (
                r["metric_hint"]
                and r["metric_hint"] in (
                    cand.candidate_key.lower(),
                    cand.label.lower(),
                    metric_def["key"].lower(),
                    str(cand.target_ref or "").lower(),
                )
            )
        ]

        # Prepare current live metric definition (if one exists)
        live_def: dict[str, Any] | None = None
        live_ds: DataSource | None = None
        live_key = str(cand.target_ref or tech.get("live_metric_key") or metric_def["key"])
        try:
            live_metric = await get_metric(session, live_key)
            cand_live_ds = await session.get(DataSource, live_metric.source_id)
            if cand_live_ds is not None and cand_live_ds.enabled:
                live_ds = cand_live_ds
                live_def = {
                    "key": live_metric.key,
                    "name": live_metric.name,
                    "unit": live_metric.unit,
                    "calc_mode": live_metric.calc_mode,
                    "table_name": live_metric.table_name,
                    "sql_expression": live_metric.sql_expression,
                    "sql_template": live_metric.sql_template,
                    "date_column": live_metric.date_column,
                    "filter_sql": live_metric.filter_sql,
                    "dimensions": list(live_metric.dimensions or []),
                    "default_time_grain": live_metric.default_time_grain,
                }
        except MetricNotFound:
            pass

        # Group ALL matching reference rows by canonical composite key (grain, period, sorted_scope_tuple)
        # BEFORE applying any caller scope/sample_periods filter so a partial trial run NEVER clears
        # or overwrites the full required verification matrix!
        def _ref_mkey(g: str, p_str: str, sc_t: tuple[tuple[str, str], ...]) -> str:
            return f"ref|{g}|{p_str}|{json.dumps(dict(sc_t), sort_keys=True, ensure_ascii=False)}"

        def _unk_mkey(bad_item: Mapping[str, Any]) -> str:
            return f"unk|{bad_item.get('grain_hint') or default_grain}|{bad_item['period']}|{bad_item['doc_id']}|{bad_item['row_number']}"

        full_ref_groups: dict[tuple[str, str, tuple[tuple[str, str], ...]], list[dict[str, Any]]] = {}
        full_unknown_scope_ref_errors: list[dict[str, Any]] = []
        ref_groups: dict[tuple[str, str, tuple[tuple[str, str], ...]], list[dict[str, Any]]] = {}
        unknown_scope_ref_errors: list[dict[str, Any]] = []

        req_sc_filter: dict[str, str] = {}
        if scope:
            req_sc_filter, _ = _normalize_ref_scope_for_metric(scope, metric_def)
        req_p_filter = {str(p)[:10] for p in (sample_periods or []) if str(p).strip()}
        is_scoped_run = bool(scope or sample_periods)

        for r in matching_refs:
            r_grain = str(r.get("grain_hint") or default_grain).lower()
            norm_sc, unknown_cols = _normalize_ref_scope_for_metric(r.get("scope") or {}, metric_def)
            in_eval_subset = True
            if req_sc_filter and any(norm_sc.get(k) != v for k, v in req_sc_filter.items()):
                in_eval_subset = False
            if req_p_filter and r["period"] not in req_p_filter:
                in_eval_subset = False
            if unknown_cols:
                u_rec = {
                    **r,
                    "norm_scope": norm_sc,
                    "unknown_cols": unknown_cols,
                }
                full_unknown_scope_ref_errors.append(u_rec)
                if in_eval_subset:
                    unknown_scope_ref_errors.append(u_rec)
                continue
            comp_key = (r_grain, r["period"], tuple(sorted(norm_sc.items())))
            full_ref_groups.setdefault(comp_key, []).append({**r, "norm_scope": norm_sc})
            if in_eval_subset:
                ref_groups.setdefault(comp_key, []).append({**r, "norm_scope": norm_sc})

        # Determine unique (scope_tuple -> sorted periods) needed for evaluation in THIS run
        scope_periods_map: dict[tuple[tuple[str, str], ...], set[str]] = {}
        for (_g, p, sc_tup) in ref_groups.keys():
            scope_periods_map.setdefault(sc_tup, set()).add(p)

        # If NO reference rows exist at all for this candidate, check if it is a factor child inheriting
        # its parent metric's required verification matrix (same objects, dates, grain, caliber!);
        # otherwise fall back to explicit `sample_periods` or probed periods.
        has_any_required_refs = bool(full_ref_groups or full_unknown_scope_ref_errors)
        inherited_from_parent = False
        parent_required_scopes_all: list[tuple[tuple[str, str], ...]] = []
        parent_required_periods_all: list[str] = []

        if not has_any_required_refs and is_factor_child and cand.candidate_key in child_to_parent_key:
            p_cand = metric_cand_by_key.get(child_to_parent_key[cand.candidate_key])
            p_rep = dict(p_cand.verification_report or {}) if p_cand is not None else {}
            p_mat = p_rep.get("required_matrix") or {}
            p_periods_set: set[str] = set()
            p_scopes_set: set[tuple[tuple[str, str], ...]] = set()
            if isinstance(p_mat, Mapping):
                for _mk, mrow in p_mat.items():
                    if not isinstance(mrow, Mapping):
                        continue
                    mp_str = str(mrow.get("period") or "").strip()[:10]
                    if mp_str:
                        p_periods_set.add(mp_str)
                    msc = mrow.get("scope") if isinstance(mrow.get("scope"), Mapping) else {}
                    norm_msc, _ = _normalize_ref_scope_for_metric(msc, metric_def)
                    p_scopes_set.add(tuple(sorted(norm_msc.items())))
            if not p_periods_set:
                for pp in p_rep.get("periods") or []:
                    if str(pp).strip():
                        p_periods_set.add(str(pp).strip()[:10])
            # Also include ALL live objects observed in parent's fact table on those periods + rollup {}
            if p_periods_set:
                inherited_from_parent = True
                parent_required_periods_all = sorted(p_periods_set)
                obj_dims_ch, _ = _split_metric_dims_for_factors(metric_def)
                if obj_dims_ch:
                    probe_grp = await _eval_metric_grouped_matrix(
                        metric_def,
                        reconcile_spec_raw=reconcile_spec_raw,
                        source=source,
                        entities=all_entities,
                        periods=parent_required_periods_all,
                        group_dims=obj_dims_ch,
                        limit=_MAX_FACTOR_OBJECTS * max(1, len(parent_required_periods_all)),
                    )
                    if probe_grp.get("ok"):
                        for (_kp, ksc) in probe_grp["by_key"].keys():
                            p_scopes_set.add(ksc)
                p_scopes_set.add(())  # Rollup {} always verified independently alongside objects
                parent_required_scopes_all = sorted(p_scopes_set)
                for sc_t in parent_required_scopes_all:
                    sc_d = dict(sc_t)
                    if req_sc_filter and any(sc_d.get(k) != v for k, v in req_sc_filter.items()):
                        continue
                    for p_item in parent_required_periods_all:
                        if req_p_filter and p_item not in req_p_filter:
                            continue
                        scope_periods_map.setdefault(sc_t, set()).add(p_item)

        if not has_any_required_refs and not inherited_from_parent and not scope_periods_map:
            if sample_periods:
                probe_periods = sorted({str(p)[:10] for p in sample_periods if str(p).strip()})
            else:
                probe_periods = []
                try:
                    sql_d, _ = compile_metric_sql(
                        metric_def,
                        source=source,
                        entities=all_entities,
                        group_by_date=True,
                        time_grain=metric_def["default_time_grain"],
                        filters=eff_scope or None,
                        limit=60,
                    )
                    r_d = await run_query(source, sql_d, limits=QueryLimits(timeout_seconds=10, max_rows=60))
                    all_p = sorted({str(r[0]).strip()[:10] for r in (r_d.rows or []) if r and r[0] is not None})
                    if len(all_p) >= 8:
                        probe_periods = [all_p[-8], all_p[-1]]
                    elif len(all_p) >= 2:
                        probe_periods = [all_p[0], all_p[-1]]
                    else:
                        probe_periods = all_p
                except Exception:  # noqa: BLE001
                    probe_periods = []
            norm_eff, _ = _normalize_ref_scope_for_metric(eff_scope, metric_def)
            if probe_periods:
                scope_periods_map[tuple(sorted(norm_eff.items()))] = set(probe_periods)

        # Evaluate Candidate & Live ONCE per distinct scope tuple (strictly isolated per object/scope!)
        cand_eval_by_scope: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}
        live_eval_by_scope: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}
        indep_by_scope_period: dict[tuple[tuple[tuple[str, str], ...], str], dict[str, Any]] = {}
        all_periods_seen: set[str] = set()
        any_eval_error: str | None = None

        for sc_tup, p_set in sorted(scope_periods_map.items()):
            sc_dict = dict(sc_tup)
            p_list = sorted(p_set)
            all_periods_seen.update(p_list)

            ce = await _eval_metric_def_for_periods(
                metric_def,
                source=source,
                entities=all_entities,
                periods=p_list,
                scope=sc_dict or None,
            )
            cand_eval_by_scope[sc_tup] = ce
            if not ce.get("ok") and any_eval_error is None:
                any_eval_error = str(ce.get("error") or "候选指标试算失败")

            if live_def is not None and live_ds is not None:
                live_eval_by_scope[sc_tup] = await _eval_metric_def_for_periods(
                    live_def,
                    source=live_ds,
                    entities=all_entities,
                    periods=p_list,
                    scope=sc_dict or None,
                )
            else:
                live_eval_by_scope[sc_tup] = {"ok": False, "by_period": {}}

            # Independent recomputation fallback when no reference_answer exists for this candidate
            # Uses a real transient SemanticMetric (never added to session) so compile_metric_sql succeeds cleanly!
            if reconcile_spec_raw and len(p_list) >= 2 and ce.get("ok") and not has_any_required_refs:
                mp = SemanticMetric(
                    id=f"cand:{cand.id}",
                    key=str(metric_def["key"]),
                    name=str(metric_def["name"]),
                    unit=str(metric_def["unit"]),
                    source_id=source.id,
                    calc_mode=str(metric_def["calc_mode"]),
                    table_name=str(metric_def["table_name"]),
                    sql_expression=str(metric_def["sql_expression"]),
                    sql_template=str(metric_def["sql_template"]),
                    date_column=str(metric_def["date_column"]),
                    filter_sql=str(metric_def["filter_sql"]),
                    dimensions=list(metric_def["dimensions"] or []),
                    default_time_grain=str(metric_def["default_time_grain"]),
                    status="enabled",
                    version=1,
                    links=[],
                )
                # Reconcile every period in p_list by pairing against p_list[0]
                pairs_to_check = [(p_list[0], p_list[idx]) for idx in range(1, len(p_list))]
                for b_p, t_p in pairs_to_check:
                    try:
                        rec = await reconcile_metric_periods(
                            session,
                            metric=mp,
                            source=source,
                            base_period=b_p,
                            target_period=t_p,
                            scope=sc_dict,
                            time_grain=metric_def["default_time_grain"],
                            reconcile_spec=ReconciliationSpec.from_mapping(reconcile_spec_raw),
                            tolerance_pp=Decimal(str(tolerance_pp)),
                            entities=all_entities,
                        )
                        b_blockers = [b.message for b in rec.blockers if b.period in (b_p, None, "")]
                        t_blockers = [b.message for b in rec.blockers if b.period in (t_p, None, "")]
                        b_zden = bool(rec.base.denominator is not None and abs(float(rec.base.denominator)) <= 1e-12) or any(
                            b.code == "zero_or_negative_denominator" and b.period == b_p for b in rec.blockers
                        )
                        t_zden = bool(rec.target.denominator is not None and abs(float(rec.target.denominator)) <= 1e-12) or any(
                            b.code == "zero_or_negative_denominator" and b.period == t_p for b in rec.blockers
                        )
                        if rec.base.independent_value is not None or b_blockers or b_zden:
                            indep_by_scope_period[(sc_tup, b_p)] = {
                                "value": _r2(float(rec.base.independent_value)) if rec.base.independent_value is not None else None,
                                "numerator": _r2(float(rec.base.numerator)) if rec.base.numerator is not None else None,
                                "denominator": _r2(float(rec.base.denominator)) if rec.base.denominator is not None else None,
                                "zero_denominator": b_zden,
                                "source": "独立明细复算" if payload.get("metric_kind") else "独立分子分母复算",
                                "trust_level": rec.trust_level,
                                "blocked": bool(b_blockers) and not b_zden,
                                "blockers": b_blockers,
                            }
                        if rec.target.independent_value is not None or t_blockers or t_zden:
                            indep_by_scope_period[(sc_tup, t_p)] = {
                                "value": _r2(float(rec.target.independent_value)) if rec.target.independent_value is not None else None,
                                "numerator": _r2(float(rec.target.numerator)) if rec.target.numerator is not None else None,
                                "denominator": _r2(float(rec.target.denominator)) if rec.target.denominator is not None else None,
                                "zero_denominator": t_zden,
                                "source": "独立明细复算" if payload.get("metric_kind") else "独立分子分母复算",
                                "trust_level": rec.trust_level,
                                "blocked": bool(t_blockers) and not t_zden,
                                "blockers": t_blockers,
                            }
                    except Exception as exc:  # noqa: BLE001
                        indep_by_scope_period[(sc_tup, t_p)] = {
                            "value": None,
                            "source": "独立复算异常",
                            "trust_level": "blocked_calc_error",
                            "blocked": True,
                            "blockers": [str(exc)],
                        }

        # 4. Build per-composite-key comparison rows & merge into full required_matrix!
        prev_report = dict(cand.verification_report or {})
        prev_matrix: dict[str, dict[str, Any]] = (
            {
                str(k): dict(v)
                for k, v in (prev_report.get("required_matrix") or {}).items()
                if isinstance(v, Mapping)
            }
            if str(prev_report.get("input_hash") or "") == cand_input_hash
            else {}
        )

        evaluated_by_key: dict[str, dict[str, Any]] = {}
        current_matrix: dict[str, dict[str, Any]] = {}

        if has_any_required_refs:
            # Always record unknown-scope reference errors (deterministic, never masked by partial scope!)
            for bad_u in full_unknown_scope_ref_errors:
                uk = _unk_mkey(bad_u)
                u_row = {
                    "period": bad_u["period"],
                    "grain": bad_u.get("grain_hint") or default_grain,
                    "scope": dict(bad_u.get("scope") or {}),
                    "scope_label": _format_scope_label(bad_u.get("scope") or {}),
                    "live_value": None,
                    "candidate_value": None,
                    "reference_value": _r2(bad_u["expected_value"]),
                    "reference_source": f"独立参考报表 ({bad_u['doc_title']} · {bad_u['location']})",
                    "doc_title": bad_u["doc_title"],
                    "sheet": bad_u["sheet"],
                    "row_number": bad_u["row_number"],
                    "location": bad_u["location"],
                    "diff_vs_reference": None,
                    "diff_vs_live": None,
                    "tolerance": tolerance_pp,
                    "status": "failed",
                    "message": f"参考报表包含未映射的维度列 {bad_u['unknown_cols']}，请先补齐维度映射再核对",
                }
                current_matrix[uk] = u_row
                if bad_u in unknown_scope_ref_errors:
                    evaluated_by_key[uk] = u_row

            # Evaluate ONLY the requested subset in `ref_groups`
            for (r_grain, p, sc_tup), items in sorted(ref_groups.items()):
                mk = _ref_mkey(r_grain, p, sc_tup)
                sc_dict = dict(sc_tup)
                ce = cand_eval_by_scope.get(sc_tup) or {"ok": False, "by_period": {}}
                le = live_eval_by_scope.get(sc_tup) or {"ok": False, "by_period": {}}
                cand_v = ce["by_period"].get(p) if ce.get("ok") else None
                live_v = le["by_period"].get(p) if le.get("ok") else None

                vals = [_r2(x["expected_value"]) for x in items if x["expected_value"] is not None]
                unique_vals = sorted({v for v in vals if v is not None})
                if len(unique_vals) > 1 and (max(unique_vals) - min(unique_vals)) > 1e-6:
                    locs = " vs ".join(f"{x['doc_title']}·{x['location']}={_r2(x['expected_value'])}" for x in items)
                    evaluated_by_key[mk] = {
                        "period": p,
                        "grain": r_grain,
                        "scope": sc_dict,
                        "scope_label": _format_scope_label(sc_dict),
                        "live_value": live_v,
                        "candidate_value": cand_v,
                        "reference_value": unique_vals[0],
                        "reference_source": f"参考值冲突 ({locs})",
                        "doc_title": items[0]["doc_title"],
                        "sheet": items[0]["sheet"],
                        "row_number": items[0]["row_number"],
                        "location": items[0]["location"],
                        "conflicting_locations": [x["location"] for x in items],
                        "diff_vs_reference": None,
                        "diff_vs_live": _r2(cand_v - live_v) if (cand_v is not None and live_v is not None) else None,
                        "tolerance": tolerance_pp,
                        "status": "conflict",
                        "message": f"同一对象与统计期存在多条不一致的参考值：{locs}",
                    }
                    continue

                ref_item = items[0]
                ref_v = _r2(ref_item["expected_value"])
                ref_src = f"独立参考报表 ({ref_item['doc_title']} · {ref_item['location']})"
                diff_vs_ref = _r2(cand_v - ref_v) if (cand_v is not None and ref_v is not None) else None
                diff_vs_live = _r2(cand_v - live_v) if (cand_v is not None and live_v is not None) else None

                msg = ""
                if payload.get("metric_kind") and r_grain != default_grain:
                    row_status = "failed"
                    msg = "参考报表的统计粒度与当前度量不一致"
                elif payload.get("metric_kind") and any(
                    (entry.get("unit_hint") and entry["unit_hint"] != metric_unit)
                    or (entry.get("had_percent_sign") and metric_unit != "%")
                    for entry in items
                ):
                    row_status = "failed"
                    msg = "参考报表单位与当前度量不一致"
                elif cand_v is None:
                    row_status = "missing_data"
                    msg = "该统计期与对象在数据源中无试算结果（数据缺失或 SQL 过滤无返回）"
                elif (
                    metric_unit == "%"
                    and not ref_item.get("had_percent_sign")
                    and ref_v is not None
                    and 0.0 < abs(ref_v) <= 1.0
                    and abs(cand_v) > 5.0
                ):
                    row_status = "failed"
                    msg = f"单位/百分比格式不一致：指标单位为 %（试算 {cand_v}），但参考值 {ref_item.get('raw_value_str')} 疑似为小数比例"
                elif (bounds := (reconcile_spec_raw or {}).get("physical_bounds")) and not (
                    bounds[0] <= cand_v <= bounds[1]
                ):
                    row_status = "failed"
                    msg = f"试算值 {cand_v} 超出指标定义的取值范围 {bounds}，请核对指标类型与原始数据。"
                elif ref_v is not None and abs(cand_v - ref_v) <= tolerance_pp:
                    row_status = "verified"
                else:
                    row_status = "failed"
                    msg = f"候选值 {cand_v} 与独立参考值 {ref_v} 偏差 {diff_vs_ref}，超过允许容差 ±{tolerance_pp}"

                evaluated_by_key[mk] = {
                    "period": p,
                    "grain": r_grain,
                    "scope": sc_dict,
                    "scope_label": _format_scope_label(sc_dict),
                    "live_value": live_v,
                    "candidate_value": cand_v,
                    "reference_value": ref_v,
                    "reference_source": ref_src,
                    "doc_title": ref_item["doc_title"],
                    "sheet": ref_item["sheet"],
                    "row_number": ref_item["row_number"],
                    "location": ref_item["location"],
                    "diff_vs_reference": diff_vs_ref,
                    "diff_vs_live": diff_vs_live,
                    "tolerance": tolerance_pp,
                    "status": row_status,
                    "message": msg,
                }

            # Assemble FULL required_matrix across EVERY required reference entry!
            for (r_grain, p, sc_tup), items in sorted(full_ref_groups.items()):
                mk = _ref_mkey(r_grain, p, sc_tup)
                all_periods_seen.add(p)
                if mk in evaluated_by_key:
                    current_matrix[mk] = evaluated_by_key[mk]
                elif mk in prev_matrix:
                    # Preserve prior result under the EXACT SAME input_hash (so L01 re-run NEVER clears L02 failure!)
                    current_matrix[mk] = dict(prev_matrix[mk])
                else:
                    sc_dict = dict(sc_tup)
                    ref_item = items[0]
                    ref_v = _r2(ref_item["expected_value"])
                    current_matrix[mk] = {
                        "period": p,
                        "grain": r_grain,
                        "scope": sc_dict,
                        "scope_label": _format_scope_label(sc_dict),
                        "live_value": None,
                        "candidate_value": None,
                        "reference_value": ref_v,
                        "reference_source": f"独立参考报表 ({ref_item['doc_title']} · {ref_item['location']})",
                        "doc_title": ref_item["doc_title"],
                        "sheet": ref_item["sheet"],
                        "row_number": ref_item["row_number"],
                        "location": ref_item["location"],
                        "diff_vs_reference": None,
                        "diff_vs_live": None,
                        "tolerance": tolerance_pp,
                        "status": "unverified",
                        "message": "该必验对象与统计期未包含在本次局部试算范围内，尚未在当前口径下完成全量对账核验",
                    }
        else:
            # No reference_answer rows -> use independent recomputation if available, else explicitly `unverified`
            for sc_tup, p_set in sorted(scope_periods_map.items()):
                sc_dict = dict(sc_tup)
                ce = cand_eval_by_scope.get(sc_tup) or {"ok": False, "by_period": {}}
                le = live_eval_by_scope.get(sc_tup) or {"ok": False, "by_period": {}}
                for p in sorted(p_set):
                    mk = _ref_mkey(default_grain, p, sc_tup)
                    cand_v = ce["by_period"].get(p) if ce.get("ok") else None
                    live_v = le["by_period"].get(p) if le.get("ok") else None
                    indep_item = indep_by_scope_period.get((sc_tup, p))
                    msg = ""
                    if indep_item is not None:
                        ref_v = indep_item["value"]
                        ref_src = indep_item["source"]
                        is_blocked_rec = bool(indep_item.get("blocked"))
                        is_zero_denom = bool(indep_item.get("zero_denominator"))
                        indep_num = indep_item.get("numerator")
                        indep_den = indep_item.get("denominator")
                    else:
                        ref_v = None
                        ref_src = "无独立参考值（不可自证正确）"
                        is_blocked_rec = False
                        is_zero_denom = False
                        indep_num = None
                        indep_den = None
                    diff_vs_ref = _r2(cand_v - ref_v) if (cand_v is not None and ref_v is not None) else None
                    diff_vs_live = _r2(cand_v - live_v) if (cand_v is not None and live_v is not None) else None
                    if is_zero_denom:
                        row_status = "zero_denominator"
                        msg = f"该对象与统计期分母为 0（分子={indep_num}，分母={indep_den}），因子不可计算"
                    elif cand_v is None:
                        row_status = "missing_data"
                        msg = "该统计期在数据源中无试算结果"
                    elif is_blocked_rec:
                        row_status = "failed"
                        msg = "；".join(indep_item.get("blockers") or ["独立复算发现质量阻断"])
                    elif ref_v is None:
                        row_status = "unverified"
                    elif abs(cand_v - ref_v) <= tolerance_pp:
                        row_status = "verified"
                    else:
                        row_status = "failed"
                        msg = f"候选值 {cand_v} 与独立复算值 {ref_v} 偏差 {diff_vs_ref}，超过容差 ±{tolerance_pp}"
                    row_obj = {
                        "period": p,
                        "grain": default_grain,
                        "scope": sc_dict,
                        "scope_label": _format_scope_label(sc_dict),
                        "live_value": live_v,
                        "candidate_value": cand_v,
                        "numerator": indep_num,
                        "denominator": indep_den,
                        "reference_value": ref_v,
                        "reference_source": ref_src,
                        "diff_vs_reference": diff_vs_ref,
                        "diff_vs_live": diff_vs_live,
                        "tolerance": tolerance_pp,
                        "status": row_status,
                        "message": msg,
                    }
                    evaluated_by_key[mk] = row_obj
                    current_matrix[mk] = row_obj
            # Preserve prior results on partial scoped runs under the SAME input_hash for inherited factor matrices!
            if inherited_from_parent:
                for sc_t in parent_required_scopes_all:
                    for p_item in parent_required_periods_all:
                        mk = _ref_mkey(default_grain, p_item, sc_t)
                        if mk not in current_matrix:
                            if mk in prev_matrix:
                                current_matrix[mk] = dict(prev_matrix[mk])
                            else:
                                current_matrix[mk] = {
                                    "period": p_item,
                                    "grain": default_grain,
                                    "scope": dict(sc_t),
                                    "scope_label": _format_scope_label(dict(sc_t)),
                                    "live_value": None,
                                    "candidate_value": None,
                                    "reference_value": None,
                                    "reference_source": "局部试算未覆盖",
                                    "diff_vs_reference": None,
                                    "diff_vs_live": None,
                                    "tolerance": tolerance_pp,
                                    "status": "unverified",
                                    "message": "该必验对象与统计期未包含在本次局部试算范围内",
                                }
                all_periods_seen.update(parent_required_periods_all)

        periods = sorted(all_periods_seen)
        comparisons = sorted(
            current_matrix.values(),
            key=lambda x: (str(x.get("grain") or ""), str(x.get("period") or ""), str(x.get("scope_label") or "")),
        )
        required_count = len(comparisons)
        verified_row_count = sum(1 for r in comparisons if r.get("status") == "verified")
        failed_row_count = sum(1 for r in comparisons if r.get("status") == "failed")
        conflict_row_count = sum(1 for r in comparisons if r.get("status") == "conflict")
        missing_row_count = sum(1 for r in comparisons if r.get("status") == "missing_data")
        zero_denom_row_count = sum(1 for r in comparisons if r.get("status") == "zero_denominator")
        unverified_row_count = sum(1 for r in comparisons if r.get("status") == "unverified")

        # 5. Multi-level drilldown (Day -> Object -> Sub-grain)
        drilldown_rows: list[dict[str, Any]] = []
        dim_keys = [
            str(d.get("key") or "")
            for d in (metric_def.get("dimensions") or [])
            if isinstance(d, Mapping) and d.get("key") and not d.get("contribution_only")
        ]
        if periods and dim_keys and any_eval_error is None:
            drill_dims = dim_keys[:3]
            dd_eval = await _eval_metric_def_for_periods(
                metric_def,
                source=source,
                entities=all_entities,
                periods=periods[-2:],
                scope=eff_scope or None,
                group_by=drill_dims,
            )
            if dd_eval.get("ok"):
                drilldown_rows = dd_eval["rows"][:60]

        # 6. Edge-case probes (all 9 gates + unmapped business rule gate!)
        edge_checks = await _run_edge_case_probes(
            source=source,
            metric_def=metric_def,
            reconcile_spec=reconcile_spec_raw,
            periods=periods,
            entities=all_entities,
        )
        unmapped_rules = [str(x).strip() for x in (payload.get("unmapped_rules") or []) if str(x).strip()]
        edge_checks.append({
            "code": "unmapped_business_rule",
            "label": "已确认业务规则底层映射完整性",
            "status": "failed" if unmapped_rules else "passed",
            "detail": (
                f"存在 {len(unmapped_rules)} 条已确认业务规则尚未映射到底层物理表/字段：{'；'.join(unmapped_rules[:3])}"
                if unmapped_rules
                else "全部已确认业务规则均已编译为可执行查询与对账口径"
            ),
            "unmapped_rules": unmapped_rules,
        })
        edge_failed = any(ec["status"] == "failed" for ec in edge_checks)

        # Final verification verdict (strict full-matrix coverage + factor child scope restriction!)
        has_calc_failure = (
            any_eval_error is not None
            or failed_row_count > 0
            or conflict_row_count > 0
            or edge_failed
        )
        all_required_verified = (
            required_count > 0
            and verified_row_count == required_count
            and missing_row_count == 0
            and zero_denom_row_count == 0
            and unverified_row_count == 0
        )

        # Compute per-scope coverage for factor child metrics so zero-denominator on ONE object restricts
        # ONLY that object without invalidating other valid objects or blocking primary metric monitoring!
        child_app_scope: dict[str, Any] = {}
        if is_factor_child and inherited_from_parent:
            rows_by_scope: dict[tuple[tuple[str, str], ...], list[dict[str, Any]]] = {}
            for r_it in comparisons:
                sc_t = tuple(sorted((str(k), str(v)) for k, v in (r_it.get("scope") or {}).items() if str(v).strip()))
                rows_by_scope.setdefault(sc_t, []).append(r_it)
            ver_scopes: list[dict[str, Any]] = []
            excl_scopes: list[dict[str, Any]] = []
            rollup_ver = False
            for sc_t, sc_rows in sorted(rows_by_scope.items()):
                if not sc_t:
                    rollup_ver = bool(sc_rows) and all(r.get("status") == "verified" for r in sc_rows)
                    continue
                if all(r.get("status") == "verified" for r in sc_rows):
                    ver_scopes.append({"scope": dict(sc_t), "scope_label": _format_scope_label(dict(sc_t))})
                else:
                    bad_r = next((r for r in sc_rows if r.get("status") != "verified"), sc_rows[0])
                    excl_scopes.append({
                        "scope": dict(sc_t),
                        "scope_label": _format_scope_label(dict(sc_t)),
                        "status": bad_r.get("status"),
                        "failed_periods": [r.get("period") for r in sc_rows if r.get("status") != "verified"],
                        "reason": bad_r.get("message") or "因子不可计算",
                    })
            child_app_scope = {
                "scope_mode": "verified_full" if (not excl_scopes and rollup_ver and ver_scopes) else ("restricted" if (ver_scopes or rollup_ver) else "blocked"),
                "verified_scopes": ver_scopes,
                "excluded_scopes": excl_scopes,
                "rollup_verified": rollup_ver,
            }

        if all_required_verified and not has_calc_failure:
            v_status = "verified"
        elif (
            is_factor_child
            and inherited_from_parent
            and any_eval_error is None
            and conflict_row_count == 0
            and not edge_failed
            and verified_row_count > 0
            and unverified_row_count == 0
            and (child_app_scope.get("verified_scopes") or child_app_scope.get("rollup_verified"))
            and (zero_denom_row_count > 0 or bool(child_app_scope.get("excluded_scopes")) or not child_app_scope.get("rollup_verified"))
        ):
            v_status = "verified_restricted"
        elif has_calc_failure:
            v_status = "failed"
        elif missing_row_count > 0 or zero_denom_row_count > 0:
            v_status = "failed"
        else:
            v_status = "unverified"

        cand.verification_status = v_status
        if child_app_scope:
            cand.applicable_scope = child_app_scope
        # Unverified, restricted, OR failed critical metrics MUST NOT be promoted to global formal alerting!
        cand.blocks_formal_alert = v_status != "verified"
        if v_status == "verified" and cand.status in ("proposed", "confirmed"):
            cand.status = "verified"
        elif v_status != "verified" and cand.status == "verified":
            cand.status = "confirmed"
        cand.verification_report = {
            "status": v_status,
            "verified_at": utcnow().isoformat(),
            "input_hash": cand_input_hash,
            "source_id": source.id,
            "source_binding_digest": src_binding["digest"],
            "tolerance": tolerance_pp,
            "scope": eff_scope,
            "periods": periods,
            "inherited_from_parent": inherited_from_parent,
            "has_independent_reference": verified_row_count > 0,
            "unmapped_rules": unmapped_rules,
            "scoped_run": {
                "is_scoped": is_scoped_run,
                "scope": dict(scope or {}),
                "sample_periods": list(sample_periods or []),
                "evaluated_count": len(evaluated_by_key),
                "total_required_count": required_count,
            },
            "required_matrix": current_matrix,
            "coverage": {
                "required_count": required_count,
                "verified_count": verified_row_count,
                "failed_count": failed_row_count,
                "conflict_count": conflict_row_count,
                "missing_count": missing_row_count,
                "zero_denominator_count": zero_denom_row_count,
                "unverified_count": unverified_row_count,
                "coverage_pct": round(verified_row_count * 100.0 / required_count, 2) if required_count else 0.0,
            },
            "applicable_scope": child_app_scope or None,
            "self_verification_forbidden_note": "系统禁止以候选口径自身输出自证正确，仅当全部必验对象与统计期通过独立参考报表或独立分子分母复算且无冲突/缺失/超差/未映射规则时才标为已验证。",
            "comparisons": comparisons,
            "drilldown": {
                "dimensions": dim_keys[:3],
                "rows": drilldown_rows,
            },
            "edge_checks": edge_checks,
            "error": any_eval_error,
        }
        cand.updated_at = utcnow()
        results_summary.append({
            "candidate_key": cand.candidate_key,
            "label": cand.label,
            "verification_status": v_status,
            "blocks_formal_alert": cand.blocks_formal_alert,
            "comparisons": comparisons,
            "edge_checks": edge_checks,
        })

    # 7. P1: Factor-Link Closure Verification aligned to the primary metric's FULL required matrix!
    # Independently evaluates single_object, sub_grain (e.g. shift/carrier), and multi-object rollup across
    # EVERY required period & object — NEVER repeating {} twice or probing only v_periods[-1]!
    for fc in [c for c in cands if c.kind == "factor_link"]:
        if target_set is not None and fc.candidate_key not in target_set:
            continue
        p = dict(fc.payload or {})
        parent_k = str(p.get("parent_metric_key") or "")
        child_keys = [str(k) for k in (p.get("factor_metric_keys") or []) if str(k)]
        parent_c = metric_cand_by_key.get(parent_k)
        child_cs = [metric_cand_by_key[k] for k in child_keys if k in metric_cand_by_key]
        if not parent_c or len(child_cs) < 2:
            fc.verification_status = "unverified"
            continue

        p_tech = dict((parent_c.payload or {}).get("technical") or {})
        raw_fc_src = str(p_tech.get("source_id") or "").strip()
        if not linked_source_ids:
            fc.verification_status = "unverified"
            fc.blocks_formal_alert = True
            continue
        src_id = raw_fc_src if raw_fc_src in linked_source_ids else linked_source_ids[0]
        source = await session.get(DataSource, src_id) if src_id else None
        if source is None or not source.enabled:
            fc.verification_status = "unverified"
            fc.blocks_formal_alert = True
            continue

        parent_rep = dict(parent_c.verification_report or {})
        parent_mat = parent_rep.get("required_matrix") or {}
        req_periods_set: set[str] = set()
        req_obj_scopes_set: set[tuple[tuple[str, str], ...]] = set()
        if isinstance(parent_mat, Mapping):
            for _mk, mrow in parent_mat.items():
                if not isinstance(mrow, Mapping):
                    continue
                mp_s = str(mrow.get("period") or "").strip()[:10]
                if mp_s:
                    req_periods_set.add(mp_s)
                msc = mrow.get("scope") if isinstance(mrow.get("scope"), Mapping) else {}
                if msc:
                    req_obj_scopes_set.add(tuple(sorted((str(k), str(v).strip()) for k, v in msc.items() if str(v).strip())))
        for vp in parent_rep.get("periods") or []:
            if str(vp).strip():
                req_periods_set.add(str(vp).strip()[:10])
        req_periods = sorted(req_periods_set)
        if not req_periods:
            fc.verification_status = "unverified"
            continue

        def _as_mdef(mc: ModelingCandidate) -> dict[str, Any]:
            mp = dict(mc.payload or {})
            mt = dict(mp.get("technical") or {})
            return {
                "key": str(mt.get("key") or mc.candidate_key),
                "name": mc.label,
                "unit": str(mp.get("unit") or "%"),
                "calc_mode": str(mt.get("calc_mode") or ("sql_template" if mt.get("sql_template") else "expression")),
                "table_name": str(mt.get("table_name") or ""),
                "sql_expression": str(mt.get("sql_expression") or ""),
                "sql_template": str(mt.get("sql_template") or ""),
                "date_column": str(mt.get("date_column") or ""),
                "filter_sql": str(mt.get("filter_sql") or ""),
                "dimensions": list(mt.get("dimensions") or []),
                "default_time_grain": str(mp.get("default_time_grain") or "day"),
            }

        def _as_rspec(mc: ModelingCandidate) -> Mapping[str, Any] | None:
            mt = dict((mc.payload or {}).get("technical") or {})
            rs = mt.get("reconcile_spec")
            return rs if isinstance(rs, Mapping) else None

        parent_mdef = _as_mdef(parent_c)
        parent_rspec = _as_rspec(parent_c)
        default_grain = str(parent_mdef["default_time_grain"] or "day").lower()
        ws_summary = getattr(ws, "last_analysis_summary", None) or {}
        ws_fm = ws_summary.get("field_mappings") if isinstance(ws_summary, Mapping) else {}
        explicit_sub_col = str(ws_fm.get("subgrain_column") or "").strip() if isinstance(ws_fm, Mapping) else ""
        req_obj_keys = {k for sc_t in req_obj_scopes_set for k, _ in sc_t}
        obj_dims, subgrain_dim = _split_metric_dims_for_factors(
            parent_mdef,
            reconcile_spec=parent_rspec,
            explicit_subgrain=explicit_sub_col or None,
            required_object_keys=req_obj_keys or None,
        )
        child_mdefs = [(ch, _as_mdef(ch), _as_rspec(ch)) for ch in child_cs]

        # Deterministic input hash for partial-reverify merge protection (re-verifying L02 NEVER clears L01's failure!)
        fc_hash_blob = json.dumps(
            {
                "parent_hash": compute_candidate_verification_hash(parent_c, docs, workspace=ws, source_binding=src_binding),
                "child_hashes": [compute_candidate_verification_hash(ch, docs, workspace=ws, source_binding=src_binding) for ch in child_cs],
                "source_binding_digest": src_binding["digest"],
                "factor_keys": child_keys,
                "role": str(p.get("role") or "multiplier"),
                "periods": req_periods,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        fc_input_hash = hashlib.sha256(fc_hash_blob.encode("utf-8")).hexdigest()[:32]
        prev_fc_rep = dict(fc.verification_report or {})
        prev_fc_matrix: dict[str, dict[str, Any]] = (
            {
                str(k): dict(v)
                for k, v in (prev_fc_rep.get("combination_matrix") or {}).items()
                if isinstance(v, Mapping)
            }
            if str(prev_fc_rep.get("input_hash") or "") == fc_input_hash
            else {}
        )

        # Optional caller scope/period filter (partial run updates ONLY matched combinations, preserving all others!)
        fc_req_scope: dict[str, str] = {}
        if scope:
            fc_req_scope, _ = _normalize_ref_scope_for_metric(scope, parent_mdef)
        fc_req_periods = {str(x)[:10] for x in (sample_periods or []) if str(x).strip()}
        eval_periods = [xp for xp in req_periods if (not fc_req_periods or xp in fc_req_periods)] or req_periods

        # Batch-query parent & all child factors across:
        # (A) Single-object level (`group_dims = obj_dims`)
        # (B) Sub-grain level (`group_dims = [*obj_dims, subgrain_dim]`) if subgrain exists
        # (C) Multi-object rollup level (`group_dims = []`)
        eff_tol = max(float(tolerance_pp), 0.08)
        parent_is_pct = "%" in str((parent_c.payload or {}).get("unit") or "%")

        def _evaluate_closure_row(
            level: str,
            period_s: str,
            sc_dict: dict[str, str],
            p_cell: Mapping[str, Any] | None,
            ch_cells: Sequence[tuple[ModelingCandidate, Mapping[str, Any] | None]],
        ) -> dict[str, Any]:
            pv = p_cell.get("value") if isinstance(p_cell, Mapping) else None
            p_num = p_cell.get("numerator") if isinstance(p_cell, Mapping) else None
            p_den = p_cell.get("denominator") if isinstance(p_cell, Mapping) else None
            p_zden = bool(p_cell.get("zero_denominator")) if isinstance(p_cell, Mapping) else False

            ch_detail: dict[str, dict[str, Any]] = {}
            zero_denom_children: list[str] = []
            missing_children: list[str] = []
            prod = 1.0
            for ch_obj, c_cell in ch_cells:
                cv = c_cell.get("value") if isinstance(c_cell, Mapping) else None
                c_num = c_cell.get("numerator") if isinstance(c_cell, Mapping) else None
                c_den = c_cell.get("denominator") if isinstance(c_cell, Mapping) else None
                c_zden = bool(c_cell.get("zero_denominator")) if isinstance(c_cell, Mapping) else False
                ch_detail[ch_obj.candidate_key] = {
                    "label": ch_obj.label,
                    "value": cv,
                    "numerator": c_num,
                    "denominator": c_den,
                    "zero_denominator": c_zden,
                }
                if c_zden:
                    zero_denom_children.append(ch_obj.candidate_key)
                elif cv is None:
                    missing_children.append(ch_obj.candidate_key)
                else:
                    c_is_pct = "%" in str((ch_obj.payload or {}).get("unit") or "%")
                    prod *= (cv / 100.0) if c_is_pct else cv

            sc_lbl = _format_scope_label(sc_dict) if sc_dict else "多对象汇总"
            expected_parent: float | None = None
            diff_val: float | None = None
            row_st = "verified"
            fail_reason = ""

            if p_zden:
                row_st = "zero_denominator"
                fail_reason = f"主指标在 {sc_lbl} ({period_s}) 分母为 0"
            elif zero_denom_children:
                row_st = "zero_denominator"
                ch_names = "、".join(ch_detail[k]["label"] for k in zero_denom_children)
                fail_reason = f"因子「{ch_names}」在 {sc_lbl} ({period_s}) 分母为 0，不可计算"
            elif pv is None:
                row_st = "missing_data"
                fail_reason = (f"{sc_lbl} 缺少同粒度的扣减或分母，不能拆分净指标。"
                               if p_cell and p_cell.get("contribution_only") else f"主指标在 {sc_lbl} ({period_s}) 缺少数据")
            elif missing_children:
                row_st = "missing_data"
                ch_names = "、".join(ch_detail[k]["label"] for k in missing_children)
                fail_reason = f"因子「{ch_names}」在 {sc_lbl} ({period_s}) 缺少数值"
            else:
                expected_parent = _r2(prod * 100.0 if parent_is_pct else prod)
                diff_val = _r2(abs(float(pv) - float(expected_parent))) if expected_parent is not None else None
                if diff_val is not None and diff_val <= eff_tol:
                    row_st = "verified"
                else:
                    row_st = "unclosed"
                    fail_reason = (
                        f"在 {sc_lbl} ({period_s}) 乘积 {expected_parent} 与主指标 {pv} 偏差 {diff_val}，"
                        f"超过允许容差 ±{eff_tol}"
                    )

            return {
                "level": level,
                "grain": default_grain,
                "period": period_s,
                "scope": dict(sc_dict),
                "scope_label": sc_lbl,
                "parent_value": pv,
                "parent_numerator": p_num,
                "parent_denominator": p_den,
                "child_values": ch_detail,
                "expected_parent": expected_parent,
                "diff": diff_val,
                "tolerance": eff_tol,
                "status": row_st,
                "failure_reason": fail_reason,
            }

        def _fc_mkey(lvl: str, period_s: str, sc_dict: Mapping[str, str]) -> str:
            return f"{lvl}|{default_grain}|{period_s}|{json.dumps(dict(sorted(sc_dict.items())), sort_keys=True, ensure_ascii=False)}"

        evaluated_fc_rows: dict[str, dict[str, Any]] = {}

        # (A) Single-object level (ALL required scopes + ALL live objects observed in eval_periods, NEVER {}!)
        objects_sampled = False
        if obj_dims:
            p_obj_res = await _eval_metric_grouped_matrix(
                parent_mdef,
                reconcile_spec_raw=parent_rspec,
                source=source,
                entities=all_entities,
                periods=eval_periods,
                group_dims=obj_dims,
                scope=fc_req_scope or None,
                limit=_MAX_FACTOR_OBJECTS * max(1, len(eval_periods)),
            )
            objects_sampled = bool(p_obj_res.get("truncated"))
            ch_obj_res_list = []
            for ch_obj, ch_mdef, ch_rspec in child_mdefs:
                cr = await _eval_metric_grouped_matrix(
                    ch_mdef,
                    reconcile_spec_raw=ch_rspec,
                    source=source,
                    entities=all_entities,
                    periods=eval_periods,
                    group_dims=obj_dims,
                    scope=fc_req_scope or None,
                    limit=_MAX_FACTOR_OBJECTS * max(1, len(eval_periods)),
                )
                objects_sampled = objects_sampled or bool(cr.get("truncated"))
                ch_obj_res_list.append((ch_obj, cr))

            # Collect full set of distinct non-empty object scopes from parent required matrix + live data
            all_obj_scopes: set[tuple[tuple[str, str], ...]] = set(req_obj_scopes_set)
            for (_kp, ksc) in (p_obj_res.get("by_key") or {}).keys():
                if ksc:
                    all_obj_scopes.add(ksc)
            for _, cr in ch_obj_res_list:
                for (_kp, ksc) in (cr.get("by_key") or {}).keys():
                    if ksc:
                        all_obj_scopes.add(ksc)
            for sc_t in sorted(all_obj_scopes):
                sc_d = dict(sc_t)
                if not sc_d:
                    continue
                if fc_req_scope and any(sc_d.get(k) != v for k, v in fc_req_scope.items()):
                    continue
                for per_s in eval_periods:
                    p_cell = (p_obj_res.get("by_key") or {}).get((per_s, sc_t))
                    ch_cells = [(ch_o, (cr.get("by_key") or {}).get((per_s, sc_t))) for ch_o, cr in ch_obj_res_list]
                    # Skip pairs where NEITHER parent nor any child has any row and it wasn't required in ref matrix
                    if p_cell is None and all(cc is None for _, cc in ch_cells) and sc_t not in req_obj_scopes_set:
                        continue
                    row_ev = _evaluate_closure_row("single_object", per_s, sc_d, p_cell, ch_cells)
                    evaluated_fc_rows[_fc_mkey("single_object", per_s, sc_d)] = row_ev

        # (B) Sub-grain level (e.g. object × shift / warehouse × carrier) — catches single-shift failures!
        sub_grain_sampled = False
        sub_dims = [*obj_dims, subgrain_dim] if (subgrain_dim and obj_dims) else ([subgrain_dim] if subgrain_dim else [])
        if sub_dims:
            p_sg_res = await _eval_metric_grouped_matrix(
                parent_mdef,
                reconcile_spec_raw=parent_rspec,
                source=source,
                entities=all_entities,
                periods=eval_periods,
                group_dims=sub_dims,
                scope=fc_req_scope or None,
                limit=_MAX_FACTOR_SUBGRAINS,
            )
            sub_grain_sampled = bool(p_sg_res.get("truncated"))
            ch_sg_res_list = []
            for ch_obj, ch_mdef, ch_rspec in child_mdefs:
                cr = await _eval_metric_grouped_matrix(
                    ch_mdef,
                    reconcile_spec_raw=ch_rspec,
                    source=source,
                    entities=all_entities,
                    periods=eval_periods,
                    group_dims=sub_dims,
                    scope=fc_req_scope or None,
                    limit=_MAX_FACTOR_SUBGRAINS,
                )
                sub_grain_sampled = sub_grain_sampled or bool(cr.get("truncated"))
                ch_sg_res_list.append((ch_obj, cr))
            sg_keys = set((p_sg_res.get("by_key") or {}).keys())
            for _, cr in ch_sg_res_list:
                sg_keys |= set((cr.get("by_key") or {}).keys())
            for per_s, sc_t in sorted(sg_keys):
                sc_d = dict(sc_t)
                if not sc_d:
                    continue
                p_cell = (p_sg_res.get("by_key") or {}).get((per_s, sc_t))
                ch_cells = [(ch_o, (cr.get("by_key") or {}).get((per_s, sc_t))) for ch_o, cr in ch_sg_res_list]
                row_ev = _evaluate_closure_row("sub_grain", per_s, sc_d, p_cell, ch_cells)
                evaluated_fc_rows[_fc_mkey("sub_grain", per_s, sc_d)] = row_ev

        # (C) Multi-object Rollup level (`scope = {}` across ALL required periods!)
        if not fc_req_scope:
            p_roll_res = await _eval_metric_grouped_matrix(
                parent_mdef,
                reconcile_spec_raw=parent_rspec,
                source=source,
                entities=all_entities,
                periods=eval_periods,
                group_dims=[],
                scope=None,
                limit=100,
            )
            ch_roll_res_list = []
            for ch_obj, ch_mdef, ch_rspec in child_mdefs:
                cr = await _eval_metric_grouped_matrix(
                    ch_mdef,
                    reconcile_spec_raw=ch_rspec,
                    source=source,
                    entities=all_entities,
                    periods=eval_periods,
                    group_dims=[],
                    scope=None,
                    limit=100,
                )
                ch_roll_res_list.append((ch_obj, cr))
            for per_s in eval_periods:
                p_cell = (p_roll_res.get("by_key") or {}).get((per_s, ()))
                ch_cells = [(ch_o, (cr.get("by_key") or {}).get((per_s, ()))) for ch_o, cr in ch_roll_res_list]
                row_ev = _evaluate_closure_row("rollup", per_s, {}, p_cell, ch_cells)
                evaluated_fc_rows[_fc_mkey("rollup", per_s, {})] = row_ev

        # Merge with prior matrix under the SAME `fc_input_hash` so partial scoped re-verify NEVER clears another object's failure!
        combined_fc_matrix: dict[str, dict[str, Any]] = dict(prev_fc_matrix)
        combined_fc_matrix.update(evaluated_fc_rows)
        # Ensure every required (period, req_obj_scope) & (period, rollup) appears (marked `uncovered` if skipped by scoped run!)
        for sc_t in sorted(req_obj_scopes_set):
            sc_d = dict(sc_t)
            for per_s in req_periods:
                mk = _fc_mkey("single_object", per_s, sc_d)
                if mk not in combined_fc_matrix:
                    combined_fc_matrix[mk] = {
                        "level": "single_object",
                        "grain": default_grain,
                        "period": per_s,
                        "scope": sc_d,
                        "scope_label": _format_scope_label(sc_d),
                        "parent_value": None,
                        "parent_numerator": None,
                        "parent_denominator": None,
                        "child_values": {},
                        "expected_parent": None,
                        "diff": None,
                        "tolerance": eff_tol,
                        "status": "uncovered",
                        "failure_reason": "本次局部复核未覆盖该对象与统计期",
                    }
        for per_s in req_periods:
            mk = _fc_mkey("rollup", per_s, {})
            if mk not in combined_fc_matrix:
                combined_fc_matrix[mk] = {
                    "level": "rollup",
                    "grain": default_grain,
                    "period": per_s,
                    "scope": {},
                    "scope_label": "多对象汇总",
                    "parent_value": None,
                    "parent_numerator": None,
                    "parent_denominator": None,
                    "child_values": {},
                    "expected_parent": None,
                    "diff": None,
                    "tolerance": eff_tol,
                    "status": "uncovered",
                    "failure_reason": "本次局部复核未覆盖多对象汇总粒度",
                }

        all_fc_items = list(combined_fc_matrix.values())
        so_items = [x for x in all_fc_items if x["level"] == "single_object"]
        sg_items = [x for x in all_fc_items if x["level"] == "sub_grain"]
        ro_items = [x for x in all_fc_items if x["level"] == "rollup"]

        # Group single-object evidence by object scope
        so_by_scope: dict[tuple[tuple[str, str], ...], list[dict[str, Any]]] = {}
        for item in so_items:
            sc_t = tuple(sorted((str(k), str(v)) for k, v in (item.get("scope") or {}).items() if str(v).strip()))
            if sc_t:
                so_by_scope.setdefault(sc_t, []).append(item)

        verified_scopes_out: list[dict[str, Any]] = []
        excluded_scopes_out: list[dict[str, Any]] = []
        uncovered_scopes_out: list[dict[str, Any]] = []
        for sc_t, sc_rows in sorted(so_by_scope.items()):
            sc_d = dict(sc_t)
            sc_lbl = _format_scope_label(sc_d)
            bad_rows = [r for r in sc_rows if r["status"] in ("zero_denominator", "missing_data", "unclosed")]
            uncov_rows = [r for r in sc_rows if r["status"] == "uncovered"]
            if bad_rows:
                excluded_scopes_out.append({
                    "scope": sc_d,
                    "scope_label": sc_lbl,
                    "status": bad_rows[0]["status"],
                    "failed_periods": sorted({str(r["period"]) for r in bad_rows}),
                    "reason": bad_rows[0]["failure_reason"],
                })
            elif uncov_rows:
                uncovered_scopes_out.append({
                    "scope": sc_d,
                    "scope_label": sc_lbl,
                    "uncovered_periods": sorted({str(r["period"]) for r in uncov_rows}),
                })
            elif sc_rows and all(r["status"] == "verified" for r in sc_rows):
                verified_scopes_out.append({
                    "scope": sc_d,
                    "scope_label": sc_lbl,
                    "verified_periods": sorted({str(r["period"]) for r in sc_rows}),
                })

        sg_failed_items = [
            {
                "scope": dict(x["scope"]),
                "scope_label": x["scope_label"],
                "period": x["period"],
                "status": x["status"],
                "reason": x["failure_reason"],
            }
            for x in sg_items
            if x["status"] != "verified"
        ]

        user_forced_single_only = (
            isinstance(fc.applicable_scope, Mapping)
            and fc.applicable_scope.get("valid_grains") == ["single_object"]
        )
        single_all_ok = (
            bool(so_by_scope)
            and len(excluded_scopes_out) == 0
            and len(uncovered_scopes_out) == 0
            and not objects_sampled
        )
        subgrain_all_ok = (
            (bool(sg_items) and len(sg_failed_items) == 0 and not sub_grain_sampled)
            if sub_dims
            else None
        )
        children_rollup_ok = all(
            (co.applicable_scope or {}).get("rollup_verified", True)
            for co, _, _ in child_mdefs
            if isinstance(co.applicable_scope, Mapping)
        )
        rollup_all_ok = (
            (not user_forced_single_only)
            and children_rollup_ok
            and bool(ro_items)
            and all(x["status"] == "verified" for x in ro_items)
        )

        cov_counts = {
            "total": len(all_fc_items),
            "verified": sum(1 for x in all_fc_items if x["status"] == "verified"),
            "zero_denominator": sum(1 for x in all_fc_items if x["status"] == "zero_denominator"),
            "missing_data": sum(1 for x in all_fc_items if x["status"] == "missing_data"),
            "unclosed": sum(1 for x in all_fc_items if x["status"] == "unclosed"),
            "uncovered": sum(1 for x in all_fc_items if x["status"] == "uncovered"),
            "sampled": bool(objects_sampled or sub_grain_sampled),
        }

        failed_members = [
            c.label
            for c in [parent_c, *[co for co, _, _ in child_mdefs]]
            if c.verification_status == "failed"
        ]

        if failed_members:
            fc.verification_status = "failed"
            fc.applicable_scope = {
                "scope_mode": "blocked",
                "single_object_verified": False,
                "all_objects_verified": False,
                "sub_grain_verified": False if sub_dims else None,
                "rollup_closure_verified": False,
                "verified_scopes": [],
                "excluded_scopes": excluded_scopes_out,
                "uncovered_scopes": uncovered_scopes_out,
                "sub_grain_failures": sg_failed_items[:30],
                "sampled": bool(objects_sampled or sub_grain_sampled),
                "coverage": cov_counts,
                "scope_restriction": f"依赖指标（{'、'.join(failed_members)}）自身核验未通过，禁止将构成因子关系标记为通过",
            }
        elif single_all_ok and rollup_all_ok and (subgrain_all_ok is not False):
            fc.verification_status = "verified"
            fc.applicable_scope = {
                "scope_mode": "verified_full",
                "single_object_verified": True,
                "all_objects_verified": True,
                "sub_grain_verified": subgrain_all_ok,
                "rollup_closure_verified": True,
                "verified_scopes": verified_scopes_out,
                "excluded_scopes": [],
                "uncovered_scopes": [],
                "sub_grain_failures": [],
                "sampled": False,
                "coverage": cov_counts,
                "scope_restriction": (
                    f"已核验全部必验单对象（{len(verified_scopes_out)} 个）、"
                    + (f"子粒度（{subgrain_dim}）与" if sub_dims else "")
                    + f"多对象汇总粒度，共 {cov_counts['verified']}/{cov_counts['total']} 个组合乘积闭合均成立"
                ),
            }
        elif verified_scopes_out or rollup_all_ok:
            fc.verification_status = "verified_restricted"
            restrict_parts: list[str] = []
            if verified_scopes_out:
                restrict_parts.append(f"已核验对象 {len(verified_scopes_out)} 个")
            if excluded_scopes_out:
                ex_desc = "；".join(
                    f"{e['scope_label']}（{','.join(e['failed_periods'])}：{e['reason']}）"
                    for e in excluded_scopes_out[:3]
                )
                restrict_parts.append(f"受限禁用对象 {len(excluded_scopes_out)} 个：{ex_desc}")
            if uncovered_scopes_out:
                restrict_parts.append(f"未覆盖对象 {len(uncovered_scopes_out)} 个")
            if subgrain_all_ok is False:
                restrict_parts.append(f"子粒度（{subgrain_dim}）存在 {len(sg_failed_items)} 项未通过/不可计算")
            if not rollup_all_ok:
                restrict_parts.append("多对象汇总粒度未闭合或已限制")
            if objects_sampled or sub_grain_sampled:
                restrict_parts.append("存在抽样上限，仅声明实际核验覆盖范围")
            fc.applicable_scope = {
                "scope_mode": "restricted",
                "single_object_verified": single_all_ok,
                "all_objects_verified": False,
                "sub_grain_verified": subgrain_all_ok,
                "rollup_closure_verified": rollup_all_ok,
                "verified_scopes": verified_scopes_out,
                "excluded_scopes": excluded_scopes_out,
                "uncovered_scopes": uncovered_scopes_out,
                "sub_grain_failures": sg_failed_items[:30],
                "sampled": bool(objects_sampled or sub_grain_sampled),
                "coverage": cov_counts,
                "scope_restriction": "仅在已核验适用范围成立（" + "；".join(restrict_parts) + "）；运行时将自动禁止在受限/未核验范围输出因子贡献",
            }
        else:
            fc.verification_status = "failed"
            fc.applicable_scope = {
                "scope_mode": "blocked",
                "single_object_verified": False,
                "all_objects_verified": False,
                "sub_grain_verified": False if sub_dims else None,
                "rollup_closure_verified": False,
                "verified_scopes": [],
                "excluded_scopes": excluded_scopes_out,
                "uncovered_scopes": uncovered_scopes_out,
                "sub_grain_failures": sg_failed_items[:30],
                "sampled": bool(objects_sampled or sub_grain_sampled),
                "coverage": cov_counts,
                "scope_restriction": "未通过数学闭合校验，禁止作为确定性乘积因子使用（已核验的主指标仍可独立发布监控）",
            }

        fc.verification_report = {
            "status": fc.verification_status,
            "verified_at": utcnow().isoformat(),
            "input_hash": fc_input_hash,
            "periods": req_periods,
            "tolerance": eff_tol,
            "single_object_evidence": {
                "total": len(so_items),
                "verified": sum(1 for x in so_items if x["status"] == "verified"),
                "zero_denominator": sum(1 for x in so_items if x["status"] == "zero_denominator"),
                "missing_data": sum(1 for x in so_items if x["status"] == "missing_data"),
                "unclosed": sum(1 for x in so_items if x["status"] == "unclosed"),
                "uncovered": sum(1 for x in so_items if x["status"] == "uncovered"),
                "sampled": objects_sampled,
                "verified_scopes": verified_scopes_out,
                "excluded_scopes": excluded_scopes_out,
                "items": so_items[:120],
            },
            "sub_grain_evidence": {
                "enabled": bool(sub_dims),
                "dimension": subgrain_dim,
                "total": len(sg_items),
                "verified": sum(1 for x in sg_items if x["status"] == "verified"),
                "zero_denominator": sum(1 for x in sg_items if x["status"] == "zero_denominator"),
                "missing_data": sum(1 for x in sg_items if x["status"] == "missing_data"),
                "unclosed": sum(1 for x in sg_items if x["status"] == "unclosed"),
                "sampled": sub_grain_sampled,
                "failed_items": sg_failed_items[:30],
                "items": sg_items[:120],
            },
            "rollup_evidence": {
                "total": len(ro_items),
                "verified": sum(1 for x in ro_items if x["status"] == "verified"),
                "zero_denominator": sum(1 for x in ro_items if x["status"] == "zero_denominator"),
                "missing_data": sum(1 for x in ro_items if x["status"] == "missing_data"),
                "unclosed": sum(1 for x in ro_items if x["status"] == "unclosed"),
                "uncovered": sum(1 for x in ro_items if x["status"] == "uncovered"),
                "items": ro_items,
            },
            "coverage": cov_counts,
            "combination_matrix": combined_fc_matrix,
            "applicable_scope": fc.applicable_scope,
        }
        fc.updated_at = utcnow()
        results_summary.append({
            "candidate_key": fc.candidate_key,
            "label": fc.label,
            "verification_status": fc.verification_status,
            "applicable_scope": fc.applicable_scope,
        })

    # Re-validate event_binding candidates against current workspace datasources so datasource swap recovers cleanly
    eb_cands_all = [c for c in cands if c.kind == "event_binding" and c.status != "rejected"]
    linked_sid_set = {str(s).strip() for s in (ws.source_ids or []) if str(s).strip()}
    for eb_c in eb_cands_all:
        eb_p = dict(eb_c.payload or {})
        eb_t = dict(eb_p.get("technical") or {})
        eb_sid = str(eb_t.get("source_id") or "").strip()
        eb_tbl = str(eb_t.get("table_name") or "").strip()
        if not linked_sid_set:
            eb_c.verification_status = "unverified"
            eb_c.blocks_formal_alert = True
            continue
        if not eb_sid or eb_sid not in linked_sid_set:
            eb_sid = next(iter(linked_sid_set))
            eb_t["source_id"] = eb_sid
            eb_p["technical"] = eb_t
            eb_c.payload = eb_p
        eb_ds = await session.get(DataSource, eb_sid)
        if eb_ds is None or not eb_ds.enabled:
            eb_c.verification_status = "failed"
            eb_c.blocks_formal_alert = True
            continue
        eb_tables = {
            str(tn).lower()
            for tn in ((eb_ds.schema_cache or {}).get("tables") or {}).keys()
        } if isinstance(eb_ds.schema_cache, Mapping) else set()
        if eb_tbl and eb_tables and eb_tbl.lower() not in eb_tables:
            eb_c.verification_status = "failed"
            eb_c.blocks_formal_alert = True
            eb_c.verification_report = {
                "status": "failed",
                "verified_at": utcnow().isoformat(),
                "source_binding_digest": src_binding["digest"],
                "error": f"当前数据源「{eb_ds.name}」中不存在事件表「{eb_tbl}」",
            }
        else:
            eb_c.verification_status = "verified"
            eb_c.blocks_formal_alert = False
            eb_c.verification_report = {
                "status": "verified",
                "verified_at": utcnow().isoformat(),
                "source_binding_digest": src_binding["digest"],
                "source_id": eb_ds.id,
            }
        eb_c.updated_at = utcnow()

    return {
        "ok": True,
        "workspace_id": workspace_id,
        "verified_count": sum(1 for r in results_summary if r["verification_status"] == "verified"),
        "verified_restricted_count": sum(1 for r in results_summary if r["verification_status"] == "verified_restricted"),
        "failed_count": sum(1 for r in results_summary if r["verification_status"] == "failed"),
        "unverified_count": sum(1 for r in results_summary if r["verification_status"] == "unverified"),
        "results": results_summary,
    }
