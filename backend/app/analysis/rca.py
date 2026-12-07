"""多维交叉自动根因定位算子（rca）：基于信息论 Adtributor（Jensen–Shannon 惊奇度 × 解释力 EP）与 1～3 阶层次立方体剪枝。

设计要点：
- 支持三种输入形态：
  1. 单份查询 + 期次列：`query` + `period` + `base` + `target` + `measure` + `dimensions`；
  2. 单份查询 + 基期/本期两列：`query` + `measure`（或 `base_measure`）+ `target_measure` + `dimensions`；
  3. 两份查询：`base_query` + `target_query` + `measure`（可选 `target_measure`）+ `dimensions`。
- 接收 `2..10` 个候选维度列 `dimensions`，自动遍历 1 维、2 维、3 维交叉立方体（Cuboid），精确有理数计算解释力
  `EP = delta_slice / delta_total`，结合基期预期分布与本期实际分布的 Jensen–Shannon 散度惊奇度 `Surprise`，
  按 `Score = EP × Surprise` 排序定位核心异动切片。
- 层次立方体剪枝（Hierarchical Cube Pruning）：
  - 若高阶子切片与父切片覆盖完全相同的底层单元，或父切片已占主导且子切片无额外分布突变惊奇度（冗余细化），剪除子切片、保留精炼父切片；
  - 若高阶子切片在显著更小的基数上集中了父切片的主要异动且惊奇度显著更高，标记粗粒度父切片被精确定位取代（superseded）。
- 自动检测内部反向抵消（`offset`）与单维汇总掩盖、交叉拆解显露反向异动的辛普森效应（`simpson`）。
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from typing import Any

from app.analysis import phrases as ph
from app.analysis.common import (
    Env,
    build,
    closes,
    column_label,
    column_types,
    label_for,
    need,
    refuse,
    sign_word,
)
from app.analysis.contract import CONV_PCT, CallError
from app.analysis.inputs import Snap, as_list, hashable, same_value
from app.analysis.numbers import canon

USED = ("main_share", "concentration", "offset_ratio", "flat_pct", "table_top_k")
COLUMNS = (
    "order",
    "dimensions",
    "slice",
    "base",
    "target",
    "delta",
    "pct_change",
    "ep",
    "surprise",
    "score",
    "status",
)
TABLE_LABELS = {
    "order": "维度阶数",
    "dimensions": "维度组合",
    "slice": "异动切片",
    "base": "基期",
    "target": "本期",
    "delta": "变化量",
    "pct_change": "变化率",
    "ep": "解释力",
    "surprise": "惊奇度",
    "score": "根因得分",
    "status": "剪枝状态",
}
TEXT_COLUMNS = ("dimensions", "slice", "status")
MIN_DIMS = 2
MAX_DIMS = 10
MAX_CUBE_ORDER = 3


def refusal_basis(settings: Mapping[str, Any], *, max_order: int = MAX_CUBE_ORDER, summed: bool = True) -> tuple[list[str], str]:
    return list(USED), ph.criterion_rca(settings, max_order=max_order, summed=summed)


@dataclass(frozen=True)
class _FinestCell:
    idx: int
    key: tuple[Any, ...]
    base: Fraction
    target: Fraction

    @property
    def delta(self) -> Fraction:
        return self.target - self.base


@dataclass
class _CandidateSlice:
    dim_indices: tuple[int, ...]
    dim_cols: tuple[str, ...]
    dim_labels: tuple[str, ...]
    key: tuple[Any, ...]
    cells: frozenset[int]
    base: Fraction
    target: Fraction
    delta: Fraction
    pct_change: Fraction | None
    ep: Fraction
    surprise: float
    score: float
    pruned: bool = False
    superseded: bool = False

    @property
    def order(self) -> int:
        return len(self.dim_indices)

    @property
    def dims_label(self) -> str:
        return ph.RCA_SLICE_JOIN.join(self.dim_labels)

    @property
    def slice_label(self) -> str:
        return ph.slice_text(self.key)

    @property
    def subject_tokens(self) -> list[str]:
        return [ph.key_text([v]) for v in self.key]

    @property
    def status_label(self) -> str:
        if self.pruned:
            return "冗余剪除"
        if self.superseded:
            return "下钻取代"
        return "保留"


def _js_element_surprise(p: float, q: float) -> float:
    """单个切片在预期分布 p 与实际分布 q 下的 Jensen–Shannon 散度分量（以 2 为底，范围 0..0.5）。"""
    if p <= 0.0 and q <= 0.0:
        return 0.0
    m = 0.5 * (p + q)
    if m <= 0.0:
        return 0.0
    term_p = p * math.log2(p / m) if p > 0.0 else 0.0
    term_q = q * math.log2(q / m) if q > 0.0 else 0.0
    val = 0.5 * (term_p + term_q)
    return max(0.0, val)


def _resolve_dimensions(snap: Snap, raw_dims: list[Any], forbidden: set[str], role_prefix: str = "") -> list[str]:
    if not (MIN_DIMS <= len(raw_dims) <= MAX_DIMS):
        raise CallError(
            "bad_dimensions",
            f"多维根因扫描的候选维度列（dimensions）须为 {MIN_DIMS} 到 {MAX_DIMS} 列，当前给了 {len(raw_dims)} 列",
        )
    resolved: list[str] = []
    seen_lower: set[str] = set()
    forbidden_lower = {c.lower() for c in forbidden}
    for item in raw_dims:
        col = snap.column(item, f"{role_prefix}候选维度列")
        low = col.lower()
        if low in seen_lower:
            raise CallError("duplicate_dimension", f"候选维度列里重复写了「{col}」：每个维度列只写一次")
        if low in forbidden_lower:
            raise CallError("dimension_conflict", f"「{col}」已作为期次列或度量列使用，不能同时放进候选维度列")
        seen_lower.add(low)
        resolved.append(col)
    return resolved


def _measure_caveats(env: Env, snap: Snap, col: str) -> list[dict[str, str]]:
    kind, confirmed = env.facts.measure(snap, col)
    if kind == "ratio" and confirmed:
        raise CallError(
            "measure_kind",
            f"数据目录标明「{col}」是比率度量，不能按可加量直接求和做多维根因扫描：请改传可加的分子或金额/件数列",
        )
    tail = "按可加量汇总扫描各维切片贡献"
    if kind is None:
        return [ph.caveat("measure_unlabeled", ph.unlabeled_text(col, tail))]
    if not confirmed:
        return [ph.caveat("measure_unlabeled", ph.unconfirmed_text(col, kind, tail))]
    return []


def _extract_sides(
    raw: Mapping[str, Any],
    env: Env,
) -> tuple[
    Snap,
    list[str],
    list[str],
    str,
    dict[str, Any],
    list[_FinestCell],
    int,
    list[dict[str, str]],
    tuple[str, str] | None,
]:
    """解析三种输入形态，返回 (主快照, 维度列, 维度中文名, 指标中文名, 规范化params, 最细粒度单元列表, 空值计数, 附带说明, 拒算原因)。"""
    raw_dims = as_list(raw.get("dimensions") if raw.get("dimensions") is not None else raw.get("by"))
    if not raw_dims:
        raise CallError("missing_param", "没写候选维度列（dimensions）：请提供 2 到 10 个维度列名")

    has_two_queries = raw.get("base_query") is not None or raw.get("target_query") is not None
    caveats: list[dict[str, str]] = []
    null_cells = 0

    if has_two_queries:
        if raw.get("query") is not None:
            raise CallError("conflicting_params", "同时写了 query 与 base_query / target_query：单份查询和两份查询只选一种写法")
        b_snap = env.inputs.snap(need(raw, "base_query", "基期查询编号（base_query）"), "基期查询", role="base")
        t_snap = env.inputs.snap(need(raw, "target_query", "本期查询编号（target_query）"), "本期查询", role="target")
        m_base = b_snap.column(need(raw, "measure", "度量列（measure）"), "基期度量列")
        m_target_raw = raw.get("target_measure") or m_base
        m_target = t_snap.column(m_target_raw, "本期度量列")

        b_dims = _resolve_dimensions(b_snap, raw_dims, {m_base}, "基期")
        t_dims = _resolve_dimensions(t_snap, raw_dims, {m_target}, "本期")

        env.inputs.use(b_snap, "base", [*b_dims, m_base])
        env.inputs.use(t_snap, "target", [*t_dims, m_target])
        caveats.extend(_measure_caveats(env, b_snap, m_base))
        label = label_for(env, raw.get("label"), b_snap, m_base)
        dim_labels = [column_label(env, b_snap, c) for c in b_dims]
        user_label = ph.clean_label(raw.get("label")) or None
        params: dict[str, Any] = {
            "base_query": b_snap.ref,
            "target_query": t_snap.ref,
            "dimensions": b_dims,
            "measure": m_base,
            **({"target_measure": m_target} if raw.get("target_measure") else {}),
            "label": user_label,
        }
        if b_snap.truncated or t_snap.truncated:
            return b_snap, b_dims, dim_labels, label, params, [], 0, caveats, (
                "truncated",
                "查询结果已截断，不能做全量多维根因扫描",
            )

        base_acc: dict[tuple[Any, ...], Fraction] = {}
        target_acc: dict[tuple[Any, ...], Fraction] = {}
        b_idx = [b_snap.index(c) for c in b_dims]
        for r in range(len(b_snap.rows)):
            row = b_snap.rows[r]
            key = tuple(hashable(row[i] if i < len(row) else None) for i in b_idx)
            val = b_snap.number(r, m_base, "基期度量列")
            if val is None:
                null_cells += 1
                val = Fraction(0)
            base_acc[key] = base_acc.get(key, Fraction(0)) + val

        t_idx = [t_snap.index(c) for c in t_dims]
        for r in range(len(t_snap.rows)):
            row = t_snap.rows[r]
            key = tuple(hashable(row[i] if i < len(row) else None) for i in t_idx)
            val = t_snap.number(r, m_target, "本期度量列")
            if val is None:
                null_cells += 1
                val = Fraction(0)
            target_acc[key] = target_acc.get(key, Fraction(0)) + val

        all_keys = list(dict.fromkeys([*base_acc, *target_acc]))
        finest = [
            _FinestCell(i, k, base_acc.get(k, Fraction(0)), target_acc.get(k, Fraction(0)))
            for i, k in enumerate(all_keys)
        ]
        return b_snap, b_dims, dim_labels, label, params, finest, null_cells, caveats, None

    snap = env.inputs.snap(need(raw, "query", "查询编号（query）"), "查询结果")
    has_dual_cols = raw.get("period") is None and raw.get("target_measure") is not None

    if has_dual_cols:
        base_col_raw = raw.get("base_measure") or raw.get("measure")
        if base_col_raw is None:
            raise CallError("missing_param", "单份查询双列模式下须提供 measure（或 base_measure）与 target_measure")
        m_base = snap.column(base_col_raw, "基期度量列")
        m_target = snap.column(need(raw, "target_measure", "本期度量列（target_measure）"), "本期度量列")
        if m_base.lower() == m_target.lower():
            raise CallError("same_column", f"基期度量列与本期度量列不能是同一列「{m_base}」")
        dims = _resolve_dimensions(snap, raw_dims, {m_base, m_target})
        env.inputs.use(snap, "data", [*dims, m_base, m_target])
        caveats.extend(_measure_caveats(env, snap, m_base))
        label = label_for(env, raw.get("label"), snap, m_base)
        dim_labels = [column_label(env, snap, c) for c in dims]
        user_label = ph.clean_label(raw.get("label")) or None
        params = {
            "query": snap.ref,
            "dimensions": dims,
            "measure": m_base,
            "target_measure": m_target,
            "label": user_label,
        }
        if snap.truncated:
            return snap, dims, dim_labels, label, params, [], 0, caveats, (
                "truncated",
                "查询结果已截断，不能做全量多维根因扫描",
            )
        base_acc = {}
        target_acc = {}
        d_idx = [snap.index(c) for c in dims]
        for r in range(len(snap.rows)):
            row = snap.rows[r]
            key = tuple(hashable(row[i] if i < len(row) else None) for i in d_idx)
            vb = snap.number(r, m_base, "基期度量列")
            vt = snap.number(r, m_target, "本期度量列")
            if vb is None:
                null_cells += 1
                vb = Fraction(0)
            if vt is None:
                null_cells += 1
                vt = Fraction(0)
            base_acc[key] = base_acc.get(key, Fraction(0)) + vb
            target_acc[key] = target_acc.get(key, Fraction(0)) + vt
        all_keys = list(dict.fromkeys([*base_acc, *target_acc]))
        finest = [
            _FinestCell(i, k, base_acc.get(k, Fraction(0)), target_acc.get(k, Fraction(0)))
            for i, k in enumerate(all_keys)
        ]
        return snap, dims, dim_labels, label, params, finest, null_cells, caveats, None

    # 单份查询 + 期次列 + base + target + measure
    period_col = snap.column(need(raw, "period", "期次列（period）"), "期次列")
    base_val = need(raw, "base", "基期值（base）")
    target_val = need(raw, "target", "本期值（target）")
    if same_value(base_val, target_val):
        raise CallError("same_period", f"基期和本期写了同一个期次「{base_val}」：请指定两个不同的期次")
    m_col = snap.column(need(raw, "measure", "度量列（measure）"), "度量列")
    dims = _resolve_dimensions(snap, raw_dims, {period_col, m_col})
    caveats.extend(_measure_caveats(env, snap, m_col))
    label = label_for(env, raw.get("label"), snap, m_col)
    dim_labels = [column_label(env, snap, c) for c in dims]
    user_label = ph.clean_label(raw.get("label")) or None
    params = {
        "query": snap.ref,
        "dimensions": dims,
        "period": period_col,
        "base": str(base_val).strip(),
        "target": str(target_val).strip(),
        "measure": m_col,
        "label": user_label,
    }

    p_idx = snap.index(period_col)
    base_rows: list[int] = []
    target_rows: list[int] = []
    for r, row in enumerate(snap.rows):
        cell_p = row[p_idx] if p_idx < len(row) else None
        if cell_p is None:
            continue
        if same_value(cell_p, base_val):
            base_rows.append(r)
        elif same_value(cell_p, target_val):
            target_rows.append(r)

    used_rows = sorted(set(base_rows) | set(target_rows))
    env.inputs.use(snap, "data", [period_col, *dims, m_col], used_rows if used_rows else None)

    if snap.truncated:
        return snap, dims, dim_labels, label, params, [], 0, caveats, (
            "truncated",
            "查询结果已截断，不能做全量多维根因扫描",
        )
    if not base_rows:
        raise CallError(
            "period_not_found",
            f"{snap.ref} 的「{period_col}」列里没有基期「{base_val}」",
            reason=f"数据里没有基期 {base_val}",
        )
    if not target_rows:
        raise CallError(
            "period_not_found",
            f"{snap.ref} 的「{period_col}」列里没有本期「{target_val}」",
            reason=f"数据里没有本期 {target_val}",
        )

    base_acc = {}
    target_acc = {}
    d_idx = [snap.index(c) for c in dims]
    for r in base_rows:
        row = snap.rows[r]
        key = tuple(hashable(row[i] if i < len(row) else None) for i in d_idx)
        val = snap.number(r, m_col, "度量列")
        if val is None:
            null_cells += 1
            val = Fraction(0)
        base_acc[key] = base_acc.get(key, Fraction(0)) + val
    for r in target_rows:
        row = snap.rows[r]
        key = tuple(hashable(row[i] if i < len(row) else None) for i in d_idx)
        val = snap.number(r, m_col, "度量列")
        if val is None:
            null_cells += 1
            val = Fraction(0)
        target_acc[key] = target_acc.get(key, Fraction(0)) + val

    all_keys = list(dict.fromkeys([*base_acc, *target_acc]))
    finest = [
        _FinestCell(i, k, base_acc.get(k, Fraction(0)), target_acc.get(k, Fraction(0)))
        for i, k in enumerate(all_keys)
    ]
    return snap, dims, dim_labels, label, params, finest, null_cells, caveats, None


def _read_headline(raw: Mapping[str, Any], env: Env) -> tuple[dict[str, str], Fraction, Any, Fraction, Any] | None:
    spec = raw.get("headline")
    if spec is None:
        return None
    if not isinstance(spec, Mapping) or not spec.get("base") or not spec.get("target"):
        raise CallError("bad_headline", "headline 须包含 base 和 target 两个单元格引用（如 Q1.r0.gmv）")
    sb, rb, cb, vb = env.inputs.cell(spec["base"], "headline_base", "基期总数（headline.base）")
    st, rt, ct, vt = env.inputs.cell(spec["target"], "headline_target", "本期总数（headline.target）")
    if vb is None:
        raise CallError("headline_empty", f"基期总数单元格 {spec['base']} 为空", reason=f"基期总数单元格（{spec['base']}）为空")
    if vt is None:
        raise CallError("headline_empty", f"本期总数单元格 {spec['target']} 为空", reason=f"本期总数单元格（{spec['target']}）为空")
    recorded = {"base": f"{sb.ref}.r{rb}.{cb}", "target": f"{st.ref}.r{rt}.{ct}"}
    return recorded, vb, sb.cell(rb, cb), vt, st.cell(rt, ct)


def _build_cuboid_slices(
    finest: Sequence[_FinestCell],
    dims: Sequence[str],
    dim_labels: Sequence[str],
    delta_total: Fraction,
    max_order: int,
) -> list[_CandidateSlice]:
    candidates: list[_CandidateSlice] = []
    n_dims = len(dims)
    for order in range(1, max_order + 1):
        for dim_idx_tuple in combinations(range(n_dims), order):
            grouped_b: dict[tuple[Any, ...], Fraction] = {}
            grouped_t: dict[tuple[Any, ...], Fraction] = {}
            grouped_cells: dict[tuple[Any, ...], list[int]] = {}
            for fc in finest:
                sub_key = tuple(fc.key[i] for i in dim_idx_tuple)
                grouped_b[sub_key] = grouped_b.get(sub_key, Fraction(0)) + fc.base
                grouped_t[sub_key] = grouped_t.get(sub_key, Fraction(0)) + fc.target
                grouped_cells.setdefault(sub_key, []).append(fc.idx)

            pos_b_sum = float(sum((v for v in grouped_b.values() if v > 0), Fraction(0)))
            pos_t_sum = float(sum((v for v in grouped_t.values() if v > 0), Fraction(0)))
            abs_b_sum = float(sum((abs(v) for v in grouped_b.values()), Fraction(0)))
            abs_t_sum = float(sum((abs(v) for v in grouped_t.values()), Fraction(0)))
            has_negative = any(v < 0 for v in grouped_b.values()) or any(v < 0 for v in grouped_t.values())

            cols_tuple = tuple(dims[i] for i in dim_idx_tuple)
            labels_tuple = tuple(dim_labels[i] for i in dim_idx_tuple)

            for sub_key in grouped_b:
                b_val = grouped_b[sub_key]
                t_val = grouped_t[sub_key]
                d_val = t_val - b_val
                pct_val = (d_val / abs(b_val)) if b_val != 0 else None
                ep_val = (d_val / delta_total) if delta_total != 0 else Fraction(0)

                if not has_negative and pos_b_sum > 0.0 and pos_t_sum > 0.0:
                    p = float(max(b_val, Fraction(0))) / pos_b_sum
                    q = float(max(t_val, Fraction(0))) / pos_t_sum
                elif abs_b_sum > 0.0 and abs_t_sum > 0.0:
                    p = float(abs(b_val)) / abs_b_sum
                    q = float(abs(t_val)) / abs_t_sum
                elif pos_b_sum + pos_t_sum > 0.0:
                    denom = pos_b_sum + pos_t_sum
                    p = float(max(b_val, Fraction(0))) / denom
                    q = float(max(t_val, Fraction(0))) / denom
                else:
                    p = q = 0.0

                surprise = _js_element_surprise(p, q)
                ep_float = float(ep_val)
                score = (ep_float * surprise) if ep_float > 0.0 else 0.0
                candidates.append(
                    _CandidateSlice(
                        dim_indices=dim_idx_tuple,
                        dim_cols=cols_tuple,
                        dim_labels=labels_tuple,
                        key=sub_key,
                        cells=frozenset(grouped_cells[sub_key]),
                        base=b_val,
                        target=t_val,
                        delta=d_val,
                        pct_change=pct_val,
                        ep=ep_val,
                        surprise=surprise,
                        score=score,
                    )
                )
    return candidates


def _is_ancestor(anc: _CandidateSlice, desc: _CandidateSlice) -> bool:
    if anc.order >= desc.order:
        return False
    pos_map = {d: idx for idx, d in enumerate(desc.dim_indices)}
    for a_pos, d_id in enumerate(anc.dim_indices):
        d_pos = pos_map.get(d_id)
        if d_pos is None or desc.key[d_pos] != anc.key[a_pos]:
            return False
    return True


def _prune_hierarchy(candidates: list[_CandidateSlice], main_share: Fraction) -> None:
    """层次立方体剪枝：
    1. 冗余子切片剪除：若子切片与祖先覆盖完全相同的底层单元，或子切片无额外分布突变惊奇度且变化率未显著更集中，剪除子切片；
    2. 粗粒度父切片下钻取代：若未剪除的子切片保留了祖先至少 65% 的解释力（或自身已达 main_share）且惊奇度与得分显著更高，
       标记父切片为 superseded，优先向用户呈报精确定位的交叉子切片。
    """
    by_order: dict[int, list[_CandidateSlice]] = {}
    for c in candidates:
        by_order.setdefault(c.order, []).append(c)

    # 第一遍（自顶向下）：识别冗余子切片
    for order in (2, 3):
        for child in by_order.get(order, ()):
            if child.ep <= 0:
                continue
            for anc_order in range(1, order):
                for anc in by_order.get(anc_order, ()):
                    if anc.ep <= 0 or not _is_ancestor(anc, child):
                        continue
                    if child.cells == anc.cells:
                        child.pruned = True
                        break
                    anc_rate = float(abs(anc.delta) / abs(anc.base)) if anc.base != 0 else None
                    child_rate = float(abs(child.delta) / abs(child.base)) if child.base != 0 else None
                    same_intensity = (
                        anc_rate is not None
                        and child_rate is not None
                        and child_rate <= anc_rate * 1.15 + 1e-9
                    )
                    if child.surprise <= anc.surprise * 1.08 + 1e-12 and (
                        same_intensity or child.ep <= anc.ep
                    ):
                        child.pruned = True
                        break
                    if (
                        anc.ep >= main_share
                        and anc.base > 0
                        and child.base >= anc.base * Fraction(4, 5)
                        and same_intensity
                    ):
                        child.pruned = True
                        break
                if child.pruned:
                    break

    # 第二遍（自底向上）：若高阶非冗余子切片显著聚焦了异动，标记粗父切片为 superseded
    for order in (3, 2):
        for child in by_order.get(order, ()):
            if child.pruned or child.ep <= 0:
                continue
            for anc_order in range(1, order):
                for anc in by_order.get(anc_order, ()):
                    if anc.pruned or anc.ep <= 0 or not _is_ancestor(anc, child):
                        continue
                    retains_bulk = child.ep >= main_share or child.ep >= anc.ep * Fraction(13, 20)
                    sharper = child.surprise > anc.surprise * 1.15 + 1e-9 and child.score > anc.score * 1.05
                    if retains_bulk and sharper:
                        anc.superseded = True


def _detect_simpson_masking(candidates: Sequence[_CandidateSlice], delta_total: Fraction) -> dict[str, str] | None:
    """检测辛普森/掩盖效应：某 1 维切片整体看似持平或与全局异动反向（ep <= 0.10），但其下 2 维子切片存在同向高解释力异动（ep >= 0.25）且被兄弟子切片反向抵消。"""
    if delta_total == 0:
        return None
    ones = [c for c in candidates if c.order == 1]
    twos = [c for c in candidates if c.order == 2]
    best_pair: tuple[float, _CandidateSlice, _CandidateSlice] | None = None
    for anc in ones:
        if anc.ep > Fraction(1, 10):
            continue
        children = [c for c in twos if _is_ancestor(anc, c)]
        pos_children = [c for c in children if c.ep >= Fraction(1, 4)]
        neg_children = [c for c in children if c.ep <= -Fraction(1, 10)]
        if pos_children and neg_children:
            top_child = max(pos_children, key=lambda x: (float(x.ep), x.score))
            extra_idx = next(i for i, d in enumerate(top_child.dim_indices) if d != anc.dim_indices[0])
            sub_dim_label = top_child.dim_labels[extra_idx]
            rank_val = float(top_child.ep - anc.ep)
            if best_pair is None or rank_val > best_pair[0]:
                best_pair = (rank_val, anc, top_child)
                best_sub_label = sub_dim_label
    if best_pair is None:
        return None
    _, anc_s, _ = best_pair
    return ph.caveat("simpson", ph.rca_simpson_text(anc_s.dim_labels[0], anc_s.slice_label, best_sub_label))


def _rank_key(c: _CandidateSlice, *, uniform_surprise: bool) -> tuple[Any, ...]:
    active = 1 if (not c.pruned and not c.superseded and c.ep > 0) else 0
    if uniform_surprise:
        return (active, float(c.ep), -c.order, float(abs(c.delta)), c.dims_label, c.slice_label)
    return (active, round(c.score, 12), float(c.ep), -c.order, c.dims_label, c.slice_label)


def _format_table(rows_slices: Sequence[_CandidateSlice], top_limit: int) -> dict[str, Any]:
    shown = list(rows_slices[:top_limit])
    rows = [
        [
            str(s.order),
            s.dims_label,
            s.slice_label,
            canon(s.base),
            canon(s.target),
            canon(s.delta),
            canon(s.pct_change),
            canon(s.ep),
            canon(round(s.surprise, 6)),
            canon(round(s.score, 6)),
            s.status_label,
        ]
        for s in shown
    ]
    return {
        "columns": list(COLUMNS),
        "labels": dict(TABLE_LABELS),
        "rows": rows,
        "column_types": column_types(COLUMNS, texts=TEXT_COLUMNS),
    }


def rca(raw: Mapping[str, Any], env: Env) -> dict[str, Any]:
    snap, dims, dim_labels, label, params, finest, null_cells, caveats, err = _extract_sides(raw, env)
    max_order = min(MAX_CUBE_ORDER, len(dims))
    headline_info = _read_headline(raw, env)
    summed = headline_info is None
    if headline_info is not None:
        params["headline"] = headline_info[0]
    else:
        caveats.append(ph.caveat("headline_basis", ph.HEADLINE_BASIS))

    used, criterion = refusal_basis(env.settings, max_order=max_order, summed=summed)
    if err is not None:
        return refuse(env, params, used, err[0], err[1], criterion=criterion, caveats=caveats)

    if len(finest) < 2:
        return refuse(
            env,
            params,
            used,
            "too_few_segments",
            f"按 {'、'.join(dim_labels)} 切分后不足 2 个非空切片，无法开展多维根因定位",
            criterion=criterion,
            caveats=caveats,
        )

    if null_cells > 0:
        caveats.append(ph.caveat("null_values", f"有 {null_cells} 个明细度量格为空，已按 0 汇总"))

    sum_b = sum((fc.base for fc in finest), Fraction(0))
    sum_t = sum((fc.target for fc in finest), Fraction(0))

    if headline_info is not None:
        _, hb, raw_hb, ht, raw_ht = headline_info
        if not (closes(sum_b, hb, raw_hb) and closes(sum_t, ht, raw_ht)):
            gap = max(abs(sum_b - hb), abs(sum_t - ht))
            delta_unclosed = ht - hb
            candidates = _build_cuboid_slices(finest, dims, dim_labels, delta_unclosed, max_order)
            ordered = sorted(candidates, key=lambda s: (float(abs(s.delta)), -s.order), reverse=True)
            table_limit = max(int(env.settings["table_top_k"]), 10)
            phrase = ph.with_caveats(ph.rca_unclosed(ph.dims_text(dim_labels), gap), caveats)
            return build(
                env,
                params,
                used,
                table=_format_table(ordered, table_limit),
                values={
                    "base_total": canon(hb),
                    "target_total": canon(ht),
                    "sum_base": canon(sum_b),
                    "sum_target": canon(sum_t),
                    "closure_gap": canon(gap),
                },
                verdict={"code": "unclosed", "subjects": [], "direction": None},
                criterion=criterion,
                phrase=phrase,
                caveats=caveats,
                formats={"pct_change": CONV_PCT, "ep": CONV_PCT},
            )
        total_b, total_t = hb, ht
    else:
        total_b, total_t = sum_b, sum_t

    delta_total = total_t - total_b
    pct_total = (delta_total / abs(total_b)) if total_b != 0 else None
    flat_pct = env.threshold("flat_pct")
    main_share = env.threshold("main_share")
    concentration = env.threshold("concentration")
    offset_ratio = env.threshold("offset_ratio")
    table_limit = max(int(env.settings["table_top_k"]), 10)

    is_flat = delta_total == 0 or (total_b != 0 and abs(delta_total) < abs(total_b) * flat_pct)
    candidates = _build_cuboid_slices(finest, dims, dim_labels, delta_total, max_order)

    gross_up = sum((fc.delta for fc in finest if fc.delta > 0), Fraction(0))
    gross_down = sum((fc.delta for fc in finest if fc.delta < 0), Fraction(0))

    if is_flat:
        ones = [c for c in candidates if c.order == 1]
        up_one = max((c for c in ones if c.delta > 0), key=lambda c: c.delta, default=None)
        down_one = min((c for c in ones if c.delta < 0), key=lambda c: c.delta, default=None)
        offset_pair: tuple[str, str, str, str] | None = None
        ref_scale = abs(total_b) * flat_pct if total_b != 0 else Fraction(0)
        if up_one is not None and down_one is not None and min(up_one.delta, abs(down_one.delta)) > ref_scale:
            offset_pair = (
                f"{up_one.dims_label}={up_one.slice_label}",
                ph.amount(up_one.delta, signed=True),
                f"{down_one.dims_label}={down_one.slice_label}",
                ph.amount(down_one.delta, signed=True),
            )
            caveats.append(ph.caveat("offset", ph.offset_text(delta_total, gross_up, gross_down)))
        ordered_flat = sorted(candidates, key=lambda c: (float(abs(c.delta)), -c.order), reverse=True)
        phrase = ph.with_caveats(ph.rca_flat(label, pct_total, offset_pair), caveats, skip=("offset",))
        values_flat: dict[str, Any] = {
            "base_total": canon(total_b),
            "target_total": canon(total_t),
            "delta_total": canon(delta_total),
            "pct_total": canon(pct_total),
            "candidates_scanned": str(len(candidates)),
        }
        named_flat = {"pct_total": CONV_PCT} if pct_total is not None else {}
        return build(
            env,
            params,
            used,
            table=_format_table(ordered_flat, table_limit),
            values=values_flat,
            verdict={"code": "flat", "subjects": [], "direction": None},
            criterion=criterion,
            phrase=phrase,
            caveats=caveats,
            formats={"pct_change": CONV_PCT, "ep": CONV_PCT},
            named=named_flat,
        )

    # 非持平：执行层次立方体剪枝与 Adtributor 排序
    _prune_hierarchy(candidates, main_share)

    opposite_gross = abs(gross_down) if delta_total > 0 else gross_up
    if opposite_gross >= abs(delta_total) * offset_ratio:
        caveats.append(ph.caveat("offset", ph.offset_text(delta_total, gross_up, gross_down)))

    simpson_cav = _detect_simpson_masking(candidates, delta_total)
    if simpson_cav is not None:
        caveats.append(simpson_cav)

    active_pos = [c for c in candidates if not c.pruned and not c.superseded and c.ep > 0]
    uniform_surprise = max((c.surprise for c in active_pos), default=0.0) < 1e-12

    ranked = sorted(candidates, key=lambda c: _rank_key(c, uniform_surprise=uniform_surprise), reverse=True)
    active_ranked = [c for c in ranked if not c.pruned and not c.superseded and c.ep > 0]
    if not active_ranked:
        active_ranked = [c for c in ranked if c.ep > 0]

    direction = sign_word(delta_total)
    total_text = ph.change(delta_total, total_b if total_b != 0 else None)

    top = active_ranked[0] if active_ranked else ranked[0]
    # 若存在解释力达 main_share 的有效候选，从中取 Adtributor 根因得分最高的一项作为核心异动切片
    qualifying = [c for c in active_ranked if c.ep >= main_share]
    if qualifying:
        primary = qualifying[0]
        verdict_code = "localized"
        subjects = [primary.subject_tokens]
        main_phrase = ph.rca_localized(label, total_text, primary.slice_label, primary.delta, primary.ep)
        top = primary
        if ranked[0] is not primary:
            ranked = [primary, *[c for c in ranked if c is not primary]]
    else:
        # 贪心选取底层单元互不重叠（disjoint finest cells）的前几项切片，避免跨维度重复累计解释力
        chosen: list[_CandidateSlice] = []
        covered_cells: set[int] = set()
        ep_sum = Fraction(0)
        max_pick = min(3, int(env.settings["table_top_k"]))
        for cand in active_ranked:
            if len(chosen) >= max_pick:
                break
            if cand.cells & covered_cells:
                continue
            chosen.append(cand)
            covered_cells.update(cand.cells)
            ep_sum += cand.ep
            if ep_sum >= concentration:
                break

        if len(chosen) >= 2 and ep_sum >= concentration:
            verdict_code = "concentrated"
            subjects = [c.subject_tokens for c in chosen]
            main_phrase = ph.rca_concentrated(label, total_text, [c.slice_label for c in chosen], ep_sum)
            top = chosen[0]
        else:
            verdict_code = "dispersed"
            subjects = []
            main_phrase = ph.rca_dispersed(label, total_text, ph.dims_text(dim_labels), main_share)

    kept_count = sum(1 for c in candidates if not c.pruned and not c.superseded)
    values_out: dict[str, Any] = {
        "base_total": canon(total_b),
        "target_total": canon(total_t),
        "delta_total": canon(delta_total),
        "pct_total": canon(pct_total),
        "top_slice": top.slice_label,
        "top_dimensions": top.dims_label,
        "top_order": str(top.order),
        "top_delta": canon(top.delta),
        "top_ep": canon(top.ep),
        "top_surprise": canon(round(top.surprise, 6)),
        "top_score": canon(round(top.score, 6)),
        "candidates_scanned": str(len(candidates)),
        "candidates_kept": str(kept_count),
    }
    named_formats: dict[str, str] = {"top_ep": CONV_PCT}
    if pct_total is not None:
        named_formats["pct_total"] = CONV_PCT

    phrase = ph.with_caveats(main_phrase, caveats)
    return build(
        env,
        params,
        used,
        table=_format_table(ranked, table_limit),
        values=values_out,
        verdict={"code": verdict_code, "subjects": subjects, "direction": direction},
        criterion=criterion,
        phrase=phrase,
        caveats=caveats,
        formats={"pct_change": CONV_PCT, "ep": CONV_PCT},
        named=named_formats,
    )


__all__ = ["rca", "refusal_basis"]
