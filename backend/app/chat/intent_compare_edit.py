"""Edit the target observation of an attested comparison without losing its direction."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
import re

from app.chat import intent_compare_reply, intent_comparison, meaning
from app.chat.period import Period


_CANCEL = re.compile(
    r"(?:(?:取消|去掉|停止|结束|不再|不需要|不用|不要|别|不)(?:这次的?)?(?:比较|对比|比)(?:了)?"
    r"(?:,?只看(?:本期|这一期|当期))?|只看(?:本期|这一期|当期))"
)


def cancel(question: str) -> bool:
    return bool(_CANCEL.fullmatch(intent_compare_reply._words(question)))


def for_edit(prior):
    """Return a one-bucket lookup only if its replay exactly accounts for the sealed pair."""
    from app.chat.intent_reply import _compose

    scope, subject = prior.scope, prior.subject
    windows = intent_comparison.windows(scope)
    if (len(windows) != 2 or not subject.calendar_day or subject.intent_kind != "compare"
            or subject.selected != (scope.get("metric_id"), scope.get("metric_version"))
            or tuple(scope.get("metric_exclusions") or ()) != subject.exclusions
            or subject.members or scope.get("metric_group")):
        return None
    filters = scope.get("metric_filters") or {}
    if subject.comparison_reply:
        if filters != dict(subject.comparison_filters):
            return None
        checked = intent_compare_reply.plan(subject)
    else:
        checked = intent_comparison.read(subject.question, date.fromisoformat(subject.calendar_day))
    if not checked:
        return None
    replayed = {**meaning.bounds(checked.period), **checked.scope}
    if any(scope.get(key) != replayed.get(key) for key in ("comparison", "comparison_kind", "start", "end", "grain")):
        return None
    # In "前天比昨天" the target is the earlier observation, not the end of the range.
    target = Period(*windows[1], "total")
    single = {k: v for k, v in scope.items() if k not in {"comparison", "comparison_kind"}}
    single.update(meaning.bounds(target))
    lookup = _compose(prior, target, filters, None)
    return replace(prior, scope=single, subject=replace(lookup, comparison_reply="", comparison_filters=()))


def resume(prior, amended):
    """Apply the original relation to a validated edit and check its new calendar alignment."""
    if (amended.selected != prior.subject.selected or amended.intent_kind != "lookup"
            or amended.period.grain != "total" or amended.members):
        return None, "请先取消比较，再调整分组或统计粒度。"
    relation = prior.subject.comparison_reply
    if not relation:
        pair = prior.scope["comparison"]
        relation = "和前一期比" if pair["base"] < pair["target"] else "和下一期比"
    compared = replace(amended, intent_kind="compare", comparison_reply=relation,
                       comparison_filters=amended.object_values)
    if not intent_compare_reply.plan(compared):
        return None, "按新的条件无法延续原比较，请重新说明两个期间，或先取消比较。"
    return compared, ""
