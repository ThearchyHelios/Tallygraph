"""Bind exact business names to enabled and authorized metric revisions.

Retrieval scores and conversation history are useful to find related material. They
cannot authorize a metric or settle a name shared by several definitions.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.chat import object_filters
from app.data.semantic_metrics import authorized_metric_source_ids
from app.db.models_metrics import SemanticMetric
from app.semantics import metric_access
from app.semantics.metric_access import _normalize, _occurrences, named_groups, with_workspace_names as with_workspace_names


@dataclass(frozen=True)
class Choice:
    metric: SemanticMetric | None = None
    question: str = ""
    options: tuple[str, ...] = ()
    candidates: tuple[tuple[str, int], ...] = ()
    explicit_source: str = ""
    calendar_text: str = ""
    multiple: bool = False


UNAVAILABLE = "当前范围内没有可用的已授权指标，请检查数据范围或联系指标维护者。"


def mentions(question: str, rows: Sequence[SemanticMetric]) -> list[SemanticMetric]:
    # A longer explicit name owns a nested alias. Distinct metric names in a
    # multi-measure request must not be collapsed into a single chosen metric.
    groups = named_groups(question, [(r.id, [r.name, r.key, *(r.aliases or [])]) for r in rows])
    if not groups:
        return []
    shared = set.intersection(*groups)
    if not shared and all(len(group) == 1 for group in groups):
        return []
    ids = shared or set.union(*groups)
    return [row for row in rows if row.id in ids]


def _labels(rows: Sequence[SemanticMetric], sources: dict[str, str]) -> tuple[str, ...]:
    from app.ledger.business_definition import safe_text

    labels = [safe_text(row.name) or "独立指标" for row in rows]
    if len(set(labels)) < len(labels):
        for i, row in enumerate(rows):
            details = [safe_text(sources[row.source_id]), safe_text(row.unit) or "未标单位"]
            labels[i] += "（" + "，".join(x for x in details if x) + "）"
    return _distinct_labels(labels)


def _distinct_labels(labels: Sequence[str]) -> tuple[str, ...]:
    # Source and unit can also coincide. Preserve the server's exact revision order.
    if len({_normalize(label) for label in labels}) != len(labels):
        return tuple(f"{i}. {label}" for i, label in enumerate(labels, 1))
    return tuple(labels)


def _calendar_text(question: str, hits: Sequence[SemanticMetric]) -> str:
    """Keep a date from consuming the beginning of an authorized metric or shared alias."""
    text = _normalize(question)
    starts = {match.start() for row in hits for term in (row.name, row.key, *(row.aliases or ()))
              for match in _occurrences(text, term)
              if text[:match.start()].rstrip().endswith(("周", "星期", "周日", "星期日", "月"))
              or re.search(r"月\s*\d{1,2}\s*$", text[:match.start()])}
    if not starts:
        return ""
    for i in sorted(starts, reverse=True):
        text = text[:i] + "\ufffc" + text[i:]
    return text


async def visible_metrics(session: AsyncSession, source_ids: Sequence[str], *, question: str = ""):
    return await metric_access.visible_metrics(session, source_ids, question=question,
                                               source_grants=authorized_metric_source_ids)


async def choose(session: AsyncSession, question: str, source_ids: Sequence[str],
                 *, selected: tuple[str, int] | None = None) -> Choice:
    def confirmed(row: SemanticMetric) -> Choice:
        return Choice(metric=row, explicit_source=sources[row.source_id] if row.source_id in explicit else "",
                      calendar_text=_calendar_text(question, [row]))

    if selected:
        sources, explicit, matches = await metric_access.active_metrics(
            session, source_ids, question=question, revision=selected, source_grants=authorized_metric_source_ids,
        )
        return confirmed(matches[0]) if matches else Choice(question=UNAVAILABLE)
    sources, explicit, rows, visible = await visible_metrics(session, source_ids, question=question)
    # Determine the full business name first. A disabled or out-of-scope
    # longer name must never fall back to a visible substring.
    groups = named_groups(question, [(r.id, [r.name, r.key, *(r.aliases or [])]) for r in rows])
    if len(groups) > 1 and not set.intersection(*groups):
        return Choice(multiple=True)
    named = mentions(question, rows)
    hits = [row for row in named if row in visible]
    if not hits:
        if named or "标准指标" in question:
            return Choice(question=UNAVAILABLE)
        return Choice()
    if len(hits) == 1:
        return confirmed(hits[0])
    labels = _labels(hits, sources)
    if len(labels) > 8:
        return Choice(question="找到多份同名口径，请先限定数据范围或请维护者补充口径名称。")
    return Choice(question="有多种可用口径，请选择要查询的一种。", options=labels,
                  candidates=tuple((r.id, r.version) for r in hits), calendar_text=_calendar_text(question, hits))


def bind(scope: dict[str, Any], metric: SemanticMetric) -> dict[str, Any]:
    return {**scope, "metric_id": metric.id, "metric_version": metric.version, "metric_key": metric.key,
            "metric_name": metric.name, "unit": metric.unit or ""}


def unrequested_filter(filters: dict[str, Any], question: str) -> bool:
    """A named metric does not permit adding an unmentioned business subgroup."""
    text = _normalize(question)
    for raw in filters.values():
        for value in raw if isinstance(raw, list) else [raw]:
            if value in (None, ""):
                continue
            term = _normalize(str(value))
            if (not term or term not in text
                    or (term.isascii() and not re.search(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])", text))):
                return True
    return False


def _remainder(question: str, metric: SemanticMetric, source_name: str = "") -> str:
    from app.chat.period import without_period

    text = _normalize(question)
    for term in sorted([metric.name, metric.key, *(metric.aliases or ()), source_name], key=len, reverse=True):
        for match in reversed(list(_occurrences(text, term))):
            text = text[:match.start()] + "\ufffc" + text[match.end():]
    return without_period(text).replace("\ufffc", " ")


def investigation_lookup(question: str, choice: Choice) -> str | None:
    """Remove causal wording only after protecting the named measure and its dates."""
    from app.chat.turn_attribution import has_attribution_intent

    if not choice.metric:
        return None
    extra = _remainder(question, choice.metric, choice.explicit_source)
    if not has_attribution_intent(extra) and "为何" not in extra:
        return None
    return re.sub(
        r"为什么会?|为何会?|怎么回事|主要原因|什么原因|原因|根因|归因|导致|分析|排查|解释|下钻|异动|"
        r"突然|暴跌|突增|激增|下滑|下跌|下降|减少|上涨|上升|增加|变化|波动|变动|出现|发生|了(?=[?。!]|$)",
        " ", extra,
    )


def bare_lookup(question: str, metric: SemanticMetric) -> bool:
    return not re.sub(r"请|帮我|查一下|查询|查|看看|看|呢|的|[\s,.。?!~至到-]", "", _remainder(question, metric))


# The original question survives date and grain edits. Remove the wording of
# those choices even after the user has resolved them on another page load.
_REQUEST_WORDS = re.compile(
    r"按(?:我有权限的|已授权的|确认的|已发布的)?(?:标准指标|标准口径|指标口径)|"
    r"最?近几[天日周月]|最近|近期|这段时间|这阵子|截至|截止|开始|以来|从|(?<= )内|整(?:个区间|天|周|月|季|年)|"
    r"只统计|仅统计|只算|只要|仅看|只看|仅限|筛选|范围|有效记录|帮我|帮忙|麻烦|一下|请问|查询|看看|告诉我|"
    r"一共|总计|合计|总共|统计|累计|汇总|分别|多少|总数|总额|全部|趋势|走势|还是|或者|"
    r"各(?:是|有)|和单位|仅|只|请|查|看|为|有|是|的|呢|[\s,.。?!:()、~至到-]"
)
_COUNT_ONCE = re.compile(
    r"(?:把|将)?同[一1](?:个|位|家)?(?P<subject>[\u4e00-\u9fff]{2,12}?)在同[一1](?P<period>小时|天|日|周|月|季度?|年)"
    r"内?的?(?:(?:多次|重复)(?:活动|记录|出现|操作))?只(?:算|计|统计)[一1]次"
)


def _count_matches(match: re.Match[str], metric: SemanticMetric, grain: str) -> bool:
    """Only remove a restatement of the registered subject and distinct count."""
    from app.chat.period import _GRAINS

    if grain != _GRAINS[match["period"]] or getattr(metric, "calc_mode", "expression") != "expression":
        return False
    if not any(name.endswith((match["subject"] + "数", match["subject"] + "总数"))
               for name in (metric.name, *(metric.aliases or ()))):
        return False
    return bool(re.fullmatch(r"\s*COUNT\s*\(\s*DISTINCT\s+[\w.]+\s*\)\s*", metric.sql_expression or "", re.I))


async def object_proposal(session, subject, choice):
    """Interpret a possible point lookup before choosing any business object."""
    from dataclasses import replace
    from datetime import date

    from app.chat.object_interpretation import interpret

    metric = choice.metric
    p = subject.period
    if (not metric or not subject.calendar_day or p.reason or p.grain not in (None, "total")
            or p.start != p.end):
        return subject, {}
    dims = [d for d in metric.dimensions or [] if not d.get("contribution_only")]
    labels = object_filters.spoken_labels(dims)
    if not labels or not _REQUEST_WORDS.sub("", _remainder(subject.question, metric, choice.explicit_source)):
        return subject, {}
    # This session has only read the directory. Release its connection during inference.
    await session.commit()
    result, usage = await interpret(subject.question, metric_name=metric.name,
                                    dimensions=list(labels.values()), business_day=subject.calendar_day)
    if not result or _normalize(result.metric) not in {
        _normalize(t) for t in [metric.name, metric.key, *(metric.aliases or ())]
    }:
        return subject, usage
    # The quoted date was checked in the metric's business calendar. Never
    # change an already resolved window or reuse an ambiguous fragment.
    day = date.fromisoformat(result.date)
    if (p.start and day != p.start) or subject.question.count(result.date_text) != 1:
        return subject, usage
    keys = {label: key for key, label in labels.items()}
    return replace(subject, period=replace(p, start=day, end=day, grain="total"),
                   object_date_text=result.date_text,
                   object_values=tuple((keys[f.dimension], f.value) for f in result.filters)), usage


def lookup_text(subject):
    """Remove only the date the assistant quoted, including its optional day marker."""
    if not subject.object_date_text:
        return subject.question
    before, marker, after = subject.question.partition(subject.object_date_text)
    if not marker:
        return subject.question
    return before.rstrip().removesuffix("在") + " " + after.lstrip().removeprefix("那天").removeprefix("当天")


async def segment(session: AsyncSession, question: str, metric: SemanticMetric, *,
                  source_name: str = "", grain: str = "", proposed: dict[str, str] | None = None,
                  ambiguities: list[object_filters.Ambiguity] | None = None) -> tuple[dict[str, str], str]:
    """Resolve exact business member names, never guesses made from an example value.

    A list of known members is not necessarily exhaustive, so a negative filter
    cannot be turned into an inclusion list of the remaining values.
    """
    from app.chat.query_period import template_filters_problem
    from app.data.entities import list_entities
    from app.db.models import DataSource
    from app.ledger.business_definition import safe_text

    text = _remainder(question, metric, source_name)
    if source_name:
        text = re.sub(r"来自|使用|数据源", " ", text)
    unit = _normalize(getattr(metric, "unit", "") or "")
    if unit:
        text = text.replace("多少" + unit, "多少")
        if unit == "元":
            text = text.replace("多少钱", "多少")
    text = _COUNT_ONCE.sub(lambda m: " " if _count_matches(m, metric, grain) else m[0], text)
    if re.search(r"不(?:包含|包括|含|计算|计入|算|看)|排除|剔除|扣除|扣掉|除了|以外", text):
        return {}, "这个指标还无法确认排除后的范围，请用要保留的具体业务对象重新提问。"
    dims = [dim for dim in metric.dimensions or [] if not dim.get("contribution_only")]
    if not proposed and not _REQUEST_WORDS.sub("", text):
        return {}, ""
    name = safe_text(metric.name) or "该指标"
    if not dims:
        return {}, f"「{name}」未配置可用于筛选的维度，无法按指定范围取数。请联系维护者补充维度。"
    source = await session.get(DataSource, metric.source_id)
    if not source or not source.enabled:
        return {}, UNAVAILABLE
    selected, remaining, ambiguous = object_filters.resolve(
        question, text, metric, dims, await list_entities(session), source, proposed)
    if ambiguous:
        if ambiguities is not None:
            ambiguities.append(ambiguous)
        return {}, f"「{ambiguous.term}」是指{'还是'.join(ambiguous.options)}？请选择要查询的范围。"
    # A proposal is useful only if every quoted condition is independently accounted for.
    if proposed:
        labels = object_filters.spoken_labels(dims)
        if selected.keys() != proposed.keys():
            hint = "、".join(labels.get(key, "") for key in proposed if labels.get(key))
            return {}, f"「{name}」的筛选范围还未核实，请核对{hint}的名称或编号。"
        for key, raw in proposed.items():
            actual = _normalize(selected[key])
            term = _normalize(raw)
            dim = _normalize(labels[key])
            if actual not in (term, term + dim, dim + term) and term not in (actual + dim, dim + actual):
                return {}, f"「{name}」的筛选范围存在冲突，请确认对象名称或编号。"
    if _REQUEST_WORDS.sub("", remaining):
        labels = "、".join(filter(None, (object_filters.label(d) for d in dims)))
        hint = f"可按{labels}筛选，请核对对象名称或编号。" if labels else "请核对对象名称或编号。"
        return {}, f"已识别「{name}」，还无法确认全部筛选范围。{hint}"
    if problem := template_filters_problem(metric, selected):
        return {}, problem
    return selected, ""


async def shared_name(session: AsyncSession, question: str, source_ids: Sequence[str], published: Sequence[Any]) -> Choice | None:
    """Combine already authorized alternatives without asking a model to rank definitions."""
    if not published:
        return None
    from app.ledger.business_definition import safe_text

    choice = await choose(session, question, source_ids)
    if choice.multiple:
        return Choice(question="问题还涉及其他指标，请分开询问已发布口径和其他指标。")
    if choice.metric:
        row = choice.metric
        local = [(safe_text(row.name) or "指标", (row.id, row.version))]
    elif choice.candidates:
        local = list(zip(choice.options, choice.candidates, strict=True))
    elif choice.question and choice.question != UNAVAILABLE:
        return choice
    elif len(published) > 1:
        local = []
    else:
        return None
    entries = [(safe_text(option.label) or "已发布口径", option.revision) for option in published]
    entries.extend((f"{label}（独立指标）", revision) for label, revision in local)
    labels, revisions = zip(*entries)
    if len(entries) > 8 or len(set(revisions)) != len(entries):
        return Choice(question="有多份同名定义，请限定数据范围，或请维护者补充能区分的口径名称。")
    question = ("已发布口径和独立指标都匹配这次提问，统计范围可能不同。请选择要用的定义。"
                if local else "有多种已发布口径符合提问，请核对统计范围后选择。")
    return Choice(question=question, options=_distinct_labels(labels), candidates=revisions)
