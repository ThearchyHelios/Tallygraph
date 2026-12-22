"""One per-diagnosis request ledger shared by checks, attribution, planning and narrative.

max_queries covers attribution and investigation, including all initial
evidence gathering. max_source_requests, when set, also includes the
mandatory independent reconciliation. The upstream watch observation is a
separate operation. A stored evidence snapshot is never a second charge.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import asdict, dataclass
import inspect
import time
from typing import Any, Never

from app.data.request_budget import SourceRequestLimitExceeded, source_request_guard
from app.monitoring.evaluator import opt_float, opt_int


@dataclass(frozen=True)
class InvestigationBudget:
    max_queries: int = 12
    max_depth: int = 2
    max_hops: int = 1
    max_seconds: float = 60.0
    max_llm_calls: int = 3
    sufficiency_share: float = 0.80
    max_source_requests: int | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "InvestigationBudget":
        d = dict(raw or {})
        return cls(
            max_queries=max(1, opt_int(d, "max_queries", 12)),
            max_source_requests=(
                None if d.get("max_source_requests") in (None, "")
                else max(0, opt_int(d, "max_source_requests", 0))
            ),
            max_depth=max(0, opt_int(d, "max_depth", 2)),
            max_hops=max(0, opt_int(d, "max_hops", 1)),
            max_seconds=max(1.0, opt_float(d, "max_seconds", 60.0)),
            max_llm_calls=max(0, opt_int(d, "max_llm_calls", 3)),
            sufficiency_share=max(0.1, min(1.0, opt_float(d, "sufficiency_share", 0.80))),
        )


class DiagnosisLedger:
    """Mutable counters for a single execution. Admission never yields between check and debit."""

    def __init__(self, budget: InvestigationBudget, *, enabled: bool = True):
        self.budget = budget
        self.enabled = enabled
        self.started = time.monotonic()
        self.stage = ""
        self.refusal: str | None = None
        self.source_requests_by_stage: dict[str, int] = {}
        self.llm_calls_by_stage: dict[str, int] = {}

    @property
    def llm_calls_used(self) -> int:
        return sum(self.llm_calls_by_stage.values())

    @property
    def total_source_requests(self) -> int:
        return sum(self.source_requests_by_stage.values())

    @property
    def prerequisite_queries_used(self) -> int:
        return self.source_requests_by_stage.get("reconciliation", 0)

    @property
    def queries_used(self) -> int:
        return self.total_source_requests - self.prerequisite_queries_used

    @property
    def remaining_seconds(self) -> float:
        return self.budget.max_seconds - (time.monotonic() - self.started)

    @property
    def remaining_queries(self) -> int:
        remaining = self.budget.max_queries - self.queries_used
        if self.budget.max_source_requests is not None:
            remaining = min(remaining, self.budget.max_source_requests - self.total_source_requests)
        return max(0, remaining)

    def source_limit(self) -> str | None:
        if not self.enabled:
            return None
        if self.refusal:
            return self.refusal
        if self.remaining_seconds <= 0:
            return "budget_timeout"
        cap = self.budget.max_source_requests
        if cap is not None and self.total_source_requests >= cap:
            return "budget_source_requests_exhausted"
        if self.queries_used >= self.budget.max_queries:
            return "budget_queries_exhausted"
        return None

    def _refuse(self, reason: str) -> Never:
        self.refusal = reason
        raise SourceRequestLimitExceeded(reason)

    def _admit(self, debit: bool) -> None:
        if reason := self.source_limit():
            self._refuse(reason)
        if debit:
            self.source_requests_by_stage[self.stage] = self.source_requests_by_stage.get(self.stage, 0) + 1

    def enter_stage(self, stage: str) -> None:
        # Generic evidence tools may catch errors and try an alternate query.
        # Never seal a partially observed stage as an empty/negative finding.
        if self.refusal:
            self._refuse(self.refusal)
        self.stage = stage

    async def run(
        self,
        stage: str,
        operation: Callable[..., Any],
        /,
        *args: Any,
        model_call: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Run one stage under the shared wall clock and source admission hook."""
        self.enter_stage(stage)
        if self.enabled and self.remaining_seconds <= 0:
            self._refuse("budget_timeout")
        if model_call:
            if self.enabled and self.llm_calls_used >= self.budget.max_llm_calls:
                self._refuse("budget_llm_exhausted")
            if reason := self.source_limit():
                self._refuse(reason)
        timeout = asyncio.timeout(max(0.0, self.remaining_seconds) if self.enabled else None)
        guard = source_request_guard(self._admit) if self.enabled else nullcontext()
        try:
            async with timeout:
                with guard:
                    if model_call:
                        self.llm_calls_by_stage[stage] = self.llm_calls_by_stage.get(stage, 0) + 1
                    result = operation(*args, **kwargs)
                    if inspect.isawaitable(result):
                        result = await result
        except Exception as exc:
            if timeout.expired():
                self._refuse("budget_timeout")
            if self.refusal and not isinstance(exc, SourceRequestLimitExceeded):
                raise SourceRequestLimitExceeded(self.refusal) from exc
            raise
        if self.refusal:
            self._refuse(self.refusal)
        if self.enabled and self.remaining_seconds <= 0:
            self._refuse("budget_timeout")
        return result

    def snapshot(self, evidence_catalog: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "budget": asdict(self.budget),
            "queries_used": self.queries_used,
            "prerequisite_queries_used": self.prerequisite_queries_used,
            "total_source_requests": self.total_source_requests,
            "source_requests_by_stage": dict(self.source_requests_by_stage),
            "query_snapshot_count": len({
                e["artifact"] for e in evidence_catalog.values() if e.get("kind") == "query" and e.get("artifact")
            }),
            "llm_calls_used": self.llm_calls_used,
            "llm_calls_by_stage": dict(self.llm_calls_by_stage),
            "elapsed_seconds": round(time.monotonic() - self.started, 3),
        }

    def stopped_summary(
        self, reason: str, mode: str, evidence_catalog: Mapping[str, Any], note: str = ""
    ) -> dict[str, Any]:
        """Stable investigation schema even when no planning loop was entered."""
        return {
            **self.snapshot(evidence_catalog),
            "investigation_mode": mode,
            "planner_mode": "deterministic",
            "stop_reason": reason,
            "stopped_stage": self.stage,
            "evidence_sufficient": False,
            "explained_share": 0.0,
            "unexplained_residual": None,
            "unexplained_notes": [note] if note else [],
            "depth_used": 0,
            "duplicate_queries_prevented": 0,
            "unauthorized_proposals_blocked": 0,
            "supporting_evidence": [],
            "counter_examples": [],
            "steps": [],
            "additional_breakdowns": [],
        }
