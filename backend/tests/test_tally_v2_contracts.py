"""Phase 0 frozen contract verification suite (including §1.1 flagship scope separation)."""
from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from app.tally.contracts import Constraint, Period
from app.tally.v2_contracts import (
    FORMAT_V2,
    AggregateAccumulator,
    AggregateNode,
    AssuranceCheckNode,
    AssurancePolicy,
    BusinessGlossary,
    DefinitionGraph,
    DisplayProjectNode,
    DisplaySpec,
    EvaluationScope,
    FactBindingV2,
    FactSpec,
    FilterNode,
    FormulaEvalNode,
    FormulaNode,
    GlossaryTerm,
    LogicalPlan,
    ModelCallSpec,
    ModelDecodeDiagnostic,
    NumericPolicy,
    OperandSpec,
    PhysicalBindingV2,
    PredicateExpr,
    PredicateLeaf,
    ProtocolPolicy,
    RegistrationCommandV2,
    RosterBinding,
    RosterSourceRef,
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
                codebook={"EAST": "华东", "WEST": "华西"},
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
            PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amount", op="gt", values=[0])),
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
        assurance=AssurancePolicy(minimum_publish_level="L2", allow_empty_days=True),
        numeric=NumericPolicy(mode="bounded_decimal", decimal_scale=6),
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


def test_flagship_definition_graph_roundtrip_and_linear_additivity():
    graph = _flagship_graph()
    assert graph.format == FORMAT_V2
    assert graph.topological_order() == ["num", "den", "result"]
    assert graph.is_linear_additive("num") is True
    assert graph.is_linear_additive("den") is True
    assert graph.is_linear_additive("result") is False
    reloaded = DefinitionGraph.model_validate(graph.wire())
    assert reloaded == graph

    # R-A7: A - B linear combination must qualify as additive
    diff_graph = graph.model_copy(
        update={
            "formulas": {
                "net": FormulaNode(node_id="net", label="非线上金额", op="subtract", inputs=["den", "num"], unit="CNY")
            },
            "output": "net",
        }
    )
    assert diff_graph.is_linear_additive("net") is True


def test_logical_plan_separates_population_operands_and_display_filter():
    period = Period(start=date(2026, 1, 1), end=date(2026, 2, 1))
    graph = _flagship_graph()
    plan = LogicalPlan(
        release_id="rel_01",
        nodes={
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
        },
        root_id="display_d",
        assurance_target="L2",
    )
    assert plan.nodes["display_d"].kind == "display_project"
    assert len(plan.nodes["agg"].accumulators) == 2


def test_assurance_and_numeric_policy_validation():
    with pytest.raises(ValidationError):
        AssurancePolicy(minimum_publish_level="L3", roster=None)
    l3 = AssurancePolicy(
        minimum_publish_level="L3",
        roster=RosterSourceRef(
            source_id="roster_src", table="daily_roster", day_column="d", key_columns=["oid"]
        ),
    )
    assert l3.minimum_publish_level == "L3"

    with pytest.raises(ValidationError):
        NumericPolicy(mode="bounded_decimal", decimal_scale=None)
    with pytest.raises(ValidationError):
        NumericPolicy(mode="strict_exact", decimal_scale=4)


def test_low_friction_registration_and_llm_protocol_contracts():
    cmd = RegistrationCommandV2(
        study_id="study_1",
        revision=2,
        variant_index=0,
        period=Period(start=date(2026, 2, 1), end=date(2026, 3, 1)),
        roster_binding=RosterBinding(mode="L2_batch_control", source_id="pg_erp", allow_empty_days=True),
        assurance_level="L2",
    )
    assert cmd.assurance_level == "L2"

    spec = ModelCallSpec(stage="propose", messages=[{"role": "user", "content": "test"}])
    assert "thinking" in spec.policy.allowed_extra_body_keys
    assert "index" in spec.policy.allow_extra_tool_call_keys
    assert spec.policy.require_optional_nullable_keys is False
    diag = ModelDecodeDiagnostic(
        category="missing_optional_fields",
        recoverable=True,
        field_path="variants[0].aside",
        detail="missing nullable optional field",
        input_tokens=5349,
        output_tokens=2248,
    )
    assert diag.recoverable is True
