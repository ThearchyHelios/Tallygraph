"""Phase 0 frozen contract verification suite (R1-hardened positive + negative mutations)."""
from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from app.tally.contracts import Constraint, Period
from app.tally.v2_contracts import (
    FORMAT_V2,
    AggregateAccumulator,
    AggregateNode,
    AlignNode,
    AnalysisPolicyV2,
    AssuranceCheckNode,
    AssurancePolicy,
    AssuranceReceipt,
    BatchControlRef,
    BusinessGlossary,
    CompiledStatement,
    DefinitionGraph,
    DisplayProjectNode,
    DisplaySpec,
    EntityRelation,
    EvaluationScope,
    ExceptionDisposition,
    FactBindingV2,
    FactSpec,
    FilterNode,
    FormulaEvalNode,
    FormulaNode,
    GlossaryTerm,
    LogicalPlan,
    ModelCallSpec,
    ModelDecodeDiagnostic,
    ModelResponseEnvelope,
    NumericPolicy,
    ObligationRecord,
    OperandSpec,
    PhysicalBindingV2,
    PhysicalPlan,
    PredicateExpr,
    PredicateLeaf,
    PushdownDecision,
    RegistrationCommandV2,
    RosterBinding,
    RosterSourceRef,
    RuleLayer,
    ScanNode,
)


def _flagship_graph() -> DefinitionGraph:
    """`implementation.md` §1.1: Y = sum(X, P ∧ U ∧ Q) / sum(X, P), display only D."""
    glossary = BusinessGlossary(
        terms={
            "biz_day": GlossaryTerm(term_id="biz_day", display_name="业务日", kind="date", value_kind="date"),
            "order_id": GlossaryTerm(term_id="order_id", display_name="订单号", kind="identity", value_kind="identity"),
            "region": GlossaryTerm(
                term_id="region",
                display_name="大区",
                kind="dimension",
                value_kind="code",
                codebook={"EAST": "华东", "WEST": "华西", " LEAD ": "保留空格编码"},
            ),
            "channel": GlossaryTerm(
                term_id="channel",
                display_name="渠道",
                kind="dimension",
                value_kind="code",
                codebook={"ONLINE": "线上", "STORE": "门店"},
            ),
            "status": GlossaryTerm(
                term_id="status",
                display_name="订单状态",
                kind="attribute",
                value_kind="code",
                codebook={"PAID": "已支付", "CANCELLED": "已取消"},
            ),
            "amount": GlossaryTerm(term_id="amount", display_name="金额", kind="measure", value_kind="number", unit="CNY"),
        }
    )
    pop_p = PredicateExpr(
        op="leaf",
        leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"]),
    )
    u_and_q = PredicateExpr(
        op="all",
        children=[
            PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="channel", op="eq", values=["ONLINE"])),
            PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amount", op="gt", values=["0.00"])),
        ],
    )
    return DefinitionGraph(
        object_id="online_share",
        name="线上金额占比",
        owner="finance",
        unit="%",
        display_format="percent",
        glossary=glossary,
        evaluation_scope=EvaluationScope(population=pop_p, calendar_zone="Asia/Shanghai"),
        facts={
            "orders": FactSpec(
                fact_id="orders",
                label="订单事实",
                grain_terms=["order_id"],
                day_term="biz_day",
                population=pop_p,
            )
        },
        operands={
            "num": OperandSpec(
                operand_id="num",
                label="线上有效金额",
                fact_id="orders",
                op="sum",
                measure_term="amount",
                where=u_and_q,
                unit="CNY",
            ),
            "den": OperandSpec(
                operand_id="den",
                label="总体有效金额",
                fact_id="orders",
                op="sum",
                measure_term="amount",
                unit="CNY",
            ),
        },
        formulas={
            "result": FormulaNode(
                node_id="result",
                label="线上金额占比",
                op="divide",
                inputs=["num", "den"],
                unit="%",
            )
        },
        output="result",
        assurance=AssurancePolicy(
            minimum_publish_level="L2",
            allow_empty_days=True,
            batch_controls=[BatchControlRef(source_id="pg_erp", fact_id="orders", watermark_column="loaded_at")],
        ),
        numeric=NumericPolicy(mode="bounded_decimal", decimal_scale=6),
        policy=AnalysisPolicyV2(compare="percentage_points"),
        binding=PhysicalBindingV2(
            facts={
                "orders": FactBindingV2(
                    fact_id="orders",
                    source_id="pg_erp",
                    table="public.sales_orders",
                    day_column="order_date",
                    term_columns={
                        "biz_day": "order_date",
                        "order_id": "oid",
                        "region": "reg_cd",
                        "channel": "chn_cd",
                        "status": "sts_cd",
                        "amount": "amt_dbl",
                    },
                    physical_types={"amt_dbl": "DOUBLE PRECISION", "oid": "UUID"},
                )
            }
        ),
    )


def test_flagship_definition_graph_roundtrip_and_mutations():
    graph = _flagship_graph()
    assert graph.format == FORMAT_V2
    assert graph.topological_order() == ["num", "den", "result"]
    assert graph.is_linear_additive("num") is True
    assert graph.is_linear_additive("den") is True
    assert graph.is_linear_additive("result") is False
    assert graph.glossary.value_label("region", " LEAD ") == "保留空格编码"

    # Full wire revalidation (never model_copy without validate!)
    wire = graph.wire()
    assert DefinitionGraph.model_validate(wire) == graph

    # R-A7: A - B with matching units qualifies as linear additive
    diff_wire = {
        **wire,
        "display_format": "number",
        "policy": {**wire["policy"], "compare": "difference"},
        "formulas": {
            "net": {
                "node_id": "net",
                "label": "非线上金额",
                "op": "subtract",
                "inputs": ["den", "num"],
                "unit": "CNY",
            }
        },
        "output": "net",
    }
    diff_graph = DefinitionGraph.model_validate(diff_wire)
    assert diff_graph.is_linear_additive("net") is True

    # R1 P0: strict_exact MUST reject DOUBLE PRECISION physical column
    strict_wire = {**wire, "numeric": {"mode": "strict_exact"}}
    with pytest.raises(ValidationError, match="strict_exact"):
        DefinitionGraph.model_validate(strict_wire)

    # R1 P0: PredicateLeaf MUST reject raw float literals (e.g. NaN or binary float)
    with pytest.raises(ValidationError):
        PredicateLeaf(term_id="amount", op="gt", values=[1.5])  # type: ignore[list-item]

    # R1 P0: add/subtract MUST reject mismatched units (CNY - kg)
    bad_unit = {
        **diff_wire,
        "operands": {
            **diff_wire["operands"],
            "num": {**diff_wire["operands"]["num"], "unit": "kg"},
        },
    }
    with pytest.raises(ValidationError, match="不同单位"):
        DefinitionGraph.model_validate(bad_unit)

    # R1 P0: latest revision mode without revision_column MUST fail
    bad_rev = {
        **wire,
        "facts": {"orders": {**wire["facts"]["orders"], "revision_mode": "latest"}},
    }
    with pytest.raises(ValidationError, match="revision_column"):
        DefinitionGraph.model_validate(bad_rev)

    # R1 P0: cyclic RuleLayer overrides MUST fail
    leaf_expr = PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"]))
    bad_layers = {
        **wire,
        "rule_layers": [
            RuleLayer(layer_id="l1", overrides=["l2"], predicate=leaf_expr, provenance_ref="doc:1").wire(),
            RuleLayer(layer_id="l2", overrides=["l1"], predicate=leaf_expr, provenance_ref="doc:2").wire(),
        ],
    }
    with pytest.raises(ValidationError, match="循环"):
        DefinitionGraph.model_validate(bad_layers)

    # R1 P0: SCD-2 relation without valid_from/valid_to MUST fail
    with pytest.raises(ValidationError, match="scd2_interval"):
        EntityRelation(
            edge_id="e1",
            from_fact="orders",
            to_table="dim_region",
            to_source_id="pg_erp",
            role="region",
            join_keys=[("reg_cd", "id")],
            temporal_mode="scd2_interval",
        )


def test_logical_and_physical_plan_invariants():
    period = Period(start=date(2026, 1, 1), end=date(2026, 2, 1))
    graph = _flagship_graph()
    nodes = {
        "scan_orders": ScanNode(
            node_id="scan_orders",
            fact_id="orders",
            source_id="pg_erp",
            table="public.sales_orders",
            period=period,
            projected_terms=["biz_day", "order_id", "region", "channel", "status", "amount"],
        ),
        "pop_filter": FilterNode(
            node_id="pop_filter",
            input_id="scan_orders",
            stage="population",
            predicate=graph.evaluation_scope.population,
        ),
        "agg": AggregateNode(
            node_id="agg",
            input_id="pop_filter",
            group_terms=["region"],
            accumulators=[
                AggregateAccumulator(
                    operand_id="num",
                    op="sum",
                    measure_term="amount",
                    filter_expr=graph.operands["num"].where,
                ),
                AggregateAccumulator(operand_id="den", op="sum", measure_term="amount"),
            ],
            retain_parent_total=True,
        ),
        "eval": FormulaEvalNode(node_id="eval", input_ids=["agg"], output_node="result"),
        "assurance": AssuranceCheckNode(
            node_id="assurance", input_id="eval", target_level="L2", allow_empty_days=True
        ),
        "display_d": DisplayProjectNode(
            node_id="display_d",
            input_id="assurance",
            display=DisplaySpec(filters=[Constraint(dimension="region", op="in", members=["EAST"])]),
        ),
    }
    plan = LogicalPlan(release_id="rel_01", nodes=nodes, root_id="display_d", assurance_target="L2")
    assert plan.nodes["display_d"].preserve_parent_totals is True

    # R1 P0: DisplayProjectNode upstream of AggregateNode MUST fail
    with pytest.raises(ValidationError, match="DisplayProjectNode"):
        LogicalPlan(
            release_id="rel_01",
            nodes={
                "scan_orders": nodes["scan_orders"],
                "display_early": DisplayProjectNode(
                    node_id="display_early",
                    input_id="scan_orders",
                    display=DisplaySpec(filters=[Constraint(dimension="region", op="in", members=["EAST"])]),
                ),
                "agg": AggregateNode(
                    node_id="agg",
                    input_id="display_early",
                    accumulators=[AggregateAccumulator(operand_id="den", op="sum", measure_term="amount")],
                ),
            },
            root_id="agg",
        )

    # R1 P0: AlignNode on unaggregated ScanNode MUST fail (prevents detail fan-out)
    with pytest.raises(ValidationError, match="AlignNode"):
        LogicalPlan(
            release_id="rel_01",
            nodes={
                "scan_orders": nodes["scan_orders"],
                "s2": ScanNode(
                    node_id="s2",
                    fact_id="orders",
                    source_id="pg_erp",
                    table="public.other",
                    period=period,
                    projected_terms=["biz_day"],
                ),
                "al": AlignNode(node_id="al", input_ids=["scan_orders", "s2"]),
            },
            root_id="al",
        )

    # R1 P0: mismatched node key vs node_id MUST fail
    with pytest.raises(ValidationError, match="不一致"):
        LogicalPlan(release_id="rel_01", nodes={"wrong_key": nodes["scan_orders"]}, root_id="wrong_key")

    # R1 P0: sql_pushdown without compiled statements MUST fail
    with pytest.raises(ValidationError, match="sql_pushdown"):
        PhysicalPlan(
            plan_id="plan_12345678",
            logical=plan,
            decision=PushdownDecision(engine="sql_pushdown", dialect="postgres"),
            numeric_policy=graph.numeric,
            statements=[],
        )
    valid_phys = PhysicalPlan(
        plan_id="plan_12345678",
        logical=plan,
        decision=PushdownDecision(engine="sql_pushdown", dialect="postgres", pushed_node_ids=["scan_orders", "agg"]),
        numeric_policy=graph.numeric,
        statements=[
            CompiledStatement(
                source_id="pg_erp",
                dialect="postgres",
                sql="SELECT reg_cd, SUM(amt_dbl) FROM public.sales_orders GROUP BY reg_cd",
                statement_digest="a" * 32,
                node_ids=["scan_orders", "agg"],
            )
        ],
    )
    assert len(valid_phys.statements) == 1


def test_assurance_registration_and_d3_enforcement():
    # R1 P0: proof-free L2 and L1 publish MUST fail
    with pytest.raises(ValidationError):
        AssurancePolicy(minimum_publish_level="L1")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="L2"):
        AssurancePolicy(minimum_publish_level="L2", batch_controls=[], roster=None)
    with pytest.raises(ValidationError, match="L3"):
        AssuranceReceipt(
            achieved_level="L3",
            requested_level="L3",
            trust_label="L3 独立逐键完整",
            missing_keys_count=1,
        )

    # R1 P0: L3 registration with L1/L2 binding MUST fail; confirm_semantics/authority required explicitly
    with pytest.raises(ValidationError, match="不一致"):
        RegistrationCommandV2(
            study_id="study_1",
            packet_id="pkt_12345678",
            expected_head_revision=2,
            option_digest="b" * 32,
            sealed_trial_id="trial_1",
            variant_index=0,
            period=Period(start=date(2026, 2, 1), end=date(2026, 3, 1)),
            roster_binding=RosterBinding(mode="L2_batch_control", source_id="pg_erp"),
            assurance_level="L3",
            confirm_semantics=True,
            confirm_authority=True,
        )
    with pytest.raises(ValidationError, match="重复"):
        RegistrationCommandV2(
            study_id="study_1",
            packet_id="pkt_12345678",
            expected_head_revision=2,
            option_digest="b" * 32,
            sealed_trial_id="trial_1",
            variant_index=0,
            period=Period(start=date(2026, 2, 1), end=date(2026, 3, 1)),
            roster_binding=RosterBinding(mode="L2_batch_control", source_id="pg_erp"),
            assurance_level="L2",
            exception_dispositions=[
                ExceptionDisposition(item_id="ex_01", action="apply"),
                ExceptionDisposition(item_id="ex_01", action="exclude"),
            ],
            confirm_semantics=True,
            confirm_authority=True,
        )

    # R1 P0: D3 satisfied factual obligation without evidence_refs MUST fail
    with pytest.raises(ValidationError, match="D3"):
        ObligationRecord(
            obligation_id="ob_1",
            study_id="study_1",
            revision=1,
            claim_kind="factual",
            control_key="roster_check",
            status="satisfied",
            evidence_refs=[],
        )


def test_llm_protocol_invariants():
    # R1 P0: required native tool mode with empty menu MUST fail
    with pytest.raises(ValidationError, match="不能为空"):
        ModelCallSpec(
            stage="propose",
            destination_model="qwen/qwen4-35b-a3b",
            mode="native_tools_tolerant",
            tool_choice="required",
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
        )

    # R1 P0: ok=True with transport_error or missing tool_call_id MUST fail
    with pytest.raises(ValidationError, match="ok"):
        ModelResponseEnvelope(
            ok=True,
            diagnostic=ModelDecodeDiagnostic(category="transport_error", recoverable=False),
        )
    with pytest.raises(ValidationError, match="tool_call_id"):
        ModelResponseEnvelope(
            ok=True,
            tool_name="submit_proposal",
            arguments={"x": 1},
            diagnostic=ModelDecodeDiagnostic(category="ok"),
        )
    with pytest.raises(ValidationError, match="uncertain_dispatch"):
        ModelDecodeDiagnostic(category="uncertain_dispatch", recoverable=True)

    valid_env = ModelResponseEnvelope(
        ok=True,
        tool_call_id="call_1",
        tool_name="submit_proposal",
        arguments={"name": "test"},
        diagnostic=ModelDecodeDiagnostic(category="ok", input_tokens=5349, output_tokens=2248),
    )
    assert valid_env.ok is True
