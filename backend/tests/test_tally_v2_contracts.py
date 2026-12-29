"""Phase 0.2 frozen contract verification suite (positive + single-mutation controls)."""
from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from app.tally.contracts import Constraint, Period
from app.tally.tsm.binding import Calendar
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
    ExecutionResultV2,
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
    RegistrationRecord,
    RosterBinding,
    RosterSourceRef,
    RuleLayer,
    ScanNode,
    TypedParam,
    WorkflowBindingV2,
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
    pop_p = PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"]))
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
        policy=AnalysisPolicyV2(compare="percentage_points", ratio=("num", "den")),
        binding=PhysicalBindingV2(
            calendar=Calendar(zone="Asia/Shanghai"),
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
            },
        ),
    )


def test_definition_graph_positive_and_r1_mutations():
    graph = _flagship_graph()
    assert graph.format == FORMAT_V2
    assert graph.topological_order() == ["num", "den", "result"]
    assert graph.glossary.value_label("region", " LEAD ") == "保留空格编码"
    wire = graph.wire()
    assert DefinitionGraph.model_validate(wire) == graph

    # Positive: draft_explore allows L1 exploration with no batch_controls/roster yet
    explore = DefinitionGraph.model_validate({
        **wire,
        "lifecycle": "draft_explore",
        "assurance": {"enterprise_floor": "L2", "minimum_publish_level": "L2", "batch_controls": []},
    })
    assert explore.lifecycle == "draft_explore"

    # Positive: published scalar release with WorkflowBindingV2
    scalar = DefinitionGraph(
        object_id="daily_kpi",
        name="日报指标",
        owner="ops",
        scalar_only=True,
        glossary=BusinessGlossary(),
        output="kpi",
        binding=PhysicalBindingV2(
            workflow=WorkflowBindingV2(
                workflow_id="wf_1",
                publication_event_id="pub_1",
                graph_version=1,
                manifest_digest="a" * 32,
                output_name="kpi",
                start_input="start_day",
            )
        ),
    )
    assert scalar.scalar_only is True

    # R1 P0 mutation: reversed ratio (den/num) for num/den MUST fail
    with pytest.raises(ValidationError, match="不等价"):
        DefinitionGraph.model_validate({**wire, "policy": {**wire["policy"], "ratio": ["den", "num"]}})

    # R1 P0 mutation: nested (kg + kg) - (CNY + CNY) with empty inner formula units MUST fail
    kg_wire = {
        **wire,
        "display_format": "number",
        "policy": {**wire["policy"], "compare": "difference", "ratio": None},
        "operands": {
            "a1": {**wire["operands"]["num"], "operand_id": "a1", "unit": "kg"},
            "a2": {**wire["operands"]["den"], "operand_id": "a2", "unit": "kg"},
            "b1": {**wire["operands"]["num"], "operand_id": "b1", "unit": "CNY"},
            "b2": {**wire["operands"]["den"], "operand_id": "b2", "unit": "CNY"},
        },
        "formulas": {
            "f_kg": {"node_id": "f_kg", "label": "重量和", "op": "add", "inputs": ["a1", "a2"], "unit": ""},
            "f_cny": {"node_id": "f_cny", "label": "金额和", "op": "add", "inputs": ["b1", "b2"], "unit": ""},
            "bad_net": {"node_id": "bad_net", "label": "非法相减", "op": "subtract", "inputs": ["f_kg", "f_cny"], "unit": ""},
        },
        "output": "bad_net",
    }
    with pytest.raises(ValidationError, match="不同单位"):
        DefinitionGraph.model_validate(kg_wire)

    # R1 P0 mutation: mismatched evaluation_scope.calendar_zone vs binding.calendar.zone MUST fail
    with pytest.raises(ValidationError, match="时区"):
        DefinitionGraph.model_validate({
            **wire,
            "binding": {**wire["binding"], "calendar": {"zone": "UTC"}},
        })

    # R1 P0 mutation: undated L2 control table (no control_day_column) MUST fail
    with pytest.raises(ValidationError, match="control_day_column"):
        BatchControlRef(source_id="pg_erp", fact_id="orders", control_table="ctrl_tbl", control_count_column="cnt")

    # R1 P0 mutation: L2 control referencing unknown fact MUST fail
    with pytest.raises(ValidationError, match="未知事实"):
        DefinitionGraph.model_validate({
            **wire,
            "assurance": {
                "enterprise_floor": "L2",
                "minimum_publish_level": "L2",
                "batch_controls": [{"source_id": "pg_erp", "fact_id": "ghost_fact", "watermark_column": "ts"}],
            },
        })

    # R1 P0 mutation: strict_exact rejects DOUBLE PRECISION & raw float literals
    with pytest.raises(ValidationError, match="strict_exact"):
        DefinitionGraph.model_validate({**wire, "numeric": {"mode": "strict_exact"}})
    with pytest.raises(ValidationError):
        PredicateLeaf(term_id="amount", op="gt", values=[1.5])  # type: ignore[list-item]

    # R1 P0 mutation: cyclic RuleLayer & missing scd2 columns MUST fail
    leaf_expr = PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"]))
    with pytest.raises(ValidationError, match="循环"):
        DefinitionGraph.model_validate({
            **wire,
            "rule_layers": [
                RuleLayer(layer_id="l1", overrides=["l2"], predicate=leaf_expr, provenance_ref="doc:1").wire(),
                RuleLayer(layer_id="l2", overrides=["l1"], predicate=leaf_expr, provenance_ref="doc:2").wire(),
            ],
        })
    with pytest.raises(ValidationError, match="scd2_interval"):
        EntityRelation(
            edge_id="e1", from_fact="orders", to_table="dim", to_source_id="pg_erp",
            role="region", join_keys=[("r", "id")], temporal_mode="scd2_interval",
        )


def test_logical_physical_plan_and_two_region_masking():
    period = Period(start=date(2026, 1, 1), end=date(2026, 2, 1))
    graph = _flagship_graph()
    nodes = {
        "scan_orders": ScanNode(
            node_id="scan_orders", fact_id="orders", source_id="pg_erp",
            table="public.sales_orders", period=period,
            projected_terms=["biz_day", "order_id", "region", "channel", "status", "amount"],
        ),
        "pop_filter": FilterNode(
            node_id="pop_filter", input_id="scan_orders", stage="population",
            predicate=graph.evaluation_scope.population,
        ),
        "agg": AggregateNode(
            node_id="agg", input_id="pop_filter", group_terms=["region"],
            accumulators=[
                AggregateAccumulator(operand_id="num", op="sum", measure_term="amount", filter_expr=graph.operands["num"].where),
                AggregateAccumulator(operand_id="den", op="sum", measure_term="amount"),
            ],
        ),
        "eval": FormulaEvalNode(node_id="eval", input_ids=["agg"], output_node="result"),
        "assurance": AssuranceCheckNode(node_id="assurance", input_id="eval", target_level="L2", allow_empty_days=True),
        "display_d": DisplayProjectNode(
            node_id="display_d", input_id="assurance",
            display=DisplaySpec(filters=[Constraint(dimension="region", op="in", members=["EAST"])]),
        ),
    }
    plan = LogicalPlan(release_id="rel_01", release_fingerprint="f" * 32, nodes=nodes, root_id="display_d", assurance_target="L2")
    assert plan.nodes["agg"].retain_parent_total is True

    # R1 P0 mutation: scan directly into DisplayProjectNode MUST fail
    with pytest.raises(ValidationError, match="非法算子顺序"):
        LogicalPlan(
            release_id="rel_01",
            release_fingerprint="f" * 32,
            nodes={
                "scan_orders": nodes["scan_orders"],
                "display_d": DisplayProjectNode(
                    node_id="display_d", input_id="scan_orders",
                    display=DisplaySpec(filters=[Constraint(dimension="region", op="in", members=["EAST"])]),
                ),
            },
            root_id="display_d",
        )

    # R1 P0 mutation: disabling retain_parent_total / preserve_parent_totals / check_before_population_filter MUST fail
    with pytest.raises(ValidationError):
        AggregateNode(node_id="agg", input_id="pop_filter", accumulators=[AggregateAccumulator(operand_id="den", op="sum", measure_term="amount")], retain_parent_total=False)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        AssuranceCheckNode(node_id="a", input_id="eval", target_level="L2", check_before_population_filter=False)  # type: ignore[arg-type]

    # R1 P0 mutation: TypedParam decimal rejects NaN/float and accepts exact canonical decimal string
    with pytest.raises(ValidationError):
        TypedParam(name="p1", kind="decimal", value="NaN")
    with pytest.raises(ValidationError):
        TypedParam(name="p2", kind="decimal", value=1.25)  # type: ignore[arg-type]
    assert TypedParam(name="p3", kind="decimal", value="1.00000000000000001").value == "1.00000000000000001"

    # R1 P0 mutation: PhysicalPlan statement with unpinned source or unpushed node MUST fail
    with pytest.raises(ValidationError, match="未固定"):
        PhysicalPlan(
            plan_id="plan_12345678",
            logical=plan,
            decision=PushdownDecision(engine="sql_pushdown", dialect="postgres", pushed_node_ids=["scan_orders", "pop_filter", "agg"], local_node_ids=["eval", "assurance", "display_d"]),
            numeric_policy=graph.numeric,
            actor_domain="tenant:default",
            source_pins={"pg_erp": "snap_1"},
            statements=[
                CompiledStatement(
                    source_id="unpinned_db", dialect="postgres",
                    sql="SELECT 1 FROM public.sales_orders", statement_digest="a" * 32,
                    node_ids=["scan_orders", "pop_filter", "agg"],
                )
            ],
        )

    # Positive: Two-region C06 conservation result preserving EAST +10pp and hidden WEST +10pp = +20pp
    receipt = AssuranceReceipt(
        achieved_level="L2", requested_level="L2", trust_label="L2 批次水位已闭合", control_digest="c" * 32
    )
    res = ExecutionResultV2(
        plan_id="plan_12345678",
        parent_total="1/2",
        parent_operands={"num": "50", "den": "100"},
        full_partitions=[{"region": "EAST", "num": "25", "den": "50"}, {"region": "WEST", "num": "25", "den": "50"}],
        displayed_rows=[{"region": "EAST", "contribution_pp": "10"}],
        hidden_net={"masked_members": 1, "contribution_pp": "10"},
        assurance=receipt,
    )
    assert res.hidden_net["contribution_pp"] == "10"

    # R1 P0 mutation: evidence-free L3 receipt MUST fail
    with pytest.raises(ValidationError, match="control_digest"):
        AssuranceReceipt(achieved_level="L3", requested_level="L3", trust_label="L3 独立清单完整")


def test_registration_lifecycle_d3_and_llm_invariants():
    # Positive: pending_trial registration -> sealed_trial -> active
    l3_roster = RosterBinding(
        mode="L3_roster_snapshot", source_id="roster_src", table="daily_roster",
        snapshot_id="snap_r1", content_digest="d" * 32, independent_attested=True,
    )
    cmd = RegistrationCommandV2(
        study_id="study_1", packet_id="pkt_12345678", expected_head_revision=2,
        option_digest="b" * 32, variant_index=0,
        period=Period(start=date(2026, 2, 1), end=date(2026, 3, 1)),
        roster_binding=l3_roster, assurance_level="L3",
        exception_dispositions=[ExceptionDisposition(item_id="ex_01", action="apply")],
        confirm_semantics=True, confirm_authority=True,
    )
    assert cmd.assurance_level == "L3"

    # R1 P0 mutation: active registration without sealed_trial_id MUST fail; L3 with L1 binding MUST fail
    with pytest.raises(ValidationError, match="sealed_trial_id"):
        RegistrationRecord(
            registration_id="reg_1", study_id="study_1", revision=3, action_id="act_1",
            status="active", sealed_trial_id=None, actor_id="u1", assurance_level="L3",
            authority_digest="e" * 32, definition_digest="f" * 32,
            roster_binding=l3_roster, period=Period(start=date(2026, 2, 1), end=date(2026, 3, 1)),
        )
    with pytest.raises(ValidationError, match="不一致"):
        RegistrationRecord(
            registration_id="reg_1", study_id="study_1", revision=3, action_id="act_1",
            status="active", sealed_trial_id="t_1", actor_id="u1", assurance_level="L3",
            authority_digest="e" * 32, definition_digest="f" * 32,
            roster_binding=RosterBinding(mode="L1_explore_only"),
            period=Period(start=date(2026, 2, 1), end=date(2026, 3, 1)),
        )

    # R1 P0 mutation: blank whitespace D3 evidence_ref MUST fail
    with pytest.raises(ValidationError, match="空白"):
        ObligationRecord(
            obligation_id="ob_1", study_id="study_1", revision=1,
            claim_kind="factual", control_key="roster", status="satisfied", evidence_refs=["   "],
        )

    # LLM protocol checks
    with pytest.raises(ValidationError, match="不能为空"):
        ModelCallSpec(
            stage="propose", destination_model="qwen/qwen4-35b-a3b", mode="native_tools_tolerant",
            tool_choice="required", messages=[{"role": "user", "content": "hi"}], tools=[],
        )
    with pytest.raises(ValidationError, match="ok"):
        ModelResponseEnvelope(ok=True, diagnostic=ModelDecodeDiagnostic(category="transport_error"))
    with pytest.raises(ValidationError, match="uncertain_dispatch"):
        ModelDecodeDiagnostic(category="uncertain_dispatch", recoverable=True)
