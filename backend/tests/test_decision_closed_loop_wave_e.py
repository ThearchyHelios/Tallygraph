"""Wave E 验收测试：自动复盘取数闭环（E1）+ 通用 HTTP 能力双开关写回四态验证（E2）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from agentlab_harness.decision import (
    ActionStep,
    DecisionExecutionRequest,
    DecisionMethodRegistry,
    DecisionModel,
    DecisionOption,
    DecisionPorts,
    DecisionRequest,
    DecisionRollbackRequest,
    EvidenceRef,
    FactDef,
    GovernedDecisionEngine,
    GroundedFact,
    GroundingPayload,
    ObjectiveSpec,
    OptionDef,
    UiMetricSpec,
    build_local_ports,
    harvest_due_outcomes,
)
from agentlab_harness.decision.adapters.local import LocalFactSource
from agentlab_harness.decision.schema import parse_utc_iso, utc_iso


class _StubMetricFactSource(LocalFactSource):
    """按绑定 metric:// 返回预设实测值与证据引用，用于验证自动复盘采数。"""

    def __init__(self, metrics_map: dict[str, float]) -> None:
        super().__init__()
        self._metrics_map = dict(metrics_map)
        self.calls: list[dict[str, str]] = []

    async def resolve(
        self,
        context_refs: list[str],
        *,
        fact_bindings: dict[str, str] | None = None,
        as_of_iso: str,
        principal: Any = None,
    ) -> GroundingPayload:
        bindings = dict(fact_bindings or {})
        self.calls.append(bindings)
        facts: dict[str, Any] = {}
        ev_refs: list[dict[str, Any]] = []
        for fk, ref in bindings.items():
            if ref in self._metrics_map:
                val = self._metrics_map[ref]
                facts[fk] = val
                ev_refs.append(
                    EvidenceRef(
                        claim=f"自动复盘采数 `{fk}`={val}",
                        source=ref,
                        snapshot_time=as_of_iso,
                        formula_or_query=f"SELECT actual FROM {ref}",
                        causal_grade="deterministic_formula",
                    ).model_dump(mode="json")
                )
        return GroundingPayload(facts=facts, evidence_refs=ev_refs, grounded_count=len(facts))


@pytest.mark.asyncio
async def test_e1_default_review_days_and_auto_outcome_harvest(tmp_path) -> None:
    """E1: 验证默认 30 天与按模型自定义复盘周期、到期前跳过、到期后自动取数并附证据链。"""
    base_ports = build_local_ports(storage_dir=tmp_path)
    stub_fs = _StubMetricFactSource({"metric://actual_net_value": 18500.0})
    ports = DecisionPorts(
        fact_source=stub_fs,
        catalog=base_ports.catalog,
        llm=base_ports.llm,
        repository=base_ports.repository,
        jobs=base_ports.jobs,
        approval=base_ports.approval,
        net_resolver=base_ports.net_resolver,
        principal_provider=base_ports.principal_provider,
    )

    # 1) 内置/默认模型默认 30 天复盘周期
    default_model = DecisionModel(
        model_id="default-review-model",
        title="默认复盘周期测试模型",
        facts=[FactDef(key="base_rev", label="基准营收", value_type="number", default=100000)],
        options=[
            OptionDef(option_id="OPT-1", summary="推广方案", levers={"lift": 0.2, "cost": 5000}),
            OptionDef(option_id="OPT-2", summary="维持现状", is_baseline=True, levers={"lift": 0.0, "cost": 0.0}),
        ],
        formulas={"net_value_cny": "base_rev * lift - cost"},
        ui_metrics=[UiMetricSpec(key="net_value_cny", label="净收益", unit="元", format="currency_cny")],
        objectives=[ObjectiveSpec(name="net_value_cny", direction="maximize", weight=1.0)],
        hard_constraints=["net_value_cny >= 0"],
    )
    assert default_model.default_review_days == 30

    # 2) 自定义模型：14 天复盘周期 + 绑定事后实测口径
    custom_model = default_model.model_copy(
        update={
            "model_id": "custom-14d-review-model",
            "default_review_days": 14,
            "outcome_metric_bindings": {"net_value_cny": "metric://actual_net_value"},
        }
    )
    await ports.repository.save_model(default_model.model_dump(mode="json"))
    await ports.repository.save_model(custom_model.model_dump(mode="json"))

    engine = GovernedDecisionEngine(ports=ports, experimental=False)

    # 评估并批准默认模型 -> review_at 距今约 30 天
    out30 = await engine.evaluate(
        DecisionRequest(
            method_id="default-review-model",
            trigger_event="测试默认 30 天复盘窗口",
            facts={"base_rev": 100000},
            fact_sources={"base_rev": "user_entered"},
        ),
        persist=True,
        seal=False,
    )
    rec30 = await engine.complete_approval(out30.decision_id, approved=True, actor="approver_a")
    dt30 = parse_utc_iso(rec30.get("review_at"))
    resolved30 = parse_utc_iso(rec30.get("approval_resolved_at"))
    assert dt30 is not None and resolved30 is not None
    assert 29 <= (dt30 - resolved30).days <= 30
    assert rec30["review_at"] == rec30["outcome_due_at"]

    # 评估并批准 14 天模型
    out14 = await engine.evaluate(
        DecisionRequest(
            method_id="custom-14d-review-model",
            trigger_event="测试 14 天自动取数复盘",
            facts={"base_rev": 100000},
            fact_sources={"base_rev": "user_entered"},
        ),
        persist=True,
        seal=False,
    )
    rec14 = await engine.complete_approval(out14.decision_id, approved=True, actor="approver_b")
    dt14 = parse_utc_iso(rec14.get("review_at"))
    resolved14 = parse_utc_iso(rec14.get("approval_resolved_at"))
    assert dt14 is not None and resolved14 is not None
    assert 13 <= (dt14 - resolved14).days <= 14

    # 到期前（+5天）：不触发采数
    early = await harvest_due_outcomes(ports=ports, now=resolved14 + timedelta(days=5))
    assert early["due_count"] == 0
    assert early["harvested_count"] == 0

    # 到期后（+15天）：14 天模型触发自动取数，30 天模型未到期
    due = await harvest_due_outcomes(ports=ports, now=resolved14 + timedelta(days=15))
    assert due["due_count"] == 1
    assert due["harvested_count"] == 1
    assert due["harvested"][0]["decision_id"] == out14.decision_id
    assert due["harvested"][0]["actual_metrics"]["net_value_cny"] == 18500.0
    assert due["harvested"][0]["evidence_count"] == 1

    # 校验回填记录、偏差报告与证据引用
    updated14 = await ports.repository.get_record(out14.decision_id)
    assert updated14 is not None
    assert updated14["outcome"]["actor"] == "auto_harvest"
    assert updated14["outcome"]["actual_metrics"]["net_value_cny"] == 18500.0
    assert len(updated14["outcome"]["evidence_refs"]) == 1
    assert updated14["outcome"]["evidence_refs"][0]["source"] == "metric://actual_net_value"
    # 预期 15000 vs 实际 18500 -> 相对偏差 23.33% > 10%
    assert updated14["drift_report"]["drifted"] is True
    assert updated14["drift_report"]["max_abs_relative_drift"] > 0.2

    # 再次运行不会重复采数
    again = await harvest_due_outcomes(ports=ports, now=resolved14 + timedelta(days=16))
    assert again["harvested_count"] == 0


@pytest.mark.asyncio
async def test_e2_generic_http_capability_live_writeback_all_four_cases(monkeypatch) -> None:
    """E2: 使用主平台 PlatformApprovalPort + DB Capability + Mock HTTP endpoint_request 验证双开关/成功/失败自动补偿/幂等/显式回滚。"""
    from app.capabilities.registry import EndpointResult
    from app.db.base import SessionLocal, init_db
    from app.db.models import Capability
    from app.decision.adapters import build_platform_ports

    await init_db()
    # 注册 4 个通用 HTTP 能力行（2 正向 + 2 补偿回滚）
    cap_names = ["http_demo_reserve", "http_demo_commit", "http_demo_release", "http_demo_cancel"]
    async with SessionLocal() as db:
        for cname in cap_names:
            existing = await db.get(Capability, cname)
            if existing is None:
                db.add(
                    Capability(
                        name=cname,
                        system="demo_http_ext",
                        title=cname,
                        description=f"通用 HTTP 外部写回测试能力 {cname}",
                        effect_system="write",
                        effect="write",
                        source_hash="wave_e_test",
                    )
                )
        await db.commit()

    http_calls: list[dict[str, Any]] = []
    fail_on_commit = {"enabled": False}

    async def _fake_endpoint_request(
        session: Any,
        capability: Any,
        args: dict[str, Any],
        *,
        environment: str,
        idem_key: str | None = None,
        on_behalf: str | None = None,
        run_id: str | None = None,
        node_id: str | None = None,
        tool: Any = None,
    ) -> EndpointResult:
        cname = str(getattr(capability, "name", ""))
        http_calls.append(
            {
                "capability": cname,
                "environment": environment,
                "idem_key": idem_key,
                "args": dict(args),
            }
        )
        if cname == "http_demo_commit" and fail_on_commit["enabled"]:
            return EndpointResult(
                status=500,
                body={"error": "upstream_unavailable"},
                error="外部系统返回 HTTP 500",
                environment=environment,
            )
        return EndpointResult(
            status=200,
            body={"ok": True, "capability": cname, "idem_key": idem_key},
            environment=environment,
        )

    monkeypatch.setattr("app.capabilities.registry.endpoint_request", _fake_endpoint_request)

    registry = DecisionMethodRegistry(register_builtins=False)

    @registry.register(
        method_id="wave-e-http-live@1.0.0",
        domain="demo.wave_e_http",
        title="通用 HTTP 双开关写回模型",
        default_autonomy="L2",
        max_autonomy="L2",
        execution_environment="live",
        required_facts=("order_qty",),
        default_objectives=[ObjectiveSpec(name="net_benefit", direction="maximize", weight=1.0)],
        default_hard_constraints=["net_benefit >= 0"],
    )
    def _solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        qty = float(facts["order_qty"])
        return {
            "options": [
                DecisionOption(
                    option_id="OPT-1",
                    summary="写入外部系统并锁定资源",
                    feasible=True,
                    projected_metrics={"net_benefit": qty * 100.0},
                    action_plan=[
                        ActionStep(
                            capability="http_demo_reserve",
                            args={"qty": int(qty)},
                            rollback_capability="http_demo_release",
                            description="第 1 步：外部 HTTP 锁定资源",
                        ),
                        ActionStep(
                            capability="http_demo_commit",
                            args={"qty": int(qty)},
                            rollback_capability="http_demo_cancel",
                            description="第 2 步：外部 HTTP 确认写回",
                        ),
                    ],
                ),
                DecisionOption(
                    option_id="OPT-2",
                    summary="维持现状",
                    is_baseline=True,
                    feasible=True,
                    projected_metrics={"net_benefit": 0.0},
                ),
            ]
        }

    ports = build_platform_ports()
    engine = GovernedDecisionEngine(registry=registry, ports=ports, experimental=False)

    # Case 0: 未开启服务端总开关 -> 安全降级为 ledger_only，零外部 HTTP 调用
    monkeypatch.delenv("AGENTLAB_DECISION_LIVE_WRITEBACK", raising=False)
    out0 = await engine.evaluate(
        DecisionRequest(
            method_id="wave-e-http-live@1.0.0",
            trigger_event="测试双开关未开启拦截",
            facts={"order_qty": 10},
            fact_sources={"order_qty": "user_entered"},
        ),
        persist=True,
        seal=True,
    )
    res0 = await engine.execute(
        out0.decision_id,
        DecisionExecutionRequest(option_id="OPT-1", approved=True, environment="live", idempotency_key="idem-off-1"),
    )
    assert res0.state == "approved_and_executed"
    assert len(http_calls) == 0
    assert all(r.get("connector_mode") == "ledger_only" for r in res0.action_receipts)

    # 开启服务端总开关
    monkeypatch.setenv("AGENTLAB_DECISION_LIVE_WRITEBACK", "1")

    # Case 1 (成功) + Case 2 (幂等重放) + Case 3 (显式逆序回滚)
    out1 = await engine.evaluate(
        DecisionRequest(
            method_id="wave-e-http-live@1.0.0",
            trigger_event="测试真实写回成功、幂等与显式回滚",
            facts={"order_qty": 25},
            fact_sources={"order_qty": "user_entered"},
        ),
        persist=True,
        seal=True,
    )
    res1 = await engine.execute(
        out1.decision_id,
        DecisionExecutionRequest(option_id="OPT-1", approved=True, environment="live", idempotency_key="idem-live-ok-1"),
    )
    assert res1.state == "approved_and_executed"
    assert [c["capability"] for c in http_calls] == ["http_demo_reserve", "http_demo_commit"]
    assert all(r.get("connector_mode") == "live_capability" and r.get("state") == "confirmed" for r in res1.action_receipts)

    # Case 2: 相同幂等键重放 -> 零新增外部 HTTP 调用
    replay = await engine.execute(
        out1.decision_id,
        DecisionExecutionRequest(option_id="OPT-1", approved=True, environment="live", idempotency_key="idem-live-ok-1"),
    )
    assert replay.state == "approved_and_executed"
    assert len(http_calls) == 2

    # Case 3: 显式逆序补偿回滚 -> 先 cancel 第 2 步，再 release 第 1 步
    rb = await engine.rollback(
        out1.decision_id,
        DecisionRollbackRequest(actor="admin", reason="测试逆序回滚", environment="live"),
    )
    assert rb.state == "rolled_back"
    assert [c["capability"] for c in http_calls[2:]] == ["http_demo_cancel", "http_demo_release"]
    assert all(r.get("is_compensation") and r.get("state") == "confirmed" for r in rb.rollback_receipts)

    # Case 4: 第 2 步返回 HTTP 500 -> 自动逆序补偿第 1 步
    http_calls.clear()
    fail_on_commit["enabled"] = True
    out_fail = await engine.evaluate(
        DecisionRequest(
            method_id="wave-e-http-live@1.0.0",
            trigger_event="测试第 2 步失败自动补偿回滚",
            facts={"order_qty": 30},
            fact_sources={"order_qty": "user_entered"},
        ),
        persist=True,
        seal=True,
    )
    res_fail = await engine.execute(
        out_fail.decision_id,
        DecisionExecutionRequest(option_id="OPT-1", approved=True, environment="live", idempotency_key="idem-live-fail-1"),
    )
    assert res_fail.state == "execution_failed"
    assert [c["capability"] for c in http_calls] == ["http_demo_reserve", "http_demo_commit", "http_demo_release"]
    assert any(r.get("is_compensation") and r.get("capability") == "http_demo_release" and r.get("state") == "confirmed" for r in res_fail.action_receipts)


@pytest.mark.asyncio
async def test_e1_harvest_outcomes_http_endpoint() -> None:
    """E1: 验证 POST /api/decisions/harvest-outcomes 路由可直接调用且受访问密钥注册表覆盖。"""
    import httpx
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/decisions/harvest-outcomes", json={"limit": 20})
        assert resp.status_code == 200
        data = resp.json()
        assert "checked" in data and "harvested_count" in data and "run_at" in data
