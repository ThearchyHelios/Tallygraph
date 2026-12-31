"""Exact-coordinate reads, visibility and projections. No lookup by equivalent content."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, can_read_run, current_principal
from app.db.base import utcnow
from app.db.models import Run
from app.db.models_tally import TallyAction, TallyDelivery, TallyDependencyEdge, TallyEvent, TallyMaterial, TallyRecord

from .. import editions
from ..contracts import Json, digest, require
from ..v2_contracts import INVESTIGATION_EDITION_V4
from . import access, native
from .access import authorize, current_sources, descriptor, identity, presented_descriptor, validate_actor


def result_digest(results):
    """Commit the entire wire, including every child, local operand, partition and alias."""
    return digest(["tally.full-results/3", results])


def statements_of(result):
    if "dag" in result:
        return result["parent_result"]["replay_material"]["dependency_queries"]
    return result["replay_material"]["queries"]


async def original(s: AsyncSession, uid: str) -> TallyRecord:
    row = await s.get(TallyRecord, uid)
    require(row, "record_unavailable", "原件不存在或无权访问。", status=404)
    action = await s.get(TallyAction, row.action_id, populate_existing=True)
    return _checked_original(row, action)


def _checked_original(row: TallyRecord, action: TallyAction | None) -> TallyRecord:
    data = row.body
    require(digest(data) == row.fingerprint and data["id"] == row.id and data["action"] == row.action_id
            and data["release"] == row.release_id and data["kind"] == row.kind and data["parents"] == row.parents
            and data["actor_id"] == row.actor_id and data["run_id"] == row.run_id and row.purpose == data["purpose"]
            and data["expires_at"] == row.expires_at.isoformat(), "record_mismatch", "原件身份校验失败。", status=409)
    require(action and action.state == "committed" and data["attempt"] == action.attempt
            and action.actor_id == row.actor_id, "uncommitted", "原件尚未提交。", status=409)
    if action.kind == "investigation_v4" or data.get("edition") == INVESTIGATION_EDITION_V4:
        require(action.kind == "investigation_v4" and row.kind == "investigation"
                and data.get("edition") == INVESTIGATION_EDITION_V4 and action.result_id == row.id
                and action.release_id == row.release_id and action.consumed.get("record_fingerprint") == row.fingerprint,
                "record_mismatch", "调查原件与提交回执不一致。", status=409)
    if (action.reserved.get("full_results") or "committed_result_digest" in data
            or (data.get("method_manifest") or {}).get("edition") == "tae.graph/3.0.0"):
        receipt = action.consumed.get("execution", {})
        require(action.reserved.get("full_results") and receipt.get("record_fingerprint") == row.fingerprint
                and data.get("committed_result_digest") == receipt.get("committed_result_digest")
                == result_digest(data.get("results")), "result_mismatch", "完整执行结果与提交时的摘要不符。", status=409)
    return row


async def materials(s: AsyncSession, record: TallyRecord) -> Json:
    stored = await s.get(TallyMaterial, record.id)
    require(stored and stored.expires_at > utcnow(), "material_expired", "原始材料已到期或不可用。", status=410)
    return _checked_content(record, stored)


def _checked_content(record: TallyRecord, stored: TallyMaterial) -> Json:
    require(record.body.get("material_hash") == stored.content_hash == digest(stored.content),
            "evidence_corrupt", "原始材料校验失败。", status=409)
    return stored.content


async def investigation_vocabulary(s: AsyncSession):
    """Return private identifiers and live origin IDs, without exporting any raw evidence."""
    return await _investigation_vocabulary(s, None)


async def sealed_source_vocabulary(s: AsyncSession, source_ids: set[str]) -> set:
    """Screen new public text against live log evidence while allowing reuse of the same subject and release."""
    private, _ = await _investigation_vocabulary(s, source_ids)
    return private


def _mentions_sources(record: TallyRecord, stored: TallyMaterial, source_ids: set[str]) -> bool:
    """Find source references in unverified data. Any match requires checking the entire seal."""

    def matches(item: object) -> bool:
        return isinstance(item, dict) and isinstance(item.get("source_id"), str) and item["source_id"] in source_ids

    body = record.body if isinstance(record.body, dict) else {}
    vector = body.get("vector")
    if isinstance(vector, dict) and any(isinstance(key, str) and key in source_ids for key in vector):
        return True
    content = stored.content if isinstance(stored.content, dict) else {}
    bindings = content.get("bindings")
    if isinstance(bindings, dict) and any(matches(binding) for binding in bindings.values()):
        return True
    investigation = body.get("investigation")
    probes = investigation.get("probes") if isinstance(investigation, dict) else None
    return isinstance(probes, list) and any(
        isinstance(probe, dict) and matches(probe.get("coverage_proof")) for probe in probes)


async def _investigation_vocabulary(s: AsyncSession, source_ids: set[str] | None):
    private, origins = set(), set()
    now = utcnow()
    query = (select(TallyRecord, TallyAction, TallyMaterial)
             .join(TallyMaterial, TallyMaterial.record_id == TallyRecord.id)
             .outerjoin(TallyAction, TallyAction.id == TallyRecord.action_id)
             .where(TallyRecord.kind == "investigation", TallyRecord.expires_at > now, TallyMaterial.expires_at > now)
             .execution_options(populate_existing=True, yield_per=16))
    rows = await s.stream(query)
    try:
        async for record, action, stored in rows:
            edition = record.body.get("edition") if isinstance(record.body, dict) else None
            if edition != INVESTIGATION_EDITION_V4 and not (action and action.kind == "investigation_v4"):
                continue
            if source_ids is not None and not _mentions_sources(record, stored, source_ids):
                continue
            _checked_original(record, action)
            material = _checked_content(record, stored)
            plan = record.body["investigation"]
            if source_ids is None:
                origins.add(record.id)
                private.update((record.id, record.release_id, plan["investigation_id"], plan["subject"]))
            private.update(access.investigation_identifiers(plan, material))
    finally:
        await rows.close()
    return private, origins


async def load(s: AsyncSession, p: Principal, uid: str, *, recipient: bool = False,
               active_run: str | None = None) -> dict[str, TallyRecord]:
    """Authorization is the intersection over the actual dependency DAG, including every original run."""
    result: dict[str, TallyRecord] = {}
    await validate_actor(s, p)
    who = identity(p)
    seals = {}

    async def visit(key: str) -> None:
        if key in result:
            return
        require(len(result) < 500, "dependency_limit", "原件依赖过多，请分批查看。")
        row = await s.get(TallyRecord, key, populate_existing=True)
        require(row, "record_unavailable", "原件不存在或无权访问。", status=404)
        if key == uid and row.actor_id != who and not recipient:
            delivered = await s.scalar(select(TallyDelivery).where(
                TallyDelivery.record_id == uid, TallyDelivery.recipient == who,
                TallyDelivery.channel == "inbox").limit(1))
            require(row.kind == "report" and delivered and delivered.projection.get("fingerprint") == row.fingerprint
                    and delivered.projection.get("report") == digest(row.body["report"]),
                    "record_unavailable", "原件不存在或无权访问。", status=404)
        row = await original(s, key)
        rel = await authorize(s, p, row.release_id, historical=True)
        require(row.body["manifest"] == rel.row.fingerprint, "release_mismatch", "原件指向的发布清单不匹配。")
        require(row.expires_at > utcnow(), "expired", "原件留存已到期，仅保留审计状态。", status=410)
        if row.run_id and row.run_id != active_run:
            if row.run_id not in seals:
                run = await s.get(Run, row.run_id, populate_existing=True)
                require(run and run.status == "succeeded" and await can_read_run(p, run),
                        "run_not_final", "本次运行尚未成功封存，或当前主体无权读取。", status=403)
                from app.engine.evidence_reader import read_sealed

                seals[row.run_id] = await read_sealed(row.run_id)
            sealed = seals[row.run_id]
            require(sealed.trusted and any(
                name == "tally.committed" and data.get("action") == row.action_id
                and data.get("records", {}).get(row.id) == row.fingerprint
                for _, name, _, data in sealed.events),
                "run_reference_missing", "终态运行清单无法确认本次语义原件。", status=409)
        if row.kind == "version" and row.body.get("bitemporal"):
            await authorize(s, p, row.body["request"]["original_release_id"], historical=True)
        if "committed_result_digest" in row.body:
            for rid in {k for value in row.body["results"].values()
                        for k in value.get("dag", {}).get("resolved_releases", {})}:
                await authorize(s, p, rid, historical=True)
        await current_sources(s, p, row.body.get("vector", {}))
        if row.body.get("edition") == INVESTIGATION_EDITION_V4:
            from .investigation_v4 import check_disclosure
            await check_disclosure(s, p, rel, row)
        if row.body.get("workflow"):
            receipt = row.body["workflow"]
            await native.verify_original(s, receipt, p)
            path = next(item for item in rel.d.binding.implementations if item.key == row.body["path"])
            await native.publication(s, path, p, formal=row.purpose != "explore")
        if key == uid and row.kind == "report":
            require("report" in rel.d.binding.uses, "use_denied", "未获批准使用报告。", status=403)
        result[key] = row
        for parent in row.parents:
            await visit(parent)
    await visit(uid)
    return result


PAUSE_EVENTS = ("claim_paused", "claim_invalidated")


async def paused_ids(s, ids):
    """The event and dependency ledgers each suffice to hold a record."""
    if not ids:
        return set()
    blocked = set(await s.scalars(select(TallyEvent.subject_id).where(
        TallyEvent.kind.in_(PAUSE_EVENTS), TallyEvent.subject_id.in_(ids))))
    blocked.update(await s.scalars(select(TallyDependencyEdge.downstream_id).where(
        TallyDependencyEdge.upstream_kind == "claim",
        TallyDependencyEdge.relation == "invalidates", TallyDependencyEdge.downstream_kind == "record",
        TallyDependencyEdge.downstream_id.in_(ids))))
    return blocked


async def ensure_unpaused(s, ids):
    require(not await paused_ids(s, ids), "claim_paused", "所选声明已暂停，暂不能签发或交付。", status=409)


async def notices(s: AsyncSession, graph: dict[str, TallyRecord], *, p: Principal | None = None,
                  excluded: list[Json] | None = None) -> list[Json]:
    from . import correction

    updates = await s.scalars(select(TallyEvent).where(TallyEvent.subject_id.in_(graph.keys()),
                                                       TallyEvent.kind.in_(("withdrawn", "corrected", "reviewed", *PAUSE_EVENTS)))
                              .order_by(TallyEvent.created_at))
    active = []
    budget = correction._Budget()
    for e in updates:
        if not applies(e, graph):
            continue
        if await correction.disproved(s, p or current_principal(), graph, e, budget):
            if excluded is not None:
                excluded.append({"id": e.id, "reason": "历史更正的筛选逻辑与原件不等价，已排除其影响，原事件保留。"})
            continue
        active.append({"id": e.id, "record_id": e.subject_id, "kind": e.kind, "reason": e.reason,
                       "details": e.details, "actor": e.actor, "at": e.created_at.isoformat()})
    return active


def _depends_on(graph: dict[str, TallyRecord], root: str, subject: str) -> bool:
    """Follow the actual parents, including prior observations of supplements."""
    pending, seen = [root], set()
    while pending:
        uid = pending.pop()
        if uid == subject:
            return True
        if uid not in seen:
            pending.extend(graph[uid].parents)
            seen.add(uid)
    return False


def applies(update: TallyEvent, graph: dict[str, TallyRecord]) -> bool:
    direct = next(iter(graph.values()))
    subject = update.subject_id
    if update.kind in PAUSE_EVENTS:
        # Scope is explicit. In particular a preserved investigation can cite
        # an older paused one without inheriting its defect.
        return subject == direct.id or (direct.kind == "report" and subject in direct.parents)
    if subject == direct.id or direct.kind not in {"report", "investigation"}:
        return True
    # Check each report panel separately. An investigation cites a subject
    # from the target, never the reference or the decomposition of its anchor.
    panels = direct.parents if direct.kind == "report" else [direct.id]
    for uid in panels:
        panel = graph[uid]
        if panel.kind != "investigation" or subject == uid or panel.body.get("edition") == INVESTIGATION_EDITION_V4:
            if _depends_on(graph, uid, subject):
                return True
            continue
        context = panel.body["investigation"]["context"]
        point = context.get("anchor_point")
        if point and _depends_on(graph, point, subject):
            return True
        if subject in panel.parents:
            operations = update.details.get("operations")
            if not operations or "C01" in operations:
                return True
            if "C02" in operations and context["role"] in graph[subject].body["analysis"]["options"]["groups"]:
                return True
    return False


def claim_sides(row: TallyRecord, claim: Json) -> set[str]:
    """Observation roles cited directly or via the sealed comparison."""
    basis = set(claim["basis"])
    comparison = row.body["analysis"].get("comparison")
    if comparison and comparison["id"] in basis:
        basis.update((comparison["target"], comparison["reference"]))
    return {side for side, uid in row.body["endpoints"].items() if uid in basis}


def validity(row: TallyRecord, changes: list[Json], graph: dict[str, TallyRecord]) -> Json:
    """Current use is a projection. Never mutate the checks that were sealed."""
    updates = [e for e in changes if e["kind"] != "reviewed"]
    if row.kind != "analysis" and not (row.kind == "analysis_v2" and any(n["kind"] in PAUSE_EVENTS for n in updates)):
        return {"state": "changed" if updates else "original", "invalidated": [], "remaining": []}
    claims = row.body["analysis"]["claims"]
    kinds = {c["kind"] for c in claims}
    affected, events = set(), {}
    # Reuse may leave a verified target-only partition alongside a valid
    # two-sided comparison. Only revoke claims citing the affected side.
    for change in updates:
        subject = change["record_id"]
        ops = change["details"].get("operations") or kinds
        if subject != row.id and row.kind == "analysis":
            sides = {side for side, uid in row.body["endpoints"].items() if _depends_on(graph, uid, subject)}
            ops = {c["kind"] for c in claims if sides & claim_sides(row, c)}
        for op in ops:
            affected.add(op)
            events.setdefault(op, []).append(change["id"])
    return {"state": "original" if not updates else "partial" if kinds - affected else "changed",
            "invalidated": sorted(affected), "remaining": sorted(kinds - affected),
            "claims": [{"id": c["id"], "operation": c["kind"], "events": events.get(c["kind"], []),
                        "valid": c["kind"] not in affected} for c in claims]}


async def ensure_usable(s: AsyncSession, graph: dict[str, TallyRecord], operations: set[str]) -> None:
    from ..tsm.capabilities import dependencies
    from .access import definition
    from app.db.models_tally import TallyRelease

    row = next(iter(graph.values()))
    state = validity(row, await notices(s, graph), graph)
    if state["state"] == "original":
        return
    d = definition(await s.get(TallyRelease, row.release_id))
    model = getattr(d, "model", d)
    require(state["state"] == "partial" and all(
        not dependencies(model, op).intersection(state["invalidated"]) for op in operations),
        "withdrawn", "所选操作的依据已更正或撤回，请选用有效原件。", status=409)


def public_endpoint(ep: Json) -> Json:
    def public_cell(cell: Json) -> Json:
        out = {k: v for k, v in cell.items() if k not in ("states", "proofs")}
        out["states"] = {k: {f: v for f, v in state.items() if f != "set"}
                         for k, state in cell.get("states", {}).items()}
        return out
    return {**ep, "parent": public_cell(ep["parent"]), "cells": [public_cell(c) for c in ep["cells"]]}


def public_plan(data: Json, *, builder: bool, definition=None) -> Json:
    if builder:
        return data
    choices = [{k: v for k, v in choice.items() if k not in ("source", "inputs")} for choice in data["choices"]]
    # Keep the sealed plan intact for verification. Raw predicates, domains,
    # role mappings and inputs are execution coordinates visible only to builders.
    if obligations := (data.get("context") or {}).get("obligations"):
        public = {k: obligations[k] for k in ("release", "period", "reference", "operations", "preferred",
                                               "groups", "roster", "trust_label") if k in obligations}
        if definition is not None:
            from .access import describe
            public["rendered_definition"], public["rendered_population"] = describe(definition)
        data = {**data, "context": {**data["context"], "obligations": public}}
    ref = data.get("reference")
    return {**data, "choices": choices, "reference": {
        k: ref[k] for k in ("id", "kind", "label", "revision", "period", "unit", "value")} if ref else None}


async def present(s: AsyncSession, p: Principal, uid: str, *, active_run: str | None = None) -> Json:
    graph = await load(s, p, uid, active_run=active_run)
    row = graph[uid]
    data = row.body
    rel = await authorize(s, p, row.release_id, historical=True)
    builder = p.at_least("builder")
    excluded = []
    changes = await notices(s, graph, p=p, excluded=excluded)
    if data.get("edition") == INVESTIGATION_EDITION_V4:
        from .investigation_v4 import present
        return present(row, changes)
    if row.kind == "analysis_v2":
        from ..v2_contracts import DefinitionGraph
        from .access import check_release_labels, public_observation
        analysis = data["analysis"]
        units = [c["payload"].get("unit") for c in (*data["claims"], *analysis["claims"])]
        units.append((analysis.get("comparison") or {}).get("unit"))
        units.extend(view.get("unit") for view in analysis["views"].values())
        for key in ("watermark_closure", "reference_watermark_closure"):
            units.extend(pin["unit"] for pin in (data.get(key) or {}).get("dependencies", ()))
        # Keep unmasked partitions, source metadata and statement receipts in
        # the sealed record. Only the post-attribution projection is public.
        public = {key: data[key] for key in (
            "id", "kind", "plan_id", "trust_label", "assurance", "engine", "aggregate_rows",
            "parent_total", "parent_operands", "analysis", "claims", "displayed_rows", "hidden_net")}
        if "committed_result_digest" in data:
            public.update({key: data[key] for key in ("dag", "watermark_closure", "reference_watermark_closure",
                          "reused_child_aliases", "analysis_plan", "axis_discovery", "search", "committed_result_digest")
                           if key in data})
            # Search ranks and certifies whole cells first. Never expose the full
            # joint table through either public copy of a masked search.
            if public.get("search") and (mask := data["request"].get("display")):
                def masked(view):
                    shown = {k: v for k, v in view.items() if k != "certified_cells"}
                    if not mask.get("include_hidden_summary", True):
                        shown["coverage"] = None
                    return shown

                public["search"] = masked(public["search"])
                views = analysis["views"]
                public["analysis"] = {**analysis, "views": {**views, "C08": masked(views["C08"])}}
        if data.get("origin"):
            public["origin"] = data["origin"]
        if isinstance(rel.d, DefinitionGraph):
            public["release"] = await presented_descriptor(s, p, rel, labels=units)
        else:
            await check_release_labels(s, rel.d, DefinitionGraph.model_validate(rel.row.manifest["definition"]),
                                       labels=units)
        if any(n["kind"] in PAUSE_EVENTS for n in changes):
            public["validity"] = validity(row, changes, graph)
        return dict(**public_observation(public), record_id=uid, release_id=row.release_id, action_id=row.action_id,
                    fingerprint=row.fingerprint, notices=changes)
    if row.kind == "version" and data.get("bitemporal"):
        release = await presented_descriptor(s, p, rel, labels=[data["version_analysis"].get("unit")])
        return dict(id=uid, kind=row.kind, request=data["request"], version_analysis=data["version_analysis"],
                    parents=row.parents, origin=data.get("origin"),
                    action_id=row.action_id, release=release, notices=changes, fingerprint=row.fingerprint,
                    replay={"available": True, "edition": data["method_manifest"]["edition"]})
    out = {"id": uid, "kind": row.kind, "created_at": row.created_at.isoformat(), "actor": row.actor,
           "expires_at": row.expires_at.isoformat(), "parents": row.parents, "purpose": row.purpose,
           "fingerprint": row.fingerprint, "release": descriptor(rel, p), "action_id": row.action_id,
           "owned": row.actor_id == identity(p), "notices": changes, "run_id": row.run_id}
    if rel.row.manifest.get("trust_label"):
        out["trust_label"] = rel.row.manifest["trust_label"]
    if excluded and out["owned"]:
        out["excluded_corrections"] = excluded
    method = data.get("method_manifest") or {}
    out["replay"] = {"available": editions.available(data), "fingerprint": method.get("fingerprint"),
                     "edition": method.get("edition")}
    out["validity"] = validity(row, changes, graph)
    if builder and out["owned"]:
        out["replay"]["manifest"] = method
    for key in ("request", "analysis", "investigation", "version_analysis", "report", "origin", "tier"):
        if key in data:
            out[key] = data[key]
    if hasattr(rel.d, "program") and rel.head.release_id != rel.row.id:
        out["superseded"] = {"current": rel.head.release_id, "reason": "业务定义已有新版本，原件仅代表当时的计算依据。"}
    if "plan" in data:
        out["plan"] = public_plan(data["plan"], builder=builder, definition=rel.d)
    if row.kind == "report":
        # A fixed report never grants access to drill-down receipts, free-text
        # questions, personal annotations, raw events or underlying records.
        out["notices"] = [n for n in changes if n["kind"] != "reviewed"]
        if not out["owned"]:
            out["notices"] = [{**n, "details": {"operations": n["details"].get("operations", [])}}
                              for n in out["notices"]]
        if out["notices"]:
            out["tier"] = "withheld"
        return {**out, "observations": {}}
    obs = {}
    for key, item in graph.items():
        if item.kind != "observation":
            continue
        if row.kind == "analysis" and key not in data["endpoints"].values() or row.kind == "observation" and key != uid:
            continue
        obj = item.body
        point = public_endpoint(obj["endpoint"])
        if row.kind == "analysis" and not data["analysis"]["options"]["groups"]:
            point.update(groups=[], cells=[], partition={})
            point.pop("partition_issue", None)
        if builder:
            point["sources"] = obj["vector"]
            point["receipts"] = obj["receipts"]
        else:
            point["receipts"] = [{k: r[k] for k in ("query_id", "attempt", "elapsed_ms", "row_count",
                                                      "truncated", "snapshot", "ended") if k in r}
                                 for r in obj["receipts"]]
        point["fingerprint"] = item.fingerprint
        obs[key] = point
    out["observations"] = obs
    if changes and any(e["kind"] != "reviewed" for e in changes):
        out["tier"] = "withheld"
    return out
