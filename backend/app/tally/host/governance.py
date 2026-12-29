"""Model review and binding approval are independent events. Only publication activates a release."""
from __future__ import annotations

from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.cluster.mutex import lock
from app.data.table_versions import pin_lock
from app.data import rls
from app.db.models import DataSource
from app.db.base import new_id
from app.db.models import SemanticMetric
from app.db.models_tally import TallyDraft, TallyEvent, TallyHead, TallyRecord, TallyRelease, TallyStudy, TallyWatch

from ..contracts import Json, digest, require
from ..tse.reader import describe_sources, describe_tables
from ..tsm.binding import Definition, Tables
from ..tsm.importer import signature
from ..tsm import graph
from ..tsm.metrics import references, resolve_dag
from ..v2_contracts import DefinitionGraph, ReleaseWrapperV2
from ..v2_contracts.phase3_planning import _MAX_METRIC_RELEASES
from . import access
from . import learn_eligibility, learn_registration, learn_signing, native
from .access import (
    Release, graph_metadata, business_graph, catalog_identifiers, check_public_graph, decode, definition, encode, event,
    identity, manager, publication_label, require_publishable, signer, validate_actor,
)
from . import learn_completeness


def _learned(d):
    return isinstance(d, (graph.Scoped, DefinitionGraph))


def _study_id(d):
    return d.provenance["study"] if isinstance(d, DefinitionGraph) else d.program.study


def _evidence(d):
    return d.provenance["evidence"] if isinstance(d, DefinitionGraph) else d.program.evidence


def family(d: Definition | DefinitionGraph) -> str:
    if isinstance(d, DefinitionGraph):
        return digest([d.space_id, d.object_id, d.binding.key])
    return digest([d.binding.space_id, d.model.object_id, d.binding.key])


def pin_metadata(meta: Json) -> Json:
    """Connection and field contracts, independent of the caller's mutable RLS membership."""
    return {"publication_id": meta.get("publication_id"), "manifest": meta.get("manifest"),
            "sources": {k: {"source": v["source"], "schemas": v.get("schemas", {})}
                        for k, v in meta["vector"].items()}}


async def check_native(s: AsyncSession, path: Tables, *, publishing: bool) -> None:
    if origin := path.native_metric:
        metric = await s.get(SemanticMetric, origin.id, populate_existing=True)
        require(metric and metric.status == "enabled", "metric_disabled", "原生指标已停用或不存在。")
        if publishing:
            require(signature(metric) == origin.definition_hash and origin.revision == metric.version,
                    "metric_changed", "原生指标已修订，请重新提取并复核。", status=409)


def release_wrapper(rel: Release) -> ReleaseWrapperV2:
    from ..tsm.ir import compile_authoring
    row = rel.row
    raw = row.manifest["definition"]
    require(row.manifest.get("format") == raw.get("format") == "tallygraph/2"
            and raw.get("lifecycle") == "published" and raw.get("object_id") == row.object_id
            and raw.get("space_id") == row.space_id,
            "assurance_required", "需要已核准发布的统一业务定义。")
    return ReleaseWrapperV2(release_id=row.id, space_id=row.space_id, version=row.version,
                            definition=compile_authoring(raw), fingerprint=row.fingerprint)


def candidate_wrapper(d):
    # The root has no release manifest until the publication transaction.
    return ReleaseWrapperV2(release_id=d.object_id, space_id=d.space_id, version=1, definition=d,
                            fingerprint=digest(d.wire()))


async def resolve_metrics(s, p, parent, *, manifest=None, purpose="explore", historical=False, labels=()):
    """Load only the pinned closure. An old pin still requires today's audience and live registration."""
    pending = set(references(parent.definition).values())
    children, wrappers = {}, {}
    manifests = {parent.release_id: manifest} if manifest is not None else {}
    while pending:
        rid = pending.pop()
        require(len(children) < _MAX_METRIC_RELEASES, "metric_budget", "依赖发布数超过上限。")
        require(rid != parent.release_id, "metric_cycle", "跨指标发布存在循环引用。")
        # Historical authorization checks both the pinned and current reader grants.
        await s.get(TallyRelease, rid, populate_existing=True)
        rel = await access.authorize(s, p, rid, purpose=purpose, historical=True)
        wrapper = release_wrapper(rel)
        if not historical:
            require(not rel.head.paused, "paused", "依赖指标已暂停。", status=409)
            await require_publishable(s, rel.row)
            require(not access.restriction(wrapper.definition, "C01", rel.head.disabled),
                    "operation_disabled", "依赖指标未开放观测。", status=409)
        children[rid], wrappers[rid], manifests[rid] = rel, wrapper, rel.row.manifest
        pending.update(set(references(wrapper.definition).values()) - children.keys())
    bundle = resolve_dag(parent, wrappers, release_manifests=manifests)
    if not historical:
        await access.check_release_labels(s, parent.definition, parent.definition, children=children, labels=labels)
    return bundle, children


def source_evidence(vector):
    return {sid: digest([v["snapshot"], v["sha"], v["source"]]) for sid, v in vector.items()}


async def metric_metadata(s, p, bundle, children):
    """Verify each local path against its own approval, then unify shared sources exactly once."""
    vectors = {}
    root = bundle.parent_release
    for rid in [*bundle.topological_releases, root.release_id]:
        rel = children.get(rid)
        d = bundle.resolved_releases.get(rid, root).definition
        if rel and not isinstance(rel.d, DefinitionGraph):
            meta = await describe_sources(s, rel.d.program.links(), p)
            key = rel.d.binding.implementations[0].key
        else:
            meta = await graph_metadata(s, p, d)
            key = d.binding.key
        local = meta["vector"]
        if rel:
            require(pin_metadata(meta) == rel.row.manifest["contracts"]["paths"][key],
                    "binding_drift", "依赖发布的来源或字段已变化。", status=409)
        combined = dict(local)
        for child in sorted(set(references(d).values())):
            for sid, item in vectors[child].items():
                current = combined.setdefault(sid, item)
                require(all(current[k] == item[k] for k in ("source", "snapshot", "sha", "domain", "kind")),
                        "version_conflict", "同一来源不能混用不同快照或授权。")
        if rel:
            require(source_evidence(combined) == d.provenance["evidence"]["pins"],
                    "binding_drift", "依赖来源批次与签认的依据不符。", status=409)
        vectors[rid] = combined
    return meta, combined


async def validate_bindings(s: AsyncSession, d: Definition, p: Principal, *, publishing: bool = True) -> Json:
    if isinstance(d, DefinitionGraph):
        if references(d):
            bundle, children = await resolve_metrics(s, p, candidate_wrapper(d))
            meta, vector = await metric_metadata(s, p, bundle, children)
        else:
            meta = await graph_metadata(s, p, d)
            vector = meta["vector"]
        require(_evidence(d)["pins"] == source_evidence(vector),
                "trial_changed", "来源与试算批次不一致。")
        return {"paths": {d.binding.key: pin_metadata(meta)}, "evidence": {}}
    paths = {}
    for path in d.binding.implementations:
        if isinstance(path, Tables):
            await check_native(s, path, publishing=publishing)
            if _learned(d):
                from ..editions import active
                control = d.program.evidence.get("control")
                require(d.program.domains and (d.program.control or control) and
                        (not publishing or d.program.evidence.get("method") == active("observation", True)["fingerprint"]), "untyped_release", "旧草稿须按已核对的字段类型重新试算。")
                meta = await describe_sources(s, d.program.links(), p)
                for sid, material in meta["vector"].items():
                    require((material["snapshot"] or control) and not rls.has_rls_policies(await s.get(DataSource, sid)),
                            "control_visibility", "当前版本需使用范围完整、已获准且版本固定的输入。")
                    require(d.program.evidence["pins"].get(sid) == digest([
                        material["snapshot"], material["sha"], material["source"]]),
                        "trial_changed", "来源与试算批次不一致。")
            else:
                meta = await describe_tables(s, path, p)
        else:
            meta = await native.publication(s, path, p, formal=any(u != "explore" for u in d.binding.uses))
        paths[path.key] = pin_metadata(meta)
    evidence = {}
    for key, links in d.binding.evidence.items():
        meta = await describe_sources(s, {str(i): link for i, link in enumerate(links)}, p)
        evidence[key] = pin_metadata(meta)
    return {"paths": paths, "evidence": evidence}


def _study(data):
    return (data.get("provenance") or data.get("program") or {}).get("study")


def _changes(old: Json, new: Json, prefix: str = "") -> list[str]:
    paths = []
    for key in sorted(old.keys() | new.keys()):
        if key not in old or key not in new or old[key] != new[key]:
            path = prefix + key
            if isinstance(old.get(key), dict) and isinstance(new.get(key), dict):
                paths.extend(_changes(old[key], new[key], path + "."))
            else:
                paths.append(path)
    return paths


async def impact(s: AsyncSession, d: Definition, p: Principal) -> Json:
    manager(p)
    key = family(d)
    head = await s.get(TallyHead, key, populate_existing=True)
    old = (await s.get(TallyRelease, head.release_id)) if head else None
    require(not old or _learned(d) == bool(_study(old.manifest["definition"])),
            "format_change", "学习发布只能从原知识与绑定发起修订。")
    paths = _changes(old.manifest["definition"] if old else {}, encode(d))
    count, watches = 0, []
    if old:
        count = await s.scalar(select(func.count()).select_from(TallyRecord).where(TallyRecord.release_id == old.id))
        watches = list(await s.scalars(select(TallyWatch.id).where(TallyWatch.release_id == old.id)))
    risk = "new" if not old else "binding"
    if old and any(path.startswith(("model.", "program.")) for path in paths):
        risk = "presentation" if set(paths) <= {"model.aliases", "model.digits", "model.name"} else "definition"
    if not paths:
        risk = "republish"
    checked = await validate_bindings(s, d, p)
    identities = {}
    if _learned(d):
        from ..tsm.identity import projections
        before = projections(definition(old), old.manifest["contracts"]) if old else {}
        after = projections(decode(encode(d)), checked)
        identities = {k: digest(v) for k, v in after.items()}
        paths = _changes(before, after)
        if old:
            risk = next((k for k in after if before[k] != after[k]), "republish")
    return {"identities": identities, "family": key, "previous": head.release_id if head else None, "generation": head.generation if head else 0,
            "risk": risk, "changed": paths, "preserved_records": count, "pinned_watches": watches,
            "contracts": checked, "definition_hash": digest(encode(d))}


def review_feedback(feedback):
    # Avoid recursively embedding child manifests and private SQL in every descendant.
    if any("composite" in r for r in feedback.get("results", ())):
        return {"graph_trial": True, "composite_digest": digest(feedback), "period": feedback["period"]}
    return feedback


async def _current_learning(s, d, *, pending=False):
    """Tie a *pending* learned draft to the study actually submitted, never to a newer answer.

    A published definition is immutable. Historical read/replay paths do not
    depend on the continued availability of the original private workspace.
    """
    if not _learned(d):
        return
    native_graph = isinstance(d, DefinitionGraph)
    revision = d.provenance["revision"] if native_graph else d.program.revision
    task = await s.scalar(select(TallyStudy).where(TallyStudy.id == _study_id(d))
                          .execution_options(populate_existing=True).with_for_update())
    require(task and task.revision == revision, "stale_learning",
            "学习依据已有更新，请按当前业务决定重新核对候选和试算。", status=409)
    state = task.state
    check_public_graph(d if native_graph else business_graph(d), identifiers=await catalog_identifiers(s, state["tables"].values()))
    trial = state.get("trial") or {}
    evidence = _evidence(d)
    require(trial and trial.get("rule") == digest(state.get("proposal"))
            and digest(state["materials"]) == evidence.get("material")
            and trial.get("method") == evidence.get("method")
            and digest(trial.get("receipts")) == evidence.get("receipts")
            and review_feedback(trial.get("feedback") or {}) == evidence.get("feedback"),
            "stale_learning", "试算、业务决定或审核条件已失效。", status=409)
    await learn_signing.authenticate(s, task)
    require(not await learn_eligibility.in_flight(s, task.id),
            "busy_study", "学习操作尚未结束或结果不明，请先核对操作记录。", status=409)
    require(learn_eligibility.current(task) and evidence.get("review_basis") == state["review_basis"]
            and evidence.get("registration") == learn_registration.review_receipt(state)
            and evidence.get("control") == state["control"]
            and evidence.get("glossary") == state["mandate"]["signed"]["glossary"]
            and evidence.get("trust_label") == learn_completeness.label(state["control"]["level"])
            and evidence.get("choice") == 0 and evidence.get("location") == state["locations"][0]
            and evidence.get("previous") == state.get("previous")
            and evidence.get("pins") == {k: digest([v["snapshot"], v["sha"], v["source"]])
                                         for k, v in trial["vector"].items()},
            "stale_learning", "当前审批副本与已核对的学习记录不符。", status=409)
    # A matching receipt alone cannot validate a substituted executable rule.
    inherited = {}
    owner = evidence["actor"]
    if state.get("previous"):
        from ..tsm.identity import inherit
        previous = await s.get(TallyRelease, state["previous"])
        require(previous and digest(previous.manifest) == previous.fingerprint,
                "stale_learning", "无法核对原发布依据。", status=409)
        if state.get("source_log") and state["source_log"][0].get("kind") == "release":
            require(state["source_log"][0].get("fingerprint") == previous.fingerprint,
                    "stale_learning", "原发布与批次更新依据不符。", status=409)
        old = decode(previous.manifest["definition"])
        owner = old.owner if isinstance(old, DefinitionGraph) else old.model.owner
        if not native_graph:
            inherited = inherit(old.program, trial["feedback"]["results"][0]["types"], evidence.get("continuity"))
    if native_graph:
        compiled = learn_completeness.graph_for(state, owner=owner, review=evidence, readers=d.binding.readers,
                                                overrides=state["control"]["overrides"])
    else:
        compiled = graph.compile_rule(task, 0, owner, review=evidence, readers=d.binding.readers, inherited=inherited)
    if not native_graph and state.get("zone"):
        from ..tsm.binding import Calendar
        compiled.binding.calendar = Calendar(zone=state["zone"])
    require(encode(compiled) == encode(d), "stale_learning", "审批内容与原候选的实际执行条件不符。", status=409)


def submission(p, target, body):
    """An explicit operation belongs to one principal. Equal definitions need not be the same intent."""
    if not body.request_id:
        return None
    return (digest(["draft_submit", identity(p), body.request_id])[:32],
            digest([target, body.model_dump(mode="json", exclude={"request_id"})]))


async def prior_submission(s, p, operation):
    if not operation:
        return None
    manager(p)
    key, intent = operation
    receipt = await s.get(TallyEvent, key, populate_existing=True)
    if receipt is None:
        return None
    require(receipt.kind == "draft_submit" and receipt.actor_id == identity(p)
            and receipt.details.get("intent") == intent,
            "request_conflict", "同一送审操作不能更改任务、修订或送审内容。", status=409)
    draft = await s.get(TallyDraft, receipt.details["draft"], populate_existing=True)
    require(draft and draft.actor_id == receipt.actor_id and draft.fingerprint == receipt.details["fingerprint"],
            "draft_changed", "送审操作无法对应原草案。", status=409)
    # This is an authorized historical read, never a renewed eligibility grant.
    await approval_copy(s, p, draft)
    return draft


async def submit(s: AsyncSession, d: Definition, p: Principal, *, expected: str | None,
                 operation=None) -> TallyDraft:
    uid = _study_id(d) if _learned(d) else None
    async with learn_eligibility.reservation(uid):
        if existing := await prior_submission(s, p, operation):
            return existing
        try:
            return await _submit(s, d, p, expected, operation)
        except IntegrityError:
            # A concurrent winner owns both rows. Roll back the losing draft before reading its receipt.
            await s.rollback()
            if existing := await prior_submission(s, p, operation):
                return existing
            raise


async def _submit(s, d, p, expected, operation):
    if _learned(d):
        require(_evidence(d).get("actor") == (p.username or "工作区")
                and await s.scalar(select(TallyStudy.actor_id).where(TallyStudy.id == _study_id(d))) == identity(p),
                "identity_changed", "只能由当前学习任务的登记人送审。", status=403)
    await _current_learning(s, d, pending=True)
    report = await impact(s, d, p)
    require(report["previous"] == expected, "stale_head", "当前生效版本已改变，请重新预览影响。", status=409)
    old = (await s.get(TallyRelease, expected)).manifest if expected else {}
    data = encode(d)
    same_model = old.get("definition", {}).get("model") == data.get("model")
    same_binding = (old.get("definition", {}).get("binding") == data["binding"]
                    and old.get("contracts") == report["contracts"])
    if _learned(d):
        previous = old.get("identities", {})
        same_model = previous.get("definition") == report["identities"]["definition"]
        same_binding = previous.get("binding") == report["identities"]["binding"]
    row = TallyDraft(**signer(p), family=family(d), previous_id=expected, definition=data, impact=report,
                     fingerprint=digest(data),
                     model_revision=old["model_revision"] if same_model else new_id(),
                     binding_revision=old["binding_revision"] if same_binding else new_id())
    if operation:
        key, intent = operation
        row.id = new_id()
        receipt = event(p, "operation-" + key, "draft_submit", intent=intent,
                        draft=row.id, fingerprint=row.fingerprint)
        receipt.id = key
        s.add(receipt)
    s.add(row)
    await s.commit()
    return row


async def approval_copy(s, p, row):
    """A draft contains examples and pinned mappings not present in the list of drafts.

    Use existing approval roles and source contracts. Looking up the draft is not
    permission to read the private study, a withdrawn source or a newer snapshot.
    """
    manager(p)
    await validate_actor(s, p)
    require(row.fingerprint == digest(row.definition), "draft_changed", "审批副本与送审原件不符。", status=409)
    if _study(row.definition):
        d = decode(row.definition)
        current = await validate_bindings(s, d, p, publishing=False)
        require(current == row.impact.get("contracts"), "binding_changed", "无法核实审批副本的来源范围。", status=403)


async def reviews(s: AsyncSession, draft_id: str) -> Json:
    events = await s.scalars(select(TallyEvent).where(TallyEvent.subject_id == draft_id)
                             .order_by(TallyEvent.created_at, TallyEvent.id))
    return {e.kind: {"id": e.id, "actor": e.actor, "verified": e.verified, "reason": e.reason,
                     "details": e.details, "at": e.created_at.isoformat()} for e in events}


async def review(s: AsyncSession, p: Principal, draft_id: str, *, step: Literal["model", "binding", "reject"],
                 reason: str, fingerprint: str) -> Json:
    manager(p, admin=step == "binding")
    async with lock("tally-review:" + draft_id):
        row = await s.get(TallyDraft, draft_id, populate_existing=True, with_for_update=True)
        require(row and row.fingerprint == fingerprint == digest(row.definition), "draft_changed",
                "草案不存在或审核内容不一致。", status=409)
        uid = _study(row.definition) if step != "reject" else None
        async with learn_eligibility.reservation(uid):
            return await _review(s, p, row, step, reason, fingerprint)


async def _review(s, p, row, step, reason, fingerprint):
    history = await reviews(s, row.id)
    require(not {"published", "reject", step} & history.keys(), "review_closed", "该审核步骤已经完成。", status=409)
    if step != "reject":
        await _current_learning(s, decode(row.definition), pending=True)
    if step == "model" and _study(row.definition):
        await approval_copy(s, p, row)
    if step == "binding":
        await validate_actor(s, p)
        current = await validate_bindings(s, decode(row.definition), p)
        require(current == row.impact["contracts"], "binding_changed", "来源环境已改变，请重新审阅。", status=409)
    s.add(event(p, row.id, step, reason, definition=fingerprint, contracts=digest(row.impact["contracts"])))
    await s.commit()
    return await reviews(s, row.id)


async def publish(s: AsyncSession, p: Principal, draft_id: str) -> Release:
    manager(p, admin=True)
    draft = await s.get(TallyDraft, draft_id)
    require(draft, "draft_missing", "未找到此草案。", status=404)
    uid = _study(draft.definition)
    async with (lock("tally-release:" + draft.family), lock("tally-review:" + draft_id),
                learn_eligibility.reservation(uid), pin_lock()):
        draft = await s.get(TallyDraft, draft_id, populate_existing=True, with_for_update=True)
        history = await reviews(s, draft_id)
        require({"model", "binding"} <= history.keys() and not {"reject", "published"} & history.keys(),
                "unapproved", "请先分别确认业务定义与本地绑定。", status=409)
        trust_label = publication_label(draft.definition)
        d = decode(draft.definition)
        await _current_learning(s, d, pending=True)
        head = await s.get(TallyHead, draft.family, populate_existing=True)
        require((head.release_id if head else None) == draft.previous_id
                and (head.generation if head else 0) == draft.impact["generation"],
                "stale_approval", "审批期间生效版本发生变化，请重新审阅。", status=409)
        await validate_actor(s, p)
        checked = await validate_bindings(s, d, p)
        require(checked == draft.impact["contracts"] and digest(draft.definition) == draft.fingerprint
                and all(h["details"] == {"definition": draft.fingerprint, "contracts": digest(checked)}
                        for h in history.values()), "approval_drift", "审批后来源或内容发生变化。", status=409)
        version = (await s.scalar(select(func.max(TallyRelease.version)).where(
            TallyRelease.family == draft.family)) or 0) + 1
        uid = new_id()
        manifest = {"format": "tallygraph/2", "trust_label": trust_label, "release_id": uid,
                    "family": draft.family, "version": version,
                    "model_revision": draft.model_revision, "binding_revision": draft.binding_revision,
                    "definition": draft.definition, "contracts": checked, "approvals": history,
                    "previous": draft.previous_id, "published_by": signer(p)}
        if _learned(d):
            from ..tsm.identity import projections
            ids = {k: digest(v) for k, v in projections(d, checked).items()}
            require(ids == draft.impact.get("identities"), "identity_drift", "语义或映射已变更，请重新预览。")
            manifest.update(identities=ids, evidence_revision=digest([ids["evidence"], history]))
            registration = _evidence(d)["registration"]["id"]
            learn_registration.edge(s, "registration", registration, "release", uid)
            for obligation in (await learn_registration._obligations(s, registration)).values():
                learn_registration.edge(s, "obligation", obligation.id, "release", uid, "attests")
        if draft.previous_id:
            learn_registration.edge(s, "release", draft.previous_id, "release", uid)
        sources = set()
        native_graph = isinstance(d, DefinitionGraph)
        if native_graph:
            from .access import graph_pins
            if references(d):
                # One derives_from edge per release pair. Keep repeated formula occurrences in the manifest.
                manifest["metric_refs"] = references(d)
                parent = ReleaseWrapperV2(release_id=uid, space_id=d.space_id, version=version,
                                          definition=d, fingerprint=digest(manifest))
                await resolve_metrics(s, p, parent, manifest=manifest)
                for child in sorted(set(references(d).values())):
                    learn_registration.edge(s, "release", child, "release", uid)
            for sid, snapshot in graph_pins(d).items():
                sources.add(("source", sid))
                if snapshot:
                    sources.add(("snapshot", snapshot))
        for path in ([] if native_graph else d.binding.implementations):
            if isinstance(path, Tables):
                links = d.program.links() if _learned(d) else path.facts
                sources.update((key, ref) for link in links.values()
                               for key, ref in [("source", link.source_id), ("snapshot", link.snapshot_id)] if ref)
        for kind, key in sources:
            learn_registration.edge(s, kind, key, "release", uid, "reads")
        release = TallyRelease(**signer(p), id=uid, family=draft.family, space_id=d.space_id if native_graph else d.binding.space_id,
                               object_id=d.object_id if native_graph else d.model.object_id, binding_key=d.binding.key, version=version,
                               manifest=manifest, fingerprint=digest(manifest), draft_id=draft_id)
        if head:
            head.release_id = uid
            head.generation += 1
        else:
            head = TallyHead(family=draft.family, release_id=uid)
            s.add(head)
        s.add_all([release, event(p, draft_id, "published", release_id=uid),
                   event(p, uid, "activated", previous=draft.previous_id)])
        await s.commit()
        return Release(release, head, d)


async def activate(s: AsyncSession, p: Principal, release_id: str, *, generation: int, reason: str,
                   paused: bool, disabled: list[str]) -> Release:
    manager(p, admin=True)
    row = await s.get(TallyRelease, release_id)
    require(row, "release_missing", "发布不存在。", status=404)
    d = definition(row)
    async with lock("tally-release:" + row.family), pin_lock():
        head = await s.get(TallyHead, row.family, populate_existing=True)
        require(head and head.generation == generation, "stale_head", "启用配置已变化，请刷新。", status=409)
        if not paused:
            await require_publishable(s, row)
            require(await validate_bindings(s, d, p, publishing=False) == row.manifest["contracts"],
                    "binding_changed", "原始来源已改变，不能直接恢复该发布。", status=409)
        s.add(event(p, row.id, "paused" if paused else "activated", reason, previous=head.release_id,
                    disabled=disabled, generation=generation + 1))
        head.release_id, head.paused, head.disabled = row.id, paused, disabled
        head.generation += 1
        await s.commit()
        return Release(row, head, d)
