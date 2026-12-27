"""Synthetic plot surveys and parcel dispatch. No provider or database reads."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period
from app.tally.host import agent, learn_evidence, learn_obligations, learning, trials
from app.tally.host.learn_sources import Sources, ref
from app.tally.tsm.graph import compile_rule


def study(text, keys, target, name):
    def link(table, fields):
        return dict(table=table, day=fields[0], keys=fields[1:])

    tables = {tag: dict(source_id="one", snapshot_id="fixed", table=table,
                        columns={k: "DATE" if i == 0 else "TEXT" for i, k in enumerate(cols)})
              for tag, table, cols in (("U", "entries", keys), ("V", "roll", target))}
    query = name + "计数"
    text += query + "。"
    draft = dict(name=name, unit="", fact=link("U", keys), roster=link("V", target),
                 axes={}, variants=[dict(meaning=query, quote=query, left=dict(op="count"))])
    return dict(object="metric", materials=text, tables=tables,
                proposal=learning.validate_proposal(draft, tables, text)["proposal"])


def survey(extra=""):
    return study("U 是实际明细。V 是独立应报清单。业务日 work_day。联合身份 plot、round_no。"
                 "U work_day 对应 V visit_day。U plot 对应 V stake。V cycle 对应 U round_no。" + extra,
                 ["work_day", "plot", "round_no"], ["visit_day", "stake", "cycle"], "巡查地块")


def parcels(extra=""):
    return study("U 是事实表。V 是事前应报清单。业务日 send_day。业务键 bag。" + extra,
                 ["send_day", "bag"], ["send_day", "bag"], "派送袋")


def claim(state, quote, kind, slot, **kwargs):
    text = state["materials"]
    pos = text.index(quote)
    return dict(kind=kind, slot=slot, ref=ref(text, pos, pos + len(quote)), **kwargs)


def verify(state, *claims):
    return learn_obligations.verify(Sources(state), state["proposal"], list(claims))


def test_verified_aliases_and_counterexamples_without_repeating_every_column():
    state = survey()
    claims = [claim(state, "V 是独立应报清单。", "source", "roster", table="V"),
              claim(state, "U plot 对应 V stake", "identity", "identity", field="stake", table="V")]
    assert verify(state, *claims) == verify(state)
    for change in (dict(table="U"), dict(field="cycle"), dict(slot="time")):
        with pytest.raises(agent.Repair):
            verify(state, claims[0], {**claims[1], **change})
    altered = deepcopy(state)
    altered["proposal"]["roster"]["keys"].reverse()
    with pytest.raises(agent.Repair):
        verify(altered)
    altered = survey()
    for side in ("fact", "roster"):
        altered["proposal"][side]["keys"].pop()
    with pytest.raises(agent.Repair):
        verify(altered)


def test_local_authority_and_direction():
    state = parcels("旧版 V 是独立应报清单。")
    verify(state, claim(state, "U 是事实表", "source", "fact"))
    for text, slot in (("V 是独立应报清单", "roster"), ("U 是事实表", "roster"),
                       ("业务键 bag", "fact")):
        with pytest.raises(agent.Repair):
            verify(state, claim(state, text, "source", slot))
    with pytest.raises(agent.Repair):
        verify(parcels("V 是 U 的副本。"))


def trial(state, members, day="2026-04-06"):
    period = Period(start=day, end="2026-04-07")
    definition = compile_rule(SimpleNamespace(id="study", revision=1, state=state), 0, "local")
    raw = {}
    for side, key in (("base", "fact"), ("expected", "roster")):
        spec = state["proposal"][key]
        raw[side] = [dict(query_id=side, index=i, row={spec["day"]: day,
                       **dict(zip(spec["keys"], row, strict=True))}) for i, row in enumerate(members)]
    result, witness = trials._result(definition, raw, period)
    assert result["proof"]["complete"] is True
    return learn_evidence.check_coverage(learn_evidence.coverage_basis(state), period.wire(), result, witness)


@pytest.mark.parametrize("state, members", [
    (survey("每日应报成员为 (Q7, R4)、(Q8, R4)。"), [("Q7", "R4"), ("Q8", "R4")]),
    (parcels("每日应报成员为 K13、K14。"), [("K13",), ("K14",)]),
])
def test_omitted_from_both_sources_even_if_the_proposal_omits_the_obligation(state, members):
    items = verify(state)
    assert any(item.get("check") == "exact" for item in items)
    assert trial(state, members)[0]["proof"]["external"]["complete"]
    failure, witness = trial(state, members[:1])
    assert witness is None
    assert failure["issue"]["proof"]["external"]["errors"][0]["reason"] == "missing"


def binding(state):
    from app.tally.host.learn_review import anchors

    book = Sources(state)
    return learn_evidence.source_binding(book, state["proposal"], lambda s: True, needs=anchors(book))


@pytest.mark.parametrize("contrary", ["U bag 不对应 V bag。", "V bag 不对应 U bag。"])
def test_matching_names_do_not_discharge_current_counterevidence(contrary):
    historical = parcels("旧版 " + contrary)
    assert not binding(historical)[0]
    verify(historical)
    current = parcels(contrary)
    assert binding(current)[0]
    with pytest.raises(agent.Repair):
        verify(current)


def test_alias_direction_cannot_be_repaired_by_unqualified_physical_elimination():
    state = survey()
    state["materials"] = state["materials"].replace("U plot 对应 V stake", "U stake 对应 V plot")
    assert binding(state)[0]
    with pytest.raises(agent.Repair):
        verify(state)


def test_history_and_reconfirmation_are_local_to_the_actual_declaration():
    prior = parcels("旧版：\nV 不是独立应报清单。")
    assert not learn_evidence.source_revocations(prior)
    verify(prior)
    denied = parcels("V 不是独立应报清单。")
    assert learn_evidence.source_revocations(denied)
    with pytest.raises(agent.Repair):
        verify(denied)
    restored = parcels("V 不是独立应报清单。重新确认 V 是独立应报清单。")
    verify(restored, claim(restored, "重新确认 V 是独立应报清单", "source", "roster"))
    with pytest.raises(agent.Repair):
        verify(restored, claim(restored, "V 是事前应报清单", "source", "roster"))


def test_unanswered_question_cannot_prove_independence():
    state = parcels()
    state["materials"] = state["materials"].replace("V 是事前应报清单。", "V 是事前应报清单？")
    with pytest.raises(agent.Repair):
        verify(state, claim(state, "V 是事前应报清单", "source", "roster"))
