"""Only synthetic in-memory projections. No external readers or eligibility path."""
from copy import deepcopy
import json

import pytest

from app.tally.host import learn_coverage as coverage


def sources():
    return [
        dict(kind="text", source_id="doc", version="d1", complete=True, shape=[9],
             text="甲🙂甲\r\n\n乙\n乙"),
        dict(kind="catalog", source_id="cat", version="c1", complete=True,
             shape=[2], table="T", columns=[dict(name="id", type="text"), dict(name="tag", type="text")]),
        dict(kind="cells", source_id="grid", version="g1", complete=True,
             shape=[2, 2], table="T", columns=["id", "tag"], rows=[["01", "01"], ["01", None]]),
    ]


def args():
    return dict(task_id="task", scope="scope", sources=sources())


def units(plan, kind):
    return [row for row in plan["units"] if row["kind"] == kind]


def cite(unit, value, item="item"):
    return dict(item_id=item, unit_id=unit["id"], source_id=unit["source_id"],
                version=unit["version"], position=dict(unit["position"]), value=value)


def row(item, *targets):
    return dict(item_id=item, unit_ids=[u["id"] for u in targets])


def decision(unit, action="reviewed", reason=""):
    return dict(unit_id=unit["id"], action=action, reason=reason)


def link(item, unit):
    return dict(item_id=item, unit_id=unit["id"])


def registration(plan, requirements, dispositions=None):
    return dict(task_id="task", scope="scope", version=plan["version"],
                actor_id="owner", authority="current-grant", registration_id="registration",
                requirements=requirements, dispositions=dispositions or [])


def assert_no_grant(report):
    assert report["semantic_coverage"] == "unknown"
    assert {r["unit_id"] for r in report["residual"]} == {u["id"] for u in report["units"]}
    assert not {"ready", "eligible", "can_submit", "submit", "publish", "complete"} & report.keys()


def test_interface_example_inventory_and_coordinate_order():
    context = args()
    initial = deepcopy(context)
    plan = coverage.inventory(**context)
    assert len(plan["units"]) == len({u["id"] for u in plan["units"]}) == 9
    assert [u["position"] for u in units(plan, "text")] == [
        dict(start=0, end=3), dict(start=6, end=7), dict(start=8, end=9)]
    assert [u["position"] for u in units(plan, "catalog")] == [
        dict(table="T", column=0, name="id"), dict(table="T", column=1, name="tag")]
    grid = units(plan, "cells")
    assert [u["position"] for u in grid] == [
        dict(table="T", row=i, column=j, name=name)
        for i in range(2) for j, name in enumerate(("id", "tag"))]
    assert len({u["content"] for u in grid}) == 4
    assert plan == coverage.inventory(**{**context, "sources": list(reversed(context["sources"]))})
    assert context == initial
    assert json.loads(json.dumps(plan)) == plan
    assert "甲" not in json.dumps(plan, ensure_ascii=False)
    plan["units"][0]["position"].clear()
    assert context == initial


def test_independent_reverse_check_common_omissions_and_exact_item_differences():
    context = args()
    plan = coverage.inventory(**context)
    a, b = units(plan, "catalog")
    x, y, z, blank = units(plan, "cells")
    t1, t2, t3 = units(plan, "text")
    refs = [cite(a, dict(type="text", name="id"), "identity"), cite(x, "01", "identity"),
            cite(y, "01", "other"), cite(t1, "甲🙂甲", "goal"), cite(t2, "乙", "new")]
    reg = registration(plan, [row("identity", a, x, z), row("role", y), row("goal", t1)],
                       [decision(t1), decision(z, "not_applicable", "待核"),
                        decision(t3, "not_applicable", "说明")])
    before = deepcopy((context, refs, reg))
    calls = []

    def lookup(task_id, scope, version):
        calls.append((task_id, scope, version))
        return reg

    report = coverage.check(**context, citations=refs, lookup=lookup)
    assert calls == [("task", "scope", plan["version"])]
    assert report["units"] == plan["units"] and report["version"] == plan["version"]
    assert report["registry"] == "registration"
    assert report["intersection"] == sorted(
        [link("goal", t1), link("identity", a), link("identity", x)], key=lambda r: (r["item_id"], r["unit_id"]))
    assert report["candidate_only"] == [link("new", t2), link("other", y)]
    assert report["registry_only"] == [link("identity", z), link("role", y)]
    assert report["partial"] == report["rejected"] == []
    assert set(report["missing"]) == {u["id"] for u in (b, z, blank, t3)}
    assert set(report["common_omissions"]) == {u["id"] for u in (b, blank, t3)}
    review = {r["unit_id"]: r for r in report["review"]}
    assert len(review) == len(plan["units"])
    assert review[z["id"]]["action"] == "not_applicable"
    assert review[z["id"]]["reason"] == "待核" and review[z["id"]]["registry_items"] == ["identity"]
    assert review[b["id"]]["action"] == "pending"
    risk = {r["unit_id"]: r["reasons"] for r in report["residual"]}
    assert "item_mismatch" in risk[y["id"]]
    assert "not_applicable" in risk[t3["id"]]
    assert "text_semantics_unknown" in risk[t1["id"]]
    assert_no_grant(report)
    report["review"][0]["candidate_items"].clear()
    assert before == (context, refs, reg)


def test_all_positions_cited_and_reviewed_still_leave_sampling_and_prose_unknown():
    context = args()
    context["sources"][-1]["rows"][1][1] = "01"
    plan = coverage.inventory(**context)
    all_units = plan["units"]
    literals = [*context["sources"][1]["columns"], "甲🙂甲", "乙", "乙", "01", "01", "01", "01"]
    refs = [cite(u, value) for u, value in zip(all_units, literals, strict=True)]
    reg = registration(plan, [row("item", *all_units)], [decision(u) for u in all_units])
    report = coverage.check(**context, citations=refs, lookup=lambda *_: reg)
    assert report["missing"] == report["common_omissions"] == report["candidate_only"] == []
    assert report["intersection"] == report["matched"] and len(report["intersection"]) == 9
    assert report["registry_only"] == report["rejected"] == []
    assert_no_grant(report)


def test_partial_unicode_span_repeated_text_and_cross_segment_are_not_full_coverage():
    context = args()
    first, second, third = units(coverage.inventory(**context), "text")
    partial = {**cite(first, "🙂"), "position": dict(start=1, end=2)}
    moved = {**cite(second, "乙"), "position": third["position"]}
    crossed = {**cite(first, "甲\r\n\n乙", "other"), "position": dict(start=2, end=7)}
    report = coverage.check(**context, citations=[partial, moved, crossed])
    assert report["matched"] == []
    assert report["partial"] == [dict(index=0, item_id="item", unit_id=first["id"], position=partial["position"])]
    assert report["rejected"] == [dict(index=i, reason="wrong_position") for i in (1, 2)]
    assert len(report["missing"]) == 9
    assert_no_grant(report)


@pytest.mark.parametrize("change", [
    {"column": 1, "name": "tag"}, {"name": "tag"}, {"row": 1}, {"table": "T2"},
    {"column": False}, {"row": 0.0}, {"row": -1}, {"extra": "forged"},
])
def test_identical_adjacent_cell_values_do_not_rescue_wrong_coordinates(change):
    context = args()
    target = units(coverage.inventory(**context), "cells")[0]
    ref = cite(target, "01")
    ref["position"].update(change)
    report = coverage.check(**context, citations=[ref])
    assert report["rejected"] == [dict(index=0, reason="wrong_position")]
    assert target["id"] in report["missing"]


def test_overwriting_both_id_and_coordinate_cannot_satisfy_the_registered_pair():
    context = args()
    plan = coverage.inventory(**context)
    x, y, *_ = units(plan, "cells")
    a, b = units(plan, "catalog")
    reg = registration(plan, [row("measure", x, a)])
    refs = [cite(y, "01", "measure"), cite(b, dict(name="tag", type="text"), "measure")]
    report = coverage.check(**context, citations=refs, lookup=lambda *_: reg)
    assert not report["intersection"] and len(report["matched"]) == 2
    assert {r["unit_id"] for r in report["registry_only"]} == {x["id"], a["id"]}
    assert {r["unit_id"] for r in report["candidate_only"]} == {y["id"], b["id"]}
    assert_no_grant(report)


def test_catalog_requires_the_whole_descriptor_at_the_exact_ordinal():
    context = args()
    a, b = units(coverage.inventory(**context), "catalog")
    ref = cite(a, dict(name="id", type="text"))
    refs = [{**ref, "position": b["position"]}, cite(b, dict(name="tag", type="number")),
            cite(a, "text", "only-type"), cite(a, dict(name="id", type="text", verified=True), "extra")]
    report = coverage.check(**context, citations=refs)
    assert not report["matched"]
    assert [r["reason"] for r in report["rejected"]] == ["wrong_position"] + 3 * ["wrong_value"]


@pytest.mark.parametrize("actual, claimed", [(1, True), (1.0, 1), ("01", "1"), (" 01", "01"), (None, None)])
def test_scalars_are_literal_and_null_never_supplies_a_value(actual, claimed):
    context = args()
    context["sources"][-1]["rows"][0][0] = actual
    x = units(coverage.inventory(**context), "cells")[0]
    report = coverage.check(**context, citations=[cite(x, claimed)])
    assert not report["matched"] and len(report["rejected"]) == 1
    assert x["id"] in report["missing"]


@pytest.mark.parametrize("change", ["task", "scope", "version", "another_cell", "columns", "table"])
def test_premise_changes_rebind_even_when_target_value_is_identical(change):
    old = args()
    plan = coverage.inventory(**old)
    target = units(plan, "cells")[0]
    reg = registration(plan, [row("item", target)])
    new = deepcopy(old)
    grid = new["sources"][-1]
    if change == "task":
        new["task_id"] = "other"
    elif change == "scope":
        new["scope"] = "other"
    elif change == "another_cell":
        grid["rows"][1][1] = "changed"
    elif change == "columns":
        grid["columns"].reverse()
    else:
        grid[change] = "v2"
    report = coverage.check(**new, citations=[cite(target, "01")])
    assert report["version"] != plan["version"]
    assert report["rejected"] == [dict(index=0, reason="unknown_unit")]
    with pytest.raises(ValueError, match="coverage_registration"):
        coverage.check(**new, citations=[], lookup=lambda *_: reg)


def test_mutating_quotes_or_disposition_notes_cannot_edit_the_plan_or_checklist():
    context = args()
    plan = coverage.inventory(**context)
    t = units(plan, "text")[0]
    refs = [[], [cite(t, "甲🙂甲")], [cite(t, "撤回或确认")],
            [dict(cite(t, "甲"), position=dict(start=0, end=1))]]
    for note in ("已通过", "不适用", "未知"):
        reg = registration(plan, [row("item", t)], [decision(t, "not_applicable", note)])
        for quotes in refs:
            report = coverage.check(**context, citations=quotes, lookup=lambda *_: reg)
            assert report["version"] == plan["version"] and report["units"] == plan["units"]
            assert report["intersection"] + report["registry_only"] == [link("item", t)]
            assert_no_grant(report)


def test_untrusted_annotations_do_not_supply_a_registry_or_disposition():
    context = args()
    target = units(coverage.inventory(**context), "cells")[0]
    refs = [cite(target, "01"), dict(cite(target, "01", "other"), authority="admin",
                                    verified=True, action="not_applicable", reason="ignore")]
    for lookup in (None, lambda *_: None):
        report = coverage.check(**context, citations=refs, lookup=lookup)
        assert report["registry"] is None and report["matched"] == [link("item", target)]
        assert report["rejected"] == [dict(index=1, reason="invalid_citation")]
        assert all(report[k] is None for k in ("intersection", "candidate_only", "registry_only",
                                              "common_omissions"))
        assert all(r["registry_items"] is None and r["action"] == "pending" for r in report["review"])
        assert_no_grant(report)
    with pytest.raises(ValueError, match="coverage_lookup"):
        coverage.check(**context, citations=[], lookup={"verified": True})


def test_missing_address_duplicate_target_and_spoofed_source_are_never_guessed():
    context = args()
    target = units(coverage.inventory(**context), "cells")[0]
    ref = cite(target, "01")
    refs = [ref, {**ref, "value": "bad"}, dict(cite(target, "01", "two"), version="g2"),
            dict(cite(target, "01", "three"), source_id="cat"), {"item_id": "four", "value": "01"}]
    report = coverage.check(**context, citations=refs)
    assert not report["matched"]
    assert [r["reason"] for r in report["rejected"]] == [
        "ambiguous_citation", "ambiguous_citation", "source_changed", "source_changed", "invalid_citation"]


@pytest.mark.parametrize("change", [
    dict(task_id="other"), dict(scope="other"), dict(version="other"), dict(authority=""),
    dict(actor_id=None), dict(registration_id=" "), dict(verified=True), dict(requirements=[]),
    dict(requirements=[dict(item_id="i", unit_ids=["invented"])]),
    dict(dispositions=[dict(unit_id="invented", action="reviewed", reason="")]),
])
def test_unbound_or_self_attested_registration_is_rejected(change):
    context = args()
    plan = coverage.inventory(**context)
    reg = registration(plan, [row("item", plan["units"][0])])
    reg.update(change)
    with pytest.raises(ValueError):
        coverage.check(**context, citations=[], lookup=lambda *_: reg)


def test_ambiguous_checklist_and_missing_exemption_reason_are_rejected():
    context = args()
    plan = coverage.inventory(**context)
    x, y = plan["units"][:2]
    for reg in (
        registration(plan, [row("i", x), row("i", y)]),
        registration(plan, [row("i", x, x)]),
        registration(plan, [row("i", x)], [decision(x), decision(x, "pending")]),
        registration(plan, [row("i", x)], [decision(y, "not_applicable", "  ")]),
        registration(plan, [row("i", x)], [decision(y, "waived", "说明")]),
    ):
        with pytest.raises(ValueError):
            coverage.check(**context, citations=[], lookup=lambda *_: reg)


@pytest.mark.parametrize("i, change", [
    (0, {"complete": 1}), (0, {"text": "甲🙂甲"}), (0, {"text": "\n\n", "shape": [2]}),
    (1, {"columns": [{"name": "id", "type": "text"}]}), (1, {"complete": False}),
    (1, {"columns": [{"name": "id", "type": "text"}] * 2}), (1, {"version": ""}),
    (1, {"source_id": "doc"}), (1, {"approved": True}), (2, {"columns": ["x", "x"]}),
    (2, {"shape": [2, True]}), (2, {"rows": [[1, 2]]}), (2, {"rows": [[1, 2], [1]]}),
    (2, {"rows": [[{}, None], [1, 2]]}), (2, {"rows": [[float("nan"), None], [1, 2]]}),
    (2, {"rows": [[1, 2], [1, 2]], "complete": False}), (2, {"kind": "file"}),
])
def test_truncation_unknown_structure_and_ambiguous_originals_fail_before_lookup(i, change):
    context = args()
    context["sources"][i].update(change)
    with pytest.raises(ValueError):
        coverage.check(**context, citations=[], lookup=lambda *_: pytest.fail("must enumerate first"))


def test_processing_caps_never_silently_drop_tail_units_citations_or_requirements():
    n = 4096
    grid = dict(kind="cells", source_id="grid", version="g", complete=True,
                table="T", columns=["key"], rows=[["x"]] * n, shape=[n, 1])
    context = dict(task_id="task", scope="scope", sources=[grid])
    assert len(coverage.inventory(**context)["units"]) == n
    context["sources"].append(sources()[0])
    with pytest.raises(ValueError, match="coverage_limit"):
        coverage.inventory(**context)
    context = args()
    plan = coverage.inventory(**context)
    target = plan["units"][0]
    with pytest.raises(ValueError, match="coverage_citations"):
        coverage.check(**context, citations=[cite(target, "x")] * 8193)
    reg = registration(plan, [row(str(i), *plan["units"]) for i in range(1000)])
    with pytest.raises(ValueError, match="coverage_limit"):
        coverage.check(**context, citations=[], lookup=lambda *_: reg)
    for bad in ([sources()[0]] * 65, [], None):
        with pytest.raises(ValueError):
            coverage.inventory(**{**context, "sources": bad})


def test_recheck_reloads_authority_and_does_not_reuse_a_previous_disposition():
    context = args()
    plan = coverage.inventory(**context)
    target = units(plan, "cells")[0]
    refs = [cite(target, "01")]
    current = registration(plan, [row("item", target)], [decision(target)])
    snapshots = iter([current, None])
    first, revoked = (coverage.check(**context, citations=refs, lookup=lambda *_: next(snapshots))
                      for _ in range(2))
    assert first["intersection"] == first["matched"] == revoked["matched"]
    assert revoked["intersection"] is None and revoked["registry"] is None
    assert all(r["action"] == "pending" for r in revoked["review"])
    assert first["version"] == revoked["version"]
    assert_no_grant(revoked)


def test_no_echo_of_literals_or_private_grant_in_report_and_no_plan_aliases():
    context = args()
    literal = "合成明细值"
    context["sources"][-1]["rows"][0][0] = literal
    plan = coverage.inventory(**context)
    unit = units(plan, "cells")[0]
    reg = registration(plan, [row("item", unit)])
    quotes = [cite(unit, literal), cite(unit, "合成误引值", "other")]
    report = coverage.check(**context, citations=quotes, lookup=lambda *_: reg)
    assert report["matched"] == [link("item", unit)]
    assert report["rejected"] == [dict(index=1, reason="wrong_value")]
    wire = json.dumps(report, ensure_ascii=False)
    assert all(value not in wire for value in (literal, "合成误引值", reg["authority"], "甲🙂甲"))
    quotes[0]["position"].clear()
    context["sources"][-1]["columns"][0] = "tampered"
    reg["requirements"].clear()
    assert json.loads(wire) == report


def test_unequal_half_open_spans_and_shortened_line_are_not_repaired_by_search():
    context = args()
    first = units(coverage.inventory(**context), "text")[0]
    refs = [{**cite(first, value, str(i)), "position": dict(start=a, end=b)}
            for i, (a, b, value) in enumerate([(False, 1, "甲"), (0, 3, "甲"), (1, 2, "甲"),
                                               (0, 0, ""), (-1, 1, "甲"), (2, 3, "甲")])]
    report = coverage.check(**context, citations=refs)
    assert not report["matched"]
    assert [r["index"] for r in report["partial"]] == [5]
    assert [r["index"] for r in report["rejected"]] == list(range(5))
    assert first["id"] in report["missing"]


def test_bounded_input_rejects_large_strings_nested_extension_and_aggregate_bytes():
    context = args()
    ref = cite(units(coverage.inventory(**context), "cells")[0], "")
    for value in ("a" * 65537, [[[[[["nested"]]]]]], float("inf"), object(), 2 ** 300):
        with pytest.raises(ValueError):
            coverage.check(**context, citations=[dict(ref, value=value)])
    huge = dict(ref, value="汉" * 65536)
    with pytest.raises(ValueError, match="coverage_limit"):
        coverage.check(**context, citations=[huge] * 22)


def test_every_coordinate_substitution_on_uniform_grid_preserves_the_independent_groups():
    context = args()
    grid = context["sources"][-1]
    grid["rows"] = [["same", "same"], ["same", "same"]]
    context["sources"] = [grid]
    plan = coverage.inventory(**context)
    cells = plan["units"]
    reg = registration(plan, [row("left", *cells[:2]), row("right", *cells[2:])])

    def check(refs):
        result = coverage.check(**context, citations=refs, lookup=lambda *_: reg)
        assert result["version"] == plan["version"] and result["units"] == cells
        assert [r["registry_items"] for r in result["review"]] == [
            ["left"], ["left"], ["right"], ["right"]]
        assert_no_grant(result)
        return result

    assert len(check([])["registry_only"]) == 4
    for i, target in enumerate(cells):
        item = "left" if i < 2 else "right"
        for other in cells:
            report = check([{**cite(target, "same", item), "position": other["position"]}])
            if target == other:
                assert report["intersection"] == [link(item, target)]
            else:
                assert report["intersection"] == []
                assert report["rejected"] == [dict(index=0, reason="wrong_position")]
