"""自主异动归因的确定性辅助诊断模块（作用域过滤提取、日度周期性基线校验、零查库数据质量探针）。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
import math
import re
from statistics import median
from typing import Any

import sqlglot
from sqlglot import exp

MAD_SCALE_FLOAT = 1.4826
WEEKDAY_ZH: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_SIMPLE_EQ_RE = re.compile(
    r"(?:^|\bWHERE\b|\bAND\b)\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'([^']{1,120})'",
    re.IGNORECASE,
)
_SIMPLE_IN_RE = re.compile(
    r"(?:^|\bWHERE\b|\bAND\b)\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)\s+IN\s*\(([^)]{1,400})\)",
    re.IGNORECASE,
)
_JOIN_EQ_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)


def parse_iso_date(period_str: Any) -> date | None:
    m = _ISO_DATE_RE.match(str(period_str or "").strip())
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def period_weekday_label(period_str: Any) -> str:
    d = parse_iso_date(period_str)
    return WEEKDAY_ZH[d.weekday()] if d is not None else ""


def format_period_with_weekday(period_str: Any) -> str:
    raw = str(period_str or "").strip()
    wd = period_weekday_label(raw)
    return f"{raw}（{wd}）" if wd else raw


def _metric_dim_maps(metric: Any) -> tuple[dict[str, Mapping[str, Any]], dict[str, str]]:
    """返回 `(token_to_dim, equivalent_col_to_dim_key)`，支持跨 JOIN 等值列别名对齐。"""
    dims = [d for d in (getattr(metric, "dimensions", None) or []) if isinstance(d, Mapping)]
    token_to_dim: dict[str, Mapping[str, Any]] = {}
    col_to_dim_key: dict[str, str] = {}
    for d in dims:
        d_key = str(d.get("key") or "").strip()
        raw_col = str(d.get("column") or "").strip()
        bare_col = raw_col.rsplit(".", 1)[-1].strip()
        for tok in (d_key, d.get("label"), raw_col, bare_col, d.get("entity_key")):
            s = str(tok or "").strip().lower()
            if s and s not in token_to_dim:
                token_to_dim[s] = d
        for c in (raw_col.lower(), bare_col.lower()):
            if c and d_key:
                col_to_dim_key.setdefault(c, d_key)

    # 从指标 SQL 模板中的 JOIN ON a.col1 = b.col2 建立等价列映射（如 p.line_code = k.object_id）
    tpl = str(getattr(metric, "sql_template", None) or "")
    for a_tbl, a_col, b_tbl, b_col in _JOIN_EQ_RE.findall(tpl):
        pairs = [
            (f"{a_tbl}.{a_col}".lower(), a_col.lower()),
            (f"{b_tbl}.{b_col}".lower(), b_col.lower()),
        ]
        matched_key = next(
            (col_to_dim_key[c] for pair in pairs for c in pair if c in col_to_dim_key),
            None,
        )
        if matched_key:
            matched_dim = token_to_dim.get(matched_key.lower())
            if matched_dim is not None:
                for pair in pairs:
                    for c in pair:
                        col_to_dim_key.setdefault(c, matched_key)
                        token_to_dim.setdefault(c, matched_dim)
    return token_to_dim, col_to_dim_key


def find_unmapped_explicit_filters(metric: Any, explicit_filters: Mapping[str, Any] | None) -> list[str]:
    """Return the caller's exact keys that cannot be applied to a metric dimension."""
    if not explicit_filters:
        return []
    tokens, _ = _metric_dim_maps(metric)
    return sorted({
        key for key in explicit_filters
        if not str(tokens.get(key.strip().lower(), {}).get("key") or "").strip()
    })


def _builtin_filter_pairs(metric: Any) -> set[tuple[str, str]]:
    """收集指标自身 filter_sql / sql_template 中已写死的等值过滤，避免重复提取为动态作用域条件。"""
    raw = f"{getattr(metric, 'filter_sql', '') or ''}\n{getattr(metric, 'sql_template', '') or ''}"
    pairs: set[tuple[str, str]] = set()
    for col, val in _SIMPLE_EQ_RE.findall(raw):
        pairs.add((col.strip().lower(), val.strip()))
    return pairs


def _extract_where_eq_filters_from_sql(sql: str, *, dialect: str | None = None) -> list[tuple[str, list[str]]]:
    """从只读 SELECT SQL 的 WHERE 子句提取顶层简单等值（`=` / `IN`）过滤 `(bare_or_qual_col, [values])`。"""
    text = str(sql or "").strip()
    if not text:
        return []
    found: list[tuple[str, list[str]]] = []
    read_d = "postgres" if dialect in ("postgres", "postgresql") else (dialect or "sqlite")
    parsed_ok = False
    try:
        tree = sqlglot.parse_one(text, read=read_d)
        parsed_ok = True
        for where_node in tree.find_all(exp.Where):
            # 仅收集 AND 链上的直接约束，跳过 OR 分支以免误缩小范围
            stack: list[exp.Expression] = [where_node.this]
            while stack:
                node = stack.pop()
                if isinstance(node, exp.Paren) and node.this is not None:
                    stack.append(node.this)
                elif isinstance(node, exp.And):
                    if node.this is not None:
                        stack.append(node.this)
                    if node.expression is not None:
                        stack.append(node.expression)
                elif isinstance(node, exp.EQ):
                    left, right = node.this, node.expression
                    col_node, lit_node = (
                        (left, right)
                        if isinstance(left, exp.Column) and isinstance(right, exp.Literal)
                        else ((right, left) if isinstance(right, exp.Column) and isinstance(left, exp.Literal) else (None, None))
                    )
                    if col_node is not None and lit_node is not None:
                        col_name = col_node.name
                        qual_name = f"{col_node.table}.{col_name}" if col_node.table else col_name
                        val_str = str(lit_node.this).strip()
                        if col_name and val_str:
                            found.append((qual_name, [val_str]))
                elif isinstance(node, exp.In) and isinstance(node.this, exp.Column):
                    col_node = node.this
                    vals = [
                        str(e.this).strip()
                        for e in (node.expressions or [])
                        if isinstance(e, exp.Literal) and str(e.this).strip()
                    ]
                    if vals and len(vals) <= 20:
                        col_name = col_node.name
                        qual_name = f"{col_node.table}.{col_name}" if col_node.table else col_name
                        found.append((qual_name, vals))
    except Exception:  # noqa: BLE001
        parsed_ok = False

    if not parsed_ok:
        for col, val in _SIMPLE_EQ_RE.findall(text):
            if col and val.strip():
                found.append((col.strip(), [val.strip()]))
        for col, body in _SIMPLE_IN_RE.findall(text):
            lits = [m.strip() for m in re.findall(r"'([^']{1,120})'", body) if m.strip()]
            if col and lits and len(lits) <= 20:
                found.append((col.strip(), lits))
    return found


def format_scope_label(metric: Any, filters: Mapping[str, Any] | None) -> str:
    if not filters:
        return ""
    token_to_dim, _ = _metric_dim_maps(metric)
    parts: list[str] = []
    for k, v in filters.items():
        if v is None or v == "" or v == []:
            continue
        dim = token_to_dim.get(str(k).strip().lower())
        label = str((dim or {}).get("label") or k).strip()
        if isinstance(v, (list, tuple, set)):
            vals = [str(x).strip() for x in v if str(x or "").strip()]
            if not vals:
                continue
            shown = "、".join(vals[:4]) + (f" 等 {len(vals)} 项" if len(vals) > 4 else "")
        else:
            shown = str(v).strip()
        if shown:
            parts.append(f"{label} = {shown}")
    return "；".join(parts)


def extract_scope_filters_for_metric(
    *,
    metric: Any,
    source_name: str = "",
    grounding: Mapping[str, Any] | None = None,
    sql_list: Sequence[str] = (),
    explicit_filters: Mapping[str, Any] | None = None,
    use_turn_scope: bool = True,
    dialect: str | None = None,
    strict_explicit_filters: bool = False,
) -> tuple[dict[str, Any], str]:
    """提取并校验可安全传给 `compile_metric_sql(..., filters=...)` 的实体/维度作用域过滤器。

    返回 `(filters_dict, human_scope_label)`。所有键均经过 `metric.dimensions` 白名单校验。
    """
    if strict_explicit_filters and (unknown := find_unmapped_explicit_filters(metric, explicit_filters)):
        raise ValueError(f"unmapped_filter_dropped 未映射的显式筛选键 {unknown!r}")
    token_to_dim, col_to_dim_key = _metric_dim_maps(metric)
    if not token_to_dim:
        return {}, ""

    date_bare = str(getattr(metric, "date_column", "") or "").rsplit(".", 1)[-1].strip().lower()
    builtin_pairs = _builtin_filter_pairs(metric)
    resolved: dict[str, Any] = {}

    # 1. 显式指定的 filters 最优先
    if explicit_filters:
        for raw_k, raw_v in explicit_filters.items():
            if raw_v is None or raw_v == "" or raw_v == []:
                continue
            dim = token_to_dim.get(str(raw_k or "").strip().lower())
            if dim is None:
                continue
            d_key = str(dim.get("key") or "").strip()
            if d_key:
                resolved[d_key] = raw_v
        return resolved, format_scope_label(metric, resolved)

    if not use_turn_scope:
        return {}, ""

    # 2. 轮次 grounding 中命中的标准实体成员（若对应到目标指标的维度）
    g_entities = (grounding or {}).get("entities") if isinstance(grounding, Mapping) else None
    if isinstance(g_entities, list):
        for ent in g_entities:
            if not isinstance(ent, Mapping):
                continue
            member = ent.get("matched_member") if isinstance(ent.get("matched_member"), Mapping) else None
            if not member:
                continue
            ent_key = str(ent.get("entity_key") or ent.get("key") or "").strip().lower()
            dim = token_to_dim.get(ent_key) if ent_key else None
            if dim is None:
                for b in (ent.get("bound_columns") or ent.get("bindings") or []):
                    if not isinstance(b, Mapping):
                        continue
                    b_col = str(b.get("column_name") or "").strip().lower()
                    if b_col in token_to_dim:
                        dim = token_to_dim[b_col]
                        break
            if dim is None:
                continue
            d_key = str(dim.get("key") or "").strip()
            if not d_key or d_key in resolved:
                continue
            target_codes = member.get("target_codes") if isinstance(member.get("target_codes"), Mapping) else {}
            picked_val: Any = None
            if source_name and source_name in target_codes:
                tc = target_codes[source_name]
                if isinstance(tc, list) and tc:
                    picked_val = tc[0] if len(tc) == 1 else tc
                elif tc:
                    picked_val = tc
            if picked_val is None:
                picked_val = str(member.get("canonical_value") or "").strip() or None
            if picked_val:
                resolved[d_key] = picked_val

    # 3. 从本轮真实执行过的 SQL 快照 WHERE 子句提取白名单维度等值过滤
    for sql in sql_list:
        for raw_col, vals in _extract_where_eq_filters_from_sql(sql, dialect=dialect):
            c_low = raw_col.strip().lower()
            bare_low = c_low.rsplit(".", 1)[-1]
            if not bare_low or bare_low == date_bare:
                continue
            d_key = col_to_dim_key.get(c_low) or col_to_dim_key.get(bare_low)
            if not d_key or d_key in resolved:
                continue
            clean_vals = [
                v for v in vals
                if (bare_low, v) not in builtin_pairs and (c_low, v) not in builtin_pairs
            ]
            if not clean_vals:
                continue
            resolved[d_key] = clean_vals[0] if len(clean_vals) == 1 else clean_vals

    return resolved, format_scope_label(metric, resolved)


def evaluate_daily_seasonality(
    period_vals: Sequence[tuple[str, float]],
    target_idx: int,
    *,
    k_warn: float = 2.0,
    k_alert: float = 3.0,
) -> dict[str, Any]:
    """对日度序列进行同星期季节性诊断：检测工作日/周末落差并计算同星期稳健水平基线。"""
    if not period_vals or target_idx < 0 or target_idx >= len(period_vals):
        return {"applicable": False}

    target_str, target_val = period_vals[target_idx]
    target_date = parse_iso_date(target_str)
    if target_date is None:
        return {"applicable": False}

    target_wd = target_date.weekday()
    target_wd_label = WEEKDAY_ZH[target_wd]
    by_date: dict[date, tuple[int, str, float]] = {}
    for idx, (p_str, val) in enumerate(period_vals[: target_idx + 1]):
        d = parse_iso_date(p_str)
        if d is not None and math.isfinite(val):
            by_date[d] = (idx, p_str, val)

    # 前一日环比参考
    prev_day_info: dict[str, Any] = {}
    if target_idx >= 1:
        p_prev, v_prev = period_vals[target_idx - 1]
        dod_pct = ((target_val - v_prev) / abs(v_prev)) if abs(v_prev) > 1e-12 else None
        prev_day_info = {
            "prev_day_period": p_prev,
            "prev_day_weekday": period_weekday_label(p_prev),
            "prev_day_value": round(v_prev, 6),
            "dod_pct_change": round(dod_pct, 6) if dod_pct is not None else None,
        }

    # 上周同星期（lag = 7）定位
    wow_date = target_date - timedelta(days=7)
    wow_hit = by_date.get(wow_date)
    wow_info: dict[str, Any] = {}
    if wow_hit is not None:
        w_idx, w_str, w_val = wow_hit
        wow_pct = ((target_val - w_val) / abs(w_val)) if abs(w_val) > 1e-12 else None
        wow_info = {
            "wow_base_idx": w_idx,
            "wow_base_period": w_str,
            "wow_base_weekday": period_weekday_label(w_str),
            "wow_base_value": round(w_val, 6),
            "wow_pct_change": round(wow_pct, 6) if wow_pct is not None else None,
        }

    # 最近 56 天内工作日 vs 周末水平对比，识别强周末效应
    cutoff_56 = target_date - timedelta(days=56)
    workday_vals: list[float] = []
    weekend_vals: list[float] = []
    same_wd_hist: list[tuple[date, float]] = []
    for d, (_idx, _p, v) in sorted(by_date.items()):
        if d >= target_date:
            continue
        if d >= cutoff_56:
            if d.weekday() < 5:
                workday_vals.append(v)
            else:
                weekend_vals.append(v)
        if d.weekday() == target_wd:
            same_wd_hist.append((d, v))

    # 同星期取最近最多 12 周（约 1 个季度）
    recent_same_wd = [v for _, v in same_wd_hist[-12:]]
    has_strong_seasonality = False
    workday_med: float | None = None
    weekend_med: float | None = None
    if len(workday_vals) >= 5 and len(weekend_vals) >= 4:
        workday_med = float(median(workday_vals))
        weekend_med = float(median(weekend_vals))
        denom = max(abs(workday_med), abs(weekend_med), 1e-9)
        if abs(workday_med - weekend_med) / denom >= 0.15:
            has_strong_seasonality = True

    same_wd_stats: dict[str, Any] = {
        "applicable": True,
        "target_weekday": target_wd_label,
        "has_strong_seasonality": has_strong_seasonality,
        "workday_median": round(workday_med, 4) if workday_med is not None else None,
        "weekend_median": round(weekend_med, 4) if weekend_med is not None else None,
        "same_weekday_n": len(recent_same_wd),
        "use_same_weekday_gate": False,
        **prev_day_info,
        **wow_info,
    }

    if len(recent_same_wd) >= 6:
        sw_med = float(median(recent_same_wd))
        sw_mad = float(median([abs(x - sw_med) for x in recent_same_wd]))
        sw_sigma = MAD_SCALE_FLOAT * sw_mad
        if sw_sigma > 1e-12:
            sw_z = (target_val - sw_med) / sw_sigma
        else:
            sw_z = 0.0 if abs(target_val - sw_med) <= 1e-12 else (10.0 if target_val > sw_med else -10.0)
        sw_lo = sw_med - k_warn * sw_sigma
        sw_hi = sw_med + k_warn * sw_sigma
        if abs(sw_z) < k_warn:
            sw_verdict = "within_band"
        elif abs(sw_z) < k_alert:
            sw_verdict = "outside_band"
        else:
            sw_verdict = "far_outside_band"
        # 在含本期在内的同星期样本中按从小到大排第几位
        less_cnt = sum(1 for v in recent_same_wd if v < target_val)
        same_wd_stats.update(
            {
                "same_weekday_median": round(sw_med, 4),
                "same_weekday_band_lo": round(sw_lo, 4),
                "same_weekday_band_hi": round(sw_hi, 4),
                "same_weekday_z": round(sw_z, 4),
                "same_weekday_verdict": sw_verdict,
                "same_weekday_rank_asc": less_cnt + 1,
                "same_weekday_total_n": len(recent_same_wd) + 1,
                "use_same_weekday_gate": bool(has_strong_seasonality),
            }
        )

    return same_wd_stats


def inspect_series_data_quality(
    period_vals: Sequence[tuple[str, float]],
    *,
    metric_name: str,
    metric_key: str,
    unit: str = "",
    sql_expression: str = "",
    sql_template: str = "",
) -> list[dict[str, Any]]:
    """零额外 SQL 扫描时间序列数据质量与口径异常，防止脏口径静默污染归因结论。"""
    if not period_vals:
        return []
    warnings: list[dict[str, Any]] = []
    vals = [v for _, v in period_vals if math.isfinite(v)]
    if not vals:
        return []

    m_low = f"{metric_key} {metric_name}".lower()
    is_pct_like = (
        "%" in str(unit or "")
        or any(tok in m_low for tok in ("率", "占比", "比例", "teep", "oee", "rate", "ratio", "pct", "yield"))
    )
    max_v = max(vals)
    min_v = min(vals)

    # 1. 百分比/比率指标突破物理上界（> 100）或出现负值
    if is_pct_like and max_v > 1.5:
        over_100 = [(p, v) for p, v in period_vals if v > 100.0]
        if over_100:
            peak_p, peak_v = max(over_100, key=lambda x: x[1])
            raw_sql = f"{sql_expression or ''} {sql_template or ''}"
            hint = (
                "（检测到口径公式含 `43200` 秒单班 12 小时分母，跨班次累加可能导致日度值突破 100%，请核实是否应为 86400 秒或按班次分组）"
                if "43200" in raw_sql
                else "（请核查分子/分母口径定义或源表重复累加）"
            )
            warnings.append(
                {
                    "code": "ratio_over_100",
                    "severity": "warn",
                    "count": len(over_100),
                    "peak_period": peak_p,
                    "peak_value": round(peak_v, 4),
                    "message": (
                        f"历史序列中共有 {len(over_100)} 期超出 100% 物理上限"
                        f"（峰值 {peak_p} 取值 {peak_v:.2f}）{hint}"
                    ),
                }
            )
        neg = [(p, v) for p, v in period_vals if v < 0.0]
        if neg:
            warnings.append(
                {
                    "code": "ratio_negative",
                    "severity": "warn",
                    "count": len(neg),
                    "message": f"历史序列中共有 {len(neg)} 期出现负值（最低 {min_v:.2f}），请核实源数据异常。",
                }
            )

    # 2. 历史量纲断层（如 0–1 小数口径突然切为 0–100 百分数口径）
    pos_pts = [(p, v) for p, v in period_vals if v > 0]
    if len(pos_pts) >= 20:
        early_slice = [v for _, v in pos_pts[: max(5, len(pos_pts) // 5)]]
        recent_slice = [v for _, v in pos_pts[-max(10, len(pos_pts) // 3) :]]
        med_early = float(median(early_slice))
        med_recent = float(median(recent_slice))
        ratio_jump = max(med_early, med_recent) / max(min(med_early, med_recent), 1e-9)
        if ratio_jump >= 20.0:
            # 找出最早跨过几何中点的日期
            pivot = math.sqrt(max(med_early * med_recent, 1e-9))
            upward = med_recent > med_early
            shift_period = next(
                (p for p, v in pos_pts if (v >= pivot if upward else v <= pivot)),
                pos_pts[len(early_slice)][0],
            )
            warnings.append(
                {
                    "code": "scale_regime_shift",
                    "severity": "warn",
                    "shift_period": shift_period,
                    "early_median": round(med_early, 4),
                    "recent_median": round(med_recent, 4),
                    "message": (
                        f"序列在 {shift_period} 前后出现约 {ratio_jump:.0f} 倍量纲跳变"
                        f"（早期中位数 {med_early:.2f} → 近期中位数 {med_recent:.2f}），"
                        "疑似底表或口径曾切换 0–1 / 0–100 标度，跨期对比时仅宜取近期同标度窗口。"
                    ),
                }
            )

    # 3. 近期零值停产/缺数提醒
    recent_60 = period_vals[-60:]
    zero_days = [p for p, v in recent_60 if abs(v) <= 1e-12]
    if len(zero_days) >= 2:
        sample_z = "、".join(zero_days[:3]) + (" 等" if len(zero_days) > 3 else "")
        warnings.append(
            {
                "code": "zero_periods_present",
                "severity": "info",
                "count": len(zero_days),
                "message": f"近 60 期中存在 {len(zero_days)} 期零值（如 {sample_z}，可能为节假日停产或未报工），已由稳健中位数基线自动抵抗其拉偏。",
            }
        )

    return warnings
