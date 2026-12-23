"""Bind exact business names to enabled and authorized metric revisions.

Retrieval scores and conversation history are useful to find related material. They
cannot authorize a metric or settle a name shared by several definitions.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any
import unicodedata

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.data.semantic_metrics import authorized_metric_source_ids, list_metrics
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingWorkspace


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


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().casefold()


def _occurrences(text: str, term: str):
    term = _normalize(term)
    if len(term) < 2:
        return
    pattern = re.escape(term)
    if term[0].isascii() and term[0].isalnum():
        pattern = r"(?<![a-z0-9_])" + pattern
    if term[-1].isascii() and term[-1].isalnum():
        pattern += r"(?![a-z0-9_])"
    yield from re.finditer(pattern, text)


def named_groups(question: str, names: Sequence[tuple[str, Sequence[str]]]) -> list[set[str]]:
    """Keep all definitions of each explicit business term, ignoring shorter nested aliases."""
    text = _normalize(question)
    spans: dict[tuple[int, int], set[str]] = {}
    for key, terms in names:
        for term in terms:
            for match in _occurrences(text, term):
                spans.setdefault(match.span(), set()).add(key)
    return [ids for (i, j), ids in sorted(spans.items())
            if not any(a <= i and b >= j and b - a > j - i for a, b in spans)]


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
              if text[:match.start()].rstrip().endswith(("周", "星期", "周日", "星期日", "月"))}
    if not starts:
        return ""
    for i in sorted(starts, reverse=True):
        text = text[:i] + "\ufffc" + text[i:]
    return text


async def _with_workspace_names(session: AsyncSession, rows: list[SemanticMetric], allowed: set[str]) -> list[SemanticMetric]:
    """Recover only the old, generated sheet-name label of a proven workspace publication."""
    from app.ledger.business_definition import safe_text

    legacy = {m.key: m for m in rows if m.source_id in allowed and m.owner_workspace_id and m.table_name
              and m.name == f"{m.table_name} 核心指标" and not safe_text(m.name)}
    if not legacy:
        return rows
    query = (select(ModelingWorkspace.id, ModelingWorkspace.name, ModelingWorkspace.source_ids,
                    ModelingCandidate.target_ref, ModelingCandidate.baseline_payload)
             .join(ModelingCandidate, ModelingWorkspace.id == ModelingCandidate.workspace_id)
             .where(ModelingWorkspace.active_snapshot_version > 0,
                    ModelingWorkspace.id.in_({m.owner_workspace_id for m in legacy.values()}),
                    ModelingCandidate.kind == "metric", ModelingCandidate.target_ref.in_(legacy)))
    names: dict[str, str] = {}
    for owner, title, source_ids, key, baseline in await session.execute(query):
        m = legacy[key]
        if owner != m.owner_workspace_id or m.source_id not in (source_ids or []):
            continue
        tech = (baseline or {}).get("technical") or {}
        if tech.get("source_id") != m.source_id or tech.get("table_name") != m.table_name:
            continue
        names[key] = safe_text(title, raw=m.table_name) if key not in names else ""

    def display(m: SemanticMetric) -> SemanticMetric:
        if not names.get(m.key):
            return m
        # Keep the identity map and stored name intact. In particular, a read must not
        # change the metric's version, monitor fingerprints or published snapshots.
        return SemanticMetric(name=names[m.key], **{
            col.key: getattr(m, col.key) for col in SemanticMetric.__table__.columns if col.key != "name"
        })

    return [display(m) for m in rows]


async def visible_metrics(session: AsyncSession, source_ids: Sequence[str], *, question: str = ""):
    """Use the same active sources and grants for browsing and matching."""
    sources = dict((await session.execute(select(DataSource.id, DataSource.name)
                                         .where(DataSource.enabled.is_(True)))).all())
    if source_ids:
        sources = {k: v for k, v in sources.items() if k in source_ids or v in source_ids}
    explicit = {k for k, v in sources.items() if any(_occurrences(_normalize(question), v))}
    if explicit:
        sources = {k: v for k, v in sources.items() if k in explicit}
    rows = await list_metrics(session)
    allowed = await authorized_metric_source_ids(session, deps.current_principal()) if deps.restricted() else set(sources)
    rows = await _with_workspace_names(session, rows, allowed)
    visible = [r for r in rows if r.source_id in sources and r.source_id in allowed and r.status == "enabled"]
    return sources, explicit, rows, visible


async def choose(session: AsyncSession, question: str, source_ids: Sequence[str],
                 *, selected: tuple[str, int] | None = None) -> Choice:
    sources, explicit, rows, visible = await visible_metrics(session, source_ids, question=question)

    def confirmed(row: SemanticMetric) -> Choice:
        return Choice(metric=row, explicit_source=sources[row.source_id] if row.source_id in explicit else "",
                      calendar_text=_calendar_text(question, [row]))

    if selected:
        match = next((r for r in visible if (r.id, r.version) == selected), None)
        return confirmed(match) if match else Choice(question=UNAVAILABLE)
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


async def segment(session: AsyncSession, question: str, metric: SemanticMetric, *,
                  source_name: str = "", grain: str = "") -> tuple[dict[str, str], str]:
    """Resolve exact business member names, never guesses made from an example value.

    A list of known members is not necessarily exhaustive, so a negative filter
    cannot be turned into an inclusion list of the remaining values.
    """
    from app.data.entities import confirmed_bindings, list_entities
    from app.data.names import name_key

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
    issue = "无法确认筛选范围，请使用已确认的业务对象名称，并在问题里写明指标和时间。"

    # Only members bound to this exact source, table and column are usable.
    entities = await list_entities(session) if dims else []
    matches = []
    for dim in dims:
        for entity in entities:
            if dim.get("entity_key") and entity.key != dim["entity_key"]:
                continue
            bindings = confirmed_bindings(entity, source_id=metric.source_id, table_name=metric.table_name)
            if not any(name_key(b.get("column_name", "")) == name_key(dim["column"].split(".")[-1])
                       for b in bindings):
                continue
            for member in entity.members or []:
                for term in (member.get("label"), member.get("value"), *(member.get("aliases") or [])):
                    if not term:
                        continue
                    for hit in _occurrences(text, str(term)):
                        matches.append((hit.start(), hit.end(), dim["key"], member.get("value")))
    selected = {}
    for i, j, key, value in sorted(set(matches), key=lambda m: m[0]):
        if any(a <= i and b >= j and b - a > j - i for a, b, *_ in matches):
            continue
        if key in selected and selected[key] != text[i:j]:
            return {}, issue
        if any((a, b) == (i, j) and (k, v) != (key, value) for a, b, k, v in matches):
            return {}, issue
        selected[key] = text[i:j]
    for value in selected.values():
        text = text.replace(value, " ")
    # A residual condition such as an unregistered region must not silently
    # disappear when an otherwise valid metric would return a global total.
    for dim in dims:
        text = text.replace(_normalize(dim.get("label") or dim["key"]), "")
    if _REQUEST_WORDS.sub("", text):
        return {}, issue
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
