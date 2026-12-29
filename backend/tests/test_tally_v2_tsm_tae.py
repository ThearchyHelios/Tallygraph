"""Single-track graph compilation, read-only replay and exact TAE proofs on frozen V2 results."""
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.tally import editions
from app.tally.contracts import AnalysisOptions, Refusal, Request, digest
from app.tally.tae.analysis import analyze_v2, compare
from app.tally.tae.contributions import apply_display_mask, contributions
from app.tally.tae.requirements import execution_endpoint
from app.tally.tae.version import VersionEvidence, allocate_v2
from app.tally.tse.aggregate import aggregate
from app.tally.tse.calendar import locate
from app.tally.tsm import predicates
from app.tally.tsm.binding import Calendar, Definition
from app.tally.tsm.evaluation import evaluate
from app.tally.tsm.glossary import GlossaryRenderer
from app.tally.tsm.graph import compile_rule, decode
from app.tally.tsm.identity import executable_identity, execution_coordinates, meaning, restatement
from app.tally.tsm.ir import compile_authoring, compile_proposal
from app.tally.tsm.legacy import LegacyDecoder
from app.tally.tsm.model import ModelRevision
from app.tally.v2_contracts import (
    AnalysisPolicyV2, AssurancePolicy, AssuranceReceipt, BatchControlRef, BusinessGlossary,
    DisplaySpec, EntityRelation, ExecutionRequestV2, ExecutionResultV2, GlossaryTerm, NumericPolicy,
    PredicateExpr, PredicateLeaf, ReleaseWrapperV2, RuleLayer,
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


def result(plan, operands, total, rows=(), *, graph, query, side, **replay):
    sealed = {**execution_coordinates(graph, query, side), "release_fingerprint": digest(graph.wire()),
              "source_pins": {"private_source": "s1"}, "actor_domain": "ledger", "partition_digest": digest(rows),
              "parent_support": {"base": 10}, **replay}
    return ExecutionResultV2(
        plan_id="plan_v2_" + plan, parent_operands=operands, parent_total=total,
        full_partitions=list(rows), displayed_rows=[{"region": "EAST", "value": "999999"}],
        hidden_net={"unverified": "999999"},
        assurance=AssuranceReceipt(achieved_level="L2", requested_level="L2", trust_label="L2 closed",
                                   control_digest="proof-" + plan),
        replay_material=sealed,
    )


def pair(graph=None, *, groups=("region",), current=(25, 25)):
    graph = graph or flagship()
    query = request(groups)

    def endpoint(side, values):
        rows = [dict(region=v, left=str(n), right="50", support={"base": 5})
                for v, n in zip(("EAST", "WEST"), values, strict=True)]
        if "channel" in groups:
            for row in rows:
                row["channel"] = "ONLINE"
        return result(side, {"left": str(sum(values)), "right": "100"}, str(Fraction(sum(values), 100)),
                      rows, graph=graph, query=query, side=side)

    return endpoint("reference", (15, 15)), endpoint("target", current)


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
    with pytest.raises(Refusal) as error:
        analyze_v2(graph, request(display=mask), target, base, options=AnalysisOptions(operations=["C06"]))
    assert error.value.code == "membership_gap"


def test_mask_is_separate_from_scope_and_preserves_signed_hidden_offsets():
    display = DisplaySpec(filters=[dict(dimension="region", op="exclude", members=["WEST"])],
                          order_by="contribution_abs_desc", limit=1)
    q = Request(release_id="r", period=FEB, display=display.wire())
    assert q.display == display and q.filters == [] and q.wire()["display"] == display.wire()
    assert "display" not in Request(release_id="r", period=FEB).wire()
    base, target = pair(current=(45, 5))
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
    reject = flagship(policy=AnalysisPolicyV2(compare="percentage_points", unequal_months="reject"))
    base, target = pair(reject)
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


def test_learned_graph_joint_search_ranks_complete_marginals_before_display_limit():
    graph = flagship()
    groups = ("region", "channel")
    base, target = pair(graph, groups=groups)
    options = AnalysisOptions(operations=["C06", "C08"])
    analysis = analyze_v2(graph, request(groups), target, base, options=options)
    assert analysis["status"] == "complete"
    full = analysis["views"]["C08"]
    assert full["coverage"]["union"] == "20"
    limited = analyze_v2(graph, request(groups, DisplaySpec(limit=1)), target, base, options=options)
    assert len(limited["views"]["C06"]["rows"]) == 1
    ranked = limited["views"]["C08"]
    assert ranked["complete"] and ranked["search_scope"] == "global"
    assert ranked["candidates"] == full["candidates"][:1]
    assert ranked["candidates"][0]["predicate"] == {"channel": "ONLINE"}
    assert ranked["candidates"][0]["global"] == "20"
    assert ranked["coverage"]["union"] == "20"


def versions(revised=None, *, revised_values=("100", "100")):
    graph = flagship()
    # A real rule change alters the numerator. All four coordinates carry the
    # input snapshot and release of their own governed evaluation.
    if revised is None:
        revised = graph.model_copy(deep=True)
        revised.operands["left"].where = None
    releases = [ReleaseWrapperV2(release_id=f"release_{i}", space_id=g.space_id, version=i+1, definition=g,
                                 fingerprint=digest(["release", i, g.wire()])) for i, g in enumerate((graph, revised))]
    cells = {}
    for k, n in (("00", "30"), ("01", "50"), ("10", revised_values[0]), ("11", revised_values[1])):
        release = releases[int(k[0])]
        q = ExecutionRequestV2(release_id=release.release_id, period=FEB, reference_period=JAN, purpose="restate")
        cells[k] = result(k, {"left": n, "right": "100"}, str(Fraction(int(n), 100)), graph=release.definition,
                          query=q, side=("reference", "target")[int(k[1])], release_fingerprint=release.fingerprint)
    return *releases, cells


def test_learned_graph_cross_version_restated_allocations():
    graph, revised, cells = versions()
    allocation = allocate_v2(graph, revised, cells, "symmetric")
    assert (allocation["inputs"], allocation["rules"], allocation["delta"]) == ("10", "60", "70")
    assert allocate_v2(graph, revised, {k: cells[k] for k in ("10", "11")}, "restate")["restated"] == "0"
    req = ExecutionRequestV2(release_id="release_1", period=FEB, purpose="restate")
    version = VersionEvidence(graph, cells, "symmetric")
    cross = analyze_v2(revised, req, cells["11"], options=AnalysisOptions(operations=["C10"]), version=version)
    assert cross["status"] == "complete" and cross["views"]["C10"]["delta"] == "70"
    cells["01"].replay_material["source_pins"] = {"private_source": "other"}
    with pytest.raises(Refusal):
        allocate_v2(graph, revised, cells, "symmetric")


def historical():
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
    return manual, scoped, scalar


def test_decoder_preserves_both_original_seals_and_scalar_workflow():
    decoder = LegacyDecoder()
    assert isinstance(decoder, DecodingContract)
    manual, scoped, scalar = historical()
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


def linear_graph():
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
    return compile_authoring(before)


def test_v2_linear_c05_and_executor_per_fact_membership_proofs_before_mask():
    graph = linear_graph()
    assert graph.is_linear_additive(graph.output)

    def sealed(side, gross, refunds):
        rows = []
        for region, g, r in (("EAST", gross, refunds), ("WEST", 20, 5)):
            operands = {"Gross": str(g), "Refunds": str(r)}
            rows.append(dict(region=region, groups={"region": region}, members=[region], operands=operands,
                             value=str(g-r), support={"base": 8}, **operands))
        return result(side, {"Gross": str(gross + 20), "Refunds": str(refunds + 5)},
                      str(gross - refunds + 15), rows, graph=graph, query=request(), side=side,
                      parent_support={"base": 16})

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


def test_sealed_unfiltered_pair_cannot_be_relabelled_as_store_asof_purpose_or_another_release():
    graph = flagship()
    base, target = pair(graph)
    store = PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="channel", op="eq", values=["STORE"]))
    options = AnalysisOptions(operations=["C06"])
    assert analyze_v2(graph, request(), target, base, options=options)["views"]["C06"]["total"] == "20"
    for changes in ({"scope_filters": store}, {"as_of": "2025-03-01T00:00:00Z"},
                    {"purpose": "restate"}, {"release_id": "other"}):
        altered = ExecutionRequestV2.model_validate({**request().wire(), **changes})
        with pytest.raises(Refusal) as error:
            analyze_v2(graph, altered, target, base, options=options)
        assert error.value.code == "different_scope"
    for k in ("scope_filters", "as_of", "purpose", "release_id", "release_fingerprint", "graph_fingerprint",
              "period", "side", "groups", "actor_domain", "source_pins"):
        altered = target.model_copy(deep=True)
        del altered.replay_material[k]
        with pytest.raises(Refusal):
            analyze_v2(graph, request(), altered, base, options=options)
    # Agreement between endpoints alone cannot attest a graph or a pinned snapshot.
    for key, value in (("source_pins", {"private_source": "s2"}), ("release_fingerprint", "a" * 64),
                       ("graph_fingerprint", "b" * 64)):
        a, b = deepcopy((base, target))
        for endpoint in (a, b):
            endpoint.replay_material[key] = value
        with pytest.raises(Refusal):
            analyze_v2(graph, request(), b, a, options=options)
    modified = graph.model_copy(deep=True)
    modified.operands["left"].where = None
    with pytest.raises(Refusal):
        analyze_v2(modified, request(), target, base, options=options)


def test_adapted_endpoints_keep_their_sealed_domain_and_partition_identity_for_direct_accounting():
    graph = flagship()
    base, target = pair(graph)
    a, b = (execution_endpoint(graph, row, ["region"]) for row in (base, target))
    assert contributions(graph, a, b, ratio=True)["total"] == "20"
    target.replay_material["actor_domain"] = "other-reader"
    other = execution_endpoint(graph, target, ["region"])
    with pytest.raises(Refusal) as error:
        contributions(graph, a, other, ratio=True)
    assert error.value.code == "different_scope"
    b["partition"]["full_partition"] = "unrelated"
    with pytest.raises(Refusal) as error:
        contributions(graph, a, b, ratio=True)
    assert error.value.code == "membership_gap"


@pytest.mark.parametrize("operation", ["C05", "C06", "C08"])
def test_redistribution_cannot_delete_the_partition_digest_or_per_fact_parent_support(operation):
    groups = ("region", "channel") if operation == "C08" else ("region",)
    graph = flagship()
    if operation == "C05":
        graph = linear_graph()
        base, target = (result(side, {"Gross": str(n * 2), "Refunds": "0"}, str(n * 2),
                               [dict(region=v, Gross=str(n), Refunds="0", support={"base": 5})
                                for v in ("EAST", "WEST")], graph=graph, query=request(), side=side)
                        for side, n in (("reference", 15), ("target", 25)))
        operand = "Gross"
    else:
        base, target = pair(graph, groups=groups)
        operand = "left"
    q = request(groups, DisplaySpec(filters=[dict(dimension="region", members=["EAST"])]))
    options = AnalysisOptions(operations=[operation])
    assert analyze_v2(graph, q, target, base, options=options)["status"] == "complete"
    redistributed = target.model_copy(deep=True)
    east, west = redistributed.full_partitions
    east[operand], west[operand] = "45", "5"
    for missing in (False, True):
        if missing:
            del redistributed.replay_material["partition_digest"]
        with pytest.raises(Refusal) as error:
            analyze_v2(graph, q, redistributed, base, options=options)
        assert error.value.code == "membership_gap"
    # A valid row digest cannot replace independent per-fact membership evidence.
    del target.replay_material["parent_support"]
    target.full_partitions[1]["support"]["base"] -= 1
    target.replay_material["partition_digest"] = digest(target.full_partitions)
    with pytest.raises(Refusal) as error:
        analyze_v2(graph, q, target, base, options=options)
    assert error.value.code == "membership_gap"


def test_zero_support_cannot_contribute_and_count_must_be_integral_and_within_fact_support():
    graph = flagship()
    graph.facts["base"].missing_group = "structural_zero"
    base, target = pair(graph)
    target.full_partitions[0]["support"]["base"] = 0
    target.full_partitions[1]["support"]["base"] = 10
    target.replay_material["partition_digest"] = digest(target.full_partitions)
    with pytest.raises(Refusal) as error:
        contributions(graph, base, target, ratio=True)
    assert error.value.code == "membership_gap"

    wire = linear_graph().wire()
    wire.update(operands={"n": dict(operand_id="n", label="件数", op="count", fact_id="base", unit="件")},
                output="n", formulas={}, unit="件")
    count = compile_authoring(wire)

    def counts(side, a, b):
        rows = [dict(region=v, n=n, support={"base": 5}) for v, n in (("EAST", a), ("WEST", b))]
        total = str(Fraction(a) + Fraction(b))
        return result(side, {"n": total}, total, rows, graph=count, query=request(), side=side)

    base = counts("reference", "5", "5")
    assert contributions(count, base, counts("target", "5", "5"), ratio=False)["total"] == "0"
    for a, b in (("-1/2", "21/2"), ("1/2", "9/2"), ("6", "4"), ("-1", "5"), ("5", "6")):
        with pytest.raises(Refusal) as error:
            contributions(count, base, counts("target", a, b), ratio=False)
        assert error.value.code == "invalid_count"


def test_c10_identical_input_requires_identical_observations_and_both_release_identities():
    before, after, all_cells = versions()
    ordered = {k: all_cells[k] for k in ("00", "01", "11")}
    assert allocate_v2(before, after, ordered, "ordered")["inputs"] == "20"
    for k in ordered:
        for field in ("release_id", "release_fingerprint"):
            altered = deepcopy(ordered)
            altered[k].replay_material[field] = "incorrect_release_identity"
            with pytest.raises(Refusal) as error:
                allocate_v2(before, after, altered, "ordered")
            assert error.value.code == "release_mismatch"
    ordered["00"].replay_material["period"] = FEB
    with pytest.raises(Refusal) as error:
        allocate_v2(before, after, ordered, "ordered")
    assert error.value.code == "inconsistent_observation"
    ordered["00"].parent_total = "1/2"
    ordered["00"].parent_operands["left"] = "50"
    assert allocate_v2(before, after, ordered, "ordered")["inputs"] == "0"
    # Even a matching ratio cannot hide different primitive observations.
    ordered["00"].parent_operands.update(left="100", right="200")
    with pytest.raises(Refusal) as error:
        allocate_v2(before, after, ordered, "ordered")
    assert error.value.code == "inconsistent_observation"


def test_c10_restatement_cannot_contradict_the_same_sealed_c04_reference():
    revised = flagship()
    revised.operands["left"].where = PredicateExpr(
        op="leaf", leaf=PredicateLeaf(term_id="channel", op="eq", values=["STORE"]))
    before, after, cells = versions(revised, revised_values=("30", "60"))
    version = VersionEvidence(before, {k: cells[k] for k in ("10", "11")})
    query = ExecutionRequestV2(release_id=after.release_id, period=FEB, reference_period=JAN, purpose="restate")
    options = AnalysisOptions(operations=["C04", "C10"])
    reference = cells["10"].model_copy(deep=True)
    valid = analyze_v2(after, query, cells["11"], reference, options=options, version=version)
    assert valid["status"] == "complete"
    assert valid["comparison"]["value"] == valid["views"]["C10"]["restated"] == "30"

    # Same plan, release, window, pins, scope and assurance, yet C04 alone now reports -30 pp.
    reference.parent_total = "9/10"
    reference.parent_operands["left"] = "90"
    assert analyze_v2(after, query, cells["11"], reference)["comparison"]["value"] == "-30"
    with pytest.raises(Refusal) as error:
        analyze_v2(after, query, cells["11"], reference, options=options, version=version)
    assert error.value.code == "inconsistent_observation"
    reference.parent_total = "3/10"
    reference.parent_operands.update(left="60", right="200")
    with pytest.raises(Refusal) as error:
        analyze_v2(after, query, cells["11"], reference, options=options, version=version)
    assert error.value.code == "inconsistent_observation"


@pytest.mark.parametrize(("mode", "keys"), [("ordered", ("00", "01", "11")), ("restate", ("10", "11")),
                                           ("symmetric", ("00", "01", "10", "11"))])
def test_c10_input_zero_must_use_the_requested_reference_window(mode, keys):
    before, after, cells = versions()
    version = VersionEvidence(before, {k: cells[k].model_copy(deep=True) for k in keys}, mode)
    query = ExecutionRequestV2(release_id=after.release_id, period=FEB, reference_period=JAN, purpose="restate")
    options = AnalysisOptions(operations=["C10"])
    valid = analyze_v2(after, query, cells["11"], cells["10"], options=options, version=version)
    assert valid["status"] == "complete"
    # Even a mutually consistent pair of off-request cells must fail closed.
    for key, cell in version.cells.items():
        if key[1] == "0":
            cell.replay_material["period"] = {"start": "2024-12-01", "end": "2025-01-01"}
    with pytest.raises(Refusal) as error:
        analyze_v2(after, query, cells["11"], cells["10"], options=options, version=version)
    assert error.value.code == "different_scope"


def test_paired_restatement_uses_the_c04_calendar_and_daily_quantity():
    for mode in ("calendar_month", "reject", "daily_rate"):
        before, after, _ = versions()
        for release in (before, after):
            release.definition.policy.unequal_months = mode
            release.fingerprint = digest(release.definition.wire())
        query = ExecutionRequestV2(release_id=after.release_id, purpose="restate", period=FEB,
                                   reference_period={**JAN, "start": "2025-01-02"})
        cells = {key: result(key, {"left": value, "right": "100"}, str(Fraction(int(value), 100)),
                             graph=after.definition, query=query, side=side, release_fingerprint=after.fingerprint)
                 for key, side, value in (("10", "reference", "30"), ("11", "target", "56"))}
        compared = analyze_v2(after, query, cells["11"], cells["10"], options=AnalysisOptions(operations=["C10"]),
                              version=VersionEvidence(before, cells))
        if mode == "daily_rate":
            view = compared["views"]["C10"]
            assert view["restated"] == compared["comparison"]["value"] == "1"
            assert view["unit"] == compared["comparison"]["unit"] and view["unit"].endswith("/天")
        else:
            assert {"C04", "C10"} <= set(compared["missing"])
            assert "C10" not in compared["views"] and not any(c["kind"] == "C10" for c in compared["claims"])


def test_c10_cannot_attribute_a_change_in_value_to_a_rename_or_other_presentation_edits():
    revised = flagship()
    revised.name = "改名后的线上销售占比"
    before, after, cells = versions(revised, revised_values=("30", "50"))
    ordered = {k: cells[k] for k in ("00", "01", "11")}
    assert ordered["01"].replay_material["graph_fingerprint"] != ordered["11"].replay_material["graph_fingerprint"]
    assert executable_identity(before.definition) == executable_identity(after.definition)
    assert allocate_v2(before, after, ordered, "ordered")["rules"] == "0"
    ordered["11"].parent_total = "7/10"
    ordered["11"].parent_operands["left"] = "70"
    with pytest.raises(Refusal) as error:
        allocate_v2(before, after, ordered, "ordered")
    assert error.value.code == "inconsistent_observation"

    labels = revised.model_copy(deep=True)
    labels.aliases = ["新名称"]
    labels.facts["base"].label = labels.operands["left"].label = labels.formulas["result"].label = "新标签"
    labels.glossary.terms["channel"].codebook["ONLINE"] = "线上渠道"
    labels.glossary.terms["channel"].display_name = "销售渠道"
    labels.glossary.version = "2.0"
    labels.digits += 1
    assert executable_identity(labels) == executable_identity(revised)
    labels.binding.facts["base"].term_columns["revenue"] = "priv_cost"
    assert executable_identity(labels) != executable_identity(revised)


def test_historical_manifest_digest_row_identity_and_replay_only_scalar_cannot_be_overridden():
    decoder = LegacyDecoder()
    scalar = historical()[2]
    manifest = dict(format="tallygraph/1", release_id="old", family="daily", version=2, definition=scalar.wire())
    seal = digest(manifest)
    row = dict(id="old", family="daily", version=2, manifest=manifest, fingerprint=seal)
    saved = deepcopy(row)
    release = decoder.decode(row, fingerprint=seal)
    assert release.legacy_manifest == manifest and release.legacy_fingerprint == seal
    assert decoder.decode({**manifest, "fingerprint": seal}) == release
    for override in ({"fingerprint": "a" * 64}, {"release_id": "other"}, {"version": 3}):
        with pytest.raises(Refusal) as error:
            decoder.decode(row, **override)
        assert error.value.code == "manifest_mismatch"
    tampered = deepcopy(row)
    tampered["manifest"]["definition"]["model"]["name"] = "Another output"
    for bad in (tampered, {**row, "id": "wrong"}, {**row, "family": "wrong"}, {**row, "version": 3},
                {**row, "fingerprint": "b" * 64}, {**tampered["manifest"], "fingerprint": seal}):
        assert not decoder.can_decode(bad)
        with pytest.raises(Refusal) as error:
            decoder.to_definition_graph(bad)
        assert error.value.code == "manifest_mismatch"
    assert row == saved
    published = {**release.definition.wire(), "lifecycle": "published"}
    for load in (decode, compile_authoring):
        with pytest.raises(Refusal) as error:
            load(published)
        assert error.value.code == "legacy_replay"


@pytest.mark.parametrize(("op", "values"), [("gt", ["B"]), ("in", ["A", 2])])
def test_historical_source_only_predicates_are_explicit_manifest_only_replay(op, values):
    manual = historical()[0].wire()
    manual["binding"]["implementations"][0]["facts"]["sales"]["predicates"] = [
        dict(column="priv_channel", op=op, values=values)]
    # Confirm the counterexample really is accepted by the original manual binding.
    Definition.model_validate(manual)
    saved = deepcopy(manual)
    decoder = LegacyDecoder()
    assert not decoder.can_decode(manual)
    with pytest.raises(Refusal) as error:
        decoder.decode(manual)
    assert error.value.code == "manifest_only" and manual == saved


def test_historical_labels_and_unlabelled_member_diffs_never_publish_physical_names_or_prose():
    manual, scoped, _ = historical()
    manual.model.measures["Gross"].label = "SUM(priv_gross)"
    manual.model.dimensions["region"].label = "priv_region"
    manual.model.facts["sales"].population = {"region": ["priv_region"]}
    for role, column in scoped.program.roles.items():
        scoped.model.dimensions[role].label = column
    renderer = GlossaryRenderer()
    decoder = LegacyDecoder()
    graphs = [decoder.decode(source.wire()).definition for source in (manual, scoped)]
    for graph in graphs:
        text, population = renderer.render_definition(graph)
        names = [term.display_name for term in graph.glossary.terms.values()]
        assert "字段#" in text and "维度" in text
        assert not any(raw in text + population + str(names) for raw in ("priv_", "PRIVATE_", "SUM("))
    original = graphs[0]
    diffs = []
    for code in ("priv_channel", "priv_cost"):
        other = original.model_copy(deep=True)
        other.facts["sales"].population.leaf.values = [code]
        diffs.append(renderer.render_diff(original, other))
    assert diffs[0] != diffs[1] and all("成员#" in diff and "priv_" not in diff for diff in diffs)
    remapped = []
    for field in ("priv_other_1", "priv_other_2"):
        other = original.model_copy(deep=True)
        other.binding.facts["sales"].term_columns["Gross"] = field
        remapped.append(renderer.render_diff(original, other))
    assert remapped[0] != remapped[1] and all("priv_" not in diff for diff in remapped)


@pytest.mark.parametrize("index", [0, 1, 2], ids=["manual", "scoped", "scalar"])
def test_historical_units_use_neutral_labels_in_descriptions_and_diffs_without_changing_seals(index):
    decoder, renderer = LegacyDecoder(), GlossaryRenderer()
    source = historical()[index]
    fmt = "tallygraph/scoped-2" if index == 1 else "tallygraph/1"
    graphs = []
    for unit in ("priv_gross", "priv_cost"):
        source.model.unit = unit
        for node in (*source.model.measures.values(), *source.model.formulas.values()):
            node.unit = unit
        manifest = dict(format=fmt, release_id="old", version=1, definition=source.wire())
        saved = deepcopy(manifest)
        release = decoder.decode(manifest, fingerprint=digest(saved))
        graph = release.definition
        text, population = renderer.render_definition(graph)
        assert graph.display_format == source.model.format and graph.policy.compare == source.model.policy.compare
        assert "单位#" in text and "priv_" not in text + population
        assert all("priv_" not in term.unit for term in graph.glossary.terms.values())
        assert release.legacy_manifest == saved == manifest and release.fingerprint == digest(saved)
        graphs.append(graph)
    diff = renderer.render_diff(*graphs)
    assert "单位#" in diff and "priv_" not in diff
    assert diff != renderer.render_diff(graphs[0], graphs[0])
    assert "元" in renderer.render_definition(flagship())[0]


def test_calendar_diff_discloses_cutoff_zone_shifts_and_exceptions_that_change_business_day():
    renderer = GlossaryRenderer()
    midnight = flagship(calendar=Calendar(zone="Asia/Shanghai"))
    six = flagship(calendar=Calendar(zone="Asia/Shanghai", cutoff="06:00"))
    stamp = "2025-02-01T03:00:00"
    assert [str(locate(stamp, "local_time", g.binding.calendar)[0]) for g in (midnight, six)] == [
        "2025-02-01", "2025-01-31"]
    diff = renderer.render_diff(midnight, six)
    assert all(word in diff for word in ("切日", "00:00", "06:00", "Asia/Shanghai"))
    changed = flagship(calendar=Calendar(zone="UTC", cutoff="06:00", shifts={"priv_am": "06:00", "priv_pm": "18:00"},
                                         exceptions={"2025-02-01": "07:00"}, require_closed=True,
                                         closed_through="2025-02-28"))
    detail = renderer.render_diff(six, changed)
    assert all(word in detail for word in ("UTC", "班次", "18:00", "2025-02-01", "07:00", "2025-02-28"))
    assert "priv_" not in detail and "07:00" in renderer.render_definition(changed)[0]


def test_units_cannot_be_relabelled_at_measure_operand_or_net_sales_output():
    vocabulary_kg = vocabulary()
    vocabulary_kg.terms["revenue"].unit = "kg"
    single = proposal()
    single["unit"] = "元"
    del single["variants"][0]["right"]
    with pytest.raises(Refusal) as error:
        compile_proposal(single, object_id="total", owner="ops", tables=TABLES, glossary=vocabulary_kg,
                         term_ids=FIELDS)
    assert error.value.code == "unit_mismatch"
    graph = flagship().wire()
    graph["operands"]["left"]["unit"] = "kg"
    with pytest.raises(Refusal) as error:
        compile_authoring(graph)
    assert error.value.code == "unit_mismatch"
    graph = linear_graph()
    graph.unit = "hours"
    with pytest.raises(Refusal) as error:
        evaluate(graph, {"Gross": Fraction(100), "Refunds": Fraction(10)})
    assert error.value.code == "unit_mismatch"
    with pytest.raises(Refusal) as error:
        compile_authoring(graph)
    assert error.value.code == "unit_mismatch"
    base, target = (result(side, {"Gross": "100", "Refunds": "10"}, "90",
                           [dict(region="EAST", Gross="100", Refunds="10", support={"base": 10})],
                           graph=graph, query=request(), side=side) for side in ("reference", "target"))
    with pytest.raises(Refusal) as error:
        analyze_v2(graph, request(), target, base, options=AnalysisOptions(operations=["C05", "C07"]))
    assert error.value.code == "unit_mismatch"


def test_opt_out_suppresses_hidden_summary_even_for_signed_offsets_and_joint_search():
    graph = flagship()
    groups = ("region", "channel")
    base, target = pair(graph, groups=groups, current=(45, 5))
    display = DisplaySpec(filters=[dict(dimension="region", members=["EAST"])], include_hidden_summary=False)
    analysis = analyze_v2(graph, request(groups, display), target, base,
                          options=AnalysisOptions(operations=["C06", "C08"]))
    assert analysis["status"] == "complete"
    view = analysis["views"]["C06"]
    assert view["check"] == "verified" and view["delta"] == "20" and view["rows"][0]["net"] == "30"
    assert not {"hidden_net", "hidden_count", "positive", "negative", "offset", "totals"} & view.keys()
    assert "hidden_net" not in str(analysis) and "hidden_count" not in str(analysis)
    ranked = analysis["views"]["C08"]
    assert "uncovered" not in ranked["coverage"] and "basis_table" not in ranked
    assert all(c["predicate"].get("region") == "EAST" for c in ranked["candidates"])
    assert "WEST" not in str(analysis)
    target.full_partitions.pop()
    with pytest.raises(Refusal) as error:
        analyze_v2(graph, request(groups, display), target, base, options=AnalysisOptions(operations=["C06"]))
    assert error.value.code == "membership_gap"


@pytest.mark.parametrize("op", ["present", "is_null"])
def test_numeric_presence_validates_nan_and_infinity_before_null_shortcuts(op):
    spec = predicates.domain("DECIMAL(14,2)")
    expr = PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amount", op=op))
    condition = predicates.condition_expr(expr, {"amount": spec})
    assert condition.truth({"amount": None}) is (op == "is_null")
    assert condition.truth({"amount": Decimal("0")}) is (op == "present")
    for invalid in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), "NaN", "Inf", float("nan")):
        with pytest.raises(Refusal):
            condition.truth({"amount": invalid})
