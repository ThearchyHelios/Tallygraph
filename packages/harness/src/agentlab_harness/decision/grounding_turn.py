"""问数轮次实测数据向受管模型输入项的确定性映射（Wave B1，纯内核零 `app.*` 依赖）。

核心原则：
1. 所有数值与表格行均严格取自 `FactSource.describe_turn(turn_id)` 的真实快照，绝不由大模型编造任何数字；
2. 有可用 LLM 时，LLM 仅输出“输入项键名 → 问数候选索引/列名”的映射关系，随后由确定性代码提取真实值；
3. 未映射上的必填项保持缺失（列出 `missing_keys`），绝不静默填入示例值。
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from agentlab_harness.decision.model import DecisionModel, FactDef
from agentlab_harness.decision.ports import DecisionPorts, TurnContext, get_decision_ports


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
            {
                "id": cid,
                "label": col,
                "value": float(val),
                "mean": float(h["mean"]) if isinstance(h.get("mean"), (int, float)) else float(val),
                "sum": float(h["sum"]) if isinstance(h.get("sum"), (int, float)) else None,
                "source_label": f"问数查询 {h.get('query') or 'Q1'} · {col}",
            }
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
                {
                    "id": cid,
                    "label": str(col),
                    "value": float(val),
                    "mean": float(st["mean"]) if isinstance(st.get("mean"), (int, float)) else float(val),
                    "sum": float(st["sum"]) if isinstance(st.get("sum"), (int, float)) else None,
                    "source_label": f"问数查询 {q.get('alias') or f'Q{idx + 1}'} · {col}",
                }
            )
    return candidates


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


def _heuristic_match_scalar(fact: FactDef, candidates: list[dict[str, Any]], used: set[str]) -> dict[str, Any] | None:
    f_tokens = _tokenize(f"{fact.key} {fact.label} {fact.unit}")
    best: tuple[int, dict[str, Any]] | None = None
    for cand in candidates:
        if cand["id"] in used:
            continue
        c_tokens = _tokenize(cand["label"])
        overlap = len(f_tokens & c_tokens)
        if overlap > 0 and (best is None or overlap > best[0]):
            best = (overlap, cand)
    return best[1] if best is not None else None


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

    # 可选单次 LLM 映射：只允许 LLM 返回 candidate_id，不允许 LLM 编造数值
    llm_mapping: dict[str, str] = {}
    scalar_facts = [f for f in model.facts if f.value_type != "table"]
    if use_llm and scalar_facts and scalar_candidates:
        sys_prompt = (
            "你是企业数据口径映射助手。只能把给定 `candidates` 中的已有 `id` 对应到 `model_facts` 的 `key`，"
            "严禁编造任何数值或不存在的 id。无法确定对应关系的输入项必须填 null。只输出单个 JSON 对象：{fact_key: candidate_id_or_null}。"
        )
        user_payload = {
            "question": turn.question[:200],
            "model_title": model.title,
            "model_facts": [
                {"key": f.key, "label": f.label, "unit": f.unit, "hint": f.hint[:80]}
                for f in scalar_facts
            ],
            "candidates": [
                {"id": c["id"], "label": c["label"], "value": c["value"], "source": c["source_label"]}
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
                        "value": f"{len(best_rows)} 行记录",
                        "source_label": f"问数查询 {best_alias} 表格快照",
                    }
                )
            continue

        chosen = cand_by_id.get(llm_mapping.get(fdef.key, ""))
        if chosen is None:
            chosen = _heuristic_match_scalar(fdef, scalar_candidates, used_cands)
        if chosen is not None:
            used_cands.add(chosen["id"])
            val: Any = int(round(chosen["value"])) if fdef.value_type == "integer" else round(float(chosen["value"]), 6)
            facts_out[fdef.key] = val
            sources_out[fdef.key] = "turn"
            mapped_details.append(
                {
                    "fact_key": fdef.key,
                    "label": fdef.label,
                    "value": val,
                    "source_label": chosen["source_label"],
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
        "turn_summary": {
            "turn_id": turn.turn_id,
            "question": turn.root_question or turn.question,
            "query_count": turn.query_count,
            "tables": list(turn.tables[:8]),
        },
    }


__all__ = [
    "map_table_rows_to_fact",
    "prefill_model_facts_from_turn",
]
