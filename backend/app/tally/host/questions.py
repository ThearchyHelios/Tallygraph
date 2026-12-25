"""Vocabulary-based grounding. Suggestions are editable, never an executable SQL fragment or consent."""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import utcnow
from app.db.models_tally import TallyHead, TallyRelease

from ..contracts import Contract, Json, Member, Period
from ..tse.request import Request
from ..tse.calendar import cut
from ..tsm.binding import Tables
from .access import Release, audience, definition


class Question(Contract):
    text: str = Field(min_length=1, max_length=1000)
    release_id: Member | None = None
    source_ids: list[Member] = Field(default_factory=list, max_length=80)


def normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def matches(text: str, token: str) -> bool:
    word = normalized(token)
    if not word:
        return False
    if word.isascii():
        return bool(re.search(r"(?<![a-z0-9_])" + re.escape(word) + r"(?![a-z0-9_])", text))
    return word in text


_DATE = re.compile(r"(?<!\d)(?:(?P<year>\d{4})[-年/.])?(?P<month>\d{1,2})[-月/.](?P<day>\d{1,2})日?(?!\d)")
_RELATIVE = re.compile(r"前天|昨天|昨日|今天|今日|上周|本周|上月|本月|最近\s*\d{1,3}\s*天|近\s*\d{1,3}\s*天")


def one(day: date) -> Period:
    return Period(start=day, end=day + timedelta(days=1))


def periods(text: str, today: date, issues: list[str]) -> tuple[Period | None, Period | None]:
    dates = list(_DATE.finditer(text))
    current = previous = None
    try:
        values = [date(int(m["year"] or today.year), int(m["month"]), int(m["day"])) for m in dates]
        if len(values) > 2:
            issues.append("问题中包含多个日期，请明确本期和参照期起止日。")
        elif len(values) == 2:
            connector = text[dates[0].end():dates[1].start()]
            if re.search(r"对比|相比|比较|较|比|vs|相对|环比", connector):
                current, previous = one(values[0]), one(values[1])
            elif "从" in text[:dates[0].start()] and re.search(r"变化|提升|下降|增加|减少|差额|归因|相比", text):
                previous, current = one(values[0]), one(values[1])
            elif re.fullmatch(r"\s*(?:至|到|~|—|-)\s*", connector):
                current = Period(start=values[0], end=values[1] + timedelta(days=1))
            else:
                issues.append("两个日期的比较方向不明确，请确认本期与参照期。")
        elif values:
            current = one(values[0])
        elif m := _RELATIVE.search(text):
            word = m.group()
            if word in ("昨天", "昨日", "前天", "今天", "今日"):
                current = one(today - timedelta(days={"昨天": 1, "昨日": 1, "前天": 2}.get(word, 0)))
            elif word in ("上周", "本周"):
                monday = today - timedelta(days=today.weekday())
                current = (Period(start=monday - timedelta(days=7), end=monday) if word == "上周"
                           else Period(start=monday, end=today + timedelta(days=1)))
            elif word in ("上月", "本月"):
                first = today.replace(day=1)
                current = (Period(start=(first - timedelta(days=1)).replace(day=1), end=first) if word == "上月"
                           else Period(start=first, end=today + timedelta(days=1)))
            else:
                current = Period(start=today - timedelta(days=int(re.search(r"\d+", word)[0])), end=today)
        if current and not previous:
            if "上周同期" in text:
                previous = Period(start=current.start - timedelta(days=7), end=current.end - timedelta(days=7))
            elif "上期" in text or "环比" in text or "前一" in text:
                if current.days >= 28 and ("月" in text or "年" in text):
                    issues.append("自然月长度可能不同，请选择经过确认的比较窗口。")
                else:
                    previous = current.previous()
            elif "同比" in text or "去年同期" in text:
                issues.append("请确认去年对应的业务窗口及节假日对齐方式。")
        if dates and any(not m["year"] for m in dates):
            issues.append(f"部分日期省略了年份，暂按业务日所在的 {today.year} 年填写。")
    except (ValueError, OverflowError):
        issues.append("原文日期或跨度无效，请在表单中指定有效期间。")
    if not current:
        issues.append("请指定本期的业务日期。")
    return current, previous


def axes(rel: Release, text: str, issues: list[str]) -> tuple[list[str], list[Json]]:
    model, binding = rel.d.model, rel.d.binding
    groups, filters = [], []
    for token in sorted([model.name, model.object_id, *model.aliases], key=len, reverse=True):
        text = re.sub(re.escape(normalized(token)), " ", text, flags=re.I)
    for key, dim in model.dimensions.items():
        tokens = sorted({normalized(x) for x in (dim.label, dim.role, key) if x}, key=len, reverse=True)
        pattern = r"(?:" + "|".join(re.escape(x) for x in tokens) + ")"
        conditions = list(re.finditer(pattern + r"\s*(?P<op>!=|=|不含|排除|为)\s*(?P<member>[^\s,。?!、;]{1,100})",
                                      text, re.I))
        for condition in conditions:
            raw = condition["member"]
            candidates = set()
            for path in binding.implementations:
                if isinstance(path, Tables):
                    for fact in path.facts.values():
                        role = fact.roles.get(key)
                        if role:
                            candidates.update(m.member_id for m in role.mapping
                                              if normalized(raw) in (normalized(m.member_id), normalized(m.label)))
            if len(candidates) > 1:
                issues.append(f"{dim.label}存在同名成员，请核对稳定标识。")
            value = next(iter(candidates)) if len(candidates) == 1 else raw
            filters.append({"dimension": key, "op": "exclude" if condition["op"] in ("!=", "排除", "不含") else "in",
                            "members": [value], "wording": condition.group()})
        if not conditions and any(matches(normalized(text), x) for x in tokens):
            groups.append(key)
        if dim.required_filter and not conditions:
            issues.append(f"必须指定{dim.label}范围。")
    if len(groups) > 8 or len(filters) > 32:
        issues.append("请缩小维度或筛选范围。")
        return [], []
    return groups, filters


def propose(rel: Release, question: Question, text: str, implementation: str | None) -> Json:
    m, b = rel.d.model, rel.d.binding
    cal = b.calendar
    clock = utcnow().astimezone(ZoneInfo(cal.zone))
    today = clock.date()
    if clock < cut(today, cal):
        today -= timedelta(days=1)
    issues: list[str] = []
    current, base = periods(text, today, issues)
    groups, filters = axes(rel, unicodedata.normalize("NFKC", question.text), issues)
    why = bool(re.search(r"归因|原因|为什么|为何|贡献|拆解|解释|排查|结构|驱动|分解|影响", text))
    target_types = {k for k, name in (("target", "目标"), ("forecast", "预测"), ("scenario", "情景"),
                                     ("statistical", "基线")) if name in text}
    reference = {"kind": "actual", "period": base.wire()} if base else None
    if target_types:
        candidates = [k for k, ref in b.references.items() if ref.kind in target_types
                      and (not current or ref.period == current)]
        if len(target_types) > 1 or reference:
            issues.append("问题包含多种参照。每一笔差额应单独比较，请分别选择。")
        elif len(candidates) != 1:
            issues.append("没有匹配到唯一的批准参照，请明确版本和业务期间。")
        else:
            key = candidates[0]
            current = current or b.references[key].period
            reference = {"kind": b.references[key].kind, "approved_id": key}
    if (why or re.search(r"比|变化|降|增|差额|涨|少了|高于|低于", text)) and not reference:
        issues.append("差额分析需要选择一个参照。")
    ops = []
    if why and base:
        if groups and (m.ratio or m.additive(m.output)):
            ops.append("C06" if m.ratio else "C05")
            if len(groups) > 1:
                ops.append("C08")
        elif not groups:
            issues.append("如需定位到群体，请选择分组维度。")
        if m.formulas:
            ops.append("C07")
        if not ops:
            issues.append("当前请求仅能提出总差，未找到可核验的分解方式。")
    if why and not base and target_types:
        issues.append("本版批准参照只含总值，无法据此生成分项归因。")
    if why and m.hypotheses:
        issues.append("归因贡献不能证明原因。可从原件选择主体，按批准假设另行取证。")
    if set(ops) - set(m.policy.allowed) or set(ops) & set(rel.head.disabled):
        issues.append("部分所需分析尚未开放，请核对本次能完成的范围。")
    period = current or one(cal.closed_through or today - timedelta(days=1))
    proposal = Request(release_id=rel.row.id, period=period, reference=reference, groups=groups, operations=ops,
                       question=question.text, filters=filters, implementation=implementation,
                       source_ids=question.source_ids)
    return {"request": proposal.wire(), "clarifications": issues,
            "recognition": {"metric": m.name, "calendar": cal.zone, "date_explicit": current is not None,
                            "groups": [m.dimensions[k].label for k in groups], "filters": filters,
                            "comparison": reference, "operations": ops},
            "review": "候选只根据批准词汇、日期和明确条件生成。请对照原话核实全部限制，补充未识别的条件。"}


async def resolve(s: AsyncSession, p: Principal, question: Question) -> Json:
    text = normalized(question.text)
    rows = await s.execute(select(TallyRelease, TallyHead).join(TallyHead, TallyHead.release_id == TallyRelease.id))
    visible, hits = [], []
    for row, head in rows:
        d = definition(row)
        if "program" in row.manifest["definition"] or head.paused or "explore" not in d.binding.uses or not audience(p, d):
            continue
        impl = None
        if question.source_ids:
            paths = row.manifest["contracts"]["paths"]
            admissible = [k for k, item in paths.items() if item["sources"]
                          and set(item["sources"]) <= set(question.source_ids)]
            if not admissible:
                continue
            if len(admissible) == 1:
                impl = admissible[0]
        visible.append((Release(row, head, d), impl))
        if any(matches(text, token) for token in (d.model.object_id, d.model.name, *d.model.aliases)):
            hits.append((Release(row, head, d), impl))
    options = hits or visible
    chosen = [(r, impl) for r, impl in visible if r.row.id == question.release_id] if question.release_id else hits
    choices = [{"release_id": r.row.id, "name": r.d.model.name, "binding": r.d.binding.key,
                "space": r.row.space_id, "version": r.row.version} for r, _ in options[:100]]
    if len(chosen) != 1:
        return {"status": "clarify", "choices": choices,
                "message": "有多个匹配的口径，请选择本次指标和绑定。" if len(hits) > 1 else
                "请选择对应的已发布指标。" if options else "在当前授权和来源范围内未找到可用口径。"}
    rel, impl = chosen[0]
    return {"status": "review", "choices": choices, **propose(rel, question, text, impl)}
