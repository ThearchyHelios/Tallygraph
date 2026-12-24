"""Read business definitions through the same grants and revisions as a question."""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Collection, Sequence
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.apps import access, versions
from app.semantics.metric_access import active_metrics
from app.core.artifact_store import canonical_json, content_hash
from app.data.metric_governance import MetricConsumers, metric_consumers, metric_workspaces
from app.db.models import AuditEvent
from app.db.models_metrics import SemanticMetric
from app.ledger import business_definition as business, descriptor, nlchange, semantic, uses

UNAVAILABLE = "可用口径已变化，请重新打开口径目录或重新提问。"


@dataclass
class Entry:
    revision: tuple[str, int]
    name: str
    label: str
    aliases: list[str]
    unit: str
    metric: SemanticMetric | None = None
    published: tuple[str, str, str] | None = None

    publication: AuditEvent | None = None

    @property
    def subject_id(self) -> str:
        return content_hash(canonical_json(["business_definition", self.revision[0]]))

    @property
    def native_ref(self) -> str:
        return content_hash(canonical_json(self.revision))

    @property
    def overrides(self) -> dict[str, str]:
        return self.publication.data["after"] if self.publication else {}

    @property
    def ref(self) -> str:
        # Opaque selector, never an authorization token. Resolve it against live grants on every read.
        if self.publication:
            return content_hash(canonical_json([self.revision, self.publication.id]))
        return self.native_ref

    def summary(self, workspace_id: str | None, level: str | None) -> dict[str, Any]:
        return {
            "ref": self.ref, "name": self.name, "caption": self.label,
            "kind": "metric" if self.metric else "published", "unit": self.unit,
            "origin": "workflow" if self.published else "modeling" if workspace_id else "independent",
            "release_level": (level if level in {"published", "governed"} else "unknown") if self.published else None,
            "aliases": list(dict.fromkeys(a for a in self.aliases if a and a != self.name)),
            "edition": str(self.revision[1]),
            "revision_number": self.publication.data["number"] if self.publication else 0,
        }

    async def detail(
        self, session: AsyncSession, *, with_actions: bool = False, usage: MetricConsumers | None = None, view=None,
    ) -> dict[str, Any]:
        workspace_id = level = None
        if self.metric is not None:
            data = await business.metric_definition(session, self.metric, view=view)
            workspace_id = (await metric_workspaces(session, [self.metric]))[self.metric.key]
        else:
            assert self.published
            workflow_id, card_id, measure = self.published
            desc = await descriptor.caliber_descriptor(session, workflow_id, self.revision[1], card_id)
            row = await versions.version_row(session, workflow_id, self.revision[1])
            if desc is None or row is None:
                raise HTTPException(409, UNAVAILABLE)
            level = row.level
            data = await business.published_definition(session, desc, row.graph, measure)
        fields = ("definition", "calculation", "subject", "inclusion", "date_basis", "calendar", "grain",
                  "source", "owner", "dimensions", "notes")
        detail = {**self.summary(workspace_id, level), **{key: data[key] for key in fields},
                  **{f"original_{k}": data[k] for k in ("definition", "owner") if k in self.overrides},
                  **self.overrides,
                  "unit": data["unit"] or self.unit, "edition": data["version"] or str(self.revision[1])}
        if with_actions:
            from app.modeling.publisher import resolve_modeling_role

            # Only the directory needs maintenance destinations. Keep them out of prompts,
            # historical answers, and every response to a reader or business reviewer.
            role = resolve_modeling_role(deps.current_principal())
            detail["can_publish_guidance"] = role in {"domain_owner", "builder"}
            detail["can_monitor"] = bool(self.metric and self.metric.date_column and data["date_basis"])
            detail["impact"] = await impact(session, self, usage=usage)
            if role == "builder":
                if self.published:
                    detail["management"] = {"workflow_id": self.published[0]}
                elif workspace_id:
                    detail["management"] = {"workspace_id": workspace_id, "metric_key": self.metric.key}
                else:
                    detail["management"] = {"metric_id": self.metric.id}
        return detail


async def _attach(session: AsyncSession, entries: list[Entry]) -> list[Entry]:
    # Only the head applies. An external change to the underlying revision requires fresh review.
    if not entries:
        return entries
    events = AuditEvent
    by_id = {e.subject_id: e for e in entries}
    heads = select(events.id, func.row_number().over(
        partition_by=events.subject_id, order_by=(events.at.desc(), events.id.desc())
    ).label("pos")).where(events.subject_kind == "business_definition",
                         events.action == "definition.publish", events.subject_id.in_(by_id)).subquery()
    rows = await session.scalars(select(events).join(heads, events.id == heads.c.id).where(heads.c.pos == 1))
    for event in rows:
        entry = by_id[event.subject_id]
        if event.data["native_ref"] == entry.native_ref:
            entry.publication = event
    return entries


async def impact(session: AsyncSession, entry: Entry, *, usage: MetricConsumers | None = None) -> dict:
    if deps.restricted():
        return {"scope": "restricted"}
    if entry.metric:
        refs = usage or (await metric_consumers(session, [entry.metric]))[entry.metric.key]
        return dict(scope="metric", watches=len(refs.watches), plans=len(refs.plans),
                    metrics=len(refs.metrics), pinned=len(refs.pinned_versions))
    counts = await uses.version_usage(session, entry.published[0], entry.revision[1])
    return dict(scope="workflow", **{k: counts[k] for k in ("answers", "exports", "schedules", "apps", "truncated")})


def _metric_entries(sources: dict[str, str], metrics: Sequence[SemanticMetric]) -> list[Entry]:
    clean = business.safe_text
    return [Entry((m.id, m.version), clean(m.name), clean(sources[m.source_id]),
                  [clean(a) for a in m.aliases or []], clean(m.unit), metric=m)
            for m in metrics if clean(m.name)]


async def workflow_candidates(session: AsyncSession, sources: dict[str, str] | None) -> list[Entry]:
    """Check workflow name collisions without re-reading the independent metrics or their guidance."""
    if sources is not None and not sources:
        return []
    clean = business.safe_text
    entries = []
    allowed = await access.usable_calibers(session, deps.current_principal()) if deps.restricted() else None
    if allowed is not None and not allowed:
        return []
    tools = {f"db_query__{name}" for name in sources.values()} if sources is not None else None
    for card in await nlchange.scoped_cards(session, tools):
        if allowed is not None and (card["workflow_id"], card["version"]) not in allowed:
            continue
        for item in card["metrics"]:
            if not clean(item.get("name")):
                continue
            aliases = list(item.get("synonyms") or [])
            if item.get("semantic") is not None:
                try:
                    model = semantic.QuerySemantics.model_validate(item["semantic"])
                except ValidationError:
                    continue
                if not model.enabled:
                    continue
                aliases.extend(model.aliases)
            published = nlchange.PublishedOption.of(card, item)
            entries.append(Entry(
                published.revision, clean(item["name"]), clean(card["caliber"]) or clean(card["workflow_name"]),
                [clean(a) for a in aliases], clean(item.get("unit")),
                published=(card["workflow_id"], card["card_id"], str(item["id"])),
            ))
    return entries


async def metric_entries(
    session: AsyncSession, source_ids: Sequence[str] = (), *, keys: Collection[str] | None = None,
) -> list[Entry]:
    """Return live independent metric revisions, including their latest authorized guidance."""
    sources, _, metrics = await active_metrics(session, source_ids, keys=keys)
    return await _attach(session, _metric_entries(sources, metrics))


async def directory(session: AsyncSession, source_ids: Sequence[str]) -> list[Entry]:
    """Read the authorized index only. Descriptions are loaded on demand, with no trial or query."""
    sources, _, metrics = await active_metrics(session, source_ids)
    entries = _metric_entries(sources, metrics)
    entries.extend(await workflow_candidates(session, sources if source_ids else None))
    return await _attach(session, entries)


async def metric_references(session: AsyncSession, metrics: Sequence[SemanticMetric]) -> dict[str, str]:
    """Resolve guidance for already-authorized metrics without scanning the rest of the catalog."""
    entries = [Entry((m.id, m.version), m.name, "", [], m.unit or "", metric=m) for m in metrics]
    return {e.metric.key: e.ref for e in await _attach(session, entries)}
