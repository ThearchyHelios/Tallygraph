"""Persist only server actions. Reopen the current event and its live predicates on every use."""
from __future__ import annotations

from copy import deepcopy

from sqlalchemy import select

from app.db.base import new_id
from app.data.rls import has_rls_policies
from app.db.models import DataSource, SourceSnapshot
from app.db.models_identity import AuditEvent, GroupMember, User
from app.db.models_tally import TallyEvent, TallyLearningAction as Action

from ..contracts import Refusal, digest, require
from . import learn_registration as registry, learning_turn
from .access import event, identity, manager, resolve_person, validate_actor


def facts(state):
    # Cached display and transport traces do not confer business authority.
    return {k: v for k, v in state.items()
            if k not in ("learning_events", "progress", "review_basis", "audit", "retrievals", "probes")}


def projection(task):
    from . import learning_events
    state = task.state
    chain = state.get("learning_events", [])
    last = learning_events.project(chain)
    require(last and last["task_id"] == task.id and last["revision"] == task.revision == len(chain)
            and last["actor_id"] == task.actor_id and digest(last["current"]) == digest(facts(state)),
            "invalid_history", "当前修订与原事件不一致。", status=409)
    return last


async def authority(session, p, state):
    """Existing admin + verified human session + exclusive workspace + pinned source scope.

    Bind the authority history too: removing a group and adding it back does not
    reinstate an old signature even if today's effective permissions match.
    """
    await validate_actor(session, p)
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
    for asset in state["tables"].values():
        source = await session.get(DataSource, asset["source_id"], populate_existing=True)
        if (not source or has_rls_policies(source) or source.origin != "upload"
                or (not state.get("previous") and source.current_snapshot_id != asset["snapshot_id"])):
            return None
    memberships = (await session.execute(select(GroupMember.id, GroupMember.group_id)
                                         .where(GroupMember.user_id == uid))).all()
    subjects = {uid, *(r.group_id for r in memberships), *(t["source_id"] for t in state["tables"].values())}
    audit = await session.scalars(select(AuditEvent.id).where(AuditEvent.subject_id.in_(subjects)))
    return digest([uid, p.username, p.mode, p.role, sorted(p.groups), sorted(r.id for r in memberships),
                   sorted(audit), scope, registry.scope_of(state), learning_turn.implementation()])


def _receipt(last):
    return dict(action_id=last["action_id"], revision=last["revision"], learning_kind=last["kind"],
                head=last["head"], payload=digest(last["current"]))


async def seal(session, p, state, task_id, revision, turn):
    from . import learning_events
    selection = getattr(turn.body, "selection", None) if turn else None
    kind = selection.action if selection else ("trial" if turn and turn.kind == "trial" else "propose")
    actor = identity(p)
    if kind == "propose":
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
    progress = state.setdefault("progress", {})
    progress.update(issue_id=(state.get("mandate") or {}).get("issue_id", ""), can_submit=False)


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
    if kind == "trial":
        trial = last["current"]["trial"]
        expected = digest({k: trial[k] for k in ("feedback", "receipts", "vector")})
        require(any(r["kind"] == "trial" and r["status"] in ("received", "reused")
                    and r.get("adopted") and r.get("digest") == expected for r in usage["reads"]),
                "invalid_trial", "试算缺少已完成的同版读取回执。", status=409)


async def _pins(session, state):
    trial = state["trial"]
    for sid, pin in trial["vector"].items():
        snap = await session.get(SourceSnapshot, pin.get("snapshot"), populate_existing=True)
        require(snap and not snap.retired_at and snap.source_id == sid and snap.db_sha256 == pin["sha"],
                "snapshot_expired", "试算快照或内容已失效。", status=409)


async def authenticate(session, task, p=None):
    """A failure leaves a readable history but no live command/approval capability."""
    task.learning_head = task.registration_grant = task.live_signature = None
    task.learning_gap = "registration_missing"
    if not task.state.get("learning_events"):
        return
    from . import learning_events
    try:
        last = projection(task)
        require(task.state.get("review_basis") == last["head"], "invalid_history", "修订摘要已变化。")
        await _anchor(session, task, last)
        owner = p if p is not None else await resolve_person(session, uid=task.actor_id)
        require(identity(owner) == task.actor_id, "identity_changed", "任务所有人不一致。")
        task.learning_head = last["head"]
        grant = await authority(session, owner, last["current"])
        task.registration_grant = grant
        if not grant:
            task.learning_gap = "registration_authority"
            return
        signed = registry.confirmed(last["current"])
        if not signed:
            return
        require(signed["authority"] == grant, "grant_changed", "授权变更后需重新签认。")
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
