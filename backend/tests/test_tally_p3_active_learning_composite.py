"""Phase 3 composite proposals, pinned catalogs and blind extraction over intercepted HTTP."""
from copy import deepcopy
from hashlib import sha256
import json

from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from app.db.base import new_id
from app.db.models_tally import TallyHead, TallyRelease
from app.tally.contracts import Refusal, digest
from app.tally.host import (
    access, active_learning, agent, governance, learn_coverage, learn_inventory, learn_output, learn_reextract, learning,
    learning_checks, learning_turn,
)
from app.tally.tsm.knowledge import Proposal, PublishedMetric, semantic_projection
from app.tally.v2_contracts import DefinitionGraph
from tests import test_tally_p2_host_bitemporal_ui as host
from tests.test_tally_learning_runtime import task  # noqa: F401
from tests.test_tally_p3_native_tools import call
from tests.test_tally_p4_reextract import isolated, opened  # noqa: F401
from tests.test_tally_r4_guard_models import reply, wire  # noqa: F401
from tests.test_tally_v2_w1_protocol import completion, setup_model


TEXT = "按已发布的收入和成本计算毛利率，收入减成本后除以收入。"
DEEPSEEK = "deepseek-v4.1-flash-1214"
QWEN = "qwen/qwen4-35b-a3b"


def candidate():
    return dict(
        name="毛利率", unit="%", fact=None, roster=None, axes={}, types={}, question="", unresolved=[],
        variants=[dict(meaning="毛利占收入比例", quote=TEXT, population=None, left=None, right=None,
                       formulas=[dict(node_id="revenue", op="metric_ref", metric_ref="M1"),
                                 dict(node_id="cost", op="metric_ref", metric_ref="M2"),
                                 dict(node_id="gross", op="subtract", inputs=["revenue", "cost"]),
                                 dict(node_id="margin", op="divide", inputs=["gross", "revenue"])],
                       output="margin")],
        grounding=dict(version=1, claims=[dict(kind="requirement", slot="goal", quote=TEXT, field=None, table=None,
                                               op=None, values=None, start=None, variant=None, branch=None)]))


def response(mode, model, draft):
    data = deepcopy(draft)
    if learn_output.protocol(mode) in (*learn_output.NATIVE, "json_schema"):
        for key in ("axes", "types", "basis"):
            data[key] = [dict(key=k, value=v) for k, v in data.get(key, {}).items()]
        data.update(aside=[], issues=[], extra_facts=[], relations=[], rule_layers=[])
        for variant in data["variants"]:
            variant.update(relations=[], rule_layers=[])
            for node in variant["formulas"]:
                for k, v in dict(inputs=[], label="计算项", metric_ref=None, constant_value=None,
                                 unit="", denominator="positive").items():
                    node.setdefault(k, v)
        if mode == "json_schema":
            data = dict(action=dict(proposal=data))
        else:
            return completion(call("submit_proposal", data), model)
    return reply(json.dumps(data, ensure_ascii=False), model)


@pytest.fixture
async def catalog(isolated, tmp_path, monkeypatch):
    """Go through actual publication and access checks, including live registration and obligations."""
    t = isolated
    monkeypatch.setattr(host.settings, "data_dir", tmp_path)
    fixture = host.PhaseTwoFixture()
    fixture.s, fixture.actor = t.s, t.p
    await fixture.setup_sources()
    releases = [await fixture.publish(dict(host.proposal(roles=False), name=name)) for name in ("收入", "成本")]
    t.body = learning.Begin(materials=TEXT, zone="UTC", consent=t.body.consent,
                            published_metrics=[r.row.id for r in releases])
    t.releases = releases
    t.local = fixture.choices[0]
    return t


async def begin(t):
    return await opened(t, await learning.begin(t.s, t.p, t.body))


def derived_release(t, base, object_id, unit, *, version=1, divisor=None):
    """Seed a separate active binding with the fixture's live controls and an unlabeled output."""
    manifest = deepcopy(base.row.manifest)
    g = manifest["definition"]
    g.update(object_id=object_id, unit="", output="result")
    g["binding"]["key"] = f"binding_{version}"
    operand, = g["operands"].values()
    operand["unit"] = ""
    g["glossary"]["terms"][operand["measure_term"]]["unit"] = unit
    if divisor:
        factor = dict(op="metric_ref", metric_ref=dict(release_id=divisor.id, object_id=divisor.object_id,
                                                        version=divisor.version, fingerprint=divisor.fingerprint))
    else:
        factor = dict(op="constant", constant_value="2")
    g["formulas"] = dict(factor=dict(node_id="factor", label="系数", **factor),
                         result=dict(node_id="result", label="结果", op="divide" if divisor else "multiply",
                                     inputs=[operand["operand_id"], "factor"]))
    graph = DefinitionGraph.model_validate(g)
    rid, family = new_id(), governance.family(graph)
    manifest.update(release_id=rid, family=family, version=version, definition=graph.wire())
    row = TallyRelease(**access.signer(t.p), id=rid, family=family, space_id=graph.space_id, object_id=object_id,
                       binding_key=graph.binding.key, version=version, manifest=manifest, fingerprint=digest(manifest),
                       draft_id=new_id())
    t.s.add_all([row, TallyHead(family=family, release_id=rid)])
    return row


def binary_candidate(op):
    raw = candidate()
    raw["unit"] = ""
    variant, = raw["variants"]
    variant["formulas"].pop()
    variant["formulas"][-1]["op"] = op
    variant["output"] = "gross"
    return raw


@pytest.mark.parametrize("op", ["add", "subtract"])
async def test_begin_rejects_unlabeled_products_with_different_dimensions(catalog, wire, op):
    t = catalog
    money = derived_release(t, t.releases[0], "sales", "CNY")
    weight = derived_release(t, t.releases[1], "weight", "kg")
    await t.s.commit()
    t.body.published_metrics = [money.id, weight.id]
    wire.responses.extend(response("prompt", "unused", binary_candidate(op)) for _ in range(2))
    state, event, usage = await begin(t)
    assert state["proposal_failed"] and not state.get("proposal") and not learn_reextract.verify(event, usage)
    assert [m["decision"] for m in usage["models"]] == ["repair", "refused"]
    assert not usage["reads"]
    assert [state["published_metrics"][tag]["unit_map"] for tag in ("M1", "M2")] == [{"CNY": 1}, {"kg": 1}]
    assert all(b"unit_map" not in r.content and b"private_" not in r.content for r in wire.requests)


async def test_begin_rejects_sibling_revisions_in_one_variant(catalog, wire):
    t = catalog
    versions = [derived_release(t, release, "sales", "CNY", version=i)
                for i, release in enumerate(t.releases, 1)]
    await t.s.commit()
    t.body.published_metrics = [row.id for row in versions]
    wire.responses.extend(response("prompt", "unused", binary_candidate("add")) for _ in range(2))
    state, event, usage = await begin(t)
    assert state["proposal_failed"] and not state.get("proposal") and not learn_reextract.verify(event, usage)
    assert [m["decision"] for m in usage["models"]] == ["repair", "refused"]
    with pytest.raises(ValidationError, match="修订"):
        active_learning.candidate(state, binary_candidate("divide"))
    # Two independent alternatives may each use a different revision.
    raw = binary_candidate("add")
    variant, = raw["variants"]
    raw["variants"] = [dict(variant, formulas=[node], output=node["node_id"]) for node in variant["formulas"][:2]]
    raw["question"] = "采用哪一版销售额？"
    assert len(active_learning.candidate(state, raw)["proposal"]["variants"]) == 2


async def test_nested_metric_covers_host_generated_object_id(catalog, wire):
    t = catalog
    leaf = t.releases[0].row
    assert len(leaf.object_id) >= 34
    rate = derived_release(t, t.releases[1], "rate", "kg", divisor=leaf)
    await t.s.commit()
    t.body.published_metrics = [rate.id, leaf.id]
    raw = dict(binary_candidate("multiply"), unit="kg")
    wire.responses.extend(response("prompt", "unused", raw) for _ in range(2))
    state, event, usage = await begin(t)
    check_study(state, event, usage)
    assert state["published_metrics"]["M1"]["dependencies"] == {leaf.object_id: leaf.id}
    audit = learn_inventory.audit(event["task_id"], state)
    assert audit["missing"] == audit["rejected"] == 0
    assert len(wire.requests) == 2 and all(leaf.object_id not in req.content.decode() for req in wire.requests)


async def test_nested_units_and_transitive_revisions_are_pinned_but_never_prompted(catalog, wire):
    t = catalog
    sales, other = [derived_release(t, release, "sales", "CNY", version=i)
                    for i, release in enumerate(t.releases, 1)]
    rate = derived_release(t, t.releases[0], "rate", "kg", divisor=sales)
    await t.s.commit()
    t.body.published_metrics = [rate.id, sales.id]
    raw = dict(binary_candidate("multiply"), unit="kg")
    wire.responses.extend(response("prompt", "unused", raw) for _ in range(2))
    state, event, usage = await begin(t)
    check_study(state, event, usage)
    pin = state["proposal"]["variants"][0]["formulas"][0]["metric_ref"]
    assert pin["unit_map"] == {"kg": 1, "CNY": -1} and pin["dependencies"] == {"sales": sales.id}
    assert all(key not in req.content.decode() for req in wire.requests
               for key in ("unit_map", "dependencies", "private_", sales.id, rate.id))
    with pytest.raises(ValidationError, match="单位"):
        active_learning.candidate(state, dict(raw, unit="CNY"))
    changed = await learning.published_metrics(t.s, t.p, [rate.id, other.id], zone="UTC", object_id="parent")
    with pytest.raises(ValidationError, match="修订"):
        active_learning.candidate(dict(state, published_metrics=changed), raw)
    head = await t.s.get(TallyHead, sales.family)
    head.paused = True
    await t.s.commit()
    with pytest.raises(Refusal) as error:
        await learning.published_metrics(t.s, t.p, [rate.id], zone="UTC", object_id="parent")
    assert error.value.code == "paused"


def test_unlabeled_unit_requires_a_resolved_map_and_cannot_be_rewritten():
    state = inputs()
    money, cost = state["published_metrics"].values()
    money.update(unit="", unit_map={"CNY": 1})
    cost.update(unit="")
    raw = binary_candidate("add")
    with pytest.raises(ValidationError, match="量纲"):
        active_learning.candidate(state, raw)
    cost.update(unit_map={})
    with pytest.raises(ValidationError, match="单位"):
        active_learning.candidate(state, raw)
    cost.update(unit_map={"CNY": 1})
    a, b, _ = raw["variants"][0]["formulas"]
    a["unit"] = "CNY"
    assert active_learning.candidate(state, raw)["proposal"]
    b["unit"] = "kg"
    with pytest.raises(ValidationError, match="单位"):
        active_learning.candidate(state, raw)


def check_study(state, event, usage):
    record = state["independent_extraction"]
    assert record["protocol"] == "tally.independent/3" and record["prompt_version"] == 4
    assert record["task_protocol"] == state["learning_tasks"]["protocol"] == "tally.learning.tasks/3"
    assert learn_reextract.verify(event, usage)
    expected = semantic_projection(state["proposal"]).combined_digest
    assert record["semantic_projection"] == [expected, expected]
    assert state["learning_tasks"]["draft"]["options"][0]["semantic_projection"] == expected
    assert usage["published_metrics"] == dict(entries=2, digest=digest(state["published_metrics"]))
    assert not usage["reads"] and not state["probes"] and not state.get("trial")
    assert state["resources"]["used"]["queries"] == 0


async def test_pure_margin_through_supplement_and_blind_verification(catalog, wire):
    t = catalog
    primary, blind = candidate(), candidate()
    blind["variants"][0]["formulas"].reverse()
    wire.responses.extend([response("prompt", "unused", obj) for obj in (primary, blind)] * 2)
    state, event, usage = await begin(t)
    check_study(state, event, usage)
    assert not state["tables"] and not Proposal.model_validate(state["proposal"]).facts()
    assert not learn_reextract.review(state)["pending"]
    assert not any(g["reason"] == "missing_roster" for g in state["inquiry"]["gaps"])
    assert state["inventory"]["units"] == 3
    audit = learn_inventory.audit(event["task_id"], state)
    assert audit["missing"] == audit["rejected"] == 0 and audit["semantic_coverage"] == "unknown"
    for i, rel in enumerate(t.releases, 1):
        pin = state["proposal"]["variants"][0]["formulas"][i-1]["metric_ref"]
        assert pin == dict(metric_tag=f"M{i}", release_id=rel.row.id, object_id=rel.row.object_id,
                           fingerprint=rel.row.fingerprint, version=rel.row.version, unit="元")
    supplement = "另附原件，展示时保留小数点后两位。"
    result = await learning.respond(t.s, t.p, event["task_id"], learning.Continue(
        revision=1, response=supplement, answer_kind="fact", consent=t.body.consent))
    check_study(*await opened(t, result))
    assert len(wire.requests) == 4
    assert json.loads(json.loads(wire.requests[-1].content)["messages"][-1]["content"])["answers"] == [supplement]


def assert_portable(schema, *, strict):
    Draft202012Validator.check_schema(schema)
    assert not any(x in json.dumps(schema) for x in (
        "fingerprint", "release_id", "object_id", "prefixItems", "patternProperties", "pattern", "default"))

    def visit(node):
        assert set(node) <= {"type", "enum", "$ref", "$defs", "properties", "anyOf", "additionalProperties",
                             "required", "description", "items"}
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            if strict:
                assert set(node["required"]) == node["properties"].keys()
        for key in ("properties", "$defs"):
            for value in node.get(key, {}).values():
                visit(value)
        for child in node.get("anyOf", []):
            visit(child)
        if "items" in node:
            visit(node["items"])

    visit(schema)
    ref = schema["$defs"]["FormulaProposal"]["properties"]["metric_ref"]
    assert ref == dict(anyOf=[dict(type="string", enum=["M1", "M2"]), dict(type="null")])


@pytest.mark.parametrize(("model", "hint"), [(DEEPSEEK, "enable_thinking"), (QWEN, "none")])
@pytest.mark.parametrize("mode", ["tool_call", "native_tools_strict", "native_tools_tolerant", "json_schema",
                                  "json_object", "prompt_validated", "repair_only"])
async def test_dual_model_modes_over_real_http_boundary(catalog, wire, model, hint, mode):
    t = catalog
    await setup_model(t, model, mode)
    t.prov.extra = {**t.prov.extra, "reasoning_hint": hint}
    await t.s.commit()
    await t.s.refresh(t.prov)
    t.body.consent.destination = agent.destination(t.prov)
    t.body.share_trial = t.body.share_values = True
    if mode == "repair_only":
        wire.responses.append(reply("{", model))
    wire.responses.extend(response(mode, model, candidate()) for _ in range(2))
    state, event, usage = await begin(t)
    check_study(state, event, usage)
    assert len(wire.requests) == len(usage["models"]) == (3 if mode == "repair_only" else 2)
    assert all(m["http_status"] == 200 for m in usage["models"])
    if mode == "repair_only":
        assert usage["models"][0]["decision"] == "repair" and usage["models"][1]["correction"]
    for req in wire.requests:
        raw = req.content.decode()
        assert not any(secret in raw for r in t.releases for secret in (
            "private_", "source_id", r.row.id, r.row.fingerprint, r.row.object_id))
        body = json.loads(raw)
        assert body["model"] == model
        keys = {"enable_thinking", "thinking", "reasoning_effort", "chat_template_kwargs"} & body.keys()
        if model == DEEPSEEK:
            assert keys == {"enable_thinking"} and body["enable_thinking"] is False
        else:
            assert not keys
        if learn_output.protocol(mode) in learn_output.NATIVE:
            tool, = body["tools"]
            assert tool["function"]["name"] == "submit_proposal" and body["tool_choice"] == "required"
            assert_portable(tool["function"]["parameters"], strict=tool["function"]["strict"])
        elif mode == "json_schema":
            assert_portable(body["response_format"]["json_schema"]["schema"], strict=True)
        elif mode == "json_object":
            assert body["response_format"] == {"type": "json_object"}
        else:
            assert not {"tools", "response_format"} & body.keys()
    blind = json.loads(wire.requests[-1].content)["messages"]
    assert len(blind) == 2 and "毛利占收入比例" not in str(blind)
    context = json.loads(blind[-1]["content"])
    assert context == dict(materials=TEXT, answers=[], catalog=[], published_metrics={
        "M1": dict(name="收入", unit="元", assurance_level="L2"),
        "M2": dict(name="成本", unit="元", assurance_level="L2"),
    })


async def test_real_hybrid_local_operand_with_published_metric(catalog, wire):
    t = catalog
    t.body.sources = [t.local]
    draft = candidate()
    draft["fact"] = dict(table="T1", day="private_day", keys=["private_key"])
    draft["variants"][0]["left"] = dict(op="sum", field="private_amount", unit="元")
    nodes = draft["variants"][0]["formulas"]
    nodes.pop(1)
    nodes[1]["inputs"] = ["revenue", "left"]
    wire.responses.extend(response("prompt", "unused", draft) for _ in range(2))
    state, event, usage = await begin(t)
    check_study(state, event, usage)
    assert state["proposal"]["variants"][0]["left"]["field"] == "private_amount"
    assert not learn_reextract.review(state)["pending"]
    for change in [dict(unit="kg"), dict(field="hidden"), dict(fact_id="M1")]:
        invalid = deepcopy(draft)
        invalid["variants"][0]["left"].update(change)
        with pytest.raises((ValidationError, agent.Repair)):
            active_learning.candidate(state, invalid)


async def test_draft_fragments_are_withheld_from_every_blind_supplement(catalog, wire):
    t = catalog
    wire.responses.extend(response("prompt", "unused", candidate()) for _ in range(2))
    state, event, _ = await begin(t)
    fragments = [
        json.dumps(state["proposal"]["variants"][0]["formulas"][0]),
        r'\"metric_ref\"\n: \"M1\"', r'"\u006detric_tag": "M2"', "metric_refs: [",
        "“PUBLISHED_METRICS”：{", "'constant_value': '1/5'", json.dumps(state["proposal"]),
    ]
    for rev, fragment in enumerate(fragments, 1):
        wire.responses.extend(response("prompt", "unused", candidate()) for _ in range(2))
        result = await learning.respond(t.s, t.p, event["task_id"], learning.Continue(
            revision=rev, response="补充 PRIVATE_COPY " + fragment, answer_kind="fact", consent=t.body.consent))
        state, event, usage = await opened(t, result)
        check_study(state, event, usage)
        assert state["independent_extraction"]["withheld"] == list(range(rev))
        assert [i["path"] for i in learn_reextract.review(state)["pending"]] == [f"answers[{i}]" for i in range(rev)]
        assert "PRIVATE_COPY" not in wire.requests[-1].content.decode()
        assert json.loads(json.loads(wire.requests[-1].content)["messages"][-1]["content"])["answers"] == []


def test_complete_schema_key_filter_and_legacy_filter_separation():
    entry = dict.fromkeys(learn_reextract._ANSWER, "")
    entry.update(kind="supplement", answer_kind="fact", revision=2, actor="agent", prior_head="h")
    state = dict(materials=TEXT, answers=[entry], learning_events=[dict(
        head="h", actor_id="agent", revision=1, payload=dict(draft_fragments_complete=True, draft_fragments=[]))])
    keys = {"published_metrics", "metric_refs", "formula"}
    for model in (Proposal, PublishedMetric):
        schema = model.model_json_schema()
        for definition in (schema, *schema.get("$defs", {}).values()):
            keys.update(definition.get("properties", {}))
    for key in keys:
        entry["response"] = f'原件 “{key.upper()}”：'
        assert learn_reextract._withheld(state) == [0], key
    entry["response"] = '"metric_ref":"M1"'
    assert learn_reextract._withheld(state, phase3=False) == []


def inputs():
    return dict(object="margin", zone="UTC", materials=TEXT, tables={}, published_metrics={
        f"M{i}": PublishedMetric(name=name, unit="元", assurance_level="L2", release_id="rel_" + name,
                                object_id=name, version=1, fingerprint=digest(name)).wire()
        for i, name in enumerate(("rev", "cost"), 1)})


def test_formula_projection_ignores_aliases_but_binds_pins_and_ordered_operands():
    raw = candidate()
    state = inputs()
    original = active_learning.candidate(state, raw)["proposal"]
    projection = semantic_projection(original)
    swapped = deepcopy(state)
    swapped["published_metrics"] = {"M2": state["published_metrics"]["M1"], "M1": state["published_metrics"]["M2"]}
    reordered = candidate()
    reordered["variants"][0]["formulas"][0]["metric_ref"] = "M2"
    reordered["variants"][0]["formulas"][1]["metric_ref"] = "M1"
    assert projection == semantic_projection(active_learning.candidate(swapped, reordered)["proposal"])
    variant = raw["variants"][0]
    nodes = variant["formulas"]
    nodes[0].update(node_id="different", label="新名称")
    nodes[2]["inputs"][0] = nodes[3]["inputs"][1] = "different"
    nodes.reverse()
    assert projection == semantic_projection(active_learning.candidate(state, raw)["proposal"])
    nodes[1]["inputs"].reverse()
    assert projection != semantic_projection(active_learning.candidate(state, raw)["proposal"])
    nodes[1]["op"] = "add"
    with_add = semantic_projection(active_learning.candidate(state, raw)["proposal"])
    nodes[1]["inputs"].reverse()
    assert with_add == semantic_projection(active_learning.candidate(state, raw)["proposal"])
    for change in [dict(object_id="other"), dict(version=2), dict(release_id="changed"),
                   dict(fingerprint=digest("other"))]:
        changed = deepcopy(state)
        changed["published_metrics"]["M1"].update(change)
        assert projection != semantic_projection(active_learning.candidate(changed, candidate())["proposal"])
    for entry in state["published_metrics"].values():
        entry["unit"] = "USD"
    assert projection != semantic_projection(active_learning.candidate(state, candidate())["proposal"])


@pytest.mark.parametrize("change", [
    dict(metric_ref="M3"), dict(metric_ref="M0"), dict(metric_ref="revenue"),
    dict(metric_ref={"metric_tag": "M1"}), dict(metric_ref=None), dict(metric_ref="M1", unit="kg"),
    dict(inputs=["gross"]), dict(constant_value="1"), dict(node_id="left"), dict(node_id="cost"),
    dict(op="sum"), dict(release_id="invented"), dict(fingerprint="invented"),
])
def test_model_cannot_invent_a_pin_or_address_unselected_metrics(change):
    raw = candidate()
    raw["variants"][0]["formulas"][0].update(change)
    with pytest.raises(ValidationError):
        active_learning.candidate(inputs(), raw)


@pytest.mark.parametrize("change", [
    dict(inputs=[]), dict(inputs=["margin", "cost"]), dict(inputs=["missing", "cost"]),
    dict(inputs=["revenue", "revenue"]), dict(inputs=["revenue", "cost", "cost"]),
    dict(op="constant", constant_value="NaN", inputs=[]), dict(unit="USD"),
])
def test_malformed_disconnected_and_cyclic_formulas_rejected(change):
    raw = candidate()
    raw["variants"][0]["formulas"][2].update(change)
    with pytest.raises(ValidationError):
        active_learning.candidate(inputs(), raw)


@pytest.mark.parametrize("change", [
    dict(object_id="margin"), dict(lifecycle="draft_explore"), dict(assurance_level="L1"),
    dict(release_id="rel_rev"), dict(unit="USD"), dict(version=True), dict(table="private"),
])
def test_catalog_scope_publication_and_additive_units(change):
    state = inputs()
    state["published_metrics"]["M2"].update(change)
    for op in ("add", "subtract"):
        raw = candidate()
        raw["variants"][0]["formulas"][2]["op"] = op
        with pytest.raises(ValueError):
            active_learning.candidate(state, raw)


def test_constants_and_nested_dimensional_analysis_and_depth_bound():
    raw = candidate()
    variant = raw["variants"][0]
    nodes = variant["formulas"]
    nodes.extend([dict(node_id="scale", op="constant", constant_value="100"),
                  dict(node_id="percent", op="multiply", inputs=["margin", "scale"])])
    variant["output"] = "percent"
    p = semantic_projection(active_learning.candidate(inputs(), raw)["proposal"])
    nodes[-2]["constant_value"] = "100.00"
    assert p == semantic_projection(active_learning.candidate(inputs(), raw)["proposal"])
    nodes[-2]["constant_value"] = "invalid"
    with pytest.raises(ValidationError):
        active_learning.candidate(inputs(), raw)
    nodes[-2]["constant_value"] = "0"
    nodes[-1]["op"] = "divide"
    with pytest.raises(ValidationError):
        active_learning.candidate(inputs(), raw)
    nodes[-1]["op"] = "multiply"
    nodes[-2]["constant_value"] = "100"
    nodes.append(dict(node_id="mixed", op="add", inputs=["percent", "cost"]))
    variant["output"] = "mixed"
    with pytest.raises(ValidationError):
        active_learning.candidate(inputs(), raw)
    nodes.pop()
    for i in range(16):
        nodes.append(dict(node_id=f"step{i}", op="multiply", inputs=["percent" if not i else f"step{i-1}", "scale"]))
    variant["output"] = "step15"
    with pytest.raises(ValidationError):
        active_learning.candidate(inputs(), raw)


def test_inventory_checks_the_whole_pin_and_never_credits_a_wrong_coordinate():
    state = inputs()
    state.update(active_learning.candidate(state, candidate()))
    learn_inventory.pin("study", state)
    args = learn_inventory._inputs("study", state)
    plan = learn_coverage.inventory(**args)
    references = list(learn_inventory._references(state, plan["units"]))
    references[0]["value"]["fingerprint"] = digest("counterfeit")
    references[1]["position"]["metric_tag"] = "M1"
    assert [r["reason"] for r in learn_coverage.check(**args, citations=references)["rejected"]] == [
        "wrong_value", "wrong_position"]
    ref = state["proposal"]["variants"][0]["formulas"][0]["metric_ref"]
    ref["fingerprint"] = digest("counterfeit")
    with pytest.raises(Refusal, match="目录"):
        learn_inventory.audit("study", state)
    with pytest.raises(ValidationError):
        active_learning.candidate(state, state["proposal"])


@pytest.mark.parametrize(("field", "limit", "value"), [("dependencies", 96, "rel_leaf"), ("unit_map", 40, 1)])
def test_only_metric_pin_maps_allow_long_keys_in_sources_and_citations(field, limit, value):
    state = inputs()
    key = "x" * limit
    state["published_metrics"]["M1"].update(unit="", unit_map={})
    state["published_metrics"]["M1"][field] = {key: value}
    state.update(active_learning.candidate(state, binary_candidate("multiply")))
    args = learn_inventory._inputs("study", state)
    plan = learn_coverage.inventory(**args)
    refs = list(learn_inventory._references(state, plan["units"]))
    report = learn_coverage.check(**args, citations=refs)
    assert not report["missing"] and not report["rejected"]
    source = next(s for s in args["sources"] if s["source_id"] == "M1")
    citation = next(c for c in refs if c["source_id"] == "M1")
    for pin in (source["metric_ref"], citation["value"]):
        pin[field] = {key + "x": value}
        with pytest.raises(ValueError, match="coverage_field"):
            learn_coverage.check(**args, citations=refs)
        pin[field] = {key: value}
    changed = deepcopy(citation)
    changed["value"][field] = {key[:-1] + "y": value}
    assert learn_coverage.check(**args, citations=[changed])["rejected"] == [dict(index=0, reason="wrong_value")]
    with pytest.raises(ValueError, match="coverage_field"):
        learn_coverage.inventory(**dict(args, sources=[dict(source, metric_ref={"other": {"x" * 33: value}})]))
    text = next(c for c in refs if c["source_id"] == "original")
    for invalid in (dict(text, value={field: {key: value}}), dict(citation, position={field: {key: value}}),
                    dict(citation, value={"other": {"x" * 33: value}})):
        with pytest.raises(ValueError, match="coverage_field"):
            learn_coverage.check(**args, citations=[invalid])


async def test_live_catalog_scope_rechecked_before_replay_or_dispatch(catalog, wire):
    t = catalog
    releases = t.body.published_metrics
    for ids in [["no_such_release"], [releases[0]] * 2]:
        with pytest.raises(Refusal):
            await learning.begin(t.s, t.p, t.body.model_copy(update={"published_metrics": ids}))
    with pytest.raises(Refusal, match="时区"):
        await learning.begin(t.s, t.p, t.body.model_copy(update={"zone": "Asia/Shanghai"}))
    assert not wire.requests
    wire.responses.extend(response("prompt", "unused", candidate()) for _ in range(2))
    state, event, usage = await begin(t)
    check_study(state, event, usage)
    tampered = deepcopy(event)
    tampered["current"]["published_metrics"]["M2"]["version"] += 1
    assert not learn_reextract.verify(tampered, usage)
    with pytest.raises(Refusal):
        await learning.begin(t.s, t.p, learning.Begin(**{
            **t.body.wire(), "published_metrics": tampered["current"]["published_metrics"]}))
    tampered = deepcopy(event)
    record = tampered["current"]["independent_extraction"]
    record["protocol"] = "tally.independent/2"
    record["version"] = learn_reextract._version(tampered["current"], record)
    assert not learn_reextract.verify(tampered, dict(usage, independent_extraction=record["version"]))
    t.releases[0].head.paused = True
    await t.s.commit()
    with pytest.raises(Refusal) as error:
        await learning.respond(t.s, t.p, event["task_id"], learning.Continue(
            revision=1, response="补充说明", consent=t.body.consent))
    assert error.value.code == "paused" and len(wire.requests) == 2
    assert learn_reextract.verify(event, usage)  # Pure offline receipt verification.


async def test_blind_response_cannot_reuse_even_an_exact_pin_or_trigger_a_repair(catalog, wire):
    t = catalog
    snapshot = await learning.published_metrics(t.s, t.p, t.body.published_metrics, zone="UTC", object_id="new")
    t.body = learning.Begin(**{**t.body.wire(), "published_metrics": snapshot})
    forged = candidate()
    forged["variants"][0]["formulas"][0]["metric_ref"] = PublishedMetric.model_validate(snapshot["M1"]).pin("M1").wire()
    wire.responses.extend(response("prompt", "unused", draft) for draft in (candidate(), forged))
    state, event, usage = await begin(t)
    assert len(wire.requests) == 2 and not usage["reads"]
    assert state["independent_extraction"]["reason"] == "invalid_extraction"
    assert not learn_reextract.verify(event, usage)
    assert usage["models"][-1]["decision"] == "refused"
    assert t.releases[0].row.fingerprint not in json.dumps(usage)


async def test_valid_but_different_blind_formula_remains_a_review_difference(catalog, wire):
    other = candidate()
    other["variants"][0]["formulas"][2]["inputs"].reverse()
    wire.responses.extend(response("prompt", "unused", draft) for draft in (candidate(), other))
    state, event, usage = await begin(catalog)
    assert learn_reextract.verify(event, usage)
    first, second = state["independent_extraction"]["semantic_projection"]
    assert first != second
    assert "variants[0].formulas" in {p["path"] for p in learn_reextract.review(state)["pending"]}


async def test_native_rule_repair_retains_only_the_authorized_tag_menu(catalog, wire):
    t = catalog
    await setup_model(t, DEEPSEEK)
    bad = candidate()
    bad["variants"][0]["formulas"][0]["unit"] = "USD"
    patch = {k: v for k, v in candidate().items() if k in ("variants", "unit", "name", "grounding")}
    wire.responses.extend([response("tool_call", DEEPSEEK, bad),
                           completion(call("revise_rules", patch), DEEPSEEK),
                           response("tool_call", DEEPSEEK, candidate())])
    state, event, usage = await begin(t)
    check_study(state, event, usage)
    assert [m["decision"] for m in usage["models"]] == ["repair", "submit", "submit"]
    assert usage["models"][1]["repair_scope"] == "rules_with_grounding"
    repair, = json.loads(wire.requests[1].content)["tools"]
    assert repair["function"]["name"] == "revise_rules"
    assert_portable(repair["function"]["parameters"], strict=False)


@pytest.mark.parametrize("strict", [True, False])
def test_hybrid_schema_has_separate_table_and_metric_namespaces(strict):
    schema = learn_output.schema("independent", (), strict=strict, table_tags=("T1",), metric_tags=("M1", "M2"))
    assert_portable(schema, strict=strict)
    assert schema["$defs"]["Fact"]["properties"]["table"]["enum"] == ["T1"]
    field = schema["$defs"]["FormulaProposal"]["properties"]["metric_ref"]
    check = Draft202012Validator(field)
    assert check.is_valid("M2") and not check.is_valid("T1") and not check.is_valid("M3")
    assert not check.is_valid(inputs()["published_metrics"]["M1"])


async def test_metrics_only_read_guard_rejects_callbacks_even_with_value_sharing(catalog):
    t = catalog
    t.body.share_values = True
    metrics = await learning.published_metrics(t.s, t.p, t.body.published_metrics, zone="UTC", object_id="new")
    state = dict(tables={}, object="new", materials=TEXT, zone="UTC", published_metrics=metrics)
    turn = learning_turn.Turn(t.s, t.p, state, None, t.body, "begin")
    await turn.reserve()
    try:
        assert learning_checks.make_tools(t.s, t.p, state, turn) == []
        for kind in ("probe", "trial"):
            with pytest.raises(Refusal) as error:
                await turn.evidence(kind, {"table": "M1"}, lambda: pytest.fail("unauthorized read"))
            assert error.value.code == "permission" and not turn.usage["reads"]
    finally:
        await turn.abort(RuntimeError())


def test_literal_phase_one_and_two_replay_hashes():
    # Captured before the Phase 3 extensions, at e9ef130b.
    raw = dict(name="count", unit="items", axes={}, fact=dict(table="T1", keys=["k"], day="day"),
               variants=[dict(meaning="quantity", quote="events", left=dict(op="count"))])
    for change, wire_hash, projection in [
        ({}, "4e29ef3cb6a7cd0f62e85995536877fb53c5bbfefb4568d4603dd3fd6000af19",
         "9dcf230e70799983314e48051d8281b5fae9764600ee295813fd50b374029b95"),
        (dict(revision_mode="latest", revision_col="rev"),
         "ac0b4faf62897ae100fb175b20cba8a23242753a3c72e409107b160b3546a5e6",
         "3dbfb4d57291c2e89091f36b5671e9a9d0c3ec0c91409af95ee06385b36902c1"),
    ]:
        raw["fact"].update(change)
        assert digest(Proposal.model_validate(raw).wire()) == wire_hash
        assert semantic_projection(raw).combined_digest == projection
    for protocol, expected in [
        ("tally.independent/1", "f42a4a879068a7dae3dbc534d7fb12ca36d4ed7e7fbb55df659bc92ef26dede7"),
        ("tally.independent/2", "5a913a8f753e8766b9ac1cf907a01fd9caf4d0d7b43ac8c5c91d9976417961bb"),
    ]:
        prompt, _ = learn_reextract._messages(dict(materials="events", tables={}), "json_object", [], protocol=protocol)
        assert sha256(prompt.encode()).hexdigest() == expected
    for strict, expected in [
        (False, "469f03ef844f4a0368f303a78afa45b238dcf2497cb8d3738407476958552f75"),
        (True, "9dda10535f3cf2bcfd79bbc3f0872ca2e7df92884d90518761b6d76a78e809f9"),
    ]:
        assert digest(learn_output.schema("independent", (), strict=strict, table_tags=("T1",))) == expected
