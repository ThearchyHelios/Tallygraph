"""Bounded host orchestration over the frozen Phase 4 planner and connector ports."""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from copy import deepcopy
from typing import Literal, TypeVar

import httpx

from app.providers.factory import learning_key, learning_options

from ..contracts import Json, Key, Refusal, digest, require
from ..tae.investigation_v4 import InvestigationPlannerV4, build_model_step
from ..v2_contracts.llm_protocol import ModelCallSpec
from ..v2_contracts.phase4_investigation import (
    BudgetConsumption,
    EvidencePrediction,
    HypothesisInstance,
    InvestigationBudget,
    InvestigationPlanV4,
    InvestigationPlanner,
    InvestigationStep,
    LogEvidenceConnector,
    LogProbeResult,
    LogSourceBinding,
    ModelingAmendmentProposal,
    StoppingReason,
    seal_investigation_plan,
)
from . import investigate_prompts as prompts
from . import access, learn_output, learn_tasks

T = TypeVar("T")
_FRAMING_ERRORS = frozenset({
    "json_syntax", "non_empty_content", "multiple_tool_calls", "finish_reason_mismatch",
    "envelope_extra_keys", "tool_not_found",
})


class _DeadlineElapsed(Exception):
    """A synchronous part of a round consumed its remaining wall time."""


class _Meter:
    """One absolute deadline, including repair attempts and any prior consumption."""

    def __init__(self, budget: InvestigationBudget, used: BudgetConsumption, *, started: float | None = None):
        self.budget = InvestigationBudget.model_validate(budget.wire())
        self.loop = asyncio.get_running_loop()
        start = self.loop.time() if started is None else started
        self.deadline = start + (budget.max_wall_ms - used.wall_ms) / 1000
        self.initial_calls = used.model_calls_used
        self.receipts: list[Json] = []

    @property
    def remaining(self) -> float:
        return max(0.0, self.deadline - self.loop.time())

    @property
    def wall_ms(self) -> int:
        return int(self.budget.max_wall_ms - self.remaining * 1000)

    @property
    def calls_left(self) -> int:
        return self.budget.max_model_calls - self.initial_calls - len(self.receipts)

    def check_deadline(self) -> None:
        if not self.remaining:
            raise _DeadlineElapsed


class DualModelInvestigationClient:
    """OpenAI-compatible transport. Only validated arguments and allowlisted receipts leave the client."""

    def __init__(
        self, *, base_url: str, model: str, api_key: str | None = None,
        reasoning_hint: Literal["enable_thinking", "none"] = "none",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        url = httpx.URL(base_url)
        if (url.scheme not in {"https", "http"} or not url.host or url.userinfo or url.query or url.fragment
                or reasoning_hint not in {"enable_thinking", "none"}):
            raise ValueError("Invalid investigation endpoint or reasoning hint")
        self._api_key = api_key or ""
        if not model or len(model) > 256 or self._sensitive(model):
            raise ValueError("Invalid investigation model")
        self.base_url = str(url).rstrip("/")
        self.model = model
        self.reasoning_hint = reasoning_hint
        self._transport = transport

    @classmethod
    def from_provider(cls, provider, *, transport=None) -> DualModelInvestigationClient:
        """Use an already authorized provider, including its explicit extra.reasoning_hint."""
        from .learn_guard_models import endpoint

        require(provider.enabled and provider.kind in ("openai", "openai_compatible"),
                "consent", "调查模型接入未获授权。")
        return cls(base_url=endpoint(provider), model=provider.default_model, api_key=learning_key(provider),
                   reasoning_hint=(provider.extra or {}).get("reasoning_hint", "none"), transport=transport)

    def _sensitive(self, text: str) -> bool:
        return bool((self._api_key and self._api_key in text)
                    or re.search(r"\b(?:authorization|bearer|api[-_ ]?key)\b", text, re.I))

    async def request(
        self, prompt: prompts.ToolPrompt, *, bindings: dict[Key, LogSourceBinding],
        meter: _Meter, validate: Callable[[Json], T],
    ) -> T | None:
        """Allow a second repair only for mixed framing/schema errors. Never retry uncertain I/O."""
        if self._sensitive(json.dumps(prompt.context, ensure_ascii=False)):
            return None
        options = learning_options("openai_compatible", self.model, "off", 0.0, native_tools=True,
                                   reasoning_hint=self.reasoning_hint)
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        mode = "native_tools_tolerant"
        native_hint = learn_tasks.native_hint(self.model, mode, prompt.name)
        repair_hint = None
        first_status = None
        tool_choice: str | Json = "required"
        for attempt in range(3):
            if meter.calls_left <= 0 or not meter.remaining:
                break
            repair = attempt > 0
            json_body = tool_choice == "none"
            messages = prompt.messages(repair=repair, repair_hint=repair_hint, json_body=json_body)
            if not json_body:
                messages[0]["content"] += native_hint
            # Both channels use the exact same closed argument schema and validation.
            spec = ModelCallSpec(
                stage="propose" if prompt.name == "propose_hypotheses" else "select_evidence",
                destination_model=self.model, mode=mode, keyless=not headers,
                messages=messages, tools=[] if json_body else [prompt.tool()],
                tool_choice="none" if json_body else "auto",
                output_schema=prompt.parameters,
            )
            payload = dict(model=self.model, messages=spec.messages, max_tokens=spec.max_tokens, **options)
            if not json_body:
                payload.update(tools=spec.tools, tool_choice=tool_choice, parallel_tool_calls=False)
            receipt = dict(operation=prompt.name, model=self.model, mode=spec.mode, repair=repair,
                           reasoning_hint=self.reasoning_hint, request_digest=digest(payload), status="transport_error")
            try:
                async with asyncio.timeout_at(meter.deadline), httpx.AsyncClient(
                    transport=self._transport, timeout=meter.remaining, follow_redirects=False, trust_env=False,
                ) as client:
                    if not meter.remaining:
                        break
                    meter.receipts.append(receipt)
                    response = await client.post(self.base_url + "/chat/completions", json=payload, headers=headers)
                    receipt["http_status"] = response.status_code
            except (TimeoutError, httpx.TimeoutException):
                receipt["status"] = "timeout"
                break
            except (OSError, httpx.HTTPError):
                break
            if not response.is_success:
                break
            try:
                data = learn_output.strict_json(response.content)
            except (ValueError, RecursionError):
                # There is no trustworthy assistant reply to repair.
                break
            if not isinstance(data, dict):
                break
            try:
                usage = data.get("usage")
                counts = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens")
                          if isinstance(usage, dict) and usage.get(k) is not None}
                reply = learn_output.decode_response(spec, data, usage=counts)
                receipt.update(status=reply.diagnostic.category, has_reasoning=bool(reply.reasoning_payload),
                               input_tokens=reply.diagnostic.input_tokens, output_tokens=reply.diagnostic.output_tokens)
                if not reply.ok:
                    if not reply.diagnostic.recoverable:
                        break
                    repair_hint = reply.diagnostic
                else:
                    receipt["channel"] = "tool_calls" if reply.tool_name else "content"
                    args = reply.arguments
                    if args is None or self._sensitive(json.dumps(args, ensure_ascii=False)):
                        raise ValueError("Unsafe arguments")
                    prompts.check_public(args, bindings)
                    validated = validate(args)
                    if not meter.remaining:
                        return None
                    return validated
            except (TypeError, ValueError, RecursionError):
                receipt["status"] = "schema_validation"
                repair_hint = None
            status = receipt["status"]
            if status in _FRAMING_ERRORS:
                # Keyless Qwen4's LM Studio gateway rejects named choices and
                # uniqueItems in response_format. Keep its schema intact in the prompt.
                tool_choice = ("none" if native_hint and not headers else
                               {"type": "function", "function": {"name": prompt.name}})
            if attempt == 0:
                first_status = status
            elif not ((first_status in _FRAMING_ERRORS and status == "schema_validation")
                      or (first_status == "schema_validation" and status in _FRAMING_ERRORS)):
                break
        return None


def _hypotheses(
    args: Json, anomaly: prompts.AnomalySummary, release_id: str, bindings: dict[Key, LogSourceBinding],
) -> list[HypothesisInstance]:
    """The host supplies scope, alternatives and initial state. Models cannot author observations."""
    items = args["hypotheses"]
    try:
        access.check_investigation_labels(
            access.investigation_menu_tokens(b.wire() for b in bindings.values()),
            [text for item in items for text in (item["label"], item["proposition"])],
        )
    except Refusal:
        raise ValueError("Invalid public hypothesis text") from None
    ids = [item["hypothesis_id"] for item in items]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate hypothesis")
    hypotheses = []
    seen = set()
    tests = set()
    for item in items:
        hid = item["hypothesis_id"]
        predictions = []
        for raw in item["predictions"]:
            pred = EvidencePrediction(**raw, hypothesis_id=hid, subject=anomaly.subject,
                                      window_start=anomaly.window_start, window_end=anomaly.window_end)
            if (pred.log_binding_id not in bindings or pred.prediction_id in seen
                    or not set(pred.discriminates_against).issubset(ids)):
                raise ValueError("Invalid prediction or competitor")
            seen.add(pred.prediction_id)
            predictions.append(pred)
        signature = frozenset((p.log_binding_id, p.expected_outcome) for p in predictions)
        if signature in tests or len({p.log_binding_id for p in predictions}) != len(predictions):
            raise ValueError("Indistinguishable or inconsistent predictions")
        tests.add(signature)
        hypotheses.append(HypothesisInstance(
            hypothesis_id=hid, label=item["label"], proposition=item["proposition"], origin=item["origin"],
            is_definition_defect=item["origin"] == "definition_defect", predictions=predictions,
            subject=anomaly.subject, metric_release_id=release_id, alternative_hypothesis_ids=[i for i in ids if i != hid],
        ))
    return hypotheses


def _authorized_bindings(bindings: dict[Key, LogSourceBinding]) -> dict[Key, LogSourceBinding]:
    """Pin both the menu and physical lookup for the duration of asynchronous selection."""
    snapshot = {key: LogSourceBinding.model_validate(binding.wire()) for key, binding in bindings.items()}
    require(all(key == binding.binding_id for key, binding in snapshot.items()),
            "consent", "日志授权绑定标识不一致。")
    return snapshot


def _menu(
    plan: InvestigationPlanV4, step: InvestigationStep | None, bindings: dict[Key, LogSourceBinding],
) -> list[EvidencePrediction]:
    if (step is None or step.executed or step.action_kind != "log_probe"
            or step.round_number != plan.consumed.rounds_used + 1):
        return []
    hypotheses = {h.hypothesis_id: h for h in plan.hypotheses if h.status == "active" and h.preconditions_met}
    return [
        p for hid in step.target_hypothesis_ids if hid in hypotheses
        for p in hypotheses[hid].predictions
        if (not step.discriminating_prediction_ids or p.prediction_id in step.discriminating_prediction_ids)
        and p.log_binding_id in bindings and p.direction == "unobserved" and p.coverage_proof is None
    ]


def _llm_steps(
    plan: InvestigationPlanV4, receipts: list[Json], targets: list[Key], *, executed: bool, round_number: int,
) -> list[InvestigationStep]:
    steps = []
    for receipt in receipts:
        fields = {
            "step_index": len(plan.steps) + len(steps),
            "round_number": round_number,
            "target_hypothesis_ids": ([h.hypothesis_id for h in plan.hypotheses]
                                      if receipt["operation"] == "propose_hypotheses" else targets),
        }
        if executed:
            steps.append(build_model_step(**fields, known_at=plan.known_at, receipt=receipt))
        else:
            # Reserve the probe's final index without charging the round twice.
            fields.update(action_kind="llm_propose", discriminating_prediction_ids=[],
                          expected_discriminating_pairs=0, estimated_cost=1)
            steps.append(InvestigationStep(**fields, step_digest=digest(fields)))
    return steps


def _seal(plan: InvestigationPlanV4, **updates) -> InvestigationPlanV4:
    return seal_investigation_plan({**plan.wire(), **updates})


def _charge_final_seal(plan: InvestigationPlanV4, meter: _Meter) -> InvestigationPlanV4:
    """Include the completed seal in terminal usage. The caller checks the deadline again after re-sealing."""
    elapsed = meter.wall_ms
    if plan.consumed.wall_ms < elapsed < meter.budget.max_wall_ms:
        return _seal(plan, consumed=plan.consumed.model_copy(update={"wall_ms": elapsed}))
    return plan


def _check_redirects(plan: InvestigationPlanV4) -> None:
    # The contract verifies the actual refutation/coverage or both sides of a
    # conflict. It also permits supported triggers for non-autonomous callers.
    require(all(r.trigger_evidence_direction in ("refuted", "conflicted") for r in plan.redirects),
            "investigation_invalid", "自主调查仅可因反证或证据冲突改向。")


def _stop(
    planner: InvestigationPlanner, plan: InvestigationPlanV4, meter: _Meter, calls: list[Json],
    reason: StoppingReason, explanation: str, *,
    targets: list[Key] | None = None, attempted_query: bool = False,
) -> InvestigationPlanV4:
    """Account for a partial round even when a query failed before producing a sealed receipt."""
    used = plan.consumed
    rounds = used.rounds_used + int(bool(calls) or attempted_query)
    steps = _llm_steps(plan, calls, targets or [h.hypothesis_id for h in plan.hypotheses],
                       executed=True, round_number=rounds)
    consumed = BudgetConsumption(
        rounds_used=rounds, model_calls_used=used.model_calls_used + len(calls),
        queries_used=used.queries_used + int(attempted_query), rows_read=used.rows_read, wall_ms=meter.wall_ms,
    )
    # Ending the autonomous run need not end the investigation. Preserve the
    # V4 planner's decision, including a remaining deterministic probe after
    # an inconclusive read or the last authorized model call.
    stopped = _seal(plan, steps=plan.steps + steps, consumed=consumed)
    resumable = isinstance(planner, InvestigationPlannerV4) and planner.select_next_action(stopped) is not None
    if not stopped.stopping_reason and not resumable:
        stopped = _seal(stopped, stopping_reason=reason, stopping_explanation=explanation)
    stopped = _charge_final_seal(stopped, meter)
    if not meter.remaining and (stopped.stopping_reason != "budget_exhausted"
                                or consumed.wall_ms < meter.budget.max_wall_ms):
        return _seal(stopped, consumed=consumed.model_copy(update={"wall_ms": meter.budget.max_wall_ms}),
                     stopping_reason="budget_exhausted", stopping_explanation="调查已达时间上限。")
    return stopped


def _expired_probe(
    plan: InvestigationPlanV4, meter: _Meter, calls: list[Json], target: EvidencePrediction, result: LogProbeResult,
) -> InvestigationPlanV4:
    """Keep the verified read and its cost, without adopting a decision completed after the deadline."""
    used = plan.consumed
    number = used.rounds_used + 1
    targets = [target.hypothesis_id]
    steps = plan.steps + _llm_steps(plan, calls, targets, executed=True, round_number=number)
    fields = dict(
        step_index=len(steps), round_number=number, action_kind="log_probe", target_hypothesis_ids=targets,
        discriminating_prediction_ids=[target.prediction_id], executed=True, probe_result_id=result.probe_id,
        outcome_summary="已取得日志回执，调查时限内未能完成判定。",
    )
    steps.append(InvestigationStep(**fields, step_digest=digest([fields, result.receipt_digest])))
    consumed = BudgetConsumption(
        rounds_used=number, model_calls_used=meter.initial_calls + len(meter.receipts), queries_used=used.queries_used + 1,
        rows_read=used.rows_read + result.coverage_proof.scanned_rows, wall_ms=meter.budget.max_wall_ms,
    )
    return _seal(plan, steps=steps, probes=plan.probes + [result], consumed=consumed,
                 plan_revision=plan.plan_revision + 1, parent_plan_revision=plan.plan_revision,
                 stopping_reason="budget_exhausted", stopping_explanation="调查已达时间上限。")


def _advance(
    plan: InvestigationPlanV4, planner: InvestigationPlanner, result: LogProbeResult, meter: _Meter,
    calls: list[Json], targets: list[Key],
) -> InvestigationPlanV4:
    # Reserve ordinals so the planner can sign its own log step at its final index.
    # Both kinds of step become executed in the same round, after the advance.
    used = plan.consumed
    number = used.rounds_used + 1
    pending = _llm_steps(plan, calls, targets, executed=False, round_number=number)
    prepared = _seal(plan, steps=plan.steps + pending) if pending else plan
    meter.check_deadline()
    advanced = planner.advance(prepared, probe_result=result)
    meter.check_deadline()
    advanced = InvestigationPlanV4.model_validate(advanced.wire())
    meter.check_deadline()
    _check_redirects(advanced)
    require(advanced.budget == plan.budget and advanced.investigation_id == plan.investigation_id
            and advanced.release_id == plan.release_id and advanced.subject == plan.subject
            and advanced.window_start == plan.window_start and advanced.window_end == plan.window_end
            and advanced.known_at == plan.known_at and advanced.probes == plan.probes + [result]
            and advanced.redirects[:len(plan.redirects)] == plan.redirects
            and advanced.steps[:len(prepared.steps)] == prepared.steps
            and advanced.consumed.rounds_used == number,
            "investigation_invalid", "调查推进未按授权范围追加本轮日志回执。")
    executed = _llm_steps(plan, calls, targets, executed=True, round_number=number)
    consumed = BudgetConsumption(
        rounds_used=number, model_calls_used=used.model_calls_used + len(calls), queries_used=used.queries_used + 1,
        rows_read=used.rows_read + result.coverage_proof.scanned_rows, wall_ms=meter.wall_ms,
    )
    return _seal(advanced, consumed=consumed, steps=plan.steps + executed + advanced.steps[len(prepared.steps):])


def _validate_probe(
    result: LogProbeResult, plan: InvestigationPlanV4, binding: LogSourceBinding, row_budget: int,
    connector: LogEvidenceConnector,
) -> LogProbeResult:
    result = LogProbeResult.model_validate(result.wire())
    cp = result.coverage_proof
    require(result.binding_id == binding.binding_id and result.subject == plan.subject
            and cp.source_id == binding.source_id and cp.source_origin_id == binding.source_origin_id
            and cp.independent_of_fact_sources == binding.independent_of_fact_sources
            and cp.late_minutes == binding.late_minutes and cp.window_start == plan.window_start
            and cp.window_end == plan.window_end and cp.known_at == plan.known_at
            and cp.scanned_rows <= row_budget and connector.verify_coverage(cp),
            "investigation_invalid", "日志回执与授权范围、剩余行数或覆盖证明不符。")
    return result


class AutonomousInvestigationAgent:
    """One investigation per agent. A stateless transport can be shared across agents.

    Seed a fresh plan with the returned hypotheses and zero consumption, then pass it to
    run_autonomous_loop on this instance. Seed attempts are charged in the first probe round.
    The frozen plan has no trace field. Read agent_trace separately for scrubbed receipts.
    """

    def __init__(self, client: DualModelInvestigationClient | None = None, *, prioritize_with_model: bool = True):
        self.client = client
        self.prioritize_with_model = prioritize_with_model
        self._meter: _Meter | None = None
        self._seed: tuple[prompts.AnomalySummary, str] | None = None
        self._proposal_status = "not_requested"

    @property
    def agent_trace(self) -> Json:
        return {"model_call_receipts": deepcopy(self._meter.receipts) if self._meter else [],
                "proposal_status": self._proposal_status}

    async def propose_initial_hypotheses(
        self, *, anomaly: prompts.AnomalySummary | Json, release_id: str,
        bindings: dict[Key, LogSourceBinding], budget: InvestigationBudget,
    ) -> list[HypothesisInstance]:
        """An empty list signals that the host needs independently authorized seed hypotheses."""
        require(self._meter is None, "investigation_invalid", "本调查已开始。")
        meter = self._meter = _Meter(budget, BudgetConsumption())
        bindings = _authorized_bindings(bindings)
        summary = prompts.AnomalySummary.model_validate(anomaly).model_copy(deep=True)
        items = None
        if not meter.calls_left:
            self._proposal_status = "budget_exhausted"
        elif not self.client or not bindings:
            self._proposal_status = "evidence_unavailable"
        else:
            try:
                prompt = prompts.propose_hypotheses(summary, bindings, budget.max_hypotheses)
            except ValueError:
                self._proposal_status = "unsafe_context"
            else:
                items = await self.client.request(
                    prompt, meter=meter, bindings=bindings,
                    validate=lambda args: _hypotheses(args, summary, release_id, bindings),
                )
                if items and meter.remaining:
                    self._proposal_status = "accepted"
                elif not meter.remaining or not meter.calls_left:
                    items = None
                    self._proposal_status = "budget_exhausted"
                elif not meter.receipts:
                    self._proposal_status = "unsafe_context"
                elif meter.receipts[-1]["status"] in ("timeout", "transport_error"):
                    self._proposal_status = meter.receipts[-1]["status"]
                else:
                    self._proposal_status = "invalid_proposal"
        self._seed = summary, release_id
        return items or []

    def _start(self, plan: InvestigationPlanV4, started: float) -> _Meter:
        if self._meter is None:
            self._meter = _Meter(plan.budget, plan.consumed, started=started)
        else:
            require(self._seed is not None, "investigation_invalid", "本调查已运行。")
            summary, release_id = self._seed
            require(plan.budget == self._meter.budget and plan.consumed == BudgetConsumption()
                    and plan.release_id == release_id and plan.subject == summary.subject
                    and plan.window_start == summary.window_start and plan.window_end == summary.window_end
                    and not plan.stopping_reason,
                    "investigation_invalid", "初始计划与提案所用调查范围或预算不一致。")
            self._seed = None
        return self._meter

    async def _choose(
        self, plan: InvestigationPlanV4, bindings: dict[Key, LogSourceBinding],
        menu: list[EvidencePrediction], meter: _Meter,
    ) -> EvidencePrediction:
        if self.client and self.prioritize_with_model:
            try:
                prompt = prompts.choose_next_step(plan, bindings, predictions=menu)
            except ValueError:
                return menu[0]
            by_id = {p.prediction_id: p for p in menu}
            selected = await self.client.request(
                prompt, meter=meter, bindings=bindings, validate=lambda args: by_id[args["prediction_id"]],
            )
            if selected:
                return selected
        # A failed optional ranking cannot expand the planner's menu.
        return menu[0]

    async def _amend(
        self, plan: InvestigationPlanV4, bindings: dict[Key, LogSourceBinding], meter: _Meter,
    ) -> InvestigationPlanV4:
        # A sealed supported defect already carries the planner's selective pause and
        # cited draft. The model may refine only the public rule within that draft.
        if plan.stopping_reason is None:
            plan = _seal(plan, stopping_reason="definition_amendment_required",
                         stopping_explanation="定义缺陷已获证据支持，相关声明已暂停，修订草案待审核。")
        for i, draft in enumerate(plan.amendment_proposals):
            if not self.client or not meter.calls_left or not meter.remaining or not plan.consumed.rounds_used:
                break
            if draft.status != "draft_proposal":
                continue
            try:
                prompt = prompts.choose_next_step(plan, bindings, proposal=draft)
            except ValueError:
                continue
            pause = next(x for x in plan.claim_pauses if x.pause_id == draft.pause_id)

            def validate(args: Json) -> ModelingAmendmentProposal:
                patch = args["proposed_patch"]
                if len(patch["replacement_rule"].strip()) < 4:
                    raise ValueError("Empty rule")
                cited = [r for r in draft.counterexample_refs if r.ref_id == args["counterexample_ref_id"]]
                return ModelingAmendmentProposal.model_validate({
                    **draft.wire(), "proposed_patch": {**draft.proposed_patch, **patch}, "counterexample_refs": cited,
                })

            start = len(meter.receipts)
            proposal = await self.client.request(prompt, meter=meter, bindings=bindings, validate=validate)
            steps = plan.steps + _llm_steps(plan, meter.receipts[start:], [pause.defect_hypothesis_id],
                                           executed=True, round_number=plan.consumed.rounds_used)
            consumed = plan.consumed.model_copy(update={
                "wall_ms": meter.wall_ms, "model_calls_used": meter.initial_calls + len(meter.receipts),
            })
            if proposal is not None and meter.remaining:
                proposals = list(plan.amendment_proposals)
                proposals[i] = proposal
                refined = _seal(plan, steps=steps, consumed=consumed, amendment_proposals=proposals)
                refined = _charge_final_seal(refined, meter)
                if meter.remaining:
                    plan = refined
                    continue
            # Charge failed or late attempts against the last in-budget draft.
            plan = _seal(plan, steps=steps, consumed=consumed.model_copy(update={"wall_ms": meter.wall_ms}))
        return plan

    async def run_autonomous_loop(
        self, initial_plan: InvestigationPlanV4, *, bindings: dict[Key, LogSourceBinding],
        connector: LogEvidenceConnector, planner: InvestigationPlanner,
    ) -> InvestigationPlanV4:
        started = asyncio.get_running_loop().time()
        plan = InvestigationPlanV4.model_validate(initial_plan.wire())
        meter = self._start(plan, started)
        if plan.stopping_reason is None:
            _check_redirects(plan)
        bindings = _authorized_bindings(bindings)
        budget = meter.budget
        first_call = 0
        while plan.stopping_reason is None:
            if any(h.is_definition_defect and h.status == "supported" for h in plan.hypotheses):
                return await self._amend(plan, bindings, meter)
            used = plan.consumed
            if (used.rounds_used >= budget.max_rounds or used.queries_used >= budget.max_queries
                    or used.rows_read >= budget.max_rows or not meter.remaining
                    or (self.client and self.prioritize_with_model and not meter.calls_left)):
                return _stop(planner, plan, meter, meter.receipts[first_call:], "budget_exhausted", "调查预算不足以继续。")
            step = planner.select_next_action(plan)
            menu = _menu(plan, step, bindings)
            if not meter.remaining:
                return _stop(planner, plan, meter, meter.receipts[first_call:], "budget_exhausted", "调查已达时间上限。")
            if not menu:
                return _stop(planner, plan, meter, meter.receipts[first_call:], "evidence_unavailable", "无可执行的授权预测。")
            target = await self._choose(plan, bindings, menu, meter)
            targets = [target.hypothesis_id]
            calls = meter.receipts[first_call:]
            first_call = len(meter.receipts)
            if not meter.remaining:
                return _stop(planner, plan, meter, calls, "budget_exhausted", "调查已达时间上限。", targets=targets)

            binding = bindings[target.log_binding_id]
            row_budget = budget.max_rows - used.rows_read
            try:
                async with asyncio.timeout_at(meter.deadline):
                    result = await connector.probe(
                        binding, subject=plan.subject, window_start=plan.window_start, window_end=plan.window_end,
                        known_at=plan.known_at, row_budget=row_budget,
                    )
            except (TimeoutError, OSError):
                reason = "budget_exhausted" if not meter.remaining else "evidence_unavailable"
                return _stop(planner, plan, meter, calls, reason, "日志探测未能在预算内取得回执。",
                             targets=targets, attempted_query=True)

            result = _validate_probe(result, plan, binding, row_budget, connector)
            try:
                # asyncio.timeout_at cannot interrupt validation, planning or sealing.
                meter.check_deadline()
                advanced = _advance(plan, planner, result, meter, calls, targets)
                meter.check_deadline()
                if not result.events and not result.coverage_proof.absent_refutation_allowed:
                    active = next(h for h in advanced.hypotheses if h.hypothesis_id == target.hypothesis_id)
                    prediction = next(p for p in active.predictions if p.prediction_id == target.prediction_id)
                    require(active.status == "active" and prediction.direction == "unobserved"
                            and advanced.redirects == plan.redirects,
                            "investigation_invalid", "缺少闭环覆盖，不得因空结果证伪或改向。")
                    advanced = _stop(planner, advanced, meter, [], "evidence_unavailable",
                                     "覆盖条件未闭合，未见事件不能证伪或确认预测。")
                    meter.check_deadline()
                    return advanced
                if advanced.stopping_reason is not None:
                    advanced = _charge_final_seal(advanced, meter)
                meter.check_deadline()
            except _DeadlineElapsed:
                return _expired_probe(plan, meter, calls, target, result)
            # The supported defect, selective pause and cited draft are now sealed.
            # Optional refinement cannot roll the investigation back to the previous round.
            if advanced.stopping_reason == "definition_amendment_required":
                return await self._amend(advanced, bindings, meter)
            plan = advanced
        return plan
