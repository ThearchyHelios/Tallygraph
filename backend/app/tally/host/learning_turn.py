"""Scoped, crash-visible reservations for a Study. Never retries an external effect.

One exclusive revision slot protects both the manual and the model-driven path.
No business mutations are staged until the final CAS, so a checkpoint before
each effect survives a subsequent rollback of the study and its audit event.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
import os
from time import monotonic

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from app.db.base import new_id, utcnow
from app.db.models import DataSource, Provider, SourceSnapshot
from app.providers.factory import single_dispatch
from app.db.models_tally import TallyLearningAction as Action, TallyStudy

from ..contracts import Refusal, digest, require
from . import agent
from .access import identity, validate_actor


@lru_cache(maxsize=1)
def implementation():
    """Learning is versioned independently from published computation and investigation."""
    root = files(__package__)
    modules = {p.name: p for p in root.iterdir()
               if p.name.endswith(".py") and (p.name.startswith("learn") or p.name in
               {"active_learning.py", "trials.py", "agent.py", "governance.py"})}
    modules["structured"] = files("agentlab_harness.agent").joinpath("structured.py")
    modules["provider"] = files("app.providers").joinpath("factory.py")
    return digest({k: sha256(p.read_bytes()).hexdigest() for k, p in modules.items()})


def _limit(name, default):
    try:
        value = int(os.environ.get(f"AGENTLAB_TALLY_LEARNING_{name}", default))
    except ValueError:
        raise Refusal("invalid_budget", "学习资源上限须为非负整数。") from None
    require(value >= 0, "invalid_budget", "学习资源上限配置无效。")
    return value


def limits():
    # Host deployment policy, not client-supplied allowances. Capture at task creation.
    turns = _limit("TURNS", 8)
    return dict(turns=turns, interviews=_limit("INTERVIEWS", turns),
                reads=_limit("READS", turns * 6), steps=turns * 6,
                output_tokens=turns * 6 * 3200, seconds=_limit("SECONDS", 86400))


async def scope(s, p, state):
    from .learning import check_scope
    await validate_actor(s, p)
    await check_scope(s, p, state)
    pins = {}
    fixed = True
    for code, obj in state["tables"].items():
        key = obj.get("snapshot_id")
        if not key:
            src = await s.get(DataSource, obj["source_id"])
            current = (src.schema_cache or {}).get("tables", {}).get(obj["table"])
            require(current, "scope_changed", "当前目录已不含原表，请重新选择。", status=403)
            pins[code] = digest(current)
            fixed = False
            continue
        snap = await s.get(SourceSnapshot, key, populate_existing=True)
        require(snap and snap.source_id == obj["source_id"] and not snap.retired_at and snap.db_sha256,
                "snapshot_expired", "原证据批次已不可用，请重新选择在授权内的批次。")
        pins[code] = [key, snap.db_sha256, digest(snap.schema_cache or {})]
    vector = digest([identity(p), "learn", state["zone"], state["tables"], pins, state.get("previous")])
    previous = state.get("resources", {}).get("scope")
    require(not previous or vector == previous, "scope_changed", "证据版本或目录已改变，请重新选择。", status=409)
    return vector, bool(pins and fixed)


async def check_destination(s, consent):
    if consent is None:
        return
    row = await s.get(Provider, consent.provider, populate_existing=True)
    require(consent.approved and row and row.enabled and row.kind != "mock" and row.default_model
            and agent.destination(row) == consent.destination,
            "consent", "请重新核对模型、目标地址和本轮的资料授权。")


def _usage(history):
    models = [m for u in history for m in u["models"]]
    reads = [r for u in history for r in u["reads"] if r["status"] != "reused"]
    return {
        "turns": sum(u["kind"] != "trial" for u in history),
        "interviews": sum(u["interview"] for u in history),
        "reads": len(reads), "steps": len(models),
        "probes": sum(r["kind"] == "probe" for r in reads),
        "trials": sum(r["kind"] == "trial" for r in reads),
        "retrievals": sum(u.get("retrievals", 0) for u in history),
        "output_tokens": sum(m.get("output_tokens") or 0 for m in models),
        "input_tokens": sum(m.get("input_tokens") or 0 for m in models),
        "output_unknown": sum(m.get("output_tokens") is None for m in models),
        "input_unknown": sum(m.get("input_tokens") is None for m in models),
        "read_unknown": sum(r["status"] in {"reserved", "refused"} for r in reads),
        "queries": sum(r.get("receipts", 0) for r in reads),
        "rows": sum(r.get("rows", 0) for r in reads),
        "cache_hits": sum(r["status"] == "reused" for u in history for r in u["reads"]),
        "model_ms": sum(m.get("ms", 0) for m in models),
        "cost_unknown": sum(m.get("cost") is None for m in models),
    }


class Turn:
    def __init__(self, s, p, state, row, body, kind):
        self.s, self.p, self.state, self.body = s, p, state, body
        self.fresh = row is None
        self.uid = new_id() if self.fresh else row.id
        self.actor = identity(p)
        self.revision = 1 if self.fresh else body.revision + 1
        self.consent = getattr(body, "consent", None)
        self.share_trial = getattr(body, "share_trial", False)
        self.share_values = getattr(body, "share_values", False)
        self.incoming = ({k: getattr(body, k) for k in ("response", "answer_kind", "issue_id", "scope")}
                         if kind == "answer" else {})
        self.kind = kind
        self.steps_left = 6 if self.consent else 0
        self.interviews_left = 0
        self.record = None
        self.usage = dict(method=implementation(), kind=kind, models=[], reads=[], interview=False,
                          share_trial=self.share_trial, share_values=self.share_values,
                          destination=self.consent.destination if self.consent else None)
        self.past = []
        self.memo = {}
        self.start = monotonic()
        self.source_log = deepcopy(state.get("source_log", []))
        self.input_hash = digest(state["materials"])

    async def check(self):
        actual, _ = await scope(self.s, self.p, self.state)
        require(actual == self.vector, "scope_changed", "授权或来源版本已经变化，请重新核对。", status=403)
        await check_destination(self.s, self.consent)
        require(utcnow() < self.deadline, "time_exhausted", "学习时间预算耗尽，请核对当前进度。", status=409)

    @property
    def resources(self):
        used = _usage([*self.past, self.usage])
        used["seconds"] = max(0, int(utcnow().timestamp() - self.since))
        left = {k: max(0, v - used[k]) for k, v in self.caps.items()}
        left["output_tokens"] = max(0, left["output_tokens"] - used["output_unknown"] * 3200)
        return dict(action=self.action_id, method=implementation(), limits=self.caps, used=used, remaining=left,
                    since=self.since, history=self.history, scope=self.vector,
                    destination=self.usage["destination"], share_values=self.share_values,
                    share_trial=self.share_trial)

    async def reserve(self):
        from .learning import study, view
        s = self.s
        self.vector, self.pinned = await scope(s, self.p, self.state)
        await check_destination(s, self.consent)
        uid = None if self.fresh else self.uid
        body = self.body.wire()
        for name in ("request_id", "acknowledge_action"):
            body.pop(name, None)
        intent = digest([self.actor, uid, self.kind, body, self.vector])
        key = digest([self.actor, uid, getattr(self.body, "request_id", "") or intent])
        earlier = await s.scalar(select(Action).where(Action.request_key == key).execution_options(populate_existing=True))
        if earlier:
            require(earlier.intent == intent, "intent_changed", "请求编号已用于其他学习内容。", status=409)
            require(earlier.status == "saved", "already_dispatched", "操作已登记，请查询操作记录，勿重复派发。",
                    status=409, action=earlier.id, state=earlier.status)
            return view(await study(s, self.p, earlier.study_id, earlier.revision))

        if self.fresh:
            # Two clients can independently create request IDs for the same first submission.
            # Keep the initial slot until its outcome is known, even if the process crashes.
            prior = await s.scalar(select(Action).where(
                Action.actor_id == self.actor, Action.intent == intent, Action.kind == "begin")
                .order_by(Action.created_at.desc()).limit(1).execution_options(populate_existing=True))
            if prior and prior.status != "saved":
                self.uid = prior.study_id
        else:
            actual = await s.scalar(select(TallyStudy.revision).where(TallyStudy.id == self.uid))
            require(actual == self.revision - 1, "stale_study", "任务已有更新，请刷新。", status=409)

        now = utcnow()
        history = list(await s.scalars(select(Action).options(defer(Action.evidence)).execution_options(populate_existing=True).where(
            Action.study_id == self.uid, Action.actor_id == self.actor).order_by(Action.created_at)))
        self.history = history[0].usage["history"] if history else (
            "known" if self.fresh or self.state.get("origin") == "revision" else "unknown")
        self.since = history[0].usage["since"] if history else now.timestamp()
        self.caps = limits()
        for previous in history:
            self.past.append(previous.usage)
            for k in self.caps:
                self.caps[k] = min(self.caps[k], previous.usage["limits"][k])
        self.usage.update(limits=self.caps, since=self.since, history=self.history, scope=self.vector)
        self.deadline = now + timedelta(seconds=self.since + self.caps["seconds"] - now.timestamp())
        await self.check()
        used = _usage(self.past)
        self.interviews_left = max(0, self.caps["interviews"] - used["interviews"])
        require(not self.consent or used["turns"] < self.caps["turns"],
                "turn_budget", "学习操作额度已耗尽，不能再次调用模型。", status=409)
        slot = digest(["begin", intent]) if self.fresh else digest([self.actor, self.uid, self.revision])
        acknowledged = getattr(self.body, "acknowledge_action", "")
        require(not acknowledged or any(a.slot == slot and a.id == acknowledged for a in history),
                "stale_confirmation", "确认编号与当前学习输入或修订不匹配，请核对原操作。", status=409)
        for previous in history:
            if previous.slot != slot:
                continue
            require(previous.status == "unknown" or
                    (previous.status == "active" and previous.expires_at <= now),
                    "busy_study", "同一修订正在处理或已有结果，请刷新。", status=409, action=previous.id)
            require(acknowledged == previous.id,
                    "outcome_unknown", "原操作结果未明，核对记录后显式确认才能发起新操作。",
                    status=409, action=previous.id)
            res = await s.execute(update(Action).where(Action.id == previous.id, Action.slot == slot,
                                  Action.status == previous.status).values(status="abandoned", slot=None))
            require(res.rowcount == 1, "busy_study", "操作状态已改变，请刷新。", status=409)
        self.usage["action"] = new_id()
        self.usage["acknowledged"] = acknowledged
        self.record = Action(id=self.usage["action"], actor_id=self.actor, study_id=self.uid,
                             revision=self.revision, request_key=key, intent=intent, slot=slot,
                             kind=self.kind, status="active", usage=deepcopy(self.usage),
                             expires_at=now + timedelta(seconds=260))
        s.add(self.record)
        try:
            await s.commit()
        except IntegrityError:
            await s.rollback()
            raise Refusal("busy_study", "同一请求或修订已登记，请刷新。", status=409) from None
        self.action_id = self.record.id
        return None

    async def persist(self, status="active", *, release=False, commit=True):
        self.usage["elapsed_ms"] = round((monotonic() - self.start) * 1000)
        data = {"status": status, "usage": deepcopy(self.usage)}
        if self.memo:
            data["evidence"] = deepcopy(self.memo)
        if release:
            data["slot"] = None
        res = await self.s.execute(update(Action).where(
            Action.id == self.action_id, Action.status == "active").values(**data)
            .execution_options(synchronize_session=False))
        require(res.rowcount == 1, "expired_turn", "当前学习操作已失效。", status=409)
        if commit:
            await self.s.commit()

    async def abort(self, exc):
        # The last durable reservation is authoritative even if the DB is still unavailable.
        await self.s.rollback()
        self.usage["interview"] = False
        self.usage["failure"] = exc.code if isinstance(exc, Refusal) else type(exc).__name__
        uncertain = any(x["status"] == "reserved" for x in self.usage["models"] + self.usage["reads"])
        await self.persist("unknown" if uncertain else "failed", release=not uncertain)
        if isinstance(exc, Refusal):
            exc.details.update(action=self.action_id, outcome="unknown" if uncertain else "failed")

    async def invoke(self, model, messages):
        await self.check()
        remaining = self.resources["remaining"]
        require(self.steps_left and remaining["steps"] and remaining["output_tokens"] >= 3200,
                "step_budget", "学习模型预算耗尽。")
        self.steps_left -= 1
        item = {"status": "reserved", "at": utcnow().isoformat(),
                "input": digest([m.content for m in messages])}
        self.usage["models"].append(item)
        await self.persist()
        started = monotonic()
        async with asyncio.timeout(max(0, (self.deadline - utcnow()).total_seconds())):
            token = single_dispatch.set(True)
            try:
                value = await model.ainvoke(messages)
            finally:
                single_dispatch.reset(token)
                item["ms"] = round((monotonic() - started) * 1000)
        usage = value.usage_metadata or {}
        item.update(status="received", input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                    reasoning=(usage.get("output_token_details") or {}).get("reasoning"))
        price = (getattr(value, "response_metadata", None) or {}).get("response_cost")
        if isinstance(price, (float, int)) and price >= 0:
            item["cost"] = price
        await self.persist()
        require(0 <= (item["output_tokens"] or 0) <= 3200, "model_budget", "模型返回用量超限。")
        await self.check()
        return value

    async def evidence(self, kind, key, read):
        await self.check()
        # Local proofs are never themselves consent for model transfer.
        # Caller supplies a canonical projection/condition, method and time range.
        def tag_for(data):
            return digest([implementation(), self.actor, self.uid, self.vector, kind, data])

        tag = tag_for(key)
        item = dict(kind=kind, key=tag, status="reserved", at=utcnow().isoformat())
        evidence_tag, selected = tag, None
        if kind == "trial":
            # Default trials prove their resolved period, never the reverse.
            # A single confirmed choice can point to an earlier complete pair.
            for r in (r for u in [self.usage, *reversed(self.past)] for r in u["reads"]
                      if r["status"] == "received"):
                if r["key"] == tag or r.get("resolved") == tag:
                    evidence_tag = r["key"]
                    break
                if tag in r.get("choices", {}):
                    evidence_tag, selected = r["key"], r["choices"][tag]
                    break
        cached = self.memo.get(evidence_tag)
        if self.pinned and cached is None:
            readers = [u["action"] for u in self.past if any(r["key"] == evidence_tag and r["status"] == "received"
                                                               for r in u["reads"])]
            items = await self.s.scalars(select(Action.evidence).where(
                Action.actor_id == self.actor, Action.study_id == self.uid,
                Action.id.in_(readers), Action.status == "saved").order_by(Action.created_at.desc())) if readers else ()
            cached = next((e[evidence_tag] for e in items if evidence_tag in e), None)
        if cached is not None:
            require(cached["digest"] == digest(cached["value"]), "invalid_evidence", "原证据内容不一致。")
            value = cached["value"]
            if selected is not None:
                from .trials import single_result
                require(cached.get("choices", {}).get(tag) == selected, "invalid_evidence",
                        "历史选择与当前试算依据不一致。")
                value = single_result(value, selected)
                item.update(option=selected, original=cached["digest"])
            item.update(status="reused", source=cached["source"], digest=digest(value))
            self.usage["reads"].append(item)
            await self.persist()
            return deepcopy(value)
        require(self.resources["remaining"]["reads"] > 0, "read_budget", "本任务取证额度耗尽。")
        if kind == "probe" and sum(r["kind"] == kind and r["status"] != "reused"
                                   for r in self.usage["reads"]) >= 3:
            raise agent.Repair("本轮已探查三次，请用已有证据继续，或明确指出尚缺的依据。")
        self.usage["reads"].append(item)
        await self.persist()
        started = monotonic()
        try:
            async with asyncio.timeout(max(0, (self.deadline - utcnow()).total_seconds())):
                value = await read()
        except Refusal as exc:
            item.update(status="refused", code=exc.code)
            await self.persist()
            raise
        await self.check()
        receipts = value.get("receipts") or []
        item.update(status="received", ms=round((monotonic() - started) * 1000),
                    digest=digest(value), receipts=len(receipts),
                    rows=sum(r.get("row_count", r.get("rows", 0)) for r in receipts))
        period = (value.get("feedback") or {}).get("period")
        if kind == "trial" and key.get("period") is None and period:
            item["resolved"] = tag_for({**key, "period": period})
        self.memo[tag] = dict(source=self.action_id, digest=item["digest"], value=deepcopy(value))
        if kind == "trial" and self.pinned and key.get("choices") and period:
            base = {k: v for k, v in key.items() if k != "choices"}
            aliases = {}
            for i, rule in key["choices"].items():
                entry = value["feedback"]["results"][int(i)]
                if entry.get("value") is not None and entry.get("proof", {}).get("complete") is True:
                    aliases[tag_for({**base, "rule": rule})] = int(i)
                    aliases[tag_for({**base, "rule": rule, "period": period})] = int(i)
            item["choices"] = self.memo[tag]["choices"] = aliases
        await self.persist()
        return value

    async def finish(self, state):
        await self.check()
        require(not any(x["status"] == "reserved" for x in self.usage["models"] + self.usage["reads"]),
                "outcome_unknown", "仍有未确认的外部调用，请核对操作记录。", status=409)
        if self.kind != "trial" and state["progress"]["status"] == "interview":
            require(self.interviews_left > 0 and state["question"], "interview_budget", "无法继续访谈。")
            self.usage["interview"] = True
        require(digest(state["materials"]) == self.input_hash, "lost_material", "学习时不得修改提供的材料。")
        if self.kind != "trial":
            self.usage["retrievals"] = len(state.get("retrievals", ()))
            original = self.body.materials if self.fresh else self.body.response
            require(state["materials"].endswith(original), "lost_material", "未能核对本轮原始输入。")
            self.source_log.append(dict(action=self.action_id, revision=self.revision, actor=self.actor,
                                        start=len(state["materials"]) - len(original), end=len(state["materials"]),
                                        digest=digest(original), kind=self.incoming.get("answer_kind", "material"),
                                        issue=self.incoming.get("issue_id", ""), scope=self.incoming.get("scope", "")))
        state["source_log"] = self.source_log
        state["resources"] = self.resources
        await self.persist("saved", release=self.fresh, commit=False)
        return state


async def actions(s, p):
    """Owner-only operational receipts. No evidence values or model inputs."""
    from .access import manager
    manager(p)
    await validate_actor(s, p)
    # The history window must never strand an unresolved operation. Reopening a
    # different study, or a burst of later activity, cannot release its slot.
    recent = (select(Action.id).where(Action.actor_id == identity(p))
              .order_by(Action.created_at.desc(), Action.id.desc()).limit(100).subquery())
    rows = await s.execute(select(Action.id, Action.study_id, Action.revision, Action.status,
                                  Action.expires_at, Action.usage, TallyStudy.id.label("saved"))
                           .outerjoin(TallyStudy, (TallyStudy.id == Action.study_id)
                                      & (TallyStudy.actor_id == Action.actor_id))
                           .where(Action.actor_id == identity(p),
                                  or_(Action.status.in_(("unknown", "active")), Action.id.in_(select(recent.c.id))))
                           .order_by(Action.created_at.desc(), Action.id.desc()))
    return [{"action": r.id, "study": r.study_id, "revision": r.revision,
             "status": "unknown" if r.status == "active" and r.expires_at <= utcnow() else r.status,
             "saved_study": r.saved is not None, "counts": _usage([r.usage]), "usage": r.usage} for r in rows]
