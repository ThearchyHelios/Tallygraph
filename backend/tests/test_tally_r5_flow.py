"""Host integration controls, empty synthetic databases and a local mock transport only."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import hashlib
import json
import sqlite3

import pytest

from app.api.deps import Principal
from app.db.base import SessionLocal, new_id
from app.db.models import DataSource, Provider, SourceSnapshot
from app.db.models_tally import TallyDraft
from app.providers import factory
from app.tally.contracts import Refusal, digest
from app.tally.host import agent, learn_eligibility, learn_path, learning, trials
from app.tally.host import governance
from app.tally.tsm import graph
from tests.test_tally_r4_guard_models import reply, wire  # noqa: F401

DAY = "2037-03-11"
PERIOD = {"start": DAY, "end": "2037-03-12"}


@pytest.fixture(params=[("滤片", "shade", "backing"), ("排期", "stage", "room")], ids=["optics", "theatre"])
async def example(request, tmp_path, monkeypatch, scratch_source, wire):
    title, x, y = request.param
    monkeypatch.setattr(factory, "_resolve_key", lambda _: "synthetic")
    person = Principal(username=None, via="off")
    async with SessionLocal() as session:
        provider = Provider(name=new_id(), kind="openai_compatible",
                            base_url="http://127.0.0.1:1", default_model="unused")
        session.add(provider)
        await session.commit()
        await session.refresh(provider)
        consent = agent.Consent(provider=provider.id, destination=agent.destination(provider), approved=True)

        async def make(pairs, *, notice="", mapping=False, values=True, wrong=False, extra=None, control=True,
                       assignment=None, spare=False):
            db_file = tmp_path / (new_id() + ".sqlite")
            with closing(sqlite3.connect(db_file)) as db, db:
                db.execute(f"CREATE TABLE details (stamp TEXT, serial TEXT, {x} TEXT, {y} TEXT)")
                db.execute(f"CREATE TABLE schedule (stamp TEXT, serial TEXT{f', {y} TEXT' if assignment else ''})")
                if spare:
                    db.execute(f"CREATE TABLE extras (stamp TEXT, serial TEXT, {x} TEXT, {y} TEXT)")
                rows = [(DAY, f"K{i}", a, b) for i, (a, b) in enumerate(pairs)]
                db.executemany("INSERT INTO details VALUES (?,?,?,?)", rows)
                if assignment:
                    db.executemany("INSERT INTO schedule VALUES (?,?,?)",
                                   [(*r[:2], v) for r, v in zip(rows, assignment, strict=True)])
                else:
                    db.executemany("INSERT INTO schedule VALUES (?,?)", [r[:2] for r in rows])
            sid = await scratch_source(new_id(), db_file, schema=True)
            src = await session.get(DataSource, sid)
            snap = SourceSnapshot(id=new_id(), source_id=sid, schema_cache=src.schema_cache, db_path=str(db_file),
                                  db_sha256=hashlib.sha256(db_file.read_bytes()).hexdigest())
            src.origin, src.current_snapshot_id = "upload", snap.id
            session.add(snap)
            await session.commit()
            sources = [learning.Source(source_id=sid, table=t) for t in ("details", "schedule")]
            if spare:
                sources.append(learning.Source(source_id=sid, table="extras"))
            quote = f"第一输入按记录计数，第一输入只计 {x}=AA。"
            selector = f"{x} 与 {y} 中，实际同时包含 AA 和 BB 的那一列表示对应列。" if mapping else ""
            text = (f"计算{title}记录数。T1 为实际记录，T2 是独立应报清单。"
                    "业务日 stamp。唯一键 serial。两表按业务日和完整标识逐项对应。" + selector + quote + notice)
            link = dict(day="stamp", keys=["serial"])
            plan = dict(name=title+"记录数", unit="", fact=dict(table="T1", **link), roster=dict(table="T2", **link),
                        axes={}, variants=[dict(quote=quote, meaning="符合条件的记录数",
                                               left=dict(op="count", field=None, where=dict(
                                                   field=x, op="eq", values=["AA"])))])
            if assignment:
                plan["axes"] = {y: "组别"}
            body = learning.Begin(materials=text, sources=sources, consent=consent, zone="UTC", share_values=values)
            first = deepcopy(plan)
            if wrong:
                first["variants"][0]["left"]["where"]["field"] = y
            if not control:
                first["roster"] = None
            sequence = (extra if isinstance(extra, list) else [extra] if extra else []) + [first, first if wrong else plan, plan, plan, plan, plan]
            wire.responses.extend(reply(json.dumps(p, ensure_ascii=False)) for p in sequence)
            study = await learning.begin(session, person, body)
            return person, study, wire, body, plan
        yield make
        await session.delete(provider)
        await session.commit()


async def reload_and_check(p, view, valid):
    async with SessionLocal() as session:
        task = await learning.study(session, p, view["id"], view["revision"])
        saved = learning.view(task)
        assert saved["progress"] == view["progress"]
        assert learn_eligibility.current(task) is valid
        assert saved["progress"]["can_submit"] is valid
        body = trials.Decision(revision=task.revision, index=0, independent=True, basis="仅技术验证")
        if valid:
            result, = task.state["trial"]["feedback"]["results"]
            assert result["value"] == "1" and result["proof"]["complete"]
            assert (await trials.decide(session, p, task.id, body, preview=True))["risk"] == "new"
        else:
            with pytest.raises(Refusal):
                await trials.decide(session, p, task.id, body)
        return saved


async def submit_and_reopen(p, state):
    async with SessionLocal() as session:
        decision = trials.Decision(revision=state["revision"], index=0, independent=True, basis="复核本次合成投影")
        row = await trials.decide(session, p, state["id"], decision)
        uid, fingerprint = row.id, row.fingerprint
    async with SessionLocal() as session:
        draft = await session.get(TallyDraft, uid)
        assert draft.id == uid and digest(draft.definition) == draft.fingerprint == fingerprint
        compiled = graph.decode(draft.definition)
        assert compiled.program.study == state["id"] and compiled.program.revision == state["revision"]
        assert compiled.program.evidence["feedback"] == state["trial"]["feedback"]
        await governance._current_learning(session, compiled, pending=True)


@pytest.mark.parametrize("mode", ["support", "substitute", "missing", "other_day", "background"])
async def test_external_evidence_limits_manual_and_automatic_trials(example, mode):
    notice = {"support": f"{DAY} 应报名单为 K0、K1。", "substitute": f"{DAY} 应报名单为 K0、K2。",
              "missing": "本批每日应报 3 个成员。", "other_day": "2037-03-12 应报名单为 K0、K1。",
              "background": f"历史版本：{DAY} 应报名单为 K0、K2。"}[mode]
    p, study, wire, _, plan = await example([("AA", "XT"), ("BB", "YT")], notice=notice)
    valid = mode in ("support", "background")
    saved = await reload_and_check(p, study, valid)
    assert len(wire.requests) == 1
    result, = saved["trial"]["feedback"]["results"]
    if mode == "support":
        assert result["proof"]["external"]["complete"]
    elif mode == "background":
        assert "external" not in result["proof"]
    else:
        assert result["issue"]["code"] == "population_gap"
        assert result["issue"]["proof"]["external"]["errors"]
    async with SessionLocal() as session:
        manual = await trials.trial(session, p, saved["id"], trials.Trial(revision=saved["revision"], period=PERIOD))
        assert manual["progress"]["manual"]["scheduled"][0]["status"] == "reused"
        assert manual["trial"]["feedback"]["results"] == [result]
        await reload_and_check(p, manual, valid)
    if mode == "support":
        altered = deepcopy(saved)
        altered["trial"]["feedback"]["results"][0]["proof"].pop("external")
        assert not learn_eligibility.verified(altered)
        key = trials._key(saved, PERIOD, "edition")
        substituted = dict(saved, materials=saved["materials"].replace("K1", "K2"))
        assert trials._key(substituted, PERIOD, "edition") != key


@pytest.mark.parametrize("mode", ["support", "opposite", "conflict", "missing", "partial", "unrelated", "denied"])
async def test_same_request_different_evidence_drives_next_step(example, mode):
    pairs = [("AA", "AA"), ("BB", "XX")]
    if mode == "opposite":
        pairs = [("AA", "AA"), ("XX", "BB")]
    elif mode == "conflict":
        pairs = [("AA", "AA"), ("BB", "BB")]
    elif mode == "missing":
        pairs = [("AA", "AA"), ("XX", "XX")]
    elif mode == "partial":
        pairs = [("AA", "AA")] + [(f"V{i}", "XX") for i in range(10)] + [("BB", "XX")]
    elif mode == "unrelated":
        pairs[1] = ("BB", "different")
    p, study, wire, body, plan = await example(pairs, mapping=True, values=mode != "denied")
    checks = study["progress"]["checks"]
    if mode == "denied":
        assert study["progress"]["status"] == "permission"
        assert not study["resources"]["used"]["read_dispatches"]
        assert len(wire.requests) == 1
        await reload_and_check(p, study, False)
        return
    assert checks[0]["scheduled"][0]["kind"] == "probe" and not checks[0]["suggested"]
    assert checks[0]["next"] == "repair" and len(wire.requests) >= 2
    findings = [f for c in checks for f in c["checks"] if f["purpose"] == "mapping"]
    assert findings and all(f["refs"] and f["observation"] == digest(study["probes"][0]) for f in findings)
    valid = mode in ("support", "unrelated", "partial")
    await reload_and_check(p, study, valid)
    if valid:
        assert findings[-1]["finding"] == "supported"
        assert checks[-1]["trial"]["binding"] == study["trial"]["binding"]
        assert checks[-1]["next"] == "review"
        assert len(wire.requests) == 2
        assert study["resources"]["used"]["probes"] == 1 + (mode == "partial")
    else:
        assert not study.get("trial")
        assert findings[-1]["finding"] == ("conflict" if mode == "conflict" else "refuted")


@pytest.mark.parametrize("defect", ["hidden", "unknown", "other", "miscount", "duplicated", "unsupported"])
def test_no_negative_from_partial_or_unrelated_distribution(defect):
    summary = dict(common=[[["low"], 3]], matched=3, excluded=4, unknown=0, distinct=1)
    expected = ["low", "high"]
    assert learn_path.distribution_support(summary, expected) == {"low"}
    if defect == "hidden":
        summary["distinct"] = 2
    elif defect == "unknown":
        summary["unknown"] = 1
    elif defect == "other":
        summary["common"][0][0] = ["unrelated"]
    elif defect == "miscount":
        summary["matched"] += 1
    elif defect == "duplicated":
        summary.update(common=[[["low"], 1], [["low"], 2]], distinct=2)
    else:
        summary["common"][0][1] = -1
    assert learn_path.distribution_support(summary, expected) is None


async def test_wrong_mapping_needs_specific_feedback_and_is_reverified(example):
    person, state, wire, _, plan = await example([("AA", "XX"), ("BB", "AA")], mapping=True, wrong=True)
    await reload_and_check(person, state, True)
    steps = state["progress"]["checks"]
    assert [c["next"] for c in steps] == ["repair", "repair", "review"]
    assert len(wire.requests) == 3 and steps[1]["proposal"] == steps[0]["proposal"] != steps[2]["proposal"]
    assert [f["finding"] for c in steps for f in c["checks"] if f["purpose"] == "mapping"] == ["refuted", "supported"]
    assert steps[1]["scheduled"] == [] and len(state["probes"]) == 1
    assert state["resources"]["used"]["reads"] == 2
    assert state["resources"]["used"]["interviews"] == 0


async def test_an_unrelated_model_profile_does_not_waive_the_host_check(example):
    other = {"tool": "profile", "args": {"table": "T2", "columns": ["serial"]}}
    person, state, wire, body, plan = await example([("AA", "XX"), ("BB", "AA")], mapping=True, extra=other)
    saved = await reload_and_check(person, state, True)
    first, second = saved["progress"]["checks"]
    assert first["suggested"][0]["key"] != first["scheduled"][0]["key"]
    assert first["suggested"][0]["index"] == 0 and first["scheduled"][0]["index"] == 1
    assert [p["table"] for p in saved["probes"]] == ["T2", "T1"]
    assert second["checks"][0]["observation"] == digest(saved["probes"][1])


async def test_reused_observation_is_limited_to_the_declared_obligation(example):
    person, study, wire, body, plan = await example([("AA", "XX"), ("BB", "AA")],
                                                    notice=f"{DAY} 应报名单为 K0、K1。")
    await reload_and_check(person, study, True)
    # Do not let a forged presentation flag, a changed pair or an obsolete
    # learning implementation reissue an approval through manual re-trial.
    prior = deepcopy(study)
    assert learn_eligibility.trial_permission(prior)
    prior["resources"]["method"] = "old"
    prior["review_basis"] = learn_eligibility.material_basis(prior)
    assert not learn_eligibility.trial_permission(prior)
    bad = deepcopy(study)
    bad["knowledge"]["relation"]["sources"]["T1"] = "wrong"
    assert not learn_eligibility.verified(bad)
    bad = deepcopy(study)
    bad["knowledge"]["relation"]["supplement"] = {"period": {**PERIOD, "end": "2037-03-15"}}
    assert not learn_eligibility.verified(bad)
    bad = deepcopy(study)
    bad["trial"]["feedback"]["results"][0]["proof"]["external"]["basis"] = "different"
    assert not learn_eligibility.verified(bad)


@pytest.mark.parametrize("kind", ["left_first", "right_first", "incomplete", "unrelated"])
async def test_separate_authorized_profiles_cover_the_same_pinned_columns(example, request, kind):
    _, x, y = request.node.callspec.params["example"]

    def scan(t, col):
        return {"tool": "profile", "args": {"table": t, "columns": [col]}}

    extra = [scan("T1", c) for c in ([y, x] if kind == "right_first" else [x, y])]
    if kind == "unrelated":
        extra.insert(0, scan("T2", "serial"))
    pairs = [("AA", "AA"), ("BB", "XX")]
    if kind == "incomplete":
        pairs = [("AA", "AA")] + [(f"V{i}", "XX") for i in range(10)] + [("BB", "XX")]
    person, state, wire, _, _ = await example(pairs, mapping=True, extra=extra)
    assert state["progress"]["status"] == "review", (state["progress"]["reason"], state["resources"]["used"])
    await reload_and_check(person, state, True)
    assert state["resources"]["used"]["probes"] == len(extra) + (kind == "incomplete")
    assert len(wire.requests) == len(extra) + 1
    assert state['resources']['used']['interviews'] == 0
    checks = state["progress"]["checks"]
    final = next(c for c in checks if c.get("proposal"))
    assert [r["kind"] for r in final["scheduled"]] == (["probe", "trial"] if kind == "incomplete" else ["trial"])
    mapping, = [c for c in final["checks"] if c["purpose"] == "mapping"]
    assert mapping["finding"] == "supported"
    scans = [row for row in state["probes"] if row["tool"] == "profile" and row["table"] == "T1"]
    assert mapping["observations"] == list(map(digest, scans))
    table = state["tables"]["T1"]
    sid = table["source_id"]
    join = learn_path.combine_profiles
    fields = {x, y}
    assert join(scans, fields, "T1", table)
    assert not join(scans[:1], fields, "T1", table)
    assert not join(scans, fields, "T2", table)
    assert not join(scans, fields, "T1", dict(table, snapshot_id=None))
    assert not join(scans, fields, "T1", dict(table, domain="changed"))
    for key in ("snapshot", "domain", "sha", "source"):
        mismatched = deepcopy(scans)
        mismatched[1]["vector"][sid][key] = "other"
        assert not join(mismatched, fields, "T1", table)
    other = deepcopy(scans)
    other[0]["vector"][sid]["schemas"] = {"T2": "other"}
    assert not join(other, fields, "T1", table)
    for key, value in (("truncated", True), ("content", ""), ("row_count", 0)):
        incomplete = deepcopy(scans)
        incomplete[1]["receipts"][0][key] = value
        assert not join(incomplete, fields, "T1", table)
    restricted = deepcopy(scans)
    restricted[1]["args"]["where"] = {}
    assert not join(restricted, fields, "T1", table)
    assert not join([scans[0], dict(scans[1], status="permission")], fields, "T1", table)


@pytest.mark.parametrize("kind", ["same", "swapped", "outside", "empty", "unrelated"])
async def test_group_obligations_are_checked_for_each_key_before_filters(example, request, kind):
    _, _, y = request.node.callspec.params["example"]
    notice = f"两表按 {y} 分组，编码含义相同。" if kind != "unrelated" else f"仅 T1 按 {y} 分组。"
    assignment = {"same": ["a", "b"], "outside": ["a", "c"], "empty": ["a", None]}.get(kind, ["b", "a"])
    person, study, wire, body, _ = await example([("AA", "a"), ("CC", "b")], notice=notice, assignment=assignment)
    ok = kind in ("same", "unrelated")
    assert study.get("trial"), study["progress"]
    first, = study["trial"]["feedback"]["results"]
    assert study["progress"]["can_submit"] == ok
    if ok:
        assert first["value"] == "1"
        assert ("checks" in first["proof"]) == (kind == "same")
    else:
        assert first["issue"]["code"] == "population_gap"
        assert first["issue"]["proof"]["checks"]["errors"]
    await reload_and_check(person, study, ok)
    assert len(wire.requests) == 1
    async with SessionLocal() as session:
        again = await trials.trial(session, person, study["id"],
                                   trials.Trial(revision=study["revision"], period=PERIOD))
        assert again["trial"]["feedback"]["results"] == [first]
        await reload_and_check(person, again, ok)
    if ok:
        await submit_and_reopen(person, again)


@pytest.mark.parametrize("mode", ["good", "outside", "empty", "permitted_empty", "past", "above"])
async def test_domain_is_data_evidence_not_row_qualification(example, request, mode):
    _, x, y = request.node.callspec.params["example"]
    notice = f"T1 的 {y} 字典允许值为 A 和 B。"
    if mode == "past":
        notice = "历史说明：" + notice
    if mode in {"empty", "good", "outside"}:
        notice += f"T1 的 {y} 不得为空。"
    if mode == "above":
        notice = f"T1 的 {y} 必须非空。"
    value = {"good": "B", "outside": "C", "past": "C"}.get(mode)
    person, study, wire, body, _ = await example([("AA", "A"), ("CC", value)], notice=notice)
    ok = mode in {"good", "permitted_empty", "past"}
    assert study.get("trial"), study["progress"]
    first, = study["trial"]["feedback"]["results"]
    assert study["progress"]["can_submit"] == ok, study["progress"]
    if ok:
        assert first["value"] == "1"
        assert ("checks" in first["proof"]) == (mode != "past")
    else:
        assert first["issue"]["code"] == "population_gap"
        expected = "outside_domain" if mode == "outside" else "missing"
        assert first["issue"]["proof"]["checks"]["errors"][0]["reason"] == expected
    await reload_and_check(person, study, ok)
    if ok:
        await submit_and_reopen(person, study)


async def test_revocation_does_not_reuse_a_successful_trial(example):
    person, first, wire, body, plan = await example([("AA", "a")])
    await reload_and_check(person, first, True)
    async with SessionLocal() as session:
        event = learning.Continue(revision=first["revision"], answer_kind="correction",
                                  response="撤回 T2 是独立应报清单的说明。T2 不再独立。",
                                  consent=body.consent, share_values=body.share_values)
        second = await learning.respond(session, person, first["id"], event)
        await reload_and_check(person, second, False)
        assert not second.get("trial")
        with pytest.raises(Refusal) as e:
            await trials.trial(session, person, first["id"],
                               trials.Trial(revision=second["revision"], period=PERIOD))
        assert e.value.code in {"source_revoked", "no_proposal"}
        await reload_and_check(person, second, False)


@pytest.mark.parametrize("mode", ["present", "missing", "unresolved", "multiple", "named", "other"])
async def test_column_is_checked_on_the_required_side(example, request, mode):
    _, _, y = request.node.callspec.params["example"]
    notice = {
        "present": f"独立核查 T2 的 {y} 列必须同时包含 R1 和 R2。",
        "missing": f"独立核查 T1 的 {y} 列必须同时包含 R1 和 R2。",
        "unresolved": f"T1 的 {y} 的码域须单独核查。",
        "multiple": f"{y} 的字典允许值为 R1 和 R2。",
        "named": f"T2 的 {y} 的字典允许值为 R1 和 R2。",
        "other": f"T1 的 {y} 的字典允许值为 R1 和 R2。",
    }[mode]
    p, view, *_ = await example([("AA", "R1"), ("CC", "R3")], notice=f"仅 T1 按 {y} 分组。" + notice,
                               assignment=["R1", "R2"])
    ok = mode in {"present", "named"}
    assert view.get("trial"), view["progress"]
    result, = view["trial"]["feedback"]["results"]
    if ok:
        assert result["proof"]["checks"]["complete"]
        await submit_and_reopen(p, view)
    else:
        reason = {"other": "outside_domain", "missing": "unobserved"}.get(mode, "unresolved")
        assert result["issue"]["proof"]["checks"]["errors"][0]["reason"] == reason
    await reload_and_check(p, view, ok)


@pytest.mark.parametrize("context", ["prior_subject", "subject_switch", "separate", "same", "rebound"])
async def test_joint_axis_follows_subject_within_one_statement(example, request, context):
    _, _, y = request.node.callspec.params["example"]
    intro = "两表采用业务日 stamp 和标识 serial，"
    words = {"prior_subject": f"按 {y} 分组，编码共用。",
             "subject_switch": f"T1 按 {y} 分组。",
             "same": f"按 {y} 分组。",
             "rebound": f"分别存储，T1 保存 {y}，按 {y} 分组。",
             "separate": f"分别存储。T1 按 {y} 分组。"}
    person, state, wire, _, _ = await example([("AA", "a"), ("CC", "b")], notice=intro+words[context],
                                              assignment=["a", "b"] if context == "same" else ["b", "a"])
    assert state.get("trial"), (state["progress"]["reason"], state["knowledge"]["gaps"])
    result, = state["trial"]["feedback"]["results"]
    valid = context != "prior_subject"
    if not valid:
        checks = result["issue"]["proof"]["checks"]
        assert checks["errors"][0]["reason"] == "assignment"
    elif context == "same":
        assert result["proof"]["checks"]["complete"]
    else:
        assert "checks" not in result["proof"]
    await reload_and_check(person, state, valid)
    if valid:
        await submit_and_reopen(person, state)


@pytest.mark.parametrize("role", ["both", "policy", "attribute", "opposite"])
async def test_only_affected_dependencies_expire_on_a_multi_source_event(example, request, role):
    _, _, y = request.node.callspec.params["example"]
    merges = {
        "both": "T2 为 T1 的副本，T2 不具备独立性。此前的独立性声明作废。",
        "policy": "T2 从 T1 复制，不再是独立清单。",
        "attribute": f"撤销关于 T2 的 {y} 列的说明。",
        "opposite": "T2 没有复制 T1，T2 仍为独立应报清单。",
    }
    person, first, wire, body, plan = await example([("AA", "a")])
    await reload_and_check(person, first, True)
    async with SessionLocal() as session:
        event = learning.Continue(revision=first["revision"], answer_kind="correction",
                                  response=merges[role], consent=body.consent, share_values=body.share_values)
        second = await learning.respond(session, person, first["id"], event)
        valid = role in {"attribute", "opposite"}
        assert second["progress"]["can_submit"] == valid, (
            second["progress"]["reason"], second["knowledge"].get("gaps"), second["knowledge"]["answers"][-1])
        await reload_and_check(person, second, valid)
        if valid:
            await submit_and_reopen(person, second)
        else:
            assert not second.get("trial")
            with pytest.raises(Refusal) as e:
                await trials.trial(session, person, first["id"],
                                   trials.Trial(revision=second["revision"], period=PERIOD))
            assert e.value.code in {"source_revoked", "no_proposal"}


@pytest.mark.parametrize("relation", ["explicit", "other", "pair", "separate", "verified"])
async def test_widening_catalog_does_not_release_proven_participant_pair(example, request, relation):
    """Catalog may contain an unrelated third dataset of exactly the same shape."""
    _, _, axis = request.node.callspec.params["example"]
    subject = {"explicit": "T1 和 T2", "other": "T1", "separate": "T1"}.get(relation, "两表")
    notice = f"{subject}按 {axis} 分组。"
    if relation != "other":
        notice = "两表依据业务日 stamp 及标识 serial 对应，" + notice
    matched = relation == "verified"
    person, state, _, _, _ = await example([("AA", "a"), ("CC", "b")], notice=notice,
                                            assignment=["a", "b"] if matched else ["b", "a"], spare=True)
    assert state.get("trial"), state["progress"]["reason"]
    result, = state["trial"]["feedback"]["results"]
    ok = matched or relation in {"other", "separate"}
    if matched:
        assert result["proof"]["checks"]["complete"]
    elif not ok:
        assert result["issue"]["proof"]["checks"]["errors"][0]["reason"] == "assignment"
    else:
        assert "checks" not in result["proof"]
    await reload_and_check(person, state, ok)
    if ok:
        await submit_and_reopen(person, state)


@pytest.mark.parametrize("kind", ["inline", "bound", "conform", "separate", "inactive", "one", "quoted", "extra"])
async def test_axis_role_uses_the_bound_column_and_joint_subject(example, request, kind):
    _, _, axis = request.node.callspec.params["example"]
    common = f"该对象的归属由 {axis} 表示。"
    notice = {
        "inline": f"T1 和 T2 中每个对象都须落在相同的 {axis} 下。",
        "separate": f"两表依据业务日和标识对应。T1 每个对象归入 {axis}。",
        "inactive": f"旧规则中两表按 {axis} 归集。仅 T1 按 {axis} 分组。",
        "one": f"两表依日及标识对应，仅 T1 采用 {axis}。",
        "quoted": f"两表标识中不能出现“{axis}”。仅 T1 采用 {axis}。",
    }.get(kind, "两表按同日同一标识对应，" + common)
    matched = kind == "conform"
    check = kind in {"inline", "bound", "conform", "extra"}
    person, state, _, _, _ = await example([("AA", "a"), ("CC", "b")], notice=notice,
                                            assignment=["a", "b"] if matched else ["a", "c"], spare=kind == "extra")
    assert state.get("trial"), (state["progress"], state["knowledge"]["gaps"])
    first, = state["trial"]["feedback"]["results"]
    ok = not check or matched
    if not ok:
        assert first["issue"]["code"] == "population_gap"
        record = first["issue"]["proof"]["checks"]
        assert not record["complete"] and record["errors"][0]["reason"] == "assignment"
    elif check:
        assert first["proof"]["checks"]["complete"] and first["proof"]["checks"]["checked"]
    else:
        assert "checks" not in first["proof"]
    await reload_and_check(person, state, ok)
    async with SessionLocal() as session:
        repeated = await trials.trial(session, person, state["id"],
                                      trials.Trial(revision=state["revision"], period=PERIOD))
        assert repeated["trial"]["feedback"]["results"] == [first]
        await reload_and_check(person, repeated, ok)
    if ok:
        await submit_and_reopen(person, repeated)
