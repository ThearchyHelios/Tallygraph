"""Evidence for *grouping* is distinct from the dates used to check a condition."""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from app.domain_packs.registry import DomainPack

# Keep stored option keys stable across upgrades.
OPTIONS = {
    "business_date": ("business_date", "沿用来源业务日期", "使用已核定的来源日期，需确认它就是所选的统计依据。"),
    "interval_start": ("shift_start_date", "按完整区间起始日", "同一区间所有明细归入最早开始时间所在日。"),
    "interval_end": ("shift_end_date", "按完整区间结束日", "同一区间所有明细归入最晚结束时间所在日。"),
    "calendar_lookup": ("factory_calendar", "按业务日历映射", "按来源日期查找统计日，必须有且仅有一条匹配记录。"),
}
_CLAUSE = re.compile(r"[，,。；;！？!?\n]|(?:而是|改为|但应|但按)")
_NEGATIVE = re.compile(r"禁止|不可|不得|不要|不再|不作为|不使用|不采用|不按|不用|不以|不归|不计|不作|无需|排除|未采用|并非|不是|取消|忽略")
_AUXILIARY = re.compile(r"仅供|只供|(?:只|仅)(?:用于|作|用来|为)(?!统计|分组|归属|核算)|核对是否|核验是否|跳过|节假日|假期|判断是否|仅作参考")
_GROUP = re.compile(r"归入|归属|分组|核算|统计|记入|计入|汇总|计至|按|采用|依据|以.+为准|使用")


def affirmative_clauses(text: str) -> list[str]:
    return [v.strip() for v in _CLAUSE.split(text) if v.strip() and not _NEGATIVE.search(v) and not _AUXILIARY.search(v)]


def evidence(text: str, pack: DomainPack, proposed: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, str]]:
    found = []
    for clause in affirmative_clauses(text):
        low = clause.lower()
        if not _GROUP.search(low):
            continue
        local = []
        for strategy in OPTIONS:
            terms = pack.terms(strategy, "period_terms")
            for term in sorted(terms, key=len, reverse=True):
                if term in low:
                    local.append(dict(strategy=strategy, term=term, excerpt=clause, source="document"))
                    if strategy != "business_date":
                        break
        # The model may suggest unfamiliar terminology. Never use a substring
        # lifted out of a negated clause or silently overrule explicit evidence.
        if not local:
            for entry in proposed:
                quote = entry.get("quote")
                if quote == clause and entry.get("strategy") in OPTIONS:
                    local.append(dict(strategy=entry["strategy"], term=quote, excerpt=clause, source="model"))
        found.extend(local)
    return found


def proposals(docs: Sequence[Any], pack: DomainPack, proposed: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    out = []
    for doc in docs:
        if doc.doc_role == "reference_answer" or getattr(doc, "parse_status", "parsed") != "parsed":
            continue
        for i, line in enumerate((doc.raw_text or "").splitlines(), start=1):
            for item in evidence(line, pack, proposed):
                out.append({**item, "doc_id": doc.id, "doc_title": doc.title,
                            "version_label": doc.version_label, "location": f"第 {i} 行"})
    return out


def period_question(
    evidence_rows: Sequence[Mapping[str, str]], pack: DomainPack, bindings: Mapping[str, Any], has_cross_day: bool
) -> dict[str, Any] | None:
    strategies = {x["strategy"] for x in evidence_rows}
    date_terms = list(dict.fromkeys(x["term"] for x in evidence_rows if x["strategy"] == "business_date"))
    specific = [s for s in date_terms if s not in ("统计日", "业务日")]
    interval = bool(strategies - {"business_date"})
    if not (specific or interval or has_cross_day):
        return None
    options = []
    supports = {"business_date": "date_column", "calendar_lookup": "calendar",
                "interval_start": "start_ts_column", "interval_end": "end_ts_column"}
    for strategy, (key, label, effect) in OPTIONS.items():
        if strategy != "business_date" and not (interval or has_cross_day):
            continue
        bound = bool(bindings.get(supports[strategy]))
        if strategy not in strategies and not bound and strategy not in ("business_date", "calendar_lookup"):
            continue
        if specific and strategy == "business_date":
            label = "确认来源日期按资料中的“" + "、".join(specific) + "”统计" if len(specific) == 1 else "沿用搭建者核定的来源日期"
        options.append({"key": key, "label": label, "business_effect": effect if bound else effect + " 所需映射尚未完成，选择后会阻止发布。",
                        "rule_patch": {"cross_day_attribution": key}})
    if not interval and not has_cross_day:
        options.append({"key": "date_mapping_required", "label": "当前日期不符合要求，请搭建者重新映射",
                        "business_effect": "暂缓发布，重新选择正确的日期字段后再次核验。",
                        "rule_patch": {"cross_day_attribution": "date_mapping_required"}})
    priority = ("interval_start", "interval_end", "calendar_lookup", "business_date")
    chosen = next((s for s in priority if s in strategies and bindings.get(supports[s])), "business_date")
    return {
        "question_key": "cross_day_shift_attribution" if interval or has_cross_day else "confirm_grouping_date",
        "category": "conflict" if len(strategies) > 1 or len(specific) > 1 else "business_rule",
        "title": pack.data.get("period_prompt", "业务记录应按哪个日期统计？"),
        "business_context": ("资料中出现了不同的统计依据，请核对原文和实际字段。"
                             if evidence_rows else "探查发现记录跨越自然日，请确认应如何统计。"),
        "recommended_option": OPTIONS[chosen][0], "options": options,
    }
