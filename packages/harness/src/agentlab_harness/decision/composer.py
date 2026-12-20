"""13m. `decision.composer` — 问题驱动（Problem-First）与数据/问数驱动（Data-First）决策建模起草器。

严格遵循企业决策智能规范「理解与建模归语言模型，计算与仿真归确定性引擎」与「严禁伪造或隐式补全参数」铁律：
1. **真实问数与数据取证**：完整读取 `ConversationTurn` 问数轮次快照、受管语义口径（保留真实名称、单位与时间序列波动）、
   数据源物理表（参考数据目录 `CatalogNote` 列语义，避免对存量列误做 `SUM` 或把人次强行换算为人民币营收）与标准业务实体；
2. **LLM 语义动态建模 + AST 确定性门禁**：若工作区已配置真实模型接入，则结合用户具体问题与实测数据上下文动态生成
   贴合该业务领域的候选方案、确定性 AST 公式、真实单位指标卡与不确定性分布，并通过 `validate_expression_ast` 与
   确定性干跑试算双门禁校验后才放行；
3. **跨行业诚实回退建模**：未配置模型或校验不通过时，按真实指标单位自动选择「非货币运营指标推演」或跨行业通用模型，
   明确区分「已查证真实事实」与「待业务确认的参考假设」，绝不把非制造业问题误判为工厂急单报价。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from agentlab_harness.decision.constraints import ConstraintSyntaxError, validate_expression_ast
from agentlab_harness.decision.schema import utc_iso
from agentlab_harness.decision.semantics import (
    FRAMING_SYSTEM_PROMPT,
    assess_decision_framing,
    build_framing_user_payload,
    classify_metric_decisionability,
    infer_dimension,
    normalize_llm_framing_result,
    validate_formula_dimensions,
)

logger = logging.getLogger(__name__)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_FRAMING_CACHE_MAX = 128
_FRAMING_CACHE_TTL_S = 600.0
_FRAMING_CACHE: OrderedDict[tuple[str, ...], tuple[float, dict[str, Any]]] = OrderedDict()


def _extract_message_text(resp: Any) -> str:
    """从 LangChain AIMessage / 任意响应对象提取纯文本正文，兼容 Anthropic 块列表并剥离 <think> 标签。"""
    raw = getattr(resp, "content", resp)
    if isinstance(raw, list):
        parts: list[str] = []
        for blk in raw:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, Mapping) and blk.get("type") in (None, "text") and blk.get("text"):
                parts.append(str(blk["text"]))
        text = "\n".join(parts)
    else:
        text = raw if isinstance(raw, str) else str(raw or "")
    return _THINK_TAG_RE.sub("", text).strip()


def _framing_cache_get(key: tuple[str, ...]) -> dict[str, Any] | None:
    item = _FRAMING_CACHE.get(key)
    if item is None:
        return None
    ts, val = item
    if (time.monotonic() - ts) >= _FRAMING_CACHE_TTL_S:
        _FRAMING_CACHE.pop(key, None)
        return None
    _FRAMING_CACHE.move_to_end(key)
    return dict(val)


def _framing_cache_put(key: tuple[str, ...], val: dict[str, Any]) -> None:
    _FRAMING_CACHE[key] = (time.monotonic(), dict(val))
    _FRAMING_CACHE.move_to_end(key)
    while len(_FRAMING_CACHE) > _FRAMING_CACHE_MAX:
        _FRAMING_CACHE.popitem(last=False)


async def _try_llm_assess_framing(
    db: Any,
    *,
    problem: str,
    mode: str = "problem",
    turn_context: Mapping[str, Any] | None = None,
    discovered_metrics: list[Mapping[str, Any]] | None = None,
    available_blueprints: list[Mapping[str, Any]] | None = None,
    has_explicit_blueprint: bool = False,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Gate 1 可决策性语义定界：优先由已配置的真实语言模型判断意图与生成建议议题，无模型或异常时安全回退确定性规则。"""
    fallback = assess_decision_framing(
        problem=problem,
        mode=mode,
        turn_context=turn_context,
        discovered_metrics=discovered_metrics,
        has_explicit_blueprint=has_explicit_blueprint,
    )
    if has_explicit_blueprint or not use_llm:
        return fallback

    clean_q = str(problem or "").strip()
    if not clean_q and turn_context is None:
        return fallback

    try:
        from langchain_core.messages import HumanMessage, SystemMessage
        from app.providers.budget import DEFAULT_FALLBACK_MAX_TOKENS, MAX_OUTPUT_TOKENS, wrap_budget_fallback
        from app.providers.factory import ModelSpec, build_chat_model, resolve_provider
        from app.providers.mock_model import MockChatModel
    except ImportError:
        return fallback

    try:
        provider = await resolve_provider(db, None, None)
    except Exception:  # noqa: BLE001
        return fallback
    if provider is None or getattr(provider, "kind", "") == "mock":
        return fallback

    model_id = str(provider.default_model or provider.name or "configured_llm")
    metrics_sig = ",".join(sorted(str(m.get("key") or "") for m in (discovered_metrics or [])[:8]))
    turn_q = str((turn_context or {}).get("question") or "")[:120]
    turn_tables = ",".join(sorted(str(t) for t in ((turn_context or {}).get("tables") or [])[:6]))
    cache_key = (str(provider.id or provider.name or ""), model_id, mode, clean_q, turn_q, turn_tables, metrics_sig)
    cached = _framing_cache_get(cache_key)
    if cached is not None:
        return cached

    try:
        spec = ModelSpec(provider=provider.name, temperature=0.0, max_tokens=MAX_OUTPUT_TOKENS)
        model = build_chat_model(provider, spec)
        if isinstance(model, MockChatModel):
            return fallback
        model = wrap_budget_fallback(
            model,
            spec,
            model_id,
            fallback=DEFAULT_FALLBACK_MAX_TOKENS,
            provider=provider,
        )
    except Exception:  # noqa: BLE001
        return fallback

    payload = build_framing_user_payload(
        problem=clean_q,
        mode=mode,
        turn_context=turn_context,
        discovered_metrics=discovered_metrics,
        available_blueprints=available_blueprints,
    )
    user_prompt = (
        "请判断以下请求是否已具备明确的可决策行动或经营改进目标，输出单个紧凑 JSON 对象"
        "（字段：intent_category, status, reason, refined_problem, "
        "suggested_framings: [{label, problem, blueprint_key}]）：\n"
        + json.dumps(payload, ensure_ascii=False)
    )

    try:
        resp = await asyncio.wait_for(
            model.ainvoke([SystemMessage(content=FRAMING_SYSTEM_PROMPT), HumanMessage(content=user_prompt)]),
            timeout=30.0,
        )
        text = _extract_message_text(resp)
        if not text:
            return fallback
        parsed = _extract_json_block(text)
        bp_keys = {
            str(b.get("key") or b.get("blueprint_id") or "")
            for b in (available_blueprints or [])
            if isinstance(b, Mapping)
        } - {""}
        normalized = normalize_llm_framing_result(
            parsed,
            fallback_result=fallback,
            model_id=model_id,
            available_blueprint_keys=bp_keys,
        )
        if normalized is None:
            return fallback
        _framing_cache_put(cache_key, normalized)
        return normalized
    except Exception as exc:  # noqa: BLE001
        logger.debug("Gate 1 LLM 定界判定回退确定性规则：%s", exc)
        return fallback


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


def _numeric_stats(values: list[float]) -> dict[str, Any]:
    clean = [v for v in values if math.isfinite(v)]
    if not clean:
        return {}
    latest = clean[-1]
    ordered = sorted(clean)
    n = len(ordered)
    mean = sum(ordered) / n
    var = sum((x - mean) ** 2 for x in ordered) / max(1, n - 1) if n > 1 else 0.0
    std = math.sqrt(max(0.0, var))
    cv = (std / abs(mean)) if abs(mean) > 1e-9 else 0.0

    def _q(p: float) -> float:
        pos = max(0.0, min(1.0, p)) * (n - 1)
        lo = int(math.floor(pos))
        hi = min(n - 1, lo + 1)
        frac = pos - lo
        return ordered[lo] * (1.0 - frac) + ordered[hi] * frac

    return {
        "count": n,
        "latest": round(latest, 4),
        "sum": round(sum(ordered), 4),
        "mean": round(mean, 4),
        "median": round(_q(0.5), 4),
        "std": round(std, 4),
        "cv": round(min(1.5, cv), 4),
        "min": round(ordered[0], 4),
        "p10": round(_q(0.1), 4),
        "p90": round(_q(0.9), 4),
        "max": round(ordered[-1], 4),
    }


_SQL_TABLE_RE = re.compile(r"\b(?:from|join)\s+([`\"']?[A-Za-z_][A-Za-z0-9_.]*[`\"']?)", re.IGNORECASE)


def _extract_tables_from_sql(sql_text: str) -> list[str]:
    found: list[str] = []
    for m in _SQL_TABLE_RE.finditer(sql_text or ""):
        raw = m.group(1).strip("`\"'")
        tbl = raw.split(".")[-1].strip()
        if tbl and tbl.lower() not in ("select", "where", "lateral", "unnest") and tbl not in found:
            found.append(tbl)
    return found


_CURRENCY_UNITS = ("元", "万元", "千元", "亿元", "cny", "rmb", "usd", "美元", "$", "¥")
_NON_MFG_VENUE_TOKENS = (
    "张园", "园区", "景区", "商场", "商圈", "门店", "客流", "人次", "快闪", "市集",
    "包场", "展览", "演出", "文旅", "酒店", "餐饮", "活动", "夜经济", "月报", "运营",
    "saas", "订阅", "会员", "app", "小程序", "流量", "曝光", "转化",
)
_EXPLICIT_MFG_TOKENS = ("产线", "加班工时", "bom", "插单", "排产", "车间", "工厂", "机台", "良率", "物料齐套")


def _is_currency_unit(unit: str | None) -> bool:
    u = str(unit or "").strip().lower()
    if not u:
        return False
    return any(tok in u for tok in _CURRENCY_UNITS)


def _classify_problem_archetype(
    problem: str,
    *,
    primary_unit: str = "",
    has_non_currency_metric: bool = False,
) -> str:
    """将自然语言问题与实测指标语义路由至最匹配的决策原型，杜绝非制造业问题误路由至工厂急单报价。"""
    q = str(problem or "").strip().lower()
    is_non_mfg_context = any(k in q for k in _NON_MFG_VENUE_TOKENS)

    if any(k in q for k in _EXPLICIT_MFG_TOKENS):
        return "mfg_rush_order"
    if "急单" in q and not is_non_mfg_context and not has_non_currency_metric:
        return "mfg_rush_order"
    if any(k in q for k in ("呆滞", "库龄", "清仓", "报废", "积压库存")):
        return "inv_slow_moving"
    if any(k in q for k in ("供货商", "采购份额", "账期", "双源")):
        return "proc_supplier_alloc"
    if any(k in q for k in ("预算分配", "渠道分配", "投放分配", "广告预算", "资源分配", "配额分配", "人力分配", "营销预算")):
        return "universal_allocation"
    if has_non_currency_metric or (
        any(k in q for k in ("客流", "人次", "到访", "快闪", "市集", "园区", "张园", "门店", "夜间", "包场", "活跃", "月报"))
        and not any(k in q for k in ("saas", "年付", "订阅"))
    ):
        return "metric_operations"
    if any(k in q for k in ("saas", "订阅", "续费", "年付", "会员", "套餐", "提价", "涨价", "打折", "折扣", "促销", "定价")):
        return "pricing_retention"
    if any(k in q for k in ("扩招", "招聘", "客服", "班次", "坐席", "sla", "容量", "服务器", "算力", "扩容")):
        return "capacity_sla"
    return "universal_general"


def _pick_best_table_column(
    col_stats: dict[str, dict[str, Any]],
    *,
    cat_entry: dict[str, Any] | None,
    problem: str,
) -> tuple[str | None, str, str, bool]:
    """结合数据目录说明与问题文本选出最贴切的业务数值列。

    返回 `(列名, 中文标签, 单位, 是否可累加 flow 列)`；绝不盲目挑选子项列或对存量列硬做 SUM。
    """
    if not col_stats:
        return None, "", "", False

    q_low = (problem or "").lower()
    cols_meta = (cat_entry or {}).get("columns") if isinstance(cat_entry, Mapping) else {}
    if not isinstance(cols_meta, Mapping):
        cols_meta = {}

    best_col: str | None = None
    best_score = -10_000.0
    best_label = ""
    best_unit = ""
    best_is_additive = True

    for cname, st in col_stats.items():
        clow = cname.lower()
        if clow.endswith(("id", "_id", "code", "year", "month", "day", "week", "flag", "status")):
            continue
        if st.get("max", 0) <= 0:
            continue
        cinfo = cols_meta.get(cname) if isinstance(cols_meta.get(cname), Mapping) else {}
        desc_obj = cinfo.get("description") if isinstance(cinfo, Mapping) else None
        desc_txt = str(desc_obj.get("value") if isinstance(desc_obj, Mapping) else (desc_obj or "")).strip()
        measure_obj = cinfo.get("measure") if isinstance(cinfo, Mapping) else None
        measure_val = str(measure_obj.get("value") if isinstance(measure_obj, Mapping) else (measure_obj or "")).strip().lower()
        unit_obj = cinfo.get("unit") if isinstance(cinfo, Mapping) else None
        unit_txt = str(unit_obj.get("value") if isinstance(unit_obj, Mapping) else (unit_obj or "")).strip()

        score = 10.0
        if any(k in clow for k in ("total", "sum", "all", "revenue", "sales", "amount", "gmv", "footfall", "visitor", "cnt", "count")):
            score += 30.0
        if "total" in clow or "合计" in desc_txt or "总" in desc_txt:
            score += 25.0
        if clow in q_low or (desc_txt and any(w in q_low for w in re.findall(r"[\u4e00-\u9fff]{2,}", desc_txt))):
            score += 40.0
        if any(k in clow for k in ("rate", "ratio", "pct", "share", "override", "diff")):
            score -= 18.0
        score += math.log10(max(1.0, abs(float(st.get("mean") or 0.0)) + 1.0))

        is_stock = measure_val in ("stock", "snapshot", "balance", "rate", "ratio") or any(
            k in clow for k in ("rate", "ratio", "pct", "avg", "mean", "on_hand", "stock", "price")
        )
        # 推断常见业务单位
        if not unit_txt:
            if any(k in clow for k in ("footfall", "visitor", "people", "guest", "zy_total")) or "客流" in desc_txt or "人" in desc_txt:
                unit_txt = "人"
            elif any(k in clow for k in ("cnt", "count", "action", "times")) or "次数" in desc_txt:
                unit_txt = "次"
            elif any(k in clow for k in ("rate", "ratio", "pct", "share")):
                unit_txt = "%"
            elif any(k in clow for k in ("rev", "sales", "amount", "cost", "profit", "price", "gmv", "cny")):
                unit_txt = "元"

        if score > best_score:
            best_score = score
            best_col = cname
            best_label = desc_txt[:24] if desc_txt else cname
            best_unit = unit_txt
            best_is_additive = not is_stock

    return best_col, best_label, best_unit, best_is_additive


async def inspect_turn_decision_context(
    db: Any,
    turn_id: str,
    *,
    allowed_sids: set[str] | None = None,
    use_llm: bool = True,
) -> dict[str, Any] | None:
    """读取问数轮次（`ConversationTurn`）的真实问题、回答摘要、查询快照统计与推荐预选资产。"""
    from sqlalchemy import select
    from app.api.conversations import ensure_conversation_access, turn_meta
    from app.chat.turn_attribution import _collect_turn_query_evidence, _resolve_candidate_metric_for_turn
    from app.data.entities import list_entities
    from app.data.semantic_metrics import list_metrics
    from app.db.models import ConversationTurn, DataSource

    clean_tid = str(turn_id or "").strip()
    if not clean_tid:
        return None

    turn_row = await db.get(ConversationTurn, clean_tid)
    if turn_row is None:
        return None
    await ensure_conversation_access(db, turn_row.conversation_id)

    ev_cat, snaps = await _collect_turn_query_evidence(db, turn=turn_row)
    meta = dict(turn_meta(turn_row) or {})

    datasources_used: list[str] = []
    tables_used: list[str] = []
    queries_summary: list[dict[str, Any]] = []
    numeric_highlights: list[dict[str, Any]] = []

    for alias, snap in snaps[:4]:
        src = str(snap.get("source") or "").strip()
        sql = str(snap.get("sql") or "").strip()
        cols = [str(c) for c in (snap.get("columns") or [])]
        rows = list(snap.get("rows") or [])
        if src and src not in datasources_used:
            datasources_used.append(src)
        for tbl in _extract_tables_from_sql(sql):
            if tbl not in tables_used:
                tables_used.append(tbl)
        col_stats: dict[str, dict[str, Any]] = {}
        for ci, cname in enumerate(cols):
            vals = [v for r in rows if isinstance(r, (list, tuple)) and ci < len(r) and (v := _safe_float(r[ci])) is not None]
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
                                "sum": st["sum"],
                                "count": st["count"],
                                "cv": st["cv"],
                            }
                        )
        sample_rows: list[dict[str, Any]] = []
        for r in rows[:3]:
            if isinstance(r, (list, tuple)):
                sample_rows.append({cols[i] if i < len(cols) else f"c{i}": r[i] for i in range(min(len(r), 8))})
            elif isinstance(r, Mapping):
                sample_rows.append(dict(list(r.items())[:8]))
        queries_summary.append(
            {
                "alias": alias,
                "source": src,
                "sql": sql[:500],
                "columns": cols[:12],
                "row_count": int(snap.get("row_count") if snap.get("row_count") is not None else len(rows)),
                "sample_rows": sample_rows,
                "numeric_stats": col_stats,
            }
        )

    # 匹配口径：优先归因树显式指标 -> grounding 命中指标 -> 表名/列名重叠 -> 问题文本匹配
    matched_metrics: list[dict[str, Any]] = []
    seen_mk: set[str] = set()
    try:
        all_metrics = await list_metrics(db, status="enabled")
    except Exception:  # noqa: BLE001
        all_metrics = []
    if allowed_sids is not None:
        all_metrics = [m for m in all_metrics if m.source_id in allowed_sids]
    metric_by_key = {m.key: m for m in all_metrics}

    def _add_metric(m_obj: Any) -> None:
        if m_obj is None or m_obj.key in seen_mk:
            return
        seen_mk.add(m_obj.key)
        cls = classify_metric_decisionability(
            key=m_obj.key,
            name=m_obj.name,
            description=getattr(m_obj, "description", "") or "",
            table_name=getattr(m_obj, "table_name", "") or "",
            unit=m_obj.unit or "",
        )
        matched_metrics.append(
            {
                "key": m_obj.key,
                "name": m_obj.name,
                "unit": m_obj.unit or "",
                "source_id": m_obj.source_id,
                "table_name": getattr(m_obj, "table_name", "") or "",
                "decision_role": cls["decision_role"],
                "decision_role_label": cls["decision_role_label"],
                "actionable": cls["actionable"],
                "dimension": cls["dimension"],
            }
        )

    attribution_summaries: list[dict[str, Any]] = []
    for tree in meta.get("attribution_trees") or []:
        if not isinstance(tree, Mapping):
            continue
        mk = str(tree.get("metric_key") or "").strip()
        if mk in metric_by_key:
            _add_metric(metric_by_key[mk])
        l0 = tree.get("stages", {}).get("l0_gate", {}) if isinstance(tree.get("stages"), Mapping) else {}
        attribution_summaries.append(
            {
                "metric_key": mk,
                "metric_name": str(tree.get("metric_name") or mk),
                "verdict": str(l0.get("verdict_code") or tree.get("verdict") or ""),
                "base_period": l0.get("base_period"),
                "base_value": l0.get("base_value"),
                "target_period": l0.get("target_period"),
                "target_value": l0.get("target_value"),
            }
        )

    grounding_meta = meta.get("grounding") if isinstance(meta.get("grounding"), Mapping) else {}
    for gm in (grounding_meta.get("metrics") or []) if isinstance(grounding_meta, Mapping) else []:
        if isinstance(gm, Mapping) and str(gm.get("key") or "") in metric_by_key:
            _add_metric(metric_by_key[str(gm["key"])])

    # 若查询命中了具体物理表，按表名与问题关键词优先匹配最相关的受管口径（避免把月报审计次数错配给客流查询）
    tables_low = {t.lower() for t in tables_used}
    q_low = str(getattr(turn_row, "question", "") or "").lower()
    if tables_low:
        scored_tbl_metrics: list[tuple[int, Any]] = []
        for m in all_metrics:
            mtbl = str(getattr(m, "table_name", "") or "").lower()
            if mtbl and mtbl in tables_low:
                sc = 10
                if "total" in m.key.lower() or "合计" in (m.name or "") or "总" in (m.name or ""):
                    sc += 15
                tokens = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in (m.aliases or [])]]
                if any(t and len(t) >= 2 and t in q_low for t in tokens):
                    sc += 25
                scored_tbl_metrics.append((sc, m))
        scored_tbl_metrics.sort(key=lambda x: x[0], reverse=True)
        for _, m in scored_tbl_metrics[:3]:
            _add_metric(m)

    if not matched_metrics:
        cand = await _resolve_candidate_metric_for_turn(db, turn=turn_row)
        if cand is not None and cand.key in metric_by_key:
            _add_metric(cand)

    # 匹配同一数据源下关联的业务实体
    ds_ids_used: set[str] = set()
    if datasources_used:
        ds_rows = list((await db.execute(select(DataSource).where(DataSource.name.in_(datasources_used)))).scalars())
        ds_ids_used = {d.id for d in ds_rows}
    suggested_entities: list[str] = []
    try:
        all_ents = await list_entities(db)
        for ent in all_ents:
            ent_sids = {b.get("source_id") for b in (ent.bindings or []) if isinstance(b, Mapping) and b.get("source_id")}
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
    answer_excerpt = re.sub(r"\s+", " ", raw_answer)[:420]
    question_text = str(getattr(turn_row, "question", "") or "").strip()
    avail_bps: list[dict[str, Any]] = []
    try:
        from agentlab_harness.decision import get_active_decision_engine

        avail_bps = get_active_decision_engine().blueprints.list(status="published")
    except Exception:  # noqa: BLE001
        pass

    framing_preview = await _try_llm_assess_framing(
        db,
        problem=question_text,
        mode="turn",
        turn_context={"question": question_text, "answer_excerpt": answer_excerpt, "tables": tables_used},
        discovered_metrics=matched_metrics,
        available_blueprints=avail_bps,
        use_llm=use_llm,
    )

    return {
        "turn_id": turn_row.id,
        "conversation_id": turn_row.conversation_id,
        "question": question_text,
        "answer_excerpt": answer_excerpt,
        "query_count": len(ev_cat),
        "datasources": datasources_used,
        "tables": tables_used,
        "queries": queries_summary,
        "numeric_highlights": numeric_highlights,
        "matched_metrics": matched_metrics,
        "attribution_summaries": attribution_summaries,
        "framing_preview": framing_preview,
        "suggestions": {
            "datasource": datasources_used[0] if datasources_used else "",
            "table": tables_used[0] if tables_used else "",
            "metric_keys": [m["key"] for m in actionable_matched[:2]],
            "entity_keys": suggested_entities[:2],
            "problem_hint": question_text if framing_preview.get("status") == "ready" else "",
        },
    }


def _build_metric_operations_draft(
    problem: str,
    *,
    metric_label: str,
    metric_unit: str,
    baseline_value: float,
    empirical_std_pct: float,
    baseline_source: str,
    is_baseline_grounded: bool,
) -> dict[str, Any]:
    """跨行业非货币/商业运营指标情景草案（客流、活跃、门店、园区、文旅、工单、点击、转化等）。

    全程保留指标真实业务名称与真实计量单位（如「人」「人次」「次」「单」），绝不强行换算为人民币营收或工厂套数。
    """
    unit = metric_unit.strip() or "单位"
    label = metric_label.strip() or "核心业务指标"
    base_val = max(1.0, float(baseline_value))
    vol_std = max(0.06, min(0.35, float(empirical_std_pct)))

    # 预算参考值：若问题文本显式给出预算上限（如「预算不超过 8 万元」），优先按用户声明解析；否则按真实基线规模等比缩放
    explicit_budget: float | None = None
    if problem:
        bm = re.search(
            r"(?:预算|投入|费用|花费|成本|上限|不超过|控制在)[^0-9]{0,8}(\d+(?:\.\d+)?)\s*(万|千|元)",
            problem,
        )
        if bm:
            raw_num = float(bm.group(1))
            mult = 10000.0 if bm.group(2) == "万" else (1000.0 if bm.group(2) == "千" else 1.0)
            cand_b = raw_num * mult
            if 100.0 <= cand_b <= 1e9:
                explicit_budget = round(cand_b, 2)

    default_unit_val = 25.0 if unit in ("人", "人次") else 50.0
    if explicit_budget is not None:
        default_budget = explicit_budget
        max_budget_cap = explicit_budget
    else:
        expected_inc_val = base_val * 0.18 * default_unit_val
        raw_budget = max(100.0, min(500000.0, expected_inc_val * 0.55))
        default_budget = round(raw_budget, -3) if raw_budget >= 2000 else round(raw_budget, -1)
        max_budget_cap = round(max(default_budget * 1.5, 1000.0), 2)
    is_venue_ctx = any(k in f"{problem} {label}".lower() for k in ("张园", "园区", "客流", "门店", "市集", "快闪", "夜间"))
    shock_note = "衡量天气、节假日或自然波动导致实际拉动偏离预期的程度" if is_venue_ctx else "衡量外部业务环境波动导致实际拉动偏离预期的程度"
    risk_note = "衡量现场分流、体验下滑或转化损耗抵消增长效果的风险" if is_venue_ctx else "衡量执行摩擦或转化损耗抵消增长效果的风险"

    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "metric_operations",
        "archetype_label": f"商业运营与「{label}」增长干预权衡",
        "trigger_event": problem or f"围绕「{label}」当前实测基线评估多种运营干预方案的投入产出与波动风险",
        "facts": {
            "baseline_metric": round(base_val, 2),
            "target_uplift_pct": 0.18,
            "action_budget_cny": default_budget,
            "unit_economic_value_cny": default_unit_val,
            "approver_role": "业务运营负责人与财务分析联合审批",
            "options_spec": [
                {
                    "option_id": "OPT-1",
                    "summary": f"重点专题运营干预（按 100% 计划预算全量推进，全力拉动「{label}」）",
                    "is_baseline": False,
                    "params": {
                        "uplift_factor": 1.0,
                        "budget_ratio": 1.0,
                        "execution_risk": 0.14,
                    },
                    "trade_offs": [f"对「{label}」拉动上限最高，但单次预算敞口与外部波动风险最大"],
                },
                {
                    "option_id": "OPT-2",
                    "summary": f"分阶段精准试点（按 55% 计划预算投入，先在核心场景小范围验证再放量）",
                    "is_baseline": False,
                    "params": {
                        "uplift_factor": 0.72,
                        "budget_ratio": 0.55,
                        "execution_risk": 0.06,
                    },
                    "trade_offs": ["投入产出比与抗波动稳健性最佳，但峰值拉升幅度略低于全量投入方案"],
                },
                {
                    "option_id": "OPT-3",
                    "summary": f"维持常规运营，不新增专项预算（基线方案，参考「{label}」自然均值）",
                    "is_baseline": True,
                    "params": {
                        "uplift_factor": 0.0,
                        "budget_ratio": 0.0,
                        "execution_risk": 0.0,
                    },
                    "trade_offs": ["零新增预算消耗与执行风险，但难以扭转下滑趋势或释放旺季增量"],
                },
            ],
            "metric_formulas": {
                "projected_metric": "baseline_metric * max(0.3, 1 + target_uplift_pct * uplift_factor * (1 + demand_shock) - execution_risk * max(0, risk_shock))",
                "incremental_metric": "projected_metric - baseline_metric",
                "action_spend_cny": "action_budget_cny * budget_ratio * (1 + cost_shock)",
                "estimated_net_value_cny": "incremental_metric * unit_economic_value_cny - action_spend_cny",
            },
            "ui_metrics_spec": [
                {"key": "projected_metric", "label": f"预计{label}", "unit": unit, "format": "number", "direction": "maximize"},
                {"key": "incremental_metric", "label": "较基线增量", "unit": unit, "format": "number", "direction": "maximize"},
                {"key": "action_spend_cny", "label": "预计干预预算", "unit": "元", "format": "currency_cny", "direction": "minimize"},
                {"key": "estimated_net_value_cny", "label": "综合净贡献估算", "unit": "元", "format": "currency_cny", "direction": "maximize"},
            ],
            "assumptions_spec": [
                {
                    "key": "demand_shock",
                    "label": f"「{label}」外部环境与需求波动",
                    "value": 0.0,
                    "unit": "比例",
                    "range": [-0.4, 0.4],
                    "note": shock_note,
                },
                {
                    "key": "cost_shock",
                    "label": "活动/运营执行超支系数",
                    "value": 0.0,
                    "unit": "比例",
                    "range": [-0.15, 0.45],
                    "note": "衡量物料、场地、推广或加派人力实际花费高于预算的比例",
                },
                {
                    "key": "risk_shock",
                    "label": "执行转化不及预期风险系数",
                    "value": 0.0,
                    "unit": "比例",
                    "range": [-0.3, 0.8],
                    "note": risk_note,
                },
            ],
            "rollback_or_followup": f"执行后请按日/周追踪「{label}」真实观测值与预算消耗，及时回填实际结果完成偏差校准。",
        },
        "objectives": [
            {"name": "estimated_net_value_cny", "direction": "maximize", "weight": 0.60},
            {"name": "projected_metric", "direction": "maximize", "weight": 0.40},
        ],
        "hard_constraints": [
            "action_spend_cny <= policy_max_investment_cny",
            "projected_metric >= baseline_metric * 0.85",
        ],
        "policy_overrides": {
            "max_investment_cny": max_budget_cap,
        },
        "stress_distributions": [
            {"variable": "demand_shock", "label": f"「{label}」历史波动分布", "kind": "normal", "mean": 0.0, "std": round(vol_std, 4), "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "执行预算超支波动", "kind": "triangular", "mean": 0.03, "std": 0.06, "low": -0.08, "mode": 0.02, "high": 0.22, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "执行损耗风险波动", "kind": "normal", "mean": 0.0, "std": 0.20, "low": -0.4, "high": 0.8, "apply_mode": "absolute"},
        ],
        "editable_facts": [
            {
                "key": "baseline_metric",
                "label": f"基准「{label}」水平",
                "value": round(base_val, 2),
                "unit": unit,
                "source": baseline_source,
                "is_assumption": not is_baseline_grounded,
                "hint": "已从实测数据/问数快照自动带入，可直接核对" if is_baseline_grounded else "当前未绑定历史表，请替换为真实基准值",
            },
            {
                "key": "action_budget_cny",
                "label": "计划专项干预预算（全量方案）",
                "value": default_budget,
                "unit": "元",
                "source": "待业务确认参考假设",
                "is_assumption": True,
                "hint": "请填入本次活动、推广或运营改造的实际预算上限",
            },
            {
                "key": "target_uplift_pct",
                "label": "全量方案预期提升幅度",
                "value": 0.18,
                "unit": "%",
                "is_percent": True,
                "source": "待业务确认参考假设",
                "is_assumption": True,
                "hint": "直接填写百分数（如 18 表示 +18%），参考过往同类活动效果",
            },
            {
                "key": "unit_economic_value_cny",
                "label": f"每新增 1 {unit} 的综合商业贡献",
                "value": default_unit_val,
                "unit": f"元/{unit}",
                "source": "待业务确认参考假设",
                "is_assumption": True,
                "hint": "例如客单消费贡献、商户分成折算或品牌价值折算",
            },
        ],
    }


def _build_pricing_retention_draft(
    problem: str,
    *,
    base_revenue: float,
    base_cost: float,
    empirical_std_pct: float,
    is_baseline_grounded: bool,
    baseline_source: str,
) -> dict[str, Any]:
    """跨行业通用定价 / 续费折扣 / 套餐提价情景草案（SaaS、电商、零售、B2B 服务通用）。"""
    rev = max(10000.0, base_revenue)
    cost = max(0.0, min(rev * 0.85, base_cost))
    demand_std = max(0.06, min(0.30, empirical_std_pct))
    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "pricing_retention",
        "archetype_label": "跨行业定价、折扣与客户留存权衡",
        "trigger_event": problem or "评估价格/折扣策略调整对收入、客户留存与净利的综合影响",
        "facts": {
            "base_revenue": round(rev, 2),
            "base_cost": round(cost, 2),
            "options_spec": [
                {
                    "option_id": "OPT-1",
                    "summary": "激进让利换增长（降价/年付折扣 15%，全力拉动转化与续费）",
                    "is_baseline": False,
                    "params": {"price_change_pct": -0.15, "volume_uplift_pct": 0.24, "churn_delta_pct": -0.03, "campaign_cost_cny": round(rev * 0.03, 2)},
                    "trade_offs": ["短期现金回款与客户规模增长最快，但单位毛利率明显稀释"],
                },
                {
                    "option_id": "OPT-2",
                    "summary": "分层精细化定价（核心高价值客群稳价/微调 + 阶梯优惠 6%）",
                    "is_baseline": False,
                    "params": {"price_change_pct": -0.06, "volume_uplift_pct": 0.12, "churn_delta_pct": -0.02, "campaign_cost_cny": round(rev * 0.015, 2)},
                    "trade_offs": ["兼顾净利水平与留存改善，抗需求波动能力最强"],
                },
                {
                    "option_id": "OPT-3",
                    "summary": "定向提价升级（提价 8%，同步增加高阶权益）",
                    "is_baseline": False,
                    "params": {"price_change_pct": 0.08, "volume_uplift_pct": -0.02, "churn_delta_pct": 0.04, "campaign_cost_cny": round(rev * 0.02, 2)},
                    "trade_offs": ["单客毛利最高，但若弹性超预期可能引发老客流失"],
                },
                {
                    "option_id": "OPT-4",
                    "summary": "维持现行定价体系不变（基线方案）",
                    "is_baseline": True,
                    "params": {"price_change_pct": 0.0, "volume_uplift_pct": 0.0, "churn_delta_pct": 0.0, "campaign_cost_cny": 0.0},
                    "trade_offs": ["零客群摩擦与执行成本，但未释放增长与提效空间"],
                },
            ],
            "metric_formulas": {
                "projected_revenue_cny": "base_revenue * (1 + price_change_pct) * max(0.2, 1 + volume_uplift_pct * (1 + demand_shock) - churn_delta_pct * (1 + risk_shock))",
                "net_value_cny": "projected_revenue_cny - base_cost * max(0.3, 1 + volume_uplift_pct * 0.55) * (1 + cost_shock) - campaign_cost_cny",
                "margin_rate": "net_value_cny / max(1, projected_revenue_cny)",
                "cash_outflow_cny": "campaign_cost_cny",
            },
            "ui_metrics_spec": [
                {"key": "net_value_cny", "label": "预计净利", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                {"key": "projected_revenue_cny", "label": "预计营收", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                {"key": "margin_rate", "label": "净利率", "unit": "%", "format": "percent", "direction": "maximize"},
                {"key": "cash_outflow_cny", "label": "促销与权益投入", "unit": "元", "format": "currency_cny", "direction": "minimize"},
            ],
        },
        "objectives": [
            {"name": "net_value_cny", "direction": "maximize", "weight": 0.65},
            {"name": "margin_rate", "direction": "maximize", "weight": 0.35},
        ],
        "hard_constraints": [
            "margin_rate >= policy_min_margin_rate",
            "cash_outflow_cny <= policy_max_investment_cny",
        ],
        "policy_overrides": {
            "min_margin_rate": 0.15,
            "max_investment_cny": round(max(100000.0, rev * 0.10), 2),
        },
        "stress_distributions": [
            {"variable": "demand_shock", "label": "价格弹性/需求响应波动", "kind": "normal", "mean": 0.0, "std": round(demand_std, 4), "low": -0.5, "high": 0.5, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "交付与履约成本波动", "kind": "triangular", "mean": 0.02, "std": 0.05, "low": -0.08, "mode": 0.01, "high": 0.18, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "客户流失敏感度波动", "kind": "normal", "mean": 0.0, "std": 0.25, "low": -0.5, "high": 1.0, "apply_mode": "absolute"},
        ],
        "editable_facts": [
            {
                "key": "base_revenue",
                "label": "基准周期营收",
                "value": round(rev, 2),
                "unit": "元",
                "source": baseline_source,
                "is_assumption": not is_baseline_grounded,
            },
            {
                "key": "base_cost",
                "label": "基准周期成本",
                "value": round(cost, 2),
                "unit": "元",
                "source": "待业务确认参考假设",
                "is_assumption": True,
            },
        ],
    }


def _build_capacity_sla_draft(
    problem: str,
    *,
    base_revenue: float,
    base_cost: float,
    empirical_std_pct: float,
    is_baseline_grounded: bool,
    baseline_source: str,
) -> dict[str, Any]:
    """跨行业服务容量 / 人力扩编 / 算力扩容与 SLA 违约风险权衡草案。"""
    rev = max(10000.0, base_revenue)
    cost = max(0.0, min(rev * 0.85, base_cost))
    vol_std = max(0.08, min(0.35, empirical_std_pct))
    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "capacity_sla",
        "archetype_label": "服务/人力/算力容量规划与 SLA 违约风险权衡",
        "trigger_event": problem or "评估服务容量/人力扩容方案对 SLA 违约赔付、运营成本与净收益的影响",
        "facts": {
            "base_revenue": round(rev, 2),
            "base_cost": round(cost, 2),
            "sla_penalty_base": round(rev * 0.08, 2),
            "options_spec": [
                {
                    "option_id": "OPT-1",
                    "summary": "一步到位全量扩容（+35% 固定容量，几乎消除高峰 SLA 违约）",
                    "is_baseline": False,
                    "params": {"fixed_expand_cost": round(cost * 0.16, 2), "capacity_gain": 0.35, "sla_reduction": 0.88, "revenue_capture": 0.09},
                    "trade_offs": ["服务稳定性最高，但淡季固定人力/资源闲置成本偏高"],
                },
                {
                    "option_id": "OPT-2",
                    "summary": "核心固定扩容 + 弹性外包/云伸缩（+20% 固定 + 峰值弹性兜底）",
                    "is_baseline": False,
                    "params": {"fixed_expand_cost": round(cost * 0.09, 2), "capacity_gain": 0.25, "sla_reduction": 0.72, "revenue_capture": 0.07},
                    "trade_offs": ["成本结构弹性最佳，但在极端连续峰值下存在少量溢出成本"],
                },
                {
                    "option_id": "OPT-3",
                    "summary": "维持现有容量不扩容（基线方案）",
                    "is_baseline": True,
                    "params": {"fixed_expand_cost": 0.0, "capacity_gain": 0.0, "sla_reduction": 0.0, "revenue_capture": 0.0},
                    "trade_offs": ["零新增固定投入，但需求高峰期面临 SLA 违约赔付与客诉流失"],
                },
            ],
            "metric_formulas": {
                "sla_loss_cny": "sla_penalty_base * max(0, 1 - sla_reduction) * max(0.2, 1 + demand_shock * 1.6 + risk_shock)",
                "net_value_cny": "base_revenue * (1 + revenue_capture * (1 + demand_shock)) - base_cost * (1 + cost_shock) - fixed_expand_cost - sla_loss_cny",
                "margin_rate": "net_value_cny / max(1, base_revenue * (1 + revenue_capture * (1 + demand_shock)))",
                "cash_outflow_cny": "fixed_expand_cost",
            },
            "ui_metrics_spec": [
                {"key": "net_value_cny", "label": "预计净收益", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                {"key": "sla_loss_cny", "label": "预计 SLA 违约损失", "unit": "元", "format": "currency_cny", "direction": "minimize"},
                {"key": "margin_rate", "label": "净利率", "unit": "%", "format": "percent", "direction": "maximize"},
                {"key": "cash_outflow_cny", "label": "新增固定投入", "unit": "元", "format": "currency_cny", "direction": "minimize"},
            ],
        },
        "objectives": [
            {"name": "net_value_cny", "direction": "maximize", "weight": 0.6},
            {"name": "sla_loss_cny", "direction": "minimize", "weight": 0.4},
        ],
        "hard_constraints": [
            "margin_rate >= policy_min_margin_rate",
            "cash_outflow_cny <= policy_max_investment_cny",
        ],
        "policy_overrides": {
            "min_margin_rate": 0.12,
            "max_investment_cny": round(max(100000.0, cost * 0.25), 2),
        },
        "stress_distributions": [
            {"variable": "demand_shock", "label": "业务峰值流量/工单波动", "kind": "lognormal", "mean": 0.0, "std": round(vol_std, 4), "low": -0.35, "high": 0.80, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "单位人力/资源费率波动", "kind": "normal", "mean": 0.02, "std": 0.05, "low": -0.10, "high": 0.25, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "SLA 违约触发放大系数", "kind": "triangular", "mean": 0.05, "std": 0.15, "low": -0.20, "mode": 0.0, "high": 0.60, "apply_mode": "absolute"},
        ],
        "editable_facts": [
            {"key": "base_revenue", "label": "基准周期业务收入", "value": round(rev, 2), "unit": "元", "source": baseline_source, "is_assumption": not is_baseline_grounded},
            {"key": "base_cost", "label": "基准周期运营成本", "value": round(cost, 2), "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
            {"key": "sla_penalty_base", "label": "高峰 SLA 违约基准风险敞口", "value": round(rev * 0.08, 2), "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
        ],
    }


def _build_general_universal_draft(
    problem: str,
    *,
    base_revenue: float,
    base_cost: float,
    empirical_std_pct: float,
    is_baseline_grounded: bool,
    baseline_source: str,
) -> dict[str, Any]:
    rev = max(10000.0, base_revenue)
    cost = max(0.0, min(rev * 0.85, base_cost))
    inv = round(rev * 0.09, 2)
    std_v = max(0.06, min(0.30, empirical_std_pct))
    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "universal_general",
        "archetype_label": "跨行业多目标行动方案与风险分布推演",
        "trigger_event": problem or "针对当前业务基准与目标约束对比候选行动方案",
        "facts": {
            "base_revenue": round(rev, 2),
            "base_cost": round(cost, 2),
            "investment_cny": inv,
            "expected_uplift_pct": 0.16,
            "churn_risk_pct": 0.03,
            "cost_delta_pct": 0.04,
        },
        "objectives": [
            {"name": "net_value_cny", "direction": "maximize", "weight": 0.65},
            {"name": "margin_rate", "direction": "maximize", "weight": 0.35},
        ],
        "hard_constraints": [
            "margin_rate >= policy_min_margin_rate",
            "cash_outflow_cny <= policy_max_investment_cny",
        ],
        "policy_overrides": {
            "min_margin_rate": 0.12,
            "max_investment_cny": round(max(200000.0, rev * 0.20), 2),
        },
        "stress_distributions": [
            {"variable": "demand_shock", "label": "业务需求/收入波动（实测拟合或基准假设）", "kind": "normal", "mean": 0.0, "std": round(std_v, 4), "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "执行与运营成本波动", "kind": "triangular", "mean": 0.03, "std": 0.07, "low": -0.10, "mode": 0.02, "high": 0.25, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "执行偏差/客户流失波动", "kind": "normal", "mean": 0.0, "std": 0.18, "low": -0.40, "high": 0.80, "apply_mode": "absolute"},
        ],
        "editable_facts": [
            {"key": "base_revenue", "label": "基准周期收入/产出", "value": round(rev, 2), "unit": "元", "source": baseline_source, "is_assumption": not is_baseline_grounded},
            {"key": "base_cost", "label": "基准周期成本", "value": round(cost, 2), "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
            {"key": "investment_cny", "label": "计划新增投入", "value": inv, "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
            {"key": "expected_uplift_pct", "label": "预期产出提升幅度", "value": 0.16, "unit": "%", "is_percent": True, "source": "待业务确认参考假设", "is_assumption": True},
        ],
    }


def _extract_json_block(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    candidate = fenced.group(1) if fenced else raw
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _validate_and_normalize_llm_draft(
    parsed: dict[str, Any],
    *,
    clean_problem: str,
    empirical_cv: float,
) -> dict[str, Any] | None:
    """严格校验 LLM 动态生成的决策模型：AST 语法安全校验 + 确定性干跑试算，全部通过方可采用。"""
    from agentlab_harness.decision.universal import _universal_eval_action

    raw_opts = parsed.get("options_spec")
    raw_formulas = parsed.get("metric_formulas")
    raw_facts = parsed.get("baseline_facts")
    if not isinstance(raw_opts, list) or len(raw_opts) < 2:
        return None
    if not isinstance(raw_formulas, Mapping) or not raw_formulas:
        return None
    if not isinstance(raw_facts, Mapping):
        return None

    numeric_facts: dict[str, float] = {}
    editable_facts: list[dict[str, Any]] = []
    for k, v in raw_facts.items():
        key = re.sub(r"[^A-Za-z0-9_]", "_", str(k).strip())
        if not key or key.startswith("_") or key in ("options_spec", "metric_formulas", "ui_metrics_spec", "assumptions_spec"):
            continue
        if isinstance(v, Mapping):
            fv = _safe_float(v.get("value"))
            if fv is None:
                continue
            numeric_facts[key] = round(fv, 4)
            editable_facts.append(
                {
                    "key": key,
                    "label": str(v.get("label") or key).strip()[:40],
                    "value": round(fv, 4),
                    "unit": str(v.get("unit") or "").strip()[:16],
                    "source": str(v.get("source") or ("待业务确认参考假设" if v.get("is_assumption", True) else "实测业务数据")).strip()[:48],
                    "is_assumption": bool(v.get("is_assumption", True)),
                    "hint": str(v.get("hint") or "").strip()[:100],
                }
            )
        else:
            fv = _safe_float(v)
            if fv is None:
                continue
            numeric_facts[key] = round(fv, 4)
            editable_facts.append(
                {
                    "key": key,
                    "label": key,
                    "value": round(fv, 4),
                    "unit": "",
                    "source": "待业务确认参考假设",
                    "is_assumption": True,
                }
            )
    if not numeric_facts:
        return None

    def _flatten_llm_expr(raw_expr: str) -> str:
        s = re.sub(r"\b(?:baseline_facts|facts|option\.params|options_spec|params)\.([A-Za-z][A-Za-z0-9_]*)\b", r"\1", raw_expr)
        s = re.sub(r"\bpolicy_overrides\.([A-Za-z][A-Za-z0-9_]*)\b", r"policy_\1", s)
        return s

    clean_formulas: dict[str, str] = {}
    for mk, expr in list(raw_formulas.items())[:8]:
        mkey = re.sub(r"[^A-Za-z0-9_]", "_", str(mk).strip())
        sexpr = _flatten_llm_expr(str(expr or "").strip())
        if not mkey or not sexpr:
            continue
        try:
            validate_expression_ast(sexpr)
        except ConstraintSyntaxError:
            return None
        clean_formulas[mkey] = sexpr
    if not clean_formulas:
        return None

    clean_opts: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_opts[:5], start=1):
        if not isinstance(item, Mapping):
            continue
        summary = str(item.get("summary") or "").strip()
        if not summary:
            continue
        params_raw = item.get("params") if isinstance(item.get("params"), Mapping) else {}
        params: dict[str, float] = {}
        for pk, pv in params_raw.items():
            pkey = re.sub(r"[^A-Za-z0-9_]", "_", str(pk).strip())
            fv = _safe_float(pv)
            if pkey and fv is not None:
                params[pkey] = round(fv, 4)
        clean_opts.append(
            {
                "option_id": f"OPT-{idx}",
                "summary": summary[:120],
                "is_baseline": bool(item.get("is_baseline", False)),
                "params": params,
                "trade_offs": [str(t).strip()[:120] for t in (item.get("trade_offs") or []) if str(t).strip()][:3]
                or ["请结合十万级风险分布与核心指标权衡"],
            }
        )
    if len(clean_opts) < 2:
        return None
    if not any(o["is_baseline"] for o in clean_opts):
        clean_opts[-1]["is_baseline"] = True

    # 解析 policy_overrides 与 hard_constraints
    policy_overrides: dict[str, float] = {}
    if isinstance(parsed.get("policy_overrides"), Mapping):
        for pk, pv in parsed["policy_overrides"].items():
            pkey = re.sub(r"[^A-Za-z0-9_]", "_", str(pk).strip())
            fv = _safe_float(pv)
            if pkey and fv is not None:
                policy_overrides[pkey] = round(fv, 4)

    hard_constraints: list[str] = []
    for expr in (parsed.get("hard_constraints") or [])[:4]:
        sexpr = _flatten_llm_expr(str(expr or "").strip())
        if not sexpr:
            continue
        try:
            validate_expression_ast(sexpr)
            hard_constraints.append(sexpr)
        except ConstraintSyntaxError:
            continue

    # 编译期量纲一致性校验：防止 LLM 混算不同物理量纲（如 人次 + 元）
    var_dims: dict[str, Any] = {}
    for ef in editable_facts:
        var_dims[str(ef["key"])] = infer_dimension(unit=str(ef.get("unit") or ""), key=str(ef["key"]), label=str(ef.get("label") or ""))
    dim_check = validate_formula_dimensions(clean_formulas, var_dims, hard_constraints)
    if not dim_check["ok"]:
        return None

    # 干跑每个方案的确定性 AST 求值，确保零 KeyError / NaN / 全零死公式
    facts_payload: dict[str, Any] = {
        **numeric_facts,
        "_fact_dimensions": var_dims,
        "options_spec": clean_opts,
        "metric_formulas": clean_formulas,
    }
    eval_outputs: list[dict[str, float]] = []
    for opt in clean_opts:
        res = _universal_eval_action(
            {**opt["params"], "_formulas": clean_formulas},
            facts_payload,
            policy_overrides,
            {"demand_shock": 0.0, "cost_shock": 0.0, "risk_shock": 0.0},
        )
        pm = res.get("projected_metrics") or {}
        if not pm or any(not math.isfinite(float(v)) for v in pm.values()):
            return None
        eval_outputs.append(pm)

    # 至少有 1 项指标在各方案间存在可区分差异
    has_diff = any(
        len({round(pm.get(mk, 0.0), 4) for pm in eval_outputs}) >= 2
        for mk in clean_formulas
    )
    if not has_diff:
        return None

    # 规范化 objectives（确保全在 clean_formulas 内，权重归一化为 1）
    raw_objs = parsed.get("objectives") if isinstance(parsed.get("objectives"), list) else []
    objectives: list[dict[str, Any]] = []
    for o in raw_objs[:3]:
        if not isinstance(o, Mapping):
            continue
        oname = re.sub(r"[^A-Za-z0-9_]", "_", str(o.get("name") or "").strip())
        if oname not in clean_formulas:
            continue
        direction = "minimize" if str(o.get("direction") or "").lower() == "minimize" else "maximize"
        w = max(0.05, _safe_float(o.get("weight")) or 0.5)
        objectives.append({"name": oname, "direction": direction, "weight": w})
    if not objectives:
        first_mk = next(iter(clean_formulas.keys()))
        objectives = [{"name": first_mk, "direction": "maximize", "weight": 1.0}]
    else:
        total_w = sum(o["weight"] for o in objectives)
        for o in objectives:
            o["weight"] = round(o["weight"] / total_w, 4)

    # 规范化 ui_metrics_spec（保留业务中文名和真实单位）
    ui_metrics_spec: list[dict[str, Any]] = []
    seen_ui: set[str] = set()
    for item in (parsed.get("ui_metrics_spec") or []) if isinstance(parsed.get("ui_metrics_spec"), list) else []:
        if not isinstance(item, Mapping):
            continue
        mkey = re.sub(r"[^A-Za-z0-9_]", "_", str(item.get("key") or "").strip())
        if mkey not in clean_formulas or mkey in seen_ui:
            continue
        seen_ui.add(mkey)
        fmt = str(item.get("format") or "number").strip()
        if fmt not in ("currency_cny", "percent", "days", "number"):
            fmt = "number"
        ui_metrics_spec.append(
            {
                "key": mkey,
                "label": str(item.get("label") or mkey).strip()[:28],
                "unit": str(item.get("unit") or "").strip()[:12],
                "format": fmt,
                "direction": "minimize" if str(item.get("direction") or "").lower() == "minimize" else "maximize",
            }
        )
    for mkey in clean_formulas:
        if mkey not in seen_ui and len(ui_metrics_spec) < 5:
            ui_metrics_spec.append({"key": mkey, "label": mkey, "unit": "", "format": "number", "direction": "maximize"})
    facts_payload["ui_metrics_spec"] = ui_metrics_spec

    approver_role = str(parsed.get("approver_role") or "").strip()[:48]
    if approver_role:
        facts_payload["approver_role"] = approver_role

    std_v = max(0.06, min(0.35, float(empirical_cv)))
    stress_distributions: list[dict[str, Any]] = []
    raw_stresses = parsed.get("stress_distributions") if isinstance(parsed.get("stress_distributions"), list) else []
    for st in raw_stresses[:3]:
        if not isinstance(st, Mapping):
            continue
        var = str(st.get("variable") or "").strip()
        if var not in ("demand_shock", "cost_shock", "risk_shock"):
            continue
        kind = str(st.get("kind") or "normal").strip().lower()
        if kind not in ("normal", "triangular", "uniform", "lognormal"):
            kind = "normal"
        std_val = max(0.02, min(0.50, _safe_float(st.get("std")) or std_v))
        stress_distributions.append(
            {
                "variable": var,
                "label": str(st.get("label") or var).strip()[:32],
                "kind": kind,
                "mean": round(_safe_float(st.get("mean")) or 0.0, 4),
                "std": round(std_val, 4),
                "low": round(_safe_float(st.get("low")) or -0.4, 4),
                "high": round(_safe_float(st.get("high")) or 0.45, 4),
                **({"mode": round(_safe_float(st.get("mode")) or 0.0, 4)} if kind == "triangular" else {}),
                "apply_mode": "absolute",
            }
        )
    if not stress_distributions:
        stress_distributions = [
            {"variable": "demand_shock", "label": "核心业务需求波动", "kind": "normal", "mean": 0.0, "std": round(std_v, 4), "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "执行投入超支波动", "kind": "triangular", "mean": 0.03, "std": 0.06, "low": -0.08, "mode": 0.02, "high": 0.22, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "执行风险放大系数", "kind": "normal", "mean": 0.0, "std": 0.18, "low": -0.4, "high": 0.8, "apply_mode": "absolute"},
        ]

    facts_payload["assumptions_spec"] = [
        {
            "key": sd["variable"],
            "label": sd["label"],
            "value": 0.0,
            "unit": "比例",
            "range": [sd["low"], sd["high"]],
            "note": "用于压力测试与参数假设试算",
        }
        for sd in stress_distributions
    ]

    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "llm_custom_scenario",
        "archetype_label": str(parsed.get("archetype_label") or "定制业务情景决策模型").strip()[:48],
        "trigger_event": str(parsed.get("problem_summary") or clean_problem or "业务情景对比与十万级风险推演").strip()[:160],
        "facts": facts_payload,
        "objectives": objectives,
        "hard_constraints": hard_constraints,
        "policy_overrides": policy_overrides,
        "stress_distributions": stress_distributions,
        "editable_facts": editable_facts,
    }


async def _try_llm_compose_decision(
    db: Any,
    *,
    clean_problem: str,
    turn_context: dict[str, Any] | None,
    discovered_metrics: list[dict[str, Any]],
    table_profile: dict[str, Any] | None,
    discovered_entities: list[dict[str, Any]],
    empirical_cv: float,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """当工作区已配置真实模型接入时，调用语言模型进行业务语义建模，再交由 AST + 量纲确定性门禁校验。"""
    try:
        from langchain_core.messages import HumanMessage, SystemMessage
        from app.providers.budget import DEFAULT_FALLBACK_MAX_TOKENS, MAX_OUTPUT_TOKENS, wrap_budget_fallback
        from app.providers.factory import ModelSpec, build_chat_model, resolve_provider
    except ImportError:
        return None, None, "独立运行模式未挂载模型接入"

    try:
        provider = await resolve_provider(db, None, None)
    except Exception as exc:  # noqa: BLE001
        return None, None, f"解析模型接入失败：{exc}"
    if provider is None or getattr(provider, "kind", "") == "mock":
        return None, None, "当前工作区未启用外部语言模型接入"

    try:
        # 放开 max_tokens 至 128K 兼顾思考型模型（reasoning_content）与完整建模 JSON 正文；
        # 若上游模型接入不接受 128K，经 BudgetFallback 自动退回 8192，不传不兼容的 thinking 参数
        model_id = str(provider.default_model or provider.name or "configured_llm")
        spec = ModelSpec(provider=provider.name, temperature=0.1, max_tokens=MAX_OUTPUT_TOKENS)
        model = build_chat_model(provider, spec)
        model = wrap_budget_fallback(
            model,
            spec,
            model_id,
            fallback=DEFAULT_FALLBACK_MAX_TOKENS,
            provider=provider,
        )
    except Exception as exc:  # noqa: BLE001
        return None, None, f"初始化模型失败：{exc}"

    context_summary: dict[str, Any] = {
        "user_problem": clean_problem,
        "empirical_cv": round(empirical_cv, 4),
    }
    if turn_context:
        context_summary["ask_data_turn"] = {
            "question": str(turn_context.get("question") or "")[:120],
            "answer_excerpt": str(turn_context.get("answer_excerpt") or "")[:200],
            "tables": (turn_context.get("tables") or [])[:4],
            "numeric_highlights": (turn_context.get("numeric_highlights") or [])[:3],
        }
    if discovered_metrics:
        act_m = [m for m in discovered_metrics if m.get("actionable", True)] or discovered_metrics
        context_summary["grounded_metrics"] = [
            {
                "key": m["key"],
                "name": m["name"],
                "unit": m.get("unit", ""),
                "stats": m.get("stats", {}),
            }
            for m in act_m[:3]
        ]
    if table_profile:
        context_summary["sampled_table"] = {
            "datasource": table_profile.get("datasource"),
            "table": table_profile.get("table"),
            "primary_column": table_profile.get("primary_column"),
            "primary_unit": table_profile.get("primary_unit"),
        }
    if discovered_entities:
        context_summary["entities"] = discovered_entities[:3]

    sys_prompt = (
        "你是企业决策智能建模架构师。请精简思考过程，快速把用户的业务问题和已查证数据建模为可由确定性 AST 数学引擎求解的单个紧凑 JSON 对象。\n"
        "铁律：\n"
        "1. 紧扣用户的真实业务领域、真实预算上限与计量单位（客流用「人/人次」、预算用「元」、比例用「%」），严禁跨量纲直接加减（如把「人」和「元」相加），严禁乱套制造业模板。\n"
        "2. 严格区分实测数据（is_assumption=false）与业务参考假设（is_assumption=true），优先采用 context 中给出的实测值。\n"
        "3. options_spec 给出 3 个具体可行行动方案（最后一个必须 is_baseline=true 维持现状），所有参数均为有限数字。\n"
        "4. metric_formulas 与 hard_constraints 只能写扁平变量名（直接写键名，如 base_visitors、cost、uplift_rate 及 demand_shock/cost_shock/risk_shock），禁止写 baseline_facts.xxx 或 option.params.xxx 点号前缀；引用 policy_overrides 键时加 policy_ 前缀。\n"
        "5. 只输出单个合法 JSON 对象，不附带额外文字。"
    )
    user_prompt = (
        "请基于以下上下文生成紧凑决策建模 JSON（字段：archetype_label, problem_summary, approver_role, "
        "baseline_facts: {key: {label, value, unit, source, is_assumption, hint}}, "
        "options_spec: [{option_id, summary, is_baseline, params: {k: num}, trade_offs: [str]}], "
        "metric_formulas: {metric_key: ast_expr}, "
        "ui_metrics_spec: [{key, label, unit, format: 'number'|'currency_cny'|'percent'|'days', direction: 'maximize'|'minimize'}], "
        "objectives: [{name, direction, weight}], hard_constraints: [ast_expr], policy_overrides: {k: num}, "
        "stress_distributions: [{variable: 'demand_shock'|'cost_shock'|'risk_shock', label, kind, mean, std, low, high}]）：\n"
        + json.dumps(context_summary, ensure_ascii=False)
    )

    try:
        resp = await asyncio.wait_for(
            model.ainvoke([SystemMessage(content=sys_prompt), HumanMessage(content=user_prompt)]),
            timeout=55.0,
        )
        content = _extract_message_text(resp)
        if not content:
            return None, model_id, f"模型「{model_id}」未返回有效正文，已改用确定性结构化模型"
        parsed = _extract_json_block(content)
        if not parsed:
            return None, model_id, f"模型「{model_id}」输出非标准 JSON，已改用确定性结构化模型"
        validated = _validate_and_normalize_llm_draft(
            parsed,
            clean_problem=clean_problem,
            empirical_cv=empirical_cv,
        )
        if validated is None:
            return None, model_id, f"模型「{model_id}」生成的公式未通过 AST/量纲校验门禁，已安全回退为确定性结构化模型"
        return validated, model_id, f"已由模型「{model_id}」完成语义建模，并通过 AST 语法、量纲一致性与确定性干跑三重校验"
    except asyncio.TimeoutError:
        return None, model_id, f"模型「{model_id}」语义建模超时（55 秒），已切换为确定性结构化模型"
    except Exception as exc:  # noqa: BLE001
        return None, model_id, f"模型「{model_id}」调用异常（{type(exc).__name__}），已切换为确定性结构化模型"


def _instantiate_blueprint_core(
    bp: Mapping[str, Any],
    *,
    clean_problem: str,
    empirical_scale: float | None,
    empirical_cv: float,
    primary_metric_label: str,
    primary_metric_unit: str,
    primary_baseline_source: str,
    is_baseline_grounded: bool,
) -> dict[str, Any]:
    """将受管决策蓝图实例化为带真实数据量纲校验的决策模型草案。"""
    facts: dict[str, Any] = {}
    editable_facts: list[dict[str, Any]] = []
    fact_dims: dict[str, str] = {}
    grounded_dim = infer_dimension(unit=primary_metric_unit, label=primary_metric_label) if is_baseline_grounded else "unknown"

    for fdef in (bp.get("fact_definitions") or []):
        if not isinstance(fdef, Mapping) or not fdef.get("key"):
            continue
        fk = str(fdef["key"])
        funit = str(fdef.get("unit") or "")
        fdim = str(fdef.get("dimension") or infer_dimension(unit=funit, key=fk, label=str(fdef.get("label") or "")))
        fact_dims[fk] = fdim
        val = float(fdef.get("default_value", 0.0))
        is_assump = bool(fdef.get("is_assumption", True))
        src = "蓝图默认值（待业务确认）"
        # 严格量纲匹配才注入实测基线（绝不把 count 填进 currency）
        if is_baseline_grounded and empirical_scale is not None and fk in ("baseline_metric", "base_revenue", "total_budget_cny"):
            if (fdim == grounded_dim) or (fk == "baseline_metric" and fdim == "count" and grounded_dim in ("count", "scalar")):
                val = round(float(empirical_scale), 2)
                if primary_metric_unit:
                    funit = primary_metric_unit
                is_assump = False
                src = primary_baseline_source
        facts[fk] = val
        editable_facts.append(
            {
                "key": fk,
                "label": str(fdef.get("label") or fk),
                "value": val,
                "unit": funit,
                "is_percent": bool(fdef.get("is_percent", fdim == "rate")),
                "source": src,
                "is_assumption": is_assump,
                "hint": str(fdef.get("hint") or ""),
            }
        )

    if bp.get("options_spec"):
        facts["options_spec"] = list(bp["options_spec"])
    if bp.get("metric_formulas"):
        facts["metric_formulas"] = dict(bp["metric_formulas"])
    if bp.get("ui_metrics_spec"):
        ui_specs = []
        for item in bp["ui_metrics_spec"]:
            if isinstance(item, Mapping):
                row = dict(item)
                if is_baseline_grounded and primary_metric_unit and row.get("key") in ("projected_metric", "incremental_metric"):
                    row["unit"] = primary_metric_unit
                    if primary_metric_label and row.get("key") == "projected_metric":
                        row["label"] = f"预计{primary_metric_label}"
                ui_specs.append(row)
        facts["ui_metrics_spec"] = ui_specs
    if bp.get("approver_role"):
        facts["approver_role"] = str(bp["approver_role"])
    facts["_fact_dimensions"] = fact_dims

    policy_overrides: dict[str, Any] = {}
    for pdef in (bp.get("policy_definitions") or []):
        if isinstance(pdef, Mapping) and pdef.get("key") and pdef.get("default_value") is not None:
            policy_overrides[str(pdef["key"])] = float(pdef["default_value"])

    stresses = []
    for sd in (bp.get("stress_distributions") or []):
        if isinstance(sd, Mapping):
            item = dict(sd)
            if item.get("variable") in ("demand_shock", "roi_env_shock_pct") and empirical_cv > 0:
                item["std"] = round(max(0.06, min(0.35, empirical_cv)), 4)
            stresses.append(item)

    return {
        "method_id": str(bp.get("method_id") or "universal-scenario-decision@1.0.0"),
        "decision_domain": str(bp.get("decision_domain") or "general.scenario_decision"),
        "archetype": f"blueprint:{bp.get('key') or bp.get('blueprint_id')}",
        "archetype_label": f"受管蓝图 · {bp.get('name')}",
        "trigger_event": clean_problem or str(bp.get("description") or bp.get("name")),
        "facts": facts,
        "objectives": list(bp.get("objectives") or []),
        "hard_constraints": list(bp.get("hard_constraints") or []),
        "policy_overrides": policy_overrides,
        "stress_distributions": stresses,
        "editable_facts": editable_facts,
        "blueprint_policy_defs": list(bp.get("policy_definitions") or []),
    }


async def draft_decision_from_problem_or_data(
    *,
    mode: str = "problem",
    problem: str = "",
    datasource: str | None = None,
    table: str | None = None,
    metric_keys: list[str] | None = None,
    entity_keys: list[str] | None = None,
    turn_id: str | None = None,
    mc_trials: int = 100_000,
    use_llm: bool = True,
    blueprint_id: str | None = None,
    force_draft: bool = False,
    blueprint_store: Any = None,
) -> dict[str, Any]:
    """从自然语言业务问题、数据源表、受管口径、受管蓝图或问数轮次起草结构化可执行决策请求。"""
    as_of = utc_iso()
    clean_problem = str(problem or "").strip()
    eff_trials = max(100, min(500_000, int(mc_trials or 100_000)))

    discovered_metrics: list[dict[str, Any]] = []
    discovered_entities: list[dict[str, Any]] = []
    data_profile: dict[str, Any] = {}
    turn_context: dict[str, Any] | None = None
    context_refs: list[str] = []
    fact_bindings: dict[str, str] = {}
    notes: list[str] = []

    empirical_scale: float | None = None
    empirical_cv: float | None = None
    primary_metric_label = ""
    primary_metric_unit = ""
    primary_baseline_source = "未绑定外部数据源（默认参考值）"
    is_baseline_grounded = False
    llm_draft: dict[str, Any] | None = None
    llm_model_name: str | None = None
    llm_status = "skipped"
    llm_diag_note = ""

    # 解析可选受管决策蓝图
    selected_bp: dict[str, Any] | None = None
    all_blueprints: list[dict[str, Any]] = []
    try:
        from agentlab_harness.decision import get_active_decision_engine

        bp_store = blueprint_store or get_active_decision_engine().blueprints
        all_blueprints = bp_store.list(status="published")
        if blueprint_id:
            selected_bp = bp_store.get(blueprint_id)
            if selected_bp is not None:
                for b_ref in (selected_bp.get("bound_metrics") or []):
                    mk_clean = str(b_ref).replace("metric://", "").strip()
                    if mk_clean and mk_clean not in (metric_keys or []):
                        metric_keys = [*(metric_keys or []), mk_clean]
                for e_ref in (selected_bp.get("bound_entities") or []):
                    ek_clean = str(e_ref).replace("entity://", "").strip()
                    if ek_clean and ek_clean not in (entity_keys or []):
                        entity_keys = [*(entity_keys or []), ek_clean]
    except Exception:  # noqa: BLE001
        pass

    framing_eval: dict[str, Any] | None = None

    # 1. 连接主平台资产库（严格遵循权限隔离；独立包模式下自动跳过）
    try:
        from sqlalchemy import select
        from app.api import deps
        from app.data.engine import QueryLimits, masked_columns, run_query
        from app.data.entities import list_entities
        from app.data.guard import check as check_sql_guard
        from app.data.semantic_metrics import authorized_metric_source_ids, compile_metric_sql, get_metric, list_metrics
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        principal = deps.current_principal()
        is_restr = deps.restricted()

        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, principal) if is_restr else None

            # 1a. 若从问数轮次进入（turn_id），读取真实 ConversationTurn 与该轮查询快照
            if turn_id:
                try:
                    turn_context = await inspect_turn_decision_context(
                        db, turn_id, allowed_sids=allowed_sids, use_llm=use_llm
                    )
                    if turn_context is not None:
                        if not clean_problem and turn_context.get("question"):
                            clean_problem = str(turn_context["question"])
                        data_profile["from_turn"] = turn_context
                        highlights = turn_context.get("numeric_highlights") or []
                        if highlights:
                            h0 = highlights[0]
                            h0_col = str(h0.get("column") or "")
                            h0_cls = classify_metric_decisionability(key=h0_col, name=h0_col)
                            if h0_cls["actionable"]:
                                empirical_scale = float(h0["mean"] if h0.get("count", 0) > 1 else h0["latest"])
                                if h0.get("count", 0) >= 3 and h0.get("cv", 0) > 0:
                                    empirical_cv = float(h0["cv"])
                                primary_metric_label = h0_col
                                primary_baseline_source = f"问数轮次快照（{turn_id[:8]} · {h0.get('source')}.{h0_col}）"
                                is_baseline_grounded = True
                                notes.append(f"已从问数轮次读取 {turn_context['query_count']} 份真实查询快照，提取实测基线与波动分布。")
                            else:
                                notes.append(f"问数轮次快照中的列「{h0_col}」属于系统观测计数，已保留为背景参考但未自动绑作优化基线。")
                        sugg = turn_context.get("suggestions") or {}
                        if not metric_keys and sugg.get("metric_keys"):
                            metric_keys = list(sugg["metric_keys"])
                        if not datasource and not table and sugg.get("datasource") and sugg.get("table"):
                            datasource = str(sugg["datasource"])
                            table = str(sugg["table"])
                        if not entity_keys and sugg.get("entity_keys"):
                            entity_keys = list(sugg["entity_keys"])
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"读取问数轮次快照时跳过受限项：{exc}")

            # 1b. 拉取并剖析指定或自动匹配的受管语义指标（保留真实单位与历史波动）
            try:
                all_metrics = await list_metrics(db, status="enabled")
            except Exception:  # noqa: BLE001
                all_metrics = []
            if allowed_sids is not None:
                all_metrics = [m for m in all_metrics if m.source_id in allowed_sids]

            target_m_keys = list(metric_keys or [])
            if clean_problem and len(target_m_keys) < 2:
                q_low = clean_problem.lower()
                for m in all_metrics:
                    if m.key in target_m_keys:
                        continue
                    m_pre_cls = classify_metric_decisionability(
                        key=m.key,
                        name=m.name,
                        description=getattr(m, "description", "") or "",
                        table_name=getattr(m, "table_name", "") or "",
                        unit=m.unit or "",
                    )
                    if not m_pre_cls["actionable"]:
                        continue
                    tokens = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in (m.aliases or [])]]
                    if any(t and len(t) >= 2 and t in q_low for t in tokens):
                        target_m_keys.append(m.key)
                        if len(target_m_keys) >= 3:
                            break

            metric_stats: list[dict[str, Any]] = []
            for mk in target_m_keys[:4]:
                try:
                    m = await get_metric(db, mk)
                    if m is None or m.status != "enabled":
                        continue
                    if allowed_sids is not None and m.source_id not in allowed_sids:
                        continue
                    ds = await db.get(DataSource, m.source_id)
                    if ds is None or not ds.enabled:
                        continue
                    has_date = bool(getattr(m, "date_column", None))
                    compiled_sql, _ = compile_metric_sql(
                        m,
                        source=ds,
                        group_by_date=has_date,
                        limit=60 if has_date else 5,
                    )
                    safe_sql = check_sql_guard(str(compiled_sql), readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
                    qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=60), principal=principal)
                    rows = list(qres.rows or [])
                    cols = list(qres.columns or [])
                    num_vals: list[float] = []
                    if rows:
                        val_idx = len(cols) - 1 if len(cols) >= 1 else 0
                        for r in rows:
                            raw_v = r[val_idx] if isinstance(r, (list, tuple)) and val_idx < len(r) else (list(r.values())[-1] if isinstance(r, dict) and r else None)
                            fv = _safe_float(raw_v)
                            if fv is not None:
                                num_vals.append(fv)
                    st = _numeric_stats(num_vals)
                    m_unit = str(m.unit or "").strip()
                    m_cls = classify_metric_decisionability(
                        key=m.key,
                        name=m.name,
                        description=getattr(m, "description", "") or "",
                        table_name=getattr(m, "table_name", "") or "",
                        unit=m_unit,
                    )
                    discovered_metrics.append(
                        {
                            "key": m.key,
                            "name": m.name,
                            "unit": m_unit,
                            "table_name": getattr(m, "table_name", "") or "",
                            "decision_role": m_cls["decision_role"],
                            "decision_role_label": m_cls["decision_role_label"],
                            "actionable": m_cls["actionable"],
                            "dimension": m_cls["dimension"],
                            "stats": st,
                        }
                    )
                    metric_stats.append({"key": m.key, "name": m.name, "unit": m_unit, "decision_role": m_cls["decision_role"], "stats": st})
                    uri = f"metric://{m.key}"
                    if uri not in context_refs:
                        context_refs.append(uri)
                    if st:
                        # 优先以经营结果指标（outcome_kpi）定标；受管蓝图模式绝不用内部观测计数抢占业务基线
                        allow_ground_this = m_cls["actionable"] or (selected_bp is None and not is_baseline_grounded)
                        should_take = allow_ground_this and (
                            (not is_baseline_grounded)
                            or (not primary_metric_unit)
                            or (m_cls["actionable"] and not discovered_metrics[0].get("actionable", True))
                        )
                        if should_take:
                            if _is_currency_unit(m_unit):
                                empirical_scale = float(st["sum"] if has_date and st["count"] <= 12 else st["mean"] * max(1, min(30, st["count"])))
                            else:
                                empirical_scale = float(st["mean"] if st["count"] >= 2 else st["latest"])
                            primary_metric_label = m.name
                            primary_metric_unit = m_unit
                            primary_baseline_source = f"受管口径「{m.name}」（metric://{m.key}，近 {st['count']} 期均值）"
                            is_baseline_grounded = True
                        if st.get("count", 0) >= 3 and st.get("cv", 0) > 0:
                            empirical_cv = float(st["cv"])
                except Exception:  # noqa: BLE001
                    continue
            if metric_stats:
                data_profile["metrics"] = metric_stats
                notes.append(f"已实时拉取 {len(metric_stats)} 项受管口径指标的历史数据（保留真实业务单位）用于基线与波动拟合。")

            # 1c. 若指定了数据源 + 物理表（Data-First），抽样统计数值列并尊重数据目录语义
            if datasource and table:
                ds = (
                    await db.execute(select(DataSource).where((DataSource.name == datasource) | (DataSource.id == datasource)))
                ).scalar_one_or_none()
                if ds is not None and ds.enabled and (allowed_sids is None or ds.id in allowed_sids):
                    from app.data import catalog as data_catalog

                    schema_tables = ((ds.schema_cache or {}).get("tables") or {}) if isinstance(ds.schema_cache, dict) else {}
                    if table in schema_tables or re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table):
                        safe_tbl = table if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table) else None
                        if safe_tbl:
                            sample_sql = f"SELECT * FROM {safe_tbl} LIMIT 300"
                            safe_sql = check_sql_guard(sample_sql, readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
                            qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=300), principal=principal)
                            cols = list(qres.columns or [])
                            rows = list(qres.rows or [])
                            masks = {c.lower() for c in masked_columns(ds.options)}
                            col_stats: dict[str, dict[str, Any]] = {}
                            for ci, cname in enumerate(cols):
                                if str(cname).lower() in masks:
                                    continue
                                vals = [
                                    v
                                    for r in rows
                                    if isinstance(r, (list, tuple)) and ci < len(r) and (v := _safe_float(r[ci])) is not None
                                ]
                                if len(vals) >= 2:
                                    st = _numeric_stats(vals)
                                    if st:
                                        col_stats[str(cname)] = st
                            cat_entry = await data_catalog.read_entry(db, ds.id, safe_tbl)
                            best_col, best_label, best_unit, best_is_additive = _pick_best_table_column(
                                col_stats,
                                cat_entry=cat_entry,
                                problem=clean_problem,
                            )
                            data_profile["table"] = {
                                "datasource": ds.name,
                                "table": safe_tbl,
                                "sampled_rows": len(rows),
                                "has_catalog": cat_entry is not None,
                                "primary_column": best_col,
                                "primary_label": best_label,
                                "primary_unit": best_unit,
                                "numeric_columns": col_stats,
                            }
                            if best_col:
                                bst = col_stats[best_col]
                                best_col_cls = classify_metric_decisionability(key=best_col, name=best_label or best_col, unit=best_unit)
                                # 仅在尚未通过受管口径定标且该列非系统观测计数时，才由物理表抽样列绑定基线，杜绝 publish_count 误绑定！
                                if not is_baseline_grounded and (best_col_cls["actionable"] or selected_bp is None):
                                    empirical_scale = float(bst["sum"] if (_is_currency_unit(best_unit) and best_is_additive) else bst["mean"])
                                    primary_metric_label = best_label or best_col
                                    primary_metric_unit = best_unit
                                    primary_baseline_source = f"数据表 `{ds.name}.{safe_tbl}.{best_col}`（抽样 {len(rows)} 行）"
                                    is_baseline_grounded = True
                                    agg_fn = "SUM" if (_is_currency_unit(best_unit) and best_is_additive) else "AVG"
                                    target_fact_key = "base_revenue" if _is_currency_unit(best_unit) else "baseline_metric"
                                    agg_sql = f"SELECT {agg_fn}({best_col}) AS {target_fact_key} FROM {safe_tbl}"
                                    fact_bindings[target_fact_key] = f"sql://{ds.name}?sql={quote(agg_sql)}"
                                if empirical_cv is None and bst.get("cv", 0) > 0:
                                    empirical_cv = float(bst["cv"])
                            notes.append(f"已从数据表 `{ds.name}.{safe_tbl}` 抽样 {len(rows)} 行并拟合真实波动参数。")

            # 1d. 匹配已确认标准业务实体（注入本体硬约束与动作模板）
            try:
                all_ents = await list_entities(db)
            except Exception:  # noqa: BLE001
                all_ents = []
            target_e_keys = set(entity_keys or [])
            if not target_e_keys and clean_problem:
                q_low = clean_problem.lower()
                for ent in all_ents:
                    if ent.key.lower() in q_low or (ent.label and ent.label.lower() in q_low):
                        target_e_keys.add(ent.key)
            for ent in all_ents:
                if ent.key in target_e_keys:
                    if allowed_sids is not None:
                        ent_sids = {
                            b.get("source_id")
                            for b in (ent.bindings or [])
                            if isinstance(b, dict) and b.get("source_id")
                        }
                        if ent_sids and not (ent_sids & allowed_sids):
                            continue
                    discovered_entities.append(
                        {
                            "key": ent.key,
                            "label": ent.label,
                            "constraint_count": len([c for c in (ent.constraint_rules or []) if isinstance(c, dict) and c.get("status") in ("confirmed", "verified")]),
                            "action_count": len([a for a in (ent.action_bindings or []) if isinstance(a, dict) and a.get("status") in ("confirmed", "verified")]),
                        }
                    )
                    uri = f"entity://{ent.key}"
                    if uri not in context_refs:
                        context_refs.append(uri)

            # 1d.5 Stage 1 可决策性定界闸门（Gate 1 Framing）：优先由 LLM 做意图语义判定，拦截纯查数/看总结与纯观测日志指标
            framing_metrics = discovered_metrics or list((turn_context or {}).get("matched_metrics") or [])
            framing_eval = await _try_llm_assess_framing(
                db,
                problem=clean_problem,
                mode=mode,
                turn_context=turn_context,
                discovered_metrics=framing_metrics,
                available_blueprints=all_blueprints,
                has_explicit_blueprint=selected_bp is not None,
                use_llm=use_llm,
            )
            if framing_eval["status"] == "needs_framing" and not force_draft:
                return {
                    "status": "needs_framing",
                    "mode": mode,
                    "framing": framing_eval,
                    "turn_context": turn_context,
                    "discovered_metrics": discovered_metrics,
                    "discovered_entities": discovered_entities,
                    "data_profile": data_profile,
                    "suggested_blueprints": [
                        {
                            "blueprint_id": b["blueprint_id"],
                            "key": b.get("key"),
                            "name": b["name"],
                            "industry": b.get("industry", ""),
                            "description": b.get("description", ""),
                        }
                        for b in all_blueprints[:4]
                    ],
                    "notes": notes,
                }
            if framing_eval.get("judged_by") == "llm" and framing_eval.get("status") == "ready":
                notes.append(
                    f"阶段 1 语义闸门已由模型「{framing_eval.get('judge_model') or 'LLM'}」判定放行：{framing_eval.get('reason') or '已明确行动目标'}"
                )

            # 1e. 若未指定受管蓝图、配置了真实 LLM 接入且未命中强约束垂直求解器，优先使用语言模型按真实业务语义动态建模
            cv_preview = float(empirical_cv) if (empirical_cv and 0.02 <= empirical_cv <= 0.60) else 0.12
            pre_arch = _classify_problem_archetype(
                clean_problem,
                primary_unit=primary_metric_unit,
                has_non_currency_metric=bool(is_baseline_grounded and not _is_currency_unit(primary_metric_unit)),
            )
            if selected_bp is None and use_llm and pre_arch not in ("mfg_rush_order", "inv_slow_moving", "proc_supplier_alloc", "universal_allocation"):
                llm_draft, llm_model_name, llm_diag_note = await _try_llm_compose_decision(
                    db,
                    clean_problem=clean_problem,
                    turn_context=turn_context,
                    discovered_metrics=discovered_metrics,
                    table_profile=data_profile.get("table"),
                    discovered_entities=discovered_entities,
                    empirical_cv=cv_preview,
                )
                if llm_draft is not None:
                    llm_status = "used"
                    notes.append(llm_diag_note)
                elif llm_diag_note:
                    llm_status = "failed_fallback" if llm_model_name else "skipped_unconfigured"
                    if llm_model_name:
                        notes.append(llm_diag_note)
    except ImportError:
        pass

    # 独立模式（无 app DB）下的 Gate 1 兜底检查：若上面已由 LLM 或规则完成定界则直接复用，避免回退规则推翻模型判定
    framing_final = (
        framing_eval
        if framing_eval is not None
        else assess_decision_framing(
            problem=clean_problem,
            mode=mode,
            turn_context=turn_context,
            discovered_metrics=discovered_metrics,
            has_explicit_blueprint=selected_bp is not None,
        )
    )
    if framing_final["status"] == "needs_framing" and not force_draft:
        return {
            "status": "needs_framing",
            "mode": mode,
            "framing": framing_final,
            "turn_context": turn_context,
            "discovered_metrics": discovered_metrics,
            "discovered_entities": discovered_entities,
            "data_profile": data_profile,
            "suggested_blueprints": [
                {
                    "blueprint_id": b["blueprint_id"],
                    "key": b.get("key"),
                    "name": b["name"],
                    "industry": b.get("industry", ""),
                    "description": b.get("description", ""),
                }
                for b in all_blueprints[:4]
            ],
            "notes": notes,
        }

    # 2. 装配结构化决策草案（受管蓝图优先 -> LLM 语义建模 -> 诚实保单位确定性模型）
    cv_std = float(empirical_cv) if (empirical_cv and 0.02 <= empirical_cv <= 0.60) else 0.12
    modeling_source = "template_fallback"

    if selected_bp is not None:
        draft_core = _instantiate_blueprint_core(
            selected_bp,
            clean_problem=clean_problem,
            empirical_scale=empirical_scale,
            empirical_cv=cv_std,
            primary_metric_label=primary_metric_label,
            primary_metric_unit=primary_metric_unit,
            primary_baseline_source=primary_baseline_source,
            is_baseline_grounded=is_baseline_grounded,
        )
        modeling_source = "governed_blueprint"
        fact_bindings = {k: v for k, v in fact_bindings.items() if k in draft_core.get("facts", {})}
        notes.append(f"已实例化受管企业决策蓝图「{selected_bp['name']}（v{selected_bp.get('version', '1.0.0')}）」。")
    elif llm_draft is not None:
        draft_core = llm_draft
        modeling_source = "llm_semantic_plus_deterministic_ast"
        fact_bindings = {k: v for k, v in fact_bindings.items() if k in draft_core.get("facts", {})}
    else:
        has_non_currency = bool(is_baseline_grounded and not _is_currency_unit(primary_metric_unit))
        archetype = _classify_problem_archetype(
            clean_problem,
            primary_unit=primary_metric_unit,
            has_non_currency_metric=has_non_currency,
        )
        scale = float(empirical_scale) if (empirical_scale is not None and empirical_scale > 0) else 2_000_000.0
        modeling_source = "data_statistical_model" if is_baseline_grounded else "template_fallback"

        if archetype == "mfg_rush_order":
            draft_core = {
                "method_id": "mfg-order-quote-gate@1.0.0",
                "decision_domain": "manufacturing.order_acceptance",
                "archetype": archetype,
                "archetype_label": "制造业急单接单与报价门禁",
                "trigger_event": clean_problem or "评估紧急加单接单、分批提价或拒单方案",
                "facts": {
                    "order_qty": 500,
                    "target_unit_price": 420,
                    "unit_bom_cost": 300,
                    "line_available_hours": 42,
                    "hours_per_unit": 0.12,
                    "material_safety_stock": 300,
                },
                "objectives": [
                    {"name": "gross_margin_rate", "direction": "maximize", "weight": 0.6},
                    {"name": "on_time_delivery_rate", "direction": "maximize", "weight": 0.4},
                ],
                "hard_constraints": ["gross_margin_rate >= 0.15", "existing_vip_orders_delay_days == 0"],
                "policy_overrides": {},
                "stress_distributions": [],
                "editable_facts": [
                    {"key": "order_qty", "label": "急单数量", "value": 500, "unit": "套", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "target_unit_price", "label": "客户目标单价", "value": 420, "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "unit_bom_cost", "label": "单位物料成本", "value": 300, "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "line_available_hours", "label": "产线剩余可用工时", "value": 42, "unit": "小时", "source": "待业务确认参考假设", "is_assumption": True},
                ],
            }
        elif archetype == "inv_slow_moving":
            draft_core = {
                "method_id": "inv-slow-moving-disposal@1.0.0",
                "decision_domain": "inventory.slow_moving_disposal",
                "archetype": archetype,
                "archetype_label": "呆滞库存处置与现金流释放",
                "trigger_event": clean_problem or "制定呆滞库存内部替代与清仓组合方案",
                "facts": {"sku": "SKU-SLOW", "stock_qty": 400, "unit_book_cost": 120, "salvage_unit_price": 68, "internal_substitute_qty": 160},
                "objectives": [
                    {"name": "cash_recovered_cny", "direction": "maximize", "weight": 0.65},
                    {"name": "writeoff_value_cny", "direction": "minimize", "weight": 0.35},
                ],
                "hard_constraints": ["recovery_rate >= policy_min_recovery_rate"],
                "policy_overrides": {},
                "stress_distributions": [],
                "editable_facts": [
                    {"key": "stock_qty", "label": "呆滞库存数量", "value": 400, "unit": "件", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "unit_book_cost", "label": "单位账面成本", "value": 120, "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "salvage_unit_price", "label": "残值清仓单价", "value": 68, "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
                ],
            }
        elif archetype == "proc_supplier_alloc":
            draft_core = {
                "method_id": "proc-supplier-allocation@1.0.0",
                "decision_domain": "procurement.supplier_allocation",
                "archetype": archetype,
                "archetype_label": "采购双源份额分配与账期现金流优化",
                "trigger_event": clean_problem or "制定满足单源份额上限的采购分配方案",
                "facts": {
                    "demand_qty": 2000,
                    "partner_a_unit_cost": 115,
                    "partner_b_unit_cost": 124,
                    "partner_a_payment_days": 30,
                    "partner_b_payment_days": 60,
                    "cash_reserve_cny": 1000000,
                },
                "objectives": [
                    {"name": "total_procurement_cost_cny", "direction": "minimize", "weight": 0.65},
                    {"name": "weighted_payment_days", "direction": "maximize", "weight": 0.35},
                ],
                "hard_constraints": ["max_single_partner_share <= policy_max_single_share", "cash_buffer_days >= policy_min_cash_buffer_days"],
                "policy_overrides": {},
                "stress_distributions": [],
                "editable_facts": [
                    {"key": "demand_qty", "label": "采购总需求量", "value": 2000, "unit": "件", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "cash_reserve_cny", "label": "可用现金储备", "value": 1000000, "unit": "元", "source": "待业务确认参考假设", "is_assumption": True},
                ],
            }
        elif archetype == "universal_allocation":
            draft_core = {
                "method_id": "universal-resource-allocation@1.0.0",
                "decision_domain": "general.resource_allocation",
                "archetype": archetype,
                "archetype_label": "跨行业预算与资源分配优化",
                "trigger_event": clean_problem or "跨方向预算分配优化与风险权衡",
                "facts": {
                    "total_budget_cny": round(scale * 0.5, 2) if scale > 1000 else 1_000_000.0,
                    "bucket_a_name": "核心高回报方向",
                    "bucket_a_roi": 3.2,
                    "bucket_b_name": "留存复购稳健方向",
                    "bucket_b_roi": 2.6,
                    "bucket_c_name": "新增长探索方向",
                    "bucket_c_roi": 2.1,
                },
                "objectives": [
                    {"name": "net_value_cny", "direction": "maximize", "weight": 0.7},
                    {"name": "portfolio_volatility", "direction": "minimize", "weight": 0.3},
                ],
                "hard_constraints": ["max_bucket_share <= policy_max_single_bucket_share", "blended_roi >= policy_min_blended_roi"],
                "policy_overrides": {"max_single_bucket_share": 0.55, "min_blended_roi": 1.5},
                "stress_distributions": [
                    {"variable": "roi_env_shock_pct", "label": "大盘 ROI 波动", "kind": "normal", "mean": 0.0, "std": round(cv_std, 4), "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
                    {"variable": "execution_cost_overrun_pct", "label": "执行超支波动", "kind": "triangular", "mean": 0.03, "std": 0.06, "low": -0.05, "mode": 0.01, "high": 0.20, "apply_mode": "absolute"},
                ],
                "editable_facts": [
                    {"key": "total_budget_cny", "label": "可分配总预算", "value": round(scale * 0.5, 2) if scale > 1000 else 1_000_000.0, "unit": "元", "source": primary_baseline_source, "is_assumption": not is_baseline_grounded},
                    {"key": "bucket_a_roi", "label": "方向 A 预期边际 ROI", "value": 3.2, "unit": "倍", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "bucket_b_roi", "label": "方向 B 预期边际 ROI", "value": 2.6, "unit": "倍", "source": "待业务确认参考假设", "is_assumption": True},
                    {"key": "bucket_c_roi", "label": "方向 C 预期边际 ROI", "value": 2.1, "unit": "倍", "source": "待业务确认参考假设", "is_assumption": True},
                ],
            }
        elif archetype == "metric_operations":
            draft_core = _build_metric_operations_draft(
                clean_problem,
                metric_label=primary_metric_label or ("客流量" if "客流" in clean_problem else "核心业务指标"),
                metric_unit=primary_metric_unit or ("人" if "客流" in clean_problem else "次"),
                baseline_value=scale if is_baseline_grounded else 20000.0,
                empirical_std_pct=cv_std,
                baseline_source=primary_baseline_source,
                is_baseline_grounded=is_baseline_grounded,
            )
            fact_bindings = {k: v for k, v in fact_bindings.items() if k in draft_core["facts"]}
        elif archetype == "pricing_retention":
            draft_core = _build_pricing_retention_draft(
                clean_problem,
                base_revenue=scale if scale > 1000 else 2_000_000.0,
                base_cost=(scale if scale > 1000 else 2_000_000.0) * 0.62,
                empirical_std_pct=cv_std,
                is_baseline_grounded=is_baseline_grounded,
                baseline_source=primary_baseline_source,
            )
        elif archetype == "capacity_sla":
            draft_core = _build_capacity_sla_draft(
                clean_problem,
                base_revenue=scale if scale > 1000 else 2_000_000.0,
                base_cost=(scale if scale > 1000 else 2_000_000.0) * 0.65,
                empirical_std_pct=cv_std,
                is_baseline_grounded=is_baseline_grounded,
                baseline_source=primary_baseline_source,
            )
        else:
            draft_core = _build_general_universal_draft(
                clean_problem,
                base_revenue=scale if scale > 1000 else 2_000_000.0,
                base_cost=(scale if scale > 1000 else 2_000_000.0) * 0.66,
                empirical_std_pct=cv_std,
                is_baseline_grounded=is_baseline_grounded,
                baseline_source=primary_baseline_source,
            )

    editable_facts = list(draft_core.get("editable_facts") or [])
    has_grounded_fact = is_baseline_grounded or any(not bool(ef.get("is_assumption")) for ef in editable_facts)
    has_assumption_fact = any(bool(ef.get("is_assumption")) for ef in editable_facts)
    grounding_status = (
        "verified_data"
        if (has_grounded_fact and not has_assumption_fact)
        else ("mixed_assumptions" if has_grounded_fact else "hypothetical_only")
    )
    fact_dims_map = dict(draft_core["facts"].get("_fact_dimensions") or {})
    for ef in editable_facts:
        fk_e = str(ef.get("key") or "")
        if fk_e and fk_e not in fact_dims_map:
            fact_dims_map[fk_e] = infer_dimension(unit=str(ef.get("unit") or ""), key=fk_e, label=str(ef.get("label") or ""))
    facts_with_trust = {
        **dict(draft_core["facts"]),
        "_grounding_status": grounding_status,
        "_unverified_fact_keys": [str(ef["key"]) for ef in editable_facts if ef.get("is_assumption")],
        "_fact_dimensions": fact_dims_map,
    }

    # 自动挂载 Stage 7 闭环事后复盘指标绑定（当已关联受管口径时）
    outcome_bindings: dict[str, str] = {}
    if discovered_metrics:
        first_m = discovered_metrics[0]
        target_out_k = (
            "projected_metric"
            if isinstance(facts_with_trust.get("metric_formulas"), Mapping) and "projected_metric" in facts_with_trust["metric_formulas"]
            else (draft_core["objectives"][0]["name"] if draft_core.get("objectives") else "projected_metric")
        )
        outcome_bindings[target_out_k] = f"metric://{first_m['key']}"

    decision_request: dict[str, Any] = {
        "method_id": draft_core["method_id"],
        "decision_domain": draft_core["decision_domain"],
        "autonomy_level": "L2",
        "trigger_event": draft_core["trigger_event"],
        "facts": facts_with_trust,
        "objectives": draft_core["objectives"],
        "hard_constraints": draft_core["hard_constraints"],
        "context_refs": context_refs,
        "fact_bindings": fact_bindings,
        **({"outcome_metric_bindings": outcome_bindings} if outcome_bindings else {}),
        **({"blueprint_id": selected_bp["blueprint_id"]} if selected_bp is not None else {}),
        "policy_overrides": draft_core.get("policy_overrides") or {},
        "simulation_config": {
            "mode": "monte_carlo",
            "mc_trials": eff_trials,
            "run_monte_carlo": True,
            **({"stress_distributions": draft_core["stress_distributions"]} if draft_core.get("stress_distributions") else {}),
        },
        "as_of_timestamp": as_of,
    }

    editable_policy: list[dict[str, Any]] = []
    pol_ov = draft_core.get("policy_overrides") or {}
    bp_pol_defs = draft_core.get("blueprint_policy_defs") or []
    seen_pol: set[str] = set()
    for pdef in bp_pol_defs:
        if isinstance(pdef, Mapping) and pdef.get("key"):
            pk = str(pdef["key"])
            seen_pol.add(pk)
            editable_policy.append(
                {
                    "key": pk,
                    "label": str(pdef.get("label") or pk),
                    "value": float(pol_ov.get(pk, pdef.get("default_value", 0.0))),
                    "unit": str(pdef.get("unit") or ""),
                    "is_percent": bool(pdef.get("is_percent", False)),
                    "hint": str(pdef.get("hint") or ""),
                }
            )
    if "max_investment_cny" in pol_ov and "max_investment_cny" not in seen_pol:
        editable_policy.append(
            {
                "key": "max_investment_cny",
                "label": "单次行动预算红线上限",
                "value": float(pol_ov["max_investment_cny"]),
                "unit": "元",
                "is_percent": False,
                "hint": "超过此上限的候选方案将被硬约束标记为不可行",
            }
        )
    if "min_margin_rate" in pol_ov and "min_margin_rate" not in seen_pol:
        seen_pol.add("min_margin_rate")
        editable_policy.append(
            {
                "key": "min_margin_rate",
                "label": "最低净利率红线",
                "value": float(pol_ov["min_margin_rate"]),
                "unit": "%",
                "is_percent": True,
                "hint": "低于此净利率的方案不可推荐",
            }
        )
    for pk, pv in pol_ov.items():
        if pk in seen_pol or pk in ("max_investment_cny", "allow_negative_roi_subsidy"):
            continue
        if isinstance(pv, (int, float)) and not isinstance(pv, bool):
            pdim = infer_dimension(key=pk)
            editable_policy.append(
                {
                    "key": pk,
                    "label": "单次行动预算红线上限" if "budget" in pk.lower() else pk,
                    "value": float(pv),
                    "unit": "%" if pdim == "rate" else ("元" if pdim == "currency" else ""),
                    "is_percent": pdim == "rate",
                    "hint": "模型声明的策略约束阈值，可直接调整",
                }
            )

    needs_fact_confirmation = has_assumption_fact or not is_baseline_grounded
    if not is_baseline_grounded:
        notes.append("当前未关联实测数据源，基线数值均为参考示例假设，请在执行前核对并替换为真实业务数。")

    editable_options: list[dict[str, Any]] = []
    if isinstance(draft_core["facts"].get("options_spec"), list):
        for o in draft_core["facts"]["options_spec"]:
            if isinstance(o, Mapping):
                editable_options.append(
                    {
                        "option_id": str(o.get("option_id") or ""),
                        "summary": str(o.get("summary") or ""),
                        "is_baseline": bool(o.get("is_baseline", False)),
                        "params": dict(o.get("params") or {}),
                        "trade_offs": list(o.get("trade_offs") or []),
                    }
                )

    return {
        "status": "drafted",
        "mode": mode,
        "framing": framing_final,
        "archetype": draft_core["archetype"],
        "archetype_label": draft_core["archetype_label"],
        "modeling_source": modeling_source,
        "model_name": llm_model_name,
        "llm_status": llm_status,
        "blueprint_id": selected_bp["blueprint_id"] if selected_bp is not None else None,
        "grounding_status": grounding_status,
        "needs_fact_confirmation": needs_fact_confirmation,
        "approver_role": str(draft_core["facts"].get("approver_role") or ""),
        "decision_request": decision_request,
        "editable_facts": editable_facts,
        "editable_policy": editable_policy,
        "editable_options": editable_options,
        "discovered_metrics": discovered_metrics,
        "discovered_entities": discovered_entities,
        "data_profile": data_profile,
        "turn_context": turn_context,
        "notes": notes,
    }
