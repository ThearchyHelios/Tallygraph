"""Read business definitions through the same grants and revisions as a question."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.apps import access, versions
from app.chat.metric_choice import named_groups, visible_metrics
from app.core.artifact_store import canonical_json, content_hash
from app.data.metric_governance import metric_workspaces
from app.db.models import AuditEvent, WorkflowVersion
from app.db.models_metrics import SemanticMetric
from app.ledger import business_definition as business, descriptor, nlchange, semantic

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

    async def detail(self, session: AsyncSession, *, with_actions: bool = False) -> dict[str, Any]:
        workspace_id = level = None
        if self.metric is not None:
            data = await business.metric_definition(session, self.metric)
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
            from app.chat.definition_maintenance import _impact
            from app.modeling.publisher import resolve_modeling_role

            # Only the directory needs maintenance destinations. Keep them out of prompts,
            # historical answers, and every response to a reader or business reviewer.
            role = resolve_modeling_role(deps.current_principal())
            detail["can_publish_guidance"] = role in {"domain_owner", "builder"}
            detail["can_monitor"] = bool(self.metric and self.metric.date_column and data["date_basis"])
            detail["impact"] = await _impact(session, self)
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


async def directory(session: AsyncSession, source_ids: Sequence[str]) -> list[Entry]:
    """Read the authorized index only. Descriptions are loaded on demand, with no trial or query."""
    clean = business.safe_text
    sources, _, _, metrics = await visible_metrics(session, source_ids)
    entries = []
    for m in metrics:
        if clean(m.name):
            entries.append(Entry((m.id, m.version), clean(m.name), clean(sources[m.source_id]),
                                 [clean(a) for a in m.aliases or []], clean(m.unit), metric=m))
    allowed = await access.usable_calibers(session, deps.current_principal()) if deps.restricted() else None
    if allowed is not None and not allowed:
        return await _attach(session, entries)
    tools = {f"db_query__{name}" for name in sources.values()} if source_ids else None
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
    return await _attach(session, entries)


async def read(session: AsyncSession, source_ids: Sequence[str], refs: Sequence[str]) -> list[dict[str, Any]]:
    entries = await directory(session, source_ids)
    if not refs:
        from app.chat.definition_maintenance import awaiting_review
        pending_refs = await awaiting_review(session, entries)
        owners = await metric_workspaces(session, [e.metric for e in entries if e.metric])
        versions_in_scope = {(e.published[0], e.revision[1]) for e in entries if e.published}
        levels = {}
        if versions_in_scope:
            v = WorkflowVersion
            levels = {(wid, number): level for wid, number, level in await session.execute(
                select(v.workflow_id, v.version, v.level).where(tuple_(v.workflow_id, v.version).in_(versions_in_scope))
            )}
        result = []
        for entry in sorted(entries, key=lambda e: (e.name, e.label, e.ref)):
            workspace_id = owners[entry.metric.key] if entry.metric else None
            level = levels.get((entry.published[0], entry.revision[1])) if entry.published else None
            result.append({**entry.summary(workspace_id, level), "pending": entry.ref in pending_refs})
        return result
    chosen = {entry.ref: entry for entry in entries}
    if len(set(refs)) != len(refs) or any(ref not in chosen for ref in refs):
        raise HTTPException(409, UNAVAILABLE)
    return [await chosen[ref].detail(session, with_actions=True) for ref in refs]


async def select_for_question(session: AsyncSession, source_ids: Sequence[str], ref: str, question: str) -> Entry:
    """A comparison can settle a name collision, never replace the metric the user actually asks for."""
    entries = {e.ref: e for e in await directory(session, source_ids)}
    if ref not in entries:
        raise HTTPException(409, UNAVAILABLE)
    groups = named_groups(question, [(key, [e.name, *e.aliases]) for key, e in entries.items()])
    if not groups or any(ref not in group for group in groups):
        raise HTTPException(422, "请只询问已选的指标，或取消选择后重新提问。")
    return entries[ref]


async def pending(session: AsyncSession, turn_id: str, actor: str | None) -> list[dict[str, Any]]:
    """A user-editable transcript is not a source of binding information."""
    from sqlalchemy import select

    from app.api.conversations import turn_access
    from app.chat.clarification import Subject
    from app.db.models import ConversationTurn
    from app.db.models_chat import ChatTurnJob

    conversation, turn = await turn_access(session, turn_id)
    job = await session.get(ChatTurnJob, turn.id)
    latest = await session.scalar(select(ConversationTurn.id).filter_by(conversation_id=conversation.id)
                                  .order_by(ConversationTurn.seq.desc()).limit(1))
    if (conversation.kind != "chat" or conversation.archived or latest != turn.id or not job
            or job.status != "succeeded" or job.actor != actor or not job.request.get("business")):
        raise HTTPException(409, UNAVAILABLE)
    subject = Subject.load(job.request["business"])
    if (subject.selected or not 2 <= len(subject.candidates) <= 8
            or len(subject.candidates) != len(subject.options)
            or (subject.period.reason and not subject.published_choice)):
        raise HTTPException(409, UNAVAILABLE)
    scope = [s["id"] for s in job.request.get("scope") or []]
    entries = {e.revision: e for e in await directory(session, scope)}
    if any(rev not in entries for rev in subject.candidates):
        raise HTTPException(409, UNAVAILABLE)
    refs = job.request.get("choice_refs", {})
    if any(refs.get(entries[rev].native_ref, entries[rev].ref) != entries[rev].ref for rev in subject.candidates):
        raise HTTPException(409, UNAVAILABLE)
    return [{**await entries[rev].detail(session), "option": label}
            for rev, label in zip(subject.candidates, subject.options, strict=True)]
