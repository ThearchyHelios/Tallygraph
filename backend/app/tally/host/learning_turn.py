"""Scoped, crash-visible reservations for a Study. Never retries an external effect.

One exclusive revision slot protects both the manual and the model-driven path.
No business mutations are staged until the final CAS, so a checkpoint before
each effect survives a subsequent rollback of the study and its audit event.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from functools import wraps
import os
from time import monotonic

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from app.db.base import new_id, utcnow
from app.db.models import DataSource, Provider, SourceSnapshot
from app.db.models_tally import TallyLearningAction as Action, TallyStudy

from ..contracts import Refusal, digest, require
from ..editions import LEARNING_METHOD
from ..v2_contracts.llm_protocol import LearningModelClient, ModelDecodeDiagnostic, ProtocolPolicy
from ..v2_contracts.tse_plan import ExecutionRequestV2
from . import agent, learn_output, learn_step_metrics
from .access import identity, manager, validate_actor
from .learn_guard_models import Binding, endpoint, known_cost, token_count
from .learn_guard_reads import ReadMeter


def implementation() -> str:
    """Version of the learning protocol and its eligibility semantics."""
    return LEARNING_METHOD


def prior_method(state):
    """A trial can replay a receipt but cannot upgrade a saved model transcript.

    A release opened for a fresh observation has no learning turn yet.
    """
    resources = state.get("resources") or {}
    return bool(resources.get("action") or resources.get("method")) and resources.get("method") != implementation()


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
    parts = [identity(p), "learn", state["zone"], state["tables"], pins, state.get("previous")]
    if state.get("published_metrics"):
        parts.append(state["published_metrics"])
    vector = digest(parts)
    previous = state.get("resources", {}).get("scope")
    require(not previous or vector == previous, "scope_changed", "证据版本或目录已改变，请重新选择。", status=409)
    return vector, bool((pins or state.get("published_metrics")) and fixed)


async def check_destination(s, consent):
    if consent is None:
        return
    row = await s.get(Provider, consent.provider, populate_existing=True)
    require(consent.approved is True and row and row.id == consent.provider and row.enabled
            and row.default_model and row.default_model.strip() == row.default_model
            and agent.destination(row) == consent.destination,
            "consent", "请重新核对模型、目标地址和本轮的资料授权。")
    endpoint(row)
    return row


def _usage(history):
    models = [m for u in history for m in u["models"]]
    charged = [m for m in models if m.get("dispatched", True) or m["status"] == "reserved"]
    inputs = [token_count(m.get("input_tokens")) for m in charged]
    outputs = [token_count(m.get("output_tokens")) for m in charged]
    reads = [r for u in history for r in u["reads"] if r["status"] != "reused"]
    queries = [q for r in reads for q in r.get("queries", ())]
    legacy = sum(r.get("receipts", 0) for r in reads if "queries" not in r)
    return {
        "turns": sum(u["kind"] != "trial" and not u.get("registration") for u in history),
        "registration_actions": sum(bool(u.get("registration")) for u in history),
        "retries": sum(u.get("attempt", 1) > 1 for u in history),
        "interviews": sum(u["interview"] for u in history),
        "reads": len(reads), "steps": len(models),
        "step_metrics": learn_step_metrics.summarize(history),
        "probes": sum(r["kind"] == "probe" for r in reads),
        "trials": sum(r["kind"] == "trial" for r in reads),
        "retrievals": sum(u.get("retrievals", 0) for u in history),
        "model_dispatches": sum(m.get("dispatched") is True for m in models),
        "model_returns": sum(m.get("returned", m["status"] == "received") for m in models),
        "model_adopted": sum(m.get("adopted", False) for m in models),
        "model_refused": sum(m["status"] == "refused" for m in models),
        "model_truncated": sum(m.get("truncated") is True for m in models),
        "model_unknown": sum(m["status"] in {"reserved", "unknown"} for m in models),
        "output_tokens": sum(n for n in outputs if n is not None),
        "input_tokens": sum(n for n in inputs if n is not None),
        "output_unknown": outputs.count(None),
        "input_unknown": inputs.count(None),
        "denied": sum(len(u.get("denied", ())) for u in history),
        "read_dispatches": sum(r.get("dispatched") is True for r in reads),
        "read_complete": sum(r.get("complete") is True for r in reads),
        "read_adopted": sum(r.get("adopted") is True for r in reads),
        "read_refused": sum(r["status"] == "refused" for r in reads),
        "read_unknown": sum(r["status"] in {"reserved", "unknown"}
                            or (r["status"] == "refused" and "dispatched" not in r) for r in reads),
        "queries": legacy + sum(q["status"] in {"dispatched", "received", "refused"} for q in queries),
        "query_refused": sum(q["status"] == "refused" for q in queries),
        "query_unknown": sum(q["status"] in {"reserved", "dispatched"} for q in queries),
        "receipts": sum(r.get("receipts", 0) for r in reads),
        "rows": sum(r.get("rows", 0) for r in reads),
        "truncated": sum(bool(r.get("truncated")) for r in reads),
        "adopted_rows": sum(r.get("rows", 0) for r in reads if r.get("adopted")),
        "cache_hits": sum(r["status"] == "reused" for u in history for r in u["reads"]),
        "model_ms": sum(m.get("ms", 0) for m in models),
        "cost_unknown": sum(not known_cost(m.get("cost")) for m in charged),
    }


def _exclusive(method):
    """One AsyncSession and one budget per turn, including concurrent tool tasks."""
    @wraps(method)
    async def run(self, *args, **kwargs):
        require(not self.busy, "busy_study", "本次操作正在执行，请勿并行派发。", status=409)
        self.busy = True
        try:
            return await method(self, *args, **kwargs)
        finally:
            self.busy = False
    return run


def _failure(exc):
    return exc.code if isinstance(exc, Refusal) else type(exc).__name__


def revision_slot(actor, uid, revision):
    return digest([actor, uid, revision])


class Turn:
    def __init__(self, s, p, state, row, body, kind, *, client: LearningModelClient | None = None,
                 policy: ProtocolPolicy | None = None, execution_request: ExecutionRequestV2 | None = None):
        self.client = client
        self.policy = policy or ProtocolPolicy()
        self.execution_request = execution_request
        self.read_meter = None
        self.s, self.p, self.state, self.body = s, p, state, body
        self.fresh = row is None
        self.uid = new_id() if self.fresh else row.id
        self.actor = identity(p)
        self.revision = 1 if self.fresh else body.revision + 1
        self.consent = deepcopy(getattr(body, "consent", None))
        self.binding = None
        self.busy = False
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
        self.answers_hash = digest(state.get("answers", []))

    def attach_answer(self, state, prior):
        """Bind the operator's actual reply to this action, outside the original's coordinate space."""
        require(self.kind == "answer" and not self.body.selection and self.action_id
                and self.revision == prior["revision"] + 1
                and self.actor == prior["actor_id"] and self.uid == prior["task_id"]
                and digest(state.get("answers", [])) == self.answers_hash,
                "stale_issue", "答复与待处理修订不符。", status=409)
        entry = dict(kind="supplement", action=self.action_id, actor=self.actor, revision=self.revision,
                     prior_head=prior["head"], **self.incoming)
        state.setdefault("answers", []).append(entry)
        self.answers_hash = digest(state["answers"])
        self.usage["supplement"] = digest(entry)

    async def check(self):
        require(self.consent == getattr(self.body, "consent", None)
                and self.share_values is self.usage["share_values"]
                and self.share_trial is self.usage["share_trial"]
                and self.share_values is getattr(self.body, "share_values", False)
                and self.share_trial is getattr(self.body, "share_trial", False),
                "consent", "本轮授权已变更，请重新核对。", status=403)
        actual, _ = await scope(self.s, self.p, self.state)
        require(actual == self.vector, "scope_changed", "授权或来源版本已经变化，请重新核对。", status=403)
        row = await check_destination(self.s, self.consent)
        if row:
            require(agent.destination(row) == self.usage["destination"] and row.id == self.usage["provider"]
                    and digest(endpoint(row)) == self.usage["base"]
                    and learn_output.profile(row, retry=getattr(self.body, "retry_format", False))
                    == self.usage["learning_output"], "consent", "模型授权已经变化。")
        if self.record is not None:
            active = await self.s.scalar(select(Action.id).where(
                Action.id == self.action_id, Action.actor_id == self.actor, Action.slot == self.slot,
                Action.status == "active", Action.expires_at > utcnow()))
            require(active, "expired_turn", "当前学习操作已失效。", status=409)
        require(utcnow() < self.deadline, "time_exhausted", "学习时间预算耗尽，请核对当前进度。", status=409)
        return row

    def settled(self):
        require(not any(x["status"] in {"reserved", "unknown"}
                        for x in self.usage["models"] + self.usage["reads"]),
                "outcome_unknown", "仍有未确认的外部调用，请核对操作记录。", status=409)

    @contextmanager
    def model_scope(self, *, client: LearningModelClient | None = None):
        from langsmith import tracing_context

        require(self.consent and self.binding is None and self.record is not None, "consent", "无法建立模型授权。")
        if client is not None:
            self.client = client
        self.binding = Binding(self)
        # Consent never authorizes a separate tracing service to receive messages.
        try:
            with tracing_context(enabled=False):
                yield self.binding
        finally:
            self.binding.close()

    def decision(self, action, event):
        if not self.usage["models"]:
            return
        item = self.usage["models"][-1]
        if "decision" not in item:
            learn_step_metrics.decision(item, action, event)

    def prepare(self, stage, prompt, tools=(), *, revision=None):
        """Bind the extra catalog namespace only to this turn, before the guard seals its request."""
        from . import learn_tasks

        system = self.binding.prepare(stage, prompt, tools, revision=revision)
        if self.state.get("published_metrics") and stage != "inquiry":
            if self.binding.mode == "json_schema":
                self.binding.contract = learn_output.schema(
                    stage, tools, table_tags=tuple(self.state["tables"]), metric_tags=tuple(self.state["published_metrics"]))
            if stage != "independent":
                # The local-only instructions require one fact source unconditionally.
                system = system.removesuffix(learn_tasks._SCHEMA_LINKS)
                if system.endswith(learn_tasks._NATIVE_FIELDS):
                    system = system.removesuffix(learn_tasks._NATIVE_FIELDS) + "映射按 key、value 对象数组传输。"
        return system

    @property
    def available_steps(self):
        left = self.resources["remaining"]
        return min(self.steps_left, left["steps"], left["output_tokens"] // 3200) if left["seconds"] else 0

    @property
    def resources(self):
        used = _usage([*self.past, self.usage])
        used["seconds"] = max(0, int(utcnow().timestamp() - self.since))
        left = {k: max(0, v - used[k]) for k, v in self.caps.items()}
        left["output_tokens"] = max(0, left["output_tokens"] - used["output_unknown"] * 3200)
        return dict(action=self.action_id, method=implementation(), limits=self.caps, used=used, remaining=left,
                    since=self.since, history=self.history, scope=self.vector,
                    learning_output=deepcopy(self.usage.get("learning_output")),
                    destination=self.usage["destination"], share_values=self.share_values,
                    share_trial=self.share_trial)

    @_exclusive
    async def reserve(self):
        from .learning import replay
        s = self.s
        manager(self.p)
        require(self.record is None, "already_dispatched", "操作已登记，请勿重复派发。", status=409)
        self.vector, self.pinned = await scope(s, self.p, self.state)
        if self.fresh:
            choices = getattr(self.body, "published_metrics", ())
            selected = (self.body.wire()["published_metrics"] if isinstance(choices, dict) and choices
                        else {f"M{i + 1}": release_id for i, release_id in enumerate(choices)})
            catalog = self.state.get("published_metrics", {})
            actual = catalog if isinstance(choices, dict) else {tag: row["release_id"] for tag, row in catalog.items()}
            require(selected == actual, "scope_changed", "本次发布目录与授权选择不一致。", status=403)
        if snapshot := self.state.get("published_metrics"):
            self.usage["published_metrics"] = dict(entries=len(snapshot), digest=digest(snapshot))
        if row := await check_destination(s, self.consent):
            output = learn_output.profile(row, retry=getattr(self.body, "retry_format", False))
            require(output["status"] != "unsupported", "model_format_unsupported",
                    "声明的学习输出协议不适用于当前模型、地址或版本，未派发。", learning_output=output)
            self.usage.update(provider=row.id, base=digest(endpoint(row)), model=row.default_model,
                              learning_output=output)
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
            return await replay(s, self.p, earlier)

        if self.kind == "trial":
            require(not prior_method(self.state), "prior_method",
                    "原学习版本仅可复看，请在新修订中重新核对后试算。", status=409)

        if self.fresh:
            # Two clients can independently create request IDs for the same first submission.
            # Keep the initial slot until its outcome is known, even if the process crashes.
            starts = select(Action.id, Action.status, Action.study_id).where(
                Action.actor_id == self.actor, Action.intent == intent, Action.kind == "begin"
            ).order_by(Action.created_at.desc(), Action.id.desc()).limit(1)
            prior = (await s.execute(starts)).first()
            if prior and prior.status != "saved":
                self.uid = prior.study_id
        else:
            actual = await s.scalar(select(TallyStudy.revision).where(
                TallyStudy.id == self.uid, TallyStudy.actor_id == self.actor))
            require(actual == self.revision - 1, "stale_study", "任务已有更新，请刷新。", status=409)

        now = utcnow()
        history = list(await s.scalars(select(Action).options(defer(Action.evidence)).execution_options(populate_existing=True).where(
            Action.study_id == self.uid, Action.actor_id == self.actor).order_by(Action.created_at)))
        self.history = history[0].usage["history"] if history else (
            "known" if self.fresh or self.state.get("origin") == "revision" else "unknown")
        self.since = history[0].usage["since"] if history else now.timestamp()
        self.caps = limits()
        self.past = []
        for previous in history:
            self.past.append(previous.usage)
            for k in self.caps:
                self.caps[k] = min(self.caps[k], previous.usage["limits"][k])
        self.usage.update(limits=self.caps, since=self.since, history=self.history, scope=self.vector,
                          attempt=1 + sum(a.revision == self.revision for a in history))
        self.deadline = now + timedelta(seconds=self.since + self.caps["seconds"] - now.timestamp())
        await self.check()
        used = _usage(self.past)
        self.interviews_left = max(0, self.caps["interviews"] - used["interviews"])
        require(not self.consent or used["turns"] < self.caps["turns"],
                "turn_budget", "学习操作额度已耗尽，不能再次调用模型。", status=409)
        slot = digest(["begin", intent]) if self.fresh else revision_slot(self.actor, self.uid, self.revision)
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
        if choice := getattr(self.body, "selection", None):
            self.usage["registration"] = dict(kind=choice.action, action=self.usage["action"],
                                              digest=digest([self.body.issue_id, choice.wire()]))
        self.usage["acknowledged"] = acknowledged
        self.slot = slot
        self.record = Action(id=self.usage["action"], actor_id=self.actor, study_id=self.uid,
                             revision=self.revision, request_key=key, intent=intent, slot=slot,
                             kind=self.kind, status="active", usage=deepcopy(self.usage),
                             expires_at=now + timedelta(seconds=260))
        s.add(self.record)
        try:
            # The unique slot serializes current operations. An earlier writer
            # may already have released it since we took our budget snapshot.
            # Check after INSERT, while we own the slot and before any effect.
            await s.flush()
            n = await s.scalar(select(func.count(Action.id)).where(
                Action.study_id == self.uid, Action.actor_id == self.actor))
            changed = n != len(history) + 1
            if self.fresh:
                latest = await s.scalar(starts.where(Action.id != self.record.id))
                changed |= latest != (prior.id if prior else None)
            if changed:
                await s.rollback()
                raise Refusal("busy_study", "操作记录已有更新，请刷新后核对剩余额度。", status=409)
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
            Action.id == self.action_id, Action.actor_id == self.actor, Action.slot == self.slot,
            Action.expires_at > utcnow() if status in ("active", "saved") else True,
            Action.status == "active").values(**data)
            .execution_options(synchronize_session=False))
        require(res.rowcount == 1, "expired_turn", "当前学习操作已失效。", status=409)
        if commit:
            await self.s.commit()

    async def abort(self, exc):
        # The last durable reservation is authoritative even if the DB is still unavailable.
        await self.s.rollback()
        self.usage["interview"] = False
        self.usage["failure"] = _failure(exc)
        uncertain = any(x["status"] in {"reserved", "unknown"} for x in self.usage["models"] + self.usage["reads"])
        try:
            await self.persist("unknown" if uncertain else "failed", release=not uncertain)
        finally:
            if self.binding:
                self.binding.close()
        if isinstance(exc, Refusal):
            exc.details.update(action=self.action_id, outcome="unknown" if uncertain else "failed")

    @_exclusive
    async def invoke(self, model, messages):
        self.settled()
        await self.check()
        require(self.binding and messages, "consent", "模型未绑定本次授权。")
        self.binding.verify(model)
        require(self.available_steps > 0, "step_budget", "学习模型预算耗尽。",
                diagnostic=ModelDecodeDiagnostic(category="budget_exhausted").wire())
        self.steps_left -= 1
        prior = self.usage["models"]
        correction = prior[-1].get("decision") == "repair" if prior else getattr(self.body, "retry_format", False)
        item = {"status": "reserved", "at": utcnow().isoformat(), "dispatched": False,
                "metrics": learn_step_metrics.VERSION, "correction": correction,
                "adopted": False, "input": digest([m.content for m in messages])}
        self.usage["models"].append(item)
        await self.persist()
        started = monotonic()
        try:
            await self.check()
            async with asyncio.timeout(max(0, (self.deadline - utcnow()).total_seconds())):
                value = await self.binding.invoke(model, messages, item)
            item.update(complete=True, status="received")
            await self.check()
        except BaseException as exc:
            uncertain = item["dispatched"] and not item.get("returned")
            if uncertain:
                item.setdefault("diagnostic", ModelDecodeDiagnostic(category="uncertain_dispatch").wire())
            code = item.get("format_status") if isinstance(exc, agent.Repair) else _failure(exc)
            item.update(status="unknown" if uncertain else "refused", code=code)
            item.setdefault("complete", None if uncertain else False)
            raise
        finally:
            item["ms"] = round((monotonic() - started) * 1000)
            await self.persist()
        return value

    @_exclusive
    async def denied(self, name, args, code):
        if self.binding and self.usage["models"] and "decision" not in self.usage["models"][-1]:
            self.usage["models"][-1]["denied"] = True
        self.usage.setdefault("denied", []).append(dict(tool=name, key=digest(args), code=code,
                                                         dispatched=False, at=utcnow().isoformat()))
        await self.persist()

    @_exclusive
    async def evidence(self, kind, key, read):
        self.settled()
        await self.check()
        ReadMeter.require_sources(self.state)
        require(kind in ("probe", "trial"), "permission", "取证用途无效。", status=403)
        if kind == "probe" and ("tool" in key or self.binding):
            require(self.share_values is True, "permission", "未授权探查实际取值。", status=403)
        # Local proofs are never themselves consent for model transfer.
        # Caller supplies a canonical projection/condition, method and time range.
        def tag_for(data):
            grant = self.share_values if kind == "probe" else None
            return digest([implementation(), self.actor, self.uid, self.vector, kind, grant, data])

        tag = tag_for(key)
        item = dict(kind=kind, key=tag, status="reserved", at=utcnow().isoformat(),
                    adopted=False, dispatched=False)
        models = self.usage["models"]
        if self.binding and models and models[-1]["status"] == "received":
            automatic = kind == "trial" and models[-1].get("stage") in ("proposal", "amend")
            item.update(model_step=len(models), origin="automatic" if automatic else "requested")
        evidence_tag = tag
        if kind == "trial":
            # Default trials prove their resolved period, never the reverse.
            for r in (r for u in self._cache_history() for r in u["reads"]
                      if r["status"] == "received"):
                if r["key"] == tag or r.get("resolved") == tag:
                    evidence_tag = r["key"]
                    break
        cached = await self.cached(evidence_tag)
        if cached is not None:
            value = cached["value"]
            await self.check()
            item.update(status="reused", source=cached["source"], digest=digest(value), adopted=True, complete=True)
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
        meter = ReadMeter(self, item)
        self.read_meter = meter
        try:
            await self.check()
            async with asyncio.timeout(max(0, (self.deadline - utcnow()).total_seconds())):
                value = await read()
            meter.verify(value)
            item.update(digest=digest(value))
            await self.check()
            item.update(status="received", adopted=True)
        except BaseException as exc:
            # A refused summary may already have read multiple sources.
            # Dispatched queries without a returned result remain uncertain.
            unknown = meter.pending or ("queries" not in item and "receipts" not in item
                                        and not isinstance(exc, Refusal))
            item.update(status="unknown" if unknown else "refused", code=_failure(exc))
            item.setdefault("complete", None if unknown else False)
            raise
        finally:
            self.read_meter = None
            item["ms"] = round((monotonic() - started) * 1000)
            if not item["adopted"]:
                await self.persist()
        period = (value.get("feedback") or {}).get("period")
        if kind == "trial" and key.get("period") is None and period:
            item["resolved"] = tag_for({**key, "period": period})
        if item["complete"]:
            self.memo[tag] = dict(source=self.action_id, digest=item["digest"], value=deepcopy(value))
        await self.persist()
        return value

    def _cache_history(self):
        # Manual trials must reopen against an original manual trial (check_original).
        # A proposal's diagnostic read cannot stand in for that action, even at the
        # same snapshot and period. Apply this before resolving any aliases.
        for usage in (self.usage, *reversed(self.past)):
            if self.kind != "trial" or usage.get("kind") == "trial":
                yield usage

    async def cached(self, tag):
        reads = {u["action"]: r for u in self._cache_history() for r in u["reads"]
                 if r.get("key") == tag and r["status"] == "received" and r.get("adopted") and r.get("complete")}
        source = self.action_id
        cached = self.memo.get(tag)
        if self.pinned and cached is None and reads:
            originals = select(Action.id, Action.evidence).where(
                Action.actor_id == self.actor, Action.study_id == self.uid, Action.id.in_(reads),
                Action.status == "saved")
            if self.kind == "trial":
                originals = originals.where(Action.kind == "trial")
            row = (await self.s.execute(originals.order_by(Action.created_at.desc()).limit(1))).first()
            if row:
                source, evidence = row
                cached = evidence.get(tag)
                require(cached, "invalid_evidence", "未找到对应的原始证据。")
        if cached is not None:
            require(source in reads and cached.get("source") == source
                    and reads[source]["digest"] == cached.get("digest") == digest(cached.get("value")),
                    "invalid_evidence", "原始证据与取证回执不一致。")
        return cached

    @_exclusive
    async def finish(self, state):
        if self.binding:
            self.binding.close()
        await self.check()
        self.settled()
        modeling = self.kind != "trial" and not getattr(self.body, "selection", None)
        if modeling and state["progress"]["status"] == "interview":
            require(self.interviews_left > 0 and state["question"], "interview_budget", "无法继续访谈。")
            self.usage["interview"] = True
        require(digest(state["materials"]) == self.input_hash, "lost_material", "学习时不得修改提供的材料。")
        if modeling:
            self.usage["retrievals"] = len(state.get("retrievals", ()))
            if self.fresh:
                original = self.body.materials
                require(state["materials"] == original, "lost_material", "未能核对本轮原始输入。")
                self.source_log.append(dict(action=self.action_id, revision=self.revision, actor=self.actor,
                                            start=0, end=len(original), digest=digest(original),
                                            kind="material", issue="", scope=""))
            elif getattr(self.body, "retry_format", False):
                require(state.get("retry_of") and state["retry_of"] == self.usage.get("retry_of")
                        and not self.usage.get("supplement"), "lost_material", "重试缺少对应的原失败记录。")
            else:
                require(state.get("answers") and self.usage.get("supplement") == digest(state["answers"][-1])
                        and all(getattr(self.body, k) == v for k, v in self.incoming.items()),
                        "lost_material", "未能核对本轮答复。")
        require(digest(state.get("answers", [])) == self.answers_hash, "lost_material", "答复事件已变化。")
        state["source_log"] = self.source_log
        state["resources"] = self.resources
        await self.persist("saved", release=self.fresh, commit=False)
        return state


async def actions(s, p):
    """Owner-only operational receipts. No evidence values or model inputs."""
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
