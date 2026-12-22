"""平台问数轮次背景提取器（实现 `FactSource.describe_turn`）。

复用 `app.chat.turn_attribution` 的公开接口提取轮次查询快照、数值高亮、关联指标与实体，
不含任何演示数据集硬编码关键词。
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentlab_harness.decision.ports import TurnContext
from agentlab_harness.decision.semantics import classify_metric_decisionability


def _safe_float(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    try:
        f = float(str(v).strip().replace(",", ""))
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _numeric_stats(values: list[float]) -> dict[str, Any]:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v))]
    if not clean:
        return {}
    n = len(clean)
    s_vals = sorted(clean)
    mean = sum(clean) / n
    var = sum((x - mean) ** 2 for x in clean) / max(1, n - 1) if n >= 2 else 0.0
    std = math.sqrt(max(0.0, var))
    cv = abs(std / mean) if abs(mean) > 1e-9 else 0.0
    return {
        "count": n,
        "latest": round(clean[-1], 4),
        "mean": round(mean, 4),
        "sum": round(sum(clean), 4),
        "min": round(s_vals[0], 4),
        "max": round(s_vals[-1], 4),
        "p10": round(_quantile(s_vals, 0.10), 4),
        "p50": round(_quantile(s_vals, 0.50), 4),
        "p90": round(_quantile(s_vals, 0.90), 4),
        "std": round(std, 4),
        "cv": round(min(1.0, cv), 4),
    }


def _extract_tables_from_sql(sql: str) -> list[str]:
    found = re.findall(r"(?:FROM|JOIN)\s+[`\"']?([A-Za-z_][A-Za-z0-9_.]*)[`\"']?", str(sql or ""), flags=re.I)
    out: list[str] = []
    for t in found:
        name = t.split(".")[-1].strip()
        if name and name not in out:
            out.append(name)
    return out


def _is_followup_or_correction(question: str) -> bool:
    """判断问数提问是否属于短促追问或纠偏指令（不含完整业务主语）。"""
    clean = str(question or "").strip()
    if not clean:
        return True
    meta_phrases = (
        "在这里查询",
        "你应该在",
        "查这个",
        "用这个表",
        "重查",
        "再查",
        "重新查",
        "不对",
        "错了",
        "看错了",
        "继续",
        "展开",
        "详细",
        "看看这个",
    )
    if any(p in clean for p in meta_phrases):
        return True
    if len(clean) <= 8 and any(tok in clean for tok in ("这", "那", "上面", "刚才", "它", "重来")):
        return True
    return False


async def describe_turn_context(
    db: AsyncSession,
    turn_id: str,
    *,
    allowed_sids: set[str] | None = None,
) -> TurnContext | None:
    """读取 `ConversationTurn` 问数轮次的实测快照、指标和实体建议。"""
    from app.api.conversations import ensure_conversation_access, turn_meta
    from app.chat.turn_attribution import collect_turn_query_evidence, resolve_candidate_metric_for_turn
    from app.data.entities import list_entities
    from app.data.semantic_metrics import list_metrics
    from app.db.models import Conversation, ConversationTurn, DataSource

    clean_tid = str(turn_id or "").strip()
    if not clean_tid:
        return None

    turn_row = await db.get(ConversationTurn, clean_tid)
    if turn_row is None:
        return None
    await ensure_conversation_access(db, turn_row.conversation_id)

    ev_cat, loaded_snaps = await collect_turn_query_evidence(db, turn=turn_row)
    snap_by_alias = {alias: snap for alias, snap in loaded_snaps}

    all_ds = list((await db.execute(select(DataSource).where(DataSource.enabled.is_(True)))).scalars())
    ds_by_name = {d.name: d for d in all_ds}

    queries_summary: list[dict[str, Any]] = []
    tables_used: list[str] = []
    datasources_used: list[str] = []
    numeric_highlights: list[dict[str, Any]] = []

    for alias, entry in ev_cat.items():
        src = str(entry.get("source") or "").strip()
        ds_row = ds_by_name.get(src)
        if allowed_sids is not None and (ds_row is None or ds_row.id not in allowed_sids):
            continue
        if src and src not in datasources_used:
            datasources_used.append(src)
        sql = str(entry.get("sql") or "")
        for tbl in _extract_tables_from_sql(sql):
            if tbl not in tables_used:
                tables_used.append(tbl)
        snap = snap_by_alias.get(alias) or {}
        cols = [str(c) for c in (snap.get("columns") or entry.get("columns") or [])]
        rows = list(snap.get("rows") or [])
        col_stats: dict[str, dict[str, Any]] = {}
        for ci, cname in enumerate(cols):
            vals = [
                v
                for r in rows
                if isinstance(r, (list, tuple)) and ci < len(r) and (v := _safe_float(r[ci])) is not None
            ]
            if vals:
                st = _numeric_stats(vals)
                if st:
                    col_stats[cname] = st
                    if not cname.lower().endswith(("id", "_id", "year", "month", "day")) and len(numeric_highlights) < 6:
                        numeric_highlights.append(
                            {
                                "query": alias,
                                "source": src,
                                "column": cname,
                                "latest": st["latest"],
                                "mean": st["mean"],
                                "min": st["min"],
                                "max": st["max"],
                                "sum": st["sum"],
                                "count": st["count"],
                                "cv": st["cv"],
                            }
                        )
        sample_rows: list[dict[str, Any]] = []
        for r in rows[:60]:
            if isinstance(r, (list, tuple)):
                sample_rows.append({cols[i] if i < len(cols) else f"c{i}": r[i] for i in range(min(len(cols), 16))})
            elif isinstance(r, Mapping):
                sample_rows.append(dict(list(r.items())[:16]))
        queries_summary.append(
            {
                "alias": alias,
                "source": src,
                "sql": sql[:500],
                "columns": cols[:16],
                "row_count": int(snap.get("row_count") if snap.get("row_count") is not None else len(rows)),
                "sample_rows": sample_rows,
                "numeric_stats": col_stats,
            }
        )

    meta = dict(turn_meta(turn_row) or {})
    attribution_summaries: list[dict[str, Any]] = []
    from app.api import deps
    from app.monitoring.projection import visible_report

    for tree in (meta.get("attribution_trees") or []):
        if isinstance(tree, Mapping):
            if rid := tree.get("attribution_run_id"):
                rep = await visible_report(db, rid, deps.current_principal())
                if not rep or not rep.get("attribution_tree"):
                    continue
                tree = rep["attribution_tree"]
            elif deps.restricted():
                continue
            stages = tree.get("stages") if isinstance(tree.get("stages"), Mapping) else {}
            l0 = stages.get("l0_gate") if isinstance(stages.get("l0_gate"), Mapping) else {}
            l1 = stages.get("l1_factors") if isinstance(stages.get("l1_factors"), Mapping) else {}
            l2 = stages.get("l2_entities") if isinstance(stages.get("l2_entities"), Mapping) else {}
            l3 = stages.get("l3_topology_events") if isinstance(stages.get("l3_topology_events"), Mapping) else {}
            raw_factors = l1.get("factors") or l1.get("top_contributors") or []
            factors_clean = [
                {
                    "metric_key": f.get("metric_key"),
                    "metric_name": f.get("metric_name"),
                    "share": f.get("share"),
                    "base_value": f.get("base_value"),
                    "target_value": f.get("target_value"),
                    "pruned": bool(f.get("pruned")),
                }
                for f in raw_factors[:6]
                if isinstance(f, Mapping)
            ]
            events_clean = [
                {
                    "event_type": ev.get("event_type"),
                    "datasource": ev.get("datasource"),
                    "table_name": ev.get("table_name"),
                    "lift": ev.get("lift"),
                }
                for ev in (l3.get("enriched_events") or [])[:5]
                if isinstance(ev, Mapping)
            ]
            dq_clean = [
                {"code": w.get("code"), "message": w.get("message")}
                for w in (tree.get("data_quality_warnings") or [])[:4]
                if isinstance(w, Mapping)
            ]
            headline = str(
                l0.get("phrase")
                or tree.get("headline")
                or tree.get("summary")
                or (str(tree.get("summary_markdown") or "").strip().splitlines()[0] if tree.get("summary_markdown") else "")
            ).strip()
            attribution_summaries.append(
                {
                    "metric_key": tree.get("metric_key"),
                    "metric_name": tree.get("metric_name"),
                    "verdict": tree.get("verdict") or "",
                    "scope_label": tree.get("scope_label") or l0.get("scope_label") or "",
                    "scope_filters": dict(tree.get("scope_filters") or l0.get("scope_filters") or {}),
                    "base_period": tree.get("base_period") or l0.get("base_period") or "",
                    "target_period": tree.get("target_period") or l0.get("target_period") or "",
                    "attribution_run_id": tree.get("attribution_run_id") or "",
                    "headline": headline[:300],
                    "l1_factors": factors_clean,
                    "anomalous_cohort": list((l2.get("anomalous_cohort") or [])[:6]),
                    "enriched_events": events_clean,
                    "data_quality_warnings": dq_clean,
                }
            )

    matched_metrics: list[dict[str, Any]] = []
    seen_mk: set[str] = set()
    try:
        cand = await resolve_candidate_metric_for_turn(db, turn=turn_row)
        if cand is not None and (allowed_sids is None or cand.source_id in allowed_sids):
            cls = classify_metric_decisionability(
                key=cand.key,
                name=cand.name,
                description=getattr(cand, "description", "") or "",
                table_name=getattr(cand, "table_name", "") or "",
                unit=cand.unit or "",
                explicit_role=getattr(cand, "decision_role", None),
            )
            seen_mk.add(cand.key)
            matched_metrics.append(
                {
                    "key": cand.key,
                    "name": cand.name,
                    "unit": cand.unit or "",
                    "description": getattr(cand, "description", "") or "",
                    "table_name": getattr(cand, "table_name", "") or "",
                    "decision_role": cls["decision_role"],
                    "decision_role_label": cls["decision_role_label"],
                    "actionable": cls["actionable"],
                    "dimension": cls["dimension"],
                }
            )
    except Exception:  # noqa: BLE001
        pass

    try:
        all_metrics = await list_metrics(db, status="enabled")
        q_low = str(getattr(turn_row, "question", "") or "").lower()
        t_set = {t.lower() for t in tables_used}
        for m in all_metrics:
            if m.key in seen_mk:
                continue
            if allowed_sids is not None and m.source_id not in allowed_sids:
                continue
            cls = classify_metric_decisionability(
                key=m.key,
                name=m.name,
                description=getattr(m, "description", "") or "",
                table_name=getattr(m, "table_name", "") or "",
                unit=m.unit or "",
                explicit_role=getattr(m, "decision_role", None),
            )
            if not cls["actionable"]:
                continue
            m_tbl = str(getattr(m, "table_name", "") or "").lower()
            m_tokens = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in (m.aliases or [])]]
            if (m_tbl and m_tbl in t_set) or any(tok and len(tok) >= 2 and tok in q_low for tok in m_tokens):
                seen_mk.add(m.key)
                matched_metrics.append(
                    {
                        "key": m.key,
                        "name": m.name,
                        "unit": m.unit or "",
                        "description": getattr(m, "description", "") or "",
                        "table_name": getattr(m, "table_name", "") or "",
                        "decision_role": cls["decision_role"],
                        "decision_role_label": cls["decision_role_label"],
                        "actionable": cls["actionable"],
                        "dimension": cls["dimension"],
                    }
                )
                if len(matched_metrics) >= 4:
                    break
    except Exception:  # noqa: BLE001
        pass

    suggested_entities: list[str] = []
    try:
        all_ents = await list_entities(db)
        ds_ids_used = {ds_by_name[n].id for n in datasources_used if n in ds_by_name}
        q_low = str(getattr(turn_row, "question", "") or "").lower()
        for ent in all_ents:
            ent_sids = {
                b.get("source_id")
                for b in (ent.bindings or [])
                if isinstance(b, Mapping) and b.get("source_id")
            }
            if (ent_sids & ds_ids_used) or (ent.label and ent.label.lower() in q_low):
                if ent.key not in suggested_entities:
                    suggested_entities.append(ent.key)
                    if len(suggested_entities) >= 3:
                        break
    except Exception:  # noqa: BLE001
        pass

    matched_metrics.sort(key=lambda m: (0 if m.get("actionable", True) else 1))
    actionable_matched = [m for m in matched_metrics if m.get("actionable", True)]
    raw_answer = str(getattr(turn_row, "answer", "") or "").strip()
    answer_excerpt = re.sub(r"\s+", " ", raw_answer)[:600]
    question_text = str(getattr(turn_row, "question", "") or "").strip()

    # 若当前轮是短追问或纠偏指令，回溯同会话中最近一个含完整业务意图的提问或会话标题作为 root_question
    root_question = question_text
    if _is_followup_or_correction(question_text):
        try:
            prev_turns = list(
                (
                    await db.execute(
                        select(ConversationTurn.question)
                        .where(ConversationTurn.conversation_id == turn_row.conversation_id)
                        .order_by(ConversationTurn.created_at.desc())
                        .limit(10)
                    )
                ).scalars()
            )
            found_prev = next(
                (
                    str(pq).strip()
                    for pq in prev_turns
                    if str(pq or "").strip() and not _is_followup_or_correction(str(pq))
                ),
                "",
            )
            if found_prev:
                root_question = found_prev
            else:
                conv_row = await db.get(Conversation, turn_row.conversation_id)
                conv_title = str(getattr(conv_row, "title", "") or "").strip()
                if conv_title and conv_title not in ("新对话", "Untitled", "New Chat"):
                    root_question = conv_title
        except Exception:  # noqa: BLE001
            pass

    return TurnContext(
        turn_id=turn_row.id,
        conversation_id=turn_row.conversation_id,
        question=question_text,
        root_question=root_question,
        answer_excerpt=answer_excerpt,
        query_count=len(ev_cat),
        datasources=datasources_used,
        tables=tables_used,
        queries=queries_summary,
        numeric_highlights=numeric_highlights,
        matched_metrics=matched_metrics,
        attribution_summaries=attribution_summaries,
        suggestions={
            "datasource": datasources_used[0] if datasources_used else "",
            "table": tables_used[0] if tables_used else "",
            "metric_keys": [m["key"] for m in actionable_matched[:2]],
            "entity_keys": suggested_entities[:2],
            "problem_hint": root_question or question_text,
        },
    )
