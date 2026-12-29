"""Persist only server actions. Reopen the current event and its live predicates on every use."""
from __future__ import annotations

from copy import deepcopy

from sqlalchemy import select

from app.db.base import new_id
from app.data.rls import has_rls_policies
from app.db.models import DataSource, SnapshotActivation, SourceSnapshot, TableImport
from app.db.models_identity import AuditEvent, GroupMember, User
from app.db.models_tally import TallyEvent, TallyLearningAction as Action

from ..contracts import Refusal, digest, require
from . import learn_registration as registry, learning_turn
from .access import event, identity, manager, resolve_person, validate_actor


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
    learning_events = event_store()
    state = task.state
    chain = state.get("learning_events", [])
    last = learning_events.project(chain)
    require(last and last["task_id"] == task.id and last["revision"] == task.revision == len(chain)
            and last["actor_id"] == task.actor_id and digest(last["current"]) == digest(facts(state)),
            "invalid_history", "当前修订与原事件不一致。", status=409)
    return last


def issue_of(event):
    current = event["current"]
    if current.get("mandate"):
        return current["mandate"]["issue_id"]
    return digest([event["task_id"], "question", event["head"]]) if current.get("question") else ""


async def authority(session, p, state):
    """Existing admin + verified human session + exclusive workspace + pinned source scope.

    Bind the authority history too: removing a group and adding it back does not
    reinstate an old signature even if today's effective permissions match.
    """
    await validate_actor(session, p)
    if state.get("based_on") is not None:
        from .learn_library import validate_parent
        await validate_parent(session, p, state)
    if p.mode == "off" or not p.verified or p.via != "session" or not p.at_least("admin"):
        return None
    manager(p, admin=True)
    uid = identity(p)
    user = await session.scalar(select(User.id).where(User.id == uid, User.kind == "person",
                                                       User.role == p.role, User.disabled.is_(False))
                                .with_for_update())
    scope, fixed = await learning_turn.scope(session, p, state)
    if not user or not fixed:
        return None
    origins = {}
    for tag, asset in state["tables"].items():
        source = await session.get(DataSource, asset["source_id"], populate_existing=True)
        if (not source or has_rls_policies(source) or source.origin != "upload"
                or (not state.get("previous") and source.current_snapshot_id != asset["snapshot_id"])):
            return None
        snap = await session.get(SourceSnapshot, asset["snapshot_id"], populate_existing=True)
        if not snap or not snap.imports:
            return None
        parts = (await session.execute(select(TableImport.id, TableImport.raw_sha256, TableImport.build_id)
                                       .where(TableImport.id.in_(snap.imports), TableImport.source_id == source.id,
                                              TableImport.status != "retired"))).all()
        if len(parts) != len(snap.imports) or any(not raw or not build for _, raw, build in parts):
            return None
        origins[tag] = sorted((item, raw, build) for item, raw, build in parts)
    prop = state.get("proposal") or {}
    if batch := ((state.get("observation") or {}).get("decision") or {}).get("batch"):
        base = origins[prop["fact"]["table"]]
        if batch["table"] not in origins or {r[1] for r in base}.intersection(
                r[1] for r in origins[batch["table"]]):
            return None
    if prop.get("roster"):
        # A common raw object defeats an independence claim. Distinct hashes
        # only remove this objection. They do not establish independence.
        left, right = (origins[prop[slot]["table"]] for slot in ("fact", "roster"))
        if {r[1] for r in left}.intersection(r[1] for r in right):
            return None
    memberships = (await session.execute(select(GroupMember.id, GroupMember.group_id)
                                         .where(GroupMember.user_id == uid))).all()
    subjects = {uid, *(r.group_id for r in memberships), *(t["source_id"] for t in state["tables"].values())}
    sources = {t["source_id"] for t in state["tables"].values()}
    changes = await session.scalars(select(SnapshotActivation.id).where(SnapshotActivation.source_id.in_(sources)))
    audit = await session.scalars(select(AuditEvent.id).where(AuditEvent.subject_id.in_(subjects)))
    return digest([uid, p.username, p.mode, p.role, sorted(p.groups), sorted(r.id for r in memberships),
                   sorted(audit), sorted(changes), scope, origins, registry.scope_of(state), learning_turn.implementation()])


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
    if kind in ("register", "restore"):
        signed = registry.confirmed(state)
        require(signed and signed["authority"] == await authority(session, p, state),
                "grant_changed", "登记授权或适用范围已经变化。", status=409)
    action_id = turn.action_id if turn else new_id()
    chain = state.get("learning_events", [])
    try:
        state["learning_events"] = learning_events.append(
            chain, task_id=task_id, revision=revision, action_id=action_id,
            actor_id=actor, kind=kind, payload=deepcopy(facts(state)))
        last = learning_events.project(state["learning_events"])
        expected = (task_id, revision, action_id, actor, kind, digest(facts(state)))
        require((last["task_id"], last["revision"], last["action_id"], last["actor_id"],
                 last["kind"], digest(last["current"])) == expected and last["head"]
                and len(state["learning_events"]) == revision,
                "invalid_history", "当前操作回执与学习事件不符。")
    except (KeyError, ValueError, TypeError):
        raise Refusal("invalid_history", "无法封存本次学习事件。", status=409) from None
    session.add(event(p, task_id, "learning_fact", **_receipt(last)))
    # No durable can_submit flag. The event head is an integrity pin only.
    state["review_basis"] = last["head"]
    state.pop("progress", None)


async def _anchor(session, task, last):
    receipts = (await session.execute(select(TallyEvent.details, TallyEvent.verified).where(
        TallyEvent.subject_id == task.id, TallyEvent.actor_id == task.actor_id,
        TallyEvent.kind == "learning_fact"))).all()
    matching = [r for r in receipts if r.details.get("revision") == last["revision"]]
    require(len(matching) == 1 and matching[0].details == _receipt(last)
            and (matching[0].verified or task.actor_id == "off"),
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
        previous = task.state["learning_events"][last["revision"] - 2]
        prior = previous["payload"]
        current = last["current"]
        require(previous["head"] == usage["retry_of"] == current.get("retry_of")
                and previous["kind"] == "propose" and prior.get("proposal_failed") is True
                and not prior.get("proposal") and not prior.get("mandate")
                and all(prior.get(k) == current.get(k) for k in
                        ("materials", "source_log", "answers", "zone", "tables", "observed_only"))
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


async def _independent_receipt(session, task, state):
    """Only the original proposal's metered dispatch can supply the blind extraction."""
    from . import learn_reextract
    revision = state["mandate"]["revision"]
    proposal = event_store().project(task.state["learning_events"][:revision])
    require(proposal and proposal["kind"] == "propose" and proposal["revision"] == revision
            and proposal["current"]["mandate"]["version"] == state["mandate"]["version"]
            and digest(proposal["current"].get("independent_extraction"))
            == digest(state.get("independent_extraction")),
            "extraction_pending", "无法核对原独立复查依据。")
    usage = await _anchor(session, task, proposal)
    require(usage and learn_reextract.verify(proposal, usage),
            "extraction_pending", "独立复查缺少同版原始派发回执。")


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
        snap = await session.get(SourceSnapshot, pin.get("snapshot"), populate_existing=True)
        require(snap and not snap.retired_at and snap.source_id == sid and snap.db_sha256 == pin["sha"],
                "snapshot_expired", "试算快照或内容已失效。", status=409)


async def authenticate(session, task, p=None):
    """A failure leaves a readable history but no live command/approval capability."""
    task.learning_head = task.registration_grant = task.live_signature = None
    task.observation_verified = False
    task.learning_gap = "registration_missing"
    if not task.state.get("learning_events"):
        task.learning_gap = ("invalid_history" if (task.state.get("resources") or {}).get("method")
                             == learning_turn.implementation() else "prior_method")
        return
    try:
        learning_events = event_store()
        last = projection(task)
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
        await _independent_receipt(session, task, last["current"])
        source = learning_events.project(task.state["learning_events"][:signed["revision"]])
        require(source["kind"] == signed["kind"] and source["kind"] in ("register", "restore")
                and source["action_id"] == signed["action_id"] and source["actor_id"] == task.actor_id
                and source["task_id"] == task.id and source["current"]["mandate"] == last["current"]["mandate"]
                and source["current"].get("trial") is None, "invalid_registration", "原登记已被替代或撤回。")
        await _anchor(session, task, source)
        require(last["kind"] == "trial" and signed["revision"] < task.revision,
                "trial_missing", "登记或恢复后需要同版试算。")
        await _pins(session, last["current"])
        task.live_signature = signed["registration_id"]
        task.learning_gap = ""
    except Refusal as exc:
        task.learning_gap = exc.code
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        task.learning_gap = "invalid_history"
