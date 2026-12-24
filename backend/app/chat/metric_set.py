"""Bind a list of independently defined measures to one unambiguous business window."""
from __future__ import annotations

from dataclasses import replace
import re
from typing import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.chat import clarification, meaning, metric_choice
from app.semantics.directory import workflow_candidates
from app.semantics.publication import CalendarIssue, comparable_contexts


async def resolve(session: AsyncSession, subject: clarification.Subject, sources: Sequence[str],
                  anchor_ms: int | None) -> tuple[clarification.Subject, dict, str]:
    question = subject.question
    names, explicit, rows, visible = await metric_choice.visible_metrics(session, sources, question=question)
    groups = metric_choice.named_groups(question, [(m.id, [m.name, m.key, *(m.aliases or [])]) for m in rows])
    available = {m.id: m for m in visible}
    selected = {}
    for group in groups:
        ids = group.intersection(available)
        if not ids:
            return subject, {}, metric_choice.UNAVAILABLE
        if len(ids) != 1:
            return subject, {}, "有多项同名指标，请分别使用能区分统计范围的名称，或从指标目录逐项提问。"
        mid = next(iter(ids))
        selected[mid] = available[mid]
    revisions = tuple((m.id, m.version) for m in selected.values())
    if len(revisions) < 2 or subject.members and revisions != subject.members:
        return subject, {}, "本组指标已变化，请重新核对每项口径后提问。"
    if len(selected) > 6:
        return subject, {}, "一次可以并列核对六个指标，请分组提问。"
    cards = await workflow_candidates(session, names if sources or explicit else None)
    if metric_choice.named_groups(question, [(e.ref, [e.name, *e.aliases]) for e in cards]):
        return subject, {}, "存在工作流提供的同名口径，请用独立的名称或从指标目录分别提问。"
    metrics = list(selected.values())
    if len({m.source_id for m in metrics}) != 1 or not all(m.date_column for m in metrics):
        return subject, {}, "这组指标的数据来源不同或缺少业务日期，请分别提问。"
    try:
        contexts = await comparable_contexts(session, metrics)
    except CalendarIssue as exc:
        return subject, {}, str(exc)

    text = metric_choice._calendar_text(question, metrics) or question
    choice = metric_choice.Choice(metric=metrics[0], calendar_text=text)
    subject = await meaning.calendar_subject(
        session, subject, choice, anchor_ms, initial=not subject.members,
        context=contexts[metrics[0].key],
    )
    subject = replace(subject, members=revisions)
    # Remove only the business names. Leave dates and filters for the same checks as single queries.
    rest = metric_choice._normalize(text)
    for term in sorted({t for m in metrics for t in [m.name, m.key, *(m.aliases or [])]}, key=len, reverse=True):
        for match in reversed(list(metric_choice._occurrences(rest, term))):
            rest = rest[:match.start()] + "\ufffc" + rest[match.end():]
    rest = re.sub(r"(?<=\ufffc)\s*(?:以及|还有|和|与|及)\s*(?=\ufffc)", " ", rest)
    if not subject.period.reason:
        for m in metrics:
            filters, error = await metric_choice.segment(
                session, rest, m, source_name=names[m.source_id] if m.source_id in explicit else "",
                grain=subject.period.grain)
            if filters or error:
                return subject, {}, "无法证明每个指标都适用相同条件。请分别查询，或只指定共同日期和统计粒度。"
    subject = clarification.require_period(subject)
    if subject.period.reason:
        return subject, {}, subject.period.reason
    if not subject.period.grain:
        subject = replace(subject, period=replace(subject.period, grain="total"))
    scope = meaning.bounds(subject.period)
    scope["metrics"] = [metric_choice.bind({}, m) for m in metrics]
    return subject, scope, ""
