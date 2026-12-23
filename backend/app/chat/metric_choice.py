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
    rows = [r for r in await list_metrics(session, status="enabled") if r.source_id in sources]
    allowed = await authorized_metric_source_ids(session, deps.current_principal()) if deps.restricted() else set(sources)
    visible = [r for r in rows if r.source_id in allowed]
    if selected:
        match = next((r for r in visible if (r.id, r.version) == selected), None)
        return Choice(metric=match) if match else Choice(question=UNAVAILABLE)
    hits = mentions(question, visible)
    if not hits:
        if (len(visible) < len(rows) and mentions(question, rows)) or "标准指标" in question:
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
