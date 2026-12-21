"""问数轮次实测数据向受管模型输入项的确定性映射（Wave B1 + Layer 1 严格量纲与角色护栏，纯内核零 `app.*` 依赖）。

核心原则：
1. 所有数值与表格行均严格取自 `FactSource.describe_turn(turn_id)` 的真实快照，绝不由大模型编造任何数字；
2. 严格区分字段角色：仅 `role == "historical_fact"`（历史/当期实测）参与自动带入；
   `role == "effect_assumption"`（预期提升幅度/效果假设）绝不从问数自动填入，仅在 `reference_hints` 中提供历史变化率作参考；
3. 彻底移除宽松的中文二字重合启发式兜底，并执行量纲（`dimension`）与数值范围（`min`/`max` + 百分比 `[-1, 5]`）强校验；
4. 同一指标同时出现当期与上期（如 `同期客流` vs `上月同期合计客流`）时，优先匹配当期，并提取周期天数提示（`period_note`）。
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from agentlab_harness.decision.model import DecisionModel, FactDef
from agentlab_harness.decision.ports import DecisionPorts, TurnContext, get_decision_ports
from agentlab_harness.decision.semantics import infer_dimension

_PRIOR_PERIOD_TOKENS = (
    "上月",
    "上期",
    "上周",
    "去年",
    "上年",
    "前期",
    "基期",
    "对比期",
    "去年同期",
    "上月同期",
    "历史同期",
    "prev",
    "prior",
    "last_month",
    "last_year",
)
_CURRENT_PERIOD_TOKENS = (
    "本月",
    "本期",
    "本周",
    "今年",
    "当前",
    "最新",
    "当期",
    "现期",
    "current",
    "this_month",
)
_RATE_COL_TOKENS = (
    "%",
    "％",
    "率",
    "占比",
    "比例",
    "环比",
    "同比",
    "增速",
    "幅度",
    "pct",
    "rate",
    "ratio",
    "share",
    "prob",
)
_NON_RATE_DELTA_TOKENS = ("变化量", "差值", "差额", "增减量", "净增")
_GENERIC_STOP_TOKENS = {
    "同",
    "期",
    "同期",
    "合",
    "计",
    "合计",
    "总",
    "数",
    "量",
    "指标",
    "核心",
    "周期",
    "基准",
    "当前",
    "本月",
    "上月",
    "上期",
    "本期",
    "平均",
    "值",
    "元",
    "人",
    "次",
    "人次",
    "件",
    "套",
    "天",
    "小时",
    "数据",
    "历史",
    "实测",
}
_EXCERPT_RATE_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9_]{1,12}(?:变化率|增长率|环比|同比|降幅|涨幅|提升率|转化率|复购率|留存率|毛利率))"
    r"[：:\s为约]*([+-]?\d+(?:\.\d+)?)\s*[%％]"
)
_EXCERPT_DATE_RANGE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}\s*[至到~-]\s*(?:数据最新有效日\s*)?\d{4}-\d{2}-\d{2}[^。；\n]{0,36}?共\s*\d+\s*天)"
)
_EXCERPT_DAYS_RE = re.compile(r"共\s*(\d+)\s*天")


def _is_rate_like_column(col: str, inferred_dim: str) -> bool:
    if any(tok in col for tok in _NON_RATE_DELTA_TOKENS):
        return False
    if inferred_dim == "rate":
        return True
    low = col.lower()
    return any(tok in low for tok in _RATE_COL_TOKENS)


def _is_prior_period_label(col: str) -> bool:
    low = col.lower()
    return any(tok in low for tok in _PRIOR_PERIOD_TOKENS)


def _is_current_period_label(col: str) -> bool:
    low = col.lower()
    if _is_prior_period_label(col):
        return False
    return any(tok in low for tok in _CURRENT_PERIOD_TOKENS)


def _build_scalar_candidate(
    *,
    cid: str,
    col: str,
    val: float,
    mean_val: float,
    sum_val: float | None,
    source_label: str,
) -> dict[str, Any]:
    dim = infer_dimension(key=col, label=col)
    return {
        "id": cid,
        "label": col,
        "value": float(val),
        "mean": float(mean_val),
        "sum": float(sum_val) if sum_val is not None else None,
        "source_label": source_label,
        "inferred_dimension": dim,
        "is_rate_col": _is_rate_like_column(col, dim),
        "is_prior_period": _is_prior_period_label(col),
        "is_current_period": _is_current_period_label(col),
    }


def _extract_scalar_candidates(turn: TurnContext) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, h in enumerate(turn.numeric_highlights or []):
        if not isinstance(h, Mapping):
            continue
        col = str(h.get("column") or "").strip()
        val = h.get("latest") if h.get("latest") is not None else h.get("mean")
        if not col or not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        cid = f"h:{idx}"
        seen_ids.add(cid)
        candidates.append(
            _build_scalar_candidate(
                cid=cid,
                col=col,
                val=float(val),
                mean_val=float(h["mean"]) if isinstance(h.get("mean"), (int, float)) else float(val),
                sum_val=float(h["sum"]) if isinstance(h.get("sum"), (int, float)) else None,
                source_label=f"问数查询 {h.get('query') or 'Q1'} · {col}",
            )
        )

    for idx, q in enumerate(turn.queries or []):
        if not isinstance(q, Mapping):
            continue
        stats = q.get("numeric_stats")
        if not isinstance(stats, Mapping):
            continue
        for col, st in stats.items():
            if not isinstance(st, Mapping):
                continue
            val = st.get("latest") if st.get("latest") is not None else st.get("mean")
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                continue
            if any(c["label"] == col for c in candidates):
                continue
            cid = f"q:{idx}:{col}"
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            candidates.append(
                _build_scalar_candidate(
                    cid=cid,
                    col=str(col),
                    val=float(val),
                    mean_val=float(st["mean"]) if isinstance(st.get("mean"), (int, float)) else float(val),
                    sum_val=float(st["sum"]) if isinstance(st.get("sum"), (int, float)) else None,
                    source_label=f"问数查询 {q.get('alias') or f'Q{idx + 1}'} · {col}",
                )
            )
    return candidates


def _extract_period_note(turn: TurnContext) -> str | None:
    text = f"{turn.answer_excerpt or ''}\n{turn.question or ''}"
    if not text.strip():
        return None
    m_range = _EXCERPT_DATE_RANGE_RE.search(text)
    if m_range:
        span = m_range.group(1).strip()
        m_days = _EXCERPT_DAYS_RE.search(span)
        days = int(m_days.group(1)) if m_days else None
        if days is not None and 1 <= days <= 27:
            return f"问数口径覆盖 {span}（非完整自然月），请确认与模型决策周期一致"
        return f"问数口径覆盖 {span}，请确认与模型决策周期一致"
    m_days = _EXCERPT_DAYS_RE.search(text)
    if m_days:
        days = int(m_days.group(1))
        if 1 <= days <= 27 and any(tok in text for tok in ("本月", "当月", "上月同期", "自然月", "非完整月", "最新有效日")):
            return f"问数口径仅覆盖共 {days} 天（非完整自然月），请确认与模型决策周期一致"
    return None


def _extract_reference_hints(
    model: DecisionModel,
    turn: TurnContext,
    scalar_candidates: list[dict[str, Any]],
) -> dict[str, str]:
    """为 effect_assumption 字段提取历史变化率/参考信息（仅展示参考，绝不自动填入）。"""
    observations: list[str] = []
    seen_obs: set[str] = set()
    excerpt = str(turn.answer_excerpt or "")
    for m in _EXCERPT_RATE_RE.finditer(excerpt):
        label = m.group(1).strip()
        pct_str = m.group(2).strip()
        item = f"历史{label} {pct_str}%"
        if item not in seen_obs:
            seen_obs.add(item)
            observations.append(item)

    for cand in scalar_candidates:
        if not cand.get("is_rate_col"):
            continue
        v = float(cand["value"])
        if -5.0 <= v <= 5.0 and abs(v) <= 2.0:
            item = f"历史{cand['label']} {v * 100:.1f}%"
        else:
            item = f"历史{cand['label']} {v:g}%"
        if item not in seen_obs:
            seen_obs.add(item)
            observations.append(item)

    hints: dict[str, str] = {}
    for fdef in model.facts:
        if fdef.role != "effect_assumption":
            continue
        if observations:
            hints[fdef.key] = (
                f"{'；'.join(observations[:2])}（参考信息，不自动填入预期效果假设，请结合行动方案手工设定）"
            )
        else:
            hints[fdef.key] = "预期效果假设项不从历史问数自动填入，请结合行动方案手工设定"
    return hints


def _tokenize(text: str) -> set[str]:
    low = str(text or "").lower()
    parts = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{1,}", low)
    out: set[str] = set()
    for p in parts:
        out.add(p)
        if re.match(r"^[\u4e00-\u9fff]{2,}$", p):
            for i in range(len(p) - 1):
                out.add(p[i : i + 2])
    return out


def _semantic_tokens(text: str) -> set[str]:
    """提取去掉周期/聚合停用词后的有效业务词元（用于严格同量纲历史事实匹配）。"""
    raw = _tokenize(text)
    out: set[str] = set()
    for tok in raw:
        if tok in _GENERIC_STOP_TOKENS:
            continue
        if len(tok) == 1 and re.match(r"^[\u4e00-\u9fff]$", tok):
            continue
        out.add(tok)
    return out


def _is_percent_fact(fdef: FactDef) -> bool:
    return bool(fdef.is_percent or fdef.value_type == "percent" or (fdef.unit or "").strip() == "%")


def _dimensions_compatible(
    cand_dim: str,
    fact_dim: str,
    *,
    is_pct: bool,
    cand_is_rate: bool,
    exact_key: bool,
) -> bool:
    if is_pct or fact_dim == "rate":
        return cand_is_rate or cand_dim == "rate" or (exact_key and cand_dim in ("scalar", "unknown"))
    if cand_is_rate or cand_dim == "rate":
        return fact_dim in ("scalar", "unknown") and exact_key
    if cand_dim == fact_dim:
        return True
    if fact_dim in ("scalar", "unknown"):
        return True
    if cand_dim in ("scalar", "unknown"):
        return True
    if fact_dim == "unit_value" and cand_dim == "currency":
        return True
    return False


def _check_candidate_compatibility(
    cand: Mapping[str, Any],
    fdef: FactDef,
    *,
    exact_key: bool = False,
) -> tuple[bool, Any, bool, bool, str | None]:
    """校验候选问数列与目标 FactDef 的角色、量纲与数值范围兼容性。"""
    if fdef.role == "effect_assumption":
        return (
            False,
            None,
            False,
            False,
            f"字段「{fdef.label}」({fdef.key}) 属于预期效果假设（effect_assumption），禁止从历史问数自动填入",
        )

    is_pct = _is_percent_fact(fdef)
    fact_dim = fdef.resolved_dimension()
    cand_dim = str(cand.get("inferred_dimension") or "scalar")
    cand_is_rate = bool(cand.get("is_rate_col"))
    col_label = str(cand.get("label") or "")

    dim_ok = _dimensions_compatible(
        cand_dim,
        fact_dim,
        is_pct=is_pct,
        cand_is_rate=cand_is_rate,
        exact_key=exact_key,
    )
    if not dim_ok:
        return (
            False,
            None,
            False,
            True,
            f"量纲不匹配：来源列「{col_label}」（{cand_dim}）不能填入「{fdef.label}」（{fact_dim} / 单位 {fdef.unit or ('%' if is_pct else '无')}）",
        )

    raw_val = float(cand["value"])
    if not math.isfinite(raw_val):
        return False, None, True, False, f"来源列「{col_label}」数值非法（非有限实数）"

    val = raw_val
    if is_pct:
        lo = fdef.min if fdef.min is not None else -1.0
        hi = fdef.max if fdef.max is not None else 5.0
        if not (lo <= val <= hi):
            if (
                cand_is_rate
                and 1.0 < abs(val) <= 500.0
                and any(t in col_label.lower() for t in ("%", "％", "率", "pct"))
                and lo <= val / 100.0 <= hi
            ):
                val = val / 100.0
            else:
                return (
                    False,
                    None,
                    True,
                    False,
                    f"数值越界：来源列「{col_label}」={raw_val:g} 超出「{fdef.label}」允许范围 [{lo * 100:g}%, {hi * 100:g}%]",
                )
    else:
        if fdef.min is not None and val < fdef.min:
            return (
                False,
                None,
                True,
                False,
                f"数值越界：来源列「{col_label}」={val:g} 小于「{fdef.label}」下限 {fdef.min:g}",
            )
        if fdef.max is not None and val > fdef.max:
            return (
                False,
                None,
                True,
                False,
                f"数值越界：来源列「{col_label}」={val:g} 超过「{fdef.label}」上限 {fdef.max:g}",
            )

    coerced: Any = int(round(val)) if fdef.value_type == "integer" else round(float(val), 6)
    return True, coerced, True, True, None


def _match_scalar_strict(
    fdef: FactDef,
    candidates: list[dict[str, Any]],
    used: set[str],
) -> tuple[dict[str, Any] | None, Any]:
    """严格确定性匹配（无宽松中文二字兜底）：
    1. 精确列名等于 fact.key（允许 historical_fact 与 business_param，仍严格校验量纲与范围）；
    2. 仅限 historical_fact：同量纲 + 去掉停用词后的业务词元命中 + 优先当期而非上期。
    """
    if fdef.role == "effect_assumption":
        return None, None

    key_low = fdef.key.strip().lower()
    for cand in candidates:
        if cand["id"] in used:
            continue
        if str(cand["label"]).strip().lower() == key_low:
            ok, coerced, _, _, _ = _check_candidate_compatibility(cand, fdef, exact_key=True)
            if ok:
                return cand, coerced

    if fdef.role != "historical_fact":
        return None, None

    f_sem = _semantic_tokens(f"{fdef.key} {fdef.label}")
    if not f_sem:
        return None, None
    wants_prior = _is_prior_period_label(f"{fdef.key} {fdef.label}")

    scored: list[tuple[tuple[int, int, int], dict[str, Any], Any]] = []
    for cand in candidates:
        if cand["id"] in used:
            continue
        ok, coerced, _, _, _ = _check_candidate_compatibility(cand, fdef, exact_key=False)
        if not ok:
            continue
        overlap = len(f_sem & _semantic_tokens(str(cand["label"])))
        if overlap <= 0:
            continue
        period_match = 1 if (cand["is_prior_period"] if wants_prior else not cand["is_prior_period"]) else 0
        current_bonus = 1 if (not wants_prior and cand["is_current_period"]) else 0
        scored.append(((period_match, current_bonus, overlap), cand, coerced))

    if not scored:
        return None, None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1], scored[0][2]


def _prefer_current_period_candidate(
    chosen: dict[str, Any],
    fdef: FactDef,
    candidates: list[dict[str, Any]],
    used: set[str],
) -> tuple[dict[str, Any], Any]:
    """若选中的候选为上期/对比期而同问数存在同量纲且同指标词干的当期候选，自动优先当期。"""
    if not chosen.get("is_prior_period") or _is_prior_period_label(f"{fdef.key} {fdef.label}"):
        ok, coerced, _, _, _ = _check_candidate_compatibility(
            chosen, fdef, exact_key=str(chosen["label"]).strip().lower() == fdef.key.strip().lower()
        )
        return chosen, coerced if ok else chosen["value"]

    chosen_sem = _semantic_tokens(str(chosen["label"]))
    chosen_dim = chosen.get("inferred_dimension")
    alternatives: list[tuple[tuple[int, int], dict[str, Any], Any]] = []
    for cand in candidates:
        if cand["id"] in used or cand["id"] == chosen["id"]:
            continue
        if cand.get("is_prior_period"):
            continue
        if cand.get("inferred_dimension") != chosen_dim:
            continue
        ok, coerced, _, _, _ = _check_candidate_compatibility(cand, fdef, exact_key=False)
        if not ok:
            continue
        ov = len(chosen_sem & _semantic_tokens(str(cand["label"])))
        if ov > 0:
            alternatives.append(((1 if cand.get("is_current_period") else 0, ov), cand, coerced))
    if alternatives:
        alternatives.sort(key=lambda x: x[0], reverse=True)
        return alternatives[0][1], alternatives[0][2]

    _, coerced, _, _, _ = _check_candidate_compatibility(chosen, fdef, exact_key=False)
    return chosen, coerced


def _coerce_table_cell(raw: Any, col_type: str, default: Any = None) -> Any:
    if raw is None or raw == "":
        return default
    if col_type == "number":
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default
    if col_type == "integer":
        try:
            return int(round(float(raw)))
        except (TypeError, ValueError):
            return default
    if col_type == "boolean":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("1", "true", "yes", "y", "是")
    if col_type == "string_list":
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        return [x.strip() for x in re.split(r"[,，;/|]+", str(raw)) if x.strip()]
    return str(raw).strip()


def map_table_rows_to_fact(
    rows: list[dict[str, Any]],
    fact: FactDef,
    column_map: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """按列映射或列名相似度，把问数快照/物理表行确定性转换为表格型 FactDef 所需结构。"""
    if not rows:
        return []
    src_cols = list(rows[0].keys()) if isinstance(rows[0], Mapping) else []
    eff_map: dict[str, str] = {}
    if column_map:
        for dst, src in column_map.items():
            if src in src_cols:
                eff_map[dst] = src

    for col in fact.columns:
        if col.key in eff_map:
            continue
        if col.key in src_cols:
            eff_map[col.key] = col.key
            continue
        target_toks = _tokenize(f"{col.key} {col.label}")
        best_src: tuple[int, str] | None = None
        for sc in src_cols:
            ov = len(target_toks & _tokenize(sc))
            if ov > 0 and (best_src is None or ov > best_src[0]):
                best_src = (ov, sc)
        if best_src is not None:
            eff_map[col.key] = best_src[1]

    if not eff_map:
        return []

    mapped_rows: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        item: dict[str, Any] = {}
        for col in fact.columns:
            sc = eff_map.get(col.key)
            raw_v = r.get(sc) if sc else None
            val = _coerce_table_cell(raw_v, col.value_type, col.default)
            if val is not None:
                item[col.key] = val
        if item:
            mapped_rows.append(item)
    return mapped_rows


async def prefill_model_facts_from_turn(
    model: DecisionModel,
    turn_id: str,
    *,
    ports: DecisionPorts | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """从问数轮次实测快照抽取并映射到受管决策模型的输入项（未映射的必填项保持空缺）。"""
    eff_ports = ports or get_decision_ports()
    principal = eff_ports.current_principal()
    turn = await eff_ports.fact_source.describe_turn(turn_id, principal=principal)
    if turn is None:
        raise LookupError(f"未找到问数轮次 `{turn_id}` 或无权访问")

    scalar_candidates = _extract_scalar_candidates(turn)
    cand_by_id = {c["id"]: c for c in scalar_candidates}
    period_note = _extract_period_note(turn)
    reference_hints = _extract_reference_hints(model, turn, scalar_candidates)

    # 可选单次 LLM 映射：只发送 historical_fact（严禁发送 effect_assumption 与 business_param），
    # 且所有 LLM 返回的映射都必须通过量纲与数值范围确定性校验
    llm_mapping: dict[str, str] = {}
    historical_scalar_facts = [
        f for f in model.facts if f.value_type != "table" and f.role == "historical_fact"
    ]
    if use_llm and historical_scalar_facts and scalar_candidates:
        sys_prompt = (
            "你是企业数据口径映射助手。只能把给定 `candidates` 中的已有 `id` 对应到 `model_facts` 的 `key`，"
            "严禁编造任何数值或不存在的 id。\n"
            "硬性规则：\n"
            "1. 仅映射物理量纲一致的历史/当期实测指标；严禁把人次/人数/件数/金额填入百分比或比率字段。\n"
            "2. 同一业务指标同时存在上期对比列（is_prior_period=true，如上月同期）与当期列（is_prior_period=false，如本月/同期客流）时，"
            "除非字段明确要求上期/基期，否则必须选择当期列（is_prior_period=false）。\n"
            "3. 无法确定确切对应关系时必须填 null，禁止勉强凑数。\n"
            "只输出单个 JSON 对象：{fact_key: candidate_id_or_null}。"
        )
        user_payload = {
            "question": turn.question[:200],
            "answer_excerpt": (turn.answer_excerpt or "")[:300],
            "model_title": model.title,
            "model_facts": [
                {
                    "key": f.key,
                    "label": f.label,
                    "unit": "%" if _is_percent_fact(f) else f.unit,
                    "dimension": f.resolved_dimension(),
                    "role": f.role,
                    "is_percent": _is_percent_fact(f),
                    **({"min": f.min} if f.min is not None else {}),
                    **({"max": f.max} if f.max is not None else {}),
                    "hint": f.hint[:80],
                }
                for f in historical_scalar_facts
            ],
            "candidates": [
                {
                    "id": c["id"],
                    "label": c["label"],
                    "value": c["value"],
                    "inferred_dimension": c["inferred_dimension"],
                    "is_rate_col": c["is_rate_col"],
                    "is_prior_period": c["is_prior_period"],
                    "is_current_period": c["is_current_period"],
                    "source": c["source_label"],
                }
                for c in scalar_candidates[:16]
            ],
        }
        try:
            parsed, _, _ = await eff_ports.llm.complete_json(
                sys_prompt,
                json.dumps(user_payload, ensure_ascii=False),
                temperature=0.0,
                timeout_s=20.0,
            )
            if isinstance(parsed, Mapping):
                for fk, cid in parsed.items():
                    if isinstance(cid, str) and cid in cand_by_id:
                        llm_mapping[str(fk)] = cid
        except Exception:  # noqa: BLE001
            pass

    facts_out: dict[str, Any] = {}
    sources_out: dict[str, str] = {}
    mapped_details: list[dict[str, Any]] = []
    rejected_mappings: list[dict[str, Any]] = []
    used_cands: set[str] = set()

    for fdef in model.facts:
        if fdef.value_type == "table":
            # 从问数多行查询快照中寻找最佳匹配的表格
            best_rows: list[dict[str, Any]] = []
            best_alias = ""
            for q in (turn.queries or []):
                if not isinstance(q, Mapping):
                    continue
                srows = q.get("sample_rows") or []
                if not isinstance(srows, list) or not srows:
                    continue
                converted = map_table_rows_to_fact(srows, fdef)
                if len(converted) > len(best_rows):
                    best_rows = converted
                    best_alias = str(q.get("alias") or "Q1")
            if best_rows:
                facts_out[fdef.key] = best_rows
                sources_out[fdef.key] = "turn"
                mapped_details.append(
                    {
                        "fact_key": fdef.key,
                        "label": fdef.label,
                        "unit": "表格",
                        "role": fdef.role,
                        "fact_dimension": fdef.resolved_dimension(),
                        "value": f"{len(best_rows)} 行记录",
                        "source_label": f"问数查询 {best_alias} 表格快照",
                        "candidate_label": f"{best_alias} 表格",
                        "candidate_dimension": "scalar",
                        "dimension_ok": True,
                        "range_ok": True,
                        "period_note": period_note,
                    }
                )
            continue

        # 预期效果假设项绝不自动带入（仅通过 reference_hints 展示历史观测参考）
        if fdef.role == "effect_assumption":
            llm_cid = llm_mapping.get(fdef.key)
            if llm_cid and llm_cid in cand_by_id:
                bad_cand = cand_by_id[llm_cid]
                rejected_mappings.append(
                    {
                        "fact_key": fdef.key,
                        "label": fdef.label,
                        "candidate_label": bad_cand["label"],
                        "candidate_value": bad_cand["value"],
                        "candidate_dimension": bad_cand["inferred_dimension"],
                        "fact_dimension": fdef.resolved_dimension(),
                        "dimension_ok": False,
                        "range_ok": False,
                        "reason": f"字段「{fdef.label}」为预期效果假设，已拦截自动带入",
                    }
                )
            continue

        chosen: dict[str, Any] | None = None
        coerced_val: Any = None
        llm_cid = llm_mapping.get(fdef.key)
        if llm_cid and llm_cid in cand_by_id and llm_cid not in used_cands:
            cand = cand_by_id[llm_cid]
            exact_k = str(cand["label"]).strip().lower() == fdef.key.strip().lower()
            ok, cval, dim_ok, range_ok, reason = _check_candidate_compatibility(cand, fdef, exact_key=exact_k)
            if ok:
                chosen, coerced_val = _prefer_current_period_candidate(cand, fdef, scalar_candidates, used_cands)
            else:
                rejected_mappings.append(
                    {
                        "fact_key": fdef.key,
                        "label": fdef.label,
                        "candidate_label": cand["label"],
                        "candidate_value": cand["value"],
                        "candidate_dimension": cand["inferred_dimension"],
                        "fact_dimension": fdef.resolved_dimension(),
                        "dimension_ok": dim_ok,
                        "range_ok": range_ok,
                        "reason": reason or "量纲或范围不兼容，已拦截自动带入",
                    }
                )

        if chosen is None:
            chosen, coerced_val = _match_scalar_strict(fdef, scalar_candidates, used_cands)

        if chosen is not None and coerced_val is not None:
            used_cands.add(chosen["id"])
            facts_out[fdef.key] = coerced_val
            sources_out[fdef.key] = "turn"
            mapped_details.append(
                {
                    "fact_key": fdef.key,
                    "label": fdef.label,
                    "unit": "%" if _is_percent_fact(fdef) else fdef.unit,
                    "role": fdef.role,
                    "fact_dimension": fdef.resolved_dimension(),
                    "value": coerced_val,
                    "source_label": chosen["source_label"],
                    "candidate_label": chosen["label"],
                    "candidate_dimension": chosen["inferred_dimension"],
                    "dimension_ok": True,
                    "range_ok": True,
                    "period_note": period_note,
                }
            )

    missing_keys = [
        f.key for f in model.facts if f.required and f.key not in facts_out and not f.binding
    ]
    return {
        "model_id": model.model_id,
        "turn_id": turn.turn_id,
        "facts": facts_out,
        "fact_sources": sources_out,
        "missing_keys": missing_keys,
        "mapped_details": mapped_details,
        "reference_hints": reference_hints,
        "rejected_mappings": rejected_mappings,
        "turn_summary": {
            "turn_id": turn.turn_id,
            "question": turn.root_question or turn.question,
            "query_count": turn.query_count,
            "tables": list(turn.tables[:8]),
            "period_note": period_note,
        },
    }


__all__ = [
    "map_table_rows_to_fact",
    "prefill_model_facts_from_turn",
]
