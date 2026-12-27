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
