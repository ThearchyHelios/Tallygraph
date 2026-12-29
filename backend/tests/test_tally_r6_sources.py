"""Synthetic plot surveys and parcel dispatch. No provider or database reads."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period, digest
from app.tally.host import active_learning, agent, learn_inventory, learn_obligation_core as core
from app.tally.host import learn_registration as registry, learning, trials
from app.tally.tse import qualified
from app.tally.tsm import predicates
from app.tally.tsm.graph import compile_rule
from app.tally.tsm.knowledge import Test as Predicate
from tests.tally_logic_samples import cite, distinguish, tree, unsigned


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
    return dict(kind=kind, slot=slot, quote=quote, start=state["materials"].index(quote), **kwargs)


def offer(state, *claims, pending=()):
    """Draft-only validation and binding. Never infer a table from a label or a source from a quote."""
    data = dict(object=state["object"], zone="UTC", materials=state["materials"], tables=deepcopy(state["tables"]))
    for asset in data["tables"].values():
        asset.update(column_order=list(asset["columns"]))
    raw = deepcopy(state["proposal"])
    if not claims:
        claims = [claim(state, raw["variants"][0]["quote"], "requirement", "goal")]
    for v in raw["variants"]:
        v["population"] = tree(v["population"])
        for role in ("left", "right"):
            if v[role]:
                v[role]["where"] = tree(v[role]["where"])
    raw.update(grounding=dict(version=1, claims=list(claims)), unresolved=list(pending))
    data.update(active_learning.candidate(data, raw))
    for ref in data["grounding"]["claims"]:
        assert cite(data["materials"], [(ref["start"], ref["quote"])]) == [ref["quote"]]
    learn_inventory.pin("study", data)
    registry.propose(data, "study", 1, "local")
    assert data["mandate"]["status"] == "open" and registry.coverage(data) is None
    assert data["proposal"]["unresolved"] == list(pending)
    unsigned(data)
    return data


def positions(data):
    option, = registry.options(data["mandate"])
    items = {row["label"]: row["value"] for row in option["items"]}
    assert items["correspondence"] == [items["fact"], items["roster"]]
    return items


def obligation(text, literal, *, role="rule", demanded=None, active=True, source_at=None,
               quoted=None, at=None, required=None, used=None, changes=None):
    """The fixture supplies the role, effective interval and use independently. Coverage stays open."""
    source = digest(text)
    start = text.index(literal) if source_at is None else source_at
    assert text[start:start + len(literal)] == literal
    label = quoted if quoted is not None else literal
    offset = (start if quoted is None else text.index(label)) if at is None else at
    assert text[offset:offset + len(label)] == label
    coordinate = dict(purpose="measurement", target="study", period="window", grain="row",
                      scope="fixture", atom=digest(required))
    control = dict(coordinate, id="expected", expr=dict(need="basis", role=demanded or role))
    use = dict(coordinate, id="candidate", atom=digest(required if used is None else used))
    use.update(changes or {})
    evidence = dict(id="span", control="expected", need="basis", role=role, origin="source",
                    active=active, source=source, start=start, end=start + len(literal))
    ref = dict(use=use["id"], source=source, start=offset, end=offset + len(label))
    baseline = dict(controls=[control], version=digest(control), coverage="unknown", evidence=[])
    result = core.check(dict(baseline, evidence=[evidence]), [use], [ref])
    assert result["plan"] == core.plan(baseline, [use])
    assert not result["ready"] and {"reason": "coverage_unknown"} in result["gaps"]
    return result


def supported(text, literal, **params):
    result = obligation(text, literal, **params)
    proof, = result["proofs"]
    assert proof["state"] == "proven" and proof["evidence"] == ["span"]
    assert result["gaps"] == [{"reason": "coverage_unknown"}]
    return proof


def blocked(text, literal, reason, **params):
    result = obligation(text, literal, **params)
    proof, = result["proofs"]
    assert proof["state"] == "unknown" and not proof["witness"]
    assert reason in {g["reason"] for g in result["gaps"]}, result["gaps"]


def test_verified_aliases_and_counterexamples_without_repeating_every_column():
    state = survey()
    claims = [claim(state, "V 是独立应报清单。", "source", "roster", table="V"),
              claim(state, "U plot 对应 V stake", "identity", "identity", field="stake", table="V")]
    valid = offer(state, *claims)
    assert positions(valid) == positions(offer(state))
    assert positions(valid)["roster.keys[0]"] == "stake" and positions(valid)["roster.keys[1]"] == "cycle"
    for change in (dict(table="U"), dict(slot="time")):
        with pytest.raises(agent.Repair):
            offer(state, claims[0], dict(claims[1], **change))
    other = offer(state, claims[0], dict(claims[1], field="cycle"))
    distinguish(valid, other, path="grounding.claims")
    supported(state["materials"], claims[1]["quote"], required=["plot", "stake"])
    blocked(state["materials"], claims[1]["quote"], "unbound_control",
            required=["plot", "stake"], used=["plot", "cycle"])
    for reverse in (True, False):
        altered = deepcopy(state)
        if reverse:
            altered["proposal"]["roster"]["keys"].reverse()
        else:
            for side in ("fact", "roster"):
                altered["proposal"][side]["keys"].pop()
        changed = offer(altered)
        distinguish(valid, changed, path="roster")
        blocked(state["materials"], claims[1]["quote"], "unbound_control",
                required=positions(valid)["correspondence"], used=positions(changed)["correspondence"])


def test_local_authority_and_direction():
    state = parcels("旧版 V 是独立应报清单。")
    text = state["materials"]
    fact = claim(state, "U 是事实表", "source", "fact", table="U")
    assert positions(offer(state, fact))["fact"]["table"] == "U"
    supported(text, "U 是事实表", role="fact")
    blocked(text, "V 是独立应报清单", "inactive", role="roster", active=False)
    blocked(text, "U 是事实表", "role_mismatch", role="fact", demanded="roster")
    blocked(text, "业务键 bag", "role_mismatch", role="identity", demanded="fact")
    with pytest.raises(agent.Repair):
        offer(state, dict(fact, slot="roster"))
    conflict = parcels("V 是 U 的副本。")
    blocked(conflict["materials"], "V 是 U 的副本", "role_mismatch", role="copy", demanded="roster")
    assert offer(conflict, pending=["来源不独立"])["proposal"]["unresolved"] == ["来源不独立"]


def trial(state, members, *, following=None, roster=None, roster_following=None):
    """Run the original two-table observation and an optional independent synthetic cross-check."""
    definition = compile_rule(SimpleNamespace(id="study", revision=1, state=state), 0, "local")

    def rows(side, first, second):
        link = state["proposal"]["fact" if side == "base" else "roster"]
        dated = [("2026-04-06", parts) for parts in first]
        dated.extend(("2026-04-07", parts) for parts in (second or []))
        return [dict(query_id=side, index=i, row={link["day"]: day,
                     **dict(zip(link["keys"], parts, strict=True))}) for i, (day, parts) in enumerate(dated)]

    def run(expected, later):
        period = Period(start="2026-04-06", end="2026-04-07" if following is None and later is None else "2026-04-08")
        raw = dict(base=rows("base", members, following), expected=rows("expected", expected, later))
        return trials._result(definition, raw, period)

    result, actual = run(members, following)
    assert result["proof"]["complete"] and "external" not in result["proof"]
    assert set(actual) == {("2026-04-06", *key) for key in members} | {
        ("2026-04-07", *key) for key in (following or [])}
    assert result["value"] == str(len(actual))
    assert registry.coverage(state) is None
    if roster is None:
        return result, actual
    return run(roster, roster_following)


def mismatch(result, *, missing, extra=()):
    failure, witness = result
    assert witness is None and failure["issue"]["code"] == "population_gap"
    examples = failure["issue"]["examples"]
    assert sorted(examples["missing"]) == sorted(map(list, missing))
    counts = failure["issue"]["proof"]["differences"]
    assert counts["missing"] == len(missing) and counts["extra"] == len(extra)
    assert sorted(examples.get("extra", [])) == sorted(map(list, extra))


def excluded_member(seen, forbidden):
    test = Predicate(field="bag", op="ne", values=[forbidden])
    domains = dict(bag=predicates.domain("TEXT"))
    assert len(seen) == 1
    return any(not qualified.matches([[test]], dict(bag=key), domains) for _, key in seen)


@pytest.mark.parametrize("state, members", [
    (survey("每日应报成员为 (Q7, R4)、(Q8, R4)。"), [("Q7", "R4"), ("Q8", "R4")]),
    (parcels("每日应报成员为 K13、K14。"), [("K13",), ("K14",)]),
])
def test_omitted_from_both_sources_even_if_the_proposal_omits_the_obligation(state, members):
    complete = offer(state)
    listed = ([("Q7", "R4"), ("Q8", "R4")] if len(positions(complete)["fact"]["keys"]) == 2
              else [("K13",), ("K14",)])
    assert members == listed
    result, witness = trial(complete, members, roster=listed)
    assert result["proof"]["complete"] and len(witness) == 2
    for parts in listed:
        assert cite(state["materials"], [(state["materials"].index(p), p) for p in parts]) == list(parts)
    # Matching subsets on both original inputs still fail the independent member list.
    observed, _ = trial(complete, members[:1])
    assert observed["proof"]["complete"] and not registry.coverage(complete)
    mismatch(trial(complete, members[:1], roster=listed), missing=[("2026-04-06", *members[1])])


@pytest.mark.parametrize("contrary", ["U bag 不对应 V bag。", "V bag 不对应 U bag。"])
def test_matching_names_do_not_discharge_current_counterevidence(contrary):
    historical = parcels("旧版 " + contrary)
    supported(historical["materials"], "业务键 bag", role="identity")
    blocked(historical["materials"], contrary, "inactive", active=False)
    assert positions(offer(historical))["fact.keys[0]"] == positions(offer(historical))["roster.keys[0]"]
    current = parcels(contrary)
    blocked(current["materials"], contrary, "role_mismatch", role="denial", demanded="correspondence")
    pending = offer(current, pending=[contrary])
    assert pending["proposal"]["unresolved"] == [contrary] and not registry.coverage(pending)


def test_alias_direction_cannot_be_repaired_by_unqualified_physical_elimination():
    state = survey()
    original = "U plot 对应 V stake"
    reversed_alias = "U stake 对应 V plot"
    state["materials"] = state["materials"].replace(original, reversed_alias)
    for tag, name in (("U", "stake"), ("V", "plot")):
        with pytest.raises(agent.Repair):
            offer(state, claim(state, reversed_alias, "identity", "identity", table=tag, field=name))
    blocked(state["materials"], reversed_alias, "unbound_control",
            required=["U", "plot", "V", "stake"], used=["U", "stake", "V", "plot"])


def test_history_and_reconfirmation_are_local_to_the_actual_declaration():
    prior = parcels("旧版：\nV 不是独立应报清单。")
    supported(prior["materials"], "V 是事前应报清单", role="roster")
    blocked(prior["materials"], "V 不是独立应报清单", "inactive", active=False)
    denied = parcels("V 不是独立应报清单。")
    blocked(denied["materials"], "V 不是独立应报清单", "role_mismatch", role="denial", demanded="roster")
    assert offer(denied, pending=["核对独立性"])["proposal"]["unresolved"]
    restored = parcels("V 不是独立应报清单。重新确认 V 是独立应报清单。")
    current, old = "重新确认 V 是独立应报清单", "V 是事前应报清单"
    supported(restored["materials"], current, role="roster")
    blocked(restored["materials"], old, "inactive", role="roster", active=False)
    active_ref = claim(restored, current, "source", "roster", table="V")
    assert positions(offer(restored, active_ref))["roster"]["table"] == "V"


def test_unanswered_question_cannot_prove_independence():
    state = parcels()
    state["materials"] = state["materials"].replace("V 是事前应报清单。", "V 是事前应报清单？")
    blocked(state["materials"], "V 是事前应报清单？", "role_mismatch",
            quoted="V 是事前应报清单", role="question", demanded="roster")
    pending = offer(state, pending=["V 是事前应报清单？"])
    assert not registry.coverage(pending) and pending["proposal"]["unresolved"]


def test_count_list_and_scope_are_all_binding():
    state = parcels("每日应报2个，分别为 K13、K14。")
    members = [("K13",), ("K14",)]
    assert trial(state, members, roster=list(members))[0]["proof"]["complete"]
    mismatch(trial(state, [("K13",), ("K15",)], roster=members),
             missing=[("2026-04-06", "K14")], extra=[("2026-04-06", "K15")])
    inconsistent = parcels("每日应报3个成员：K13、K14。")
    blocked(inconsistent["materials"], "每日应报3个成员：K13、K14", "unbound_control",
            required=dict(count=3, keys=members), used=dict(count=len(members), keys=members))
    assert offer(inconsistent, pending=["数量与清单不符"])["proposal"]["unresolved"]


def test_revoking_a_named_alias_binds_only_that_correspondence_on_replay():
    state = uploaded(survey())
    alias = "U plot 对应 V stake"
    state["materials"] += "撤回 U plot 对应 V stake 的声明。"
    text = state["materials"]
    blocked(text, alias, "inactive", role="identity", active=False)
    supported(text, "V cycle 对应 U round_no", role="identity")
    prior = offer(state, pending=[alias])
    state["materials"] += "重新确认 U plot 对应 V stake。"
    restored = "重新确认 U plot 对应 V stake"
    current = offer(state, claim(state, restored, "identity", "identity", field="stake", table="V"))
    assert positions(prior) == positions(current) and prior["mandate"]["version"] != current["mandate"]["version"]
    supported(state["materials"], restored, role="identity")
    blocked(state["materials"], alias, "inactive", active=False, role="identity")
    supported(state["materials"], "V cycle 对应 U round_no", role="identity")


def test_a_third_relation_column_duty_does_not_attach_to_the_pair():
    state = uploaded(parcels("W 的 bag 必填。"))
    pair = positions(offer(state))["correspondence"]
    assert [r["table"] for r in pair] == ["U", "V"]
    required = dict(table="V", field="bag", op="present")
    blocked(state["materials"], "W 的 bag 必填", "unbound_control", required=required,
            used=dict(required, table="W"))
    state["materials"] += "V 的 bag 必填。"
    supported(state["materials"], "V 的 bag 必填", required=required)
    check = claim(state, "V 的 bag 必填", "requirement", "scope", field="bag", table="V", op="present", values=[])
    current = offer(state, check)
    assert current["grounding"]["claims"][0]["table"] == positions(current)["roster"]["table"] == "V"
    assert positions(current)["correspondence"] == pair


def test_list_must_not_end_at_a_clause_boundary():
    state = parcels("每日应报成员为 K13，K14。")
    members = [("K13",), ("K14",)]
    assert cite(state["materials"], [(state["materials"].index(k), k) for k, in members]) == ["K13", "K14"]
    assert trial(state, members, roster=members)[0]["proof"]["complete"]
    mismatch(trial(state, members[:1], roster=members), missing=[("2026-04-06", "K14")])


def test_notices_are_bound_to_their_own_days_and_actions():
    state = parcels("应报清单已签发：2026-04-06 新增 K13，2026-04-07 新增 K14。")
    text = state["materials"]
    for day, key in (("2026-04-06", "K13"), ("2026-04-07", "K14")):
        supported(text, f"{day} 新增 {key}", required=["contains", day, key])
        blocked(text, f"{day} 新增 {key}", "unbound_control", required=["contains", day, key],
                used=["excludes", day, key])
    first, next_day = [("K13",)], [("K14",)]
    due = dict(roster=first, roster_following=next_day)
    assert trial(state, first, following=next_day, **due)[0]["proof"]["complete"]
    # A dated addition is an inclusion obligation, not a claim that all other members are forbidden.
    _, expanded = trial(state, [*first, ("K15",)], following=next_day)
    assert {("2026-04-06", "K13"), ("2026-04-07", "K14")} < set(expanded)
    mismatch(trial(state, next_day, following=first, **due),
             missing=[("2026-04-06", "K13"), ("2026-04-07", "K14")],
             extra=[("2026-04-06", "K14"), ("2026-04-07", "K13")])
    mismatch(trial(state, first, **due), missing=[("2026-04-07", "K14")])


def test_old_and_current_change_in_one_sentence():
    state = parcels("旧版应报清单已签发：2026-04-06 新增 K14，现行应报清单已签发：2026-04-06 撤下 K14。")
    blocked(state["materials"], "2026-04-06 新增 K14", "inactive", role="contains", active=False)
    supported(state["materials"], "2026-04-06 撤下 K14", role="excludes")
    for member, forbidden in (("K14", True), ("K13", False)):
        result, seen = trial(state, [(member,)])
        assert result["proof"]["complete"] and (("2026-04-06", "K14") in seen) is forbidden
        assert excluded_member(seen, "K14") is forbidden
        assert not registry.coverage(state)


def test_unrelated_obligations_and_withdrawn_duties_do_not_leak():
    state = parcels("W 每日应报3个。每日应报成员为 K15。该条已撤回。现行每日应报成员为 K13。")
    state["tables"]["W"] = dict(source_id="one", snapshot_id="fixed", table="other", columns={"aux": "TEXT"})
    blocked(state["materials"], "W 每日应报3个", "unbound_control", required="V", used="W")
    blocked(state["materials"], "每日应报成员为 K15", "inactive", active=False)
    supported(state["materials"], "现行每日应报成员为 K13", required=["V", "K13"])
    assert trial(state, [("K13",)], roster=[("K13",)])[0]["proof"]["complete"]
    mismatch(trial(state, [("K15",)], roster=[("K13",)]),
             missing=[("2026-04-06", "K13")], extra=[("2026-04-06", "K15")])


def test_ordered_tuple_and_opaque_values():
    state = survey("每日应报成员为 (“Q,7”, “R和4”)。")
    expected = [("Q,7", "R和4")]
    assert trial(state, expected, roster=list(expected))[0]["proof"]["complete"]
    mismatch(trial(state, [("R和4", "Q,7")], roster=expected),
             missing=[("2026-04-06", "Q,7", "R和4")], extra=[("2026-04-06", "R和4", "Q,7")])


def test_signed_notice_date_and_quoted_member_are_different_operands():
    state = parcels("清单已签发：新增 2026-04-06 “2025-03-26”。")
    expected = [("2025-03-26",)]
    assert trial(state, expected, roster=list(expected))[0]["proof"]["complete"]
    mismatch(trial(state, [("2026-04-06",)], roster=expected),
             missing=[("2026-04-06", "2025-03-26")], extra=[("2026-04-06", "2026-04-06")])
    current = parcels("清单已签发：撤销 2026-04-06 K13。")
    supported(current["materials"], "撤销 2026-04-06 K13", role="excludes")
    for member, forbidden in (("K13", True), ("K14", False)):
        _, seen = trial(current, [(member,)])
        assert (("2026-04-06", "K13") in seen) is forbidden
        assert excluded_member(seen, "K13") is forbidden


def test_coverage_evidence_cannot_transfer_across_versions():
    state = parcels("每日应报成员为 K13。")
    original = offer(state)
    result, witness = trial(original, [("K13",)])
    assert result["proof"]["complete"] and set(witness) == {("2026-04-06", "K13")}
    period = dict(start="2026-04-06", end="2026-04-07")
    before = trials._key(original, period, "synthetic")
    state["tables"]["V"]["snapshot_id"] = "new"
    current = offer(state)
    after = trials._key(current, period, "synthetic")
    assert before["rule"] == after["rule"] and before["tables"] != after["tables"]
    assert original["inventory"]["version"] != current["inventory"]["version"]
    assert registry.scope_of(original) != registry.scope_of(current)
    blocked(state["materials"], "每日应报成员为 K13", "unbound_control",
            required=before, used=after)
    assert registry.coverage(original) is registry.coverage(current) is None


def uploaded(state):
    state["tables"]["V"].update(source_id="two", snapshot_id="separate", table="entries")
    state["tables"]["W"] = {**deepcopy(state["tables"]["V"]), "source_id": "three", "snapshot_id": "other"}
    for asset in state["tables"].values():
        asset.update(source=asset["source_id"], domain="synthetic")
    return state


def labeled():
    return uploaded(study(
        "U 是实际明细，业务日：work_day，业务键：plot（样方）、round_no（轮次）。"
        "V 是独立应报清单，业务日：visit_day，业务键：cycle（轮次）、stake（样方）。",
        ["work_day", "plot", "round_no"], ["visit_day", "stake", "cycle"], "巡查地块"))


def test_separate_uploads_shared_table_name_and_isomorphic_third_relation():
    state = uploaded(survey())
    identity = claim(state, "V cycle 对应 U round_no", "identity", "identity", table="V", field="cycle")
    source = claim(state, "V 是独立应报清单。", "source", "roster", table="V")
    current = offer(state, identity, source)
    assert positions(current)["roster"] == state["proposal"]["roster"]
    # Eligibility of a draft for presentation grants no authority over the rule or its evidence.
    assert registry.eligible_offer(current, current["mandate"])
    assert registry.confirmed(current) is None and registry.coverage(current) is None
    assert len({t["table"] for t in current["tables"].values()}) == 1
    assert len({t["source_id"] for t in current["tables"].values()}) == 3
    for link in (None, dict(state["proposal"]["roster"], table="W")):
        missing = deepcopy(state)
        missing["proposal"]["roster"] = link
        with pytest.raises(agent.Repair):
            offer(missing, source)
        assert positions(offer(missing))["roster"] == link
    state["tables"]["V"]["snapshot_id"] = None
    unpinned = offer(state, identity, source)
    assert not registry.eligible_offer(unpinned, unpinned["mandate"])
    assert current["inventory"]["version"] != unpinned["inventory"]["version"]
    blocked(state["materials"], source["quote"], "unbound_control",
            required=registry.scope_of(current), used=registry.scope_of(unpinned))


def test_semantic_labels_bind_columns_not_catalog_order():
    state = labeled()
    key = claim(state, "业务键：cycle（轮次）、stake（样方）", "identity", "identity", field="cycle", table="V")
    times = [claim(state, "业务日：" + day, "identity", "time", field=day, table=tag)
             for day, tag in (("visit_day", "V"), ("work_day", "U"))]
    current = offer(state, key, *times)
    assert positions(current)["roster"]["keys"] == ["stake", "cycle"]
    for ref, side in zip(times, ["roster", "fact"], strict=True):
        assert positions(current)[side]["table"] == ref["table"] and positions(current)[side]["day"] == ref["field"]
        with pytest.raises(agent.Repair):
            offer(state, dict(ref, table="V" if side == "fact" else "U"))
    omitted = deepcopy(state)
    omitted["proposal"]["roster"] = None
    with pytest.raises(agent.Repair):
        offer(omitted, key)
    state["proposal"]["roster"]["keys"].reverse()
    reversed_keys = offer(state, key, *times)
    distinguish(current, reversed_keys, path="roster")
    blocked(state["materials"], key["quote"], "unbound_control",
            required=["stake", "cycle"], used=positions(reversed_keys)["roster"]["keys"])


def test_duplicate_labels_cannot_disambiguate_or_recover_an_omitted_control():
    state = labeled()
    state["materials"] = state["materials"].replace("cycle（轮次）", "cycle（样方）")
    quoted = "cycle（样方）、stake（样方）"
    blocked(state["materials"], quoted, "unbound_control", required=["轮次", "样方"], used=["样方", "样方"])
    current = offer(state, pending=[quoted])
    assert not registry.eligible_offer(current, current["mandate"])
    state["proposal"]["roster"] = None
    omitted = offer(state, pending=[quoted])
    assert positions(omitted)["roster"] is None and omitted["proposal"]["unresolved"] == [quoted]
    with pytest.raises(agent.Repair):
        offer(state, claim(state, quoted, "identity", "identity", table="V", field="stake"))


def test_only_fact_has_a_grain_another_upload_column_spelling_is_not_proof():
    state = uploaded(parcels())
    state["materials"] = state["materials"].replace("业务日 send_day。业务键 bag", "U 业务日 send_day。U 业务键 bag")
    source = "U 业务键 bag"
    blocked(state["materials"], source, "role_mismatch", role="fact.identity", demanded="roster.identity")
    pending = offer(state, pending=["缺另一侧粒度"])
    assert not registry.eligible_offer(pending, pending["mandate"])
    both = "双方按业务日 send_day 和 bag 一一对应。"
    state["materials"] += both
    refs = [claim(state, both, "identity", slot, table=tag, field=field)
            for tag in ("U", "V") for slot, field in (("time", "send_day"), ("identity", "bag"))]
    current = offer(state, *refs)
    assert positions(current)["fact.keys[0]"] == positions(current)["roster.keys[0]"] == "bag"
    assert registry.eligible_offer(current, current["mandate"])
    supported(state["materials"], both, role="correspondence")
    assert trial(current, [("K13",)], roster=[("K13",)])[0]["proof"]["complete"]
