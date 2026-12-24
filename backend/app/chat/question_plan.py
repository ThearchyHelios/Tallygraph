"""The shared decision for quick answers, deep answers and evaluations.

This layer reads authorized definitions but never calls a model, starts work,
changes a definition, or saves a turn. Only the server may accept a choice.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
import re
from typing import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.chat import (
    clarification, intent, intent_breakdown, intent_compare_reply, intent_comparison, meaning, metric_choice, metric_set,
)
from app.chat.object_filters import label
from app.chat.router import classify_question_depth
from app.semantics.directory import directory


@dataclass(frozen=True)
class Plan:
    subject: clarification.Subject
    scope: dict = field(default_factory=dict)
    reason: str = ""
    options: tuple[str, ...] = ()
    reply: str = ""

    @property
    def remember(self):
        return bool(self.options or (not self.reason and not self.reply and (
            self.scope or self.subject.selected or self.subject.members)))

    @property
    def asked(self):
        data = {"question": self.reason, "options": list(self.options)}
        if (len(self.subject.candidates) > 1 and not self.subject.period.reason
                and self.options == self.subject.options):
            data["compareDefinitions"] = True
        return data


def _resolved(subject, scope, error):
    options = subject.period.options if error == subject.period.reason else (
        subject.options if subject.object_term else ())
    return Plan(subject, scope, error, options if error else ())


async def _definition(session, subject, sources, choice, view):
    # Read the current published business description, never let a model invent a formula.
    entries = await directory(session, sources)
    revision = (choice.metric.id, choice.metric.version)
    entry = next((item for item in entries if item.revision == revision), None)
    if not entry:
        return Plan(subject, reason=metric_choice.UNAVAILABLE)
    detail = await entry.detail(session, view=view)
    title = f"「{detail['name']}」" + (f"（单位为{detail['unit']}）" if detail["unit"] else "")
    facts = list(dict.fromkeys(str(detail[key]).strip() for key in
                 ("definition", "calculation", "inclusion", "grain", "date_basis", "calendar") if detail.get(key)))
    if not (detail.get("definition") or detail.get("calculation")):
        facts.insert(0, "该口径尚未填写计算说明。")
    facts.extend(detail.get("notes") or [])
    return Plan(subject, reply=title + "\n\n" + "\n\n".join(facts))


def _investigation(subject, choice, reading):
    original = metric_choice.investigation_lookup(subject.question, choice)
    if not choice.metric or not (reading and reading.kind == "diagnose" or subject.intent_kind == "diagnose"):
        return original
    # Leave qualifiers, numbers, and the registered metric intact. The diagnosis
    # can start only from a separately verified first observation.
    rest = metric_choice._remainder(subject.question, choice.metric, choice.explicit_source)
    rest = re.sub(
        r"(?:为什么会?|为何会?|咋(?:回事|就|会)?|为啥|怎么(?:突然|会|就)?|什么导致|哪里出(?:了)?问题|出了什么状况)"
        r"(?:突然|竟然|就)?(?:变|掉|多|少|低|高|差|涨|跌|降|升|下滑|增加|减少)?(?:了)?"
        r"(?:这么多|那么多|这么少|那么少|这么低|那么低)?(?:呀|啊)?(?=[\s?。!]|$)",
        " ", rest,
    )
    return metric_choice.strip_investigation(rest) or " "


async def resolve(session: AsyncSession, subject: clarification.Subject, sources: Sequence[str],
                  *, reading: intent.Reading | None = None, anchor_ms: int | None = None, initial=True, view=None) -> Plan:
    question = subject.question
    choice = await metric_choice.choose(session, question, sources, selected=subject.selected)
    if not choice.metric and not choice.question and not choice.multiple and reading:
        suggested = await intent.proposal(session, reading, subject, sources)
        if suggested:
            pending, message = suggested
            return Plan(pending, reason=message, options=pending.options)
    if choice.multiple or subject.members:
        return _resolved(*await metric_set.resolve(session, subject, sources, anchor_ms, reading=reading))

    investigation = _investigation(subject, choice, reading)
    subject = await meaning.calendar_subject(
        session, subject, choice, anchor_ms, initial=initial, investigation=bool(investigation))
    if reading and not subject.period.reason:
        subject = replace(subject, intent_kind=reading.kind)
    if not choice.metric:
        if subject.candidates and set(subject.candidates) != set(choice.candidates):
            return Plan(subject, reason=metric_choice.UNAVAILABLE)
        if choice.candidates and choice.options:
            subject = replace(subject, options=choice.options, candidates=choice.candidates)
        if subject.period.reason and (not choice.question or choice.options):
            return Plan(subject, reason=subject.period.reason, options=subject.period.options)
        if choice.question:
            return Plan(subject, reason=choice.question, options=choice.options)
        return Plan(subject, meaning.bounds(subject.period))

    subject = intent.apply(reading, subject, choice)
    if subject.intent_kind == "definition" and not (subject.period.start or subject.period.end):
        return await _definition(session, subject, sources, choice, view)
    # "多少" is also used for forecasts and simulations. Without an actual
    # time window this is no evidence for a total over all historical rows.
    if (reading and reading.kind in intent.DEEP and reading.kind != "diagnose" and reading.cue
            and not (subject.selected or subject.candidates or subject.period.reason or subject.period.start
                     or subject.period.end or subject.object_values or reading.filters or reading.group)
            and subject.period.grain in (None, "", "total")
            and reading.cue.casefold() in metric_choice._remainder(
                question, choice.metric, choice.explicit_source)):
        return Plan(subject)
    if not investigation:
        grouped = await intent_breakdown.resolve(session, subject, choice, reading)
        if grouped:
            return _with_exclusions(_resolved(*grouped))
    return _with_exclusions(await _single(session, subject, choice, investigation))


def _with_exclusions(plan):
    excluded = plan.subject.exclusions
    if not excluded or plan.reason:
        return plan
    if not set(excluded).issubset(plan.scope.get("metric_filters") or {}):
        return Plan(plan.subject, reason="排除条件无法核实，请重新确认筛选范围。")
    return replace(plan, scope={**plan.scope, "metric_exclusions": list(excluded)})


async def _single(session, subject, choice, investigation):
    metric, p = choice.metric, subject.period
    scope = meaning.bounds(p)
    pair = None
    if subject.calendar_day and subject.intent_kind == "compare":
        pair = (intent_compare_reply.plan(subject) if subject.comparison_reply else
                intent_comparison.read(subject.question, date.fromisoformat(subject.calendar_day)))
        if not pair:
            return Plan(subject, reason="请写明要比较的两个相邻日期、完整周或完整月，例如昨天比前天相差多少。")
        p = pair.period
        if not subject.comparison_reply:
            subject = replace(subject, period=p)
        scope = {**meaning.bounds(p), **pair.scope}
    if metric.date_column and not p.grain and (
            metric_choice.bare_lookup(subject.question, metric) or investigation and not p.reason):
        subject = replace(subject, period=replace(p, grain="total"))
        scope = meaning.bounds(subject.period)
    elif not (scope or p.reason or p.grain or subject.selected or subject.candidates):
        if subject.intent_kind in intent.DEEP:
            if subject.object_values:
                return Plan(subject, reason="已识别筛选对象，请补充要核对的时间范围。")
            return Plan(subject)
        if classify_question_depth(subject.question, requested_depth="auto")[0] == "deep":
            return Plan(subject, reason="请先指定指标和统计日期核对数值，再从结果继续分析。")
        if subject.intent_kind not in ("lookup", "trend"):
            return Plan(subject)
        subject = replace(subject, selected=(metric.id, metric.version))

    if not metric.date_column and not subject.selected and (p.grain or subject.intent_kind in ("lookup", "trend")):
        subject = replace(subject, selected=(metric.id, metric.version))
    if subject.selected and not metric.date_column:
        if p.start or p.end or p.reason or p.grain not in (None, "", "total"):
            return Plan(subject, reason="这个指标没有确认业务日期，请选择带日期口径的指标。")
        subject = replace(subject, period=replace(p, grain="total"))
        scope = {"start": None, "end": None, "grain": "total", "undated": True}
    filters = {}
    if subject.period.grain and not subject.period.reason:
        ambiguities = []
        text = investigation or metric_choice.lookup_text(subject)
        if pair:
            text = intent.wording(pair.lookup_text)
        elif subject.intent_kind in ("lookup", "trend"):
            text = intent.wording(text)
        filters, error = await metric_choice.segment(
            session, text, metric, source_name=choice.explicit_source, grain=subject.period.grain,
            proposed=dict(subject.object_values), ambiguities=ambiguities)
        if (ambiguities and subject.period.start and not investigation
                and subject.question.count(ambiguities[0].term) == 1):
            ambiguity = ambiguities[0]
            pending = replace(subject, selected=(metric.id, metric.version),
                              object_term=ambiguity.term, options=ambiguity.options)
            return Plan(pending, reason=error, options=pending.options)
        if error:
            return Plan(subject, reason=error)
        if subject.comparison_reply and filters != dict(subject.comparison_filters):
            return Plan(subject, reason="原筛选对象已变化，请重新查询并确认比较范围。")
    if metric.date_column:
        subject = clarification.require_period(subject)
        if subject.period.grain or "标准指标" in subject.question or subject.selected:
            subject = replace(subject, selected=(metric.id, metric.version))
    elif scope and not scope.get("undated"):
        return Plan(subject, reason="这个指标没有确认业务日期，请选择带日期口径的指标。")
    if subject.candidates and set(subject.candidates) != set(choice.candidates):
        return Plan(subject, reason=metric_choice.UNAVAILABLE)
    if subject.period.reason:
        return Plan(subject, reason=subject.period.reason, options=subject.period.options)
    if subject.selected:
        scope = metric_choice.bind(scope, metric)
        if filters:
            scope["metric_filters"] = filters
            scope["metric_filter_labels"] = {
                d["key"]: label(d) for d in metric.dimensions if d["key"] in filters and label(d)
            }
    return Plan(subject, scope)
