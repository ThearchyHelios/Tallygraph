"""Live source grants, business labels and exact published metric revisions."""
from __future__ import annotations

from collections.abc import Collection, Sequence
import re
import unicodedata

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.data.semantic_metrics import authorized_metric_source_ids
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingWorkspace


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


async def with_workspace_names(session: AsyncSession, rows: list[SemanticMetric], allowed: set[str]) -> list[SemanticMetric]:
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


def active_metric_statement():
    """Read only live metrics paired with their enabled source, including in a reused session."""
    return (select(SemanticMetric, DataSource)
            .join(DataSource, SemanticMetric.source_id == DataSource.id)
            .where(SemanticMetric.status == "enabled", DataSource.enabled.is_(True))
            .execution_options(populate_existing=True))


async def _source_scope(session: AsyncSession, source_ids: Sequence[str], question: str, source_grants):
    sources = dict((await session.execute(select(DataSource.id, DataSource.name)
                                         .where(DataSource.enabled.is_(True)))).all())
    if source_ids:
        sources = {k: v for k, v in sources.items() if k in source_ids or v in source_ids}
    explicit = {k for k, v in sources.items() if any(_occurrences(_normalize(question), v))}
    if explicit:
        sources = {k: v for k, v in sources.items() if k in explicit}
    allowed = set(sources)
    if allowed and deps.restricted():
        allowed.intersection_update(await source_grants(session, deps.current_principal()))
    return sources, explicit, allowed


async def active_metrics(
    session: AsyncSession, source_ids: Sequence[str] = (), *, question: str = "",
    keys: Collection[str] | None = None, revision: tuple[str, int] | None = None,
    source_grants=authorized_metric_source_ids,
) -> tuple[dict[str, str], set[str], list[SemanticMetric]]:
    """Honor a pinned choice in SQL. An empty key set never widens into a catalog lookup."""
    sources, explicit, allowed = await _source_scope(session, source_ids, question, source_grants)
    if not allowed or keys is not None and not keys:
        return sources, explicit, []
    m = SemanticMetric
    query = (active_metric_statement().with_only_columns(m)
             .where(m.source_id.in_(allowed)).order_by(m.updated_at.desc(), m.key))
    if keys is not None:
        query = query.where(m.key.in_(keys))
    if revision is not None:
        query = query.where(m.id == revision[0], m.version == revision[1])
    rows = list(await session.scalars(query))
    return sources, explicit, await with_workspace_names(session, rows, allowed)


async def visible_metrics(
    session: AsyncSession, source_ids: Sequence[str], *, question: str = "",
    source_grants=authorized_metric_source_ids,
):
    """Free text also needs unavailable names so a shorter alias cannot silently replace them."""
    sources, explicit, allowed = await _source_scope(session, source_ids, question, source_grants)
    rows = list(await session.scalars(
        select(SemanticMetric).order_by(SemanticMetric.updated_at.desc(), SemanticMetric.key)
        .execution_options(populate_existing=True)
    ))
    rows = await with_workspace_names(session, rows, allowed)
    visible = [r for r in rows if r.source_id in allowed and r.status == "enabled"]
    return sources, explicit, rows, visible
