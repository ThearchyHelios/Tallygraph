"""零样本季节性区间预测与月度/季度目标达成流速算子（forecast）：支持 `forecast` 与 `pacing` 两种确定性模式。

设计要点：
- `mode="forecast"`（区间预测）：
  - 基于自适应加法/乘法周期季节分解（中位数季节因子去中心化/归一化）+ 确定性阻尼线性趋势（Damped Holt 网格自适应）
    + 残差稳健标准差（1.4826·MAD）校准；
  - 零训练输出未来 `horizon`（`1..12`）期的点预测 `P50` 与 `90%` 预测区间 `[P10, P90]`；
  - 结合 `holidays_cn` 自动扫描预测窗口内的中国法定节假日、调休补班与核心电商大促（618、双11）重叠标签并输出提醒。
- `mode="pacing"`（目标达成流速，经营周会刚需）：
  - 支持当月/当季（`window="month" | "quarter"`）日度序列自动汇总或累计实际值 `actual_value` 输入；
  - 结合历史日度序列经验周末/节假日权重（或显式 `weekend_weight`）与 `holidays_cn` 的法定节假日及调休补班日历，
    计算加权时间进度、期末预计达成值 `projected_value`、预计达成率 `projected_pct` 与目标缺口 `gap`，
    给出 `ahead`（超前达成）、`on_track`（按进度有望达成）或 `at_risk`（进度滞后存在缺口）判定。
"""
from __future__ import annotations

import calendar
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from typing import Any

from app.analysis import holidays_cn as hcn
from app.analysis import periods as pd
from app.analysis import phrases as ph
from app.analysis import stats
from app.analysis.common import Env, build, column_label, column_types, label_for, need, refuse, sign_word, today_param
from app.analysis.contract import CONV_PCT, CallError
from app.analysis.numbers import canon, to_fraction
from app.analysis.series import MAD_SCALE, unreadable_text
from app.data import coverage

USED_FORECAST = ("trend_min_points", "max_history", "flat_pct", "table_top_k")
USED_PACING = ("flat_pct", "table_top_k")
Z90 = 1.6448536269514722  # stats.normal_ppf(0.95)
MAX_HORIZON = 12
DEFAULT_HORIZON = 3

_HOLT_GRID: tuple[tuple[float, float, float], ...] = tuple(
    (alpha, beta, phi)
    for alpha in (0.3, 0.5, 0.7)
    for beta in (0.1, 0.25)
    for phi in (0.85, 0.92, 0.98)
)


def refusal_basis(mode: str | None, settings: Mapping[str, Any]) -> tuple[list[str], str]:
    if mode == "pacing":
        return list(USED_PACING), ph.criterion_pacing(settings, weekend_weight=1)
    return list(USED_FORECAST), ph.criterion_forecast(settings, seasonal_period=None, decomposition="additive")


# --------------------------------------------------------------------------
# Mode 1: forecast（零样本季节性区间预测）
# --------------------------------------------------------------------------


def _auto_season_length(grain: str, n: int, explicit: int | None) -> int | None:
    if explicit is not None:
        return explicit if n >= max(explicit + 2, int(explicit * 1.5)) else None
    if grain == "day" and n >= 14:
        return 7
    if grain == "quarter" and n >= 8:
        return 4
    if grain == "month" and n >= 16:
        return 12
    return None


def _centered_ma(ys: Sequence[float], m: int) -> list[float]:
    """计算周期 m 的中心移动平均趋势线，首尾不足半窗处用相邻斜率线性延展。"""
    n = len(ys)
    trend: list[float | None] = [None] * n
    half = m // 2
    if m % 2 == 1:
        for t in range(half, n - half):
            trend[t] = sum(ys[t - half : t + half + 1]) / m
    else:
        for t in range(half, n - half):
            core = sum(ys[t - half + 1 : t + half])
            ends = 0.5 * (ys[t - half] + ys[t + half])
            trend[t] = (core + ends) / m

    valid = [i for i, v in enumerate(trend) if v is not None]
    if not valid:
        avg = sum(ys) / n
        return [avg] * n
    first_i, last_i = valid[0], valid[-1]
    if len(valid) >= 2:
        left_slope = (trend[valid[1]] - trend[first_i]) / (valid[1] - first_i)  # type: ignore[operator]
        right_slope = (trend[last_i] - trend[valid[-2]]) / (last_i - valid[-2])  # type: ignore[operator]
    else:
        left_slope = right_slope = 0.0
    for i in range(first_i - 1, -1, -1):
        trend[i] = trend[first_i] - left_slope * (first_i - i)  # type: ignore[operator]
    for i in range(last_i + 1, n):
        trend[i] = trend[last_i] + right_slope * (i - last_i)  # type: ignore[operator]
    return [float(v) for v in trend]  # type: ignore[arg-type]


def _seasonal_decompose(ys: Sequence[float], m: int | None) -> tuple[str, list[float], list[float]]:
    """返回 (decomposition_mode, deseasonalized_series, seasonal_factors_length_m)。"""
    if m is None or m < 2 or len(ys) < m + 2:
        return "additive", list(ys), [0.0]

    trend = _centered_ma(ys, m)
    # 加法季节因子（中位数 + 均值归零）
    add_raw = [float(stats.median([ys[t] - trend[t] for t in range(k, len(ys), m)])) for k in range(m)]
    add_mean = sum(add_raw) / m
    s_add = [v - add_mean for v in add_raw]
    res_add = [ys[t] - (trend[t] + s_add[t % m]) for t in range(len(ys))]
    mad_add = float(stats.mad(res_add) or 0.0)

    # 若全部严格为正，检验乘法季节分解是否更贴合振幅随水平缩放的序列
    if all(y > 0.0 for y in ys) and all(tr > 0.0 for tr in trend):
        mul_raw = [float(stats.median([ys[t] / trend[t] for t in range(k, len(ys), m)])) for k in range(m)]
        mul_mean = sum(mul_raw) / m
        if mul_mean > 0.0 and all(v > 0.05 for v in mul_raw):
            s_mul = [v / mul_mean for v in mul_raw]
            res_mul = [ys[t] - trend[t] * s_mul[t % m] for t in range(len(ys))]
            mad_mul = float(stats.mad(res_mul) or 0.0)
            if mad_mul < mad_add * 0.92:
                deseason = [ys[t] / s_mul[t % m] for t in range(len(ys))]
                return "multiplicative", deseason, s_mul

    deseason_add = [ys[t] - s_add[t % m] for t in range(len(ys))]
    return "additive", deseason_add, s_add


def _run_damped_holt(
    ds: Sequence[float],
    alpha: float,
    beta: float,
    phi: float,
    init_level: float,
    init_slope: float,
) -> tuple[float, float, list[float]]:
    """执行确定性阻尼 Holt 滤波，返回 (末期水平 l_T, 末期斜率 b_T, 一步向前预测序列 fitted[0..n-1])。"""
    level = init_level
    slope = init_slope
    fitted: list[float] = [init_level]
    for t in range(1, len(ds)):
        pred = level + phi * slope
        fitted.append(pred)
        obs = ds[t]
        prev_level = level
        level = alpha * obs + (1.0 - alpha) * (prev_level + phi * slope)
        slope = beta * (level - prev_level) + (1.0 - beta) * phi * slope
    return level, slope, fitted


def _fit_damped_holt(ds: Sequence[float]) -> tuple[float, float, float, float, float, list[float]]:
    """在固定确定性参数网格上选出一步向前平均绝对误差最小的一组 (alpha, beta, phi, level, slope, one_step_preds)。"""
    n = len(ds)
    head_k = min(n, 6)
    ts_slope = stats.theil_sen(list(range(head_k)), list(ds[:head_k]))
    init_slope = float(ts_slope) if ts_slope is not None else (ds[1] - ds[0] if n >= 2 else 0.0)
    init_level = ds[0]

    best_mae = math.inf
    best_pack: tuple[float, float, float, float, float, list[float]] | None = None
    for alpha, beta, phi in _HOLT_GRID:
        lv, sl, preds = _run_damped_holt(ds, alpha, beta, phi, init_level, init_slope)
        mae = sum(abs(ds[t] - preds[t]) for t in range(1, n)) / max(1, n - 1)
        if mae < best_mae - 1e-12:
            best_mae = mae
            best_pack = (alpha, beta, phi, lv, sl, preds)
    assert best_pack is not None
    return best_pack


def _future_period_step(last_p: pd.Period, grain: str, step: int) -> tuple[str, date | None, date | None]:
    """根据最后一期的样式与粒度生成未来第 step 期的标签和覆盖起止日期。"""
    raw_str = str(last_p.raw).strip()
    if grain == "day" and last_p.start is not None:
        d = last_p.start + timedelta(days=step)
        if isinstance(last_p.raw, int) or re.fullmatch(r"\d{8}", raw_str):
            return d.strftime("%Y%m%d"), d, d
        return d.isoformat(), d, d

    if grain == "week":
        if last_p.start is not None:
            s = last_p.start + timedelta(days=7 * step)
            e = s + timedelta(days=6)
            if re.match(r"^\d{4}-?W\d{1,2}$", raw_str, re.I):
                iso_y, iso_w, _ = s.isocalendar()
                sep = "-W" if "-W" in raw_str.upper() else "W"
                return f"{iso_y}{sep}{iso_w:02d}", s, e
            return s.isoformat(), s, e
        m_w = re.match(r"^(\d{4})(-?W)(\d{1,2})$", raw_str, re.I)
        if m_w:
            y, sep, w = int(m_w.group(1)), m_w.group(2), int(m_w.group(3))
            total_w = (y * 52 + (w - 1)) + step
            ny, nw = divmod(total_w, 52)
            return f"{ny}{sep}{nw + 1:02d}", None, None

    if grain == "month" and last_p.start is not None:
        total_m = last_p.start.year * 12 + (last_p.start.month - 1) + step
        ny, nm0 = divmod(total_m, 12)
        nm = nm0 + 1
        s = date(ny, nm, 1)
        e = date(ny, nm, calendar.monthrange(ny, nm)[1])
        if re.fullmatch(r"\d{6}", raw_str):
            return f"{ny:04d}{nm:02d}", s, e
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_str):
            if last_p.raw and str(last_p.raw).strip().endswith("01"):
                return s.isoformat(), s, e
            return e.isoformat(), s, e
        return f"{ny:04d}-{nm:02d}", s, e

    if grain == "quarter" and last_p.start is not None:
        total_q = last_p.start.year * 4 + ((last_p.start.month - 1) // 3) + step
        ny, nq0 = divmod(total_q, 4)
        nq = nq0 + 1
        sm = 3 * nq0 + 1
        s = date(ny, sm, 1)
        em = sm + 2
        e = date(ny, em, calendar.monthrange(ny, em)[1])
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_str):
            return s.isoformat(), s, e
        sep = "-Q" if "-" in raw_str else "Q"
        return f"{ny:04d}{sep}{nq}", s, e

    return str(last_p.ordinal + step), None, None


def forecast_series(raw: Mapping[str, Any], env: Env) -> dict[str, Any]:
    snap = env.inputs.snap(need(raw, "query", "查询编号（query）"), "查询结果")
    period_col = snap.column(need(raw, "period", "期次列（period）"), "期次列")
    m_col = snap.column(need(raw, "measure", "度量列（measure）"), "度量列")
    if period_col.lower() == m_col.lower():
        raise CallError("duplicate_column", f"期次列与度量列不能是同一列「{period_col}」")

    horizon_raw = raw.get("horizon")
    if horizon_raw is None:
        horizon = DEFAULT_HORIZON
    else:
        if isinstance(horizon_raw, bool) or not isinstance(horizon_raw, int) or not (1 <= horizon_raw <= MAX_HORIZON):
            raise CallError("bad_horizon", f"预测期数（horizon）须为 1 到 {MAX_HORIZON} 之间的整数，当前是「{horizon_raw}」")
        horizon = horizon_raw

    season_raw = raw.get("season_length")
    if season_raw is not None:
        if isinstance(season_raw, bool) or not isinstance(season_raw, int) or not (2 <= season_raw <= 52):
            raise CallError("bad_season_length", "季节周期长度（season_length）须为 2 到 52 之间的整数")

    grain_hint = raw.get("grain")
    if grain_hint is not None and grain_hint not in pd.GRAINS:
        raise CallError("bad_grain", f"不认识的粒度「{grain_hint}」：可选 {' / '.join(pd.GRAINS)}")

    env.inputs.use(snap, "data", [period_col, m_col])
    label = label_for(env, raw.get("label"), snap, m_col)
    params: dict[str, Any] = {
        "query": snap.ref,
        "period": period_col,
        "measure": m_col,
        "horizon": horizon,
        **({"grain": grain_hint} if grain_hint else {}),
        **({"season_length": season_raw} if season_raw is not None else {}),
        "label": ph.clean_label(raw.get("label")) or None,
    }
    used = list(USED_FORECAST)
    default_criterion = ph.criterion_forecast(env.settings, seasonal_period=None, decomposition="additive")
    caveats: list[dict[str, str]] = []

    if snap.truncated:
        return refuse(
            env,
            params,
            used,
            "truncated",
            "历史序列查询结果已截断，不能用于区间预测",
            criterion=default_criterion,
            caveats=caveats,
        )

    p_idx = snap.index(period_col)
    raw_periods = [r[p_idx] if p_idx < len(r) else None for r in snap.rows]
    weeks = pd.week_scheme(snap.sql, period_col, snap.dialect)
    parsed = pd.parse(raw_periods, grain_hint, weeks=weeks)
    if parsed is None:
        return refuse(
            env,
            params,
            used,
            "period_unreadable",
            unreadable_text(period_col, raw_periods, grain_hint, weeks),
            criterion=default_criterion,
            caveats=caveats,
        )

    items, detected_grain = parsed
    params["grain"] = detected_grain

    seen_ord: set[int] = set()
    points: list[tuple[pd.Period, Fraction]] = []
    null_count = 0
    partial_count = 0
    for r_idx, p_item in enumerate(items):
        if p_item.ordinal in seen_ord:
            raise CallError(
                "duplicate_rows",
                f"{snap.ref} 里同一期「{p_item.raw}」有不止一行：请先在 SQL 中按 {column_label(env, snap, period_col)} 汇总到每期一行",
            )
        seen_ord.add(p_item.ordinal)
        if pd.short_days(p_item, detected_grain) is not None:
            partial_count += 1
            continue
        val = snap.number(r_idx, m_col, "度量列")
        if val is None:
            null_count += 1
            continue
        points.append((p_item, val))

    if partial_count > 0:
        caveats.append(ph.caveat("partial_periods", ph.partial_periods_text(partial_count)))
    if null_count > 0:
        caveats.append(ph.caveat("null_values", ph.null_periods_text(null_count, label)))

    points.sort(key=lambda pair: pair[0].ordinal)
    max_hist = int(env.settings["max_history"])
    if len(points) > max_hist:
        points = points[-max_hist:]

    min_pts = int(env.settings["trend_min_points"])
    unit_word = pd.COUNT_WORD.get(detected_grain, "期")
    if len(points) < min_pts:
        return refuse(
            env,
            params,
            used,
            "history_short",
            f"有效历史只有 {len(points)} {unit_word}，至少需要 {min_pts} {unit_word}才能做区间预测",
            criterion=default_criterion,
            caveats=caveats,
        )

    # 检查序列中间是否断期（缺期会破坏周期季节相位与阻尼递推）
    ordinals = [p.ordinal for p, _ in points]
    if ordinals[-1] - ordinals[0] + 1 != len(ordinals):
        return refuse(
            env,
            params,
            used,
            "series_gap",
            "历史序列中间存在缺期，无法稳定估计季节相位与递推预测区间",
            criterion=default_criterion,
            caveats=caveats,
        )

    ys = [float(v) for _, v in points]
    all_non_negative = all(v >= 0 for _, v in points)
    m_season = _auto_season_length(detected_grain, len(ys), season_raw)
    decomp_mode, deseason, s_factors = _seasonal_decompose(ys, m_season)
    criterion = ph.criterion_forecast(env.settings, seasonal_period=m_season, decomposition=decomp_mode)

    alpha, beta, phi, last_level, last_slope, ds_preds = _fit_damped_holt(deseason)

    # 计算一步向前重装季节后的残差并按 1.4826 * MAD 校准稳健标准差
    m_mod = len(s_factors)
    in_sample_preds: list[float] = []
    for t in range(len(ys)):
        sf = s_factors[t % m_mod]
        pred_t = (ds_preds[t] * sf) if decomp_mode == "multiplicative" else (ds_preds[t] + sf)
        in_sample_preds.append(pred_t)

    if decomp_mode == "multiplicative":
        rel_res = [
            (ys[t] - in_sample_preds[t]) / max(abs(in_sample_preds[t]), 1e-9)
            for t in range(1, len(ys))
        ]
        sigma_rel = float(MAD_SCALE) * float(stats.mad(rel_res) or 0.0)
        if sigma_rel == 0.0 and len(rel_res) > 0:
            sigma_rel = math.sqrt(sum(r * r for r in rel_res) / len(rel_res))
        sigma_abs = 0.0
    else:
        abs_res = [ys[t] - in_sample_preds[t] for t in range(1, len(ys))]
        sigma_abs = float(MAD_SCALE) * float(stats.mad(abs_res) or 0.0)
        if sigma_abs == 0.0 and len(abs_res) > 0:
            sigma_abs = math.sqrt(sum(r * r for r in abs_res) / len(abs_res))
        sigma_rel = 0.0

    last_period = points[-1][0]
    n_obs = len(ys)

    forecast_rows: list[list[Any]] = []
    p50_list: list[Fraction] = []
    p10_list: list[Fraction] = []
    p90_list: list[Fraction] = []
    future_labels: list[str] = []
    all_calendar_tags: list[str] = []
    ds_horizon_end = deseason[-1]

    for h in range(1, horizon + 1):
        phi_sum = sum(phi ** j for j in range(1, h + 1))
        ds_h = last_level + phi_sum * last_slope
        if h == horizon:
            ds_horizon_end = ds_h
        sf_h = s_factors[(n_obs - 1 + h) % m_mod]
        raw_p50 = (ds_h * sf_h) if decomp_mode == "multiplicative" else (ds_h + sf_h)
        if all_non_negative and raw_p50 < 0.0:
            raw_p50 = 0.0

        # 状态空间一步预测误差传播方差因子
        var_mult = 1.0
        for j in range(1, h):
            c_j = alpha + beta * sum(phi ** i for i in range(1, j + 1))
            var_mult += c_j * c_j
        step_scale = math.sqrt(var_mult)

        half_width = (
            Z90 * sigma_rel * abs(raw_p50) * step_scale
            if decomp_mode == "multiplicative"
            else Z90 * sigma_abs * step_scale
        )
        raw_p10 = raw_p50 - half_width
        raw_p90 = raw_p50 + half_width
        if all_non_negative:
            raw_p10 = max(0.0, raw_p10)
            raw_p90 = max(raw_p50, raw_p90)

        p_label, f_start, f_end = _future_period_step(last_period, detected_grain, h)
        tags = hcn.calendar_tags_in_span(f_start, f_end) if (f_start is not None and f_end is not None) else []
        for tg in tags:
            if tg not in all_calendar_tags:
                all_calendar_tags.append(tg)
        cal_note = "、".join(tags) if tags else "常规期"

        q_p50 = to_fraction(round(raw_p50, 6)) or Fraction(0)
        q_p10 = to_fraction(round(raw_p10, 6)) or Fraction(0)
        q_p90 = to_fraction(round(raw_p90, 6)) or Fraction(0)
        p50_list.append(q_p50)
        p10_list.append(q_p10)
        p90_list.append(q_p90)
        future_labels.append(p_label)

        forecast_rows.append(
            [
                str(h),
                p_label,
                canon(q_p50),
                canon(q_p10),
                canon(q_p90),
                cal_note,
            ]
        )

    if all_calendar_tags:
        caveats.append(ph.caveat("holiday_promo", ph.holiday_promo_text(all_calendar_tags, forecast_mode=True)))

    # 判定趋势方向：比较去季节后末期水平与最近期去季节水平，避免纯季节起伏误判为趋势反转
    flat_pct = float(env.threshold("flat_pct"))
    base_ds = deseason[-1]
    rel_move = ((ds_horizon_end - base_ds) / abs(base_ds)) if abs(base_ds) > 1e-12 else (ds_horizon_end - base_ds)
    if rel_move > flat_pct:
        verdict_code = "rising"
        direction: str | None = "up"
    elif rel_move < -flat_pct:
        verdict_code = "falling"
        direction = "down"
    else:
        verdict_code = "stable"
        direction = None

    total_p50 = sum(p50_list, Fraction(0))
    total_p10 = sum(p10_list, Fraction(0))
    total_p90 = sum(p90_list, Fraction(0))

    columns = ["step", "period", "p50", "p10", "p90", "calendar_note"]
    labels_map = {
        "step": "预测步序",
        "period": column_label(env, snap, period_col),
        "p50": "点预测 P50",
        "p10": "下界 P10",
        "p90": "上界 P90",
        "calendar_note": "节假日与大促标记",
    }
    table = {
        "columns": columns,
        "labels": labels_map,
        "rows": forecast_rows,
        "column_types": column_types(columns, texts=("period", "calendar_note")),
    }

    values_out: dict[str, Any] = {
        "history_points": str(n_obs),
        "last_period": str(last_period.raw),
        "last_actual": canon(points[-1][1]),
        "horizon": str(horizon),
        "decomposition": decomp_mode,
        "seasonal_period": str(m_season) if m_season is not None else None,
        "next_period": future_labels[0],
        "p50_next": canon(p50_list[0]),
        "p10_next": canon(p10_list[0]),
        "p90_next": canon(p90_list[0]),
        "p50_horizon_end": canon(p50_list[-1]),
        "p10_horizon_end": canon(p10_list[-1]),
        "p90_horizon_end": canon(p90_list[-1]),
        "total_p50": canon(total_p50),
        "total_p10": canon(total_p10),
        "total_p90": canon(total_p90),
        "calendar_tags": "、".join(all_calendar_tags) if all_calendar_tags else None,
    }

    main_phrase = ph.forecast_interval_phrase(
        verdict_code,
        label,
        horizon,
        unit_word,
        future_labels[0],
        p50_list[0],
        p10_list[0],
        p90_list[0],
        total_p50,
    )
    phrase = ph.with_caveats(main_phrase, caveats)
    return build(
        env,
        params,
        used,
        table=table,
        values=values_out,
        verdict={"code": verdict_code, "subjects": [], "direction": direction},
        criterion=criterion,
        phrase=phrase,
        caveats=caveats,
    )


# --------------------------------------------------------------------------
# Mode 2: pacing（月度/季度目标达成流速）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _DailyObs:
    day: date
    value: Fraction


def _parse_iso_day(raw_val: Any, what: str) -> date:
    if isinstance(raw_val, date):
        return raw_val
    found = coverage.as_day(raw_val) if raw_val is not None else None
    if found is None or found.timed:
        raise CallError("bad_date", f"{what}须为日期格式（YYYY-MM-DD），当前是「{raw_val}」")
    return found.day


def _window_bounds(as_of: date, window: str) -> tuple[date, date]:
    if window == "quarter":
        q_start_month = 3 * ((as_of.month - 1) // 3) + 1
        start = date(as_of.year, q_start_month, 1)
        end_month = q_start_month + 2
        end = date(as_of.year, end_month, calendar.monthrange(as_of.year, end_month)[1])
        return start, end
    start = as_of.replace(day=1)
    end = as_of.replace(day=calendar.monthrange(as_of.year, as_of.month)[1])
    return start, end


def _empirical_weekend_weight(daily_obs: Sequence[_DailyObs]) -> float:
    """从日度历史观测中稳健估计休息日（周末/节假日）相对工作日（含调休补班）的日均产出权重；样本不足时返回 1.0。"""
    work_vals: list[Fraction] = []
    rest_vals: list[Fraction] = []
    for item in daily_obs:
        kind = hcn.day_kind(item.day)
        if kind in ("workday", "makeup_workday"):
            work_vals.append(item.value)
        else:
            rest_vals.append(item.value)
    if len(work_vals) < 2 or len(rest_vals) < 2:
        return 1.0
    work_avg = sum(work_vals, Fraction(0)) / len(work_vals)
    rest_avg = sum(rest_vals, Fraction(0)) / len(rest_vals)
    if work_avg <= 0:
        return 1.0
    ratio = float(rest_avg / work_avg)
    return round(min(max(ratio, 0.05), 3.0), 4)


def pacing(raw: Mapping[str, Any], env: Env) -> dict[str, Any]:
    snap = env.inputs.snap(need(raw, "query", "查询编号（query）"), "查询结果")
    m_col = snap.column(need(raw, "measure", "度量列（measure）"), "度量列")
    period_col = snap.column(raw["period"], "日期列（period）") if raw.get("period") is not None else None
    if period_col is not None and period_col.lower() == m_col.lower():
        raise CallError("duplicate_column", f"日期列与度量列不能是同一列「{period_col}」")

    target_raw = need(raw, "target_value", "目标值（target_value）")
    if isinstance(target_raw, bool):
        raise CallError("bad_target_value", "目标值（target_value）须为正数")
    target_val = to_fraction(target_raw)
    if target_val is None:
        raise CallError("bad_target_value", f"目标值（target_value）不是有效数字：「{target_raw}」")

    window = str(raw.get("window") or "month").strip().lower()
    if window not in ("month", "quarter"):
        raise CallError("bad_window", f"目标考核窗口（window）只支持 month 或 quarter，当前是「{window}」")

    ww_raw = raw.get("weekend_weight")
    if ww_raw is not None:
        if isinstance(ww_raw, bool) or not isinstance(ww_raw, (int, float)) or not math.isfinite(ww_raw) or ww_raw < 0:
            raise CallError("bad_weekend_weight", "周末/节假日权重（weekend_weight）须为不小于 0 的有限数字")
        explicit_ww: float | None = float(ww_raw)
    else:
        explicit_ww = None

    actual_override_raw = raw.get("actual_value")
    if actual_override_raw is not None:
        if isinstance(actual_override_raw, bool):
            raise CallError("bad_actual_value", "累计完成值（actual_value）须为数字")
        actual_override = to_fraction(actual_override_raw)
        if actual_override is None:
            raise CallError("bad_actual_value", f"累计完成值（actual_value）不是有效数字：「{actual_override_raw}」")
    else:
        actual_override = None

    used_cols = [*([period_col] if period_col else []), m_col]
    env.inputs.use(snap, "data", used_cols)
    label = label_for(env, raw.get("label"), snap, m_col)
    used = list(USED_PACING)
    caveats: list[dict[str, str]] = []

    params: dict[str, Any] = {
        "query": snap.ref,
        **({"period": period_col} if period_col else {}),
        "measure": m_col,
        "target_value": canon(target_val),
        "window": window,
        **({"actual_value": canon(actual_override)} if actual_override is not None else {}),
        **({"weekend_weight": explicit_ww} if explicit_ww is not None else {}),
        "label": ph.clean_label(raw.get("label")) or None,
    }

    if target_val <= 0:
        criterion_zero = ph.criterion_pacing(env.settings, weekend_weight=explicit_ww if explicit_ww is not None else 1)
        return refuse(
            env,
            params,
            used,
            "non_positive",
            f"目标值（{ph.amount(target_val)}）必须大于 0 才能计算目标达成率",
            criterion=criterion_zero,
            caveats=caveats,
        )

    if snap.truncated:
        criterion_trunc = ph.criterion_pacing(env.settings, weekend_weight=explicit_ww if explicit_ww is not None else 1)
        return refuse(
            env,
            params,
            used,
            "truncated",
            "日度序列查询结果已截断，不能准确汇总当期累计完成值",
            criterion=criterion_trunc,
            caveats=caveats,
        )

    daily_obs: list[_DailyObs] = []
    if period_col is not None:
        p_idx = snap.index(period_col)
        seen_days: set[date] = set()
        null_days = 0
        for r_idx, row in enumerate(snap.rows):
            raw_d = row[p_idx] if p_idx < len(row) else None
            if raw_d is None:
                continue
            found_d = coverage.as_day(raw_d)
            if found_d is None or found_d.timed:
                criterion_bad = ph.criterion_pacing(env.settings, weekend_weight=explicit_ww if explicit_ww is not None else 1)
                return refuse(
                    env,
                    params,
                    used,
                    "period_unreadable",
                    f"「{period_col}」列包含无法识别为日期的值「{raw_d}」，目标流速模式需要日度日期列",
                    criterion=criterion_bad,
                    caveats=caveats,
                )
            d_val = found_d.day
            if d_val in seen_days:
                raise CallError(
                    "duplicate_rows",
                    f"{snap.ref} 里日期「{d_val.isoformat()}」有不止一行：请先在 SQL 中按天汇总到每天一行",
                )
            seen_days.add(d_val)
            v = snap.number(r_idx, m_col, "度量列")
            if v is None:
                null_days += 1
                continue
            daily_obs.append(_DailyObs(d_val, v))
        if null_days > 0:
            caveats.append(ph.caveat("null_values", f"有 {null_days} 天的{label}为空，已跳过"))
        daily_obs.sort(key=lambda x: x.day)

    # 确定评估截止日 as_of：显式传入 > 日度序列最大日期 > 运行当天 today_param
    if raw.get("as_of") is not None:
        as_of_date = _parse_iso_day(raw["as_of"], "截止日期（as_of）")
        params["as_of"] = as_of_date.isoformat()
    elif daily_obs:
        as_of_date = daily_obs[-1].day
    else:
        today_iso = today_param(env)
        params["today"] = today_iso
        as_of_date = date.fromisoformat(today_iso)

    win_start, win_end = _window_bounds(as_of_date, window)
    if as_of_date < win_start:
        criterion_early = ph.criterion_pacing(env.settings, weekend_weight=explicit_ww if explicit_ww is not None else 1)
        return refuse(
            env,
            params,
            used,
            "history_short",
            f"截止日 {as_of_date.isoformat()} 早于考核期起点 {win_start.isoformat()}",
            criterion=criterion_early,
            caveats=caveats,
        )

    # 计算累计完成值 actual_val
    in_window_obs = [x for x in daily_obs if win_start <= x.day <= min(as_of_date, win_end)]
    if actual_override is not None:
        actual_val = actual_override
    elif period_col is not None:
        if not in_window_obs:
            criterion_empty = ph.criterion_pacing(env.settings, weekend_weight=explicit_ww if explicit_ww is not None else 1)
            return refuse(
                env,
                params,
                used,
                "history_short",
                f"考核期（{win_start.isoformat()} 至 {as_of_date.isoformat()}）内没有观测数据，无法推算期末达成",
                criterion=criterion_empty,
                caveats=caveats,
            )
        actual_val = sum((x.value for x in in_window_obs), Fraction(0))
    else:
        if not snap.rows:
            raise CallError("row_out_of_range", f"{snap.ref} 结果为空，读不到当期累计值", reason=f"{snap.ref} 结果为空")
        cell_v = snap.number(0, m_col, "累计完成值列")
        if cell_v is None:
            raise CallError("empty_cell", f"{snap.ref} 第 0 行「{m_col}」为空", reason=f"{snap.ref} 的「{m_col}」为空")
        actual_val = cell_v

    # 确定休息日权重（显式指定优先，否则用截至 as_of 的历史日序列经验比值，缺省 1.0）
    obs_up_to_as_of = [x for x in daily_obs if x.day <= as_of_date]
    ww = explicit_ww if explicit_ww is not None else _empirical_weekend_weight(obs_up_to_as_of)
    criterion = ph.criterion_pacing(env.settings, weekend_weight=ww)

    if window == "month":
        prog = hcn.month_pacing_progress(min(as_of_date, win_end), weekend_weight=ww)
    else:
        prog = hcn.period_pacing_progress(win_start, win_end, min(as_of_date, win_end), weekend_weight=ww)

    if prog.elapsed_days <= 0 or prog.fraction <= 0:
        return refuse(
            env,
            params,
            used,
            "history_short",
            "当期已过加权进度为 0，无法外推期末达成值",
            criterion=criterion,
            caveats=caveats,
        )

    projected_val = actual_val / prog.fraction
    projected_pct = projected_val / target_val
    actual_pct = actual_val / target_val
    gap = projected_val - target_val
    remaining_needed = max(Fraction(0), target_val - actual_val)
    required_daily = (remaining_needed / prog.remaining_days) if prog.remaining_days > 0 else Fraction(0)

    win_tags = hcn.calendar_tags_in_span(win_start, win_end)
    if win_tags:
        caveats.append(ph.caveat("holiday_promo", ph.holiday_promo_text(win_tags, forecast_mode=False)))

    tol = max(env.threshold("flat_pct") * 4, Fraction(1, 50))
    if projected_pct >= Fraction(1) + tol:
        verdict_code = "ahead"
        direction: str | None = "up"
    elif projected_pct >= Fraction(1) - tol:
        verdict_code = "on_track"
        direction = None
    else:
        verdict_code = "at_risk"
        direction = "down"

    # 拆解工作日（含调休补班）、普通周末、法定节假日的日历进度明细表
    unit_work_rate = actual_val / prog.elapsed_weight
    w_frac = to_fraction(ww) or Fraction(1)
    weekend_elapsed = prog.rest_days_elapsed - prog.holidays_elapsed
    weekend_total = prog.rest_days_total - prog.holidays_total

    breakdown_rows = [
        [
            "工作日（含调休补班）",
            str(prog.workdays_elapsed),
            str(prog.workdays_total),
            str(prog.workdays_total - prog.workdays_elapsed),
            canon(Fraction(1)),
            canon(unit_work_rate * prog.workdays_total),
        ],
        [
            "普通周末",
            str(weekend_elapsed),
            str(weekend_total),
            str(weekend_total - weekend_elapsed),
            canon(w_frac),
            canon(unit_work_rate * w_frac * weekend_total),
        ],
        [
            "法定节假日",
            str(prog.holidays_elapsed),
            str(prog.holidays_total),
            str(prog.holidays_total - prog.holidays_elapsed),
            canon(w_frac),
            canon(unit_work_rate * w_frac * prog.holidays_total),
        ],
        [
            "全期合计",
            str(prog.elapsed_days),
            str(prog.total_days),
            str(prog.remaining_days),
            canon(prog.total_weight / prog.total_days),
            canon(projected_val),
        ],
    ]

    columns = ["day_category", "elapsed_days", "total_days", "remaining_days", "day_weight", "projected_contrib"]
    labels_map = {
        "day_category": "日历类别",
        "elapsed_days": "已过天数",
        "total_days": "全期天数",
        "remaining_days": "剩余天数",
        "day_weight": "日均权重",
        "projected_contrib": "预计全期产出",
    }
    table = {
        "columns": columns,
        "labels": labels_map,
        "rows": breakdown_rows,
        "column_types": column_types(columns, texts=("day_category",)),
    }

    values_out: dict[str, Any] = {
        "window": window,
        "window_start": win_start.isoformat(),
        "window_end": win_end.isoformat(),
        "as_of": min(as_of_date, win_end).isoformat(),
        "actual_value": canon(actual_val),
        "target_value": canon(target_val),
        "actual_pct": canon(actual_pct),
        "time_progress": canon(prog.fraction),
        "weekend_weight": canon(w_frac),
        "elapsed_days": str(prog.elapsed_days),
        "total_days": str(prog.total_days),
        "remaining_days": str(prog.remaining_days),
        "workdays_elapsed": str(prog.workdays_elapsed),
        "workdays_total": str(prog.workdays_total),
        "holidays_total": str(prog.holidays_total),
        "makeup_workdays_total": str(prog.makeup_workdays_total),
        "projected_value": canon(projected_val),
        "projected_pct": canon(projected_pct),
        "gap": canon(gap),
        "remaining_needed": canon(remaining_needed),
        "required_daily_run_rate": canon(required_daily),
        "calendar_tags": "、".join(win_tags) if win_tags else None,
    }
    named_formats = {
        "actual_pct": CONV_PCT,
        "time_progress": CONV_PCT,
        "projected_pct": CONV_PCT,
    }

    main_phrase = ph.forecast_pacing_phrase(
        verdict_code,
        label,
        min(as_of_date, win_end).isoformat(),
        actual_val,
        target_val,
        prog.fraction,
        projected_val,
        projected_pct,
        gap,
    )
    phrase = ph.with_caveats(main_phrase, caveats)
    return build(
        env,
        params,
        used,
        table=table,
        values=values_out,
        verdict={"code": verdict_code, "subjects": [], "direction": direction},
        criterion=criterion,
        phrase=phrase,
        caveats=caveats,
        named=named_formats,
    )


def forecast(raw: Mapping[str, Any], env: Env) -> dict[str, Any]:
    if env.mode == "pacing":
        return pacing(raw, env)
    return forecast_series(raw, env)


__all__ = ["forecast", "forecast_series", "pacing", "refusal_basis"]
