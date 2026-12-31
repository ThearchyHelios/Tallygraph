"""Synthetic sealed records and disposable SQLite snapshots. Only the proposal boundary is stubbed."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.api.deps import Principal
from app.data import table_versions
from app.db.base import SessionLocal, new_id, utcnow
from app.db.models import DataSource, SourceSnapshot
from app.db.models_tally import TallyEvent, TallyPin
from app.tally import editions
from app.tally.contracts import Period, Refusal, digest
from app.tally.host import governance, learn_registration, learning, probing, service, trials
from app.tally.tae import probes
from tests.test_tally_m1_registration import packet_command


@pytest.fixture(scope="module")
async def signed_request():
    """Exercise compatibility analysis on a genuine, active L3 release."""
    async with SessionLocal() as s:
        p = Principal(username=None, via="off")
        choices = []
        for name, data in [("sales", b"d,k,g,n\n2025-02-01,u,x,1\n2025-02-02,u,x,2\n"),
                           ("roster", b"d,k\n2025-02-01,u\n2025-02-02,u\n")]:
            source = DataSource(id=new_id(), name=new_id(), kind="sqlite", origin="upload", readonly=True)
            await table_versions.publish_upload(s, source, data, name + ".csv")
            await s.refresh(source)
            choices.append(learning.Source(source_id=source.id, table=next(iter(source.schema_cache["tables"]))))
        text = "按业务日和区域核对实收合计。"
        proposal = dict(name="实收合计", unit="元", fact=dict(table="T1", keys=["k"], day="d"),
                        roster=dict(table="T2", keys=["k"], day="d"), axes={"g": "区域"}, types={"n": "number"},
                        variants=[dict(meaning=text, quote=text, left=dict(op="sum", field="n"))])
        study = await learning.begin_manual(s, p, learning.ManualStudy(
            sources=choices, zone="UTC", materials=text, proposal=proposal))
        uid = study["id"]
        packet = await learn_registration.build_review_packet(s, p, uid, learn_registration.PacketRequest(
            revision=study["revision"], variant_index=0, period=Period(start="2025-02-01", end="2025-02-03")))
        signed = await learn_registration.register_v2(s, p, packet_command(packet))
        checked = await trials.trial(s, p, uid, trials.Trial(revision=signed["revision"], request_id=new_id()))
        draft = await trials.decide(s, p, uid, trials.Decision(
            revision=checked["revision"], request_id=new_id(), basis=text, index=0, independent=True))
        for step in ("model", "binding"):
            await governance.review(s, p, draft.id, step=step, reason=text, fingerprint=draft.fingerprint)
        rel = await governance.publish(s, p, draft.id)
        return service.Request(release_id=rel.row.id, period=Period(start="2025-02-02", end="2025-02-03"),
                               groups=list(rel.d.program.roles), reference=dict(kind="actual", previous=True),
                               operations=["C05"])


def snapshot(s, path, value):
    sid, snap = new_id(), new_id()
    schema = {"tables": {"z": {"columns": [dict(name=c, type="TEXT") for c in "kdabcx"]}}}
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE z(k TEXT, d TEXT, a TEXT, b TEXT, c TEXT, x TEXT)")
        db.executemany("INSERT INTO z VALUES (?, ?, 'T', ?, 'T', 'T')",
                       [("u", "2025-02-02", value), ("u", "2025-02-03", "T"), ("v", "2025-02-02", "T")])
    db.close()
    s.add(DataSource(id=sid, name=sid, kind="sqlite", origin="upload", schema_cache=schema, current_snapshot_id=snap))
    s.add(SourceSnapshot(id=snap, source_id=sid, db_path=str(path), schema_cache=schema,
                         db_sha256=sha256(path.read_bytes()).hexdigest()))
    return sid


def check(field, expect, value="T"):
    return dict(question=field, quote="T F", table="T1", relation=dict(table="T1", keys=["k"], day="d"),
                condition=dict(field=field, op="eq", values=[value]), expect=expect)


Y, N, U = "yes", "no", "unknown"
A, B, C = check("a", [Y, U, U]), check("b", [Y, N, N]), check("c", [U, Y, N])
LINKS = [["necessary", "lead", "lead"], ["equivalent", "necessary", "necessary"], ["lead"] * 3]


@pytest.fixture
async def case(tmp_path, monkeypatch, signed_request):
    async with SessionLocal() as s:
        p = Principal(username=None, via="off")
        plan = await service.prepare(s, p, signed_request)
        uid = await service.execute(s, p, signed_request, plan_id=plan.plan["plan_id"], key=new_id())
        sources = [snapshot(s, tmp_path / f"{i}.db", v) for i, v in enumerate("TF")]
        await s.commit()
        answers = []

        async def ask(_s, _p, consent, _prompt, _context, validate, **budget):
            assert answers, "Unexpected model request"
            reply = answers.pop(0)
            if isinstance(reply, Refusal):
                raise reply
            return await validate(deepcopy(reply)), dict(provider=consent.provider, model="synthetic",
                destination=consent.destination, steps=[{"step": 1, "action": "submit"}])

        monkeypatch.setattr(probing.agent, "ask", ask)

        async def run(tests=None, previous=None, *, i=0, links=None, continuity=None, next_step=None, **kw):
            if tests is not None:
                answers.append(dict(hypotheses=["H1", "H2", "H3"] if previous else ["h", "i", "j"],
                                    tests=tests, need="more"))
            if next_step:
                answers.append(next_step)
            if links:
                kw.update(links=links, basis="approved", continuity=continuity or [None]*len(links))
            body = probing.ProbeRequest(materials="T F text", lineage=sources[i], previous=previous,
                                        source=dict(source_id=sources[i], table="z"),
                                        consent=dict(provider="fake", destination="test", approved=True),
                                        **{"exhaustive": True, **kw})
            return await probing.run(s, p, uid, body)

        async def verify():
            assert not answers
            return await probing.verify(s, p, uid)

        yield SimpleNamespace(s=s, p=p, uid=uid, sources=sources, answers=answers, run=run, verify=verify)


@pytest.fixture
async def one(case):
    first = await case.run([A, B, C], preview=True)
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "no_history"
    with pytest.raises(Refusal) as changed:
        await case.run(proposal=first["proposal"], links=LINKS, exhaustive=False)
    assert changed.value.code == "proposal_changed"
    case.answers.append({"next": "f1"})
    r1 = await case.run(proposal=first["proposal"], links=LINKS)
    assert (await case.verify())["count"] == 2
    return r1


@pytest.fixture
async def two(case, one):
    r1 = one
    second = await case.run([B], r1["id"], i=1, preview=True)
    case.answers.append({"next": "f2"})
    r2 = await case.run(previous=r1["id"], i=1, proposal=second["proposal"], links=[LINKS[1]],
                        continuity=[r1["history"][0]["test_id"]])
    return r1, r2


async def test_two_rounds_including_conflicting_evidence_and_one_unused(case, two):
    first, last = two
    assert first["history"] == last["history"][:2]
    assert [h["index"] for h in last["history"]] == [1, 0, 0]
    assert [h["finding"] for h in last["history"]] == [Y, Y, N]
    assert [h["contrasts"] for h in first["history"]] == [2, 0]
    assert first["history"][1]["after"][0] == "supported"
    assert [v["status"] for v in last["verdict"]] == ["conflict"] * 3
    trace = first["sources"][0]["trace"]
    assert trace["unexecuted"] == [2] and trace["stop"]["reason"] == "no_eligible"
    assert last["sources"][1]["raw"]["hypotheses"] == ["H1", "H2", "H3"]
    assert last["method_manifest"] == editions.active("probe")
    assert {"host/probing", "host/probe_replay", "tae/probes"} <= last["method_manifest"]["sources"].keys()
    assert last["dependencies"]["probe"] == last["method_manifest"]["fingerprint"]
    source = await case.s.get(DataSource, case.sources[0])
    source.current_snapshot_id = new_id()
    await case.s.commit()
    case.s.expire_all()
    result = await case.verify()
    assert result["id"] == last["id"] and result["count"] == 3 and result["verified"]
    assert {k: v["status"] for k, v in result["levels"].items()} == dict.fromkeys(
        ["observation", "decision", "sequence"], "verified")


async def replace(s, uid, change, *, reseal=True):
    row = await s.get(TallyEvent, uid)
    details = deepcopy(row.details)
    change(details)
    row.details = details
    if reseal:
        # The semantic verifier must reject even an internally re-hashed copy.
        details["seal"] = probing.seal(row)
    await s.commit()
    s.expire_all()


def reorder(data):
    history = data["history"]
    history.reverse()
    for i, h in enumerate(history):
        h["before"] = [v["status"] for v in probes.assess(data["hypotheses"], history[:i])]
        h["after"] = [v["status"] for v in probes.assess(data["hypotheses"], history[:i+1])]
    data["verdict"] = probes.assess(data["hypotheses"], history)
    source = data["sources"][-1]
    source["trace"].update(order=[0, 1], history_hash=digest(history))
    source["vector"] = history[-1]["vector"]


@pytest.mark.parametrize("change,code", [
    (reorder, "sequence_drift"),
    (lambda d: d["history"].pop(), "sequence_drift"),
    (lambda d: d["history"].append(d["history"][-1]), "sequence_drift"),
    (lambda d: d["sources"][0]["trace"]["stop"].update(reason="completed"), "sequence_drift"),
    (lambda d: d["sources"][0]["trace"]["budget"].update(steps=2), "sequence_drift"),
    (lambda d: d["sources"][0]["trace"].update(unexecuted=[]), "sequence_drift"),
    (lambda d: d["history"][0].update(contrasts=0), "probe_drift"),
    (lambda d: d["history"][0].update(live_before=[]), "probe_drift"),
    (lambda d: d["history"][0].update(after=["supported"]*3), "probe_drift"),
    (lambda d: d["history"][0]["selection"]["scores"][0].update(active=3), "probe_drift"),
    (lambda d: d["history"][0].update(finding=N), "probe_drift"),
    (lambda d: d["history"][0]["coordinates"][0].__setitem__(1, 1), "probe_drift"),
    (lambda d: d["history"][0]["receipts"][0].update(row_count=1), "observation_drift"),
    (lambda d: d["history"][0]["vector"][next(iter(d["history"][0]["vector"]))].update(sha="x"), "probe_drift"),
    (lambda d: d["sources"][0]["plan"]["tests"][2].update(question="x"), "approval_drift"),
    (lambda d: d["sources"][0]["audit"].update(model="other"), "approval_drift"),
    (lambda d: d["sources"][0]["call"].update(context={}), "approval_drift"),
    (lambda d: d["sources"][0]["followup"].update(context={}), "probe_drift"),
    (lambda d: d.update(next="changed"), "probe_drift"),
    (lambda d: d["sources"][0]["audit"]["followup"].update(model="changed"), "probe_drift"),
    (lambda d: d["history"][0]["receipts"][0].update(started="2000-01-01T00:00:00+00:00"), "approval_drift"),
    (lambda d: d["dependencies"].update(analysis=new_id()), "scope_drift"),
    (lambda d: d["sources"][0].update(continuity=["@0"]*3), "identity_drift"),
    (lambda d: d["sources"][0].update(exhaustive=False), "source_drift"),
    (lambda d: d["verdict"][0].update(pending=1), "verdict_drift"),
])
async def test_reject_modified_copy_even_if_rehashed(case, one, change, code):
    await replace(case.s, one["id"], change)
    with pytest.raises(Refusal) as rejected:
        await case.verify()
    assert rejected.value.code == code


@pytest.mark.parametrize("index,change,code", [
    (0, lambda d: d["history"][0].update(matched=5), "sequence_drift"),
    (0, lambda d: d["verdict"].clear(), "verdict_drift"),
    (1, lambda d: d["sources"][0].update(lineage="other"), "sequence_drift"),
    (1, lambda d: d.update(previous=None), "sequence_drift"),
    (1, lambda d: d["history"].pop(0), "sequence_drift"),
    (1, lambda d: d["sources"][1].update(continuity=[None]), "identity_drift"),
])
async def test_reject_broken_prefix_or_continuation(case, two, index, change, code):
    await replace(case.s, two[index]["id"], change)
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == code


async def legacy_copy(case):
    def remove_new_fields(d):
        for key in ("seal", "dependencies", "method_manifest", "raw", "call", "proposal_seal", "vector"):
            d.pop(key, None)
        for h in d.get("history", []):
            for key in ("vector", "selection", "before"):
                h.pop(key)
        for source in d.get("sources", []):
            for key in ("raw", "call", "proposal_seal", "approval_seal", "continuity", "trace", "followup"):
                source.pop(key, None)

    ids = list(await case.s.scalars(select(TallyEvent.id).where(TallyEvent.subject_id == case.uid)))
    for uid in ids:
        await replace(case.s, uid, remove_new_fields, reseal=False)


@pytest.mark.parametrize("version", ["legacy", "missing", "changed", "uninstalled"])
async def test_fixed_observations_readable_without_original_scheduler(case, two, monkeypatch, version):
    if version == "legacy":
        await legacy_copy(case)
    elif version == "missing":
        await replace(case.s, two[1]["id"], lambda d: d.pop("method_manifest"), reseal=False)
    elif version == "changed":
        await replace(case.s, two[0]["id"], lambda d: d["method_manifest"].update(edition="old"), reseal=False)
    else:
        installed = editions.active

        def absent(kind, *args):
            if kind == "probe":
                raise Refusal("missing_code", "absent")
            return installed(kind, *args)

        monkeypatch.setattr(editions, "active", absent)

    for name in ("next_probe", "assess", "focus"):
        monkeypatch.setattr(probes, name, lambda *a, **kw: pytest.fail("Cannot reuse a different method"))
    state, _ = await probing.inspect(case.s, case.p, case.uid)
    assert state["read_only"] and state["id"] == two[1]["id"] and state["verdict"] == two[1]["verdict"]
    assert "next" not in state
    result = await case.verify()
    assert result["id"] == two[1]["id"] and result["count"] == 3 and not result["verified"]
    assert result["levels"]["observation"]["status"] == "verified"
    assert all(result["levels"][k]["status"] == "unavailable" for k in ("decision", "sequence"))
    with pytest.raises(Refusal) as denied:
        await case.run(previous=two[1]["id"])
    assert denied.value.code == "historical_probe"
    if version == "legacy":
        await replace(case.s, two[1]["id"], lambda d: d["history"][-1].update(finding=Y), reseal=False)
        with pytest.raises(Refusal) as drift:
            await case.verify()
        assert drift.value.code == "probe_drift"


async def test_unreviewed_direct_plan_shared_projection_and_budget(case):
    first = await case.run([B, check("b", [Y, N, N], "F"), A, C], next_step=Refusal("model_timeout", "timeout"))
    source = first["sources"][0]
    assert source["approval"] is None
    assert source["trace"]["order"] == [0, 1, 3, 2]
    assert source["trace"]["stop"]["reason"] == "step_limit"
    assert first["history"][0]["receipts"] == first["history"][1]["receipts"]
    assert all(v["status"] == "unresolved" for v in first["verdict"])
    assert (await case.verify())["verified"]
    await replace(case.s, source["proposal"], lambda d: d["plan"]["tests"][0].update(question="x"))
    with pytest.raises(Refusal) as mismatch:
        await case.verify()
    assert mismatch.value.code == "approval_drift"


async def test_resealed_empty_round_still_needs_the_original_proposal(case):
    first = await case.run([])
    assert (await probing.latest(case.s, case.p, case.uid)).details["next"] == "more"

    def change(data):
        data["next"] = data["sources"][-1]["plan"]["need"] = "unapproved"

    await replace(case.s, first["id"], change)
    with pytest.raises(Refusal) as drift:
        await probing.inspect(case.s, case.p, case.uid)
    assert drift.value.code == "approval_drift"


async def test_empty_plan_unknown_lead_and_round_cap(case):
    first = await case.run([])
    vector = first["sources"][0]["vector"]
    assert vector[case.sources[0]]["sha"] and first["sources"][0]["trace"]["stop"]["reason"] == "empty_plan"
    assert await case.s.scalar(select(TallyPin).where(TallyPin.snapshot_id == first["sources"][0]["snapshot"]))
    result = await case.verify()
    assert not result["verified"] and result["count"] == 0
    assert result["levels"]["observation"]["status"] == "not_applicable"
    assert result["levels"]["sequence"]["status"] == "verified"
    last = first
    for _ in range(6):
        preview = await case.run([check("x", [U]*3)], last["id"], preview=True)
        last = await case.run(previous=last["id"], proposal=preview["proposal"])
        assert last["sources"][-1]["trace"]["unexecuted"] == [0]
    last = await case.run([B], last["id"], i=1, exhaustive=False, next_step={"next": "f"})
    assert last["history"][0]["finding"] == U
    assert last["sources"][-1]["trace"]["stop"]["round_limit"]
    assert (await case.verify())["verified"]
    with pytest.raises(Refusal) as limit:
        await case.run(previous=last["id"])
    assert limit.value.code == "probe_limit"


async def test_first_choice_reset_and_continuity_within_round(case):
    preview = await case.run([check("b", [N]*3), check("a", [N]*3)], preview=True)
    r1 = await case.run(proposal=preview["proposal"], links=[["necessary"]*3]*2, continuity=[None, "@0"],
                        next_step={"next": "a"})
    assert len({h["test_id"] for h in r1["history"]}) == 1
    assert all(v["status"] == "contradicted" for v in r1["verdict"])
    r2 = await case.run([B, C], r1["id"], next_step={"next": "b"})
    assert r2["history"][-1]["selection"]["reset"] and r2["history"][-1]["index"] == 0
    assert r2["sources"][-1]["trace"]["unexecuted"] == [1]
    assert (await case.verify())["verified"]


async def test_reject_duplicate_observation_and_unavailable_source(case, one):
    duplicate = deepcopy(B)
    duplicate["condition"]["op"] = "in"
    with pytest.raises(probing.agent.Repair):
        await case.run([B, duplicate], one["id"])
    src = await case.s.get(DataSource, case.sources[0])
    src.enabled = False
    await case.s.commit()
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "scope_changed"


async def test_preview_is_bound_to_the_original_snapshot_and_no_reads(case, monkeypatch):
    async def forbidden(*args, **kw):
        pytest.fail("A preview or stale proposal must not read evidence")

    monkeypatch.setattr(probing.learning, "read_trial", forbidden)
    preview = await case.run([B], preview=True)
    src = await case.s.get(DataSource, case.sources[0])
    snap = await case.s.get(SourceSnapshot, src.current_snapshot_id)
    snap.db_sha256 = digest("replacement")
    await case.s.commit()
    with pytest.raises(Refusal) as denied:
        await case.run(proposal=preview["proposal"])
    assert denied.value.code == "proposal_changed"


async def test_confirmed_zero_step_cannot_register_reusable_evidence(case):
    plan = await case.run([check("x", [U]*3)], preview=True)
    zero = await case.run(proposal=plan["proposal"], links=[["association"]*3])
    assert not zero["history"] and not (await case.verify())["verified"]
    other = await case.run([B], zero["id"], preview=True)
    assert not other["propositions"]
    with pytest.raises(Refusal) as denied:
        await case.run(previous=zero["id"], proposal=other["proposal"], links=[LINKS[1]],
                       continuity=list(zero["propositions"]))
    assert denied.value.code == "proposition_scope"
    await replace(case.s, zero["sources"][0]["approval"], lambda d: d.update(links=[["lead"]*3]))
    for action in (case.verify, lambda: case.run(previous=zero["id"], proposal=other["proposal"])):
        with pytest.raises(Refusal) as denied:
            await action()
        assert denied.value.code == "approval_drift"


async def test_expired_pin_blocks_replay_and_continuation(case, one):
    pin = await case.s.scalar(select(TallyPin).where(TallyPin.snapshot_id == one["sources"][0]["snapshot"]))
    pin.expires_at = utcnow() - timedelta(days=1)
    await case.s.commit()
    for action in (case.verify, lambda: probing.inspect(case.s, case.p, case.uid),
                   lambda: probing.latest(case.s, case.p, case.uid), lambda: case.run(previous=one["id"])):
        with pytest.raises(Refusal) as denied:
            await action()
        assert denied.value.code == "evidence_expired"


async def test_historical_anchor_still_requires_permission(case, two, monkeypatch):
    installed = editions.available
    monkeypatch.setattr(editions, "available", lambda body: body["kind"] != "observation" and installed(body))
    state, _ = await probing.inspect(case.s, case.p, case.uid)
    assert state["archive_id"] == two[1]["id"] and state["archive"]["verdict"] == two[1]["verdict"]
    assert "next" not in state["archive"]
    result = await case.verify()
    assert not result["verified"] and result["count"] == 3
    denied = Principal(username=None, via="off", role="user")
    with pytest.raises(Refusal) as error:
        await probing.verify(case.s, denied, case.uid)
    assert error.value.code == "manage_required"


async def test_stale_previous_and_proposal_from_another_actor(case, one):
    with pytest.raises(Refusal) as stale:
        await case.run([])
    assert stale.value.code == "stale_investigation"
    case.answers.clear()
    proposal = await case.s.get(TallyEvent, one["sources"][0]["proposal"])
    proposal.actor_id = "different"
    await case.s.commit()
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "approval_drift"


async def test_empty_continuation_retains_verified_history_without_followup(case, two):
    last = two[-1]
    preview = await case.run([], last["id"], preview=True)
    assert (await case.verify())["id"] == last["id"]
    idle = await case.run(previous=last["id"], proposal=preview["proposal"])
    assert idle["history"] == last["history"] and idle["verdict"] == last["verdict"]
    assert idle["next"] == preview["need"] and "followup" not in idle["sources"][-1]
    result = await case.verify()
    assert result["verified"] and result["id"] == idle["id"] and result["count"] == 3
    await replace(case.s, idle["id"], lambda d: d["sources"][-1]["trace"]["stop"].update(reason="completed"))
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "sequence_drift"


async def test_unreviewed_legacy_observation_without_a_proposal(case):
    row = await case.run([A], next_step={"next": "f"})
    await legacy_copy(case)
    await replace(case.s, row["id"], lambda d: d["sources"][0].update(proposal=None), reseal=False)
    result = await case.verify()
    assert result["count"] == 1 and result["levels"]["observation"]["status"] == "verified"
    assert not result["verified"]


async def modify_reads(case, row, mutate):
    """Alter just the last round, recomputing both stored digests."""
    def modify(data):
        mutate(data["history"])
        data["sources"][-1]["trace"]["history_hash"] = digest(data["history"])

    await replace(case.s, row["id"], modify)


def reuse_id(history, key):
    origin = history[0]["receipts"][0]
    step = history[-1]
    step["receipts"][0][key] = origin[key]
    if key == "query_id":
        # Individually consistent references must not disguise a collision.
        step["coordinates"] = [[origin[key], i] for _, i in step["coordinates"]]


@pytest.mark.parametrize("key", ["query_id", "execution_id"])
@pytest.mark.parametrize("continuation", [False, True])
async def test_distinct_reads_cannot_reuse_an_identity(case, one, continuation, key):
    row = one
    if continuation:
        # Even an identical projection requires a fresh read in a later round.
        row = await case.run([B], previous=one["id"], next_step={"next": "f"})
        assert (await case.verify())["verified"]
    await modify_reads(case, row, lambda h: reuse_id(h, key))
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "observation_drift"
    with pytest.raises(Refusal) as stale:
        await case.run(previous=row["id"], preview=True)
    assert stale.value.code == "observation_drift"


@pytest.mark.parametrize("field", ["execution_id", "query_id", "elapsed_ms", "started", "ended", "content"])
async def test_required_receipt_fields(case, one, field):
    await modify_reads(case, one, lambda h: h[0]["receipts"][0].pop(field))
    with pytest.raises(Refusal):
        await case.verify()


@pytest.mark.parametrize("change", [
    lambda r: r.update(execution_id=""),
    lambda r: r.update(query_id=" "),
    lambda r: r.update(execution_id=r["query_id"]),
    lambda r: r.update(elapsed_ms=-1),
    lambda r: r.update(elapsed_ms=True),
    lambda r: r.update(elapsed_ms=10**12),
    lambda r: r.update(started=r["started"].split("+")[0]),
    lambda r: r.update(started=r["ended"], ended=r["started"]),
])
async def test_malformed_read_receipt(case, one, change):
    await modify_reads(case, one, lambda h: change(h[0]["receipts"][0]))
    with pytest.raises(Refusal):
        await case.verify()


@pytest.mark.parametrize("overlap", [True, False])
async def test_physical_reads_follow_selection_order(case, one, overlap):
    def modify(history):
        first, second = (h["receipts"][0] for h in history)
        if overlap:
            second["started"] = first["started"]
        else:
            for field in ("started", "ended", "elapsed_ms"):
                first[field], second[field] = second[field], first[field]

    await modify_reads(case, one, modify)
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "sequence_drift"


async def test_revisit_projection_after_another_read_requires_exact_cached_receipt(case, monkeypatch):
    reads = []
    reader = probing.learning.read_trial

    async def count_reads(*args):
        data = await reader(*args)
        reads.append(data[1][0]["query_id"])
        return data

    monkeypatch.setattr(probing.learning, "read_trial", count_reads)
    repeat = check("b", [Y, N, N], "F")
    repeat["condition"]["op"] = "ne"
    row = await case.run([B, check("x", [Y, N, N]), repeat], next_step={"next": "f"})
    first, second, last = row["history"]
    assert first["receipts"] == last["receipts"] != second["receipts"]
    assert first["coordinates"] == last["coordinates"] and first["coordinates"]
    assert len(reads) == 2
    assert (await case.verify())["verified"] and len(set(reads)) == 4

    def change(history):
        history[-1]["receipts"] = deepcopy(history[0]["receipts"])
        history[-1]["receipts"][0]["execution_id"] = new_id()

    await modify_reads(case, row, change)
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "observation_drift"


@pytest.mark.parametrize("mutate", [
    lambda h: h[0].update(coordinates=h[1]["coordinates"]),
    lambda h: h[0]["coordinates"][0].__setitem__(1, h[0]["receipts"][0]["row_count"]),
    lambda h: h[0]["probe"].update(quote="T"),
])
async def test_receipt_references_and_quoted_basis_cannot_be_swapped(case, one, mutate):
    await modify_reads(case, one, mutate)
    with pytest.raises(Refusal):
        await case.verify()


async def test_replayed_projection_rejects_unrelated_raw_query_id(case, one, monkeypatch):
    reader = probing.learning.read_trial

    async def unrelated(*args):
        raw, receipts, vector = await reader(*args)
        raw["probe"][0]["query_id"] = new_id()
        return raw, receipts, vector

    monkeypatch.setattr(probing.learning, "read_trial", unrelated)
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "observation_drift"


async def test_legacy_receipts_without_timing_or_execution_id_only_verify_observations(case, two):
    await legacy_copy(case)

    def drop_optional(data):
        for step in data["history"]:
            for key in ("execution_id", "started", "ended", "elapsed_ms"):
                step["receipts"][0].pop(key)

    for row in two:
        await replace(case.s, row["id"], drop_optional, reseal=False)
    result = await case.verify()
    assert result["count"] == 3 and not result["verified"]
    assert result["levels"]["observation"]["status"] == "verified"
    assert result["levels"]["sequence"]["status"] == "unavailable"


async def test_legacy_reused_query_id_cannot_identify_different_projections(case, two):
    await legacy_copy(case)
    await replace(case.s, two[-1]["id"], lambda d: reuse_id(d["history"], "query_id"), reseal=False)
    with pytest.raises(Refusal) as denied:
        await case.verify()
    assert denied.value.code == "observation_drift"


async def test_missing_execution_identity_blocks_new_round(case, monkeypatch):
    reader = probing.learning.read_trial

    async def incomplete(*args):
        raw, receipts, vector = await reader(*args)
        receipts[0].pop("execution_id")
        return raw, receipts, vector

    monkeypatch.setattr(probing.learning, "read_trial", incomplete)
    with pytest.raises(Refusal) as denied:
        await case.run([B])
    assert denied.value.code == "observation_drift"
    assert await probing.latest(case.s, case.p, case.uid) is None
