"""Constrained Business-Rule-to-Executable-SQL Compiler (`compiler.py`).

Bridges:
  Business Spec Evidence + Authorized DB Schema -> Semantic Blueprint -> Confirmed Business Rules ->
  ANSI-Portable Executable SQL Template & Reconciliation Spec (SQLite + PostgreSQL).

Strict Guardrails:
- ZERO customer/industry hardcoding (works identically for manufacturing TEEP, logistics SLA, finance, etc.).
- NEVER reads `reference_answer` documents to reverse-engineer formulas — formulas come strictly from
  authorized schema metadata + business spec documents + confirmed business rules!
- NEVER executes free-text or arbitrary LLM-generated SQL — only compiles validated identifier references
  that exist verbatim in the authorized datasource's `schema_cache`!
- When a confirmed rule cannot be realized with available columns (e.g. `factory_calendar` without a
  calendar table), explicitly reports `unmapped_rules` for technical builder handoff instead of faking success.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import re
from typing import Any

from app.db.models import DataSource
from app.semantics.periods import PeriodAssignment, blocking_issue
from app.db.models_modeling import ModelingCandidate, ModelingSourceDoc

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Generic semantic role scoring tokens (domain-agnostic, never tied to one customer)
_NUMERATOR_TOKENS = (
    "good", "delivered_on_time", "on_time", "qualified", "pass", "ok_qty", "actual_output",
    "completed", "fulfilled", "net_output", "valid_output", "dispatched_on_time",
)
_THEORY_DENOM_TOKENS = (
    "theory", "theoretical", "full_cap", "max_cap", "calendar_cap", "cap_racks", "capacity",
)
_SHIFT_QUALIFIERS = ("shift", "per_shift", "sub", "slot", "batch")
_DAY_QUALIFIERS = ("full_day", "day_", "daily", "total_day", "24h")
_GENERAL_DENOM_TOKENS = (
    "total_orders", "total_qty", "total_count", "total_shipments", "order_count", "total_units",
    "target_qty", "planned", "plan_", "budget", "denominator",
)
_INTERMEDIATE_FACTOR_TOKENS = (
    "planned", "dispatched_on_time", "plan_racks", "plan_qty", "scheduled", "shipped_on_time",
)
_DIM_TOKENS = (
    "_code", "_id", "shift", "carrier", "warehouse", "line", "factory", "region", "store",
    "plant", "shop", "workshop", "channel", "dept", "category", "team",
)
_MEASURE_EXCLUSION_TOKENS = (
    "_racks", "_qty", "_count", "_cnt", "_amount", "_amt", "_minutes", "_mins", "_hours", "_hrs",
    "_seconds", "_rate", "_ratio", "_pct", "_price", "_cost", "_value", "theory", "theoretical",
    "planned", "plan_", "good_", "scrap", "orders", "units", "delivered", "dispatched", "output",
    "capacity", "cap_", "budget", "target_", "duration", "downtime", "runtime", "volume", "weight",
    "revenue", "profit", "max_", "min_", "quota", "limit", "ceiling", "accepted", "pass_",
)


def _is_measure_like_col(col: str) -> bool:
    low = str(col or "").lower()
    return any(tok in low for tok in _MEASURE_EXCLUSION_TOKENS)


def _is_capacity_ceiling_col(col: str) -> bool:
    low = str(col or "").lower()
    return any(tok in low for tok in (*_THEORY_DENOM_TOKENS, *_DAY_QUALIFIERS))


def _safe_ident(name: str) -> str:
    s = str(name or "").strip()
    if not _SAFE_IDENT_RE.fullmatch(s):
        raise ValueError(f"非法标识符「{s}」")
    return s


def _spec_corpus(docs: Sequence[ModelingSourceDoc]) -> str:
    """Concatenate ONLY non-reference-answer docs (NEVER peek at reference answers when building formulas!)."""
    return "\n".join(
        str(d.raw_text or "")
        for d in docs
        if getattr(d, "doc_role", "") != "reference_answer" and getattr(d, "parse_status", "parsed") == "parsed"
    )


def _mentioned_columns_near(corpus: str, cols: Sequence[str], context_keywords: Sequence[str]) -> list[str]:
    """Find authorized schema column names explicitly mentioned in business spec text near given business terms."""
    if not corpus or not cols:
        return []
    hits: list[str] = []
    # Check narrow clause-level segments first (splitting on commas too so "分子 A，分母 B" never cross-contaminates!)
    clauses = [seg.strip() for seg in re.split(r"[\n。；;！？!?，,]+", corpus) if seg.strip()]
    for col in cols:
        pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(col)}(?![A-Za-z0-9_])", re.IGNORECASE)
        for seg in clauses:
            if pat.search(seg) and any(kw in seg.lower() for kw in context_keywords):
                if col not in hits:
                    hits.append(col)
                break
    return hits


def _pick_best_col(
    cols: Sequence[str],
    *,
    preferred_exact: Sequence[str] = (),
    token_groups: Sequence[Sequence[str]] = (),
    exclude: set[str] | None = None,
) -> str | None:
    excl = {x.lower() for x in (exclude or set())}
    for col in preferred_exact:
        if col and col.lower() not in excl and col in cols:
            return col
    for tokens in token_groups:
        for tok in tokens:
            for col in cols:
                if col.lower() in excl:
                    continue
                if tok in col.lower():
                    return col
    return None


def is_date_like_col(col: str) -> bool:
    """Generic check for date/period column names (covers stat_date, biz_day, work_day, dt, etc., excluding capacity measures)."""
    low = str(col or "").strip().lower()
    if not low or _is_measure_like_col(low):
        return False
    if any(ex in low for ex in ("full_day", "day_cap", "day_theory", "days_", "_days")):
        return False
    if low in ("dt", "day", "date", "period", "biz_day", "stat_day", "work_day", "cal_day"):
        return True
    return any(
        tok in low
        for tok in ("stat_date", "order_date", "biz_date", "prod_date", "date", "_day", "day_", "_dt", "dt_", "period")
    )


def _extract_ai_role_columns(
    ai_concept_mappings: Sequence[Mapping[str, Any]],
    *,
    table_name: str,
    valid_cols: Sequence[str],
) -> dict[str, list[str]]:
    """Map validated LLM concept_mappings onto semantic blueprint slots (strictly verified against authorized columns!)."""
    valid_map = {str(c).lower(): str(c) for c in valid_cols}
    t_low = str(table_name or "").strip().lower()
    roles: dict[str, list[str]] = {
        "date": [],
        "numerator": [],
        "denominator": [],
        "denominator_capacity": [],
        "intermediate": [],
        "dimension": [],
        "subgrain": [],
        "deduction_amount": [],
        "deduction_occ_date": [],
        "deduction_reg_date": [],
    }
    for mp in ai_concept_mappings or ():
        if not isinstance(mp, Mapping):
            continue
        mt = str(mp.get("table") or "").strip().lower()
        mc = str(mp.get("column") or "").strip().lower()
        if mt and t_low and mt != t_low:
            continue
        if mc not in valid_map:
            continue
        canon_c = valid_map[mc]
        concept = f"{mp.get('concept') or ''} {mp.get('reason') or ''}".lower()
        if any(k in concept for k in ("date", "period", "biz_day", "stat_date", "日期", "统计日", "业务日")):
            if canon_c not in roles["date"]:
                roles["date"].append(canon_c)
        elif any(k in concept for k in ("intermediate", "planned", "dispatched", "计划", "排产", "出库", "中间因子")):
            if canon_c not in roles["intermediate"]:
                roles["intermediate"].append(canon_c)
        elif any(k in concept for k in ("numerator", "good", "output", "delivered", "on_time", "分子", "良品", "合格", "产出", "准时送达", "达成")):
            if canon_c not in roles["numerator"]:
                roles["numerator"].append(canon_c)
        elif any(k in concept for k in ("theory", "capacity", "ceiling", "max_cap", "理论", "满载", "产能")):
            if canon_c not in roles["denominator_capacity"]:
                roles["denominator_capacity"].append(canon_c)
            if canon_c not in roles["denominator"]:
                roles["denominator"].append(canon_c)
        elif any(k in concept for k in ("denominator", "total", "分母", "总订单", "总量", "总数")):
            if canon_c not in roles["denominator"]:
                roles["denominator"].append(canon_c)
        elif any(k in concept for k in ("shift", "carrier", "subgrain", "sub_grain", "班次", "承运商", "子粒度")):
            if canon_c not in roles["subgrain"]:
                roles["subgrain"].append(canon_c)
            if canon_c not in roles["dimension"]:
                roles["dimension"].append(canon_c)
        elif any(k in concept for k in ("entity", "object", "dimension", "line", "warehouse", "factory", "region", "对象", "产线", "仓库", "工厂", "区域", "维度")):
            if canon_c not in roles["dimension"]:
                roles["dimension"].append(canon_c)
    return roles


def infer_semantic_blueprint(
    *,
    schema_profile: Mapping[str, Any],
    docs: Sequence[ModelingSourceDoc],
    source_id: str,
    existing_metric_tech: Mapping[str, Any] | None = None,
    ai_concept_mappings: Sequence[Mapping[str, Any]] = (),
    explicit_column_roles: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Infer a constrained, schema-grounded semantic blueprint from authorized tables + business spec docs."""
    fact_info = schema_profile.get("fact_table")
    if not fact_info:
        return None
    ftbl, fcols = fact_info
    fcols = [str(c) for c in fcols if _SAFE_IDENT_RE.fullmatch(str(c))]
    if not fcols:
        return None

    corpus = _spec_corpus(docs)
    corpus_low = corpus.lower()
    explicit = dict(explicit_column_roles or {})
    ai_roles = _extract_ai_role_columns(ai_concept_mappings, table_name=ftbl, valid_cols=fcols)

    # Date & timestamp columns (explicit -> existing -> AI mapping -> generic date-like col -> clause-scoped spec mention)
    date_col = ""
    if explicit.get("date_column") in fcols:
        date_col = str(explicit["date_column"])
    if not date_col and existing_metric_tech and existing_metric_tech.get("date_column") in fcols:
        date_col = str(existing_metric_tech["date_column"])
    if not date_col and ai_roles["date"]:
        non_measure_ai_date = [c for c in ai_roles["date"] if not _is_measure_like_col(c)]
        if non_measure_ai_date:
            date_col = non_measure_ai_date[0]
    if not date_col:
        # Prefer clause-mentioned columns that ALSO look date-like, then any date-like column in schema
        spec_date_cols = [
            c
            for c in _mentioned_columns_near(
                corpus,
                fcols,
                ("统计日期", "业务日期", "生产日期", "订单日期", "日期", "stat_date", "biz_day", "period", "date"),
            )
            if not _is_measure_like_col(c) and not any(t in c.lower() for t in _THEORY_DENOM_TOKENS)
        ]
        date_like_spec = [c for c in spec_date_cols if is_date_like_col(c)]
        if date_like_spec:
            date_col = date_like_spec[0]
        else:
            date_col = next((c for c in fcols if is_date_like_col(c)), "")
        if not date_col and spec_date_cols:
            date_col = spec_date_cols[0]
    if not date_col:
        return None

    start_ts_col = next(
        (c for c in fcols if "start" in c.lower() and ("ts" in c.lower() or "time" in c.lower())),
        None,
    )
    end_ts_col = next(
        (c for c in fcols if "end" in c.lower() and ("ts" in c.lower() or "time" in c.lower())),
        None,
    )

    # Pre-identify spec-mentioned & AI-mapped measure columns so renamed measures (e.g. `max_by_team`)
    # are NEVER mistakenly classified into `dim_cols`!
    pre_spec_measures = {
        c.lower()
        for c in (
            *ai_roles["numerator"],
            *ai_roles["denominator"],
            *ai_roles["denominator_capacity"],
            *ai_roles["intermediate"],
            *_mentioned_columns_near(
                corpus,
                fcols,
                ("分子", "良品", "合格", "准时", "送达", "达成", "产出", "除以", "分母", "理论", "满载", "产能", "总订单", "总量", "总数"),
            ),
            *(
                str(explicit[k])
                for k in ("numerator_column", "denominator_column", "intermediate_column")
                if explicit.get(k)
            ),
        )
    }

    # Dimensions & entity/subgrain split (explicit + existing + AI + generic dim tokens)
    if existing_metric_tech and existing_metric_tech.get("dimensions"):
        dim_defs = [dict(d) for d in existing_metric_tech["dimensions"] if isinstance(d, Mapping) and d.get("column") in fcols]
        dim_cols = [str(d["column"]) for d in dim_defs]
    else:
        dim_cols = [
            c
            for c in fcols
            if c.lower() != date_col.lower()
            and c not in (start_ts_col, end_ts_col)
            and c.lower() not in pre_spec_measures
            and (
                any(tok in c.lower() for tok in _DIM_TOKENS)
                or c in ai_roles["dimension"]
                or c in [str(x) for x in (explicit.get("dimension_columns") or [])]
                or c in (explicit.get("parent_object_column"), explicit.get("object_column"), explicit.get("subgrain_column"))
            )
            and not _is_measure_like_col(c)
            and c.lower() not in ("id", "is_valid", "status")
        ]
        # Preserve explicitly specified parent_object / object / subgrain columns in strict hierarchy order!
        ordered_explicit_dims: list[str] = []
        for ek in ("parent_object_column", "object_column", "subgrain_column"):
            ev = explicit.get(ek)
            if isinstance(ev, str) and ev in fcols and ev != date_col and ev not in ordered_explicit_dims:
                ordered_explicit_dims.append(ev)
        if ordered_explicit_dims:
            dim_cols = [*ordered_explicit_dims, *[c for c in dim_cols if c not in ordered_explicit_dims]]
        for ac in ai_roles["dimension"]:
            if ac in fcols and ac not in dim_cols and ac != date_col:
                dim_cols.append(ac)
        dim_defs = [{"key": c, "label": c, "column": c} for c in dim_cols[:5]]

    subgrain_col = (
        str(explicit["subgrain_column"])
        if explicit.get("subgrain_column") in dim_cols
        else (
            ai_roles["subgrain"][0]
            if ai_roles["subgrain"] and ai_roles["subgrain"][0] in dim_cols
            else next(
                (c for c in dim_cols if any(k in c.lower() for k in ("shift", "batch", "slot", "carrier", "channel"))),
                None,
            )
        )
    )
    object_join_cols = [c for c in dim_cols if c != subgrain_col] or dim_cols[:2]

    # Numerator column (explicit -> AI mapping -> clause-scoped spec mention -> generic role heuristic)
    spec_num_cols = [
        c
        for c in _mentioned_columns_near(
            corpus,
            fcols,
            ("分子", "良品", "合格", "准时", "送达", "达成", "产出", "good", "on_time", "delivered", "numerator"),
        )
        if not any(t in c.lower() for t in (*_THEORY_DENOM_TOKENS, *_DAY_QUALIFIERS))
    ]
    pref_num: list[str] = []
    if explicit.get("numerator_column") in fcols:
        pref_num.append(str(explicit["numerator_column"]))
    for c in (*ai_roles["numerator"], *spec_num_cols):
        if c not in pref_num:
            pref_num.append(c)
    num_col = _pick_best_col(
        fcols,
        preferred_exact=pref_num,
        token_groups=[_NUMERATOR_TOKENS],
        exclude={date_col, *(dim_cols or []), *(x for x in (start_ts_col, end_ts_col) if x)},
    )
    if not num_col:
        return None

    # Denominator columns: distinguish theory/capacity vs planned vs general total!
    # CRITICAL: when business spec / AI / explicit mapping names a capacity column
    # (even renamed like `max_by_team`!), resolve it accurately AND mark `denominator_is_capacity_ceiling=True`!
    spec_wants_theory = any(k in corpus_low for k in ("理论产能", "理论架", "理论", "满载", "theory", "teep", "capacity"))
    spec_den_cols = _mentioned_columns_near(
        corpus,
        fcols,
        ("除以", "分母", "理论", "满载", "产能", "总订单", "总量", "总数", "theory", "capacity", "total", "denominator"),
    )
    excl_den = {date_col, num_col, *(dim_cols or []), *(x for x in (start_ts_col, end_ts_col) if x)}

    def _is_intermediate_col(col: str) -> bool:
        cl = col.lower()
        return any(tok in cl for tok in _INTERMEDIATE_FACTOR_TOKENS)

    pref_den: list[str] = []
    if explicit.get("denominator_column") in fcols:
        pref_den.append(str(explicit["denominator_column"]))
    for c in (*ai_roles["denominator_capacity"], *ai_roles["denominator"]):
        if c not in pref_den and c not in excl_den:
            pref_den.append(c)

    theory_cols = [
        c for c in fcols
        if c.lower() not in {x.lower() for x in excl_den} and any(t in c.lower() for t in _THEORY_DENOM_TOKENS)
    ]
    denom_shift_col = next((c for c in theory_cols if any(q in c.lower() for q in _SHIFT_QUALIFIERS)), None)
    denom_day_col = next((c for c in theory_cols if any(q in c.lower() for q in _DAY_QUALIFIERS)), None)
    if not denom_shift_col and theory_cols:
        denom_shift_col = next((c for c in theory_cols if c != denom_day_col), theory_cols[0])

    # Non-intermediate spec-mentioned / AI-mapped denominator candidates (e.g. max_by_team, total_orders, theory_racks_shift)
    non_inter_spec_den = [
        c for c in (*pref_den, *spec_den_cols)
        if c not in excl_den and not _is_intermediate_col(c) and not any(q in c.lower() for q in _DAY_QUALIFIERS)
    ]
    # Prefer explicit/AI/spec shift-level capacity column over a residual full-day column when renamed!
    if non_inter_spec_den and (not denom_shift_col or denom_shift_col == denom_day_col or explicit.get("denominator_column") or ai_roles["denominator"]):
        denom_shift_col = non_inter_spec_den[0]

    if explicit.get("denominator_column") in fcols:
        primary_denom = str(explicit["denominator_column"])
    elif spec_wants_theory and (denom_shift_col or denom_day_col):
        primary_denom = denom_shift_col or denom_day_col
    else:
        non_inter_cols = [c for c in fcols if not _is_intermediate_col(c)]
        primary_denom = _pick_best_col(
            non_inter_cols,
            preferred_exact=[*non_inter_spec_den, *([denom_shift_col] if denom_shift_col else [])],
            token_groups=[_THEORY_DENOM_TOKENS, _GENERAL_DENOM_TOKENS],
            exclude=excl_den,
        ) or _pick_best_col(
            fcols,
            preferred_exact=[*pref_den, *spec_den_cols],
            token_groups=[_THEORY_DENOM_TOKENS, _GENERAL_DENOM_TOKENS],
            exclude=excl_den,
        )
    if not primary_denom:
        return None

    denom_is_capacity_ceiling = bool(
        _is_capacity_ceiling_col(primary_denom)
        or primary_denom in ai_roles["denominator_capacity"]
        or (spec_wants_theory and (primary_denom in non_inter_spec_den or primary_denom in theory_cols or explicit.get("denominator_is_capacity_ceiling")))
    )

    # Intermediate factor column (enables closed 2-factor decomposition: num/inter * inter/denom = num/denom!)
    pref_inter: list[str] = []
    if explicit.get("intermediate_column") in fcols:
        pref_inter.append(str(explicit["intermediate_column"]))
    for c in ai_roles["intermediate"]:
        if c not in pref_inter:
            pref_inter.append(c)
    intermediate_col = _pick_best_col(
        fcols,
        preferred_exact=pref_inter,
        token_groups=[_INTERMEDIATE_FACTOR_TOKENS],
        exclude={*excl_den, primary_denom, *(x for x in (denom_shift_col, denom_day_col) if x)},
    )

    # Optional deduction table (e.g. scrap_log, synth_scrap_events, returns)
    ded_info: dict[str, Any] | None = None
    ded_tuple = schema_profile.get("deduction_table")
    if ded_tuple:
        dtbl, dcols = ded_tuple
        dcols = [str(c) for c in dcols if _SAFE_IDENT_RE.fullmatch(str(c))]
        dcols_low = {c.lower(): c for c in dcols}
        # Find numeric deduction quantity column
        amt_col = _pick_best_col(
            dcols,
            token_groups=[("scrap_racks", "scrap_carriers", "scrap_parts", "scrap_qty", "scrap", "defect", "return_qty", "cancel_qty", "deduct", "loss", "qty", "count")],
            exclude={"id", "stat_date", "prod_date", "scrap_date", "reg_date", "date"},
        )
        # Distinguish occurrence/production date vs registration/entry date!
        occ_date_col = next(
            (c for c in dcols if any(k in c.lower() for k in ("prod_date", "occur", "stat_date", "biz_date", "event_date", "work_date"))),
            None,
        )
        reg_date_col = next(
            (c for c in dcols if any(k in c.lower() for k in ("scrap_date", "reg_date", "record_date", "entry_date", "log_date", "create_date"))),
            None,
        )
        if not occ_date_col:
            occ_date_col = next((c for c in dcols if "date" in c.lower()), None)
        # Shared join keys between fact & deduction table
        shared_joins = [c for c in dim_cols if c.lower() in dcols_low]
        join_pairs = [(c, dcols_low[c.lower()]) for c in shared_joins]
        if amt_col and occ_date_col and join_pairs:
            # Check if deduction table also has a conversion factor table (e.g. part_code -> conv_factor)
            ded_info = {
                "table": dtbl,
                "amount_col": amt_col,
                "occurrence_date_col": occ_date_col,
                "registration_date_col": reg_date_col,
                "join_pairs": join_pairs,  # list of [fact_col, ded_col]
            }

    # Guard: if an existing metric already uses a multi-table complex CTE formula referencing external
    # helper tables (e.g. conversion-factor tables, master capacity tables) outside `{fact_table, deduction_table}`,
    # do NOT synthesize a simplified 1-table replacement blueprint that would break its existing formula!
    existing_sql = str((existing_metric_tech or {}).get("sql_template") or (existing_metric_tech or {}).get("sql_expression") or "")
    if existing_metric_tech and existing_sql:
        known_tables = {ftbl.lower()}
        if ded_info and ded_info.get("table"):
            known_tables.add(str(ded_info["table"]).lower())
        referenced_tables = {
            m.group(1).lower()
            for m in re.finditer(r"\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)", existing_sql, re.IGNORECASE)
        }
        # Exclude CTE names defined inside `WITH cte AS (`
        cte_names = {
            m.group(1).lower()
            for m in re.finditer(r"(?:\bWITH|,)\s*([A-Za-z_][A-Za-z0-9_]*)\s+AS\s*\(", existing_sql, re.IGNORECASE)
        }
        extra_tables = referenced_tables - known_tables - cte_names
        if extra_tables:
            return None

    # Check if deduction is actually referenced in spec text or existing legacy SQL
    use_deduction = bool(
        ded_info
        and (
            any(k in corpus_low for k in ("报废", "扣减", "剔除", "不良", "退货", "scrap", "defect", "deduct"))
            or (ded_info["table"].lower() in existing_sql.lower())
        )
    )

    return {
        "source_id": source_id,
        "fact_table": ftbl,
        "date_column": date_col,
        "start_ts_column": start_ts_col,
        "end_ts_column": end_ts_col,
        "dimensions": dim_defs,
        "dim_columns": dim_cols,
        "object_join_cols": object_join_cols,
        "subgrain_col": subgrain_col,
        "numerator_col": num_col,
        "denominator_col": primary_denom,
        "denominator_shift_col": denom_shift_col,
        "denominator_day_col": denom_day_col,
        "denominator_is_capacity_ceiling": denom_is_capacity_ceiling,
        "intermediate_col": intermediate_col,
        "deduction": ded_info if use_deduction else None,
        "available_deduction": ded_info,
    }


def compile_executable_metric_from_rules(
    blueprint: Mapping[str, Any],
    rules: Mapping[str, Any],
) -> dict[str, Any]:
    """Compile a validated semantic blueprint + confirmed business rules into ANSI-portable SQL & reconcile_spec.

    Supports:
    - `cross_day_attribution`: `shift_start_date` | `shift_end_date` | `factory_calendar`
    - `deduction_date_rule`: `occurrence_date` | `registration_date`
    - `capacity_dedup_rule`: `pre_aggregate_by_grain` | `distinct_day_capacity` | `naive_row_sum`
    """
    ftbl = _safe_ident(str(blueprint["fact_table"]))
    date_col = _safe_ident(str(blueprint["date_column"]))
    start_ts = _safe_ident(str(blueprint["start_ts_column"])) if blueprint.get("start_ts_column") else None
    end_ts = _safe_ident(str(blueprint["end_ts_column"])) if blueprint.get("end_ts_column") else None
    dim_cols = [_safe_ident(str(c)) for c in (blueprint.get("dim_columns") or [])]
    obj_cols = [_safe_ident(str(c)) for c in (blueprint.get("object_join_cols") or dim_cols)]
    sub_col = _safe_ident(str(blueprint["subgrain_col"])) if blueprint.get("subgrain_col") else None
    num_col = _safe_ident(str(blueprint["numerator_col"]))
    denom_col = _safe_ident(str(blueprint["denominator_col"]))
    denom_shift_col = _safe_ident(str(blueprint["denominator_shift_col"])) if blueprint.get("denominator_shift_col") else None
    denom_day_col = _safe_ident(str(blueprint["denominator_day_col"])) if blueprint.get("denominator_day_col") else None

    cross_day = str(rules.get("cross_day_attribution") or "").strip()
    ded_rule = str(rules.get("deduction_date_rule") or "").strip()
    cap_rule = str(rules.get("capacity_dedup_rule") or "").strip()

    issues = []
    # A date and the complete dimension path identify an interval in the input.
    # Its records may have different dates on the clock. Group before assignment.
    identity = (date_col, *dim_cols)
    period = PeriodAssignment("business_date", date_col)
    if cross_day in ("shift_start_date", "shift_end_date"):
        start = cross_day == "shift_start_date"
        col = start_ts if start else end_ts
        if col:
            period = PeriodAssignment("interval_start" if start else "interval_end", col, identity)
        else:
            issues.append(blocking_issue("INTERVAL_BINDING_REQUIRED", "period_assignment",
                                         "start_ts_column" if start else "end_ts_column"))
    elif cross_day == "factory_calendar":
        issues.append(blocking_issue("CALENDAR_BINDING_REQUIRED", "period_assignment", "calendar"))
    elif cross_day not in ("", "business_date"):
        issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "period_assignment", "strategy"))
    eff_period_expr = period.grouped_expression()
    if ded_rule not in ("", "registration_date", "occurrence_date"):
        issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "deduction", "strategy"))
    if cap_rule not in ("", "pre_aggregate_by_grain", "distinct_day_capacity", "naive_row_sum"):
        issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "denominator", "strategy"))

    # 2. Pre-aggregated fact CTE driven by `capacity_dedup_rule`
    # Guarantees: splitting a shift into 2+ rows NEVER double-counts shift/day capacity!
    # Also respects additive count denominators (e.g. total_orders, planned_racks) vs repeated ceiling capacity columns!
    dim_select_f = ", ".join(f"f.{c}" for c in dim_cols)
    dim_group_f = ", ".join(f"f.{c}" for c in dim_cols)
    use_shift_or_primary = denom_shift_col or denom_col
    # Treat as full-day dedup if explicitly `distinct_day_capacity`, OR if no shift-level capacity column exists
    # and the only capacity column is a full-day ceiling repeated across subgrain rows!
    effective_day_dedup = (
        (cap_rule == "distinct_day_capacity" and (denom_day_col or denom_col))
        or (
            cap_rule != "naive_row_sum"
            and denom_day_col
            and use_shift_or_primary == denom_day_col
            and sub_col
            and sub_col in dim_cols
        )
    )
    if effective_day_dedup:
        # Deduplicate full-day denominator at (period, object_join_cols) level
        use_day_col = denom_day_col or denom_col
        obj_sel = ", ".join(f"f.{c}" for c in obj_cols)
        obj_grp = ", ".join(f"f.{c}" for c in obj_cols)
        if sub_col and sub_col in dim_cols:
            grain_cte = (
                f"fact_base AS (\n"
                f"    SELECT {eff_period_expr} AS {date_col}, {dim_select_f},\n"
                f"           SUM(f.{num_col}) AS num_raw,\n"
                f"           MAX(f.{use_day_col}) AS day_cap_raw\n"
                f"    FROM {ftbl} f\n"
                f"    GROUP BY f.{date_col}" + (f", {dim_group_f}" if dim_group_f else "") + "\n"
                f"),\n"
                f"day_cnt AS (\n"
                f"    SELECT {date_col}" + (f", {', '.join(obj_cols)}" if obj_cols else "") + ",\n"
                f"           COUNT(*) AS sub_cnt\n"
                f"    FROM fact_base\n"
                f"    GROUP BY {date_col}" + (f", {', '.join(obj_cols)}" if obj_cols else "") + "\n"
                f"),\n"
                f"fact_grain AS (\n"
                f"    SELECT fb.{date_col}, " + ", ".join(f"fb.{c}" for c in dim_cols) + ",\n"
                f"           fb.num_raw,\n"
                f"           fb.day_cap_raw * 1.0 / NULLIF(dc.sub_cnt, 0) AS denom_val\n"
                f"    FROM fact_base fb\n"
                f"    JOIN day_cnt dc ON dc.{date_col} = fb.{date_col}"
                + ("".join(f" AND dc.{c} = fb.{c}" for c in obj_cols))
                + "\n)"
            )
        else:
            grain_cte = (
                f"fact_grain AS (\n"
                f"    SELECT {eff_period_expr} AS {date_col}" + (f", {obj_sel}" if obj_sel else "") + ",\n"
                f"           SUM(f.{num_col}) AS num_raw,\n"
                f"           MAX(f.{use_day_col}) AS denom_val\n"
                f"    FROM {ftbl} f\n"
                f"    GROUP BY f.{date_col}" + (f", {obj_grp}" if obj_grp else "") + "\n"
                f")"
            )
    elif cap_rule == "naive_row_sum" and (denom_day_col or denom_col):
        use_naive = denom_day_col or denom_col
        grain_cte = (
            f"fact_grain AS (\n"
            f"    SELECT {eff_period_expr} AS {date_col}" + (f", {dim_select_f}" if dim_select_f else "") + ",\n"
            f"           SUM(f.{num_col}) AS num_raw,\n"
            f"           SUM(f.{use_naive}) AS denom_val\n"
            f"    FROM {ftbl} f\n"
            f"    GROUP BY f.{date_col}" + (f", {dim_group_f}" if dim_group_f else "") + "\n"
            f")"
        )
    else:
        # Recommended default (`pre_aggregate_by_grain`):
        # - Repeated capacity ceiling columns use MAX() per grain (prevents split-row fanout!).
        # - Additive count/volume denominators (e.g. total_orders, planned_racks) use SUM() per grain!
        denom_is_ceiling = bool(blueprint.get("denominator_is_capacity_ceiling")) or _is_capacity_ceiling_col(use_shift_or_primary)
        denom_agg = "MAX" if denom_is_ceiling else "SUM"
        grain_cte = (
            f"fact_grain AS (\n"
            f"    SELECT {eff_period_expr} AS {date_col}" + (f", {dim_select_f}" if dim_select_f else "") + ",\n"
            f"           SUM(f.{num_col}) AS num_raw,\n"
            f"           {denom_agg}(f.{use_shift_or_primary}) AS denom_val\n"
            f"    FROM {ftbl} f\n"
            f"    GROUP BY f.{date_col}" + (f", {dim_group_f}" if dim_group_f else "") + "\n"
            f")"
        )

    # 3. Period-scoped deduction CTE driven by `deduction_date_rule`
    ded_cfg = blueprint.get("deduction") or (blueprint.get("available_deduction") if ded_rule else None)
    if isinstance(ded_cfg, Mapping) and ded_cfg.get("table"):
        dtbl = _safe_ident(str(ded_cfg["table"]))
        amt_col = _safe_ident(str(ded_cfg["amount_col"]))
        d_date_key = "registration_date_col" if ded_rule == "registration_date" else "occurrence_date_col"
        if not ded_cfg.get(d_date_key):
            issues.append(blocking_issue("DEDUCTION_DATE_REQUIRED", "deduction", d_date_key))
        d_date_col = _safe_ident(str(ded_cfg.get(d_date_key) or ded_cfg.get("occurrence_date_col") or date_col))
        jpairs = [(_safe_ident(str(fc)), _safe_ident(str(dc))) for fc, dc in (ded_cfg.get("join_pairs") or [])]
        d_sel = ", ".join(f"d.{dc} AS {fc}" for fc, dc in jpairs)
        d_grp = ", ".join(f"d.{dc}" for _, dc in jpairs)
        j_on = " AND ".join(f"ded.{fc} = fg.{fc}" for fc, _ in jpairs)
        # If deduction joins at coarser grain than fact_grain (e.g. object-day while fact_grain has shift_code),
        # split deduction evenly across fact_grain rows in that (period, join_cols) so SUM(s.good_val) NEVER double-subtracts!
        join_f_cols = [fc for fc, _ in jpairs]
        extra_fg_cols = [c for c in dim_cols if c not in join_f_cols]
        if extra_fg_cols:
            fg_cnt_cte = (
                f"fg_cnt AS (\n"
                f"    SELECT {date_col}" + (f", {', '.join(join_f_cols)}" if join_f_cols else "") + ",\n"
                f"           COUNT(*) AS grain_rows\n"
                f"    FROM fact_grain\n"
                f"    GROUP BY {date_col}" + (f", {', '.join(join_f_cols)}" if join_f_cols else "") + "\n"
                f"),\n"
            )
            ded_cte = (
                f"ded_agg AS (\n"
                f"    SELECT d.{d_date_col} AS {date_col}" + (f", {d_sel}" if d_sel else "") + ",\n"
                f"           SUM(d.{amt_col}) AS ded_amt\n"
                f"    FROM {dtbl} d\n"
                f"    WHERE d.{d_date_col} IS NOT NULL\n"
                f"    GROUP BY d.{d_date_col}" + (f", {d_grp}" if d_grp else "") + "\n"
                f"),\n"
            )
            fg_join_cnt = f"    JOIN fg_cnt fc ON fc.{date_col} = fg.{date_col}" + "".join(
                f" AND fc.{c} = fg.{c}" for c in join_f_cols
            )
            ded_term = "COALESCE(ded.ded_amt, 0.0) * 1.0 / NULLIF(fc.grain_rows, 0)"
        else:
            fg_cnt_cte = ""
            ded_cte = (
                f"ded_agg AS (\n"
                f"    SELECT d.{d_date_col} AS {date_col}" + (f", {d_sel}" if d_sel else "") + ",\n"
                f"           SUM(d.{amt_col}) AS ded_amt\n"
                f"    FROM {dtbl} d\n"
                f"    WHERE d.{d_date_col} IS NOT NULL\n"
                f"    GROUP BY d.{d_date_col}" + (f", {d_grp}" if d_grp else "") + "\n"
                f"),\n"
            )
            fg_join_cnt = ""
            ded_term = "COALESCE(ded.ded_amt, 0.0)"

        s_cte = (
            f"s AS (\n"
            f"    SELECT fg.{date_col}" + ("".join(f", fg.{c}" for c in dim_cols)) + ",\n"
            f"           fg.num_raw - ({ded_term}) AS good_val,\n"
            f"           fg.denom_val\n"
            f"    FROM fact_grain fg\n"
            + (f"{fg_join_cnt}\n" if fg_join_cnt else "")
            + f"    LEFT JOIN ded_agg ded ON ded.{date_col} = fg.{date_col}"
            + (f" AND {j_on}" if j_on else "")
            + "\n)"
        )
        full_sql = (
            f"WITH {grain_cte},\n"
            f"{fg_cnt_cte}"
            f"{ded_cte}"
            f"{s_cte}\n"
            f"SELECT\n"
            f"    {{{{select_dims}}}}\n"
            f"    ROUND(SUM(s.good_val) * 100.0 / NULLIF(SUM(s.denom_val), 0), 2) AS value\n"
            f"FROM s\n"
            f"WHERE 1=1 {{{{and_where}}}}\n"
            f"{{{{group_by}}}}\n"
            f"{{{{order_by}}}}"
        )
    else:
        s_cte = (
            f"s AS (\n"
            f"    SELECT fg.{date_col}" + ("".join(f", fg.{c}" for c in dim_cols)) + ",\n"
            f"           fg.num_raw AS good_val,\n"
            f"           fg.denom_val\n"
            f"    FROM fact_grain fg\n"
            f")"
        )
        full_sql = (
            f"WITH {grain_cte},\n"
            f"{s_cte}\n"
            f"SELECT\n"
            f"    {{{{select_dims}}}}\n"
            f"    ROUND(SUM(s.good_val) * 100.0 / NULLIF(SUM(s.denom_val), 0), 2) AS value\n"
            f"FROM s\n"
            f"WHERE 1=1 {{{{and_where}}}}\n"
            f"{{{{group_by}}}}\n"
            f"{{{{order_by}}}}"
        )

    # Matching independent reconcile_spec (consistent with compiled numerator, denominator & deduction!)
    if effective_day_dedup:
        rec_denom_col = denom_day_col or denom_col
        rec_denom_sql = f"MAX(f.{rec_denom_col})"
    elif cap_rule == "naive_row_sum" and (denom_day_col or denom_col):
        rec_denom_col = denom_day_col or denom_col
        rec_denom_sql = f"SUM(f.{rec_denom_col})"
    elif denom_shift_col:
        rec_denom_col = denom_shift_col
        rec_denom_sql = f"SUM(f.{denom_shift_col})"
    elif _is_capacity_ceiling_col(use_shift_or_primary):
        rec_denom_col = use_shift_or_primary
        rec_denom_sql = f"MAX(f.{use_shift_or_primary})"
    else:
        rec_denom_col = use_shift_or_primary
        rec_denom_sql = f"SUM(f.{use_shift_or_primary})"

    reconcile_spec: dict[str, Any] = {
        "fact_table": ftbl,
        "period_column": date_col,
        "period_assignment": period.to_dict(),
        "scope_columns": {c: c for c in dim_cols},
        "grain_columns": [*dim_cols, date_col],
        "numerator_sql": f"SUM(f.{num_col})",
        "denominator_sql": rec_denom_sql,
        "scale": "percent",
        "physical_bounds": [0.0, 100.0],
    }
    if sub_col:
        reconcile_spec["sub_grain_column"] = sub_col
    if effective_day_dedup:
        reconcile_spec["allow_split_rows_in_grain"] = True
        reconcile_spec["denominator_dedup_column"] = rec_denom_col
        reconcile_spec["denominator_dedup_grain"] = [*obj_cols, date_col]
        reconcile_spec["fact_required_positive_columns"] = [rec_denom_col]
    elif cap_rule != "naive_row_sum" and (bool(blueprint.get("denominator_is_capacity_ceiling")) or _is_capacity_ceiling_col(use_shift_or_primary)):
        reconcile_spec["allow_split_rows_in_grain"] = True
        reconcile_spec["denominator_dedup_column"] = use_shift_or_primary
        reconcile_spec["denominator_dedup_grain"] = [*dim_cols, date_col]
        reconcile_spec["fact_required_positive_columns"] = [use_shift_or_primary]
    elif cap_rule != "naive_row_sum" and start_ts and end_ts:
        reconcile_spec["allow_split_rows_in_grain"] = True

    if reconcile_spec.get("allow_split_rows_in_grain"):
        if start_ts and end_ts:
            reconcile_spec["split_row_key_columns"] = [*dim_cols, date_col, start_ts, end_ts]
        elif start_ts:
            reconcile_spec["split_row_key_columns"] = [*dim_cols, date_col, start_ts]

    if isinstance(ded_cfg, Mapping) and ded_cfg.get("table"):
        dtbl_r = _safe_ident(str(ded_cfg["table"]))
        amt_r = _safe_ident(str(ded_cfg["amount_col"]))
        d_date_r = d_date_col
        jpairs_r = [(_safe_ident(str(fc)), _safe_ident(str(dc))) for fc, dc in (ded_cfg.get("join_pairs") or [])]
        reconcile_spec["deduction_table"] = dtbl_r
        reconcile_spec["deduction_period_column"] = d_date_r
        reconcile_spec["deduction_scope_columns"] = {fc: dc for fc, dc in jpairs_r}
        reconcile_spec["deduction_amount_sql"] = f"SUM(b.{amt_r})"

    elif ded_rule:
        issues.append(blocking_issue("DEDUCTION_BINDING_REQUIRED", "deduction", "deduction_table"))

    # Preserve the v1 string-list contract, but do not return executable fallback
    # SQL for a rule we cannot honor. All publication paths consume these issues.
    unmapped_rules = [f"{i['code']} ({', '.join(i['missing_bindings'])})" for i in issues]
    return {
        "issues": issues,
        "calc_mode": "sql_template",
        "sql_template": "" if issues else full_sql,
        "sql_expression": "",
        "table_name": ftbl,
        "date_column": date_col,
        "dimensions": list(blueprint.get("dimensions") or []),
        "reconcile_spec": reconcile_spec,
        "unmapped_rules": unmapped_rules,
    }


def apply_business_rules_to_candidate(
    cand: ModelingCandidate,
) -> list[str]:
    """Recompile a metric or event_binding candidate's executable technical definition from active business rules!

    Returns list of unmapped rules (if any).
    - For `metric`: recompiles executable SQL & `reconcile_spec` from `semantic_blueprint` + active rules;
      restores original legacy SQL when all rules are withdrawn.
    - For `event_binding`: compiles confirmed `event_window_lag_periods` (preserving explicit `0`!),
      `require_onsite_confirmation`, `rule_source`, `rule_version`, `scope_columns`, `parent_scope_columns`,
      `record_id_column`, `timezone`, `stored_timezone`, `business_day_cutoff_hour`, and `cross_day_attribution`
      directly into `payload["technical"]` so publish & runtime always consume the exact confirmed rule!
    """
    if cand.kind == "event_binding":
        payload = copy.deepcopy(dict(cand.payload or {}))
        tech = dict(payload.get("technical") or {})
        if "_original_technical" not in tech:
            tech["_original_technical"] = {
                k: copy.deepcopy(tech.get(k))
                for k in (
                    "event_window_lag_periods",
                    "require_onsite_confirmation",
                    "rule_source",
                    "rule_version",
                    "scope_columns",
                    "parent_scope_columns",
                    "record_id_column",
                    "timezone",
                    "stored_timezone",
                    "business_day_cutoff_hour",
                    "cross_day_attribution",
                )
            }
        has_window_rule = payload.get("event_window_lag_periods") is not None
        if has_window_rule:
            lag_val = max(0, min(int(payload["event_window_lag_periods"]), 12))
            tech["event_window_lag_periods"] = lag_val
            tech["require_onsite_confirmation"] = (
                bool(payload.get("require_onsite_confirmation"))
                if payload.get("require_onsite_confirmation") is not None
                else True
            )
            if payload.get("rule_source"):
                tech["rule_source"] = str(payload["rule_source"])
            if payload.get("rule_version"):
                tech["rule_version"] = str(payload["rule_version"])
        elif tech.get("event_window_lag_periods") is None:
            orig = tech.get("_original_technical")
            if isinstance(orig, Mapping):
                tech["event_window_lag_periods"] = orig.get("event_window_lag_periods")
                tech["require_onsite_confirmation"] = (
                    orig.get("require_onsite_confirmation")
                    if orig.get("require_onsite_confirmation") is not None
                    else True
                )
                tech["rule_source"] = orig.get("rule_source") or ""
                tech["rule_version"] = orig.get("rule_version") or ""
        else:
            # Explicit value set directly inside technical (e.g. via rule_patch.technical)
            tech["event_window_lag_periods"] = max(0, min(int(tech["event_window_lag_periods"]), 12))

        for k in (
            "scope_columns",
            "parent_scope_columns",
            "record_id_column",
            "timezone",
            "stored_timezone",
            "timestamp_kind",
            "calendar_ref",
            "shift_mode",
            "non_working_days",
            "non_working_dates",
            "business_day_cutoff_hour",
            "cross_day_attribution",
            "rule_source",
            "rule_version",
            "table_name",
            "entity_column",
            "timestamp_column",
            "event_type_column",
        ):
            if payload.get(k) is not None and payload.get(k) != "" and payload.get(k) != {}:
                tech[k] = copy.deepcopy(payload[k])
            elif k == "business_day_cutoff_hour" and payload.get(k) == 0:
                tech[k] = 0

        # Refresh business-readable summary so confirmation/publish preview reflects active keys & time window!
        tbl_lbl = str(tech.get("table_name") or "")
        e_col = str(tech.get("entity_column") or "")
        ts_col = str(tech.get("timestamp_column") or "")
        k_col = str(tech.get("event_type_column") or "")
        p_cols = list((tech.get("parent_scope_columns") or {}).values())
        key_desc = " + ".join([*p_cols, e_col, ts_col]) if (e_col and ts_col) else (e_col or tbl_lbl)
        eff_lag = tech.get("event_window_lag_periods")
        if eff_lag is None:
            win_desc = "时间窗尚未确认（运行时将按保守当期策略并提示复核）"
        elif int(eff_lag) == 0:
            win_desc = "严格当期（滞后 0 期，仅查异常目标业务期）"
        else:
            win_desc = f"当期及前 {int(eff_lag)} 期（严格限定 [{int(eff_lag)} 期滞后] 边界）"
        if tbl_lbl:
            payload["business_summary"] = (
                f"从「{tbl_lbl}」关联异常事件流（对象键 {key_desc}，事件类型列 {k_col}；时间窗：{win_desc}；仅作线索，需现场核实）"
            )
        payload["technical"] = tech
        cand.payload = payload
        return []

    if cand.kind != "metric":
        return []
    payload = copy.deepcopy(dict(cand.payload or {}))
    tech = dict(payload.get("technical") or {})
    blueprint = tech.get("semantic_blueprint")
    active_rules = {
        k: payload[k]
        for k in ("cross_day_attribution", "deduction_date_rule", "capacity_dedup_rule")
        if payload.get(k)
    }
    if not isinstance(blueprint, Mapping) or not blueprint.get("fact_table"):
        if active_rules:
            payload["unmapped_rules"] = ["SEMANTIC_BLUEPRINT_REQUIRED"]
            payload["binding_issues"] = [blocking_issue("SEMANTIC_BLUEPRINT_REQUIRED", "metric", "semantic_blueprint")]
            cand.payload = payload
            return payload["unmapped_rules"]
        return []
    if not active_rules:
        # Restore original pre-rule SQL if saved (clean undo when all rules withdrawn!)
        orig = tech.get("_original_technical")
        if isinstance(orig, Mapping):
            for k in ("calc_mode", "sql_template", "sql_expression", "table_name", "date_column", "reconcile_spec"):
                if k in orig:
                    tech[k] = copy.deepcopy(orig[k])
            payload["technical"] = tech
            payload.pop("unmapped_rules", None)
            payload.pop("binding_issues", None)
            cand.payload = payload
        return []

    # Save pristine original technical definition once before first rule rewrite
    if "_original_technical" not in tech:
        tech["_original_technical"] = {
            k: copy.deepcopy(tech.get(k))
            for k in ("calc_mode", "sql_template", "sql_expression", "table_name", "date_column", "reconcile_spec")
        }

    compiled = compile_executable_metric_from_rules(blueprint, active_rules)
    tech["calc_mode"] = compiled["calc_mode"]
    tech["sql_template"] = compiled["sql_template"]
    tech["sql_expression"] = compiled["sql_expression"]
    tech["table_name"] = compiled["table_name"]
    tech["date_column"] = compiled["date_column"]
    if compiled.get("dimensions"):
        tech["dimensions"] = compiled["dimensions"]
    tech["reconcile_spec"] = compiled["reconcile_spec"]
    payload["technical"] = tech
    if compiled["unmapped_rules"]:
        payload["unmapped_rules"] = list(compiled["unmapped_rules"])
        payload["binding_issues"] = compiled["issues"]
    else:
        payload.pop("binding_issues", None)
        payload.pop("unmapped_rules", None)
    cand.payload = payload
    return list(compiled["unmapped_rules"])
