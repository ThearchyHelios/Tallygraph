"""Offline HTTP and frozen-port tests for the Phase 4 autonomous investigation runner."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from app.tally.contracts import Refusal, digest
from app.tally.host.investigate_agent import AutonomousInvestigationAgent, DualModelInvestigationClient
from app.tally.v2_contracts.phase4_investigation import (
    BudgetConsumption,
    ClaimPauseNotice,
    EvidencePrediction,
    EvidenceRef,
    HypothesisInstance,
    InvestigationAgentRunner,
    InvestigationBudget,
    InvestigationPlanner,
    InvestigationPlanV4,
    InvestigationRedirect,
    InvestigationStep,
    LogCoverageProof,
    LogEventMatch,
    LogEvidenceConnector,
    LogProbeResult,
    LogSourceBinding,
    ModelingAmendmentProposal,
    compute_log_coverage_digest,
    compute_log_probe_digest,
    seal_investigation_plan,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(days=1)
KNOWN = END + timedelta(hours=2)
DEEPSEEK = "deepseek-v4.1-flash-1214"
QWEN = "qwen/qwen4-35b-a3b"
KEY = uuid4().hex
PRIVATE = ("raw_table", "secret_col", "private_source", "stream_origin", "private_snapshot", "private_event")
ANOMALY = dict(metric_name="Count", subject="unit-1", window_start=START, window_end=END,
               delta=-41.25, public_labels=["check data quality", "check definition"])


def bindings():
    return {f"log_{i}": LogSourceBinding(
        binding_id=f"log_{i}", source_id=f"private_source_{i}", source_origin_id=f"stream_origin_{i}",
        table="raw_table", event_id_column="secret_col", subject_column="private_subject",
        status_column="private_status", event_start_column="private_start", event_end_column="private_end",
        known_at_column="private_cutoff", revision_column="private_version", cancelled_column="private_void",
        support_statuses=[f"hit_{i}"], refute_statuses=[f"reject_{i}"], late_minutes=60,
        snapshot_id="private_snapshot", obligation_attested=True, visibility_attested=True,
        detection_capability_attested=True,
    ) for i in ("A", "B")}


def proposals(*, defect=False, count=2):
    return {"hypotheses": [
        dict(hypothesis_id=f"H_{i}", label=f"Candidate {i}", proposition=f"Signal {i} appears in the interval.",
             origin=("definition_defect" if defect else "data_quality") if i == "A" else "llm_proposed",
             predictions=[dict(prediction_id=f"P_{i}", target_role="signal", log_binding_id=f"log_{i}",
                               expected_outcome="present", discriminates_against=[f"H_{other}"] if count > 1 else [])])
        for i, other in [("A", "B"), ("B", "A")][:count]
    ]}


def initial(budget, hypotheses=None, **consumed):
    if hypotheses is None:
        hypotheses = [
            HypothesisInstance(
                hypothesis_id=f"H_{i}", label=f"Candidate {i}", proposition=f"Signal {i} appears.",
                subject="unit-1", metric_release_id="rel", origin="driver_edge", alternative_hypothesis_ids=[other],
                predictions=[EvidencePrediction(
                    prediction_id=f"P_{i}", hypothesis_id=f"H_{i}", subject="unit-1", target_role="signal",
                    window_start=START, window_end=END, expected_outcome="present", log_binding_id=f"log_{i}",
                    discriminates_against=[other],
                )],
            ) for i, other in [("A", "H_B"), ("B", "H_A")]
        ]
    return seal_investigation_plan(dict(
        investigation_id="inv", plan_revision=1, anchor_record_id="anchor", release_id="rel", subject="unit-1",
        window_start=START, window_end=END, known_at=KNOWN, budget=budget,
        consumed=BudgetConsumption(**consumed), hypotheses=hypotheses,
    ))


class Connector:
    def __init__(self, *, first=(), closed=True):
        self.roles = {"log_A": first, "log_B": ("support",)}
        self.closed = closed
        self.calls = []

    def verify_coverage(self, proof):
        return LogCoverageProof.model_validate(proof.wire()) == proof

    async def probe(self, binding, *, subject, window_start, window_end, known_at, row_budget):
        assert (subject, window_start, window_end, known_at) == ("unit-1", START, END, KNOWN)
        key = binding.binding_id
        self.calls.append((key, row_budget))
        assert binding == bindings()[key] and row_budget > 0
        origin = dict(binding_id=key, source_id=binding.source_id, source_origin_id=binding.source_origin_id)
        roles = self.roles[key]
        events = [
            LogEventMatch(
                **origin, event_id=f"private_event_{n}", stream_digest=digest([key, n]),
                subject=subject, role=role, status=getattr(binding, role + "_statuses")[0],
                start_utc=START, end_utc=END, known_at_utc=END, coordinate=("private_coord", n),
            ) for n, role in enumerate(roles)
        ]
        coverage = dict(
            **origin, proof_id=f"cp_{key}", independent_of_fact_sources=binding.independent_of_fact_sources,
            window_start=START, window_end=END, known_at=KNOWN, late_minutes=binding.late_minutes,
            watermark_utc=KNOWN if self.closed else None, obligation_proven=True, visibility_proven=True,
            closed_watermark_proven=self.closed, detection_capability_proven=True, absent_refutation_allowed=self.closed,
            scanned_rows=min(row_budget, max(3, len(events))), matched_events=len(events),
            support_events=roles.count("support"),
            refute_events=roles.count("refute"), truncated=False, statement_digest=digest(["statement", key]),
        )
        proof = LogCoverageProof(**coverage, proof_digest=compute_log_coverage_digest(**coverage),
                                 gaps=[] if self.closed else ["missing watermark"])
        body = dict(probe_id=f"probe_{key}", binding_id=key, subject=subject, coverage_proof=proof, events=events,
                    support_count=proof.support_events, refute_count=proof.refute_events, overlap_minutes=None)
        return LogProbeResult(**body, receipt_digest=compute_log_probe_digest(**body))


class Planner:
    """Small evidence reducer. It has no model client, probe access, or built-in round schedule."""

    def __init__(self, *, offer_all=False):
        self.offer_all = offer_all

    def select_next_action(self, plan):
        candidates = [h for h in plan.hypotheses if h.status == "active"]
        if not candidates:
            return None
        targets = list(reversed(candidates)) if self.offer_all else candidates[:1]
        return InvestigationStep(
            step_index=len(plan.steps), round_number=plan.consumed.rounds_used + 1, action_kind="log_probe",
            target_hypothesis_ids=[h.hypothesis_id for h in targets], expected_discriminating_pairs=1,
            discriminating_prediction_ids=[h.predictions[0].prediction_id for h in targets],
            step_digest=digest([plan.envelope_digest, "select"]),
        )

    def advance(self, plan, *, probe_result=None, evidence_refs=None, material_update=None):
        assert evidence_refs is material_update is None
        result = probe_result
        proof = result.coverage_proof
        step = self.select_next_action(plan)
        h = next(h for h in plan.hypotheses if h.predictions[0].log_binding_id == result.binding_id)
        assert h.hypothesis_id in step.target_hypothesis_ids
        pred = h.predictions[0]

        def cite(direction):
            return EvidenceRef(
                ref_id=f"{direction}_{h.hypothesis_id}", kind="log_probe", record_id=result.probe_id,
                source_origin_id=proof.source_origin_id, independent_of_fact_sources=proof.independent_of_fact_sources,
                evidence_digest=result.receipt_digest, captured_at=plan.known_at,
            )

        support = [cite("support")] if result.support_count else []
        refute = [cite("refute")] if result.refute_count else []
        if support:
            direction = "conflicted" if refute else "supported"
        else:
            direction = "refuted" if refute or proof.absent_refutation_allowed else "unobserved"
        status = "active" if direction == "unobserved" else direction
        prediction = EvidencePrediction.model_validate({
            **pred.wire(), "direction": direction, "coverage_proof": proof, "support_refs": support,
            "refute_refs": refute, "distinct_independent_origins": int(bool(support or refute)),
        })
        hypotheses = [item if item != h else HypothesisInstance.model_validate({
            **item.wire(), "status": status, "predictions": [prediction],
        }) for item in plan.hypotheses]
        step = InvestigationStep.model_validate({
            **step.wire(), "executed": True, "probe_result_id": result.probe_id,
            "target_hypothesis_ids": [h.hypothesis_id], "discriminating_prediction_ids": [pred.prediction_id],
            "step_digest": digest([step.step_index, result.receipt_digest]),
        })
        redirects = list(plan.redirects)
        alternatives = [item for item in hypotheses if item.status == "active" and item != h]
        stop = None
        amendments = {}
        if status in ("refuted", "conflicted") and alternatives:
            redirects.append(InvestigationRedirect(
                redirect_id=f"redirect_{h.hypothesis_id}", at_round=step.round_number,
                from_hypothesis_id=h.hypothesis_id, to_hypothesis_id=alternatives[0].hypothesis_id,
                trigger_prediction_id=pred.prediction_id, trigger_evidence_direction=direction,
                trigger_coverage_proof_id=None if refute else proof.proof_id, trigger_evidence_refs=support + refute,
                reason="Test remaining explanation.", redirect_digest=digest([direction, step.step_digest]),
            ))
        elif status == "supported" and h.is_definition_defect:
            stop = "definition_amendment_required"
            pause = ClaimPauseNotice(
                pause_id="pause", investigation_id=plan.investigation_id, release_id=plan.release_id,
                defect_hypothesis_id=h.hypothesis_id, affected_record_ids=[plan.anchor_record_id],
                affected_claim_ids=["dependent"], preserved_record_ids=["unaffected"], counterexample_refs=support,
                reason="Definition check failed.",
            )
            draft = ModelingAmendmentProposal(
                proposal_id="draft", investigation_id=plan.investigation_id, source_release_id=plan.release_id,
                target_object_id="private_object", pause_id=pause.pause_id, defect_kind="role_mapping",
                original_rule_ref="private_rule", proposed_patch={"review_role": pred.target_role},
                counterexample_refs=support, estimated_impact_summary="Review dependent claims.",
            )
            amendments = dict(claim_pauses=[pause], amendment_proposals=[draft])
        elif any(x.status == "conflicted" for x in hypotheses):
            stop = "conflict_requires_review"
        elif status == "supported":
            stop = "confirmed"
        elif status == "refuted":
            stop = "refuted"
        consumed = BudgetConsumption(
            rounds_used=step.round_number, model_calls_used=plan.consumed.model_calls_used,
            queries_used=plan.consumed.queries_used + 1, rows_read=plan.consumed.rows_read + proof.scanned_rows,
            wall_ms=plan.consumed.wall_ms,
        )
        return seal_investigation_plan({
            **plan.wire(), "plan_revision": plan.plan_revision + 1, "parent_plan_revision": plan.plan_revision,
            "steps": plan.steps + [step], "hypotheses": hypotheses, "probes": plan.probes + [result],
            "redirects": redirects, "consumed": consumed, "stopping_reason": stop,
            "stopping_explanation": stop or "", **amendments,
        })


def gateway(*answers, model=DEEPSEEK, hint="none", content=False):
    requests = []
    queue = iter(answers)
    local = model == QWEN
    url = "http://127.0.0.1:1234/v1" if local else "https://model.invalid/v1"

    async def intercept(request):
        assert request.method == "POST" and str(request.url) == url + "/chat/completions"
        if local:
            assert "authorization" not in request.headers
        else:
            assert request.headers["authorization"] == "Bearer " + KEY
        payload = json.loads(request.content)
        raw = request.content.decode().casefold()
        assert not any(text in raw for text in (*PRIVATE, KEY, "authorization", "private_rule", "private_object"))
        assert payload["model"] == model
        json_body = "tools" not in payload
        if json_body:
            assert local and requests and not {"parallel_tool_calls", "tool_choice", "response_format"} & payload.keys()
            function = next(p["tools"][0]["function"] for p in reversed(requests) if "tools" in p)
            instruction, schema = payload["messages"][0]["content"].rsplit("\nSchema: ", 1)
            assert "[TOOL_REQUEST]" not in instruction and "tool_calls" not in instruction
            assert json.loads(schema) == function["parameters"]
        else:
            assert payload["parallel_tool_calls"] is False and len(payload["tools"]) == 1
            function = payload["tools"][0]["function"]
            if payload["tool_choice"] != "required":
                assert requests and payload["tool_choice"] == {
                    "type": "function", "function": {"name": function["name"]},
                }
        assert not {"thinking", "reasoning_effort", "chat_template_kwargs"} & payload.keys()
        if hint == "none":
            assert "enable_thinking" not in payload
        else:
            assert payload["enable_thinking"] is False
        assert function["strict"] is False and function["parameters"]["additionalProperties"] is False
        Draft202012Validator.check_schema(function["parameters"])
        requests.append(payload)
        answer = next(queue)
        if callable(answer):
            return await answer(request)
        arguments = answer if isinstance(answer, str) else json.dumps(answer)
        message = dict(role="assistant", content=arguments if content or json_body else " \n ")
        if not (content or json_body):
            message["tool_calls"] = [dict(
                index=0, type="function", id="call_" + KEY,
                function=dict(name=function["name"], arguments=arguments),
            )]
        if hint == "enable_thinking":
            message["reasoning_content"] = "Authorization: Bearer " + KEY + " raw_table secret_col"
        return httpx.Response(200, json={
            "model": model, "id": "chatcmpl-1", "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": "stop" if content or json_body else "tool_calls"}],
            "usage": {"prompt_tokens": 110, "completion_tokens": 45, "total_tokens": 155},
        })

    provider = SimpleNamespace(
        enabled=True, base_url=url, default_model=model, kind="openai_compatible",
        extra={"reasoning_hint": hint}, api_key="" if local else KEY,
    )
    client = DualModelInvestigationClient.from_provider(provider, transport=httpx.MockTransport(intercept))
    return AutonomousInvestigationAgent(client), requests


async def seed(agent, budget, *, anomaly=ANOMALY):
    return await agent.propose_initial_hypotheses(
        anomaly=anomaly, release_id="rel", bindings=bindings(), budget=budget,
    )


async def run(agent, plan, connector, *, planner=None, authorized=None):
    planner = planner or Planner()
    assert isinstance(planner, InvestigationPlanner) and isinstance(connector, LogEvidenceConnector)
    assert isinstance(agent, InvestigationAgentRunner)
    prior = plan.wire()
    result = await agent.run_autonomous_loop(
        plan, bindings=bindings() if authorized is None else authorized, connector=connector, planner=planner,
    )
    assert InvestigationPlanV4.model_validate(result.wire()) == result
    assert plan.wire() == prior
    public = json.dumps([agent.agent_trace, result.wire()]).casefold()
    assert all(text not in public for text in (KEY, "authorization", "bearer ", "raw_table", "secret_col"))
    assert result.consumed.wall_ms <= plan.budget.max_wall_ms
    return result


SELECT_A = {"prediction_id": "P_A"}
SELECT_B = {"prediction_id": "P_B"}


@pytest.mark.parametrize("model,hint,content", [
    (DEEPSEEK, "enable_thinking", False), (DEEPSEEK, "none", False),
    (QWEN, "none", False), (QWEN, "none", True),
])
async def test_dual_model_closed_absence_redirect_then_confirm(model, hint, content):
    agent, requests = gateway(proposals(), SELECT_A, SELECT_B, model=model, hint=hint, content=content)
    budget = InvestigationBudget(max_model_calls=3, max_queries=2, max_rows=8, max_rounds=2)
    hypotheses = await seed(agent, budget)
    assert [h.origin for h in hypotheses] == ["data_quality", "llm_proposed"]
    assert all(h.predictions[0].direction == "unobserved" for h in hypotheses)
    connector = Connector()
    result = await run(agent, initial(budget, hypotheses), connector, planner=Planner(offer_all=True))
    assert [r["tools"][0]["function"]["name"] for r in requests] == [
        "propose_hypotheses", "choose_next_step", "choose_next_step",
    ]
    for request in requests:
        function = request["tools"][0]["function"]["name"]
        system = request["messages"][0]["content"]
        assert "native tool_calls" in system
        assert ('[TOOL_REQUEST]{"name":"' + function + '"' in system) == (model == QWEN)
    proposal, first, second = [json.loads(r["messages"][1]["content"]) for r in requests]
    assert proposal["anomaly"]["delta"] == -41.25
    assert proposal["anomaly"]["public_labels"] == ANOMALY["public_labels"]
    assert set(proposal["bindings"][0]) == {
        "binding_id", "support_statuses", "refute_statuses", "window_statuses", "response_statuses",
        "late_minutes", "independent_of_fact_sources",
    }
    # Planner offered B first. Model ranks A first, then sees its actual refutation.
    assert [p["prediction_id"] for p in first["menu"]] == ["P_B", "P_A"]
    assert second["observations"] == [{"hypothesis_id": "H_A", "status": "refuted", "direction": "refuted"}]
    assert [p["prediction_id"] for p in second["menu"]] == ["P_B"]
    assert connector.calls == [("log_A", 8), ("log_B", 5)]
    assert [h.status for h in result.hypotheses] == ["refuted", "supported"]
    assert result.stopping_reason == "confirmed"
    redirect, = result.redirects
    assert (redirect.at_round, redirect.from_hypothesis_id, redirect.to_hypothesis_id) == (1, "H_A", "H_B")
    assert redirect.trigger_coverage_proof_id == result.probes[0].coverage_proof.proof_id
    assert result.probes[0].coverage_proof.absent_refutation_allowed
    assert [(s.round_number, s.action_kind) for s in result.steps] == [
        (1, "llm_propose"), (1, "llm_propose"), (1, "log_probe"), (2, "llm_propose"), (2, "log_probe"),
    ]
    assert all(s.executed for s in result.steps)
    assert result.consumed == BudgetConsumption(rounds_used=2, model_calls_used=3, queries_used=2,
                                                rows_read=6, wall_ms=result.consumed.wall_ms)
    receipts = agent.agent_trace["model_call_receipts"]
    assert len(receipts) == 3 and all(r["status"] == "ok" and r["http_status"] == 200 for r in receipts)
    assert all(r["has_reasoning"] == (hint == "enable_thinking") for r in receipts)
    assert all(r["channel"] == ("content" if content else "tool_calls") for r in receipts)
    assert result.causal_boundary.unknown_mechanisms_retained
    assert not result.causal_boundary.overlap_minutes_converted_to_share


async def test_uncovered_absence_stays_unobserved_and_does_not_redirect():
    agent, _ = gateway(SELECT_A)
    connector = Connector(closed=False)
    result = await run(agent, initial(InvestigationBudget()), connector)
    pred = result.hypotheses[0].predictions[0]
    assert result.hypotheses[0].status == "active" and pred.direction == "unobserved"
    assert not pred.coverage_proof.absent_refutation_allowed and pred.coverage_proof.gaps
    assert result.stopping_reason == "evidence_unavailable" and not result.redirects
    assert len(connector.calls) == result.consumed.rounds_used == 1


async def test_conflict_redirect_retains_both_directions_even_after_support():
    agent, _ = gateway(SELECT_A, SELECT_B)
    connector = Connector(first=("support", "refute"))
    result = await run(agent, initial(InvestigationBudget()), connector)
    assert [h.status for h in result.hypotheses] == ["conflicted", "supported"]
    assert result.stopping_reason == "conflict_requires_review"
    assert result.redirects[0].trigger_evidence_direction == "conflicted"
    assert len(result.redirects[0].trigger_evidence_refs) == 2
    assert result.hypotheses[0].predictions[0].distinct_independent_origins == 1
    assert len(connector.calls) == 2


async def test_supported_redirect_is_refused_before_another_query():
    class SupportRedirectPlanner(Planner):
        def advance(self, plan, **kwargs):
            advanced = super().advance(plan, **kwargs)
            if kwargs["probe_result"].binding_id != "log_A":
                return advanced
            prediction = advanced.hypotheses[0].predictions[0]
            redirect = InvestigationRedirect(
                redirect_id="support_redirect", at_round=1, from_hypothesis_id="H_A", to_hypothesis_id="H_B",
                trigger_prediction_id="P_A", trigger_evidence_direction="supported",
                trigger_evidence_refs=prediction.support_refs, reason="Switch on support.",
                redirect_digest=digest(["support", prediction.prediction_id]),
            )
            # This is contract-valid evidence, but not permission for an autonomous pivot.
            return seal_investigation_plan({
                **advanced.wire(), "redirects": [redirect], "stopping_reason": None, "stopping_explanation": "",
            })

    agent, requests = gateway(SELECT_A, SELECT_B)
    connector = Connector(first=("support",), closed=False)
    with pytest.raises(Refusal) as exc:
        await run(agent, initial(InvestigationBudget()), connector, planner=SupportRedirectPlanner())
    assert exc.value.code == "investigation_invalid"
    assert connector.calls == [("log_A", 50_000)] and len(requests) == 1


async def test_explicit_refutation_can_redirect_without_closed_absence_coverage():
    connector = Connector(first=("refute",), closed=False)
    result = await run(AutonomousInvestigationAgent(), initial(InvestigationBudget()), connector)
    redirect, = result.redirects
    assert redirect.trigger_evidence_direction == "refuted" and redirect.trigger_evidence_refs
    assert not redirect.trigger_coverage_proof_id and result.stopping_reason == "confirmed"


@pytest.mark.parametrize("valid", [True, False])
async def test_supported_defect_pauses_only_dependents_and_requests_cited_draft(valid):
    patch = {"counterexample_ref_id": "support_H_A" if valid else "invented",
             "proposed_patch": {"defect_kind": "role_mapping", "replacement_rule": "Require a matching signal."}}
    agent, requests = gateway(proposals(defect=True), SELECT_A, patch, patch, hint="enable_thinking")
    budget = InvestigationBudget()
    hypotheses = await seed(agent, budget)
    result = await run(agent, initial(budget, hypotheses), Connector(first=("support",)))
    assert result.stopping_reason == "definition_amendment_required"
    assert result.hypotheses[0].is_definition_defect
    assert result.consumed.queries_used == result.consumed.rounds_used == 1
    assert result.consumed.model_calls_used == len(requests) == (3 if valid else 4)
    pause, = result.claim_pauses
    draft, = result.amendment_proposals
    assert pause.affected_record_ids == ["anchor"] and pause.affected_claim_ids == ["dependent"]
    assert pause.status == "paused" and pause.preserved_record_ids == ["unaffected"]
    assert draft.status == "draft_proposal" and draft.pause_id == pause.pause_id
    assert draft.counterexample_refs == pause.counterexample_refs == result.hypotheses[0].predictions[0].support_refs
    assert draft.proposed_patch == {"review_role": "signal", **(patch["proposed_patch"] if valid else {})}
    assert "counterexamples" in requests[-1]["messages"][1]["content"]
    assert result.steps[-1].action_kind == "llm_propose" and result.steps[-1].round_number == 1


@pytest.mark.parametrize("repair", [False, True], ids=["refinement", "repair"])
async def test_amendment_timeout_preserves_in_budget_defect_and_cited_draft(repair):
    async def slow(request):
        await asyncio.sleep(2)
        pytest.fail("The optional amendment call exceeded the investigation deadline")

    invalid = {"counterexample_ref_id": "unknown",
               "proposed_patch": {"defect_kind": "role_mapping", "replacement_rule": "Invalid citation."}}
    replies = [invalid, slow] if repair else [slow]
    agent, requests = gateway(proposals(defect=True), SELECT_A, *replies)
    budget = InvestigationBudget(max_wall_ms=1000, max_model_calls=3 + int(repair))
    hypotheses = await seed(agent, budget)
    connector = Connector(first=("support",))
    result = await run(agent, initial(budget, hypotheses), connector)

    assert result.stopping_reason == "definition_amendment_required"
    defect = result.hypotheses[0]
    assert defect.is_definition_defect and defect.status == "supported"
    pause, = result.claim_pauses
    draft, = result.amendment_proposals
    assert pause.defect_hypothesis_id == defect.hypothesis_id and pause.status == "paused"
    assert pause.affected_claim_ids == ["dependent"] and pause.preserved_record_ids == ["unaffected"]
    assert draft.pause_id == pause.pause_id and draft.status == "draft_proposal"
    assert draft.counterexample_refs == pause.counterexample_refs == defect.predictions[0].support_refs
    assert draft.proposed_patch == {"review_role": "signal"}
    assert result.consumed == BudgetConsumption(
        rounds_used=1, model_calls_used=budget.max_model_calls, queries_used=1, rows_read=3, wall_ms=1000,
    )
    receipts = agent.agent_trace["model_call_receipts"]
    assert len(requests) == len(receipts) == budget.max_model_calls
    assert receipts[-1]["repair"] is repair and receipts[-1]["status"] == "timeout"
    assert [s.action_kind for s in result.steps] == ["llm_propose", "llm_propose", "log_probe"] + [
        "llm_propose" for _ in replies
    ]
    assert all(s.executed and s.round_number == 1 for s in result.steps)
    assert InvestigationPlanV4.model_validate(result.wire()) == result


@pytest.mark.parametrize("limit", [
    {"max_rounds": 1}, {"max_model_calls": 1}, {"max_queries": 1}, {"max_rows": 3},
])
async def test_budget_stops_before_second_round_without_losing_first_probe(limit):
    agent, requests = gateway(SELECT_A)
    connector = Connector()
    budget = InvestigationBudget(**limit)
    result = await run(agent, initial(budget), connector)
    assert result.stopping_reason == "budget_exhausted"
    assert connector.calls == [("log_A", budget.max_rows)] and len(requests) == 1
    assert result.consumed == BudgetConsumption(
        rounds_used=1, model_calls_used=1, queries_used=1, rows_read=3, wall_ms=result.consumed.wall_ms,
    )
    assert result.hypotheses[0].status == "refuted" and result.hypotheses[1].status == "active"
    assert len(result.redirects) == 1


async def test_resume_respects_previous_charges_and_exact_remaining_rows():
    agent, requests = gateway(SELECT_A)
    budget = InvestigationBudget(max_queries=4, max_model_calls=3, max_rows=11)
    plan = initial(budget, rounds_used=2, model_calls_used=2, queries_used=3, rows_read=9, wall_ms=27)
    connector = Connector()
    result = await run(agent, plan, connector)
    assert result.stopping_reason == "budget_exhausted" and result.consumed.wall_ms >= 27
    assert connector.calls == [("log_A", 2)] and len(requests) == 1
    assert result.consumed == BudgetConsumption(
        rounds_used=3, model_calls_used=3, queries_used=4, rows_read=11, wall_ms=result.consumed.wall_ms,
    )


@pytest.mark.parametrize("wait_on", ["model", "probe"])
async def test_deadline_cancels_inflight_work_and_charges_only_attempts(wait_on):
    async def slow(request):
        await asyncio.sleep(10)
        pytest.fail("Request exceeded deadline")

    class DelayedConnector(Connector):
        async def probe(self, binding, **kwargs):
            self.calls.append(binding.binding_id)
            await asyncio.sleep(10)
            pytest.fail("Probe exceeded deadline")

    agent, requests = gateway(slow if wait_on == "model" else SELECT_A)
    connector = DelayedConnector()
    plan = initial(InvestigationBudget(max_wall_ms=1000), wall_ms=850)
    result = await run(agent, plan, connector)
    assert result.stopping_reason == "budget_exhausted" and not result.probes
    assert result.consumed == BudgetConsumption(
        rounds_used=1, model_calls_used=1, queries_used=int(wait_on == "probe"), rows_read=0, wall_ms=1000,
    )
    assert len(requests) == 1 and len(connector.calls) == int(wait_on == "probe")
    assert [s.action_kind for s in result.steps] == ["llm_propose"]


async def test_deadline_includes_validation_and_sealing_of_precomputed_large_second_probe():
    source = Connector()
    source.roles["log_B"] = ("support",) * 2_000
    large = await source.probe(bindings()["log_B"], subject="unit-1", window_start=START, window_end=END,
                               known_at=KNOWN, row_budget=49_997)

    class CachedConnector(Connector):
        async def probe(self, binding, **kwargs):
            if binding.binding_id == "log_B":
                self.calls.append((binding.binding_id, kwargs["row_budget"]))
                return large
            return await super().probe(binding, **kwargs)

    plan = initial(InvestigationBudget(max_wall_ms=1000), wall_ms=960)
    connector = CachedConnector()
    result = await run(AutonomousInvestigationAgent(), plan, connector)
    assert connector.calls == [("log_A", 50_000), ("log_B", 49_997)]
    assert result.stopping_reason == "budget_exhausted"
    assert result.consumed == BudgetConsumption(rounds_used=2, queries_used=2, rows_read=2003, wall_ms=1000)
    assert len(result.probes[-1].events) == 2_000


@pytest.mark.parametrize("first", [("support",), ()])
async def test_slow_synchronous_advance_cannot_confirm_or_start_a_new_round(first):
    class DelayedPlanner(Planner):
        def advance(self, plan, **kwargs):
            time.sleep(0.160)
            return super().advance(plan, **kwargs)

    plan = initial(InvestigationBudget(max_wall_ms=1000), wall_ms=920)
    connector = Connector(first=first)
    result = await run(AutonomousInvestigationAgent(), plan, connector, planner=DelayedPlanner())
    assert result.stopping_reason == "budget_exhausted"
    assert result.consumed == BudgetConsumption(rounds_used=1, queries_used=1, rows_read=3, wall_ms=1000)
    assert connector.calls == [("log_A", 50_000)]


@pytest.mark.parametrize("prior,reason", [(0, "confirmed"), (920, "budget_exhausted")])
async def test_final_seal_elapsed_time_is_charged_before_return(monkeypatch, prior, reason):
    delayed = False

    def seal(payload):
        nonlocal delayed
        result = seal_investigation_plan(payload)
        if result.stopping_reason == "confirmed" and not delayed:
            delayed = True
            time.sleep(0.160)
        return result

    monkeypatch.setattr("app.tally.host.investigate_agent.seal_investigation_plan", seal)
    plan = initial(InvestigationBudget(max_wall_ms=1000), wall_ms=prior)
    result = await run(AutonomousInvestigationAgent(), plan, Connector(first=("support",)))
    assert delayed and result.stopping_reason == reason
    assert min(1000, prior + 160) <= result.consumed.wall_ms <= 1000


async def test_expired_validation_keeps_read_without_starting_planner_advance():
    class SlowVerification(Connector):
        def verify_coverage(self, proof):
            time.sleep(0.160)
            return super().verify_coverage(proof)

    class NoAdvance(Planner):
        def advance(self, plan, **kwargs):
            pytest.fail("An expired round must not start a planner advance")

    plan = initial(InvestigationBudget(max_wall_ms=1000), wall_ms=920)
    result = await run(AutonomousInvestigationAgent(), plan, SlowVerification(), planner=NoAdvance())
    assert result.stopping_reason == "budget_exhausted" and result.consumed.wall_ms == 1000
    assert result.steps[-1].probe_result_id == result.probes[-1].probe_id
    assert result.hypotheses[0].status == "active" and not result.redirects


async def test_model_budget_zero_and_no_fabricated_seed():
    agent, requests = gateway()
    budget = InvestigationBudget(max_model_calls=0)
    assert await seed(agent, budget) == []
    connector = Connector()
    result = await run(agent, initial(budget), connector)
    assert not requests and not connector.calls and not result.steps
    assert result.stopping_reason == agent.agent_trace["proposal_status"] == "budget_exhausted"
    assert not result.consumed.rounds_used and not result.consumed.model_calls_used


async def test_max_hypotheses_rejects_whole_excess_set_and_repairs_once():
    agent, requests = gateway(proposals(), proposals(count=1), SELECT_A)
    budget = InvestigationBudget(max_hypotheses=1, max_model_calls=3)
    items = await seed(agent, budget)
    assert len(items) == 1
    result = await run(agent, initial(budget, items), Connector())
    assert len(result.hypotheses) == 1 and result.stopping_reason == "refuted"
    assert len(requests) == result.consumed.model_calls_used == 3
    assert [r["repair"] for r in agent.agent_trace["model_call_receipts"]] == [False, True, False]
    assert requests[0]["tools"][0]["function"]["parameters"]["properties"]["hypotheses"]["maxItems"] == 1


@pytest.mark.parametrize("limit,valid", [(2, True), (3, True), (6, False)])
async def test_qwen_framing_then_schema_repair_stays_inside_budget(limit, valid):
    async def xml(request):
        message = dict(role="assistant", content="<tool_call>private_event</tool_call>")
        return httpx.Response(200, json=dict(model=QWEN, choices=[dict(message=message, finish_reason="stop")]))

    invalid = proposals()
    predictions = invalid["hypotheses"][0]["predictions"]
    predictions[0]["target_role"] = "营业额"
    predictions.append(dict(predictions[0], prediction_id="P_repeat"))
    agent, requests = gateway(xml, invalid, proposals() if valid else invalid, model=QWEN)
    items = await seed(agent, InvestigationBudget(max_model_calls=limit))
    receipts = agent.agent_trace["model_call_receipts"]
    assert len(items) == (2 if valid and limit > 2 else 0)
    assert len(requests) == len(receipts) == min(3, limit)
    final = "ok" if valid else "schema_validation"
    assert [r["status"] for r in receipts] == ["json_syntax", "schema_validation", final][:limit]
    assert [r["repair"] for r in receipts] == [False, True, True][:limit]
    assert all(r["http_status"] == 200 for r in receipts)
    assert all(r["messages"][1] == requests[0]["messages"][1] for r in requests)
    assert "Invalid call format" in requests[1]["messages"][0]["content"]
    assert all("tools" not in r for r in requests[1:])
    if limit > 2:
        system = requests[2]["messages"][0]["content"]
        assert "hypotheses.0.predictions.0.target_role violates pattern" in system
        assert "metric_role" in system and "at most once" in system
    for token in ("private_event", "营业额", "P_repeat"):
        assert token not in json.dumps([requests, receipts], ensure_ascii=False)


async def dropped_tool_call(request):
    message = dict(role="assistant", content="", tool_calls=[])
    return httpx.Response(200, json=dict(model=QWEN, choices=[dict(message=message, finish_reason="stop")]))


def bare_competitor():
    invalid = proposals()
    invalid["hypotheses"][0]["predictions"][0]["discriminates_against"] = "H_B"
    return invalid


@pytest.mark.parametrize("limit", [2, 3, 6])
async def test_qwen_dropped_tool_after_schema_repair(limit):
    agent, requests = gateway(bare_competitor(), dropped_tool_call, proposals(), model=QWEN)
    items = await seed(agent, InvestigationBudget(max_model_calls=limit))
    receipts = agent.agent_trace["model_call_receipts"]
    assert len(items) == (2 if limit >= 3 else 0)
    assert [r["status"] for r in receipts] == ["schema_validation", "json_syntax", "ok"][:limit]
    assert [r["http_status"] for r in receipts] == [200, 200, 200][:limit]
    assert [r.get("tool_choice") for r in requests] == ["required", "required", None][:limit]
    assert requests[0]["tools"] == requests[1]["tools"]
    assert all('["hyp_b"]' in r["messages"][0]["content"] for r in requests)
    if limit >= 3:
        assert receipts[2]["channel"] == "content"


async def test_named_choice_after_framing_error_on_native_gateway():
    agent, requests = gateway("not JSON", proposals())
    assert len(await seed(agent, InvestigationBudget(max_model_calls=2))) == 2
    assert requests[1]["tool_choice"] == {"type": "function", "function": {"name": "propose_hypotheses"}}
    assert requests[1]["tools"] == requests[0]["tools"]


@pytest.mark.parametrize("problem", ["schema", "private", "duplicate"])
async def test_qwen_body_repair_retains_schema_public_and_hypothesis_checks(problem):
    bad = proposals()
    if problem == "schema":
        bad = bare_competitor()
    elif problem == "private":
        bad["hypotheses"][0]["label"] = bindings()["log_A"].table
    else:
        bad["hypotheses"][0]["predictions"][0]["prediction_id"] = "P_B"
    agent, requests = gateway(bare_competitor(), dropped_tool_call, bad, model=QWEN)
    assert await seed(agent, InvestigationBudget(max_model_calls=6)) == []
    assert len(requests) == 3 and "tools" not in requests[-1]
    assert agent.agent_trace["model_call_receipts"][-1]["status"] == "schema_validation"


@pytest.mark.parametrize("expire_at", ["validation", "admission"])
@pytest.mark.parametrize("schema_first", [False, True])
async def test_last_seed_repair_cannot_cross_wall_deadline(monkeypatch, expire_at, schema_first):
    errors = [bare_competitor(), dropped_tool_call]
    agent, requests = gateway(*(errors if schema_first else reversed(errors)), proposals(), model=QWEN)
    request = agent.client.request

    async def timed_request(prompt, *, meter, validate, **kwargs):
        # Advance only this investigation's clock, without sleeping or changing the event loop.
        late = SimpleNamespace(time=lambda: meter.deadline + 0.001)

        def timed_validate(args):
            result = validate(args)
            assert len(requests) == 3
            if expire_at == "validation":
                meter.loop = late
            return result

        result = await request(prompt, meter=meter, validate=timed_validate, **kwargs)
        if expire_at == "admission":
            assert result
            meter.loop = late
        else:
            assert result is None
        return result

    monkeypatch.setattr(agent.client, "request", timed_request)
    assert await seed(agent, InvestigationBudget(max_model_calls=6, max_wall_ms=1000)) == []
    assert agent.agent_trace["proposal_status"] == "budget_exhausted"
    receipts = agent.agent_trace["model_call_receipts"]
    assert [r["repair"] for r in receipts] == [False, True, True]
    assert [r["http_status"] for r in receipts] == [200, 200, 200]


@pytest.mark.parametrize("label", [
    "review_hit_B", "review_hit-B", "case_CobaltLineQuarantine846", "caseCobaltLineQuarantine846",
    "qa_RestrictedReversal928", "qaRestrictedReversal928", "status_OPEN", "review_Closed.",
    "traceAb123x", "traceABCDEFGHx", "复核_已撤回", "check_保留", "review_hidden_event",
    "hit_BCount", "hit_bcount", "reviewHit_B", "reviewhit_b", "reviewHitB", "hit-BCount", "openCheck", "isOpen",
    "状态OPEN待确认", "OPEN订单", "status_OpEn", "状态OPENCount", "isOPEN订单",
    "casecobaltlinequarantine846", "qarestrictedreversal928", "reviewhiddenevent", "P", "1", "01", "2026",
])
async def test_status_in_hypothesis_label_requires_public_repair(label):
    authorized = bindings()
    authorized["log_B"].refute_statuses.extend([
        "CobaltLineQuarantine846", "RestrictedReversal928", "OPEN", "Closed.", "AB123", "abcdefgh",
        "已撤回", "保留", "hidden-event", "P", "1", "01", "2026", "20260109",
    ])
    invalid, safe = proposals(), proposals()
    invalid["hypotheses"][0]["label"] = label
    safe["hypotheses"][0]["label"] = "Scope narrowed"
    safe["hypotheses"][1]["label"] = "Exhibit B"
    safe["hypotheses"][0]["proposition"] = "Check P_A for unit-1 and unit-01 on 2026-01-09."
    agent, requests = gateway(invalid, safe)
    items = await agent.propose_initial_hypotheses(
        anomaly=ANOMALY, release_id="rel", bindings=authorized, budget=InvestigationBudget(max_model_calls=2),
    )
    assert [h.label for h in items] == ["Scope narrowed", "Exhibit B"]
    assert len(requests) == 2
    assert [r["status"] for r in agent.agent_trace["model_call_receipts"]] == ["schema_validation", "ok"]


@pytest.mark.parametrize("issue", [
    "unknown_binding", "private_column", "private_table", "key", "invented_evidence",
    "same_predictions", "self_reference", "missing_competitor", "duplicate_id", "repeated_binding",
    "binding_label", "status_proposition",
])
async def test_invalid_proposal_never_replayed_or_accepted(issue):
    invalid = proposals()
    a, b = invalid["hypotheses"]
    pred = a["predictions"][0]
    if issue == "unknown_binding":
        pred["log_binding_id"] = "unapproved"
    elif issue == "private_column":
        a["proposition"] = "Read SECRET_COL before choosing."
    elif issue == "private_table":
        a["label"] = "from raw_table"
    elif issue == "binding_label":
        a["label"] = "Review log_A"
    elif issue == "status_proposition":
        a["proposition"] = "Observe reject_B in the interval."
    elif issue == "repeated_binding":
        a["predictions"].append(dict(pred, prediction_id="P_other", expected_outcome="absent"))
    elif issue == "key":
        a["proposition"] = "Authorization: Bearer " + KEY
    elif issue == "invented_evidence":
        pred["direction"] = "supported"
    elif issue == "same_predictions":
        pred["log_binding_id"] = "log_B"
    elif issue == "self_reference":
        pred["discriminates_against"] = ["H_A"]
    elif issue == "missing_competitor":
        pred["discriminates_against"] = ["H_unknown"]
    else:
        pred["prediction_id"] = b["predictions"][0]["prediction_id"]
    agent, requests = gateway(invalid, invalid, hint="enable_thinking")
    assert await seed(agent, InvestigationBudget()) == []
    assert agent.agent_trace["proposal_status"] == "invalid_proposal"
    assert len(requests) == 2
    assert requests[0]["tools"] == requests[1]["tools"]
    assert requests[0]["messages"][1] == requests[1]["messages"][1]
    assert "failed validation" in requests[1]["messages"][0]["content"]
    assert KEY not in json.dumps(agent.agent_trace)
    assert all(r["status"] == "schema_validation" for r in agent.agent_trace["model_call_receipts"])


@pytest.mark.parametrize("answer", [
    '{"hypotheses":[],"hypotheses":[]}', "not JSON", "explanation " + json.dumps(proposals()),
    json.dumps(proposals()) + "{}", '{"hypotheses": NaN}',
])
async def test_strict_content_fallback_never_repairs_beyond_available_call(answer):
    agent, requests = gateway(answer, model=QWEN, content=True)
    budget = InvestigationBudget(max_model_calls=1)
    assert await seed(agent, budget) == []
    # A host-supplied seed cannot reset the failed call's budget.
    connector = Connector()
    result = await run(agent, initial(budget), connector)
    assert len(requests) == result.consumed.model_calls_used == result.consumed.rounds_used == 1
    assert result.stopping_reason == "budget_exhausted" and not connector.calls
    assert result.steps[0].executed and result.steps[0].action_kind == "llm_propose"


async def test_illegal_model_choice_cannot_override_step_or_invent_a_binding():
    agent, requests = gateway(SELECT_B, {"prediction_id": "P_A", "binding_id": "unapproved"})
    connector = Connector()
    result = await run(agent, initial(InvestigationBudget(max_rounds=1)), connector)
    assert connector.calls == [("log_A", 50_000)]
    assert all(r["tools"][0]["function"]["parameters"]["properties"]["prediction_id"]["enum"] == ["P_A"]
               for r in requests)
    assert [r["status"] for r in agent.agent_trace["model_call_receipts"]] == ["schema_validation"] * 2
    assert len(requests) == result.consumed.model_calls_used == 2


async def test_empty_intersection_and_mismatched_authorization_never_dispatch():
    agent, requests = gateway()
    connector = Connector()
    plan = initial(InvestigationBudget())
    result = await run(agent, plan, connector, authorized={"log_B": bindings()["log_B"]})
    assert result.stopping_reason == "evidence_unavailable"
    with pytest.raises(Refusal):
        await run(AutonomousInvestigationAgent(), plan, connector, authorized={"log_A": bindings()["log_B"]})
    assert not requests and not connector.calls


@pytest.mark.parametrize("label", ["raw_table.secret_col", "withSecret_ColSuffix"])
async def test_private_identifier_in_public_label_stops_before_http(label):
    agent, requests = gateway()
    assert await seed(agent, InvestigationBudget(), anomaly={**ANOMALY, "public_labels": [label]}) == []
    assert not requests and agent.agent_trace["proposal_status"] == "unsafe_context"


@pytest.mark.parametrize("label", [
    "RawEventLogCount", "perEventCodeKey", "PER_EVENTCODEKEY_TOTAL", "rawEVENTlogX", "raw_event_log_count",
])
async def test_embedded_alphanumeric_identifiers_block_dispatch(label):
    authorized = bindings()
    authorized["log_A"].table = "RawEventLog"
    authorized["log_B"].event_id_column = "EventCodeKey"
    agent, requests = gateway(proposals())
    items = await agent.propose_initial_hypotheses(
        anomaly={**ANOMALY, "public_labels": [label]}, release_id="rel",
        bindings=authorized, budget=InvestigationBudget(),
    )
    assert not requests and not items
    assert agent.agent_trace["proposal_status"] == "unsafe_context"


async def test_safe_labels_and_public_binding_ids_survive_identifier_check():
    authorized = bindings()
    authorized["log_A"].table = "RawEventLog"
    authorized["log_B"].event_id_column = "EventCodeKey"
    labels = ["RawEventCount", "PublicEventCode"]
    agent, requests = gateway(proposals())
    items = await agent.propose_initial_hypotheses(
        anomaly={**ANOMALY, "public_labels": labels}, release_id="rel",
        bindings=authorized, budget=InvestigationBudget(),
    )
    assert len(items) == 2
    context = json.loads(requests[0]["messages"][1]["content"])
    assert context["anomaly"]["public_labels"] == labels
    assert [b["binding_id"] for b in context["bindings"]] == ["log_A", "log_B"]
    assert all(name not in json.dumps(requests).casefold() for name in ("raweventlog", "eventcodekey"))


async def test_authorization_is_pinned_across_model_await():
    authorized = bindings()

    async def swap(request):
        authorized["log_A"].table = "changed_after_selection"
        authorized["log_A"] = authorized["log_B"]
        return httpx.Response(200, json={"model": DEEPSEEK, "choices": [{
            "message": {"role": "assistant", "content": json.dumps(SELECT_A)}, "finish_reason": "stop",
        }]})

    agent, _ = gateway(swap)
    connector = Connector()
    result = await run(agent, initial(InvestigationBudget(max_rounds=1)), connector, authorized=authorized)
    assert connector.calls == [("log_A", 50_000)] and result.probes[0].binding_id == "log_A"


async def test_planner_only_fallback_uses_no_model_calls():
    agent = AutonomousInvestigationAgent()
    result = await run(agent, initial(InvestigationBudget(max_model_calls=0)), Connector())
    assert result.stopping_reason == "confirmed"
    assert result.consumed.model_calls_used == 0 and not agent.agent_trace["model_call_receipts"]
    assert [s.action_kind for s in result.steps] == ["log_probe", "log_probe"]


async def test_transport_error_does_not_retry_or_copy_headers_to_trace():
    async def uncertain(request):
        raise httpx.ReadError(f"Authorization: {request.headers['authorization']}", request=request)

    agent, requests = gateway(uncertain)
    assert await seed(agent, InvestigationBudget()) == []
    assert len(requests) == 1
    assert agent.agent_trace["proposal_status"] == "transport_error"
    assert agent.agent_trace["model_call_receipts"][0]["status"] == "transport_error"
    assert "http_status" not in agent.agent_trace["model_call_receipts"][0]
    assert KEY not in json.dumps(agent.agent_trace) and "authorization" not in json.dumps(agent.agent_trace).lower()


async def test_http_failure_records_numeric_status_only_without_repair():
    async def unavailable(request):
        return httpx.Response(503, text=KEY)

    agent, requests = gateway(unavailable)
    assert await seed(agent, InvestigationBudget()) == []
    receipt, = agent.agent_trace["model_call_receipts"]
    assert len(requests) == 1 and receipt["http_status"] == 503
    assert receipt["status"] == "transport_error" and KEY not in json.dumps(receipt)


async def test_revalidate_seal_before_any_dispatch():
    plan = initial(InvestigationBudget())
    plan.hypotheses[0].predictions[0].log_binding_id = "log_B"
    agent, requests = gateway()
    connector = Connector()
    with pytest.raises(ValidationError):
        await run(agent, plan, connector)
    assert not requests and not connector.calls
