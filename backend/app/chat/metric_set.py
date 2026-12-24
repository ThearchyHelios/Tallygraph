"""Bind a list of independently defined measures to one unambiguous business window."""
from __future__ import annotations

from dataclasses import replace
import re
from typing import Sequence
import unicodedata

from sqlalchemy.ext.asyncio import AsyncSession

from app.chat import clarification, intent, meaning, metric_choice, object_filters
from app.db.models_metrics import SemanticMetric
from app.semantics.directory import workflow_candidates
from app.semantics.publication import CalendarIssue, comparable_contexts


_COMMON = "请确认这些指标是否都要查同一个业务对象。可以把共同的名称或编号放在所有指标前面，范围不同请分开查询。"


def _conditions(question: str, metrics: Sequence[SemanticMetric]) -> tuple[str, bool]:
    """Preserve the original case of codes, marking the exact positions of the named measures."""
    rest = unicodedata.normalize("NFKC", question).strip()
    for term in sorted({t for m in metrics for t in [m.name, m.key, *(m.aliases or [])]}, key=len, reverse=True):
        for match in reversed(list(metric_choice._occurrences(rest.casefold(), term))):
            if metric_choice._normalize(rest[match.start():match.end()]) != metric_choice._normalize(term):
                return "", False
            rest = rest[:match.start()] + "\ufffc" + rest[match.end():]
    rest = re.sub(r"(?<=\ufffc)\s*(?:以及|还有|和|与|及|跟)\s*(?=\ufffc)", " ", rest)
    return intent.wording(rest), all(not gap.strip(" ,、") for gap in rest.split("\ufffc")[1:-1])


def _identity(metric: SemanticMetric, dimensions: list[dict], selected: dict[str, str], labels: dict[str, str]):
    # segment requires a confirmed binding for each explicit entity. For an open
    # code, two similarly named columns elsewhere cannot prove a common domain.
    identity = []
    for dim in dimensions:
        key = dim["key"]
        if key not in selected:
            continue
        entity = dim.get("entity_key")
        origin = ("entity", entity) if entity else ("column", metric.table_name, dim["column"], metric.sql_template)
        identity.append((origin, labels[key], selected[key]))
    return sorted(identity)


async def resolve(session: AsyncSession, subject: clarification.Subject, sources: Sequence[str],
                  anchor_ms: int | None, *, reading: intent.Reading | None = None
                  ) -> tuple[clarification.Subject, dict, str]:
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
    if reading and not subject.members:
        subject = intent.apply(reading, subject, choice)
        # Persist only the shared business wording. Individual tool keys are
        # resolved afresh against each revision on a clarification or retry.
        labels = object_filters.spoken_labels([d for d in metrics[0].dimensions or [] if not d.get("contribution_only")])
        subject = replace(subject, object_values=tuple((labels[k], v) for k, v in subject.object_values))
    subject = replace(subject, members=revisions)
    subject = clarification.require_period(subject)
    if subject.period.reason:
        return subject, {}, subject.period.reason
    if not subject.period.grain:
        subject = replace(subject, period=replace(subject.period, grain="total"))
    scope = meaning.bounds(subject.period)
    rest, contiguous = _conditions(metric_choice.lookup_text(subject), metrics)
    if not rest:
        return subject, {}, _COMMON
    members = []
    common = None
    for m in metrics:
        dims = [d for d in m.dimensions or [] if not d.get("contribution_only")]
        labels = object_filters.spoken_labels(dims)
        proposed = {key: value for label, value in subject.object_values for key in labels if labels[key] == label}
        if len(proposed) != len(subject.object_values):
            return subject, {}, _COMMON
        ambiguities = []
        filters, error = await metric_choice.segment(
            session, rest, m, source_name=names[m.source_id] if m.source_id in explicit else "",
            grain=subject.period.grain, proposed=proposed, ambiguities=ambiguities)
        if error:
            if ambiguities and contiguous and question.count(ambiguities[0].term) == 1:
                ambiguity = ambiguities[0]
                subject = replace(subject, object_term=ambiguity.term, options=ambiguity.options, object_values=())
            return subject, {}, error
        identity = _identity(m, dims, filters, labels)
        if (filters and not contiguous) or (common is not None and identity != common):
            return subject, {}, _COMMON
        common = identity
        member = metric_choice.bind({}, m)
        if filters:
            member.update(metric_filters=filters, metric_filter_labels={key: labels[key] for key in filters})
            if not members:
                # Display one object in the shared scope. Each member owns its
                # local keys for execution, evidence checks and later diagnosis.
                scope.update(metric_filters=filters, metric_filter_labels=member["metric_filter_labels"])
        members.append(member)
    scope["metrics"] = members
    return subject, scope, ""
