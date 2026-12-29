"""Single-track graph compilation, read-only replay and exact TAE proofs on frozen V2 results."""
from copy import deepcopy
from fractions import Fraction
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.tally import editions
from app.tally.contracts import AnalysisOptions, Refusal, Request, digest
from app.tally.tae.analysis import analyze_v2, compare
from app.tally.tae.contributions import apply_display_mask, contributions
from app.tally.tae.version import VersionEvidence, allocate_v2
from app.tally.tse.aggregate import aggregate
from app.tally.tsm.binding import Definition
from app.tally.tsm.glossary import GlossaryRenderer
from app.tally.tsm.graph import compile_rule
from app.tally.tsm.identity import meaning, restatement
from app.tally.tsm.ir import compile_authoring, compile_proposal
from app.tally.tsm.legacy import LegacyDecoder
from app.tally.tsm.model import ModelRevision
from app.tally.v2_contracts import (
    AnalysisPolicyV2, AssurancePolicy, AssuranceReceipt, BatchControlRef, BusinessGlossary,
    DisplaySpec, EntityRelation, ExecutionRequestV2, ExecutionResultV2, GlossaryTerm, NumericPolicy,
    PredicateExpr, PredicateLeaf, RuleLayer,
)
from app.tally.v2_contracts import GlossaryRenderer as RenderingContract
from app.tally.v2_contracts import LegacyDecoder as DecodingContract

JAN = {"start": "2025-01-01", "end": "2025-02-01"}
FEB = {"start": "2025-02-01", "end": "2025-03-01"}
FIELDS = {"priv_day": "day", "priv_order": "order", "priv_region": "region", "priv_channel": "channel",
          "priv_state": "status", "priv_gross": "revenue", "priv_cost": "cost"}
TABLES = {"f": {"table": "private_table", "source_id": "private_source", "snapshot_id": "s1",
                "columns": dict(priv_day="DATE", priv_order="UUID", priv_region="TEXT", priv_channel="TEXT",
                                priv_state="TEXT", priv_gross="DEC(14,2)", priv_cost="MONEY")}}


def vocabulary():
    def term(key, name, kind, value_kind, unit="", **labels):
        return GlossaryTerm(term_id=key, display_name=name, kind=kind, value_kind=value_kind, unit=unit,
                            codebook=labels, business_meaning="PRIVATE_PROSE")

    entries = [
        term("day", "业务日", "date", "date"), term("order", "订单", "identity", "identity"),
        term("region", "大区", "dimension", "code", EAST="华东", WEST="华西"),
        term("channel", "渠道", "dimension", "code", ONLINE="线上", STORE="门店"),
        term("status", "订单状态", "attribute", "code", paid="已支付", refunded="已退款"),
        term("revenue", "销售额", "measure", "number", "元"), term("cost", "成本", "measure", "number", "元"),
    ]
    return BusinessGlossary(terms={t.term_id: t for t in entries})


def proposal():
    return dict(
        name="线上销售占比", unit="%", fact=dict(table="f", day="priv_day", keys=["priv_order"]),
        axes={"priv_region": "大区", "priv_channel": "渠道"},
        types=dict.fromkeys(["priv_region", "priv_channel", "priv_state"], "code"),
        variants=[dict(
            meaning="PRIVATE_UNVERIFIED_MEANING", quote="PRIVATE_QUOTE",
            population=[[dict(field="priv_state", op="eq", values=["paid"])]],
            left=dict(op="sum", field="priv_gross", where=[[dict(field="priv_channel", op="eq", values=["ONLINE"]),
                                                          dict(field="priv_gross", op="gt", values=[0])]]),
            right=dict(op="sum", field="priv_gross"))],
    )


def flagship(**changes):
    params = dict(tables=TABLES, object_id="share", owner="finance", space_id="ledger", readers=["ops"],
                  reader_groups=["sales"], glossary=vocabulary(), term_ids=FIELDS,
                  assurance=AssurancePolicy(batch_controls=[BatchControlRef(
                      source_id="private_source", fact_id="base", watermark_column="priv_watermark")]),
                  lifecycle="published")
    return compile_proposal(proposal(), **{**params, **changes})


def result(plan, operands, total, rows=(), **replay):
    return ExecutionResultV2(
        plan_id="plan_v2_" + plan, parent_operands=operands, parent_total=total,
        full_partitions=list(rows), displayed_rows=[{"region": "EAST", "value": "999999"}],
        hidden_net={"unverified": "999999"},
        assurance=AssuranceReceipt(achieved_level="L2", requested_level="L2", trust_label="L2 closed",
                                   control_digest="proof-" + plan),
        replay_material=replay,
    )


def pair():
    base, target = (result(side, {"left": str(2 * n), "right": "100"}, str(Fraction(n, 50)),
                           [dict(region=v, left=str(n), right="50", support=5) for v in ("EAST", "WEST")])
                    for side, n in (("reference", 15), ("target", 25)))
    return base, target


def request(groups=("region",), display=None):
    return ExecutionRequestV2(release_id="release", period=FEB, reference_period=JAN,
                              groups=list(groups), display=display)


def test_definition_graph_compiles_distinct_population_and_local_scopes_with_access_and_proofs():
    layer = RuleLayer(layer_id="approved", provenance_ref="PRIVATE_RULE",
                      predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="order", op="present")))
    relation = EntityRelation(edge_id="seller", role="seller", from_fact="base", to_table="private_other",
                              to_source_id="second", join_keys=[("priv_order", "priv_order")])
    numeric = NumericPolicy(mode="bounded_decimal", decimal_scale=4)
    graph = flagship(rule_layers=[layer], relations={"seller": relation}, numeric=numeric, min_group_size=3)
    assert graph.space_id == "ledger" and graph.binding.reader_groups == ["sales"]
    assert graph.policy.ratio == ("left", "right") and graph.policy.min_group_size == 3
    assert graph.evaluation_scope.population.referenced_terms() == {"status"}
    assert graph.operands["left"].where.referenced_terms() == {"channel", "revenue"}
    assert graph.facts["base"].population is graph.operands["right"].where is None
    assert graph.binding.relations == {"seller": relation} and graph.rule_layers == [layer]
    assert graph.numeric == numeric and graph.assurance.batch_controls[0].watermark_column == "priv_watermark"
    assert compile_authoring(graph.wire()) == graph
    assert not any(k in str(graph.wire()) for k in ("PRIVATE_UNVERIFIED_MEANING", "PRIVATE_QUOTE"))
    with pytest.raises(ValidationError):
        flagship(assurance=AssurancePolicy())


def test_flagship_full_parent_and_partition_are_proved_before_east_only_display():
    graph = flagship()
    base, target = pair()
    original = [r.wire() for r in (base, target)]
    full = contributions(graph, base, target, ratio=True, groups=["region"])
    assert full["total"] == full["delta"] == "20"
    assert [(r["members"], r["net"]) for r in full["rows"]] == [(["EAST"], "10"), (["WEST"], "10")]
    mask = DisplaySpec(filters=[dict(dimension="region", members=["EAST"])])
    view = apply_display_mask(full, mask)
    assert view["parents"] == full["parents"] and view["partition"] == full["partition"]
    assert view["total"] == "20" and view["visible_net"] == view["hidden_net"] == "10"
    assert len(view["rows"]) == 1 and view["rows"][0]["members"] == ["EAST"]
    assert view["rows"][0]["weights"] == ["1/2", "1/2"]
    assert len(full["rows"]) == 2 and [r.wire() for r in (base, target)] == original
    analysis = analyze_v2(graph, request(display=mask), target, base,
                          options=AnalysisOptions(operations=["C06", "C07"]))
    assert analysis["status"] == "complete" and analysis["missing"] == []
    assert (analysis["comparison"]["base"], analysis["comparison"]["current"]) == ("3/10", "1/2")
    assert "31" in analysis["comparison"]["note"] and "28" in analysis["comparison"]["note"]
    assert all(check["code"] == "verified" for check in analysis["checks"])
    assert analysis["views"]["C06"]["hidden_net"] == "10"
    assert analysis["views"]["C06"]["total"] == analysis["views"]["C07"]["total"] == "20"
    assert analysis["receipts"]["C06"]["observed"]["target"]["assurance"]["trust_label"] == "L2 closed"
    assert analysis["edition"] == editions.active("analysis", unified=True)["edition"]
    # A hidden missing cell may never be repaired from the visible total.
    target.full_partitions.pop()
    bad = analyze_v2(graph, request(display=mask), target, base, options=AnalysisOptions(operations=["C06"]))
    assert bad["missing"] == ["C06"] and bad["checks"][-1]["code"] == "parent_mismatch"


def test_mask_is_separate_from_scope_and_preserves_signed_hidden_offsets():
    display = DisplaySpec(filters=[dict(dimension="region", op="exclude", members=["WEST"])],
                          order_by="contribution_abs_desc", limit=1)
    q = Request(release_id="r", period=FEB, display=display.wire())
    assert q.display == display and q.filters == [] and q.wire()["display"] == display.wire()
    assert "display" not in Request(release_id="r", period=FEB).wire()
    base, target = pair()
    target.full_partitions[0]["left"], target.full_partitions[1]["left"] = "45", "5"
    masked = contributions(flagship(), base, target, ratio=True, groups=["region"], display=display)
    assert (masked["visible_net"], masked["hidden_net"], masked["delta"]) == ("30", "-10", "20")
    with pytest.raises(Refusal):
        apply_display_mask(masked, display)
    with pytest.raises(Refusal):
        contributions(flagship(), base, target, ratio=True, groups=["region"],
                      display=DisplaySpec(filters=[dict(dimension="channel", members=["ONLINE"])]))


def test_approved_wording_exposes_exact_aggregate_and_labels_only():
    graph = flagship()
    renderer = GlossaryRenderer()
    assert isinstance(renderer, RenderingContract)
    modified = graph.wire()
    modified["operands"]["left"]["measure_term"] = "cost"
    modified["binding"]["facts"]["base"]["term_columns"]["cost"] = "priv_cost"
    modified["evaluation_scope"]["population"]["leaf"]["values"] = ["refunded"]
    revised = compile_authoring(modified)
    text, population = renderer.render_definition(graph)
    diff = renderer.render_diff(graph, revised)
    assert "求和（销售额）" in text and "订单状态" in population and "已支付" in population
    assert all(word in diff for word in ("求和（销售额）", "求和（成本）", "已支付", "已退款"))
    assert not any(word in text + population + diff for word in ("priv_", "private_", "PRIVATE_", "paid", "refunded"))
    assert renderer.render_diff(graph, graph) != diff
    assert renderer.render_diff(graph, revised) == diff
    for field, value, word in [
        ("numeric", dict(mode="bounded_decimal", decimal_scale=4), "4 位"),
        ("assurance", {**graph.assurance.wire(), "allow_empty_days": False}, "不允许空日"),
    ]:
        change = renderer.render_diff(graph, compile_authoring({**graph.wire(), field: value}))
        assert word in change and "priv_" not in change
    edited = graph.model_copy(deep=True)
    edited.provenance["meaning"] = "PRIVATE_VOLUME"
    edited.name = edited.operands["left"].label = "PRIVATE_TEXT"
    assert renderer.render_definition(edited) == (text, population)
    assert meaning(edited) == meaning(graph)
    assert set(restatement(graph, revised, ["region"])) == {"operands", "evaluation_scope"}


def linear_model(op="subtract"):
    return ModelRevision.model_validate(dict(
        object_id="net", name="Net Sales", owner="Finance", basis="Ledger", population="Sales", unit="USD",
        dimensions={"region": dict(entity="area", role="area", label="Region")},
        facts={"sales": dict(label="Sales", grain="receipt")},
        measures={k: dict(label=k, fact="sales", unit="USD") for k in ("Gross", "Refunds")},
        formulas={"Net_Sales": dict(label="Net Sales", op=op, inputs=["Gross", "Refunds"])}, output="Net_Sales",
    ))


@pytest.mark.parametrize(("op", "net"), [("subtract", "15"), ("add", "25")])
def test_c05_linear_formulas_reconstruct_each_primitive_on_both_sides(op, net):
    m = linear_model(op)
    assert m.additive(m.output)

    def side(gross, returns):
        rows = [dict(id=k, day="2025-02-01", at="12", members={"region": k}, labels={"region": k},
                     values={"Gross": g, "Refunds": r})
                for k, g, r in (("EAST", gross, returns), ("WEST", 40, 5))]
        return aggregate(m, {"sales": rows}, {"days": 1}, ["region"])

    base, target = side(60, 10), side(80, 15)
    assert contributions(m, base, target, ratio=False)["total"] == net
    # Equal shifts in Gross and Refunds cancel from net sales but violate both parent proofs.
    target["cells"][0]["states"]["Gross"]["value"] = "81"
    target["cells"][0]["states"]["Refunds"]["value"] = "16"
    with pytest.raises(Refusal) as info:
        contributions(m, base, target, ratio=False)
    assert info.value.code == "parent_mismatch"
    invalid = m.wire()
    invalid["measures"]["Gross"]["unit"] = "kg"
    with pytest.raises(ValidationError):
        ModelRevision.model_validate(invalid)


def test_c04_rejects_unequal_windows_unless_full_month_disclosure_or_daily_rates():
    base, target = pair()
    reject = flagship(policy=AnalysisPolicyV2(compare="percentage_points", unequal_months="reject"))
    failed = analyze_v2(reject, request(), target, base, options=AnalysisOptions(operations=["C04"]))
    assert failed["missing"] == ["C04"] and failed["checks"][-1]["code"] == "calendar_mismatch"
    model = linear_model()
    assert "unequal_months" not in model.wire()["policy"]

    def endpoint(period, days, value):
        return dict(id=str(days), window={**period, "days": days}, parent={"value": value},
                    kind="actual", scope="same", release="r", coverage={"base": {"complete": True}})

    a, b = endpoint(FEB, 28, "560"), endpoint(JAN, 31, "310")
    model.policy.unequal_months = "daily_rate"
    daily = compare(model, a, b)
    assert (daily["base"], daily["current"], daily["value"], daily["unit"]) == ("10", "20", "10", "USD/天")
    model.policy.unequal_months = "calendar_month"
    assert compare(model, a, b)["value"] == "250"
    with pytest.raises(Refusal):
        compare(model, endpoint({**FEB, "start": "2025-02-02"}, 27, "560"), b)


def test_learned_graph_joint_search_and_cross_version_restated_allocations():
    graph = flagship()
    base, target = pair()
    for item in (base, target):
        for row in item.full_partitions:
            row["channel"] = "ONLINE"
    analysis = analyze_v2(graph, request(("region", "channel")), target, base,
                          options=AnalysisOptions(operations=["C08"]))
    assert analysis["status"] == "complete"
    assert analysis["views"]["C08"]["coverage"]["union"] == "20"
    # A real rule change alters the numerator. All four coordinates carry the
    # input snapshot and release of their own governed evaluation.
    revised = graph.model_copy(deep=True)
    revised.operands["left"].where = None
    cells = {}
    for k, n in (("00", "30"), ("01", "50"), ("10", "100"), ("11", "100")):
        cells[k] = result(k, {"left": n, "right": "100"}, str(Fraction(int(n), 100)),
                          release_id="release_" + k[0], period=(JAN, FEB)[int(k[1])],
                          actor_domain="ledger", source_pins={"s": k[1]})
    allocation = allocate_v2(graph, revised, cells, "symmetric")
    assert (allocation["inputs"], allocation["rules"], allocation["delta"]) == ("10", "60", "70")
    assert allocate_v2(graph, revised, {k: cells[k] for k in ("10", "11")}, "restate")["restated"] == "0"
    req = ExecutionRequestV2(release_id="release_1", period=FEB, purpose="restate")
    version = VersionEvidence(graph, cells, "symmetric")
    cross = analyze_v2(revised, req, cells["11"], options=AnalysisOptions(operations=["C10"]), version=version)
    assert cross["status"] == "complete" and cross["views"]["C10"]["delta"] == "70"
    cells["01"].replay_material["source_pins"] = {"s": "other"}
    with pytest.raises(Refusal):
        allocate_v2(graph, revised, cells, "symmetric")


def test_decoder_preserves_both_original_seals_and_scalar_workflow():
    decoder = LegacyDecoder()
    assert isinstance(decoder, DecodingContract)
    manual = Definition(model=linear_model(), binding=dict(
        basis="original", space_id="ledger", reader_groups=["ops"], implementations=[dict(kind="tables", facts={
            "sales": dict(table="private", date_column="priv_day", key=["priv_order"], source_id="source",
                          roles={"region": dict(column="priv_region")}, fields={"Gross": "priv_gross", "Refunds": "priv_cost"})
        })]))
    task = SimpleNamespace(id="test", revision=1, state=dict(object="share", tables=TABLES, proposal=proposal()))
    scoped = compile_rule(task, 0, "ops", review={"basis": "authorized"})
    assert {"C07", "C08", "C10"} <= set(scoped.model.policy.allowed)
    scalar = Definition.model_validate(dict(
        model=dict(object_id="daily", name="Daily", owner="Finance", basis="test", population="all", output="daily"),
        binding=dict(basis="workflow", implementations=[dict(kind="workflow", workflow_id="wf", version=3,
                     publication_id="published", manifest="a" * 64, card_id="card", metric_id="metric",
                     start_input="start", equivalence="approved")]),
    ))
    for fmt, source in (("tallygraph/1", manual), ("tallygraph/scoped-2", scoped), ("tallygraph/1", scalar)):
        manifest = {"release_id": "old", "version": 2, "format": fmt, "definition": source.wire()}
        saved = deepcopy(manifest)
        assert decoder.can_decode(manifest)
        wrapper = decoder.decode(manifest)
        assert wrapper.fingerprint == wrapper.legacy_fingerprint == digest(saved)
        assert wrapper.legacy_manifest == saved == manifest
        graph = wrapper.definition
        assert graph == decoder.to_definition_graph(source.wire())
        assert graph.format == "tallygraph/2" and graph.lifecycle == "draft_explore"
        assert wrapper.legacy_format == fmt and wrapper.release_id == "old" and wrapper.version == 2
        if source is scoped:
            assert graph.operands["left"].where and graph.evaluation_scope.population
            assert graph.policy.ratio == ("left", "right")
        if source is manual:
            assert graph.space_id == "ledger" and graph.binding.reader_groups == ["ops"]
            assert graph.is_linear_additive("Net_Sales")
        if source is scalar:
            assert graph.scalar_only and graph.binding.workflow.manifest_digest == "a" * 64
        wrapper.legacy_manifest.clear()
        assert manifest == saved
        assert not decoder.can_decode(graph.wire())


def test_v2_linear_c05_and_executor_per_fact_membership_proofs_before_mask():
    before = flagship().wire()
    before["unit"] = "元"
    before["display_format"] = "number"
    before["policy"].update(compare="difference", ratio=None)
    before["binding"]["facts"]["base"]["term_columns"]["cost"] = "priv_cost"
    before["operands"] = {
        k: dict(operand_id=k, label=k, fact_id="base", measure_term=term, unit="元")
        for k, term in (("Gross", "revenue"), ("Refunds", "cost"))
    }
    before["formulas"] = {"Net_Sales": dict(node_id="Net_Sales", label="净销售额", op="subtract",
                                           inputs=["Gross", "Refunds"])}
    before["output"] = "Net_Sales"
    graph = compile_authoring(before)
    assert graph.is_linear_additive(graph.output)

    def sealed(side, gross, refunds):
        rows = []
        for region, g, r in (("EAST", gross, refunds), ("WEST", 20, 5)):
            operands = {"Gross": str(g), "Refunds": str(r)}
            rows.append(dict(region=region, groups={"region": region}, members=[region], operands=operands,
                             value=str(g-r), support={"base": 8}, **operands))
        return result(side, {"Gross": str(gross + 20), "Refunds": str(refunds + 5)},
                      str(gross - refunds + 15), rows, groups=["region"], side=side,
                      parent_support={"base": 16}, partition_digest=digest(rows))

    base, target = sealed("reference", 50, 10), sealed("target", 70, 15)
    options = AnalysisOptions(operations=["C05", "C07"])
    analysis = analyze_v2(graph, request(), target, base, options=options)
    assert analysis["status"] == "complete"
    assert analysis["views"]["C05"]["total"] == analysis["views"]["C07"]["total"] == "15"
    assert all("assurance" in row["payload"] for row in analysis["claims"])
    # Preserve every amount and the outer checksum, but drop one member.
    target.full_partitions[1]["support"]["base"] -= 1
    target.replay_material["partition_digest"] = digest(target.full_partitions)
    with pytest.raises(Refusal) as exc:
        analyze_v2(graph, request(), target, base, options=options)
    assert exc.value.code == "membership_gap"
