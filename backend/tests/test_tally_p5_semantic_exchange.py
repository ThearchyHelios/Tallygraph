"""R-P5-3. Offline exchange with synthetic facts and hand-authored manifests."""
from __future__ import annotations

import json
from copy import deepcopy

import pytest

from app.tally.contracts import Refusal, digest
from app.tally.tae.analysis import compare
from app.tally.tse.aggregate import finish_operand
from app.tally.tse.planning import v2_source_requirements
from app.tally.tsm.exchange_v5 import (
    DbtMetricFlowV1Adapter,
    WrenMdlV1Adapter,
    export_semantic_definition,
    get_exchange_adapter,
    import_semantic_payload,
    verify_exchange_offline,
)
from app.tally.v2_contracts.phase5_platform import (
    SemanticExchangeAdapter,
    SemanticExchangeEnvelope,
    compute_exchange_digest,
)
from app.tally.v2_contracts.tsm_ir import AnalysisPolicyV2, DefinitionGraph, NumericPolicy, PredicateExpr

MF = "dbt_metricflow_v1"
WREN = "wren_mdl_v1"
VERSIONS = {MF: "0.214.0", WREN: "0.9.0"}
IDS = dict(exchange_id="ex_1", tenant_id="t_1", space_id="s_1")
both = pytest.mark.parametrize("fmt", VERSIONS)


def _eq(term, value):
    return {"op": "leaf", "leaf": {"term_id": term, "op": "eq", "values": [value]}}


def _graph(op="sum", *, formula=None, branch=False):
    kinds = {"day": ("date", "date"), "rid": ("identity", "identity"), "x": ("measure", "number"),
             "y": ("measure", "number"), "p": ("dimension", "code"), "q": ("dimension", "text")}
    terms = {k: {"term_id": k, "display_name": k, "kind": role, "value_kind": kind}
             for k, (role, kind) in kinds.items()}
    terms["p"]["codebook"] = {"A": "first", " A ": "second"}
    terms["x"]["unit"] = terms["y"]["unit"] = "u"
    # The lossless fixtures explicitly opt into SQL aggregate NULL semantics.
    operands = {"a": {"operand_id": "a", "label": "A", "fact_id": "f", "op": op, "missing": "skip",
                      "measure_term": None if op == "count" else "x", "unit": "n" if op == "count" else "u"}}
    formulas, policy = {}, {}
    unit = operands["a"]["unit"]
    if formula:
        operands["b"] = {**operands["a"], "operand_id": "b", "label": "B", "measure_term": "x" if branch else "y"}
        if branch:
            operands["a"]["where"] = _eq("q", "U'V")
        if formula == "divide":
            unit = "ratio"
            policy["ratio"] = ["a", "b"]
        formulas["result"] = {"node_id": "result", "label": "Result", "op": formula, "inputs": ["a", "b"], "unit": unit}
    return DefinitionGraph.model_validate({
        "object_id": "sample", "owner": "review", "name": "Sample", "lifecycle": "draft_explore",
        "space_id": IDS["space_id"], "unit": unit, "glossary": {"terms": terms},
        "evaluation_scope": {"population": _eq("p", " A ")},
        "facts": {"f": {"fact_id": "f", "label": "F", "day_term": "day", "grain_terms": ["rid"]}},
        "operands": operands, "formulas": formulas, "output": "result" if formula else "a", "policy": policy,
        "binding": {"facts": {"f": {"fact_id": "f", "source_id": "src", "table": "data.events",
                                     "day_column": "dt", "term_columns": {"day": "dt", "rid": "row_key", "x": "v",
                                                                         "y": "w", "p": "p", "q": "q"},
                                     "physical_types": {"v": "DECIMAL(18,4)", "w": "DECIMAL(18,4)"}}}},
    })


def _export(fmt, graph):
    envelope = export_semantic_definition(fmt, graph, **IDS)
    if envelope.equivalence == "full_equivalent":
        # Exercise the public standalone importer for every full export in this
        # suite. Compare to the original input, independently of the companion.
        source = graph if isinstance(graph, DefinitionGraph) else DefinitionGraph.model_validate(graph)
        core = {k: v for k, v in envelope.payload.items() if k != "tsm"}
        recovered = _draft(_import(fmt, core))
        assert recovered.policy.wire() == source.policy.wire()
        assert recovered.numeric.wire() == source.numeric.wire()
    return envelope


def _import(fmt, payload):
    return import_semantic_payload(fmt, payload, **IDS)


def _core(fmt, graph):
    return {k: v for k, v in _export(fmt, graph).payload.items() if k != "tsm"}


def _draft(envelope):
    assert envelope.executable_in_tse and not envelope.auto_published
    draft = DefinitionGraph.model_validate(envelope.payload["tsm_draft"])
    assert draft.lifecycle == "draft_explore"
    assert draft.space_id == IDS["space_id"]
    return draft


def _blocked(envelope, feature=None):
    assert envelope.equivalence in ("roundtrip_only", "unsupported")
    assert not envelope.executable_in_tse and not envelope.auto_published and envelope.no_silent_numeric_drift
    assert any(x.severity == "blocking" and x.affected_operations and (not feature or x.feature == feature)
               for x in envelope.losses), envelope.losses
    if envelope.direction == "import":
        assert envelope.payload["tsm_draft"] is None
    else:
        assert envelope.payload["metrics"] == []
    assert verify_exchange_offline(envelope.wire()) == envelope


@both
@pytest.mark.parametrize("op,formula", [
    ("sum", None), ("count", None), ("avg", None), ("distinct", None), ("min", None), ("max", None),
    ("sum", "add"), ("sum", "subtract"), ("sum", "multiply"), ("sum", "divide"),
])
def test_full_lossless_roundtrip_and_independent_core(fmt, op, formula):
    graph = _graph(op, formula=formula)
    before = graph.wire()
    adapter = get_exchange_adapter(fmt)
    assert isinstance(adapter, SemanticExchangeAdapter)
    assert isinstance(adapter, DbtMetricFlowV1Adapter if fmt == MF else WrenMdlV1Adapter)
    exported = adapter.export_definition(graph, **IDS)
    assert _export(fmt, graph.wire()) == exported
    assert exported.source_definition_digest == digest(before)
    assert exported.payload["format_version"] == exported.format_version == VERSIONS[fmt]
    assert exported.format == fmt and exported.direction == "export"
    assert exported.envelope_digest == compute_exchange_digest(exported)
    assert adapter.verify_exchange_offline(exported) == exported
    imported = adapter.import_definition(json.loads(json.dumps(exported.payload)), **IDS)
    assert imported.source_definition_digest == digest(exported.payload)
    assert imported.payload["source_payload"] == exported.payload
    assert _draft(imported).wire() == before == graph.wire()
    assert imported.direction == "import"
    assert verify_exchange_offline(imported.wire()) == imported
    plain = _import(fmt, _core(fmt, graph))
    for envelope in (exported, imported):
        assert isinstance(envelope, SemanticExchangeEnvelope)
        assert envelope.equivalence == "full_equivalent", envelope.losses
        assert envelope.executable_in_tse and envelope.no_silent_numeric_drift and not envelope.auto_published
        assert not envelope.losses
    # Ignoring the companion must still produce the correct arithmetic and predicates.
    core = _draft(plain)
    assert plain.equivalence == "scoped_equivalent"
    assert all(op.missing == "skip" for op in core.operands.values())
    assert core.policy.wire() == graph.policy.wire()
    assert core.numeric.wire() == graph.numeric.wire()
    assert core.operands["a"].op == op
    assert core.operands["a"].measure_term == graph.operands["a"].measure_term
    assert core.unit == graph.unit
    assert core.formulas == graph.formulas
    assert core.policy.ratio == graph.policy.ratio
    assert all(node.where == graph.evaluation_scope.population for node in core.operands.values())
    assert core.binding.facts["f"].table == "data.events"
    assert core.binding.facts["f"].day_column == "dt"
    if fmt == MF:
        model = exported.payload["semantic_models"][0]
        assert model["entities"] and model["dimensions"] and exported.payload["project_configuration"]
        assert model["measures"][0]["agg"] == {"avg": "average", "distinct": "count_distinct"}.get(op, op)
    else:
        model = exported.payload["models"][0]
        assert model["primaryKey"] == ["day", "rid"]  # day-scoped, no global rid claim
        assert model["tableReference"] == {"schema": "data", "table": "events"}
        assert all("type" in col for col in model["columns"])
        assert "refSql" not in json.dumps(exported.payload)


@both
def test_independent_branches_survive_core_and_companion(fmt):
    graph = _graph(formula="divide", branch=True)
    exported = _export(fmt, graph)
    core = _core(fmt, graph)
    ratio = core["metrics"][-1]
    assert ratio["type"] == "ratio" and "filter" not in ratio
    bindings = ratio["type_params"] if fmt == MF else ratio
    assert "q" in json.dumps(bindings["numerator"]["filter"])
    assert "U" in json.dumps(bindings["numerator"]["filter"])
    assert "U" not in json.dumps(bindings["denominator"]["filter"])
    imported, standalone = _import(fmt, exported.payload), _import(fmt, core)
    for env in (exported, imported, standalone):
        assert env.equivalence == "scoped_equivalent" and env.executable_in_tse
        assert any(x.feature == "branch_filters" and x.severity == "scoped" and x.affected_operations == ["C06"]
                   for x in env.losses)
    assert _draft(imported) == graph
    draft = _draft(standalone)
    assert draft.evaluation_scope.population is None
    assert draft.operands["a"].where.referenced_terms() == {"p", "q"}
    assert draft.operands["a"].where.leaves()[-1].values == ["U'V"]
    assert draft.operands["b"].where.referenced_terms() == {"p"}


def _manifest():
    """A third-party manifest using one shared measure, without any TSM extension."""
    return {
        "format_version": "0.214.0",
        "semantic_models": [{
            "name": "events", "model": "source.events", "defaults": {"agg_time_dimension": "day"},
            "entities": [{"name": "row_id", "type": "primary"}],
            "dimensions": [{"name": "day", "type": "time"}, {"name": "p", "type": "categorical"},
                           {"name": "q", "type": "categorical"}],
            "measures": [{"name": "total", "agg": "sum", "expr": "amount", "unit": "u"}],
        }],
        "metrics": [{"name": "share", "type": "ratio", "unit": "ratio",
                     "type_params": {"numerator": {"name": "total", "filter": "p = ' A ' AND q = 'B'"},
                                     "denominator": {"name": "total", "filter": _eq("p", " A ")}}}],
        "project_configuration": {"time_spine_table_configurations": [
            {"location": "source.days", "column_name": "day", "grain": "day"},
        ]},
    }


def test_external_ratio_same_measure_gets_separate_operands():
    source = _manifest()
    imported = _import(MF, source)
    assert imported.equivalence == "scoped_equivalent"
    graph = _draft(imported)
    n, d = graph.formulas["share"].inputs
    assert n != d and (n, d) == graph.policy.ratio
    left, right = graph.operands[n], graph.operands[d]
    assert left.measure_term == right.measure_term == "amount"
    assert left.unit == right.unit == "u"
    assert left.where.referenced_terms() == {"p", "q"}
    assert right.where == PredicateExpr.model_validate(_eq("p", " A "))
    assert graph.evaluation_scope.population is None
    assert _draft(_import(MF, _export(MF, graph).payload)) == graph


@both
def test_tse_retains_effective_rows_calendar_and_independent_evidence(fmt):
    raw = _graph().wire()
    raw["lifecycle"] = "published"
    raw["facts"]["f"]["revision_mode"] = "latest"
    raw["binding"]["facts"]["f"].update(known_at_column="known", revision_column="rev", cancelled_column="cancelled")
    raw["binding"]["calendar"].update(cutoff="04:00:00", shifts={"one": "04:00:00", "two": "15:00:00"})
    raw["assurance"].update(batch_controls=[{"source_id": "src", "fact_id": "f", "watermark_column": "wm"}],
                            roster={"fact_id": "f", "source_id": "control", "snapshot_id": "independent",
                                    "table": "roster", "day_column": "day", "key_columns": ["rid"],
                                    "independent_attested": True, "content_digest": "d" * 64})
    graph = DefinitionGraph.model_validate(raw)
    exported = _export(fmt, graph)
    imported = _import(fmt, exported.payload)
    for env in (exported, imported):
        assert env.equivalence == "scoped_equivalent" and env.executable_in_tse and not env.auto_published
        assert all(loss.severity == "scoped" and loss.affected_operations for loss in env.losses)
        features = {loss.feature: loss.affected_operations for loss in env.losses}
        assert features["bitemporal_cutoff"] == features["revision_chain"] == features["cancellation"] == ["C10"]
        assert "C04" in features["business_calendar"]
        assert "C01" in features["roster"] and "C01" in features["batch_control"]
        assert verify_exchange_offline(env) == env
    assert _draft(imported).wire() == {**graph.wire(), "lifecycle": "draft_explore"}
    # Do not publish an unfiltered physical revision feed as the effective fact.
    if fmt == WREN:
        model = exported.payload["models"][0]
        assert "primaryKey" not in model
        assert model["tableReference"]["table"] != "events"
    else:
        assert exported.payload["semantic_models"][0]["node_relation"]["relation_name"] != "data.events"


@both
@pytest.mark.parametrize("op", ["median", "percentile", "quantile", "mode", "stddev", "unknown_agg", "latest", None])
def test_no_aggregation_approximation_on_export_or_import(fmt, op):
    raw = _graph().wire()
    raw["operands"]["a"]["op"] = op
    _blocked(_export(fmt, raw), "unsupported_aggregation")
    payload = _core(fmt, _graph())
    if fmt == MF:
        payload["semantic_models"][0]["measures"][0]["agg"] = op
    else:
        metric = payload["metrics"][0]
        del metric["expression"]
        metric.update(aggregation=op, column="x")
    result = _import(fmt, payload)
    _blocked(result, "unsupported_aggregation")
    assert result.payload["source_payload"] == payload
    assert "AVG(" not in str(result.payload)


@both
def test_missing_aggregation_and_ratio_denominator_never_synthesized(fmt):
    raw = _graph().wire()
    del raw["operands"]["a"]["op"]
    _blocked(_export(fmt, raw), "unsupported_aggregation")
    raw = _graph(formula="divide").wire()
    raw["formulas"]["result"]["inputs"].pop()
    _blocked(_export(fmt, raw), "missing_denominator")
    payload = _core(fmt, _graph(formula="divide"))
    ratio = payload["metrics"][-1]
    params = ratio["type_params"] if fmt == MF else ratio
    del params["denominator"]
    result = _import(fmt, payload)
    _blocked(result, "missing_denominator")
    assert "count" not in json.dumps(result.payload).lower()
    params["denominator"] = {"name": "not_declared"}
    _blocked(_import(fmt, payload))


@both
@pytest.mark.parametrize("branch", ["expression", "macro", "extra", "where", "filter", "raw_sql", "ref_sql"])
def test_arbitrary_expressions_are_blocking_even_under_known_names(fmt, branch):
    payload = _core(fmt, _graph())
    metric = payload["metrics"][0]
    if branch == "expression":
        if fmt == MF:
            payload["semantic_models"][0]["measures"][0]["expr"] = "v + 1"
        else:
            metric["expression"] = "SUM(x) + 1"
    elif branch == "macro":
        metric["filter"] = "{{ opaque('p') }}"
    elif branch == "extra":
        metric["expr"] = "1+1"
    elif branch == "where":
        metric["where"] = "unrecognized"
    elif branch == "filter":
        metric["filter"] = "p = 'A' OR EXISTS (SELECT 1)"
    elif branch == "raw_sql":
        metric["meta"] = {"sql_expression": "AVG(x)"}
    else:
        payload["models" if fmt == WREN else "semantic_models"][0]["refSql"] = "SELECT * FROM data"
    result = _import(fmt, payload)
    _blocked(result, "wren_ref_sql" if branch == "ref_sql" else None)
    assert result.payload["source_payload"] == payload


@both
def test_opaque_export_does_not_copy_free_form_sql(fmt):
    raw = _graph().wire()
    raw["provenance"] = {"refSql": "SELECT x FROM data"}
    exported = _export(fmt, raw)
    _blocked(exported, "opaque_expression")
    assert "refSql" not in json.dumps(exported.payload)


@pytest.mark.parametrize("field", ["entities", "time_dimension", "time_spine", "missing_day", "not_a_day", "join_fill"])
def test_metricflow_requires_day_primary_and_spine(field):
    source = _manifest()
    model = source["semantic_models"][0]
    if field == "entities":
        model["entities"].clear()
    elif field == "time_dimension":
        model["dimensions"].pop(0)
    elif field == "time_spine":
        del source["project_configuration"]
    elif field == "missing_day":
        source["project_configuration"] = {"time_spines": [{}]}
    elif field == "not_a_day":
        source["project_configuration"]["time_spine_table_configurations"][0]["grain"] = "month"
    else:
        source["metrics"][0]["type_params"]["denominator"]["join_to_timespine"] = True
    _blocked(_import(MF, source))


def test_metricflow_projects_real_configured_time_spine():
    graph = _graph().wire()
    spine = {"location": "data.days", "column_name": "dt", "grain": "day"}
    graph["provenance"]["time_spine"] = spine
    core = _core(MF, graph)
    assert core["project_configuration"] == {"time_spine_table_configurations": [spine]}
    assert _draft(_import(MF, core)).output == "a"
    graph["provenance"]["time_spine"] = {}
    _blocked(_export(MF, graph))


def _related(cardinality="N:1"):
    raw = _graph().wire()
    raw["facts"]["f"]["moved_day_policy"] = "reject_moved_day"
    raw["glossary"]["terms"]["label"] = {"term_id": "label", "display_name": "Label", "kind": "dimension"}
    raw["binding"]["relations"]["link"] = {
        "edge_id": "link", "from_fact": "f", "role": "lookup", "cardinality": cardinality,
        "to_table": "data.labels", "to_source_id": "src", "join_keys": [["row_key", "id"]],
        "exposed_terms": {"label": "description"}, "physical_types": {"id": "VARCHAR", "description": "VARCHAR"},
    }
    return DefinitionGraph.model_validate(raw)


@pytest.mark.parametrize("cardinality,expected", [("N:1", "MANY_TO_ONE"), ("1:1", "ONE_TO_ONE")])
def test_wren_projects_and_parses_explicit_typed_relationships(cardinality, expected):
    graph = _related(cardinality)
    result = _export(WREN, graph)
    assert result.equivalence == "full_equivalent"
    assert result.payload["models"][0]["primaryKey"] == "rid"
    assert result.payload["relationships"] == [
        {"name": "link", "models": ["f", "lookup"], "joinType": expected, "condition": "f.rid = lookup.id"}
    ]
    assert _draft(_import(WREN, result.payload)) == graph
    core = _core(WREN, graph)
    draft = _draft(_import(WREN, core))
    assert draft.binding.relations["link"] == graph.binding.relations["link"]
    core["relationships"][0]["condition"] = "f.rid = lookup.label"
    _blocked(_import(WREN, core), "join_proof")
    core["relationships"][0]["condition"] = "f.rid = lookup.id OR 1 = 1"
    _blocked(_import(WREN, core), "join_condition")


@both
@pytest.mark.parametrize("cardinality", ["N:M", "1:N"])
def test_join_expansion_requires_conservation(fmt, cardinality):
    _blocked(_export(fmt, _related(cardinality)), "join_fanout")
    payload = _core(WREN, _related())
    payload["relationships"][0]["joinType"] = "MANY_TO_MANY"
    _blocked(_import(WREN, payload), "join_fanout")


@pytest.mark.parametrize("keys", [["rid"], ["rid", "p"]])
def test_no_nonunique_key_promotion_or_composite_truncation(keys):
    raw = _graph().wire()
    raw["facts"]["f"].update(revision_mode="rows", grain_terms=keys)
    env = _export(WREN, raw)
    _blocked(env, "non_unique_grain")
    assert all("primaryKey" not in model for model in env.payload["models"])
    raw["facts"]["f"]["revision_mode"] = "unique"
    assert _export(WREN, raw).payload["models"][0]["primaryKey"] == ["day", *keys]
    core = _core(WREN, raw)
    core["models"][0]["primaryKey"] = ["rid", "rid"]
    _blocked(_import(WREN, core), "non_unique_grain")


@both
def test_aligned_and_conflicting_multi_fact_grain(fmt):
    raw = _graph(formula="divide").wire()
    raw["facts"]["g"] = {**raw["facts"]["f"], "fact_id": "g"}
    raw["binding"]["facts"]["g"] = {**raw["binding"]["facts"]["f"], "fact_id": "g", "table": "data.other"}
    raw["operands"]["b"]["fact_id"] = "g"
    aligned = _export(fmt, raw)
    assert aligned.equivalence == "full_equivalent"
    assert _draft(_import(fmt, aligned.payload)).operands["b"].fact_id == "g"
    raw["facts"]["g"]["grain_terms"] = ["p"]
    _blocked(_export(fmt, raw), "unaligned_grain")


@both
def test_nonportable_graph_features_never_invent_operands(fmt):
    raw = _graph().wire()
    raw.update(output="root", formulas={
        "other": {"node_id": "other", "label": "Other", "op": "metric_ref", "unit": "u",
                  "metric_ref": {"object_id": "ref", "release_id": "rel", "version": 1, "fingerprint": "f" * 64}},
        "root": {"node_id": "root", "label": "Root", "op": "add", "inputs": ["a", "other"]},
    })
    _blocked(_export(fmt, raw), "metric_ref")
    raw = _graph().wire()
    raw["rule_layers"] = [{"layer_id": "rule", "predicate": _eq("p", "A"), "provenance_ref": "v1"}]
    _blocked(_export(fmt, raw), "rule_layers")
    raw = _graph().wire()
    raw["binding"]["facts"]["f"]["day_column"] = "other"
    _blocked(_export(fmt, raw), "invalid_grain")


@both
def test_reject_missing_or_mismatched_version(fmt):
    for version in (None, "1.0", " " + VERSIONS[fmt]):
        payload = {} if version is None else {"format_version": version}
        with pytest.raises(Refusal) as exc:
            _import(fmt, payload)
        assert exc.value.code == "unsupported_format_version"
    with pytest.raises(Refusal):
        get_exchange_adapter("unknown")


@both
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), {1: "a", "1": "b"}])
def test_raw_json_validation_before_any_serialization(fmt, bad):
    payload = _core(fmt, _graph())
    payload["meta"] = {"nested": [bad]}
    raw = _graph().wire()
    raw["provenance"] = {"nested": [bad]}
    with pytest.raises(Refusal):
        _import(fmt, payload)
    with pytest.raises(Refusal):
        _export(fmt, raw)
    graph = _graph()
    graph.provenance["nested"] = bad
    with pytest.raises(Refusal):
        _export(fmt, graph)


@both
def test_verbatim_whitespace_distinct_keys_and_no_mutation(fmt):
    payload = _core(fmt, _graph())
    payload.update({" metrics ": 41, "meta": {"v": "exact", " v ": " exact "}})
    before = deepcopy(payload)
    env = _import(fmt, payload)
    assert payload == before == env.payload["source_payload"]
    assert env.source_definition_digest == digest(before)
    assert verify_exchange_offline(env.wire()) == env
    payload["meta"][" v "] = "changed"
    assert env.payload["source_payload"] == before
    raw = _graph().wire()
    raw["facts"][" f "] = raw["facts"]["f"]
    with pytest.raises(Refusal):
        _export(fmt, raw)


@both
def test_reprojection_blocks_incorrect_core_and_altered_companion(fmt):
    env = _export(fmt, _graph(formula="divide"))
    for change in ("denominator", "filter", "companion", "agg"):
        source = deepcopy(env.payload)
        ratio = source["metrics"][-1]
        params = ratio["type_params"] if fmt == MF else ratio
        if change == "denominator":
            params.pop("denominator")
        elif change == "filter":
            params["denominator"]["filter"] = _eq("q", "NEW")
        elif change == "companion":
            companion = source["tsm"]
            companion["definition"]["operands"]["a"]["op"] = "avg"
            companion["definition_digest"] = digest(companion["definition"])
        elif fmt == MF:
            source["semantic_models"][0]["measures"][0]["agg"] = "median"
        else:
            source["metrics"][0]["expression"] = "MEDIAN(x)"
        _blocked(_import(fmt, source), "projection_mismatch")


def _mismatch(envelope):
    with pytest.raises(Refusal) as exc:
        verify_exchange_offline(envelope)
    assert (exc.value.code, exc.value.status) == ("exchange_mismatch", 409)


@both
def test_offline_rejects_tamper_even_after_reseal(fmt):
    env = _export(fmt, _graph())
    _mismatch({**env.wire(), "envelope_digest": "0" * 64})
    for key, value in (("format_version", "9.0"), ("auto_published", True), ("no_silent_numeric_drift", False),
                       ("executable_in_tse", False), ("source_definition_digest", "1" * 64)):
        altered = {**env.wire(), key: value}
        altered["envelope_digest"] = compute_exchange_digest(altered)
        _mismatch(altered)
    other = get_exchange_adapter(WREN if fmt == MF else MF)
    with pytest.raises(Refusal) as exc:
        other.verify_exchange_offline(env)
    assert exc.value.status == 409
    bad = _export(fmt, _graph("latest"))
    forged = {**bad.wire(), "equivalence": "full_equivalent", "executable_in_tse": True}
    forged["envelope_digest"] = compute_exchange_digest(forged)
    _mismatch(forged)
    forged["losses"] = []
    forged["envelope_digest"] = compute_exchange_digest(forged)
    _mismatch(forged)
    imported = _import(fmt, env.payload)
    altered = imported.wire()
    altered["payload"]["tsm_draft"]["lifecycle"] = "published"
    altered["envelope_digest"] = compute_exchange_digest(altered)
    _mismatch(altered)
    env.payload["metrics"].clear()
    _mismatch(env)


@both
def test_bounded_filter_tree_with_significant_whitespace_and_nulls(fmt):
    raw = _graph().wire()
    raw["evaluation_scope"]["population"] = {
        "op": "any", "children": [
            {"op": "all", "children": [
                {"op": "leaf", "leaf": {"term_id": "p", "op": "not_in", "values": ["A", " A ", "A'B"]}},
                {"op": "leaf", "leaf": {"term_id": "x", "op": "ge", "values": [-1]}},
            ]},
            {"op": "not", "children": [{"op": "leaf", "leaf": {"term_id": "q", "op": "is_null"}}]},
        ],
    }
    external = _core(fmt, raw)
    candidate = _draft(_import(fmt, external))
    assert candidate.operands["a"].where == PredicateExpr.model_validate(raw["evaluation_scope"]["population"])
    for bad in ({"where_filters": None}, {"where_filters": []}, {"where_sql_template": ""}, _eq("q", "{{ fn() }}")):
        external["metrics"][0]["filter"] = bad
        _blocked(_import(fmt, external))


@both
def test_restricted_source_slots_require_their_effective_input_rules(fmt):
    raw = _graph().wire()
    raw["binding"]["facts"]["f"]["known_at_column"] = "seen"
    assert _export(fmt, raw).equivalence == "scoped_equivalent"
    _blocked(_import(fmt, _core(fmt, raw)), "effective_source")
    raw["provenance"] = {"expr": "function(x)"}
    _blocked(_export(fmt, raw), "opaque_expression")
    payload = _core(fmt, _graph())
    payload["metrics"][0]["meta"] = {"expr": "function(x)"}
    _blocked(_import(fmt, payload), "opaque_expression")


@both
def test_casefold_collisions_and_mutated_typed_keys_fail_closed(fmt):
    payload = _core(fmt, _graph())
    payload["metrics"].append({**payload["metrics"][0], "name": "A"})
    _blocked(_import(fmt, payload), "ambiguous_name")
    graph = _graph()
    graph.glossary.terms["p"].codebook[1] = "bad"
    with pytest.raises(Refusal):
        _export(fmt, graph)


def test_explicit_metricflow_types_and_units_cannot_be_overridden():
    source = _manifest()
    source["semantic_models"][0]["dimensions"].append({"name": "amount", "type": "categorical", "datatype": "string"})
    _blocked(_import(MF, source))
    source = _manifest()
    source["metrics"] = [{"name": "m", "type": "simple", "type_params": {"measure": "total"}, "unit": "other"}]
    _blocked(_import(MF, source), "ambiguous_unit")
    source = _manifest()
    reexport = _export(MF, _draft(_import(MF, source)))
    assert reexport.payload["project_configuration"] == source["project_configuration"]


def test_typed_metricflow_spine_and_ordered_shared_dag():
    source = _manifest()
    source["project_configuration"] = {"time_spines": [
        {"node_relation": {"alias": "days", "schema_name": "source", "relation_name": "source.days"},
         "primary_column": {"name": "date_day", "time_granularity": "day"}},
    ]}
    source["metrics"] = [
        {"name": "a", "type": "simple", "type_params": {"measure": "total"}},
        {"name": "b", "type": "simple", "type_params": {"measure": {"name": "total", "filter": _eq("q", "X")}}},
        {"name": "sub", "type": "derived", "type_params": {"expr": "a - b", "metrics": ["a", "b"]}},
        {"name": "ratio", "type": "ratio", "type_params": {"numerator": "sub", "denominator": "a"}},
    ]
    graph = _draft(_import(MF, source))
    assert graph.topological_order() == ["a", "b", "sub", "ratio"]
    assert graph.formulas["sub"].inputs == ["a", "b"] and graph.formulas["ratio"].inputs == ["sub", "a"]
    assert graph.operands["a"].where is None
    assert graph.operands["b"].where == PredicateExpr.model_validate(_eq("q", "X"))
    assert _draft(_import(MF, _export(MF, graph).payload)) == graph
    source["metrics"][2]["type_params"]["metrics"].reverse()
    _blocked(_import(MF, source), "ambiguous_inputs")
    source["metrics"][2]["type_params"] = {"expr": "a - ratio"}
    _blocked(_import(MF, source))


@both
def test_determinism_is_independent_of_mapping_order(fmt):
    graph = _graph(formula="divide", branch=True)
    raw = graph.wire()
    for mapping in (raw["operands"], raw["glossary"]["terms"], raw["binding"]["facts"]["f"]["term_columns"]):
        items = list(mapping.items())
        mapping.clear()
        mapping.update(reversed(items))
    assert _export(fmt, graph) == _export(fmt, raw)


@both
def test_generated_core_must_independently_match_the_graph(fmt, monkeypatch):
    adapter = get_exchange_adapter(fmt)
    project = adapter._project

    def reversed_ratio(graph, version):
        payload = project(graph, version)
        ratio = payload["metrics"][-1]
        params = ratio["type_params"] if fmt == MF else ratio
        params["numerator"], params["denominator"] = params["denominator"], params["numerator"]
        return payload

    # Simulate a projection bug. The original, correct graph is still in the
    # companion, but even an otherwise valid ratio must not be called equivalent.
    monkeypatch.setattr(type(adapter), "_project", staticmethod(reversed_ratio))
    _blocked(_export(fmt, _graph(formula="divide")), "core_mismatch")


@both
def test_actual_standalone_reader_must_restore_both_policies(fmt, monkeypatch):
    adapter = get_exchange_adapter(fmt)
    read = adapter._read

    def changed_defaults(payload, space_id):
        core = read(payload, space_id)
        core.policy.max_groups = 8
        core.numeric.rounding = "HALF_UP"
        return core

    # Simulate a format-specific reader diverging from the common defaults.
    monkeypatch.setattr(type(adapter), "_read", staticmethod(changed_defaults))
    exported = _export(fmt, _graph())
    assert exported.equivalence == "roundtrip_only"
    _blocked(exported)
    assert {(item.element_path, item.feature) for item in exported.losses if item.severity == "blocking"} == {
        ("policy.max_groups", "nonportable_policy_max_groups"),
        ("numeric.rounding", "nonportable_policy_rounding"),
    }


@both
@pytest.mark.parametrize("name", ["event_facts", "EVENT_FACTS", "raw_identity", "DailyActivity"])
def test_physical_model_loss_paths_are_structural_and_public_aliases_survive(fmt, name):
    if fmt == WREN:
        collection = "models"
        source = {
            "format_version": VERSIONS[fmt], "catalog": "warehouse", "schema": "views",
            "models": [{"name": name, "tableReference": {"schema": "data", "table": "event_facts"},
                        "columns": [{"name": "event", "type": "VARCHAR", "expression": "raw_identity"}]}],
        }
    else:
        source = _manifest()
        collection = "semantic_models"
        source[collection][0].update(name=name, model="data.event_facts",
                                     entities=[{"name": "event", "type": "foreign", "expr": "raw_identity"}])
    result = _import(fmt, source)
    _blocked(result, "missing_primary")
    loss, = result.losses
    assert loss.element_path == ("DailyActivity" if name == "DailyActivity" else f"{collection}[0]")
    assert result.payload["source_payload"] == source


def test_metricflow_qualified_relation_with_nfkc_equivalent_model_name():
    source = _manifest()
    model = source["semantic_models"][0]
    del model["model"]
    model.update(name="EventFacts", node_relation={"relation_name": "data.records"}, entities=[])
    model["measures"][0]["expr"] = "ＥventFacts"
    result = _import(MF, source)
    _blocked(result, "missing_primary")
    assert result.losses[0].element_path == "semantic_models[0]"


def test_standalone_wren_typed_model_and_boolean_scope():
    source = {
        "format_version": "0.9.0", "catalog": "c", "schema": "s", "relationships": [],
        "models": [{"name": "m", "tableReference": {"schema": "data", "table": "events"}, "primaryKey": "k",
                    "columns": [{"name": "k", "type": "VARCHAR"}, {"name": "d", "type": "DATE"},
                                {"name": "x", "type": "DECIMAL(20,6)", "expression": "raw_value"},
                                {"name": "flag", "type": "BOOLEAN"}]}],
        "metrics": [{"name": "a", "baseObject": "m", "aggregation": "sum", "column": "x", "unit": "u",
                     "filter": {"field": "flag", "op": "eq", "value": True}}],
    }
    candidate = _draft(_import(WREN, source))
    assert candidate.operands["a"].op == "sum"
    assert candidate.operands["a"].where == PredicateExpr.model_validate(_eq("flag", True))
    assert candidate.binding.facts["m"].term_columns["x"] == "raw_value"
    assert candidate.binding.facts["m"].physical_types["raw_value"] == "DECIMAL(20,6)"
    assert _export(WREN, candidate).equivalence == "full_equivalent"
    source["models"][0]["columns"][2]["expression"] = "func(raw_value)"
    _blocked(_import(WREN, source))


@both
def test_effective_slot_cannot_hide_an_opaque_table_reference(fmt):
    raw = _graph().wire()
    raw["binding"]["facts"]["f"].update(table="(SELECT * FROM source)", known_at_column="seen")
    _blocked(_export(fmt, raw), "table_reference")


@both
@pytest.mark.parametrize("missing", ["reject", "zero", None])
def test_missing_value_policy_blocks_even_one_nonportable_operand(fmt, missing):
    raw = _graph(formula="divide").wire()
    if missing is None:
        del raw["operands"]["b"]["missing"]  # The frozen IR defaults to reject.
    else:
        raw["operands"]["b"]["missing"] = missing
    graph = DefinitionGraph.model_validate(raw)
    exported = _export(fmt, raw)
    assert exported.equivalence == "roundtrip_only"
    _blocked(exported, "missing_value_policy")
    assert any(loss.element_path == "operands.b.missing" for loss in exported.losses)
    assert exported.payload["tsm"]["definition"] == graph.wire()
    _blocked(_import(fmt, exported.payload), "missing_value_policy")
    # Removing the companion must never expose a runnable, NULL-skipping ratio.
    _blocked(_import(fmt, _core(fmt, graph)))
    if graph.operands["b"].missing == "reject":
        with pytest.raises(Refusal) as exc:
            finish_operand(graph.operands["b"], 7, 2, 1, 0)
        assert exc.value.code == "null_value"
        assert finish_operand(graph.operands["a"], 7, 2, 1, 0) == 7


@pytest.mark.parametrize("fmt,kind,key", [
    (MF, "facts", "f"), (WREN, "facts", "f"), (WREN, "relations", "link"),
])
def test_snapshot_pins_are_tse_duties_and_preserved_on_roundtrip(fmt, kind, key):
    raw = (_related() if kind == "relations" else _graph()).wire()
    raw["binding"][kind][key]["snapshot_id"] = "v45"
    graph = DefinitionGraph.model_validate(raw)
    exported = _export(fmt, graph)
    imported = _import(fmt, exported.payload)
    for envelope in (exported, imported):
        assert envelope.equivalence == "scoped_equivalent" and envelope.executable_in_tse
        assert any(loss.feature == "snapshot_pin_externalized" and loss.severity == "scoped"
                   and loss.element_path == f"binding.{kind}.{key}.snapshot_id"
                   and "C10" in loss.affected_operations for loss in envelope.losses)
        assert verify_exchange_offline(envelope.wire()) == envelope
    assert _draft(imported) == graph
    assert v2_source_requirements(_draft(imported)) == v2_source_requirements(graph) == {"src": "v45"}
    assert _import(fmt, _core(fmt, graph)).equivalence != "full_equivalent"


@both
@pytest.mark.parametrize("field,value,operations", [
    ("compare", "relative", ["C04", "C05", "C06", "C07", "C08", "C10"]),
    ("compare", "percentage_points", ["C04", "C05", "C06", "C07", "C08", "C10"]),
    ("min_group_size", 8, AnalysisPolicyV2().allowed),
    ("max_groups", 8, ["C02", "C03", "C05", "C06", "C07", "C08"]),
    ("max_groups", 6000, ["C02", "C03", "C05", "C06", "C07", "C08"]),
    ("allowed", ["C01", "C04"], ["C02", "C03", "C05", "C06", "C07", "C08", "C09", "C10"]),
    ("unequal_months", "daily_rate", ["C04", "C05", "C06", "C07", "C08", "C10"]),
    ("unequal_months", "reject", ["C04", "C05", "C06", "C07", "C08", "C10"]),
    ("entry", "entry_net", ["C06", "C08"]),
    ("direction", "higher", ["C04"]),
    ("direction", "lower", ["C04"]),
])
def test_nonportable_policy_cannot_be_reset_by_removing_companion(fmt, field, value, operations):
    raw = _graph().wire()
    raw["policy"][field] = value
    if value == "percentage_points":
        raw["display_format"] = "percent"
    graph = DefinitionGraph.model_validate(raw)
    exported = _export(fmt, graph)
    feature = f"nonportable_policy_{field}"
    assert exported.equivalence == "roundtrip_only"
    _blocked(exported, feature)
    _blocked(_import(fmt, exported.payload), feature)
    _blocked(_import(fmt, _core(fmt, graph)))
    assert exported.payload["tsm"]["definition"]["policy"] == graph.policy.wire()
    loss = next(item for item in exported.losses if item.feature == feature)
    assert loss.element_path == f"policy.{field}" and loss.affected_operations == operations


@both
def test_relative_change_cannot_be_released_as_absolute_difference(fmt):
    def point(value, start):
        return {"id": start, "kind": "actual", "scope": "same", "release": "r", "coverage": {},
                "parent": {"value": value}, "window": {"start": start, "days": 1}}

    current, initial = point(60, "2026-01-02"), point(50, "2026-01-01")
    graph = _graph()
    baseline = _draft(_import(fmt, _core(fmt, graph)))
    assert compare(baseline, current, initial)["value"] == "10"
    graph.policy.compare = "relative"
    assert compare(graph, current, initial)["value"] == "20"
    _blocked(_export(fmt, graph), "nonportable_policy_compare")


@both
def test_independent_policy_restrictions_are_all_disclosed(fmt):
    raw = _graph().wire()
    raw["policy"].update(compare="relative", min_group_size=8, allowed=["C01", "C04"])
    raw["operands"]["a"]["missing"] = "reject"
    raw["binding"]["facts"]["f"]["snapshot_id"] = "v45"
    exported = _export(fmt, raw)
    _blocked(exported)
    assert {loss.feature: loss.severity for loss in exported.losses} == {
        "nonportable_policy_compare": "blocking", "nonportable_policy_min_group_size": "blocking",
        "nonportable_policy_allowed": "blocking", "missing_value_policy": "blocking",
        "snapshot_pin_externalized": "scoped",
    }
    assert not exported.payload["metrics"]


@both
@pytest.mark.parametrize("ordering", ["reverse", "duplicate"])
def test_operation_list_must_match_the_standalone_wire_exactly(fmt, ordering):
    raw = _graph().wire()
    if ordering == "reverse":
        raw["policy"]["allowed"].reverse()
    else:
        raw["policy"]["allowed"].append("C01")
    exported = _export(fmt, raw)
    assert exported.equivalence == "roundtrip_only"
    _blocked(exported, "nonportable_policy_allowed")
    assert exported.payload["tsm"]["definition"]["policy"]["allowed"] == raw["policy"]["allowed"]


@both
def test_standard_standalone_policy_scope_disclosed(fmt):
    raw = _graph().wire()
    exported = _export(fmt, raw)
    assert exported.equivalence == "full_equivalent"
    assert _draft(_import(fmt, exported.payload)).policy.allowed == raw["policy"]["allowed"]
    plain = _import(fmt, _core(fmt, raw))
    assert any(loss.feature == "standalone_policy_defaults" and loss.severity == "scoped" for loss in plain.losses)
    candidate = _draft(plain)
    assert candidate.binding.uses == ["explore"]
    assert candidate.policy.compare == "difference" and candidate.policy.min_group_size == 1
    assert set(candidate.policy.allowed) == set(raw["policy"]["allowed"])


def _depth(value):
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return max((1 + _depth(child) for child in children), default=0)


@both
def test_depth_16_export_reimports_with_canonical_replayable_trace(fmt):
    raw = _graph().wire()
    expr = raw["evaluation_scope"].pop("population")
    for _ in range(4):
        expr = {"op": "not", "children": [expr]}
    raw["operands"]["a"]["where"] = expr
    raw["name"] = "数值"
    graph = DefinitionGraph.model_validate(raw)
    exported = _export(fmt, graph)
    assert _depth(exported.payload) == 16
    assert exported.equivalence == "full_equivalent"
    assert verify_exchange_offline(exported) == exported
    imported = _import(fmt, exported.payload)
    trace = imported.payload
    assert imported.equivalence == "full_equivalent"
    assert _draft(imported) == graph
    assert _depth(trace) <= 16 and _depth(trace["tsm_draft"]) <= 15
    assert "source_payload" not in trace
    assert trace["source_payload_json"] == json.dumps(
        exported.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    )
    assert json.loads(trace["source_payload_json"]) == exported.payload
    assert trace["source_payload_digest"] == digest(exported.payload) == imported.source_definition_digest
    assert verify_exchange_offline(imported.wire()) == imported
    assert get_exchange_adapter(fmt).verify_exchange_offline(imported) == imported
    for change in ({"source_payload_digest": "0" * 64}, {"source_payload_json": "{"},
                   {"source_payload_json": " " + trace["source_payload_json"]}, {"source_payload": exported.payload}):
        forged = imported.wire()
        forged["payload"].update(change)
        forged["envelope_digest"] = compute_exchange_digest(forged)
        _mismatch(forged)


@both
@pytest.mark.parametrize("depth", [15, 16, 17])
def test_source_trace_at_depth_boundary_preserves_literal_keys(fmt, depth):
    payload = _core(fmt, _graph())
    value = {"x": 1, " x ": " literal "}
    for _ in range(depth - 2):
        value = [value]
    payload["meta"] = value
    assert _depth(payload) == depth
    if depth == 17:
        with pytest.raises(Refusal) as exc:
            _import(fmt, payload)
        assert exc.value.code == "invalid_exchange_json"
        return
    imported = _import(fmt, payload)
    trace = imported.payload
    assert verify_exchange_offline(imported) == imported
    if depth == 15:
        assert trace["source_payload"] == payload and "source_payload_json" not in trace
    else:
        assert json.loads(trace["source_payload_json"]) == payload and "source_payload" not in trace


def test_deep_candidate_is_blocked_without_losing_standalone_source():
    source = _manifest()
    source["metrics"][0]["type_params"]["numerator"]["filter"] = "NOT " * 6 + "p = 'A'"
    imported = _import(MF, source)
    _blocked(imported, "draft_depth")
    assert imported.payload["source_payload"] == source


@both
@pytest.mark.parametrize("settings", [
    {"rounding": "HALF_UP"},
    {"mode": "bounded_decimal", "decimal_scale": 0},
    {"mode": "bounded_decimal", "decimal_scale": 6, "rounding": "HALF_UP"},
])
def test_numeric_policy_blocks_each_nonportable_wire_field(fmt, settings):
    raw = _graph(formula="divide").wire()
    raw["numeric"].update(settings)
    graph = DefinitionGraph.model_validate(raw)
    assert graph.numeric != NumericPolicy()
    exported = _export(fmt, graph)
    assert exported.equivalence == "roundtrip_only"
    expected = {(f"numeric.{key}", f"nonportable_policy_{key}") for key in settings}
    assert {(item.element_path, item.feature) for item in exported.losses} == expected
    assert all(item.severity == "blocking" and item.affected_operations == AnalysisPolicyV2().allowed
               for item in exported.losses)
    assert exported.payload["tsm"]["definition"]["numeric"] == graph.numeric.wire()
    _blocked(exported)
    imported = _import(fmt, exported.payload)
    _blocked(imported)
    assert imported.losses == exported.losses
    _blocked(_import(fmt, _core(fmt, graph)))


@both
def test_all_changes_block_even_when_projection_would_use_tse_staging(fmt):
    graph = _graph(formula="divide")
    graph.binding.facts["f"].known_at_column = "seen"
    graph.policy = AnalysisPolicyV2(
        ratio=("a", "b"), allowed=["C01", "C04"], entry="entry_net", compare="relative",
        unequal_months="daily_rate", min_group_size=8, max_groups=8, direction="higher",
    )
    graph.numeric = NumericPolicy(mode="bounded_decimal", decimal_scale=6, rounding="HALF_UP")
    exported = _export(fmt, graph)
    _blocked(exported)
    expected = {}
    for prefix, declared, standalone in (
        ("policy", graph.policy.wire(), AnalysisPolicyV2(ratio=("a", "b")).wire()),
        ("numeric", graph.numeric.wire(), NumericPolicy().wire()),
    ):
        for key, value in declared.items():
            if value != standalone[key]:
                expected[f"{prefix}.{key}"] = f"nonportable_policy_{key}"
    assert {loss.element_path: loss.feature for loss in exported.losses if loss.severity == "blocking"} == expected
    assert any(loss.feature == "bitemporal_cutoff" for loss in exported.losses)
    assert exported.equivalence == "roundtrip_only" and not exported.payload["metrics"]


@both
def test_unequal_month_policy_changes_the_actual_comparison(fmt):
    def point(value, start, end, days):
        return {"id": start, "kind": "actual", "scope": "same", "release": "r", "coverage": {},
                "parent": {"value": value}, "window": {"start": start, "end": end, "days": days}}

    current = point(308, "2026-02-01", "2026-03-01", 28)
    initial = point(310, "2026-01-01", "2026-02-01", 31)
    graph = _graph()
    assert compare(_draft(_import(fmt, _core(fmt, graph))), current, initial)["value"] == "-2"
    graph.policy.unequal_months = "daily_rate"
    assert compare(graph, current, initial)["value"] == "1"
    _blocked(_export(fmt, graph), "nonportable_policy_unequal_months")
    graph.policy.unequal_months = "reject"
    with pytest.raises(Refusal) as exc:
        compare(graph, current, initial)
    assert exc.value.code == "calendar_mismatch"
    _blocked(_export(fmt, graph), "nonportable_policy_unequal_months")


@both
def test_standalone_ratio_inference_cannot_change_wire_policy(fmt):
    graph = _graph(formula="divide")
    assert _export(fmt, graph).equivalence == "full_equivalent"
    graph.policy.ratio = None
    _blocked(_export(fmt, graph), "nonportable_policy_ratio")
    # A ratio proved algebraically in TSM need not be the external root's two
    # direct additive inputs. The standalone reader cannot restore that proof.
    raw = _graph(formula="divide").wire()
    raw["formulas"]["product"] = {"node_id": "product", "label": "Product", "op": "multiply", "inputs": ["a", "b"]}
    raw["formulas"]["square"] = {"node_id": "square", "label": "Square", "op": "multiply", "inputs": ["b", "b"]}
    raw["formulas"]["result"]["inputs"] = ["product", "square"]
    _blocked(_export(fmt, DefinitionGraph.model_validate(raw)), "nonportable_policy_ratio")
