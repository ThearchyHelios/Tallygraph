"""Change one verified operand from the preceding successful question in this conversation."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
import re

from app.chat import clarification, intent, meaning, metric_choice, object_filters
from app.db.base import SessionLocal
from app.db.models import Run
from app.db.models_chat import ChatTurnJob
from app.semantics.execution import BINDINGS, capture_scope

_UNCERTAIN = "想沿用上一问的指标和日期吗？请只提供要替换的对象名称或编号，或写明新的完整问题。"
_PREFIX = re.compile(r"^(?:那(?:么)?|请|再|我想|帮我|换(?:成|到)|改(?:成|为)|只看|看(?:看|一下)?|查(?:一下)?|如果是|用|\s)+")
_SUFFIX = re.compile(r"(?:的话|呢|怎么样|如何|是多少|多少|吧|啊|呀|[？?。，,！!\s])+$")


@dataclass(frozen=True)
class Prior:
    subject: clarification.Subject
    context: dict
    scope: dict
    request: dict
    metric: object


def candidate(text):
    return bool(text and len(text) <= 100 and (
        _PREFIX.match(text) or _SUFFIX.search(text) or object_filters._CODE.fullmatch(text.casefold())
    ))


async def previous(execution, sources, text):
    """Never use a client-edited answer, a different reader, or an outdated grant."""
    previous_id = execution.request.get("previous_turn")
    if not previous_id or not candidate(text):
        return None
    async with SessionLocal() as session:
        job = await session.get(ChatTurnJob, previous_id)
        if (not job or job.actor != execution.actor or job.conversation_id != execution.conversation_id
                or not job.run_id or job.status != "succeeded" or not job.request.get("business")
                or {item["id"] for item in job.request.get("scope") or []} != set(sources)):
            return None
        subject = clarification.Subject.load(job.request["business"])
        if not subject.selected or subject.members or subject.published_selected or subject.options:
            return None
        run = await session.get(Run, job.run_id)
        if not run or run.status != "succeeded":
            return None
        scope = (run.options or {}).get(meaning.OPTION) or {}
        if (not scope.get("metric_id") or scope.get("metric_group") or scope.get("comparison")
                or len(scope.get("metric_filters") or {}) != 1 or not job.request.get(BINDINGS)):
            return None
        try:
            await capture_scope(session, scope, expected=job.request[BINDINGS], definition_ref=job.request.get("definition_ref"))
        except (PermissionError, ValueError):
            return None
        chosen = await metric_choice.choose(session, subject.question, sources, selected=subject.selected)
        new = await metric_choice.choose(session, text, sources)
        if not chosen.metric or new.metric or new.multiple or new.question:
            return None
        key, = scope["metric_filters"]
        labels = object_filters.spoken_labels(chosen.metric.dimensions or [])
        if not labels.get(key):
            return None
        context = {"指标": scope["metric_name"], "可更换对象": labels[key]}
        return Prior(subject, context, scope, job.request, chosen.metric)


def amend(prior: Prior | None, question, reading):
    """Accept exactly one new value. Replay the full old question with the original metric revision."""
    if not prior:
        return None, ""
    original = prior.subject
    label = prior.context["可更换对象"]
    key, = prior.scope["metric_filters"]
    text = _SUFFIX.sub("", _PREFIX.sub("", question)).strip()
    if reading and reading.kind not in ("reply", "lookup"):
        return None, ""
    if not text or (text == question.strip() and not object_filters._CODE.fullmatch(text.casefold()) and not (reading and reading.kind == "reply")):
        return None, ""
    suggested = dict(intent.object_values(reading, replace(original, question=question), prior.metric)) if reading else {}
    value = suggested.get(key) or text.removeprefix(label).removesuffix(label).strip()
    literal_code = object_filters._CODE.fullmatch(value.casefold())
    if not (literal_code or suggested) and not (reading and reading.kind == "reply"):
        return (None, _UNCERTAIN) if text[:1].isdigit() else (None, "")
    if (not value or value in ("全部", "其他", "所有") or text not in (value, label + value, value + label)
            or (reading and reading.filters and (len(reading.filters) != 1 or not suggested))
            or (not literal_code and (not suggested or text == value))
            or re.search(r"不含|排除|但是|仅看|只算|而且|还有|以及|[?？,，。]", value)):
        return None, _UNCERTAIN
    old = dict(original.object_values).get(key) or prior.scope["metric_filters"][key]
    if not old or original.question.count(old) != 1:
        return None, _UNCERTAIN
    phrase = original.question.replace(old, value, 1)
    # The change may not alter a date, the measure or any other operand.
    if original.calendar_day:
        day = date.fromisoformat(original.calendar_day)
        if meaning.question_period(phrase, day) != meaning.question_period(original.question, day):
            return None, _UNCERTAIN
    return replace(original, question=phrase, object_values=((key, value),)), ""


def unbound_reply(text, reading):
    """A short code with no usable antecedent is not a new unrestricted analysis."""
    raw = _SUFFIX.sub("", _PREFIX.sub("", text)).strip()
    return bool((reading and reading.kind == "reply")
                or (raw != text.strip() and object_filters._CODE.fullmatch(raw.casefold())))
