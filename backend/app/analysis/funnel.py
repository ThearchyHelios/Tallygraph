"""多步转化漏斗与瓶颈诊断算子（funnel）：计算逐步转化率、整体转化率、最大流失瓶颈环节，并在分组对比时对最大瓶颈步做双比例统计检验。

设计要点：
- 输入步骤列 `step` 与人数/次数列 `measure`（兼容 `users` 别名），可选显式步骤顺序 `steps: list[str]`（省略时按查询结果首次出现顺序）；
- 计算每一步相对上一步的单步转化率、单步流失率、相对首步的累计转化率及 Wilson 95% 置信区间，定位单步流失率最高的瓶颈环节；
- 当传入分组对比列 `segment`（至少 2 组）时，自动聚焦最大瓶颈步，对各组转化率做两两双比例检验：
  - 2×2 表最小期望频数小于 `min_expected` 时采用 Fisher 精确检验，否则采用合并比例 z 检验；
  - 超过 2 组时按 Holm 逐步校正多重比较 p 值，同时给出基于两边 Wilson 区间的 Newcombe 混合 score 差值置信区间，
    判断组间瓶颈差距是否统计上「站得住」。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from typing import Any

from app.analysis import phrases as ph
from app.analysis import stats
from app.analysis.common import Env, build, column_label, column_types, label_for, need, refuse
from app.analysis.contract import CONV_PCT, CONV_POINTS, CallError
from app.analysis.inputs import as_list, hashable, same_value
from app.analysis.numbers import canon

USED_PLAIN = ("concentration", "min_denominator", "table_top_k")
USED_SEGMENT = ("concentration", "differ_alpha", "min_expected", "min_denominator", "table_top_k")


def refusal_basis(has_segment: bool, settings: Mapping[str, Any]) -> tuple[list[str], str]:
    used = list(USED_SEGMENT if has_segment else USED_PLAIN)
    return used, ph.criterion_funnel(settings, segmented=has_segment)


@dataclass(frozen=True)
class _Transition:
    idx: int                  # 1..m-1
    from_step: str
    to_step: str
    from_count: Fraction
    to_count: Fraction
    step_rate: Fraction
    dropoff_count: Fraction
    dropoff_rate: Fraction
    cum_rate: Fraction
    wilson_low: float | None
    wilson_high: float | None


@dataclass
class _PairCheck:
    seg_a: str
    seg_b: str
    x_a: int
    n_a: int
    rate_a: Fraction
    x_b: int
    n_b: int
    rate_b: Fraction
    diff: Fraction
    ci_low: float | None
    ci_high: float | None
    p_raw: float | None
    p_adj: float | None = None
    exact: bool = False
    untestable_reason: str | None = None


def _as_binom_pair(to_val: Fraction, from_val: Fraction) -> tuple[int, int] | None:
    if from_val <= 0 or to_val < 0 or to_val > from_val:
        return None
    if from_val.denominator != 1 or to_val.denominator != 1:
        return None
    return int(to_val), int(from_val)


def funnel(raw: Mapping[str, Any], env: Env) -> dict[str, Any]:
    snap = env.inputs.snap(need(raw, "query", "查询编号（query）"), "查询结果")
    step_col = snap.column(need(raw, "step", "步骤列（step）"), "步骤列")
    m_raw = raw.get("measure") if raw.get("measure") is not None else raw.get("users")
    if m_raw is None:
        raise CallError("missing_param", "没写漏斗计数列（measure 或 users）")
    m_col = snap.column(m_raw, "漏斗计数列")

    seg_raw = raw.get("segment")
    seg_col = snap.column(seg_raw, "分组对比列（segment）") if seg_raw is not None else None
    if seg_col is not None and seg_col.lower() == step_col.lower():
        raise CallError("duplicate_column", f"分组对比列与步骤列不能是同一列「{step_col}」")
    if m_col.lower() in {step_col.lower(), *( [seg_col.lower()] if seg_col else [] )}:
        raise CallError("duplicate_column", f"计数列「{m_col}」不能与步骤列或分组列重名")

    explicit_steps_raw = as_list(raw.get("steps"))
    if explicit_steps_raw and len(explicit_steps_raw) < 2:
        raise CallError("too_few_steps", "显式指定的步骤列表（steps）至少要有 2 个步骤")

    used_cols = [step_col, *([seg_col] if seg_col else []), m_col]
    env.inputs.use(snap, "data", used_cols)

    has_segment = seg_col is not None
    label = label_for(env, raw.get("label"), snap, m_col, default="漏斗转化")
    params: dict[str, Any] = {
        "query": snap.ref,
        "step": step_col,
        "measure": m_col,
        **({"steps": [str(s).strip() for s in explicit_steps_raw]} if explicit_steps_raw else {}),
        **({"segment": seg_col} if seg_col else {}),
        "label": ph.clean_label(raw.get("label")) or None,
    }
    used, criterion = refusal_basis(has_segment, env.settings)
    caveats: list[dict[str, str]] = []

    if snap.truncated:
        return refuse(
            env,
            params,
            used,
            "truncated",
            "查询结果已截断，不能完整诊断多步转化漏斗",
            criterion=criterion,
            caveats=caveats,
        )

    s_idx = snap.index(step_col)
    g_idx = snap.index(seg_col) if seg_col else None

    seen_keys: set[tuple[Any, ...]] = set()
    observed_steps_order: list[tuple[Any, str]] = []
    observed_step_keys: set[Any] = set()
    observed_segs_order: list[tuple[Any, str]] = []
    observed_seg_keys: set[Any] = set()
    counts: dict[tuple[Any, Any], Fraction] = {}
    null_rows = 0

    for r_idx, row in enumerate(snap.rows):
        raw_step = row[s_idx] if s_idx < len(row) else None
        if raw_step is None:
            continue
        raw_seg = (row[g_idx] if g_idx < len(row) else None) if g_idx is not None else "__all__"
        if g_idx is not None and raw_seg is None:
            continue

        sk = hashable(raw_step)
        gk = hashable(raw_seg)
        dup_key = (gk, sk) if has_segment else (sk,)
        if dup_key in seen_keys:
            cols_desc = f"{column_label(env, snap, seg_col)}、{column_label(env, snap, step_col)}" if seg_col else column_label(env, snap, step_col)
            raise CallError(
                "duplicate_rows",
                f"{snap.ref} 里同一步骤存在重复行：请先在 SQL 里按 {cols_desc} 汇总到每步一行",
            )
        seen_keys.add(dup_key)

        val = snap.number(r_idx, m_col, "漏斗计数列")
        if val is None:
            null_rows += 1
            continue
        if val < 0:
            return refuse(
                env,
                params,
                used,
                "non_positive",
                f"步骤「{ph.key_text([raw_step])}」出现负数（{val}），无法计算漏斗转化率",
                criterion=criterion,
                caveats=caveats,
            )

        if sk not in observed_step_keys:
            observed_step_keys.add(sk)
            observed_steps_order.append((sk, ph.key_text([raw_step])))
        if has_segment and gk not in observed_seg_keys:
            observed_seg_keys.add(gk)
            observed_segs_order.append((gk, ph.key_text([raw_seg])))

        counts[(gk, sk)] = val

    if null_rows > 0:
        caveats.append(ph.caveat("null_values", f"有 {null_rows} 行漏斗计数为空，已跳过"))

    # 解析步骤顺序
    if explicit_steps_raw:
        ordered_steps: list[tuple[Any, str]] = []
        used_sk: set[Any] = set()
        for wanted in explicit_steps_raw:
            hit = next(((sk, sl) for sk, sl in observed_steps_order if same_value(sk, wanted) or same_value(sl, wanted)), None)
            if hit is None:
                raise CallError(
                    "unknown_group",
                    f"{snap.ref} 的步骤列「{step_col}」里没有步骤「{wanted}」",
                    reason=f"数据里缺少漏斗步骤「{wanted}」",
                )
            if hit[0] in used_sk:
                raise CallError("duplicate_step", f"steps 参数里重复写了步骤「{wanted}」")
            used_sk.add(hit[0])
            ordered_steps.append(hit)
    else:
        ordered_steps = observed_steps_order

    if len(ordered_steps) < 2:
        return refuse(
            env,
            params,
            used,
            "too_few_segments",
            f"有效漏斗步骤不足 2 步（当前 {len(ordered_steps)} 步），无法计算步骤转化与流失",
            criterion=criterion,
            caveats=caveats,
        )

    if has_segment and len(observed_segs_order) < 2:
        raise CallError(
            "too_few_groups",
            f"{snap.ref} 的分组列「{seg_col}」只有 {len(observed_segs_order)} 个有效分组：分组漏斗对比至少需要 2 组",
            reason=f"分组列「{seg_col}」不足 2 组，无法对比组间漏斗差异",
        )

    # 汇总整体各步人数
    if has_segment:
        step_totals = [
            sum((counts.get((gk, sk), Fraction(0)) for gk, _ in observed_segs_order), Fraction(0))
            for sk, _ in ordered_steps
        ]
    else:
        step_totals = [counts.get((hashable("__all__"), sk), Fraction(0)) for sk, _ in ordered_steps]

    n0 = step_totals[0]
    if n0 <= 0:
        return refuse(
            env,
            params,
            used,
            "zero_base",
            f"漏斗首步「{ordered_steps[0][1]}」人数为 0，无法计算整体与逐步转化率",
            criterion=criterion,
            caveats=caveats,
        )

    min_denom = int(env.settings["min_denominator"])
    if n0 < min_denom:
        caveats.append(
            ph.caveat(
                "small_denominator",
                ph.small_denominator_text([ordered_steps[0][1]], column_label(env, snap, m_col), min_denom),
            )
        )

    overall_rate = step_totals[-1] / n0
    transitions: list[_Transition] = []
    for i in range(1, len(ordered_steps)):
        prev_c = step_totals[i - 1]
        curr_c = step_totals[i]
        s_rate = (curr_c / prev_c) if prev_c > 0 else Fraction(0)
        d_count = prev_c - curr_c
        d_rate = (Fraction(1) - s_rate) if prev_c > 0 else Fraction(0)
        c_rate = curr_c / n0
        bp = _as_binom_pair(curr_c, prev_c)
        w_ci = stats.wilson(bp[0], bp[1], places=None) if bp is not None else None
        transitions.append(
            _Transition(
                idx=i,
                from_step=ordered_steps[i - 1][1],
                to_step=ordered_steps[i][1],
                from_count=prev_c,
                to_count=curr_c,
                step_rate=s_rate,
                dropoff_count=d_count,
                dropoff_rate=d_rate,
                cum_rate=c_rate,
                wilson_low=w_ci[0] if w_ci else None,
                wilson_high=w_ci[1] if w_ci else None,
            )
        )

    # 最大流失瓶颈环节：按单步流失率降序，并列时按绝对流失量降序、步骤靠前优先
    bottleneck = max(transitions, key=lambda t: (t.dropoff_rate, t.dropoff_count, -t.idx))
    min_conv_t = min(transitions, key=lambda t: (t.step_rate, -t.dropoff_count, t.idx))
    concentration = env.threshold("concentration")
    smooth_dropoff_cap = Fraction(1) - concentration  # 默认 1 - 0.8 = 20%

    if not has_segment:
        is_smooth = bottleneck.dropoff_rate <= smooth_dropoff_cap and all(t.from_count > 0 for t in transitions)
        if is_smooth:
            verdict_code = "smooth"
            subjects: list[list[str]] = []
            direction: str | None = None
            main_phrase = ph.funnel_smooth(
                len(ordered_steps), overall_rate, min_conv_t.from_step, min_conv_t.to_step, min_conv_t.step_rate
            )
        else:
            verdict_code = "bottleneck"
            subjects = [[bottleneck.from_step, bottleneck.to_step]]
            direction = "down"
            main_phrase = ph.funnel_bottleneck(
                len(ordered_steps),
                overall_rate,
                bottleneck.from_step,
                bottleneck.to_step,
                bottleneck.step_rate,
                max(Fraction(0), bottleneck.dropoff_rate),
            )

        columns = [
            "step_index",
            "step_name",
            "count",
            "step_conversion",
            "dropoff_count",
            "dropoff_rate",
            "overall_conversion",
            "ci_low",
            "ci_high",
        ]
        labels_map = {
            "step_index": "步骤序号",
            "step_name": column_label(env, snap, step_col),
            "count": label,
            "step_conversion": "单步转化率",
            "dropoff_count": "本步流失量",
            "dropoff_rate": "单步流失率",
            "overall_conversion": "累计转化率",
            "ci_low": "单步转化下界",
            "ci_high": "单步转化上界",
        }
        rows: list[list[Any]] = [
            [
                "1",
                ordered_steps[0][1],
                canon(n0),
                canon(Fraction(1)),
                canon(Fraction(0)),
                canon(Fraction(0)),
                canon(Fraction(1)),
                None,
                None,
            ]
        ]
        for t in transitions:
            rows.append(
                [
                    str(t.idx + 1),
                    t.to_step,
                    canon(t.to_count),
                    canon(t.step_rate),
                    canon(t.dropoff_count),
                    canon(max(Fraction(0), t.dropoff_rate)),
                    canon(t.cum_rate),
                    canon(round(t.wilson_low, 6)) if t.wilson_low is not None else None,
                    canon(round(t.wilson_high, 6)) if t.wilson_high is not None else None,
                ]
            )
        formats_map = {
            "step_conversion": CONV_PCT,
            "dropoff_rate": CONV_PCT,
            "overall_conversion": CONV_PCT,
            "ci_low": CONV_PCT,
            "ci_high": CONV_PCT,
        }
        table = {
            "columns": columns,
            "labels": labels_map,
            "rows": rows,
            "column_types": column_types(columns, texts=("step_name",)),
        }
        values_out: dict[str, Any] = {
            "step_count": str(len(ordered_steps)),
            "entry_count": canon(n0),
            "final_count": canon(step_totals[-1]),
            "overall_conversion": canon(overall_rate),
            "bottleneck_from": bottleneck.from_step,
            "bottleneck_to": bottleneck.to_step,
            "bottleneck_conversion": canon(bottleneck.step_rate),
            "bottleneck_dropoff": canon(max(Fraction(0), bottleneck.dropoff_rate)),
            "bottleneck_lost": canon(bottleneck.dropoff_count),
        }
        named_formats = {
            "overall_conversion": CONV_PCT,
            "bottleneck_conversion": CONV_PCT,
            "bottleneck_dropoff": CONV_PCT,
        }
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

    # 分组对比模式：对最大流失瓶颈环节（b_idx: from_step -> to_step）执行双比例 Wilson/Newcombe + z/Fisher 检验
    b_idx = bottleneck.idx
    sk_from = ordered_steps[b_idx - 1][0]
    sk_to = ordered_steps[b_idx][0]
    min_exp = int(env.settings["min_expected"])
    alpha = float(env.threshold("differ_alpha"))

    pair_checks: list[_PairCheck] = []
    used_exact = False
    untested_reasons: list[str] = []

    for (gk_a, gl_a), (gk_b, gl_b) in combinations(observed_segs_order, 2):
        from_a = counts.get((gk_a, sk_from), Fraction(0))
        to_a = counts.get((gk_a, sk_to), Fraction(0))
        from_b = counts.get((gk_b, sk_from), Fraction(0))
        to_b = counts.get((gk_b, sk_to), Fraction(0))

        bp_a = _as_binom_pair(to_a, from_a)
        bp_b = _as_binom_pair(to_b, from_b)
        if bp_a is None or bp_b is None:
            reason_str = (
                f"{gl_a if bp_a is None else gl_b}在「{bottleneck.from_step}」步样本为 0 或上下步人数不满足二项比例"
            )
            untested_reasons.append(reason_str)
            r_a = (to_a / from_a) if from_a > 0 else Fraction(0)
            r_b = (to_b / from_b) if from_b > 0 else Fraction(0)
            pair_checks.append(
                _PairCheck(
                    seg_a=gl_a,
                    seg_b=gl_b,
                    x_a=int(to_a) if to_a.denominator == 1 else 0,
                    n_a=int(from_a) if from_a.denominator == 1 else 0,
                    rate_a=r_a,
                    x_b=int(to_b) if to_b.denominator == 1 else 0,
                    rate_b=r_b,
                    diff=r_a - r_b,
                    ci_low=None,
                    ci_high=None,
                    p_raw=None,
                    untestable_reason=reason_str,
                )
            )
            continue

        xa, na = bp_a
        xb, nb = bp_b
        ra = Fraction(xa, na)
        rb = Fraction(xb, nb)
        ci = stats.newcombe(xa, na, xb, nb)
        if stats.min_expected(xa, na, xb, nb) < min_exp:
            p_val = stats.fisher_exact(xa, na - xa, xb, nb - xb)
            is_exact = True
            used_exact = True
        else:
            pz = stats.pooled_z(xa, na, xb, nb)
            p_val = pz[1] if pz is not None else None
            is_exact = False
        pair_checks.append(
            _PairCheck(
                seg_a=gl_a,
                seg_b=gl_b,
                x_a=xa,
                n_a=na,
                rate_a=ra,
                x_b=xb,
                n_b=nb,
                rate_b=rb,
                diff=ra - rb,
                ci_low=ci[0] if ci else None,
                ci_high=ci[1] if ci else None,
                p_raw=p_val,
                exact=is_exact,
            )
        )

    adjusted = stats.holm([pc.p_raw for pc in pair_checks])
    for pc, p_adj in zip(pair_checks, adjusted):
        pc.p_adj = p_adj

    tested = [pc for pc in pair_checks if pc.p_adj is not None]
    if not tested:
        return refuse(
            env,
            params,
            used,
            "untestable",
            f"在瓶颈步「{bottleneck.from_step} → {bottleneck.to_step}」各分组样本均不满足双比例检验条件",
            criterion=criterion,
            caveats=caveats,
        )

    if used_exact:
        caveats.append(ph.caveat("small_sample", ph.small_sample_rate_text(min_exp)))
    if len(tested) > 1:
        caveats.append(ph.caveat("multiple_comparisons", ph.multiple_text(len(tested))))
    if untested_reasons:
        caveats.append(ph.caveat("untested", ph.untested_pairs_text(len(untested_reasons), untested_reasons)))

    sig_pairs = [pc for pc in tested if pc.p_adj is not None and pc.p_adj < alpha]
    if sig_pairs:
        focal = max(sig_pairs, key=lambda pc: (abs(pc.diff), -(pc.p_adj or 1.0)))
        stands = True
        verdict_code = "segment_bottleneck"
    else:
        focal = max(tested, key=lambda pc: (abs(pc.diff), -(pc.p_adj or 1.0)))
        stands = False
        verdict_code = "smooth" if bottleneck.dropoff_rate <= smooth_dropoff_cap else "bottleneck"

    if focal.rate_a >= focal.rate_b:
        high_seg, high_rate, low_seg, low_rate = focal.seg_a, focal.rate_a, focal.seg_b, focal.rate_b
    else:
        high_seg, high_rate, low_seg, low_rate = focal.seg_b, focal.rate_b, focal.seg_a, focal.rate_a

    if verdict_code == "segment_bottleneck":
        subjects = [[bottleneck.from_step, bottleneck.to_step], [low_seg]]
        direction = "down"
    elif verdict_code == "bottleneck":
        subjects = [[bottleneck.from_step, bottleneck.to_step]]
        direction = "down"
    else:
        subjects = []
        direction = None

    main_phrase = ph.funnel_segment_bottleneck(
        len(ordered_steps),
        overall_rate,
        bottleneck.from_step,
        bottleneck.to_step,
        bottleneck.step_rate,
        high_seg,
        high_rate,
        low_seg,
        low_rate,
        stands,
    )

    # 分组漏斗明细表：每个分组 × 每个步骤一行，列出单步转化率、累计转化率与 Wilson 区间
    assert seg_col is not None
    columns = [
        "segment_name",
        "step_index",
        "step_name",
        "count",
        "step_conversion",
        "dropoff_rate",
        "overall_conversion",
        "ci_low",
        "ci_high",
    ]
    labels_map = {
        "segment_name": column_label(env, snap, seg_col),
        "step_index": "步骤序号",
        "step_name": column_label(env, snap, step_col),
        "count": label,
        "step_conversion": "单步转化率",
        "dropoff_rate": "单步流失率",
        "overall_conversion": "累计转化率",
        "ci_low": "单步转化下界",
        "ci_high": "单步转化上界",
    }
    rows = []
    for gk, gl in observed_segs_order:
        seg_n0 = counts.get((gk, ordered_steps[0][0]), Fraction(0))
        for i, (sk, sl) in enumerate(ordered_steps):
            c_curr = counts.get((gk, sk), Fraction(0))
            if i == 0:
                s_conv: Fraction | None = Fraction(1) if seg_n0 > 0 else None
                d_rate: Fraction | None = Fraction(0) if seg_n0 > 0 else None
                w_ci = None
            else:
                c_prev = counts.get((gk, ordered_steps[i - 1][0]), Fraction(0))
                s_conv = (c_curr / c_prev) if c_prev > 0 else None
                d_rate = max(Fraction(0), Fraction(1) - s_conv) if s_conv is not None else None
                bp = _as_binom_pair(c_curr, c_prev)
                w_ci = stats.wilson(bp[0], bp[1], places=None) if bp is not None else None
            o_conv = (c_curr / seg_n0) if seg_n0 > 0 else None
            rows.append(
                [
                    gl,
                    str(i + 1),
                    sl,
                    canon(c_curr),
                    canon(s_conv),
                    canon(d_rate),
                    canon(o_conv),
                    canon(round(w_ci[0], 6)) if w_ci else None,
                    canon(round(w_ci[1], 6)) if w_ci else None,
                ]
            )

    formats_map = {
        "step_conversion": CONV_PCT,
        "dropoff_rate": CONV_PCT,
        "overall_conversion": CONV_PCT,
        "ci_low": CONV_PCT,
        "ci_high": CONV_PCT,
    }
    table = {
        "columns": columns,
        "labels": labels_map,
        "rows": rows,
        "column_types": column_types(columns, texts=("segment_name", "step_name")),
    }

    gap_val = high_rate - low_rate
    # 若 high_seg 是 focal.seg_a，Newcombe 区间方向一致；否则取反
    if focal.seg_a == high_seg:
        gap_lo, gap_hi = focal.ci_low, focal.ci_high
    else:
        gap_lo = (-focal.ci_high) if focal.ci_high is not None else None
        gap_hi = (-focal.ci_low) if focal.ci_low is not None else None

    values_out = {
        "step_count": str(len(ordered_steps)),
        "segment_count": str(len(observed_segs_order)),
        "entry_count": canon(n0),
        "final_count": canon(step_totals[-1]),
        "overall_conversion": canon(overall_rate),
        "bottleneck_from": bottleneck.from_step,
        "bottleneck_to": bottleneck.to_step,
        "bottleneck_conversion": canon(bottleneck.step_rate),
        "bottleneck_dropoff": canon(max(Fraction(0), bottleneck.dropoff_rate)),
        "high_segment": high_seg,
        "high_segment_rate": canon(high_rate),
        "low_segment": low_seg,
        "low_segment_rate": canon(low_rate),
        "segment_gap": canon(gap_val),
        "segment_gap_ci_low": canon(round(gap_lo, 6)) if gap_lo is not None else None,
        "segment_gap_ci_high": canon(round(gap_hi, 6)) if gap_hi is not None else None,
        "p_value": canon(round(focal.p_adj, 6)) if focal.p_adj is not None else None,
        "test_method": "fisher_exact" if focal.exact else "pooled_z",
    }
    named_formats = {
        "overall_conversion": CONV_PCT,
        "bottleneck_conversion": CONV_PCT,
        "bottleneck_dropoff": CONV_PCT,
        "high_segment_rate": CONV_PCT,
        "low_segment_rate": CONV_PCT,
        "segment_gap": CONV_POINTS,
    }
    if gap_lo is not None:
        named_formats["segment_gap_ci_low"] = CONV_POINTS
    if gap_hi is not None:
        named_formats["segment_gap_ci_high"] = CONV_POINTS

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


__all__ = ["funnel", "refusal_basis"]
