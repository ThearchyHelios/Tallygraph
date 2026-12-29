"""Phase 2 proposal, blind receipt and metered probe tests on disposable local sources."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from app.api.deps import Principal
from app.db.base import SessionLocal
from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning, agent, learn_inquiry, learn_native, learn_output, learn_reextract, learn_tasks
from app.tally.host import learning, learning_checks
from app.tally.tsm.knowledge import Proposal, RelationCandidate, semantic_projection
from app.tally.v2_contracts import (
    ExecutionRequestV2, ProbeContrastSummary, RelationProbeSpec, RosterBinding, SemanticProjectionDigest, TemporalProbeSpec,
)
from tests.test_tally_learning_checks import Turn
from tests.test_tally_learning_runtime import task, turn as reserved_turn  # noqa: F401
from tests.test_tally_p3_model_output import configure, native, plain, proposal
from tests.test_tally_p3_native_tools import call
from tests.test_tally_p4_reextract import begin, isolated, opened  # noqa: F401
from tests.test_tally_r4_guard_models import wire  # noqa: F401
from tests.test_tally_v2_w1_protocol import completion, setup_model

PERIOD = dict(start="2025-01-01", end="2025-01-11")
EDGE = dict(
    role="order_dept", dimension_table="T2", join_keys=[dict(fact_col="employee", dim_col="emp")],
    temporal_mode="scd2_interval", temporal_anchor="fact_day", valid_from_col="vf", valid_to_col="vt",
    known_at_col="seen", exposed_field="dept", unmatched_policy="reject",
)
AS_OF = "2025-01-07T17:00:00Z"
FACT_CONTROLS = dict(fact_key_cols=["oid"], fact_revision_mode="latest", fact_revision_col="rev",
                     fact_cancelled_col="voided", fact_known_at_col="seen")
RELATION = dict(table="T1", fact_day_col="d", period=PERIOD, **FACT_CONTROLS,
                **{k: v for k, v in EDGE.items() if k != "unmatched_policy"})
TEMPORAL = dict(table="T3", day_col="d", key_cols=["id"], revision_col="rev", cancelled_col="voided",
                known_at_col="seen", revision_mode="increments", require_continuous_increments=True)
QUOTE = "按订单发生时的部门计数，计划另计。"


def probe_wire(spec):
    # Strict tools require explicit nulls for optional controls omitted on the receipt wire.
    wire = spec.wire()
    return {k: wire.get(k, getattr(spec, k)) for k in RelationProbeSpec.model_fields}


def leaf(value):
    return dict(op="leaf", leaf=dict(term_id="d", op="eq", values=[f"2025-01-{value:02d}"]))


def candidate():
    return dict(
        name="部门指标", unit="项", axes={},
        fact=dict(table="T1", keys=["oid"], day="d", revision_mode="latest", revision_col="rev",
                  known_at_col="seen", cancelled_col="voided", moved_day_policy="reject_moved_day"),
        extra_facts=[dict(fact_id="plan", table="T3", keys=["id"], day="d")],
        relations=[deepcopy(EDGE), dict(EDGE, role="end_dept", temporal_anchor="period_end")],
        rule_layers=[dict(layer_id="global", predicate=leaf(1), provenance_ref="section1"),
                     dict(layer_id="later", predicate=leaf(2), effect="include", applies_to=leaf(3),
                          overrides=["global"], effective=PERIOD, provenance_ref="section2")],
        variants=[dict(meaning="完成率", quote=QUOTE, left=dict(op="count"),
                       right=dict(op="sum", field="target", fact_id="plan"))],
    )


def test_original_proposal_wire_and_portable_schema():
    legacy = dict(name="原口径", unit="项", fact=dict(table="T1", day="d", keys=["id"]),
                  axes={}, types={}, roster=None, unresolved=[], question="",
                  variants=[dict(meaning="计数", quote=QUOTE, population=[], right=None,
                                 left=dict(op="count", field=None, where=[]))])
    assert Proposal.model_validate(legacy).wire() == legacy
    assert not Proposal.model_validate(legacy).extended()
    assert '"prefixItems":' not in json.dumps(Proposal.model_json_schema())
    assert Proposal.model_validate(candidate()).extended()
    malformed = candidate()
    malformed["relations"][0]["join_keys"] = [["employee", "emp"]]
    with pytest.raises(ValidationError):
        Proposal.model_validate(malformed)


@pytest.mark.parametrize(("section", "change", "component"), [
    ("fact", dict(moved_day_policy="day_scoped"), "facts_digest"),
    ("fact", dict(revision_mode="increments"), "facts_digest"),
    ("fact", dict(known_at_col="other"), "facts_digest"),
    ("extra_facts", dict(missing_group="structural_zero"), "facts_digest"),
    ("relations", dict(temporal_mode="static"), "relations_digest"),
    ("relations", dict(temporal_anchor="as_of_date"), "relations_digest"),
    ("relations", dict(unmatched_policy="allow_null"), "relations_digest"),
    ("relations", dict(role="new_role"), "relations_digest"),
    ("rule_layers", dict(effect="exclude"), "rule_layers_digest"),
    ("rule_layers", dict(target_scope="left"), "rule_layers_digest"),
    ("rule_layers", dict(applies_to=leaf(4)), "rule_layers_digest"),
    ("rule_layers", dict(effective=PERIOD), "rule_layers_digest"),
    ("rule_layers", dict(overrides=["other"]), "rule_layers_digest"),
    ("rule_layers", dict(predicate=leaf(5)), "rule_layers_digest"),
])
def test_projection_and_blind_review_cover_every_component(section, change, component):
    original = candidate()
    if "overrides" in change:
        original["rule_layers"].append(dict(layer_id="other", predicate=leaf(6), provenance_ref="section3"))
    altered = deepcopy(original)
    (altered[section] if section == "fact" else altered[section][0]).update(change)
    if "target_scope" in change:
        altered["rule_layers"][1].update(change)
    a, b = semantic_projection(original), semantic_projection(altered)
    assert isinstance(a, SemanticProjectionDigest) and a.combined_digest != b.combined_digest
    assert getattr(a, component) != getattr(b, component)
    state = dict(materials=QUOTE, proposal=original, locations=[[0, len(QUOTE)]])
    second = dict(second=altered, positions=state["locations"], grounding=None, notices=[], withheld=[])
    assert section in {item["path"] for item in learn_reextract.compare(state, second)}


def test_controls_order_and_variant_attachments():
    original = candidate()
    copy = deepcopy(original)
    copy["relations"].reverse()
    copy["rule_layers"].reverse()
    copy["rule_layers"][0]["priority"] = 3
    copy["variants"][0]["meaning"] = "说明文字"
    ctrl = RosterBinding(mode="L2_batch_control", source_id="account")
    a = semantic_projection(original, fact_controls={"base": ctrl.wire()})
    assert a == semantic_projection(Proposal.model_validate(copy), fact_controls={"base": ctrl})
    b = semantic_projection(original, fact_controls={"plan": ctrl.wire()})
    assert a.controls_digest != b.controls_digest and a.combined_digest != b.combined_digest
    assert original == candidate()
    variant, = original["variants"]
    variant["relations"] = [original["relations"].pop()]
    variant["rule_layers"] = [original["rule_layers"].pop()]
    changed = deepcopy(original)
    changed["variants"][0]["relations"][0]["temporal_anchor"] = "fact_day"
    changed["variants"][0]["rule_layers"][0]["effect"] = "exclude"
    state = dict(materials=QUOTE, proposal=original, locations=[[0, len(QUOTE)]])
    record = dict(second=changed, positions=state["locations"], grounding=None, notices=[], withheld=[])
    assert {d["path"] for d in learn_reextract.compare(state, record)} == {
        "variants[0].relations", "variants[0].rule_layers", "grounding.claims"}
    with pytest.raises(ValidationError):
        Proposal.model_validate({**changed, "extra_facts": []})


@pytest.mark.parametrize(("first", "second"), [
    ({}, dict(overrides=["missing"])),
    (dict(overrides=["later"]), {}),
    (dict(target_scope="left"), {}),
    ({}, dict(target_scope="undeclared")),
])
def test_rule_overrides_must_form_a_same_scope_dag_for_each_variant(first, second):
    obj = candidate()
    shared, local = obj["rule_layers"]
    shared.update(first)
    local.update(second)
    obj["rule_layers"] = [shared]
    obj["variants"][0]["rule_layers"] = [local]
    with pytest.raises(ValidationError):
        Proposal.model_validate(obj)


def test_rule_scope_requires_a_real_operand_in_every_variant():
    obj = candidate()
    for layer in obj["rule_layers"]:
        layer["target_scope"] = "right"
    obj["variants"][0].pop("right")
    with pytest.raises(ValidationError, match="target_scope"):
        Proposal.model_validate(obj)


@pytest.fixture
async def catalog(tmp_path, scratch_source):
    path = tmp_path / "probe.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE orders (d DATE, oid INTEGER, employee TEXT, seen TEXT, rev INTEGER, voided INTEGER);
            INSERT INTO orders VALUES
                ('2025-01-02', 1, 'private_person', '2025-01-02T00:00Z', 1, 0),
                ('2025-01-08', 2, 'private_person', '2025-01-08T00:00Z', 1, 0),
                ('2025-01-07', 3, 'private_other',  '2025-01-07T00:00Z', 1, 0),
                ('2025-01-10', 4, NULL,             '2025-01-10T00:00Z', 1, 0),
                ('2025-01-11', 5, 'private_b',      '2025-01-11T00:00Z', 1, 0);
            CREATE TABLE roles (emp TEXT, vf DATE, vt DATE, dept TEXT, seen TEXT, hidden TEXT);
            INSERT INTO roles VALUES
                ('private_person','2025-01-01','2025-01-08','private_red', '2025-01-01T00:00Z','secret'),
                ('private_person','2025-01-08',NULL,        'private_blue','2025-01-06T00:00Z','secret'),
                ('private_b','2025-01-01','2025-01-12',     'private_red', '2025-01-01T00:00Z','secret'),
                ('private_b','2025-01-10',NULL,             'private_blue','2025-01-09T00:00Z','secret'),
                (NULL,'2025-01-01',NULL,                    'private_null',NULL,'secret');
            CREATE TABLE history (d DATE, id TEXT, rev INTEGER, voided INTEGER, seen TEXT, target INTEGER);
            INSERT INTO history VALUES
                ('2025-01-01','private_x',1,0,'2025-01-02T00:00Z',20),
                ('2025-01-01','private_x',3,0,'2025-01-03T00:00Z',21),
                ('2025-01-01','private_x',3,1,'2025-01-03T00:00Z',22),
                ('2025-01-02','private_x',1,1,'2025-01-03T00:00Z',23),
                ('2025-01-01','private_y',1,0,NULL,24),
                ('2025-01-01','private_z',1,0,'2025-01-04T00:00Z',25);
            CREATE TABLE role_versions (emp TEXT, vf DATE, vt DATE, dept TEXT, seen TEXT,
                                        rev INTEGER, voided INTEGER, alt_rev INTEGER, alt_voided INTEGER);
            INSERT INTO role_versions VALUES
                ('private_person','2025-01-01',NULL,'private_a','2025-01-01T00:00Z',1,0,2,0),
                ('private_person','2025-01-01',NULL,'private_b','2025-01-07T17:00Z',2,1,1,0),
                ('private_person','2025-01-01',NULL,'private_c','2025-01-07T17:00:00.000000001Z',3,0,3,0);
            CREATE TABLE fact_versions (d DATE, oid INTEGER, employee TEXT, seen TEXT, rev INTEGER, voided INTEGER);
            INSERT INTO fact_versions VALUES
                ('2025-01-02',1,'private_other', '2025-01-01T00:00Z',1,0),
                ('2025-01-02',1,'private_person','2025-01-07T17:00Z',2,0),
                ('2025-01-02',1,'private_other', '2025-01-07T17:00:00.000000001Z',3,1),
                ('2025-01-02',2,'private_person','2025-01-01T00:00Z',1,0),
                ('2025-01-02',2,'private_person','2025-01-06T00:00Z',2,1),
                ('2025-01-02',3,'private_person',NULL,1,0);
        """)
    db.close()
    source = await scratch_source("phase2_active", path, schema=True, options={"mask_columns": ["hidden"]})
    principal = Principal(username=None, via="off")
    async with SessionLocal() as s:
        tables = await learning.tables(s, [learning.Source(source_id=source, table=name)
                                          for name in ("orders", "roles", "history", "role_versions",
                                                       "fact_versions")], principal)
        state = dict(tables=tables, zone="Asia/Shanghai", materials=QUOTE)
        turn = Turn()
        tools = learning_checks.make_tools(s, principal, state, turn)
        yield state, turn, {t.name: t for t in tools}


async def test_multi_fact_input_is_checked_against_its_own_authorized_table(catalog):
    state, _, _ = catalog
    obj = candidate()
    obj["grounding"] = dict(version=1, claims=[dict(kind="measure", slot="right", field="target",
                                                   op="sum", quote=QUOTE, table="T3")])
    answer = active_learning.candidate(state, obj)
    assert answer["proposal"]["variants"][0]["right"]["fact_id"] == "plan"
    for path, value in [(("fact", "known_at_col"), "missing"),
                        (("relations", 0, "exposed_field"), "hidden"),
                        (("extra_facts", 0, "day"), "absent"),
                        (("variants", 0, "right", "field"), "oid"),
                        (("grounding", "claims", 0, "table"), "T1")]:
        invalid = deepcopy(obj)
        node = invalid
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
        with pytest.raises(agent.Repair):
            active_learning.candidate(state, invalid)


@pytest.mark.parametrize("part", ["applies_to", "predicate"])
@pytest.mark.parametrize(("scope", "term"), [
    ("population", "oid"), ("left", "target"), ("right", "order_dept"), ("left", "dept"),
    ("left", "hidden"), ("right", "absent"),
])
async def test_nested_rule_terms_must_be_bound_in_each_target_fact(catalog, part, scope, term):
    state, _, _ = catalog
    obj = candidate()
    obj["variants"][0]["rule_layers"] = [obj["rule_layers"].pop()]
    for layer in [*obj["rule_layers"], *obj["variants"][0]["rule_layers"]]:
        layer["target_scope"] = scope
    local = obj["variants"][0]["rule_layers"][0]
    atom = dict(op="leaf", leaf=dict(term_id=term, op="present"))
    local[part] = dict(op="all", children=[leaf(1), dict(op="not", children=[atom])])
    with pytest.raises(agent.Repair, match=part):
        active_learning.candidate(state, obj)
    atom["leaf"]["term_id"] = {"population": "d", "left": "order_dept", "right": "target"}[scope]
    assert active_learning.candidate(state, obj)["proposal"]


async def probe(catalog, name, args):
    state, turn, tools = catalog
    result = await tools[name].ainvoke(args)
    assert turn.calls[-1]["args"]["table"] == state["probes"][-1]["table"] == args["table"]
    assert state["probes"][-1]["receipts"] and state["probes"][-1]["status"] == "observed"
    assert not any(s in json.dumps(result) for s in ("private_", "secret", "query_id", "snapshot_id", "source_id"))
    summary = ProbeContrastSummary.model_validate(result["summary"])
    assert len(summary.contrasts) <= 6 and not any(c.sample_witnesses for c in summary.contrasts)
    return summary


async def test_relation_cardinality_uses_half_open_intervals_and_last_included_day(catalog):
    relation = "check_relation_cardinality"
    result = await probe(catalog, relation, dict(RELATION, temporal_anchor="period_end"))
    assert result.probe_kind == "relation_cardinality"
    assert (result.input_rows, result.matched_rows, result.unmatched_rows) == (4, 2, 2)
    assert (result.fanout_keys_count, result.overlap_count, result.null_known_at_count) == (0, 1, 1)
    contrast = result.contrasts[0]
    assert contrast.contrast_id == "anchor.fact_day.period_end" and contrast.affected_row_count == 1
    assert contrast.variant_values == {"fact_day": "2", "period_end": "1"}
    assert "N:1" in result.contrasts[-1].summary
    unbounded = await probe(catalog, relation, dict(RELATION, period=None))
    assert (unbounded.input_rows, unbounded.fanout_keys_count, unbounded.overlap_count) == (5, 1, 1)
    static = await probe(catalog, relation, dict(table="T1", dimension_table="T2", role="dept",
                                                 join_keys=EDGE["join_keys"]))
    assert (static.fanout_keys_count, static.unmatched_rows, static.overlap_count) == (2, 2, 0)
    assert "扇出" in static.contrasts[-1].summary


async def test_explicit_self_join_reads_union_of_columns_once(catalog):
    state, _, _ = catalog
    result = await probe(catalog, "check_relation_cardinality", dict(
        table="T1", dimension_table="T1", allow_self_join=True, role="peer",
        join_keys=[dict(fact_col="oid", dim_col="rev")], exposed_field="employee"))
    assert result.fanout_keys_count == 1 and result.matched_rows == 1 and result.unmatched_rows == 4
    assert state["probes"][-1]["receipts"][0]["row_count"] == 5
    assert result.contrasts[0].affected_row_count == 1


async def test_malformed_revisions_do_not_become_effective_or_expose_literals(catalog):
    bad = await probe(catalog, "check_temporal_coverage", dict(TEMPORAL, revision_col="id"))
    assert not bad.matched_rows and bad.contrasts[-1].variant_values["invalid_controls"] == "6"
    subperiod = dict(start="2025-01-02", end="2025-01-03")
    shifted = await probe(catalog, "check_temporal_coverage", dict(TEMPORAL, period=subperiod))
    assert shifted.input_rows == 1 and shifted.overlap_count == 1


async def test_as_of_uses_business_zone_and_filters_unknown_or_future_knowledge(catalog):
    state, turn, _ = catalog
    state["proposal"] = candidate()
    state["proposal"]["relations"][0]["temporal_anchor"] = "as_of_date"
    turn.execution_request = ExecutionRequestV2(release_id="explore", period=PERIOD, as_of=AS_OF)
    turn.uid, turn.actor, turn.vector = "study", "actor", {}
    name, args, _, _ = next(learn_inquiry._probes(state, "test", turn))
    assert all(args[k] == v for k, v in FACT_CONTROLS.items())
    assert args["as_of"] == AS_OF
    result = await probe(catalog, name, args)
    assert result.diagnostic_mode == "closed"
    assert (result.input_rows, result.matched_rows, result.unmatched_rows) == (2, 1, 1)
    assert "1:1" in result.contrasts[-1].summary
    assert result.overlap_count == 0 and result.null_known_at_count == 1
    assert {c.contrast_id: c.affected_row_count for c in result.contrasts}["anchor.fact_day.as_of_date"] == 1
    latest = await probe(catalog, "check_relation_cardinality",
                         dict(table="T1", dimension_table="T2", role="dept", join_keys=EDGE["join_keys"],
                              known_at_col="seen", temporal_mode="as_of", as_of=AS_OF,
                              fact_day_col="d", **FACT_CONTROLS))
    assert (latest.input_rows, latest.matched_rows, latest.fanout_keys_count) == (2, 1, 0)


async def test_latest_cancelled_interval_and_every_lifecycle_column_bind_inquiry_and_read_cache(catalog):
    from app.tally.editions import active

    state, turn, _ = catalog
    turn.uid, turn.actor, turn.vector = "study", "actor", {}
    turn.execution_request = ExecutionRequestV2(release_id="explore", period=PERIOD, as_of=AS_OF)
    state["proposal"] = candidate()
    state["proposal"]["fact"]["table"] = "T5"
    edge = state["proposal"]["relations"][0]
    edge.update(dimension_table="T4", temporal_anchor="as_of_date")
    method = active("observation", True)["fingerprint"]
    keys = set()
    for order, flag, matched in [("rev", "voided", 0), ("alt_rev", "voided", 1), ("rev", "alt_voided", 1)]:
        edge.update(revision_col=order, cancelled_col=flag)
        name, args, tag, _ = next(learn_inquiry._probes(state, method, turn))
        assert args["dim_revision_col"] == order and args["dim_cancelled_col"] == flag
        assert all(args[k] == v for k, v in FACT_CONTROLS.items())
        summary = await probe(catalog, name, args)
        assert summary.diagnostic_mode == "closed"
        # The only surviving fact uses rev 2. The other was cancelled, and
        # neither table's +1ns revision can influence the inclusive cutoff.
        assert (summary.input_rows, summary.matched_rows, summary.unmatched_rows) == (1, matched, 1 - matched)
        assert (summary.fanout_keys_count, summary.overlap_count, summary.null_known_at_count) == (0, 0, 1)
        assert learn_inquiry._tag(turn, "probe", turn.calls[-1]) == tag
        keys.add(tag)
    assert len(keys) == 3


@pytest.mark.parametrize("changes", [
    dict(fact_known_at_col=None), dict(known_at_col=None),
    dict(dimension_table="T4", dim_cancelled_col="voided"),  # Repeated interval without revision order.
    dict(fact_revision_col=None, fact_revision_mode=None), dict(fact_key_cols=[], fact_revision_mode="unique",
                                                              fact_revision_col=None),
    dict(fact_revision_mode="unique"),  # A revision column without an ordering policy.
])
async def test_missing_historical_controls_explicitly_decline_role_contrasts(catalog, changes):
    summary = await probe(catalog, "check_relation_cardinality", {**RELATION, "as_of": AS_OF, **changes})
    assert summary.diagnostic_mode == "raw_only" and not summary.contrasts
    assert summary.input_rows == 5 and not (summary.matched_rows or summary.unmatched_rows)


async def test_moved_day_without_a_representable_identity_policy_declines_contrast(catalog):
    summary = await probe(catalog, "check_relation_cardinality",
                          dict(RELATION, as_of="2025-01-09T00:00Z", fact_key_cols=["employee"]))
    assert summary.diagnostic_mode == "raw_only" and not summary.contrasts


async def test_as_of_cannot_hide_moved_employee_by_omitting_fact_day(catalog):
    args = dict(table="T1", dimension_table="T2", role="dept", join_keys=EDGE["join_keys"],
                temporal_mode="as_of", as_of="2025-01-09T00:00Z", known_at_col="seen",
                fact_known_at_col="seen", fact_key_cols=["employee"], fact_revision_mode="latest",
                fact_revision_col="oid")
    for request in (dict(args, fact_day_col="d"), args):
        result = await probe(catalog, "check_relation_cardinality", request)
        assert result.diagnostic_mode == "raw_only" and result.contrasts == []
        assert not result.matched_rows and not result.unmatched_rows


@pytest.mark.parametrize("mode", ["unique", "increments", "latest"])
async def test_fact_grain_always_requires_day_even_without_a_cutoff(catalog, mode):
    args = dict(table="T1", dimension_table="T2", role="dept", join_keys=EDGE["join_keys"],
                fact_key_cols=["oid"], fact_revision_mode=mode, fact_revision_col=None if mode == "unique" else "rev")
    result = await probe(catalog, "check_relation_cardinality", args)
    assert result.diagnostic_mode == "raw_only" and result.contrasts == []


@pytest.mark.parametrize("intervals", [True, False])
async def test_unwindowed_moved_keys_decline_both_policies_and_separate_inquiry_cache(catalog, intervals):
    from app.tally.editions import active

    state, turn, _ = catalog
    turn.uid, turn.actor, turn.vector = "study", "actor", {}
    turn.body = turn.execution_request = None
    method = active("observation", True)["fingerprint"]
    state["proposal"] = obj = candidate()
    fact = obj["extra_facts"][0]
    fact.update(revision_mode="latest", revision_col="target")
    edge = dict(from_fact="plan", role="dept", dimension_table="T2", join_keys=[dict(fact_col="id", dim_col="emp")])
    obj["relations"] = [dict(EDGE, **edge) if intervals else edge]
    tags = set()
    for policy in ("day_scoped", "reject_moved_day"):
        fact["moved_day_policy"] = policy
        name, args, tag, _ = next(learn_inquiry._probes(state, method, turn))
        assert (args["table"], args["dimension_table"], args["period"], args["as_of"]) == ("T3", "T2", None, None)
        assert args["fact_day_col"] == "d" and args["fact_key_cols"] == ["id"]
        assert args["temporal_mode"] == ("scd2_interval" if intervals else "static")
        assert bool(args["exposed_field"]) is intervals
        result = await probe(catalog, name, args)
        assert result.diagnostic_mode == "raw_only" and result.contrasts == []
        assert not result.matched_rows and not result.unmatched_rows
        assert learn_inquiry._tag(turn, "probe", turn.calls[-1]) == tag
        tags.add(tag)
    assert len(tags) == 2


async def test_missing_fact_knowledge_never_falls_back_to_current_coverage(catalog):
    state, turn, _ = catalog
    state["proposal"] = candidate()
    state["proposal"]["fact"].pop("known_at_col")
    turn.uid, turn.actor, turn.vector = "study", "actor", {}
    turn.execution_request = ExecutionRequestV2(release_id="explore", period=PERIOD, as_of=AS_OF)
    choices = list(learn_inquiry._probes(state, "test", turn))
    assert "check_temporal_coverage" not in {item[0] for item in choices}
    name, args, _, _ = choices[0]
    assert args["as_of"] == AS_OF
    summary = await probe(catalog, name, args)
    assert summary.diagnostic_mode == "raw_only" and not summary.contrasts


@pytest.mark.parametrize("mode", ["rows", "effective_view", "latest"])
async def test_inquiry_never_discards_a_requested_cutoff_to_make_an_incomplete_probe_work(catalog, mode):
    state, turn, _ = catalog
    state["proposal"] = candidate()
    if mode == "latest":
        state["proposal"]["relations"][0].pop("known_at_col")
    else:
        state["proposal"]["fact"].update(revision_mode=mode, revision_col=None)
    turn.uid, turn.actor, turn.vector = "study", "actor", {}
    turn.execution_request = ExecutionRequestV2(release_id="explore", period=PERIOD, as_of=AS_OF)
    name, args, _, _ = next(learn_inquiry._probes(state, "test", turn))
    assert args["as_of"] == AS_OF
    summary = await probe(catalog, name, args)
    assert summary.diagnostic_mode == "raw_only" and summary.contrasts == []


@pytest.mark.parametrize(("changes", "code"), [
    (dict(table="T5", fact_revision_col="oid"), "revision_conflict"),
    (dict(dimension_table="T4", dim_revision_col="alt_voided", dim_cancelled_col="voided"),
     "revision_conflict"),
    (dict(table="T5", fact_revision_mode="unique", fact_revision_col=None), "revision_conflict"),
    (dict(table="T5", fact_revision_mode="increments", fact_revision_col="oid"), "revision_sequence"),
])
async def test_tied_or_invalid_history_never_selects_a_convenient_winner(catalog, changes, code):
    state, _, tools = catalog
    with pytest.raises(Refusal) as caught:
        await tools["check_relation_cardinality"].ainvoke({**RELATION, "as_of": AS_OF, **changes})
    assert caught.value.code == code and "private_" not in str(caught.value)
    assert state["probes"][-1]["status"] == "refused" and "summary" not in state["probes"][-1]


async def test_continuous_increments_close_before_removing_cancelled_rows(catalog):
    args = dict(RELATION, table="T5", as_of=AS_OF, fact_revision_mode="increments")
    summary = await probe(catalog, "check_relation_cardinality", args)
    assert (summary.input_rows, summary.matched_rows, summary.unmatched_rows) == (3, 2, 1)


@pytest.mark.parametrize("mode", ["unique", "latest", "increments"])
async def test_temporal_gaps_ties_cancellations_and_moved_days(catalog, mode):
    args = dict(TEMPORAL, revision_mode=mode, require_continuous_increments=mode == "increments")
    summary = await probe(catalog, "check_temporal_coverage", args)
    assert summary.probe_kind == "temporal_coverage" and summary.input_rows == 6
    assert summary.null_known_at_count == summary.fanout_keys_count == summary.overlap_count == 1
    assert summary.missing_sequence_count == (1 if mode == "increments" else 0)
    counts = {c.contrast_id: c for c in summary.contrasts}
    assert counts["revision_ties"].affected_row_count == (2 if mode == "unique" else 1)
    assert counts["moved_day"].affected_row_count == 1
    assert counts["lifecycle"].variant_values["cancelled"] == "1"
    cutoff = await probe(catalog, "check_temporal_coverage", dict(args, as_of="2025-01-03T00:00:00Z"))
    assert (cutoff.input_rows, cutoff.null_known_at_count, cutoff.matched_rows) == (5, 1, 0)


@pytest.mark.parametrize("bad", [
    {"table": "orders"}, {"table": "T9"}, {"dimension_table": "T9"}, {"dimension_table": "T1"},
    {"fact_table": "T1"}, {"sql": "SELECT *"}, {"exposed_field": "hidden"},
    {"join_keys": [dict(fact_col="absent", dim_col="emp")]},
    {"join_keys": [dict(fact_col="employee", dim_col="absent")]},
    {"join_keys": [["employee", "emp"]]}, {"fact_day_col": "absent"}, {"known_at_col": "absent"},
    {"valid_from_col": "absent"}, {"valid_to_col": "absent"}, {"valid_from_col": "vf; DROP TABLE orders"},
    {"fact_known_at_col": "absent"}, {"fact_key_cols": ["absent"]}, {"fact_revision_col": "absent"},
    {"fact_cancelled_col": "absent"}, {"dim_revision_col": "hidden"}, {"dim_cancelled_col": "absent"},
    {"temporal_anchor": "period_end", "period": None}, {"temporal_anchor": "as_of_date"},
])
async def test_invalid_join_requests_never_dispatch(catalog, bad):
    _, turn, tools = catalog
    with pytest.raises((ValidationError, agent.Repair)):
        await tools["check_relation_cardinality"].ainvoke({**RELATION, **bad})
    assert not turn.calls


@pytest.mark.parametrize("bad", [
    dict(table="T99"), dict(day_col="absent"), dict(key_cols=["absent"]), dict(revision_col="absent"),
    dict(cancelled_col="absent"), dict(known_at_col="absent"), dict(as_of="2025-01-03T01:00"),
])
async def test_invalid_temporal_requests_never_dispatch(catalog, bad):
    _, turn, tools = catalog
    with pytest.raises((ValidationError, agent.Repair)):
        await tools["check_temporal_coverage"].ainvoke({**TEMPORAL, **bad})
    assert not turn.calls


@pytest.mark.parametrize(("name", "args"), [
    ("check_relation_cardinality", RELATION), ("check_temporal_coverage", TEMPORAL),
])
async def test_consent_and_budget_are_not_bypassed(catalog, name, args):
    state, turn, tools = catalog
    turn.share_values = False
    assert (await tools[name].ainvoke(args))["status"] == "permission" and not turn.calls
    turn.share_values = True

    async def exhausted(kind, key, read):
        assert kind == "probe" and key["args"]["table"] == args["table"]
        raise Refusal("read_budget", "limit")

    turn.evidence = exhausted
    with pytest.raises(Refusal) as error:
        await tools[name].ainvoke(args)
    assert error.value.code == "read_budget" and state["probes"][-1]["status"] == "refused"
    assert "receipts" not in state["probes"][-1]


@pytest.mark.parametrize("strict", [True, False])
async def test_claim_kinds_slots_tags_and_closed_key_pair_wire(catalog, strict):
    state, _, tools = catalog
    tags = tuple(state["tables"])
    schema = learn_output.schema("proposal", list(tools.values()), table_tags=tags, strict=strict)
    Draft202012Validator.check_schema(schema)
    serialized = json.dumps(schema)
    assert "prefixItems" not in serialized and "private_person" not in serialized and "orders" not in serialized
    funcs = {t["function"]["name"]: t["function"]["parameters"]
             for t in learn_native._functions("proposal", list(tools.values()), False, strict, table_tags=tags)}
    relation = funcs["check_relation_cardinality"]
    assert relation["properties"]["dimension_table"]["enum"] == list(tags)
    assert set(relation["$defs"]["JoinKeyPair"]["required"]) == {"fact_col", "dim_col"}
    spec = RelationProbeSpec(**RELATION)
    assert Draft202012Validator(relation).is_valid(probe_wire(spec) if strict else spec.wire())
    assert Draft202012Validator(funcs["check_temporal_coverage"]).is_valid(TemporalProbeSpec(**TEMPORAL).wire())
    valid = dict(kind="source", slot="fact", quote=QUOTE, table="T1")
    if strict:
        valid.update(dict.fromkeys(("variant", "start", "branch", "op", "values", "field")))
    for contract in (funcs["submit_proposal"], schema, learn_native._revision(
            "draft", strict, table_tags=tags)["function"]["parameters"]):
        validator = Draft202012Validator({"$defs": contract["$defs"], "$ref": "#/$defs/Claim"})
        assert validator.is_valid(valid)
        assert validator.is_valid(dict(valid, kind="identity", slot="time", field="d"))
        assert validator.is_valid(dict(valid, kind="condition", slot="left.oid", op="eq", values=[1]))
        for change in [dict(slot="T1"), dict(slot="source"), dict(slot="time"), dict(table=None),
                       dict(table="T6"), dict(table="orders"), dict(kind="axis", slot="oid"),
                       dict(kind="condition", slot="axes.oid"), dict(kind="requirement", slot="fact")]:
            assert not validator.is_valid({**valid, **change})


async def test_role_map_decode_is_reversible_and_duplicate_keys_fail_closed(catalog):
    _, _, tools = catalog
    schema = learn_output.schema("proposal", list(tools.values()), strict=False, table_tags=("T1", "T2"))
    pair = dict(key="department", value="dept")
    edge = dict(EDGE, exposed_terms=[pair])
    obj = dict(name="部门", unit="项", axes=[], fact=dict(table="T1", day="d", keys=["oid"]),
               variants=[dict(meaning="部门", quote=QUOTE, left=dict(op="count"), relations=[edge])],
               grounding=dict(version=1, claims=[dict(kind="source", slot="fact", quote=QUOTE, table="T1")]))
    decoded = learn_output.decode(json.dumps(dict(action=dict(proposal=obj))), schema, "proposal")
    assert decoded["variants"][0]["relations"][0]["exposed_terms"] == {"department": "dept"}
    edge["exposed_terms"].append(pair)
    with pytest.raises(Refusal):
        learn_output.decode(json.dumps(dict(action=dict(proposal=obj))), schema, "proposal")


async def add_dimension(t):
    with sqlite3.connect(t.snap.db_path) as db:
        db.executescript("""
            CREATE TABLE org (person INTEGER, start_day DATE, end_day DATE, department TEXT);
            INSERT INTO org VALUES
                (1,'2025-01-01','2025-01-02','private_group_a'), (1,'2025-01-02',NULL,'private_group_b'),
                (2,'2025-01-01',NULL,'private_group_c'), (3,'2025-01-01',NULL,'private_group_d');
        """)
        columns = [dict(name=c[1], type=c[2]) for c in db.execute("PRAGMA table_info(org)")]
    db.close()
    schema = deepcopy(t.snap.schema_cache)
    schema["tables"]["org"] = {"columns": columns}
    t.src.schema_cache = t.snap.schema_cache = schema
    t.snap.db_sha256 = sha256(Path(t.snap.db_path).read_bytes()).hexdigest()
    t.body.sources.append(learning.Source(source_id=t.src.id, table="org"))
    await t.s.commit()
    return RelationCandidate(role="order_dept", dimension_table="T3",
                             join_keys=[dict(fact_col="seq", dim_col="person")], exposed_field="department",
                             temporal_mode="scd2_interval", valid_from_col="start_day", valid_to_col="end_day")


@pytest.mark.parametrize(("model", "hint"), [
    ("deepseek-v4.1-flash-1214", "enable_thinking"),
    ("deepseek-v4.1-flash-1214", "none"),
    ("qwen/qwen4-35b-a3b", None),
])
@pytest.mark.parametrize("mode", ["native_tools_tolerant", "json_schema"])
async def test_dual_model_metered_wire_and_independent_anchor_discrepancy(isolated, wire, model, hint, mode):
    """Intercept HTTP after actual consent, budget reservation, serialization and real SQLite reads."""
    t = isolated
    edge = await add_dimension(t)
    await setup_model(t, model, mode)
    if hint:
        t.prov.extra = {**t.prov.extra, "reasoning_hint": hint}
        await t.s.commit()
        await t.s.refresh(t.prov)
        t.body.consent.destination = agent.destination(t.prov)

    def emit(name, args):
        if mode == "json_schema":
            answer = native(**{name: args})
            answer["model"] = model
            return answer
        return completion(call("submit_proposal" if name == "proposal" else name, args, uid=name), model)

    relation = RelationProbeSpec(**{k: v for k, v in edge.wire().items()
                                   if k in RelationProbeSpec.model_fields},
                                 table="T1", fact_day_col="day", fact_key_cols=["seq"],
                                 fact_revision_mode="unique", period=PERIOD)
    temporal = TemporalProbeSpec(table="T1", key_cols=["seq"], day_col="day", revision_mode="unique")
    primary = dict(proposal(t), relations=[dict(edge.wire(), exposed_terms=[])])
    second = deepcopy(primary)
    second["relations"][0]["temporal_anchor"] = "period_end"
    wire.responses.extend([
        emit("check_relation_cardinality", probe_wire(relation)), emit("check_temporal_coverage", temporal.wire()),
        emit("proposal", primary), emit("proposal", second),
    ])
    state, event, usage = await begin(t, share_values=True)
    assert len(wire.requests) == 4
    assert all(read["complete"] and read["adopted"] and read["kind"] == "probe" for read in usage["reads"])
    assert [r["rows"] for r in usage["reads"]] == [7, 3]
    assert state["resources"]["used"]["queries"] == 2
    assert state["learning_tasks"]["protocol"] == learn_tasks.VERSION == "tally.learning.tasks/2"
    assert state["probes"][0]["summary"]["contrasts"][0]["affected_row_count"] == 1
    for req in wire.requests:
        data = json.loads(req.content)
        assert "private_group" not in req.content.decode()
        if hint == "enable_thinking":
            assert data["enable_thinking"] is False and "thinking" not in data
        elif hint == "none":
            assert not (data.keys() & {"thinking", "enable_thinking", "reasoning_effort", "chat_template_kwargs"})
        else:
            assert data["chat_template_kwargs"] == dict(enable_thinking=False)
    blind = json.loads(wire.requests[-1].content)
    assert len(blind["messages"]) == 2 and "order_dept" not in json.dumps(blind)
    assert learn_reextract.verify(event, usage)
    assert [d["path"] for d in learn_reextract.review(state)["pending"]] == ["relations"]
    record = state["independent_extraction"]
    primary_digest, blind_digest = record["semantic_projection"]
    assert primary_digest == semantic_projection(state["proposal"]).combined_digest
    assert primary_digest != blind_digest == semantic_projection(record["second"]).combined_digest
    broken = deepcopy(usage)
    broken["models"][-1]["semantic_projection"] = digest([])
    assert not learn_reextract.verify(event, broken)


async def test_tolerant_invalid_slot_is_repairable_without_rebinding_or_reading(isolated, wire):
    model = "deepseek-v4.1-flash-1214"
    await setup_model(isolated, model)
    body = proposal(isolated)
    invalid = deepcopy(body)
    invalid["grounding"]["claims"][0]["slot"] = "private_wrong_slot"
    wire.responses.extend([completion(call("submit_proposal", b), model) for b in (invalid, body, body)])
    state, event, usage = await begin(isolated)
    first = usage["models"][0]
    assert not first["adopted"] and first["decision"] == "repair"
    assert first["diagnostic"]["field_path"] == "grounding.claims.0.slot"
    assert "private_wrong_slot" not in json.dumps(first)
    assert "fact/roster" in first["diagnostic"]["detail"]
    assert [r["model_step"] for r in usage["reads"]] == [2]
    assert learn_reextract.verify(event, usage) and state["grounding"]["claims"][0]["slot"] == "fact"


async def test_real_meter_budget_and_reuse_match_inquiry_handles(isolated):
    op = reserved_turn(isolated, share_values=True)
    op.execution_request = ExecutionRequestV2(release_id="explore", period=PERIOD, query_budget=1)
    await op.reserve()
    try:
        state = op.state
        state["proposal"]["relations"] = [dict(role="register", dimension_table="T2",
                                               join_keys=[dict(fact_col="seq", dim_col="seq")])]
        state["proposal"]["fact"].update(revision_mode="unique", moved_day_policy="day_scoped")
        from app.tally.editions import active
        method = active("observation", True)["fingerprint"]
        choices = list(learn_inquiry._probes(state, method, op))
        tools = {t.name: t for t in learning_checks.make_tools(op.s, op.p, state, op)}
        (name, args, binding, _), (next_name, next_args, _, _) = choices[:2]
        assert name == "check_relation_cardinality" and next_name == "check_temporal_coverage"
        assert args["period"] == next_args["period"] == PERIOD
        response = await tools[name].ainvoke(args)
        assert "1:1" in response["summary"]["contrasts"][0]["summary"]
        assert op.usage["reads"][-1]["key"] == binding
        assert response == await tools[name].ainvoke(args)
        assert [r["status"] for r in op.usage["reads"]] == ["received", "reused"]
        # Identical wire arguments under the other policy must require a fresh
        # read, which this reservation no longer has the query budget to make.
        state["proposal"]["fact"]["moved_day_policy"] = "reject_moved_day"
        _, changed_args, changed_key, _ = next(learn_inquiry._probes(state, method, op))
        assert changed_args == args and changed_key != binding
        with pytest.raises(Refusal) as error:
            await tools[name].ainvoke(changed_args)
        assert error.value.code == "read_budget" and op.usage["reads"][-1]["key"] == changed_key
        with pytest.raises(Refusal) as error:
            await tools[next_name].ainvoke(next_args)
        assert error.value.code == "read_budget" and op.resources["used"]["queries"] == 1
    finally:
        await op.abort(RuntimeError())


async def test_original_receipt_replays_without_additive_fields(isolated, wire):
    model = "qwen/qwen4-35b-a3b"
    await setup_model(isolated, model)
    wire.responses.extend([completion(call("submit_proposal", proposal(isolated)), model) for _ in range(2)])
    _, event, usage = await begin(isolated)
    current = event["current"]
    record = current["independent_extraction"]
    assert record["prompt_version"] == 2 and "semantic_projection" not in record
    del record["task_protocol"]
    record["protocol"] = "tally.independent/1"
    record["version"] = usage["independent_extraction"] = learn_reextract._version(current, record)
    assert learn_reextract.verify(event, usage)
    # A newly introduced lifecycle cannot be smuggled into an original-format receipt.
    for p in (current["proposal"], current["mandate"]["original"]):
        p["fact"]["moved_day_policy"] = "reject_moved_day"
    record["version"] = usage["independent_extraction"] = learn_reextract._version(current, record)
    assert not learn_reextract.verify(event, usage)


@pytest.mark.parametrize("mode", ["prompt", "prompt_validated", "json_object"])
async def test_blind_text_prompt_is_versioned_and_original_system_digests_replay(isolated, wire, mode):
    await configure(isolated, mode)
    wire.responses.extend([plain(isolated), plain(isolated)])
    _, event, usage = await begin(isolated)
    state = event["current"]
    record = state["independent_extraction"]
    assert record["protocol"] == "tally.independent/2" and learn_reextract.verify(event, usage)
    prompt = json.loads(wire.requests[-1].content)["messages"][0]["content"]
    assert learn_tasks.PHASE2 in prompt and learn_tasks._WIRE in prompt
    assert "按下列结构提交，不加字段" not in prompt
    for key in ("extra_facts", "missing_group", "temporal_anchor", "revision_mode", "exposed_terms",
                "role", "join_keys", "rule_layers", "applies_to", "term_id", "provenance_ref"):
        assert key in prompt
    record.pop("task_protocol")
    record["protocol"] = "tally.independent/1"
    # System digests taken from the original Phase 1 code, before Phase 2 extensions.
    for version, expected in [
        (3, "f42a4a879068a7dae3dbc534d7fb12ca36d4ed7e7fbb55df659bc92ef26dede7"),
        (2, "bb0fd2c7f5f4bb2d475689d3fcd1d3320790db10e718f39a1ce7f3eb7028eb7d"),
        (1, "a8a29e9d9d3611c925d55eabf72a189aec2f6fabdc536e774315ed87c6af7a2c"),
    ]:
        record["prompt_version"] = version
        record["version"] = usage["independent_extraction"] = learn_reextract._version(state, record)
        assert not learn_reextract.verify(event, usage)
        messages = learn_reextract._messages(state, mode, [], version=version, protocol=record["protocol"])
        assert sha256(messages[0].encode()).hexdigest() == expected
        usage["models"][-1].update(input=digest(messages), independent_input=digest(messages))
        assert learn_reextract.verify(event, usage)


def test_every_nested_phase2_wire_key_withheld_even_with_complete_draft_index():
    entry = dict.fromkeys(learn_reextract._ANSWER, "")
    entry.update(kind="supplement", answer_kind="fact", revision=2, actor="operator", prior_head="head")
    prior = dict(head="head", actor_id="operator", revision=1,
                 payload=dict(draft_fragments_complete=True, draft_fragments=[]))
    state = dict(learning_events=[prior], answers=[entry], materials=QUOTE)
    for model in (Proposal, RelationProbeSpec, TemporalProbeSpec, ProbeContrastSummary):
        schema = model.model_json_schema()
        for node in (schema, *schema.get("$defs", {}).values()):
            for key in node.get("properties", {}):
                entry["response"] = f'补充 "{key}":'
                assert learn_reextract._withheld(state) == [0], key
    for text in (r'\"missing_group\":\"structural_zero\"', r'"\u0074erm_id":"seq"',
                 r'\"from_fact\"\n: \"main\"', "allow_self_join: true",
                 "“CARDINALITY”：'1:1'", "'children': [", "补充 'key': 'role'", '"value":"dept"'):
        entry["response"] = text
        assert learn_reextract._withheld(state) == [0]
    entry["response"] = '"missing_group":"structural_zero"'
    assert not learn_reextract._withheld(state, phase2=False)


@pytest.mark.parametrize("fragment", [
    '"missing_group": "structural_zero"', '"from_fact":"main"', '"allow_self_join":false',
    '"cardinality":"1:1"', '"term_id":"seq"', '"rule_layers":[', '"predicate":{',
    '"exposed_terms":{', '"children":[', '"priority":0', '"join_keys":[', '"effective":{',
])
async def test_fact_supplement_cannot_prime_blind_post_with_prior_phase2_fragments(isolated, wire, fragment):
    t = isolated
    edge = dict(role="team", from_fact="main", dimension_table="T2", cardinality="1:1",
                join_keys=[dict(fact_col="seq", dim_col="seq")], allow_self_join=False,
                exposed_terms={"department": "seq"})
    rule = dict(layer_id="first", provenance_ref="original", effective=PERIOD,
                predicate=dict(op="not", children=[dict(op="leaf", leaf=dict(term_id="seq", op="is_null"))]))
    draft = plain(t, fact=dict(proposal(t)["fact"], fact_id="main", missing_group="structural_zero"),
                  relations=[edge], rule_layers=[rule])
    wire.responses.extend([draft, deepcopy(draft)])
    state, event, _ = await begin(t)
    assert fragment.replace(" ", "") in json.dumps(state["proposal"], separators=(",", ":"))
    wire.responses.extend([plain(t), plain(t)])
    request = learning.Continue(revision=1, response=f"补充原件 {fragment}", answer_kind="fact",
                                issue_id=state["mandate"]["issue_id"], consent=t.body.consent)
    result = await learning.respond(t.s, t.p, event["task_id"], request)
    state, event, usage = await opened(t, result)
    assert len(wire.requests) == 4
    blind = json.loads(wire.requests[-1].content)["messages"]
    assert len(blind) == 2 and json.loads(blind[-1]["content"])["answers"] == []
    assert state["independent_extraction"]["withheld"] == [0]
    assert [d["path"] for d in learn_reextract.review(state)["pending"]] == ["answers[0]"]
    assert learn_reextract.verify(event, usage) and learn_reextract.verify({**event, "current": state}, usage)
