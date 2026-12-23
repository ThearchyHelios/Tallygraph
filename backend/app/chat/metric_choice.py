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


@dataclass(frozen=True)
class Choice:
    metric: SemanticMetric | None = None
    question: str = ""
    options: tuple[str, ...] = ()
    candidates: tuple[tuple[str, int], ...] = ()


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


def mentions(question: str, rows: Sequence[SemanticMetric]) -> list[SemanticMetric]:
    text = _normalize(question)
    spans: dict[tuple[int, int], set[str]] = {}
    for row in rows:
        for term in [row.name, row.key, *(row.aliases or [])]:
            for match in _occurrences(text, term):
                spans.setdefault(match.span(), set()).add(row.id)
    # A longer explicit name owns a nested alias. Distinct metric names in a
    # multi-measure request must not be collapsed into a single chosen metric.
    groups = [ids for (i, j), ids in spans.items()
              if not any(a <= i and b >= j and b - a > j - i for a, b in spans)]
    if not groups:
        return []
    shared = set.intersection(*groups)
    if not shared and all(len(group) == 1 for group in groups):
        return []
    ids = shared or set.union(*groups)
    return [row for row in rows if row.id in ids]


def _labels(rows: Sequence[SemanticMetric], sources: dict[str, str]) -> tuple[str, ...]:
    labels = [row.name for row in rows]
    if len(set(labels)) < len(labels):
        labels = [f"{r.name}（{sources[r.source_id]}，{r.unit or '未标单位'}）" for r in rows]
    return tuple(labels)


async def choose(session: AsyncSession, question: str, source_ids: Sequence[str],
                 *, selected: tuple[str, int] | None = None) -> Choice:
    sources = dict((await session.execute(select(DataSource.id, DataSource.name)
                                         .where(DataSource.enabled.is_(True)))).all())
    if source_ids:
        sources = {k: v for k, v in sources.items() if k in source_ids or v in source_ids}
    explicit = {k for k, v in sources.items() if any(_occurrences(_normalize(question), v))}
    if explicit:
        sources = {k: v for k, v in sources.items() if k in explicit}
    rows = await list_metrics(session)
    allowed = await authorized_metric_source_ids(session, deps.current_principal()) if deps.restricted() else set(sources)
    visible = [r for r in rows if r.source_id in sources and r.source_id in allowed and r.status == "enabled"]
    if selected:
        match = next((r for r in visible if (r.id, r.version) == selected), None)
        return Choice(metric=match) if match else Choice(question=UNAVAILABLE)
    # Determine the full business name first. A disabled or out-of-scope
    # longer name must never fall back to a visible substring.
    named = mentions(question, rows)
    hits = [row for row in named if row in visible]
    if not hits:
        if named or "标准指标" in question:
            return Choice(question=UNAVAILABLE)
        return Choice()
    if len(hits) == 1:
        return Choice(metric=hits[0])
    labels = _labels(hits, sources)
    if len(set(labels)) != len(labels) or len(labels) > 8:
        return Choice(question="找到多份同名口径，请先限定数据范围或请维护者补充口径名称。")
    return Choice(question="有多种可用口径，请选择要查询的一种。", options=labels,
                  candidates=tuple((r.id, r.version) for r in hits))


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


def _remainder(question: str, metric: SemanticMetric) -> str:
    from app.chat.period import without_period

    text = _normalize(question)
    for term in sorted([metric.name, metric.key, *(metric.aliases or ())], key=len, reverse=True):
        for match in reversed(list(_occurrences(text, term))):
            text = text[:match.start()] + "\ufffc" + text[match.end():]
    return without_period(text).replace("\ufffc", " ")


def bare_lookup(question: str, metric: SemanticMetric) -> bool:
    return not re.sub(r"请|帮我|查一下|查询|查|看看|看|呢|的|[\s,.。?!~至到-]", "", _remainder(question, metric))


async def segment(session: AsyncSession, question: str, metric: SemanticMetric) -> tuple[dict[str, str], str]:
    """Resolve exact business member names, never guesses made from an example value.

    A list of known members is not necessarily exhaustive, so a negative filter
    cannot be turned into an inclusion list of the remaining values.
    """
    from app.data.entities import confirmed_bindings, list_entities
    from app.data.names import name_key

    text = _remainder(question, metric)
    if re.search(r"不(?:包含|包括|含|计算|计入|算|看)|排除|剔除|扣除|除了|以外", text):
        return {}, "这个指标还无法确认排除后的范围，请用要保留的具体业务对象重新提问。"
    dims = [dim for dim in metric.dimensions or [] if not dim.get("contribution_only")]
    issue = "无法确认筛选范围，请使用已确认的业务对象名称，并在问题里写明指标和时间。"
    if not dims:
        if re.search(r"(?:仅看|只看|仅限|只统计)(?!有效记录|合计|总计|\s*$)\s*[^\s,。?!]", text):
            return {}, issue
        # A short modifier attached directly to the metric is a potential
        # missing dimension, e.g. a branch name absent from the dictionary.
        prefix = re.match(r"^\s*([\u4e00-\u9fff]{2,8})(?:的)?\s+(?:有|是|多少|合计|总计|一共|总共|$)", text)
        if prefix and not re.search(r"请|查|看|帮|统计|合计|总计|上周|最近|近期|截止|截至|每|过去|全部|有效|汇总", prefix[1]):
            return {}, issue
        return {}, ""

    # Only members bound to this exact source, table and column are usable.
    entities = await list_entities(session)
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
    residue = re.sub(r"只统计|仅统计|仅看|只看|仅限|筛选|范围|有效记录|帮我|请问|查询|查一下|看看|"
                     r"一共|总计|合计|总共|统计|累计|汇总|分别|多少|总数|总额|全部|仅|只|请|查|看|为|有|是|的|呢|"
                     r"[\s,.。?!:()、~至到-]", "", text)
    if residue:
        return {}, issue
    return selected, ""
