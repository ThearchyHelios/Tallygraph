"""13k. `decision.grounding` — Stage 2 事实取证门面（纯内核，零 `app.*` 依赖）。

所有平台数据源、语义指标、本体实体与口径查询均委托给注入的 `FactSource` 端口；
独立包模式下自动使用 `LocalFactSource`（可配置静态绑定），绝不直接导入 `app.*`。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field

from agentlab_harness.decision.ports import DecisionPorts, get_decision_ports
from agentlab_harness.decision.schema import EvidenceRef, utc_iso


class FactGroundingResult(BaseModel):
    facts: dict[str, Any] = Field(default_factory=dict)
    fact_timestamps: dict[str, str] = Field(default_factory=dict)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    ontology_hard_constraints: list[str] = Field(default_factory=list)
    ontology_action_bindings: list[dict[str, Any]] = Field(default_factory=list)
    ontology_freshness_ttl: int | None = None
    catalog_diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    unresolved_refs: list[dict[str, str]] = Field(default_factory=list)
    grounded_count: int = 0


def _hash_payload(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _coerce_scalar(val: Any) -> Any:
    if isinstance(val, bool) or val is None:
        return val
    if isinstance(val, (int, float)):
        return val
    s = str(val).strip()
    if not s:
        return s
    try:
        f = float(s)
        if f.is_integer() and "." not in s:
            return int(f)
        return f
    except ValueError:
        return val


def is_groundable_ref(ref: str) -> bool:
    s = str(ref or "").strip().lower()
    return s.startswith(("metric://", "sql://", "entity://", "caliber://"))


class FactGroundingResolver:
    """将 `metric://`、`sql://`、`entity://`、`caliber://` 经 `FactSource` 端口解析为带证据的事实快照。"""

    def __init__(self, ports: DecisionPorts | None = None) -> None:
        self._ports = ports

    async def ground(
        self,
        *,
        context_refs: list[str] | None = None,
        fact_bindings: dict[str, str] | None = None,
        as_of_iso: str | None = None,
        ports: DecisionPorts | None = None,
    ) -> FactGroundingResult:
        now_iso = as_of_iso or utc_iso()
        out = FactGroundingResult()
        if not fact_bindings and not any(is_groundable_ref(r) for r in (context_refs or [])):
            return out

        eff_ports = ports or self._ports or get_decision_ports()
        payload = await eff_ports.fact_source.resolve(
            list(context_refs or []),
            fact_bindings=dict(fact_bindings or {}),
            as_of_iso=now_iso,
            principal=eff_ports.current_principal(),
        )
        out.facts = dict(payload.facts)
        out.fact_timestamps = dict(payload.fact_timestamps)
        out.evidence_refs = [
            ev if isinstance(ev, EvidenceRef) else EvidenceRef.model_validate(ev)
            for ev in (payload.evidence_refs or [])
        ]
        out.ontology_hard_constraints = list(payload.ontology_hard_constraints)
        out.ontology_action_bindings = list(payload.ontology_action_bindings)
        out.ontology_freshness_ttl = payload.ontology_freshness_ttl
        out.catalog_diagnostics = list(payload.catalog_diagnostics)
        out.unresolved_refs = list(payload.unresolved_refs)
        out.grounded_count = int(payload.grounded_count)
        return out


fact_grounding_resolver = FactGroundingResolver()
