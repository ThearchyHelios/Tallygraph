"""同期群队列留存与净金额留存算子（cohort）：计算各队列 Period 0..K 留存率矩阵、加权平均留存曲线、首期流失断崖与净金额留存率（NDR）。

设计要点：
- 支持两种期差输入方式：
  1. 显式期差列 `age`（非负整数 `0, 1, 2, ...`）；
  2. 活跃期次列 `active_period`：与 `cohort` 列一同按 `periods.parse` 解析同一粒度时间序数，自动计算 `age = active.ordinal - cohort.ordinal`。
- 支持人数留存列 `users`（兼容 `measure` 别名）与金额列 `revenue`（可单独传或同时传）：
  - 计算每个队列 `Period 0..K` 的留存率矩阵与按各队列初始规模加权的平均留存曲线（右删失三角矩阵只对已到达该账龄的队列加权，不把未到期队列误作 0）；
  - 计算首期流失率（`first_dropoff = 1 - weighted_p1`）识别首期流失断崖（`cliff_dropoff`）；
  - 当传入 `revenue` 时计算净金额留存率（NDR），若加权 NDR > 100% 自动识别老客增购扩张（`expansion`）。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from app.analysis import periods as pd
from app.analysis import phrases as ph
from app.analysis.common import Env, build, column_label, column_types, label_for, need, refuse
from app.analysis.contract import CONV_PCT, CallError
from app.analysis.inputs import Snap, hashable
from app.analysis.numbers import canon
from app.analysis.series import unreadable_text

USED = ("main_share", "concentration", "min_denominator", "table_top_k")
MAX_DISPLAY_AGES = 24


def refusal_basis(settings: Mapping[str, Any], *, has_revenue: bool = False) -> tuple[list[str], str]:
    return list(USED), ph.criterion_cohort(settings, has_revenue=has_revenue)


@dataclass
class _CohortRow:
    key: Any
    label: str
    sort_ord: tuple[int, Any]
    users_by_age: dict[int, Fraction] = field(default_factory=dict)
    rev_by_age: dict[int, Fraction] = field(default_factory=dict)
    max_horizon: int = 0


def _parse_int_age(snap: Snap, row: int, age_col: str) -> int | None:
    val = snap.number(row, age_col, "期差列（age）")
    if val is None:
        return None
    if val.denominator != 1:
        raise CallError("bad_age", f"{snap.ref} 的「{age_col}」第 {row} 行不是整数（{val}）：age 须为 0、1、2……非负整数")
    age = int(val)
    if age < 0:
        raise CallError("bad_age", f"{snap.ref} 的「{age_col}」第 {row} 行为负数（{age}）：age 不能小于 0")
    return age


def cohort(raw: Mapping[str, Any], env: Env) -> dict[str, Any]:
    snap = env.inputs.snap(need(raw, "query", "查询编号（query）"), "查询结果")
    cohort_col = snap.column(need(raw, "cohort", "队列列（cohort）"), "队列列")

    has_age_col = raw.get("age") is not None
    has_active_col = raw.get("active_period") is not None
    if has_age_col and has_active_col:
        raise CallError("conflicting_params", "同时写了 age 与 active_period：显式期差列和活跃期次列只选一种")
    if not has_age_col and not has_active_col:
        raise CallError("missing_param", "没写期差列（age）或活跃期次列（active_period）：至少提供一种以确定 Period 0..K")

    age_col = snap.column(raw["age"], "期差列") if has_age_col else None
    active_col = snap.column(raw["active_period"], "活跃期次列") if has_active_col else None

    users_raw = raw.get("users") if raw.get("users") is not None else raw.get("measure")
    rev_raw = raw.get("revenue")
    if users_raw is None and rev_raw is None:
        raise CallError("missing_param", "没写留存人数列（users）或留存金额列（revenue）：至少提供其中一列")

    users_col = snap.column(users_raw, "留存人数列") if users_raw is not None else None
    rev_col = snap.column(rev_raw, "留存金额列") if rev_raw is not None else None

    role_cols = [c for c in (cohort_col, age_col, active_col) if c is not None]
    if len({c.lower() for c in role_cols}) != len(role_cols):
        raise CallError("duplicate_column", "队列列与期差列（或活跃期次列）不能是同一列")

    used_cols = [
        cohort_col,
        *([age_col] if age_col else []),
        *([active_col] if active_col else []),
        *([users_col] if users_col else []),
        *([rev_col] if rev_col else []),
    ]
    env.inputs.use(snap, "data", used_cols)

    has_revenue = rev_col is not None
    primary_col = users_col or rev_col
    assert primary_col is not None
    label = label_for(env, raw.get("label"), snap, primary_col, default="队列留存")
    grain_hint = raw.get("grain")
    if grain_hint is not None and grain_hint not in pd.GRAINS:
        raise CallError("bad_grain", f"不认识的粒度「{grain_hint}」：可选 {' / '.join(pd.GRAINS)}")

    params: dict[str, Any] = {
        "query": snap.ref,
        "cohort": cohort_col,
        **({"age": age_col} if age_col else {}),
        **({"active_period": active_col} if active_col else {}),
        **({"users": users_col} if users_col else {}),
        **({"revenue": rev_col} if rev_col else {}),
        **({"grain": grain_hint} if grain_hint else {}),
        "label": ph.clean_label(raw.get("label")) or None,
    }
    used, criterion = refusal_basis(env.settings, has_revenue=has_revenue)
    caveats: list[dict[str, str]] = []

    if snap.truncated:
        return refuse(
            env,
            params,
            used,
            "truncated",
            "查询结果已截断，不能完整计算同期群留存矩阵",
            criterion=criterion,
            caveats=caveats,
        )

    c_idx = snap.index(cohort_col)
    raw_cohorts = [r[c_idx] if c_idx < len(r) else None for r in snap.rows]

    # 计算每一行的 (cohort_key, cohort_label, cohort_sort_ord, age)与自然时间最大可观测期
    cohort_ordinals: dict[Any, int] = {}
    max_active_ordinal: int | None = None

    if active_col is not None:
        a_idx = snap.index(active_col)
        raw_actives = [r[a_idx] if a_idx < len(r) else None for r in snap.rows]
        non_null_rows = [
            i for i in range(len(snap.rows)) if raw_cohorts[i] is not None and raw_actives[i] is not None
        ]
        if not non_null_rows:
            return refuse(
                env, params, used, "history_short", "没有可解析的同期群与活跃期次记录", criterion=criterion, caveats=caveats
            )
        combined_vals = [raw_cohorts[i] for i in non_null_rows] + [raw_actives[i] for i in non_null_rows]
        weeks = pd.week_scheme(snap.sql, cohort_col, snap.dialect) or pd.week_scheme(snap.sql, active_col, snap.dialect)
        parsed = pd.parse(combined_vals, grain_hint, weeks=weeks)
        if parsed is None:
            return refuse(
                env,
                params,
                used,
                "period_unreadable",
                unreadable_text(cohort_col, combined_vals, grain_hint, weeks),
                criterion=criterion,
                caveats=caveats,
            )
        items, _ = parsed
        m = len(non_null_rows)
        c_periods = items[:m]
        a_periods = items[m:]
        max_active_ordinal = max(p.ordinal for p in a_periods)
        row_ages: dict[int, tuple[Any, str, tuple[int, Any], int]] = {}
        for idx_pos, r_idx in enumerate(non_null_rows):
            cp = c_periods[idx_pos]
            ap = a_periods[idx_pos]
            diff = ap.ordinal - cp.ordinal
            if diff < 0:
                raise CallError(
                    "bad_age",
                    f"{snap.ref} 第 {r_idx} 行活跃期次「{ap.raw}」早于所属队列期次「{cp.raw}」（期差 {diff} < 0）",
                )
            ck = hashable(cp.raw)
            cohort_ordinals[ck] = cp.ordinal
            row_ages[r_idx] = (ck, ph.key_text([cp.raw]), (0, cp.ordinal), diff)
    else:
        assert age_col is not None
        non_null_cohorts = [v for v in raw_cohorts if v is not None]
        weeks = pd.week_scheme(snap.sql, cohort_col, snap.dialect)
        parsed_c = pd.parse(non_null_cohorts, grain_hint, weeks=weeks) if non_null_cohorts else None
        ord_lookup: dict[Any, int] = {}
        if parsed_c is not None:
            for raw_v, p_item in zip(non_null_cohorts, parsed_c[0]):
                ord_lookup[hashable(raw_v)] = p_item.ordinal
        row_ages = {}
        for r_idx in range(len(snap.rows)):
            rc = raw_cohorts[r_idx]
            if rc is None:
                continue
            age_v = _parse_int_age(snap, r_idx, age_col)
            if age_v is None:
                continue
            ck = hashable(rc)
            c_label = ph.key_text([rc])
            sort_key = (0, ord_lookup[ck]) if ck in ord_lookup else (1, str(rc))
            if ck in ord_lookup:
                cohort_ordinals[ck] = ord_lookup[ck]
            row_ages[r_idx] = (ck, c_label, sort_key, age_v)

    cohorts_map: dict[Any, _CohortRow] = {}
    seen_pairs: set[tuple[Any, int]] = set()
    null_metrics = 0

    for r_idx, (ck, c_label, sort_key, age_v) in row_ages.items():
        if (ck, age_v) in seen_pairs:
            c_title = column_label(env, snap, cohort_col)
            a_title = column_label(env, snap, age_col or active_col or "age")
            raise CallError(
                "duplicate_rows",
                f"{snap.ref} 里同一个队列「{c_label}」在第 {age_v} 期有不止一行：请先在 SQL 里按 {c_title}、{a_title} 汇总",
            )
        seen_pairs.add((ck, age_v))

        u_val = snap.number(r_idx, users_col, "留存人数列") if users_col else None
        rev_val = snap.number(r_idx, rev_col, "留存金额列") if rev_col else None
        if users_col and u_val is None and (not rev_col or rev_val is None):
            null_metrics += 1
            continue
        if not users_col and rev_col and rev_val is None:
            null_metrics += 1
            continue
        if (u_val is not None and u_val < 0) or (rev_val is not None and rev_val < 0):
            return refuse(
                env,
                params,
                used,
                "non_positive",
                f"队列「{c_label}」第 {age_v} 期出现负数，不能计算留存率",
                criterion=criterion,
                caveats=caveats,
            )

        entry = cohorts_map.get(ck)
        if entry is None:
            entry = _CohortRow(key=ck, label=c_label, sort_ord=sort_key)
            cohorts_map[ck] = entry
        if u_val is not None:
            entry.users_by_age[age_v] = u_val
        if rev_val is not None:
            entry.rev_by_age[age_v] = rev_val
        if age_v > entry.max_horizon:
            entry.max_horizon = age_v

    if null_metrics > 0:
        caveats.append(ph.caveat("null_values", f"有 {null_metrics} 行留存度量为空，已跳过"))

    ordered_cohorts = sorted(cohorts_map.values(), key=lambda c: c.sort_ord)
    if not ordered_cohorts:
        return refuse(
            env, params, used, "history_short", "有效同期群为空，无法计算留存矩阵", criterion=criterion, caveats=caveats
        )

    # 若由 active_period 推算，每个队列的自然观测上界为 max_active_ordinal - cohort_ordinal
    if max_active_ordinal is not None:
        for c in ordered_cohorts:
            if c.key in cohort_ordinals:
                c.max_horizon = max(c.max_horizon, max_active_ordinal - cohort_ordinals[c.key])

    # 校验基期（Period 0）
    valid_cohorts: list[_CohortRow] = []
    for c in ordered_cohorts:
        u0 = c.users_by_age.get(0) if users_col else None
        r0 = c.rev_by_age.get(0) if rev_col else None
        base_primary = u0 if users_col else r0
        if base_primary is None or base_primary <= 0:
            continue
        valid_cohorts.append(c)

    if not valid_cohorts:
        return refuse(
            env,
            params,
            used,
            "zero_base",
            "各队列初始期（Period 0）规模缺失或全为 0，无法计算留存率",
            criterion=criterion,
            caveats=caveats,
        )

    max_age = min(max(c.max_horizon for c in valid_cohorts), MAX_DISPLAY_AGES)
    if max_age < 1:
        return refuse(
            env,
            params,
            used,
            "history_short",
            "仅有初始期（Period 0）数据、尚无后续留存期（Period 1+），无法评估队列留存走势",
            criterion=criterion,
            caveats=caveats,
        )

    # 计算加权平均留存率曲线（users 优先；无 users 时用 revenue）与加权 NDR 曲线
    weighted_user_ret: dict[int, Fraction] = {0: Fraction(1)}
    weighted_ndr: dict[int, Fraction] = {0: Fraction(1)} if has_revenue else {}

    for k in range(1, max_age + 1):
        if users_col:
            elig_u = [c for c in valid_cohorts if c.max_horizon >= k and c.users_by_age.get(0, Fraction(0)) > 0]
            if elig_u:
                num_u = sum((c.users_by_age.get(k, Fraction(0)) for c in elig_u), Fraction(0))
                den_u = sum((c.users_by_age[0] for c in elig_u), Fraction(0))
                if den_u > 0:
                    weighted_user_ret[k] = num_u / den_u
        if has_revenue:
            elig_r = [c for c in valid_cohorts if c.max_horizon >= k and c.rev_by_age.get(0, Fraction(0)) > 0]
            if elig_r:
                num_r = sum((c.rev_by_age.get(k, Fraction(0)) for c in elig_r), Fraction(0))
                den_r = sum((c.rev_by_age[0] for c in elig_r), Fraction(0))
                if den_r > 0:
                    weighted_ndr[k] = num_r / den_r

    primary_curve = weighted_user_ret if users_col else weighted_ndr
    if 1 not in primary_curve:
        return refuse(
            env,
            params,
            used,
            "history_short",
            "缺少第 1 期（Period 1）留存观测，无法计算首期留存与流失断崖",
            criterion=criterion,
            caveats=caveats,
        )

    r1 = primary_curve[1]
    first_dropoff = Fraction(1) - r1
    observed_ages = sorted(k for k in primary_curve if k >= 1)
    latest_age = observed_ages[-1]
    rk = primary_curve[latest_age]

    # 小基数提醒
    min_denom = int(env.settings["min_denominator"])
    if users_col:
        small_cohorts = [c.label for c in valid_cohorts if c.users_by_age.get(0, Fraction(0)) < min_denom]
        if small_cohorts:
            caveats.append(
                ph.caveat(
                    "small_denominator",
                    ph.small_denominator_text(small_cohorts, column_label(env, snap, users_col), min_denom),
                )
            )

    # 识别净金额留存增购扩张（NDR > 100%）
    peak_ndr_val: Fraction | None = None
    peak_ndr_cohort: _CohortRow | None = None
    latest_ndr_val: Fraction | None = None
    if has_revenue and any(k >= 1 for k in weighted_ndr):
        ndr_ages = sorted(k for k in weighted_ndr if k >= 1)
        latest_ndr_val = weighted_ndr[ndr_ages[-1]]
        for c in valid_cohorts:
            r0 = c.rev_by_age.get(0, Fraction(0))
            if r0 <= 0:
                continue
            for k in range(1, min(c.max_horizon, max_age) + 1):
                if k in c.rev_by_age:
                    ratio_ck = c.rev_by_age[k] / r0
                    if peak_ndr_val is None or ratio_ck > peak_ndr_val:
                        peak_ndr_val = ratio_ck
                        peak_ndr_cohort = c

    main_share = env.threshold("main_share")
    concentration = env.threshold("concentration")

    max_weighted_ndr = max((v for k, v in weighted_ndr.items() if k >= 1), default=None)
    if has_revenue and max_weighted_ndr is not None and max_weighted_ndr > Fraction(1):
        verdict_code = "expansion"
        direction: str | None = "up"
        shown_ndr = latest_ndr_val if (latest_ndr_val is not None and latest_ndr_val > Fraction(1)) else max_weighted_ndr
        p_cohort_label = peak_ndr_cohort.label if peak_ndr_cohort is not None else valid_cohorts[0].label
        p_ndr = peak_ndr_val if peak_ndr_val is not None else shown_ndr
        subjects = [[p_cohort_label]]
        main_phrase = ph.cohort_expansion(len(valid_cohorts), latest_age, shown_ndr, p_cohort_label, p_ndr)
    elif first_dropoff >= main_share:
        verdict_code = "cliff_dropoff"
        direction = "down"
        # 标出首期流失最严重的队列
        worst_c = min(
            (c for c in valid_cohorts if c.max_horizon >= 1),
            key=lambda c: (
                c.users_by_age.get(1, Fraction(0)) / c.users_by_age[0]
                if users_col
                else c.rev_by_age.get(1, Fraction(0)) / c.rev_by_age[0]
            ),
            default=valid_cohorts[0],
        )
        subjects = [[worst_c.label]]
        main_phrase = ph.cohort_cliff(len(valid_cohorts), r1, first_dropoff, rk, latest_age)
    elif rk >= concentration:
        verdict_code = "stable"
        direction = None
        subjects = []
        main_phrase = ph.cohort_stable(len(valid_cohorts), r1, rk, latest_age)
    else:
        verdict_code = "gradual_decay"
        direction = "down"
        subjects = []
        main_phrase = ph.cohort_gradual(len(valid_cohorts), r1, rk, latest_age)

    # 组装留存矩阵表（含各队列行 + 加权平均曲线行；若同时传 users 与 revenue，另附加权 NDR 行与 latest_ndr 列）
    age_cols = [f"p{k}" for k in range(0, max_age + 1)]
    extra_cols = ["base_revenue", "latest_ndr"] if (has_revenue and users_col) else (["latest_ndr"] if has_revenue else [])
    columns = ["cohort_name", "row_type", "base_size", *age_cols, *extra_cols]
    labels_map: dict[str, str] = {
        "cohort_name": column_label(env, snap, cohort_col),
        "row_type": "行类型",
        "base_size": "初始规模" if users_col else "初始金额",
        **{f"p{k}": f"第 {k} 期留存率" for k in range(0, max_age + 1)},
    }
    if "base_revenue" in extra_cols:
        labels_map["base_revenue"] = "初始金额"
    if "latest_ndr" in extra_cols:
        labels_map["latest_ndr"] = "最新期 NDR"

    formats_map: dict[str, str] = {col: CONV_PCT for col in age_cols}
    if "latest_ndr" in extra_cols:
        formats_map["latest_ndr"] = CONV_PCT

    rows: list[list[Any]] = []
    for c in valid_cohorts:
        base_primary = c.users_by_age[0] if users_col else c.rev_by_age[0]
        rate_cells: list[str | None] = []
        for k in range(0, max_age + 1):
            if k > c.max_horizon:
                rate_cells.append(None)
            elif k == 0:
                rate_cells.append(canon(Fraction(1)))
            else:
                val_k = c.users_by_age.get(k, Fraction(0)) if users_col else c.rev_by_age.get(k, Fraction(0))
                rate_cells.append(canon(val_k / base_primary))

        tail_cells: list[str | None] = []
        if "base_revenue" in extra_cols:
            r0 = c.rev_by_age.get(0)
            tail_cells.append(canon(r0) if r0 is not None else None)
        if "latest_ndr" in extra_cols:
            r0 = c.rev_by_age.get(0)
            c_last_k = min(c.max_horizon, max_age)
            if r0 is not None and r0 > 0 and c_last_k >= 1:
                tail_cells.append(canon(c.rev_by_age.get(c_last_k, Fraction(0)) / r0))
            elif r0 is not None and r0 > 0 and c_last_k == 0:
                tail_cells.append(canon(Fraction(1)))
            else:
                tail_cells.append(None)

        rows.append([c.label, "队列", canon(base_primary), *rate_cells, *tail_cells])

    # 加权平均留存曲线行
    total_base_primary = sum(
        (c.users_by_age[0] if users_col else c.rev_by_age[0] for c in valid_cohorts),
        Fraction(0),
    )
    weighted_cells = [canon(primary_curve[k]) if k in primary_curve else None for k in range(0, max_age + 1)]
    weighted_tail: list[str | None] = []
    if "base_revenue" in extra_cols:
        total_r0 = sum((c.rev_by_age.get(0, Fraction(0)) for c in valid_cohorts), Fraction(0))
        weighted_tail.append(canon(total_r0))
    if "latest_ndr" in extra_cols:
        weighted_tail.append(canon(latest_ndr_val) if latest_ndr_val is not None else None)
    rows.append(["加权平均", "加权留存曲线", canon(total_base_primary), *weighted_cells, *weighted_tail])

    if has_revenue and users_col and weighted_ndr:
        total_r0 = sum((c.rev_by_age.get(0, Fraction(0)) for c in valid_cohorts), Fraction(0))
        ndr_cells = [canon(weighted_ndr[k]) if k in weighted_ndr else None for k in range(0, max_age + 1)]
        ndr_tail: list[str | None] = [canon(total_r0), canon(latest_ndr_val) if latest_ndr_val is not None else None]
        rows.append(["加权 NDR", "净金额留存曲线", canon(total_r0), *ndr_cells, *ndr_tail])

    table = {
        "columns": columns,
        "labels": labels_map,
        "rows": rows,
        "column_types": column_types(columns, texts=("cohort_name", "row_type")),
    }

    values_out: dict[str, Any] = {
        "cohort_count": str(len(valid_cohorts)),
        "max_age": str(latest_age),
        "total_base_size": canon(total_base_primary),
        "period_1_retention": canon(r1),
        "first_dropoff": canon(first_dropoff),
        "latest_retention": canon(rk),
    }
    named_formats: dict[str, str] = {
        "period_1_retention": CONV_PCT,
        "first_dropoff": CONV_PCT,
        "latest_retention": CONV_PCT,
    }
    for k in range(1, min(latest_age, 12) + 1):
        if k in primary_curve:
            key_k = f"weighted_p{k}"
            values_out[key_k] = canon(primary_curve[k])
            named_formats[key_k] = CONV_PCT

    if has_revenue and latest_ndr_val is not None:
        values_out["latest_ndr"] = canon(latest_ndr_val)
        named_formats["latest_ndr"] = CONV_PCT
    if has_revenue and peak_ndr_val is not None and peak_ndr_cohort is not None:
        values_out["peak_ndr"] = canon(peak_ndr_val)
        values_out["peak_ndr_cohort"] = peak_ndr_cohort.label
        named_formats["peak_ndr"] = CONV_PCT

    phrase = ph.with_caveats(main_phrase, caveats)
    return build(
        env,
        params,
        used,
        table=table,
        values=values_out,
        verdict={"code": verdict_code, "subjects": subjects, "direction": direction},
        criterion=criterion,
        phrase=phrase,
        caveats=caveats,
        formats=formats_map,
        named=named_formats,
    )


__all__ = ["cohort", "refusal_basis"]
