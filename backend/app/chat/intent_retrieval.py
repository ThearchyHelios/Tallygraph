"""Choose vocabulary for the reader, never a metric revision or query filter."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.api import deps
from app.chat import attribution_scope, object_filters
from app.chat.period import without_period
from app.data.entities import list_entities
from app.data.schema_view import _Index
from app.db.models import Conversation, ConversationTurn, DataSource, Run
from app.db.models_chat import ChatTurnJob
from app.db.portable import json_eq, json_text
from app.ledger import business_definition as business
from app.semantics.directory import Entry
from app.semantics.execution import BINDINGS, receipts
from app.semantics.metric_access import _normalize, _occurrences, named_groups


LIMIT = 40


async def _recent_choice(session, entries, tied):
    """Break a lexical tie with one verified choice, never with a transcript.

    Only a candidate's position can change. Earlier questions, filters,
    comments and answers never become part of the model request.
    """
    user = deps.current_principal()
    if not (user.verified and user.user_id and user.username and user.via == "session" and user.mode != "off"):
        return None
    j, t = ChatTurnJob, ConversationTurn
    ref = json_text(j.request, "definition_ref")
    rows = await session.execute(
        select(t.id, ref, j.request["business"]["selected"], j.request[BINDINGS], Run.options[BINDINGS],
               t.meta["feedback"]["rating"].as_string())
        .select_from(j).join(t, t.id == j.id).join(Conversation, Conversation.id == j.conversation_id)
        .join(Run, Run.id == j.run_id)
        .where(j.actor == user.username, json_eq(j.principal, "user_id", user.user_id),
               json_eq(j.principal, "verified", True), json_eq(j.principal, "via", "session"),
               Conversation.created_by == user.username, Conversation.archived.is_(False), Conversation.kind == "chat",
               t.conversation_id == j.conversation_id, t.run_id == j.run_id, t.status == "done",
               j.status == "succeeded", j.mode == "ask", ref.is_not(None), json_eq(j.request, "amended", True),
               json_text(j.request, "previous_turn").is_(None), json_text(j.request, "dashboard_context").is_(None),
               Run.started_by == user.username, Run.status == "succeeded", json_text(Run.origin, "turn_id") == j.id,
               Run.output["_evidence"]["doc_artifact"].as_string().is_not(None))
        .order_by(j.finished_at.desc(), j.id.desc()).limit(20)
    )
    by_revision = {entries[i].revision: i for i in tied if entries[i].metric}
    seen = set()
    for turn_id, ref, selected, expected, executed, rating in rows:
        if ref in seen:
            continue
        seen.add(ref)
        if rating == "down" or not selected or not expected or expected != executed:
            continue
        i = by_revision.get(tuple(selected))
        if (i is None or entries[i].ref != ref or list(expected) != [entries[i].metric.key]
                or expected[entries[i].metric.key].get("definition_ref") != ref):
            continue
        # Verify at most one run per request. A stale choice must not silently
        # fall back to an older run that happened to use the same vocabulary.
        turn = await session.get(t, turn_id, options=[load_only(t.id, t.run_id, t.meta, t.review)])
        proof = await attribution_scope.comparison(session, turn)
        if not proof or not proof.bindings or receipts(proof.bindings) != expected:
            return None
        return i
    return None


async def _documents(session, entries, text):
    """Batch-load only the metadata required to rank the authorized entries.

    Descriptions and member matches are local search signals. Neither raw
    definitions nor entity members are added to the model's vocabulary.
    """
    ids = {e.metric.source_id for e in entries if e.metric and (
        e.metric.dimensions or e.metric.description or e.overrides.get("definition"))}
    sources = {}
    if ids:
        rows = await session.execute(select(DataSource.id, DataSource.name, DataSource.options)
                                     .where(DataSource.id.in_(ids), DataSource.enabled.is_(True)))
        sources = {s.id: s for s in rows}
    entities = await list_entities(session) if any(e.metric and e.metric.dimensions for e in entries) else []
    keyed = {entity.key: [entity] for entity in entities}
    bindings, matches = {}, {}

    def object_words(metric, dim, source):
        # Match exactly as the eventual filter validator does. In particular,
        # the same column name in another table or source is not a binding.
        key = (source.id, metric.table_name, dim.get("column"), dim.get("entity_key"))
        if key not in bindings:
            possible = keyed.get(dim["entity_key"], []) if dim.get("entity_key") else entities
            bindings[key] = list(object_filters._entities(metric, dim, possible, source))
        if len(bindings[key]) != 1:
            return []
        entity, = bindings[key]
        pair = (source.id, entity.key)
        if pair not in matches:
            terms = [entity.label, *(entity.aliases or [])]
            terms.extend(name for name, _ in object_filters._members(entity, source))
            matches[pair] = list(dict.fromkeys(t for t in terms if t and _normalize(t) in text
                                                and next(_occurrences(text, t), None)))
        return matches[pair]

    for entry in entries:
        words = [entry.name, *entry.aliases, entry.label, entry.unit]
        metric = entry.metric
        source = sources.get(metric.source_id) if metric else None
        if source:
            dims = [d for d in metric.dimensions or [] if not d.get("contribution_only")]
            rules = (metric.sql_expression, metric.sql_template, metric.filter_sql)
            if not business._masked(source, *rules, metric.date_column, *(d.get("column") for d in dims)):
                words.extend(object_filters.spoken_labels(dims).values())
                for dim in dims:
                    words.extend(object_words(metric, dim, source))
                detail = {"definition": business.safe_text(entry.overrides.get("definition", metric.description))}
                words.append(business._protect(detail, *rules)["definition"][:512])
        elif not metric:
            words.append(business.safe_text(entry.overrides.get("definition"))[:512])
        yield _normalize(" ".join(filter(None, words)))


async def retrieve(session: AsyncSession, entries: Sequence[Entry], question: str, *,
                   context=None, history=True) -> list[Entry]:
    """Rank a fresh authorized directory, preserving each explicitly requested term.

    The server rechecks the entire directory for ambiguities and current
    permissions after interpretation. The prompt limit is never a tie-breaker.
    """
    text = _normalize(question)
    names = [(e.revision[0], [t for t in (e.name, *e.aliases) if t and _normalize(t) in text])
             for e in entries]
    groups = named_groups(text, names)
    explicit = set().union(*groups)
    prior = {_normalize(name) for name in ((context or {}).get("指标") or "").split("、") if name}
    scores = {}
    if len(entries) > LIMIT:
        # Reuse schema search's inverted BM25 index, including Chinese bigrams.
        # Strip dates for ranking only, so an object code cannot match the day.
        body = " ".join(without_period(word) for word in text.split())
        docs = [doc async for doc in _documents(session, entries, body)]
        scores = _Index(docs).score(body)

    recent = None
    if history and scores and not explicit and not prior:
        counts = Counter(scores.values())
        tied = [i for i, score in scores.items() if counts[score] > 1]
        if tied:
            recent = await _recent_choice(session, entries, tied)
    ranked = sorted(range(len(entries)), key=lambda i: (
        entries[i].revision[0] in explicit, _normalize(entries[i].name) in prior, scores.get(i, 0), i == recent
    ), reverse=True)
    # Even forty definitions sharing one alias cannot crowd out the second
    # measure of a multi-metric question. Keep all alternatives that fit.
    reserved = [next(i for i in ranked if entries[i].revision[0] in group) for group in groups]
    return [entries[i] for i in list(dict.fromkeys([*reserved, *ranked]))[:LIMIT]]
