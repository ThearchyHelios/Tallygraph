"""Original ranges, separately authorised endpoints and shared grain in two synthetic studies."""
from copy import deepcopy

import pytest

from app.tally.host import agent, learn_evidence as evidence, learn_obligations as duties
from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources, ref
from app.tally.host.learning import validate_proposal


ROLES = "M3 是实际明细。N5 是独立应报清单。"


def study(*, nursery=False, roles=ROLES, grain=None, extra=""):
    if nursery:
        title, day, keys = "苗圃盘点", "check_day", ["bed", "lot"]
    else:
        title, day, keys = "场馆验票", "gate_day", ["ticket"]
    verdict = title + "计数"
    if grain is None:
        grain = f"双方采用业务日 {day} 和业务键 {'、'.join(keys)}。"
    materials = roles + grain + extra + verdict + "。"
    columns = {day: "DATE", **dict.fromkeys(keys, "TEXT"), "aux": "TEXT"}
    tables = {"M3": dict(source_id="a", snapshot_id="pin", table="events", columns=columns),
              "N5": dict(source_id="b" if nursery else "a", snapshot_id="pin2" if nursery else "pin",
                         table="register", columns=deepcopy(columns))}
    link = dict(day=day, keys=keys)
    draft = dict(name=title, unit="", axes={}, fact=dict(table="M3", **link), roster=dict(table="N5", **link),
                 variants=[dict(meaning=verdict, quote=verdict, left=dict(op="count"))])
    prop = validate_proposal(draft, tables, materials)["proposal"]
    return Sources(dict(materials=materials, tables=tables)), prop


def claim(book, table, field, quote, slot="identity"):
    start = book.text.index(quote)
    return dict(kind="identity", slot=slot, table=table, field=field, ref=ref(book.text, start, start+len(quote)))


def binding(book, prop):
    return evidence.source_binding(book, prop, lambda s: True, needs=anchors(book))


@pytest.mark.parametrize("nursery", [False, True])
def test_joint_grain_covers_two_endpoints_with_one_original(nursery):
    book, prop = study(nursery=nursery)
    gap, proof = binding(book, prop)
    assert not gap and not proof["pending"]
    key = prop["fact"]["keys"][-1]
    checks = duties.verify(book, prop, [claim(book, "N5", key, key)])
    here = [item for item in checks if item.get("field") == key]
    assert {i["table"] for i in here} == {"M3", "N5"}
    assert len({tuple(i["ref"]) for i in here}) == 1
    assert proof["references"].count(here[0]["ref"]) == 1
    assert checks == duties.verify(book, prop, [], needs=anchors(book))
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [claim(book, "N5", key, key, "time")])


def test_one_bad_endpoint_does_not_erase_the_other_premises():
    book, prop = study(nursery=True, grain="M3 业务日 check_day。M3 联合身份 bed、lot。",
                       extra="每日应报成员为 (A1, B2)。")
    items = list(duties._premises(book, prop))
    assert {"source", "identity", "requirement"} <= {i["kind"] for i in items}
    assert not [i for i in items if i["table"] == "N5" and i["kind"] == "identity"]
    with pytest.raises(agent.Repair, match="引文"):
        duties.verify(book, prop, [claim(book, "N5", "bed", "bed")])
    with pytest.raises(agent.Repair, match="N5.*check_day"):
        duties.verify(book, prop, [claim(book, "M3", "bed", "bed")])


def test_current_occurrences_supplied_by_host_are_not_replaced_by_a_second_parse():
    book, prop = study(extra="业务键 aux。")
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [])
    needs = (n for n in anchors(book) if n.value != "aux")
    checked = duties.verify(book, prop, [], needs=needs)
    assert not any(i.get("field") == "aux" for i in checked)
    with pytest.raises(agent.Repair, match="引文"):
        duties.verify(book, prop, [claim(book, "M3", "ticket", "ticket")], needs=[])


def test_separate_declarations_can_account_for_identical_cross_upload_roles():
    grain = "M3 业务日 check_day。N5 业务日 check_day。M3 联合身份 bed、lot。N5 联合身份 bed、lot。"
    book, prop = study(nursery=True, grain=grain)
    expected = claim(book, "N5", "lot", "N5 联合身份 bed、lot")
    assert duties.verify(book, prop, [expected])
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [dict(expected, table="M3")])
    with pytest.raises(agent.Repair):
        duties.verify(*study(nursery=True, grain=grain, extra="N5 lot 不对应 M3 lot。"), [])
    assert duties.verify(*study(nursery=True, grain=grain, extra="旧版 N5 lot 不对应 M3 lot。"), [])


def test_joint_references_do_not_prove_independent_generation():
    with pytest.raises(agent.Repair):
        duties.verify(*study(roles="M3 是实际明细。N5 是应报清单。"), [])
    with pytest.raises(agent.Repair):
        duties.verify(*study(extra="N5 是 M3 的副本。"), [])
    assert duties.verify(*study(extra="旧版 N5 是 M3 的副本。"), [])


def test_relation_output_uses_the_same_filtered_source_and_only_commits_on_success():
    book, prop = study(nursery=True)
    relation = {}
    def select(section):
        return "N5" not in section.body

    assert evidence.source_binding(book, prop, select, needs=anchors(book))[0]
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [], needs=anchors(book), usable=select, relation=relation)
    assert relation == {}
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [claim(book, "M3", "lot", "bed")], relation=relation)
    assert relation == {}
    assert duties.verify(book, prop, [], needs=anchors(book), usable=lambda section: True, relation=relation)
    assert relation == binding(book, prop)[1]
    relation = {}
    assert duties.verify(book, dict(prop, roster=None), [], relation=relation)
    assert relation == {}


def test_only_a_current_counterexample_can_authorize_an_optional_key_for_both_paths():
    book, prop = study(extra="可考虑 aux 共同标识。")
    original = evidence.identity(prop)
    for side in ("fact", "roster"):
        prop[side]["keys"].append("aux")
    excluded = dict(pair=original, kind="counterexample", current=True, effect="check", ref="result")
    relation = {}
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [], exclusions=[dict(excluded, current=False)], relation=relation)
    assert not relation
    assert duties.verify(book, prop, [], exclusions=[excluded], relation=relation)
    gap, ordinary = evidence.source_binding(book, prop, lambda section: True, needs=anchors(book),
                                            exclusions=[excluded])
    assert not gap and relation == ordinary
    assert relation["supplement"]["failed"] == excluded["effect"]


@pytest.mark.parametrize("edge, child, side", [
    ("M3 是 N5 的副本。", "M3", "fact"),
    ("N5 的镜像是 M3。", "M3", "fact"),
    ("N5 是 M3 的副本。", "N5", "roster"),
])
def test_identify_the_dependent_endpoint_before_or_after_its_designation(edge, child, side):
    for roles in (ROLES + edge, edge + ROLES):
        book, prop = study(roles=roles)
        assert binding(book, prop)[0]
        state = dict(tables=book.tables, materials=book.text, proposal=prop)
        [issue] = evidence.source_revocations(state)
        assert issue["table"] == child and issue["role"] == side
        assert book.read(issue["ref"]) == edge[:-1]
        with pytest.raises(agent.Repair):
            duties.verify(book, prop, [])


def test_a_declared_key_order_cannot_be_rewritten_on_both_sides():
    book, prop = study(nursery=True)
    for link in ("fact", "roster"):
        prop[link]["keys"].reverse()
    assert binding(book, prop)[0]
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [])


def test_an_extra_link_does_not_extend_a_declared_identity():
    book, prop = study(extra="M3 aux 对应 N5 aux。")
    for link in ("fact", "roster"):
        prop[link]["keys"].append("aux")
    assert binding(book, prop)[0]


@pytest.mark.parametrize("alias", [False, True])
def test_cross_upload_recovery_with_separate_day_and_identity_proofs(alias):
    book, prop = study(nursery=True)
    tables = deepcopy(book.tables)
    text = book.text
    if alias:
        tables["N5"]["columns"]["batch"] = tables["N5"]["columns"].pop("lot")
        prop["roster"]["keys"][-1] = "batch"
        text += "N5 batch 对应 M3 lot。"
    book = Sources(dict(materials=text, tables=tables))
    assert duties.verify(book, prop, [])
    omitted = dict(prop, roster=None)
    result = evidence.documented_control(book, omitted, lambda s: True, needs=anchors(book))
    assert result and result[0] == prop["roster"]
    assert all(book.read(pointer) for pointer in result[1])
    partial, _ = study(nursery=True, grain="M3 业务日 check_day。M3 联合身份 bed、lot。")
    assert not evidence.documented_control(partial, omitted, lambda s: True, needs=anchors(partial))


def test_no_independent_control_by_coincidental_catalog_labels():
    book, prop = study(roles="", extra="第一项合计 amount。")
    tables = deepcopy(book.tables)
    tables["M3"]["table"] = "actual"
    tables["N5"]["table"] = "expected"
    tables["M3"]["columns"]["amount"] = "INTEGER"
    prop["variants"][0]["left"].update(op="sum", field="amount")
    # The structural trial remains possible. Submission requires independent
    # current references even if both catalog labels look like role names.
    for table in tables.values():
        table.pop("source_id")
    for source in (None, "single"):
        if source:
            for table in tables.values():
                table["source_id"] = source
        gap, proof = binding(Sources(dict(materials=book.text, tables=tables)), prop)
        assert not gap and proof["independence"] == []
        documented = Sources(dict(materials=ROLES + book.text, tables=tables))
        gap, proof = binding(documented, prop)
        assert not gap and [documented.read(p) for p in proof["independence"]] == ["N5 是独立应报清单"]


def test_an_independent_origin_can_support_a_separately_named_register():
    book, prop = study(roles="M3 是实际明细。N5 是应报名册。按独立清单核对。")
    pointer = book.cite("按独立清单核对")
    linked = dict(kind="source", slot="roster", table="N5", ref=pointer)
    proof = {}
    assert duties.verify(book, prop, [linked], relation=proof)
    assert pointer in proof["references"]
    assert pointer in proof["independence"]
    with pytest.raises(agent.Repair):
        duties.verify(book, prop, [dict(linked, ref=book.cite("核对"))])


def test_independence_is_recomputable_without_occurrences_or_an_old_relation(monkeypatch):
    from app.tally.host import learn_review

    book, prop = study(nursery=True)
    expected = binding(book, prop)[1]["independence"]
    assert expected
    monkeypatch.setattr(learn_review, "anchors", lambda *args, **kwargs: pytest.fail("unexpected reparse"))
    assert evidence.independence(book, prop, lambda s: True) == expected
    assert evidence.independence(book, prop, lambda s: "N5" not in s.body) == []
    assert evidence.independence(book, dict(prop, roster=None), lambda s: True) == []
    for change in ("N5 是 M3 的副本。", "撤回 N5 的独立性声明。", "M3 是 N5 的副本。"):
        changed, _ = study(nursery=True, extra=change)
        assert evidence.independence(changed, prop, lambda s: True) == []
    restored, _ = study(nursery=True, extra="N5 不是独立应报清单。重新确认 N5 是独立应报清单。")
    [new] = evidence.independence(restored, prop, lambda s: True)
    assert restored.read(new) == "重新确认 N5 是独立应报清单"
    assert not evidence.independence(restored, prop, lambda s: "重新确认" not in s.body)
