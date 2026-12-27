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


def trial(state, members, *, following=None):
    dated = [("2026-04-06", row) for row in members]
    if following is not None:
        dated.extend(("2026-04-07", row) for row in following)
    period = Period(start="2026-04-06", end="2026-04-07" if following is None else "2026-04-08")
    definition = compile_rule(SimpleNamespace(id="study", revision=1, state=state), 0, "local")
    raw = {}
    for side, key in (("base", "fact"), ("expected", "roster")):
        spec = state["proposal"][key]
        raw[side] = [dict(query_id=side, index=i, row={spec["day"]: day,
                       **dict(zip(spec["keys"], row, strict=True))}) for i, (day, row) in enumerate(dated)]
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


def test_count_list_and_scope_are_all_binding():
    state = parcels("每日应报2个，分别为 K13、K14。")
    verify(state)
    assert trial(state, [("K13",), ("K14",)])[0]["proof"]["external"]["complete"]
    wrong = trial(state, [("K13",), ("K15",)])[0]
    assert wrong["issue"]["proof"]["external"]["errors"][0]["reason"] == "missing"
    with pytest.raises(agent.Repair):
        verify(parcels("每日应报3个成员：K13、K14。"))


def test_revoking_a_named_alias_binds_only_that_correspondence_on_replay():
    state = uploaded(survey())
    state["materials"] += "撤回 U plot 对应 V stake 的声明。"
    assert binding(state)[0]
    assert learn_evidence.source_revocations(state)
    with pytest.raises(agent.Repair):
        verify(state)
    state["materials"] += "重新确认 U plot 对应 V stake。"
    assert not learn_evidence.source_revocations(state)
    assert not binding(state)[0]
    verify(state, claim(state, "重新确认 U plot 对应 V stake", "identity", "identity", field="stake"))
    with pytest.raises(agent.Repair):
        verify(state, claim(state, "U plot 对应 V stake", "identity", "identity", field="stake"))


def test_a_third_relation_column_duty_does_not_attach_to_the_pair():
    from app.tally.host import learn_verification

    state = uploaded(parcels("W 的 bag 必填。"))
    assert not learn_verification.obligations(state)
    state["materials"] += "V 的 bag 必填。"
    [check] = learn_verification.obligations(state)
    assert check["kind"] == "required" and check["sides"] == ["expected"]


def test_list_must_not_end_at_a_clause_boundary():
    state = parcels("每日应报成员为 K13，K14。")
    assert trial(state, [("K13",), ("K14",)])[0]["proof"]["external"]["complete"]
    assert trial(state, [("K13",)])[1] is None


def test_notices_are_bound_to_their_own_days_and_actions():
    state = parcels("应报清单已签发：2026-04-06 新增 K13，2026-04-07 新增 K14。")
    items = verify(state)
    assert [i["check"] for i in items if "check" in i] == ["contains", "contains"]
    assert trial(state, [("K13",)], following=[("K14",)])[0]["proof"]["external"]["complete"]
    assert trial(state, [("K14",)], following=[("K13",)])[1] is None
    assert trial(state, [("K13",)])[1] is None


def test_old_and_current_change_in_one_sentence():
    state = parcels("旧版应报清单已签发：2026-04-06 新增 K14，现行应报清单已签发：2026-04-06 撤下 K14。")
    assert [item["kind"] for item in learn_evidence.coverage_basis(state)] == ["excludes"]
    assert trial(state, [("K14",)])[1] is None
    assert trial(state, [("K13",)])[0]["proof"]["external"]["complete"]


def test_unrelated_obligations_and_withdrawn_duties_do_not_leak():
    state = parcels("W 每日应报3个。每日应报成员为 K15。该条已撤回。现行每日应报成员为 K13。")
    state["tables"]["W"] = dict(source_id="one", snapshot_id="fixed", table="other", columns={"aux": "TEXT"})
    checks = learn_evidence.coverage_basis(state)
    assert len(checks) == 1 and checks[0]["members"] == [["K13"]]
    verify(state)
    assert trial(state, [("K13",)])[0]["proof"]["external"]["complete"]


def test_ordered_tuple_and_opaque_values():
    state = survey("每日应报成员为 (“Q,7”, “R和4”)。")
    assert trial(state, [("Q,7", "R和4")])[0]["proof"]["external"]["complete"]
    assert trial(state, [("R和4", "Q,7")])[1] is None


def test_signed_notice_date_and_quoted_member_are_different_operands():
    state = parcels("清单已签发：新增 2026-04-06 “2025-03-26”。")
    assert trial(state, [("2025-03-26",)])[0]["proof"]["external"]["complete"]
    assert trial(state, [("2026-04-06",)])[1] is None
    current = parcels("清单已签发：撤销 2026-04-06 K13。")
    assert trial(current, [("K13",)])[1] is None
    assert trial(current, [("K14",)])[0]["proof"]["external"]["complete"]


def test_coverage_evidence_cannot_transfer_across_versions():
    state = parcels("每日应报成员为 K13。")
    result, witness = trial(state, [("K13",)])
    state["tables"]["V"]["snapshot_id"] = "new"
    period = result["proof"]["external"]["period"]
    failed, _ = learn_evidence.check_coverage(learn_evidence.coverage_basis(state), period, result, witness)
    assert failed["issue"]["proof"]["external"]["errors"] == [{"reason": "witness"}]


def uploaded(state):
    state["tables"]["V"].update(source_id="two", snapshot_id="separate", table="entries")
    state["tables"]["W"] = {**deepcopy(state["tables"]["V"]), "source_id": "three", "snapshot_id": "other"}
    return state


def labeled():
    return uploaded(study(
        "U 是实际明细，业务日：work_day，业务键：plot（样方）、round_no（轮次）。"
        "V 是独立应报清单，业务日：visit_day，业务键：cycle（轮次）、stake（样方）。",
        ["work_day", "plot", "round_no"], ["visit_day", "stake", "cycle"], "巡查地块"))


def test_separate_uploads_shared_table_name_and_isomorphic_third_relation():
    state = uploaded(survey())
    assert not binding(state)[0]
    verify(state, claim(state, "V cycle 对应 U round_no", "identity", "identity", table="V", field="cycle"))
    omitted = {**state["proposal"], "roster": None}
    from app.tally.host.learn_review import anchors
    book = Sources(state)
    control, references = learn_evidence.documented_control(book, omitted, lambda s: True, needs=anchors(book))
    assert control == state["proposal"]["roster"]
    assert references and all(book.read(p) for p in references)
    state["tables"]["V"]["snapshot_id"] = None
    assert binding(state)[0]
    with pytest.raises(agent.Repair):
        verify(state)


def test_semantic_labels_bind_columns_not_catalog_order():
    from app.tally.host.learn_review import anchors

    state = labeled()
    assert not binding(state)[0]
    verify(state, claim(state, "业务键：cycle（轮次）、stake（样方）", "identity", "identity",
                        field="cycle", table="V"))
    book = Sources(state)
    control, _ = learn_evidence.documented_control(book, {**state["proposal"], "roster": None},
                                                   lambda s: True, needs=anchors(book))
    assert control == state["proposal"]["roster"]
    for text, side in (("业务日：visit_day", "roster"), ("业务日：work_day", "fact")):
        i = book.text.index(text)
        assert learn_evidence.declared_side(book, i, i + len(text)) == side
    state["proposal"]["roster"]["keys"].reverse()
    with pytest.raises(agent.Repair):
        verify(state)


def test_duplicate_labels_cannot_disambiguate_or_recover_an_omitted_control():
    from app.tally.host.learn_review import anchors

    state = labeled()
    state["materials"] = state["materials"].replace("cycle（轮次）", "cycle（样方）")
    book = Sources(state)
    assert binding(state)[0]
    assert not learn_evidence.documented_control(book, {**state["proposal"], "roster": None},
                                                  lambda s: True, needs=anchors(book))
    with pytest.raises(agent.Repair):
        verify(state)


def test_only_fact_has_a_grain_another_upload_column_spelling_is_not_proof():
    state = uploaded(parcels())
    state["materials"] = state["materials"].replace("业务日 send_day。业务键 bag", "U 业务日 send_day。U 业务键 bag")
    assert binding(state)[0]
    with pytest.raises(agent.Repair):
        verify(state)
    state["materials"] += "双方按业务日 send_day 和 bag 一一对应。"
    assert not binding(state)[0]
    verify(state)
