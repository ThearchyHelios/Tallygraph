"""Persist only server actions. Reopen the current event and its live predicates on every use."""
from __future__ import annotations

import os

from sqlalchemy import select

from app.db.base import new_id
from app.data.rls import has_rls_policies
from app.db.models import DataSource, SourceSnapshot, TableImport
from app.db.models_tally import TallyEvent, TallyLearningAction as Action, TallyLearningEvent
from ..v2_contracts.host_storage import ScopedAuthorityDigest
from ..tsm.knowledge import Proposal, semantic_projection

from ..contracts import Refusal, digest, require
from . import learn_registration as registry, learning_turn
from .access import event, grant_generation, identity, manager, resolve_person, validate_actor


def facts(state):
    # Cached display and transport traces do not confer business authority.
    return {k: v for k, v in state.items()
            if k not in ("learning_events", "progress", "review_basis", "audit", "retrievals", "probes")}


def event_store():
    # A split installation must fail before spending any learning budget.
    try:
        from . import learning_events
    except ImportError:
        raise Refusal("learning_events_unavailable", "当前安装缺少学习事件服务。", status=503) from None
    return learning_events


def projection(task):
    journal = getattr(task, "journal", None)
    last = journal.current if journal else None
    require(last and last["task_id"] == task.id and last["revision"] == task.revision
            and last["head"] == task.state.get("review_basis") and last["actor_id"] == task.actor_id
            and last["head"] == task.learning_head and digest(facts(task.state)) == task.authenticated_payload,
            "invalid_history", "当前修订与原事件不一致。", status=409)
    return last


def issue_of(event):
    current = event["current"]
    if current.get("mandate"):
        return current["mandate"]["issue_id"]
    return digest([event["task_id"], "question", event["head"]]) if current.get("question") else ""


def floor():
    level = os.getenv("AGENTLAB_TALLY_ENTERPRISE_FLOOR", "L2")
    require(level in ("L2", "L3"), "invalid_floor", "工作区发布门槛无效。")
    return level


async def scoped_authority(session, p, state, control=None):
    """No row locks, workspace audit history, unbound sources or unrelated activations."""
    await validate_actor(session, p)
    if state.get("based_on") is not None:
        from .learn_library import validate_parent
        await validate_parent(session, p, state)
    if p.mode != "off" and (not p.verified or p.via != "session"):
        return None
    role = os.getenv("AGENTLAB_TALLY_REGISTRATION_ROLE", "builder")
    require(role in ("admin", "builder"), "invalid_role", "工作区登记角色无效。")
    if not p.at_least(role):
        return None
    uid = identity(p)
    # Role and membership mutations advance a durable epoch, even when reverted
    # before the next access. Reading a grant never creates a row or takes a lock.
    generation = await grant_generation(session, p)
    policy = [role, floor(), os.getenv("AGENTLAB_TALLY_GRANT_GENERATION", "0")]
    prop = state.get("proposal") or {}
    control = control or state.get("control")
    tags = []
    extended = bool(control and control.get("by_fact") or prop and Proposal.model_validate(prop).extended())
    if extended:
        bindings = (control or {}).get("fact_controls", {})
        try:
            projection = semantic_projection(prop, fact_controls=bindings)
            if control and "by_fact" in control:
                expected, _ = registry.selected(state["mandate"], {"index": control["variant"]}, control)
                if projection != semantic_projection(expected, fact_controls=bindings):
                    return None
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        from .learn_inventory import checked_refs
        if refs := checked_refs(state, prop):
            from .learning import published_metrics
            catalog = await published_metrics(session, p, state["published_metrics"], zone=state["zone"],
                                              object_id=state["object"], previous=state.get("previous"))
            policy.append({k: catalog[k] for k in refs})
        policy.extend([projection.wire(), control])
        tags = sorted(registry.bound_tags(prop, control if control and control.get("by_fact") else None))
        if control and "by_fact" not in control:
            tags.append(control["tag"])
    elif prop:
        tags.append(prop["fact"]["table"])
        batch = ((state.get("observation") or {}).get("decision") or {}).get("batch")
        if control:
            tags.append(control["tag"])
            if extra := control.get("batch_tag"):
                tags.append(extra)
        elif batch or prop.get("roster"):
            tags.append((batch or prop["roster"])["table"])
    bound, objects = {}, {}
    for tag in dict.fromkeys(tags):
        asset = state["tables"].get(tag)
        if not asset:
            return None
        source = await session.get(DataSource, asset["source_id"], populate_existing=True)
        from ..tse import reader
        if (not source or not source.enabled or not source.readonly or has_rls_policies(source)
                or reader.source_identity(source) != asset["source"] or reader.domain(source, p) != asset["domain"]):
            return None
        key = asset.get("snapshot_id")
        schema, parts, sha = source.schema_cache, [], None
        if source.origin == "upload":
            if not key or ((not state.get("previous") or state.get("refresh")) and source.current_snapshot_id != key):
                return None
            snap = await session.get(SourceSnapshot, key, populate_existing=True)
            if not snap or snap.retired_at or snap.source_id != source.id or not snap.db_sha256 or not snap.imports:
                return None
            schema, sha = snap.schema_cache, snap.db_sha256
            parts = [tuple(r) for r in await session.execute(select(
                TableImport.id, TableImport.raw_sha256, TableImport.build_id).where(
                    TableImport.id.in_(snap.imports), TableImport.source_id == source.id,
                    TableImport.status != "retired"))]
            if len(parts) != len(snap.imports) or any(not raw or not build for _, raw, build in parts):
                return None
            if not control or tag != control.get("batch_tag"):
                objects[tag] = {r[1] for r in parts}
        elif source.origin != "manual" or key:
            return None
        table = (schema or {}).get("tables", {}).get(asset["table"])
        if not table:
            return None
        bound[tag] = digest([source.id, asset["table"], key, sha, asset["domain"], table, sorted(parts)])
    if extended:
        by_fact = (control or {}).get("by_fact", {})
        for fid, fact in Proposal.model_validate(prop).facts().items():
            ctl = by_fact.get(fid)
            if ctl and objects.get(fact.table, set()) & objects.get(ctl["tag"], set()):
                return None
    elif len(objects) == 2 and set.intersection(*objects.values()):
        return None
    fields = dict(actor_id=uid, role=p.role, grant_generation=generation, bound_sources=bound)
    return ScopedAuthorityDigest(**fields, digest=digest([fields, policy]))


async def authority(session, p, state, control=None):
    grant = await scoped_authority(session, p, state, control)
    return grant.digest if grant else None


def _receipt(last):
    return dict(action_id=last["action_id"], revision=last["revision"], learning_kind=last["kind"],
                head=last["head"], payload=digest(last["current"]))


async def seal(session, p, state, task_id, revision, turn):
    learning_events = event_store()
    selection = getattr(turn.body, "selection", None) if turn else None
    kind = selection.action if selection else ("trial" if turn and turn.kind == "trial" else "propose")
    actor = identity(p)
    if kind == "propose":
        if turn is None:
            from .learn_inventory import pin
            pin(task_id, state)
        registry.propose(state, task_id, revision, actor)
    state.pop("learning_events", None)
    if kind in ("register", "restore") or (kind == "trial" and state["mandate"]["status"] == "confirmed"):
        signed = registry.confirmed(state)
        require(signed and signed["authority"] == await authority(session, p, state),
                "grant_changed", "登记授权或适用范围已经变化。", status=409)
    action_id = turn.action_id if turn else new_id()
    if turn is None and state.get("authorship") == "manual":
        state["source_log"] = [dict(kind="manual", actor=actor, action=action_id, revision=revision,
                                   start=0, end=len(state["materials"]), digest=digest(state["materials"]))]
    payload = facts(state)
    row = TallyLearningEvent(id=new_id(), study_id=task_id, revision=revision, action_id=action_id,
                             actor_id=actor, kind=kind, parent_digest=state.get("review_basis", ""),
                             payload_digest=digest(payload), delta=learning_events.compact(payload, action_id))
    last = learning_events.project_row(row, payload)
    receipt = event(p, task_id, "learning_fact", **_receipt(last))
    receipt.id = row.id
    session.add_all([row, receipt])
    state["review_basis"] = last["head"]
    state.pop("progress", None)
    return last


async def _anchor(session, task, last):
    receipt = await session.get(TallyEvent, last["event_id"], populate_existing=True)
    require(receipt and receipt.subject_id == task.id and receipt.actor_id == task.actor_id
            and receipt.kind == "learning_fact" and receipt.details == _receipt(last)
            and (receipt.verified or task.actor_id == "off"),
            "invalid_history", "学习事件没有对应的原始操作回执。", status=409)
    if last["revision"] == 1 and last["current"].get("origin") == "revision":
        require(last["kind"] == "propose", "invalid_history", "原版本衔接记录错误。")
        return
    kind = {"trial": "trial", "propose": "begin" if last["revision"] == 1 else "answer"}.get(last["kind"], "answer")
    usage = await session.scalar(select(Action.usage).where(
        Action.id == last["action_id"], Action.study_id == task.id, Action.status == "saved",
        Action.actor_id == task.actor_id, Action.revision == last["revision"], Action.kind == kind))
    resources = last["current"]["resources"]
    require(usage and usage["action"] == last["action_id"] == resources["action"]
            and usage["scope"] == resources["scope"] and usage["method"] == resources["method"],
            "invalid_history", "原始派发和已保存动作不一致。", status=409)
    if last["kind"] == "propose" and kind == "answer" and usage.get("retry_of"):
        previous = task.journal[last["revision"] - 2]
        prior = previous["payload"]
        current = last["current"]
        require(previous["head"] == usage["retry_of"] == current.get("retry_of")
                and previous["kind"] == "propose" and prior.get("proposal_failed") is True
                and not prior.get("proposal") and not prior.get("mandate")
                and prior['input'] == task.journal[-1]['payload']['input']
                and not usage.get("supplement") and not usage.get("share_values") and not usage.get("share_trial"),
                "invalid_history", "原失败派发或重试范围不一致。", status=409)
    elif last["kind"] == "propose" and kind == "answer":
        supplement = last["current"]["answers"][-1]
        require(usage.get("supplement") == digest(supplement) and supplement["actor"] == task.actor_id
                and supplement["action"] == last["action_id"] and supplement["revision"] == last["revision"]
                and supplement["kind"] == "supplement", "invalid_history", "补充答复与原派发不一致。", status=409)
    if last["kind"] in ("register", "restore", "withdraw", "defer"):
        command = last["current"]["mandate"]["command"]
        require(usage.get("registration") == command and command["kind"] == last["kind"]
                and command["action"] == last["action_id"], "invalid_registration",
                "结构化答复与原派发不符。", status=409)
    if kind == "trial":
        if current := last["current"].get("observation"):
            require(usage.get("observation") == digest(current)
                    and current["action"] == last["action_id"] and current["actor"] == task.actor_id
                    and current["revision"] == last["revision"],
                    "invalid_history", "探索依据与原派发不一致。", status=409)
        trial = last["current"]["trial"]
        expected = digest({k: trial[k] for k in ("feedback", "receipts", "vector")})
        matches = [r for r in usage["reads"] if r["kind"] == "trial" and r["status"] in ("received", "reused")
                   and r.get("adopted") and r.get("complete") and r.get("digest") == expected]
        require(len(matches) == 1, "invalid_trial", "试算缺少唯一同版读取回执。", status=409)
        await check_original(session, task, matches[0].get("source", last["action_id"]), expected, usage)
    return usage


async def _prior_usage(session, task, entry, kind):
    """Verify an earlier action without copying the previous study into its descendant."""
    receipt = await session.get(TallyEvent, entry["event_id"], populate_existing=True)
    require(receipt and receipt.subject_id == task.id and receipt.actor_id == task.actor_id
            and receipt.kind == "learning_fact" and (receipt.verified or task.actor_id == "off")
            and receipt.details == dict(action_id=entry["action_id"], revision=entry["revision"],
                                        learning_kind=entry["kind"], head=entry["head"], payload=entry["payload_digest"]),
            "invalid_history", "缺少原始修订回执。")
    return await session.scalar(select(Action.usage).where(
        Action.id == entry["action_id"], Action.study_id == task.id, Action.actor_id == task.actor_id,
        Action.status == "saved", Action.kind == kind, Action.revision == entry["revision"]))


async def _independent_receipt(session, task, state):
    from . import learn_reextract
    revision = state["mandate"]["revision"]
    entry = task.journal[revision - 1]
    usage = await _prior_usage(session, task, entry, "begin" if revision == 1 else "answer")
    proposal = dict(entry, current=dict(state, resources=entry["payload"]["resources"]))
    require(usage and entry["payload"]["extraction_digest"] == digest(state.get("independent_extraction"))
            and learn_reextract.verify(proposal, usage), "extraction_pending", "独立复查缺少同版原始派发回执。")


async def _decision(session, task, signed):
    """Recheck the actual operator dispatch. A copied JSON signature grants nothing."""
    row = await session.get(registry.TallyRegistration, signed["registration_id"], populate_existing=True)
    require(row and registry.matches(row, task, signed, allow_pending_review=True), "invalid_registration", "原登记已被替代或撤回。")
    event = task.journal[row.revision - 1]
    usage = await _prior_usage(session, task, event, "answer")
    require(event["action_id"] == row.action_id and event["kind"] == signed["kind"] and usage
            and usage.get("registration") == event["payload"]["command"] == task.state["mandate"]["command"],
            "invalid_registration", "登记操作与签认依据不一致。")
    if (task.state.get("independent_extraction") or {}).get("status") == "compared":
        await _independent_receipt(session, task, task.state)
    task.registration = row
    if row.re_review_required:
        failure = (task.state.get("trial") or {}).get("review_failure", {})
        raise Refusal(failure.get("code", "exception_coverage"), "登记后的试算未通过，请重新生成审核包。")


async def check_original(session, task, source_id, expected, dispatch):
    """A cache hit must still have its original authorized action and measured read."""
    record = (await session.execute(select(Action.usage, Action.evidence).where(
        Action.id == source_id, Action.study_id == task.id, Action.actor_id == task.actor_id,
        Action.revision <= task.revision, Action.status == "saved", Action.kind == "trial"))).one_or_none()
    require(record and all(record.usage[k] == dispatch[k] for k in ("scope", "method")),
            "missing_evidence", "试算派发已失效。", status=409)
    reads = [r for r in record.usage["reads"] if r["kind"] == "trial" and r["status"] == "received"
             and r.get("digest") == expected and r.get("adopted") and r.get("complete")]
    original = record.evidence.get(reads[0]["key"]) if len(reads) == 1 else None
    require(original is not None, "missing_evidence", "未找到试算的原始读取凭据。", status=409)
    require(original.get("source") == source_id
            and original.get("digest") == digest(original.get("value")) == expected
            and all(r.get("execution_id") == source_id for r in original["value"]["receipts"]),
            "invalid_evidence", "原始读取凭据与试算回执不一致。", status=409)


async def _pins(session, state):
    trial = state["trial"]
    for sid, pin in trial["vector"].items():
        if not pin.get("snapshot"):
            source = await session.get(DataSource, sid, populate_existing=True)
            require(source and source.origin == "manual" and not pin.get("sha"), "source_changed", "来源已变化。")
            continue
        snap = await session.get(SourceSnapshot, pin.get("snapshot"), populate_existing=True)
        require(snap and not snap.retired_at and snap.source_id == sid and snap.db_sha256 == pin["sha"],
                "snapshot_expired", "试算快照或内容已失效。", status=409)


async def authenticate(session, task, p=None):
    """A failure leaves a readable history but no live command/approval capability."""
    task.learning_head = task.registration_grant = task.live_signature = None
    task.observation_verified = False
    task.learning_gap = "registration_missing"
    task.journal = task.registration = None
    if not task.state.get("review_basis") or "learning_events" in task.state:
        task.learning_gap = "prior_method" if learning_turn.prior_method(task.state) else "invalid_history"
        return
    try:
        learning_events = event_store()
        payload = facts(task.state)
        task.journal = await learning_events.load(session, task, payload)
        task.authenticated_payload = digest(payload)
        last = task.journal.current
        require(task.state.get("review_basis") == last["head"], "invalid_history", "修订摘要已变化。")
        await _anchor(session, task, last)
        if learning_turn.prior_method(last["current"]):
            task.learning_gap = "prior_method"
            return
        owner = p if p is not None else await resolve_person(session, uid=task.actor_id)
        require(identity(owner) == task.actor_id, "identity_changed", "任务所有人不一致。")
        task.learning_head = last["head"]
        grant = await authority(session, owner, last["current"])
        task.registration_grant = grant
        if not grant:
            task.learning_gap = "registration_authority"
            return
        if obs := last["current"].get("observation"):
            from . import trials
            trial = last["current"]["trial"]
            require(last["kind"] == "trial" and obs["authority"] == grant
                    and not last["current"]["proposal"].get("roster")
                    and trial["binding"] == trials._binding(task, trial)
                    and trial["method"] == trials.active("observation", True)["fingerprint"]
                    and last["current"]["resources"]["method"] == learning_turn.implementation(),
                    "observation_scope", "探索依据已失效。")
            await _pins(session, last["current"])
            task.observation_verified = True
            return
        signed = registry.confirmed(last["current"])
        if not signed:
            return
        require(signed["authority"] == grant, "grant_changed", "授权变更后需重新签认。")
        await _decision(session, task, signed)
        require(last["kind"] == "trial" and signed["revision"] < task.revision
                and task.registration.status == "active" and task.registration.sealed_trial_id == last["action_id"],
                "trial_missing", "登记或恢复后需要同版试算。")
        await registry.verify_obligations(session, task, signed)
        await _pins(session, last["current"])
        task.live_signature = signed["registration_id"]
        task.learning_gap = ""
    except Refusal as exc:
        task.learning_gap = exc.code
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        task.learning_gap = "invalid_history"
