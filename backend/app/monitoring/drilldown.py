"""Closed-form factor decomposition (L1) & unlocked dimension drill-down (L2).

Extracted cleanly from `diagnose.py` so numerical decomposition logic stays modular,
reusable by both single-shot diagnosis and autonomous investigation loops.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
import math
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.decompose import lmdi as calc_lmdi, ratio_effects
from app.data.engine import QueryLimits, run_query
from app.data.guard import check as guard_check
from app.data.semantic_metrics import (
    _date_bucket_expr,
    _format_col_ref,
    _format_table_ref,
    _sql_literal,
    _validate_column_identifier,
    compile_metric_sql,
    confirmed_metric_links,
    infer_aggregation_type,
)
from app.db.models import DataSource
from app.semantics.execution import AccessDenied, MetricUnavailable, live_metrics
from app.db.models_metrics import SemanticMetric
from app.monitoring.claims import _r2, _r4, _sign_dir
from app.monitoring.quality import DEFAULT_TOLERANCE_PP, ReconciliationSpec, _parse_period_span
from app.monitoring.reconcile import _build_scope_where, fact_period_source


def resolve_diagnosis_scope(
    metric: SemanticMetric,
    *,
    source_name: str,
    dialect: str | None,
    raw_scope: Mapping[str, Any] | None,
    strict: bool = True,
) -> tuple[dict[str, Any], str]:
    """Validate and normalize user-supplied scope keys against `metric.dimensions`."""
    from agentlab_harness.attribution.diagnostics import _metric_dim_maps, extract_scope_filters_for_metric

    clean_raw = {
        str(k).strip(): v
        for k, v in (raw_scope or {}).items()
        if str(k).strip() and v is not None and v != "" and v != []
    }
    if not clean_raw:
        return {}, ""

    token_to_dim, _ = _metric_dim_maps(metric)
    unmatched = [k for k in clean_raw if k.lower() not in token_to_dim]
    if strict and unmatched:
        avail = "、".join(
            f"{d.get('key')}({d.get('label')})" for d in (metric.dimensions or []) if isinstance(d, Mapping)
        ) or "无已声明维度"
        raise ValueError(
            f"指标「{metric.key}」不支持作用域维度「{', '.join(unmatched)}」；可用维度：{avail}"
        )

    return extract_scope_filters_for_metric(
        metric=metric,
        source_name=source_name,
        explicit_filters=clean_raw,
        use_turn_scope=False,
        dialect=dialect,
    )


def _scope_matches_spec(active_scope: Mapping[str, Any], spec_scope: Mapping[str, Any]) -> bool:
    """True when `active_scope` matches every key/value in `spec_scope` (case-insensitive on keys)."""
    if not spec_scope:
        return False
    act_low = {str(k).strip().lower(): str(v).strip() for k, v in active_scope.items() if not isinstance(v, (list, tuple, set)) and str(v).strip()}
    for sk, sv in spec_scope.items():
        sk_l = str(sk).strip().lower()
        sv_s = str(sv).strip()
        if not sv_s:
            continue
        if sk_l not in act_low or act_low[sk_l] != sv_s:
            return False
    return True


def check_factor_links_applicable_scope(
    links: Sequence[Mapping[str, Any]],
    scope: Mapping[str, Any],
    *,
    ambiguous_parents: Mapping[str, Sequence[str]] | None = None,
) -> tuple[bool, str, str, dict[str, Any] | None]:
    """Enforce published factor `applicable_scope` at runtime so restricted/unverified/ambiguous objects NEVER produce fake factor contributions."""
    clean_scope = {str(k): v for k, v in (scope or {}).items() if v is not None and v != "" and v != []}
    scope_desc = ", ".join(f"{k}={v}" for k, v in clean_scope.items()) if clean_scope else "整体汇总"
    ambig_clean = {
        str(k): [str(x) for x in vals if str(x).strip()]
        for k, vals in (ambiguous_parents or {}).items()
        if vals and len(vals) > 1
    }
    for lk in links or ():
        app_scope = lk.get("applicable_scope")
        if not isinstance(app_scope, Mapping) or not app_scope:
            continue
        # 0) Ambiguous parent ownership across full authorized dataset -> refuse to guess!
        if clean_scope and ambig_clean:
            amb_txt = "、".join(f"{k}({'/'.join(vs)})" for k, vs in ambig_clean.items())
            return (
                False,
                "factor_scope_ambiguous_parent",
                f"当前对象（{scope_desc}）同时存在于多个上级作用域（{amb_txt}），未明确指定上级维度，无法确定因子适用范围，请先补选上级维度（主指标数值仍有效）。",
                dict(app_scope),
            )
        # 1) Explicit excluded/restricted scopes (e.g. zero-denominator object L01 in AE/AF!)
        excluded = [x for x in (app_scope.get("excluded_scopes") or app_scope.get("restricted_scopes") or []) if isinstance(x, Mapping)]
        for ex in excluded:
            ex_sc = ex.get("scope") if isinstance(ex.get("scope"), Mapping) else ex
            if isinstance(ex_sc, Mapping) and ex_sc and _scope_matches_spec(clean_scope, ex_sc):
                ex_reason = str(ex.get("reason") or app_scope.get("scope_restriction") or "该对象在核验期存在因子分母为零或未闭合")
                return (
                    False,
                    "factor_scope_restricted",
                    f"当前对象（{scope_desc}）位于已发布因子关系的受限范围（{ex_reason}），运行时已禁用乘积因子拆解，仅保留主指标可信数值与维度下钻。",
                    dict(app_scope),
                )
        # 2) Rollup (empty scope) explicitly disallowed
        if not clean_scope and app_scope.get("rollup_closure_verified") is False:
            return (
                False,
                "factor_rollup_restricted",
                f"构成因子关系在多对象汇总粒度未通过闭合校验（{app_scope.get('scope_restriction') or '仅限单对象粒度'}），已停在可验证父层。",
                dict(app_scope),
            )
        # 3) Restricted mode: non-empty scope must be within `verified_scopes` (unless verified_scopes is empty)
        if clean_scope and str(app_scope.get("scope_mode") or "") == "restricted":
            verified_scopes = [x for x in (app_scope.get("verified_scopes") or []) if isinstance(x, Mapping)]
            if verified_scopes:
                in_verified = any(
                    _scope_matches_spec(clean_scope, vs.get("scope") if isinstance(vs.get("scope"), Mapping) else vs)
                    for vs in verified_scopes
                )
                if not in_verified:
                    return (
                        False,
                        "factor_scope_unverified",
                        f"当前对象（{scope_desc}）尚未在已发布因子关系的核验覆盖范围内，运行时不套用未核验因子拆解，请先在业务建模中心补充核验。",
                        dict(app_scope),
                    )
        # 4) Sub-grain failure enforcement: if scope pins a sub-grain slice known to have failed
        sub_fails = [x for x in (app_scope.get("sub_grain_failures") or []) if isinstance(x, Mapping)]
        for sf in sub_fails:
            sf_sc = sf.get("scope") if isinstance(sf.get("scope"), Mapping) else sf
            if isinstance(sf_sc, Mapping) and sf_sc and _scope_matches_spec(clean_scope, sf_sc):
                return (
                    False,
                    "factor_subgrain_restricted",
                    f"当前子粒度切片（{scope_desc}）在因子核验中未闭合或不可计算，已停止乘积因子拆解。",
                    dict(app_scope),
                )
    return True, "", "", None


async def verify_factor_decomposition(
    session: AsyncSession,
    *,
    metric: SemanticMetric,
    source: DataSource,
    base_period: str,
    target_period: str,
    base_value: float,
    target_value: float,
    scope: Mapping[str, Any],
    time_grain: str,
    entities: Sequence[Any],
    permitted_source_ids: set[str] | None,
    allow_proposed: bool = False,
    tolerance_pp: Decimal = DEFAULT_TOLERANCE_PP,
    factor_queries: Mapping[tuple[str, str, str], Mapping[str, float]] | None = None,
    include_text_timestamps: bool = False,
) -> dict[str, Any]:
    """Verify mathematical closure and compute exact factor contributions (LMDI / additive)."""
    links = confirmed_metric_links(metric, kind="factor", include_proposed=allow_proposed)
    if not links:
        return {
            "performed": False,
            "status": "no_confirmed_factors",
            "closure_verified": False,
            "formula_mode": "none",
            "factors": [],
            "offset_items": [],
            "residual": None,
            "unauthorized_skipped": 0,
            "note": f"指标「{metric.key}」尚未登记已确认的构成因子关系，不根据名称猜测乘积公式。",
        }

    from app.data.rls import has_rls_policies
    from app.monitoring.subjects import resolve_canonical_object_scope

    canon_scope, ambig_parents = await resolve_canonical_object_scope(
        metric=metric,
        source=source,
        scope=scope,
        entities=entities,
        links=links,
    )
    scope_ok, scope_code, scope_note, scope_meta = check_factor_links_applicable_scope(
        links,
        canon_scope,
        ambiguous_parents=ambig_parents,
    )
    if not scope_ok:
        return {
            "performed": False,
            "status": scope_code,
            "closure_verified": False,
            "formula_mode": "factor",
            "factors": [],
            "offset_items": [],
            "residual": None,
            "unauthorized_skipped": 0,
            "applicable_scope": scope_meta,
            "note": scope_note,
        }
    scope = canon_scope

    children: list[tuple[SemanticMetric, DataSource, str, str]] = []
    unauthorized_skipped = 0
    keys = [str(link.get("target_metric_key") or "") for link in links]
    try:
        metrics = await live_metrics(session, keys, permitted_source_ids=permitted_source_ids)
    except AccessDenied as exc:
        unauthorized_skipped = exc.denied_count
    except MetricUnavailable:
        # A partial formula cannot establish closure even when its remaining inputs happen to add up.
        pass
    else:
        for key, link in zip(keys, links, strict=True):
            child = metrics[key]
            children.append((child.metric, child.source, str(link.get("role") or "multiplier"),
                             str(link.get("status") or "confirmed")))

    if len(children) < 2:
        return {
            "performed": False,
            "status": "insufficient_authorized_factors" if unauthorized_skipped else "insufficient_factors",
            "closure_verified": False,
            "formula_mode": "none",
            "factors": [],
            "offset_items": [],
            "residual": None,
            "unauthorized_skipped": unauthorized_skipped,
            "note": (
                "部分构成因子数据源未对当前主体授权，已停在可验证父层。"
                if unauthorized_skipped
                else "构成因子不足或已失效，无法执行闭合拆解。"
            ),
        }

    roles = [r for _, _, r, _ in children]
    is_multiplicative = set(roles) <= {"multiplier"}
    is_additive = set(roles) <= {"addend", "subtrahend", "component"}

    b_start, b_end = _parse_period_span(base_period, time_grain)
    t_start, t_end = _parse_period_span(target_period, time_grain)
    d_from = min(b_start.isoformat() if b_start else base_period, t_start.isoformat() if t_start else target_period)
    d_to = max(b_end.isoformat() if b_end else base_period, t_end.isoformat() if t_end else target_period)

    child_vals: list[tuple[SemanticMetric, str, str, float, float]] = []
    for cm, cm_ds, role, lk_status in children:
        cm_scope, _ = resolve_diagnosis_scope(
            cm,
            source_name=cm_ds.name,
            dialect=cm_ds.kind,
            raw_scope=scope,
            strict=False,
        )
        sql, _ = compile_metric_sql(
            cm,
            source=cm_ds,
            entities=entities,
            date_from=d_from,
            date_to=d_to,
            group_by_date=True,
            time_grain=time_grain,
            filters=cm_scope or None,
            include_text_timestamps=include_text_timestamps,
            limit=60,
        )
        # Recheck authorization and recompile the complete scoped request
        # before reusing L1 observations from this diagnosis only.
        by_p = (factor_queries or {}).get((cm_ds.id, cm.key, sql))
        if by_p is None or has_rls_policies(cm_ds):
            res = await run_query(cm_ds, sql, limits=QueryLimits(timeout_seconds=15, max_rows=60))
            by_p = {
                str(r[0]).strip(): float(r[-1])
                for r in (res.rows or [])
                if r and r[0] is not None and r[-1] is not None
            }
        if base_period not in by_p or target_period not in by_p:
            return {
                "performed": False,
                "status": "missing_factor_values",
                "closure_verified": False,
                "formula_mode": "factor" if is_multiplicative else "additive",
                "factors": [],
                "offset_items": [],
                "residual": None,
                "unauthorized_skipped": unauthorized_skipped,
                "note": f"构成因子「{cm.key}」缺少基期或目标期数值，停在可验证父层。",
            }
        child_vals.append((cm, role, lk_status, by_p[base_period], by_p[target_period]))

    parent_delta = target_value - base_value
    parent_is_pct = "%" in str(getattr(metric, "unit", "") or "")
    contrib_unit = "个百分点" if parent_is_pct else str(getattr(metric, "unit", "") or "")

    if is_multiplicative:
        if base_value <= 0 or target_value <= 0 or any(cb <= 0 or ct <= 0 for _, _, _, cb, ct in child_vals):
            return {
                "performed": False,
                "status": "stopped_at_parent_non_positive",
                "closure_verified": False,
                "formula_mode": "factor",
                "factors": [],
                "offset_items": [],
                "residual": None,
                "unauthorized_skipped": unauthorized_skipped,
                "note": "主指标或构成因子存在零值/非正值，LMDI 乘积拆解不成立，停在可验证父层。",
            }

        def _scale_factor(m_obj: SemanticMetric, v: float) -> float:
            return (v / 100.0) if ("%" in str(getattr(m_obj, "unit", "") or "")) else v

        p_b_norm = (base_value / 100.0) if parent_is_pct else base_value
        p_t_norm = (target_value / 100.0) if parent_is_pct else target_value
        fb_norm = [_scale_factor(cm, cb) for cm, _, _, cb, _ in child_vals]
        ft_norm = [_scale_factor(cm, ct) for cm, _, _, _, ct in child_vals]

        prod_b = math.prod(fb_norm)
        prod_t = math.prod(ft_norm)
        tol_abs = max(float(tolerance_pp), 0.05) / (100.0 if parent_is_pct else 1.0)
        rel_b = abs(prod_b - p_b_norm)
        rel_t = abs(prod_t - p_t_norm)
        if rel_b > max(tol_abs, abs(p_b_norm) * 0.005) or rel_t > max(tol_abs, abs(p_t_norm) * 0.005):
            return {
                "performed": False,
                "status": "stopped_at_parent_unclosed",
                "closure_verified": False,
                "formula_mode": "factor",
                "factors": [],
                "offset_items": [],
                "residual": _r4((prod_t - p_t_norm) * (100.0 if parent_is_pct else 1.0)),
                "unauthorized_skipped": unauthorized_skipped,
                "note": (
                    f"构成因子乘积与主指标不闭合（基期乘积 {_r4(prod_b * (100 if parent_is_pct else 1))} vs "
                    f"{_r4(base_value)}；目标期乘积 {_r4(prod_t * (100 if parent_is_pct else 1))} vs {_r4(target_value)}），"
                    "已停在可验证父层。"
                ),
            }

        raw_contribs_norm = calc_lmdi(fb_norm, ft_norm, p_b_norm, p_t_norm)
        scale_out = 100.0 if parent_is_pct else 1.0
        contribs = [c * scale_out for c in raw_contribs_norm]
        formula_mode = "factor"
    elif is_additive:
        contribs = [
            (-(ct - cb) if role == "subtrahend" else (ct - cb))
            for _, role, _, cb, ct in child_vals
        ]
        sum_b = sum((-cb if role == "subtrahend" else cb) for _, role, _, cb, _ in child_vals)
        sum_t = sum((-ct if role == "subtrahend" else ct) for _, role, _, _, ct in child_vals)
        tol_abs = max(float(tolerance_pp), 0.05)
        if abs(sum_b - base_value) > max(tol_abs, abs(base_value) * 0.005) or abs(sum_t - target_value) > max(
            tol_abs, abs(target_value) * 0.005
        ):
            return {
                "performed": False,
                "status": "stopped_at_parent_unclosed",
                "closure_verified": False,
                "formula_mode": "additive",
                "factors": [],
                "offset_items": [],
                "residual": _r4(parent_delta - sum(contribs)),
                "unauthorized_skipped": unauthorized_skipped,
                "note": "加总构成因子之和与主指标不闭合，已停在可验证父层。",
            }
        formula_mode = "additive"
    else:
        return {
            "performed": False,
            "status": "unsupported_factor_roles",
            "closure_verified": False,
            "formula_mode": "mixed",
            "factors": [],
            "offset_items": [],
            "residual": None,
            "unauthorized_skipped": unauthorized_skipped,
            "note": f"构成因子角色组合（{', '.join(roles)}）未声明闭合等式，停在可验证父层。",
        }

    items: list[dict[str, Any]] = []
    for (cm, role, lk_status, cb, ct), c_val in zip(child_vals, contribs):
        share = (c_val / parent_delta) if abs(parent_delta) > 1e-12 else 0.0
        items.append(
            {
                "metric_key": cm.key,
                "metric_name": cm.name,
                "role": role,
                "link_status": lk_status,
                "unit": str(getattr(cm, "unit", "") or ""),
                "base_value": _r4(cb),
                "target_value": _r4(ct),
                "delta": _r4(ct - cb),
                "contribution": _r4(c_val),
                "contribution_display": _r2(c_val),
                "contribution_unit": contrib_unit,
                "share": _r4(share),
                "direction": _sign_dir(c_val),
            }
        )

    items.sort(key=lambda x: abs(float(x["contribution"] or 0.0)), reverse=True)
    sum_contribs = sum(float(x["contribution"] or 0.0) for x in items)
    residual = parent_delta - sum_contribs
    offset_items = [
        x
        for x in items
        if abs(parent_delta) > 1e-12
        and abs(float(x["contribution"] or 0.0)) > 1e-6
        and (float(x["contribution"] or 0.0) * parent_delta < 0)
    ]

    return {
        "performed": True,
        "status": "closed",
        "closure_verified": True,
        "formula_mode": formula_mode,
        "parent_delta": _r4(parent_delta),
        "contribution_unit": contrib_unit,
        "factors": items,
        "offset_items": offset_items,
        "residual": _r4(residual),
        "unauthorized_skipped": unauthorized_skipped,
        "note": "构成因子贡献与总变化闭合校验通过。",
    }


async def run_dimension_drilldowns(
    *,
    metric: SemanticMetric,
    source: DataSource,
    base_period: str,
    target_period: str,
    parent_base: float,
    parent_target: float,
    scope: Mapping[str, Any],
    time_grain: str,
    entities: Sequence[Any],
    reconcile_spec: ReconciliationSpec | None = None,
    max_dims: int = 3,
    only_dimensions: Sequence[str] | None = None,
    include_text_timestamps: bool = False,
) -> list[dict[str, Any]]:
    """Drill into unlocked dimensions independently (`top_3 + others`, never cross-dim added)."""
    all_dims = [dict(d) for d in (metric.dimensions or []) if isinstance(d, Mapping) and d.get("key")]
    locked_keys: set[str] = set()
    for k, v in scope.items():
        if not isinstance(v, (list, tuple, set)):
            locked_keys.add(str(k).lower())
        elif len(v) == 1:
            locked_keys.add(str(k).lower())

    unlocked_dims = [d for d in all_dims if str(d["key"]).lower() not in locked_keys]
    if only_dimensions is not None:
        wanted = {str(x).strip().lower() for x in only_dimensions if str(x).strip()}
        unlocked_dims = [d for d in unlocked_dims if str(d["key"]).lower() in wanted]
    unlocked_dims = unlocked_dims[:max_dims]
    if not unlocked_dims:
        return []

    parent_delta = parent_target - parent_base
    parent_is_pct = "%" in str(getattr(metric, "unit", "") or "")
    agg_kind = infer_aggregation_type(metric.sql_expression)
    is_ratio_like = parent_is_pct or agg_kind == "ratio" or (
        reconcile_spec is not None and bool(reconcile_spec.numerator_sql and reconcile_spec.denominator_sql)
    )
    b_start, b_end = _parse_period_span(base_period, time_grain)
    t_start, t_end = _parse_period_span(target_period, time_grain)
    d_from = min(b_start.isoformat() if b_start else base_period, t_start.isoformat() if t_start else target_period)
    d_to = max(b_end.isoformat() if b_end else base_period, t_end.isoformat() if t_end else target_period)

    breakdowns: list[dict[str, Any]] = []
    for dim in unlocked_dims:
        d_key = str(dim["key"])
        d_label = str(dim.get("label") or d_key)
        raw_col = str(dim.get("column") or d_key)
        bare_col = raw_col.rsplit(".", 1)[-1]

        if (
            reconcile_spec is not None
            and reconcile_spec.fact_table
            and reconcile_spec.period_column
            and reconcile_spec.numerator_sql
            and reconcile_spec.denominator_sql
        ):
            spec_dim_col = reconcile_spec.scope_columns.get(d_key) or bare_col
            bd = await _ratio_drilldown_via_spec(
                source=source,
                spec=reconcile_spec,
                dim_key=d_key,
                dim_label=d_label,
                fact_dim_col=spec_dim_col,
                base_period=base_period,
                target_period=target_period,
                grain=time_grain,
                scope=scope,
                parent_delta=parent_delta,
                parent_is_pct=parent_is_pct,
            )
            if bd is not None:
                breakdowns.append(bd)
                continue

        try:
            sql, _ = compile_metric_sql(
                metric,
                source=source,
                entities=entities,
                date_from=d_from,
                date_to=d_to,
                group_by_date=True,
                time_grain=time_grain,
                group_by=[d_key],
                filters=scope or None,
                include_text_timestamps=include_text_timestamps,
                limit=201,
            )
            res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=15, max_rows=200))
            if res.truncated:
                raise ValueError("分组结果超过上限，无法核对完整贡献。")
        except Exception:  # noqa: BLE001
            breakdowns.append(
                {
                    "dimension_key": d_key,
                    "dimension_label": d_label,
                    "cross_dimension_additive": False,
                    "status": "query_failed_stopped_at_parent",
                    "closure_verified": False,
                    "top_items": [],
                    "others": None,
                    "note": f"维度「{d_label}」无法在当前口径下直接分组下钻，停在父层。",
                }
            )
            continue

        slice_map: dict[str, list[float | None]] = {}
        for r in res.rows or []:
            if not r or len(r) < 3 or r[0] is None or r[1] is None:
                continue
            p_s = str(r[0]).strip()
            sv = str(r[1]).strip()
            val = float(r[-1]) if r[-1] is not None else None
            pair = slice_map.setdefault(sv, [None, None])
            if p_s == base_period:
                pair[0] = val
            elif p_s == target_period:
                pair[1] = val

        if len(slice_map) < 2:
            breakdowns.append(
                {
                    "dimension_key": d_key,
                    "dimension_label": d_label,
                    "cross_dimension_additive": False,
                    "status": "single_segment_only",
                    "closure_verified": False,
                    "top_items": [
                        {
                            "slice": k,
                            "base_value": _r4(v[0]),
                            "target_value": _r4(v[1]),
                            "delta": _r4((v[1] - v[0]) if (v[0] is not None and v[1] is not None) else None),
                            "contribution": None,
                        }
                        for k, v in slice_map.items()
                    ],
                    "others": None,
                    "note": f"维度「{d_label}」仅含 {len(slice_map)} 个切片，无需跨切片拆解。",
                }
            )
            continue

        measure = reconcile_spec.measure if reconcile_spec else None
        non_additive = measure and measure["kind"] not in ("sum", "count", "last")
        if is_ratio_like or non_additive:
            readings = [
                {
                    "slice": k,
                    "base_value": _r4(v[0]),
                    "target_value": _r4(v[1]),
                    "delta": _r4((v[1] - v[0]) if (v[0] is not None and v[1] is not None) else None),
                    "contribution": None,
                }
                for k, v in slice_map.items()
            ]
            readings.sort(key=lambda x: abs(float(x["delta"] or 0.0)), reverse=True)
            breakdowns.append(
                {
                    "dimension_key": d_key,
                    "dimension_label": d_label,
                    "cross_dimension_additive": False,
                    "status": "non_additive" if non_additive else "stopped_at_parent_missing_denominator",
                    "closure_verified": False,
                    "top_items": readings[:3],
                    "others": None,
                    "note": f"「{d_label}」各组读数需按原口径重新汇总，不能相加计算贡献。" if non_additive else (
                        f"维度「{d_label}」缺少可分配的分子分母权重，仅展示各切片自身读数变化，"
                        "不强行按比率直接相加贡献（停在可验证父层）。"
                    ),
                }
            )
            continue

        add_items: list[dict[str, Any]] = []
        sum_b = Fraction(0)
        sum_t = Fraction(0)
        for sv, (vb, vt) in slice_map.items():
            fb = Fraction(str(vb)) if vb is not None else Fraction(0)
            ft = Fraction(str(vt)) if vt is not None else Fraction(0)
            sum_b += fb
            sum_t += ft
            d_f = ft - fb
            add_items.append(
                {
                    "slice": sv,
                    "base_value": _r4(float(fb)),
                    "target_value": _r4(float(ft)),
                    "delta": _r4(float(d_f)),
                    "contribution": _r4(float(d_f)),
                    "contribution_display": _r2(float(d_f)),
                    "share": _r4(float(d_f) / parent_delta) if abs(parent_delta) > 1e-12 else 0.0,
                }
            )
        add_items.sort(key=lambda x: abs(float(x["contribution"] or 0.0)), reverse=True)
        closed = abs(float(sum_b) - parent_base) <= max(0.05, abs(parent_base) * 0.005) and abs(
            float(sum_t) - parent_target
        ) <= max(0.05, abs(parent_target) * 0.005)
        top_3 = add_items[:3]
        rest = add_items[3:]
        others_sum = sum(float(x["contribution"] or 0.0) for x in rest)
        breakdowns.append(
            {
                "dimension_key": d_key,
                "dimension_label": d_label,
                "cross_dimension_additive": False,
                "status": "closed" if closed else "unclosed_stopped_at_parent",
                "closure_verified": closed,
                "contribution_unit": str(getattr(metric, "unit", "") or ""),
                "parent_delta": _r4(parent_delta),
                "top_items": top_3,
                "others": (
                    {"slice": "其余合计", "count": len(rest), "contribution": _r4(others_sum), "contribution_display": _r2(others_sum)}
                    if rest
                    else None
                ),
                "note": "各切片贡献之和与父层总变化闭合（不同维度为独立切面，禁止跨维相加）。" if closed else "切片加总与父层存在未闭合差额。",
            }
        )

    return breakdowns


async def _ratio_drilldown_via_spec(
    *,
    source: DataSource,
    spec: ReconciliationSpec,
    dim_key: str,
    dim_label: str,
    fact_dim_col: str,
    base_period: str,
    target_period: str,
    grain: str,
    scope: Mapping[str, Any],
    parent_delta: float,
    parent_is_pct: bool,
) -> dict[str, Any] | None:
    """Compute exact Fraction midpoint symmetric ratio decomposition (`ratio_effects`) per unlocked dimension."""
    try:
        _validate_column_identifier(fact_dim_col, field="drilldown.fact_dim_col")
    except Exception:  # noqa: BLE001
        return None

    q_fact, period_col = fact_period_source(source, spec)
    q_dim = _format_col_ref(source, spec.fact_table, f"f.{fact_dim_col}")
    q_p = f"f.{period_col}"
    p_bucket = _date_bucket_expr(q_p, grain, source.kind, temporal_kind="text")

    m_join = ""
    if spec.master_table and spec.master_join_columns:
        q_master = _format_table_ref(source, spec.master_table)
        on_parts = [
            f"{_format_col_ref(source, spec.fact_table, f'f.{fc}')} = "
            f"{_format_col_ref(source, spec.master_table, f'm.{mc}')}"
            for fc, mc in spec.master_join_columns.items()
        ]
        m_join = f" LEFT JOIN {q_master} m ON {' AND '.join(on_parts)}"

    where_parts = [
        f"{p_bucket} IN ({_sql_literal(base_period, dialect=source.kind)}, {_sql_literal(target_period, dialect=source.kind)})"
    ]
    if spec.valid_filter_sql:
        where_parts.append(f"({spec.valid_filter_sql})")
    where_parts.extend(_build_scope_where(source, spec.fact_table, scope, spec.scope_columns, table_alias="f"))

    if spec.denominator_dedup_column and spec.denominator_dedup_grain:
        try:
            _validate_column_identifier(spec.denominator_dedup_column, field="drilldown.denominator_dedup_column")
            for dg_col in spec.denominator_dedup_grain:
                _validate_column_identifier(dg_col, field="drilldown.denominator_dedup_grain")
        except Exception:  # noqa: BLE001
            return None
        q_dcap = _format_col_ref(source, spec.fact_table, f"f.{spec.denominator_dedup_column}")
        dedup_grain_low = {str(c).strip().lower() for c in spec.denominator_dedup_grain}
        dim_in_dedup_grain = fact_dim_col.strip().lower() in dedup_grain_low
        # A weekly or monthly bucket contains multiple independent daily bases.
        dedup_cols_clean = [
            c for c in spec.denominator_dedup_grain
            if c != fact_dim_col and (grain != "day" or c != spec.period_column)
        ]
        extra_grp = [
            _format_col_ref(source, spec.fact_table, f"f.{c}")
            for c in dedup_cols_clean
        ]
        inner_grp = ", ".join([p_bucket, q_dim, *extra_grp])
        num_sql = (
            f"SELECT {p_bucket} AS _p, {q_dim} AS _slice, ({spec.numerator_sql}) AS _num "
            f"FROM {q_fact} f{m_join} "
            f"WHERE {' AND '.join(where_parts)} "
            f"GROUP BY {p_bucket}, {q_dim} ORDER BY 1, 2"
        )
        if dim_in_dedup_grain:
            den_sql = (
                f"SELECT _p, _slice, SUM(_g_den) AS _den FROM ("
                f"SELECT {p_bucket} AS _p, {q_dim} AS _slice, MAX({q_dcap}) AS _g_den "
                f"FROM {q_fact} f{m_join} "
                f"WHERE {' AND '.join(where_parts)} "
                f"GROUP BY {inner_grp}"
                f") _dd GROUP BY _p, _slice ORDER BY 1, 2"
            )
        else:
            # Sub-grain slice (e.g. shift_code) sharing a parent-grain deduplicated capacity ceiling
            # (e.g. daily line theory_qty): allocate each parent group's MAX(cap) evenly across the
            # distinct slices present in that parent group so total denominator NEVER double-counts!
            extra_sel = "".join(f", {col} AS _eg{idx}" for idx, col in enumerate(extra_grp))
            den_sql = (
                f"SELECT {p_bucket} AS _p, {q_dim} AS _slice{extra_sel}, MAX({q_dcap}) AS _g_den "
                f"FROM {q_fact} f{m_join} "
                f"WHERE {' AND '.join(where_parts)} "
                f"GROUP BY {inner_grp} ORDER BY 1, 2"
            )
        try:
            checked_n = guard_check(num_sql, readonly=True, dialect=source.kind, source_name=source.name)
            checked_d = guard_check(den_sql, readonly=True, dialect=source.kind, source_name=source.name)
            res_n = await run_query(source, checked_n, limits=QueryLimits(timeout_seconds=15, max_rows=300))
            res_d = await run_query(source, checked_d, limits=QueryLimits(timeout_seconds=15, max_rows=500))
            if res_n.truncated or res_d.truncated:
                return None
        except Exception:  # noqa: BLE001
            return None
        den_map: dict[tuple[str, str], Any] = {}
        if dim_in_dedup_grain:
            for r in res_d.rows or []:
                if r and len(r) >= 3 and r[0] is not None and r[1] is not None:
                    den_map[(str(r[0]).strip(), str(r[1]).strip())] = r[2]
        else:
            parent_groups: dict[tuple[str, ...], dict[str, Fraction]] = {}
            for r in res_d.rows or []:
                if not r or len(r) < 3 or r[0] is None or r[1] is None:
                    continue
                p_val = str(r[0]).strip()
                sl_val = str(r[1]).strip()
                eg_vals = tuple(str(x).strip() if x is not None else "" for x in r[2:-1])
                d_val = Fraction(str(r[-1])) if r[-1] is not None else Fraction(0)
                g_key = (p_val, *eg_vals)
                g_slices = parent_groups.setdefault(g_key, {})
                prev = g_slices.get(sl_val)
                if prev is None or d_val > prev:
                    g_slices[sl_val] = d_val
            for g_key, g_slices in parent_groups.items():
                if not g_slices:
                    continue
                p_val = g_key[0]
                parent_cap = max(g_slices.values())
                share = parent_cap / Fraction(len(g_slices))
                for sl_val in g_slices:
                    k_ps = (p_val, sl_val)
                    den_map[k_ps] = den_map.get(k_ps, Fraction(0)) + share
        fact_rows_nd = [
            [r[0], r[1], r[2], den_map.get((str(r[0]).strip(), str(r[1]).strip()), Fraction(0))]
            for r in (res_n.rows or [])
            if r and len(r) >= 3 and r[0] is not None and r[1] is not None
        ]
    else:
        sql = (
            f"SELECT {p_bucket} AS _p, {q_dim} AS _slice, "
            f"({spec.numerator_sql}) AS _num, ({spec.denominator_sql}) AS _den "
            f"FROM {q_fact} f{m_join} "
            f"WHERE {' AND '.join(where_parts)} "
            f"GROUP BY {p_bucket}, {q_dim} ORDER BY 1, 2"
        )
        try:
            checked = guard_check(sql, readonly=True, dialect=source.kind, source_name=source.name)
            res = await run_query(source, checked, limits=QueryLimits(timeout_seconds=15, max_rows=300))
            if res.truncated:
                return None
        except Exception:  # noqa: BLE001
            return None
        fact_rows_nd = list(res.rows or [])

    ded_by_p_slice: dict[tuple[str, str], Fraction] = {}
    unallocated_ded_by_period: dict[str, Fraction] | None = None
    if spec.deduction_table and spec.deduction_period_column and spec.deduction_amount_sql:
        # A supplied mapping defines which loss dimensions can be attributed.
        # Older specs without one share the fact table's column names.
        if spec.deduction_scope_columns:
            ded_dim_col = spec.deduction_scope_columns.get(dim_key) or spec.deduction_scope_columns.get(fact_dim_col)
        else:
            ded_dim_col = fact_dim_col
        q_ded = _format_table_ref(source, spec.deduction_table)
        q_dp = _format_col_ref(source, spec.deduction_table, f"b.{spec.deduction_period_column}")
        dp_bucket = _date_bucket_expr(q_dp, grain, source.kind, temporal_kind="text")
        ded_scope_map = spec.deduction_scope_columns or spec.scope_columns
        ded_where = [
            f"{dp_bucket} IN ({_sql_literal(base_period, dialect=source.kind)}, {_sql_literal(target_period, dialect=source.kind)})",
            *_build_scope_where(source, spec.deduction_table, scope, ded_scope_map, table_alias="b"),
        ]
        join_cf = ""
        if spec.factor_lookup_table and spec.factor_lookup_deduction_key and spec.factor_lookup_key:
            q_cf = _format_table_ref(source, spec.factor_lookup_table)
            q_bfk = _format_col_ref(source, spec.deduction_table, f"b.{spec.factor_lookup_deduction_key}")
            q_cfk = _format_col_ref(source, spec.factor_lookup_table, f"cf.{spec.factor_lookup_key}")
            join_cf = f" LEFT JOIN {q_cf} cf ON {q_cfk} = {q_bfk}"

        slice_ded_ok = False
        if ded_dim_col:
            try:
                _validate_column_identifier(ded_dim_col, field="drilldown.ded_dim_col")
                q_ddim = _format_col_ref(source, spec.deduction_table, f"b.{ded_dim_col}")
                d_sql = (
                    f"SELECT {dp_bucket} AS _p, {q_ddim} AS _slice, COALESCE({spec.deduction_amount_sql}, 0) AS _ded "
                    f"FROM {q_ded} b{join_cf} WHERE {' AND '.join(ded_where)} GROUP BY {dp_bucket}, {q_ddim}"
                )
                checked_d = guard_check(d_sql, readonly=True, dialect=source.kind, source_name=source.name)
                d_res = await run_query(source, checked_d, limits=QueryLimits(timeout_seconds=15, max_rows=300))
                if d_res.truncated:
                    return None
                ded_by_p_slice = {
                    (str(dr[0]).strip(), str(dr[1]).strip()): Fraction(str(dr[2]))
                    for dr in d_res.rows or []
                    if dr and dr[0] is not None and dr[1] is not None and dr[2] is not None
                }
                slice_ded_ok = True
            except Exception:  # noqa: BLE001
                slice_ded_ok = False

        if not slice_ded_ok:
            # Exact algebraic decomposition when deduction table is recorded at parent grain (e.g. daily line scrap
            # without shift_code): NEVER allocate daily deduction to slices! Compute slice contributions on gross
            # output and keep parent-level deduction rate change explicitly separate as `unallocated_deduction`!
            try:
                p_ded_sql = (
                    f"SELECT {dp_bucket} AS _p, COALESCE({spec.deduction_amount_sql}, 0) AS _ded "
                    f"FROM {q_ded} b{join_cf} WHERE {' AND '.join(ded_where)} GROUP BY {dp_bucket}"
                )
                checked_pd = guard_check(p_ded_sql, readonly=True, dialect=source.kind, source_name=source.name)
                pd_res = await run_query(source, checked_pd, limits=QueryLimits(timeout_seconds=15, max_rows=50))
                if pd_res.truncated:
                    return None
                unallocated_ded_by_period = {base_period: Fraction(0), target_period: Fraction(0)}
                for dr in pd_res.rows or []:
                    if dr and dr[0] is not None and dr[1] is not None:
                        unallocated_ded_by_period[str(dr[0]).strip()] = Fraction(str(dr[1]))
            except Exception:  # noqa: BLE001
                return {
                    "dimension_key": dim_key,
                    "dimension_label": dim_label,
                    "cross_dimension_additive": False,
                    "status": "stopped_at_parent_unallocatable_deduction",
                    "closure_verified": False,
                    "top_items": [],
                    "others": None,
                    "note": f"扣减表缺少维度「{dim_label}」归属键且无法查询父层总扣减，已停在可验证父层。",
                }

    slices_nd: dict[str, list[Fraction]] = {}
    for r in fact_rows_nd:
        if not r or len(r) < 4 or r[0] is None or r[1] is None:
            continue
        p_s = str(r[0]).strip()
        sv = str(r[1]).strip()
        raw_n = r[2] if isinstance(r[2], Fraction) else (Fraction(str(r[2])) if r[2] is not None else Fraction(0))
        raw_d = r[3] if isinstance(r[3], Fraction) else (Fraction(str(r[3])) if r[3] is not None else Fraction(0))
        net_n = raw_n - ded_by_p_slice.get((p_s, sv), Fraction(0))
        vec = slices_nd.setdefault(sv, [Fraction(0), Fraction(0), Fraction(0), Fraction(0)])
        if p_s == base_period:
            vec[0] += net_n
            vec[1] += raw_d
        elif p_s == target_period:
            vec[2] += net_n
            vec[3] += raw_d

    live_keys = [k for k, v in slices_nd.items() if v[1] > 0 or v[3] > 0]
    if len(live_keys) < 2:
        return {
            "dimension_key": dim_key,
            "dimension_label": dim_label,
            "cross_dimension_additive": False,
            "status": "single_segment_only",
            "closure_verified": False,
            "top_items": [],
            "others": None,
            "note": f"维度「{dim_label}」有效切片不足 2 个，无需跨切片拆解。",
        }

    try:
        r_base, r_target, effects = ratio_effects(
            [(slices_nd[k][0], slices_nd[k][1], slices_nd[k][2], slices_nd[k][3]) for k in live_keys]
        )
    except ValueError:
        return None

    scale_mult = 100.0 if parent_is_pct else 1.0
    contrib_unit = "个百分点" if parent_is_pct else ""
    unalloc_ded_info: dict[str, Any] | None = None
    unalloc_ded_contrib = 0.0
    if unallocated_ded_by_period is not None:
        tot_den_b = sum(slices_nd[k][1] for k in live_keys)
        tot_den_t = sum(slices_nd[k][3] for k in live_keys)
        ded_b = unallocated_ded_by_period.get(base_period, Fraction(0))
        ded_t = unallocated_ded_by_period.get(target_period, Fraction(0))
        ded_rate_b = (ded_b / tot_den_b) if tot_den_b > 0 else Fraction(0)
        ded_rate_t = (ded_t / tot_den_t) if tot_den_t > 0 else Fraction(0)
        unalloc_ded_contrib = float(-(ded_rate_t - ded_rate_b)) * scale_mult
        unalloc_ded_info = {
            "deduction_table": spec.deduction_table,
            "base_deduction": float(ded_b),
            "target_deduction": float(ded_t),
            "base_rate_pp": _r4(float(ded_rate_b) * scale_mult),
            "target_rate_pp": _r4(float(ded_rate_t) * scale_mult),
            "contribution": _r4(unalloc_ded_contrib),
            "contribution_display": _r2(unalloc_ded_contrib),
            "contribution_unit": contrib_unit,
            "allocated_to_slices": False,
            "note": (
                f"当前口径无法按「{dim_label}」确认扣减归属，扣减量按父层汇总，未分摊到单个切片。"
                f"两期扣减分别为 {float(ded_b):g} 与 {float(ded_t):g}，对总变化的净影响为 {_r2(unalloc_ded_contrib):+.2f} {contrib_unit}。"
            ),
        }

    total_delta_calc = float(r_target - r_base) * scale_mult + unalloc_ded_contrib
    closure_gap = parent_delta - total_delta_calc
    closure_ok = abs(closure_gap) <= max(0.05, abs(parent_delta) * 0.01)

    items: list[dict[str, Any]] = []
    for k, (w_b, w_t, rb, rt, mix_e, rate_e) in zip(live_keys, effects):
        tot_c = float(mix_e + rate_e) * scale_mult
        mix_c = float(mix_e) * scale_mult
        rate_c = float(rate_e) * scale_mult
        own_d = (float(rt) - float(rb)) * scale_mult
        nb, db, nt, dt = slices_nd[k]
        items.append(
            {
                "slice": k,
                "basis": "gross_output_before_unallocated_deduction" if unalloc_ded_info else "net_ratio",
                "base_numerator": _r4(float(nb)),
                "base_denominator": _r4(float(db)),
                "target_numerator": _r4(float(nt)),
                "target_denominator": _r4(float(dt)),
                "base_value": _r4(float(rb) * scale_mult),
                "target_value": _r4(float(rt) * scale_mult),
                "own_delta": _r4(own_d),
                "own_delta_display": _r2(own_d),
                "weight_base": _r4(float(w_b)),
                "weight_target": _r4(float(w_t)),
                "mix_contribution": _r4(mix_c),
                "rate_contribution": _r4(rate_c),
                "contribution": _r4(tot_c),
                "contribution_display": _r2(tot_c),
                "contribution_unit": contrib_unit,
                "share": _r4(tot_c / parent_delta) if abs(parent_delta) > 1e-12 else 0.0,
            }
        )

    items.sort(key=lambda x: abs(float(x["contribution"] or 0.0)), reverse=True)
    top_3 = items[:3]
    rest = items[3:]
    others_c = sum(float(x["contribution"] or 0.0) for x in rest)
    return {
        "dimension_key": dim_key,
        "dimension_label": dim_label,
        "cross_dimension_additive": False,
        "status": "closed" if closure_ok else "unclosed_stopped_at_parent",
        "closure_verified": closure_ok,
        "parent_delta": _r4(parent_delta),
        "sum_of_slices": _r4(total_delta_calc),
        "closure_gap": _r4(closure_gap),
        "contribution_unit": contrib_unit,
        "top_items": top_3,
        "unallocated_deduction": unalloc_ded_info,
        "others": (
            {
                "slice": "其余合计",
                "count": len(rest),
                "contribution": _r4(others_c),
                "contribution_display": _r2(others_c),
                "contribution_unit": contrib_unit,
            }
            if rest
            else None
        ),
        "note": (
            (
                f"按「{dim_label}」对扣减前分子执行对称比率拆解，并将父层未分摊扣减项独立列示，合计与父层变化精确闭合；不同维度为独立切面，禁止跨维相加。"
                if unalloc_ded_info
                else f"按「{dim_label}」对称比率拆解（结构效应 + 自身效应）与父层变化闭合；不同维度为独立切面，禁止跨维相加。"
            )
            if closure_ok
            else f"按「{dim_label}」拆解汇总与父层存在差额 {_r2(closure_gap)}，已标记未闭合。"
        ),
    }
