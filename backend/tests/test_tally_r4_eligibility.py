"""Development controls for the shared R4 authority boundary. No live provider."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import digest
from app.tally.host import active_learning as host
from app.tally.host import learn_eligibility as gate
from app.tally.host import learn_evidence as proof
from app.tally.host import learning, learning_turn, trials
from app.tally.host.learn_sources import Sources


def source(name, **columns):
    return dict(table=name, name=name, source_id="local", snapshot_id="node", columns={
        "stamp": "DATE", "rack": "TEXT", "entry": "TEXT", **columns})


def program():
    key = dict(keys=["rack", "entry"], day="stamp")
    option = dict(meaning="核对成员并计数", quote="按每个成员日计数", population=[],
                  left=dict(op="count", where=[], field=None), right=None)
    return dict(fact=dict(table="T1", **key), roster=dict(table="T2", **deepcopy(key)),
                name="样本", unit="项", axes={}, variants=[option], question="", unresolved=[])


def task():
    state = dict(materials="按每个成员日计数。T2 是独立应报清单。", object="example",
                 locations=[[0, 8]], tables={"T1": source("x"), "T2": source("y")},
                 zone="UTC", proposal=program(), question="", source_log=[{"actor": "operator"}],
                 progress=dict(can_submit=True, status="review"), knowledge=dict(issues=[], gaps=[]),
                 resources=dict(scope="visible", method=learning_turn.implementation(), action="read"))
    row = SimpleNamespace(state=state, id="study", revision=2)
    trial = dict(feedback=dict(period=dict(start="2032-03-02", end="2032-03-03"),
                 results=[dict(value="0", proof={"complete": True})]),
                 rule=digest(state["proposal"]), method=trials.active("observation", True)["fingerprint"],
                 vector={"local": dict(snapshot="node", sha="s", source="a", domain="domain")},
                 receipts=[dict(source_id="local", snapshot="node", truncated=False,
                                domain="domain", row_count=2, content="sha")])
    state["trial"] = trial
    trial["binding"] = trials._binding(row, trial)
    gate.certify(state, row)
    return row


@pytest.mark.parametrize("change", [
    "issue", "gap", "question", "quote", "trial", "receipt", "source", "decision", "version",
    "actor", "scope", "method", "action", "incomplete", "truncated", "unknown", "window", "pending",
])
def test_same_gate_after_reload_and_before_manual_recovery(change):
    row = task()
    assert gate.current(row) and learning.view(row)["progress"]["can_submit"]
    state = row.state
    result = state["trial"]["feedback"]["results"][0]
    if change == "issue":
        state["knowledge"]["issues"].append(dict(state="evidence_requested"))
    elif change == "gap":
        state["knowledge"]["gaps"].append("missing")
    elif change == "question":
        state["question"] = "哪项规定有效？"
    elif change == "quote":
        state["locations"][0][0] += 1
    elif change == "trial":
        result["value"] = "5"
    elif change == "receipt":
        state["trial"]["receipts"][0]["domain"] = "other"
    elif change == "source":
        state["tables"]["T1"]["snapshot_id"] = "changed"
    elif change == "decision":
        state["knowledge"]["answers"] = [{"ref": [0, 2], "state": "withdrawn"}]
    elif change == "version":
        row.revision += 1
    elif change == "actor":
        state["source_log"][0]["actor"] = "other"
    elif change in ("scope", "method", "action"):
        state["resources"][change] = "other"
    elif change == "incomplete":
        result["proof"]["complete"] = False
    elif change == "truncated":
        state["trial"]["receipts"][0]["truncated"] = True
    elif change == "unknown":
        result["value"] = None
    elif change == "window":
        state["trial"]["feedback"]["period"] = {}
    else:
        state["proposal"]["unresolved"].append("仍待确认")
    assert not gate.current(row)
    assert not learning.view(row)["progress"]["can_submit"]
    assert state["progress"]["can_submit"]  # display cannot rewrite an old event
    if change != "version":
        assert not gate.trial_permission(state)


def test_uncertified_history_is_readable_and_cannot_be_promoted_by_retrial():
    row = task()
    row.state.pop("review_basis")
    assert not gate.trial_permission(row.state)
    assert not gate.current(row)
    assert learning.view(row)["trial"] == row.state["trial"]


@pytest.mark.parametrize("wrong", ["truncated", "domain", "source_id", "snapshot", "row_count", "content"])
def test_incomplete_receipt_cannot_be_certified_even_with_valid_form(wrong):
    row = task()
    trial = row.state["trial"]
    trial["receipts"][0][wrong] = dict(truncated=True, content="", row_count=None).get(wrong, "other")
    trial["binding"] = trials._binding(row, trial)
    gate.certify(row.state, row)
    assert not gate.current(row) and not row.state["progress"]["can_submit"]


@pytest.mark.parametrize("mistake", ["reverse", "role", "ambiguous", "duplicate", "control", "key_order"])
def test_swapped_sources_wrong_key_order_and_indistinguishable_mirrors(mistake):
    state = task().state
    proposal, tables = state["proposal"], state["tables"]
    def check():
        return proof.source_binding(Sources(state), proposal, lambda part: not part.background)
    assert not check()[0]
    if mistake == "reverse":
        proposal["fact"], proposal["roster"] = proposal["roster"], proposal["fact"]
    elif mistake == "role":
        state["materials"] = "T1 是独立应报清单。T2 为事实。"
    elif mistake == "ambiguous":
        state["materials"] = "核对分类和条数。"
    elif mistake == "duplicate":
        tables["T2"]["table"] = "x"
    elif mistake == "control":
        tables["T3"] = source("z")
        proposal["roster"]["table"] = "T3"
    else:
        proposal["roster"]["keys"].reverse()
    assert check()[0]


@pytest.mark.parametrize("claim,ok", [
    ("本批删除 EQ1、新增 EQ2 是否已反映到记录？", True),
    ("本批删除 EQ2、新增 EQ1 是否已反映到记录？", False),
    ("本批未删除 EQ1，是否已反映？", False),
    ("本批新增 EQ3 的记录是否已反映？", False),
    ("本批删除 EQ12 的记录是否已反映？", False),
    ("本批删除 2030-04-02 EQ1 是否已反映？", False),
    ("本批新增 2030-04-01 EQ2 是否已反映？", True),
    ("第三天新增 EQ2 是否已反映？", False),
])
def test_claim_join_is_keyed_and_directional(claim, ok):
    notice = "签发：删除 2030-04-01 EQ1，新增 EQ2。"
    moves = [dict(key=["2030-04-01", "EQ1"], present=False), dict(key=["2030-04-01", "EQ2"], present=True)]
    assert proof.matches_notice(claim, notice, moves, host._MOVES, host._DAY_INDEX, host._NEGATED_ACTION) is ok


def test_member_delta_feedback_needs_two_grants_and_the_same_subject():
    row = task()
    state = deepcopy(row.state)
    state["resources"].update(destination="local", share_trial=True)
    state["knowledge"].update(material=[len(state["materials"]), digest(state["materials"])], source="origin")
    memory = SimpleNamespace(last=state["proposal"], source="origin", ledger={})
    turn = SimpleNamespace(uid=row.id, revision=row.revision+1, vector="visible", share_trial=True,
                           consent=SimpleNamespace(destination="local"))
    state["trial"]["feedback"]["comparisons"] = [dict(a=0, b=1, status="different", value="same",
        added=2, removed=2, population_changed=4, private="never")]
    state["trial"]["binding"] = trials._binding(SimpleNamespace(id=row.id, revision=row.revision, state=state),
                                                  state["trial"])
    feedback = host.prior_feedback(state, memory, turn)
    assert feedback["counts"] == [{"added": 2, "removed": 2, "population_changed": 4}]
    assert "never" not in str(feedback)
    for container, key in ((turn, "share_trial"), (turn, "vector"), (turn.consent, "destination"),
                           (memory, "source"), (turn, "uid")):
        old = getattr(container, key)
        setattr(container, key, None)
        assert host.prior_feedback(state, memory, turn) is None
        setattr(container, key, old)
    state["resources"]["share_trial"] = False
    assert host.prior_feedback(state, memory, turn) is None


@pytest.mark.asyncio
async def test_inflight_and_unknown_are_distinct_from_a_finished_or_unrelated_action(tmp_path):
    from app.db.models_tally import TallyLearningAction as Action
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.db.base import Base, utcnow

    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "isolated.db"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[Action.__table__])
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        op = Action(id="event", request_key="first", status="active", actor_id="actor", revision=2, slot="new",
                    study_id="study", intent="different", kind="answer", usage={}, expires_at=utcnow())
        s.add(op)
        row = task()
        for stage in ("active", "unknown", "abandoned", "failed", "saved"):
            op.status = stage
            await s.commit()
            row.in_flight = await gate.in_flight(s, row.id)
            assert row.in_flight is (stage in {"active", "unknown"})
            assert not await gate.in_flight(s, "independent")
            assert learning.view(row)["progress"]["can_submit"] is (not row.in_flight)
    await engine.dispose()


def test_old_observations_do_not_validate_a_changed_pair():
    row = task()
    state = row.state
    pair = proof.identity(state["proposal"])
    state["proposal"]["fact"]["keys"].reverse()
    state["proposal"]["roster"]["keys"].reverse()
    assert proof.identity(state["proposal"]) != pair
    assert not gate.current(row) and not gate.trial_permission(state)


def test_no_skipped_review_for_a_new_independent_obligation():
    row = task()
    row.state["knowledge"]["pending_membership"] = {"claim": "coverage", "scope": "other"}
    gate.certify(row.state, row)
    assert not gate.current(row)
    assert not learning.view(row)["progress"]["can_submit"]


@pytest.mark.parametrize("claim,expected", [
    ("本批 N8 已移除？", True), ("本批 N8 已新增？", False),
    ("本批 N9 已移除？", False), ("本批 N9 已新增？", True),
])
def test_identity_before_action_is_not_discarded(claim, expected):
    notice = "已签署：移除 2033-06-17 N8，新增 N9。"
    moves = [dict(key=["2033-06-17", "N8"], present=False), dict(key=["2033-06-17", "N9"], present=True)]
    assert proof.matches_notice(claim, notice, moves, host._MOVES, host._DAY_INDEX, host._NEGATED_ACTION) is expected


def test_control_mirror_cannot_change_the_declared_grain():
    from app.tally.host.learn_review import anchors
    state = task().state
    state["materials"] += "联合身份 rack 和 entry。业务日 stamp。"
    for table in state["tables"].values():
        table["columns"]["secondary"] = "TEXT"
    proposal, book = state["proposal"], Sources(state)
    def relation():
        return proof.source_binding(book, proposal, lambda part: True, needs=anchors(book))

    error, proved = relation()
    assert not error and len(proved["references"]) >= 3
    for keys in (["rack", "secondary"], ["rack", "entry", "secondary"]):
        for role in ("fact", "roster"):
            proposal[role]["keys"] = list(keys)
        assert relation()[0]


@pytest.mark.parametrize("fault", ["absent", "other", "stale", "different_day", "different_key", "none"])
def test_a_repair_requires_the_actual_refuted_prefix_and_authorized_extension(fault):
    from app.tally.host.learn_review import anchors
    state = task().state
    state["materials"] += "业务日 stamp。唯一身份 rack。"
    if fault != "absent":
        state["materials"] += "可考虑 entry 共同标识。"
    proposal, book = state["proposal"], Sources(state)
    prior = proof.identity(proposal)
    for role in prior:
        prior[role]["keys"] = ["rack"]
    if fault == "other":
        prior["fact"]["table"] = "T3"
    if fault == "different_day":
        prior["roster"]["day"] = "old"
    if fault == "different_key":
        prior["fact"]["keys"] = ["entry"]
    entry = dict(pair=prior, kind="counterexample", current=fault != "stale", effect="x", ref="snapshot")
    error, bound = proof.source_binding(book, proposal, lambda p: True, needs=anchors(book), exclusions=[entry])
    if fault != "none":
        assert error and not bound
    else:
        assert not error and bound["supplement"]["failed"] == "x"


@pytest.mark.parametrize("problem", ["order", "label", "missing", "extra", "none"])
def test_independent_columns_must_match_declared_business_roles(problem):
    from app.tally.host.learn_review import anchors
    state = task().state
    state["tables"]["T2"]["columns"] = dict(period="DATE", person="TEXT", stream="TEXT")
    declaration = "period、person、stream 对应服务日、参与者、组别"
    if problem == "order":
        declaration = declaration.replace("person、stream", "stream、person")
    if problem == "label":
        declaration = declaration.replace("参与者", "档案")
    if problem == "missing":
        declaration = declaration.partition(" 对应")[0]
    if problem == "extra":
        declaration += "、科类"
    state["materials"] = "T1 为实收。服务日 stamp 与参与者 rack 和组别 entry 逐日唯一。T2 为独立名册，" + declaration + "。"
    roster = state["proposal"]["roster"]
    roster.update(keys=["person", "stream"], day="period")
    book = Sources(state)
    error, bound = proof.source_binding(book, state["proposal"], lambda part: True, needs=anchors(book))
    if problem != "none":
        assert error and not bound
    else:
        assert not error and bound["pair"]["roster"] == roster


@pytest.mark.parametrize("case", ["active", "unlisted", "retired", "no_direction", "conflicting", "reversed"])
def test_independent_source_spans_and_direction_must_agree(case):
    state = task().state
    tables = state["tables"]
    for t in ("T1", "T3"):
        tables[t] = source("ledger" + t, qty="INTEGER")
    state["materials"] = "T1 记录回收批次。T2 提供日程。"
    candidate = state["proposal"]
    if case != "no_direction":
        candidate["variants"][0]["left"].update(op="sum", field="qty")
        state["materials"] += "第一输入对 qty 求和。"
    if case == "unlisted":
        candidate["fact"]["table"] = "T3"
    if case == "retired":
        state["materials"] += "旧版 T3 记录回收批次。"
    if case == "conflicting":
        state["materials"] += "T3 也记录回收批次。"
    if case == "reversed":
        candidate["roster"], candidate["fact"] = candidate["fact"], candidate["roster"]
    book = Sources(state)
    error, bound = proof.source_binding(book, candidate, lambda p: not p.background)
    if case in ("active", "retired"):
        assert not error
        assert {book.read(ref) for ref in bound["references"]} == {"T1 记录回收批次", "T2 提供日程"}
    else:
        assert error and not bound
