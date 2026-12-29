"""Directional counterevidence at the learning service, with disposable uploads only."""
from contextlib import closing
import hashlib
import json
import sqlite3

import pytest

from app.api.deps import Principal
from app.db.base import SessionLocal, new_id
from app.db.models import DataSource, Provider, SourceSnapshot
from app.providers import factory
from app.tally.contracts import Refusal, digest
from app.tally.host import (agent, learn_dispositions, learn_eligibility,
                            learn_registration, learn_signing, learning, trials)
from tests.test_tally_r4_guard_models import reply, wire  # noqa: F401

DAY = "2037-03-11"
PERIOD = {"start": DAY, "end": "2037-03-12"}
FACT = "T1 是实际记录"
ROSTER = "T2 是独立应报清单"


async def upload(session, scratch_source, path, relations):
    with closing(sqlite3.connect(path)) as db, db:
        for table, schema, rows in relations:
            db.execute(f"CREATE TABLE {table} ({schema})")
            slots = ",".join("?" for _ in rows[0])
            db.executemany(f"INSERT INTO {table} VALUES ({slots})", rows)
    sid = await scratch_source(new_id(), path, schema=True)
    source = await session.get(DataSource, sid)
    snapshot = SourceSnapshot(id=new_id(), source_id=sid, schema_cache=source.schema_cache, db_path=str(path),
                              db_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    source.origin, source.current_snapshot_id = "upload", snapshot.id
    session.add(snapshot)
    await session.commit()
    return [learning.Source(source_id=sid, table=t) for t, _, _ in relations]


@pytest.fixture(params=["locker", "bench"])
async def study(request, scratch_source, tmp_path, monkeypatch, wire):
    monkeypatch.setattr(factory, "_resolve_key", lambda _: "synthetic")
    person = Principal(username=None, via="off")
    async with SessionLocal() as session:
        provider = Provider(name=new_id(), kind="openai_compatible", base_url="http://127.0.0.1:1",
                            default_model="unused")
        session.add(provider)
        await session.commit()
        await session.refresh(provider)
        consent = agent.Consent(provider=provider.id, destination=agent.destination(provider), approved=True)
        if request.param == "locker":
            x, y, common = "scan_no", "order_no", []
            title, quote, term = "归还柜", "第一输入按记录计数。", dict(op="count")
            schema = "stamp TEXT, scan_no TEXT, order_no TEXT"
            uploads = [[("returns_log", schema, [(DAY, "A7", "L1"), (DAY, "B9", "L2")]),
                        ("dispatch", schema, [(DAY, "Z2", "B9"), (DAY, "Z1", "A7")])]]
            roster, members, amounts = "A7、B9", [(DAY, "A7"), (DAY, "B9")], ["1", "1"]
        else:
            x, y, common = "probe", "fixture", ["panel"]
            title, quote, term = "工位校验", "第一输入合计 amount。", dict(op="sum", field="amount")
            schema = "stamp TEXT, panel TEXT, probe TEXT, fixture TEXT"
            uploads = [[("tests_done", schema + ", amount INTEGER",
                         [(DAY, "P3", "U5", "L1", 4), (DAY, "P3", "U6", "L2", 7)])],
                       [("work_plan", schema, [(DAY, "P3", "Z2", "U6"), (DAY, "P3", "Z1", "U5")])]]
            roster = "(P3, U5)、(P3, U6)"
            members, amounts = [(DAY, "P3", "U5"), (DAY, "P3", "U6")], ["4", "7"]
        sources = []
        for i, tables in enumerate(uploads):
            sources.extend(await upload(session, scratch_source, tmp_path / f"{i}.sqlite", tables))

        async def begin(case, *, grounded=False, counter_notice=False):
            mapping = f"T1 {x} 对应 T2 {y}。"
            opposite = f"T2 {x} 不对应 T1 {y}。"
            direct = f"T1 {x} 不对应 T2 {y}。"
            if case == "reversed_link":
                mapping = f"T2 {y} 对应 T1 {x}。"
            elif case == "no_link":
                mapping = ""
            counter = {
                "unrelated": opposite, "reversed_link": opposite, "no_link": opposite,
                "reversed_counter": f"T1 {y} 不对应 T2 {x}。", "same_name": opposite, "swapped": opposite,
                "conflict": direct, "reversed_conflict": f"T2 {y} 不对应 T1 {x}。",
                "ambiguous": f"{x} 不对应 {y}。", "past": "旧版 " + direct,
                "copy": "T2 是 T1 的副本。",
            }.get(case, "")
            fact, control = [*common, x], [*common, y]
            grain = f"T1 联合身份 {'、'.join(fact)}。T2 联合身份 {'、'.join(control)}。"
            text = (f"计算{title}。{FACT}。{ROSTER}。双方采用业务日 stamp。"
                    f"{grain}{mapping}{counter}每日应报成员为 {roster}。{quote}")
            if case == "separate":
                text = text.replace("双方采用业务日 stamp", "T1 业务日 stamp。T2 业务日 stamp")
            elif case == "missing_day":
                text = text.replace("双方采用业务日 stamp", "T1 业务日 stamp")
            elif case == "no_origin":
                text = text.replace("独立", "")
            elif case == "substitution":
                text = text.replace("B9", "C8").replace("U6", "U8")
            if case == "same_name":
                control[-1] = x
            elif case == "swapped":
                fact[-1], control[-1] = y, x
            plan = dict(name=title, unit="", axes={}, fact=dict(table="T1", day="stamp", keys=fact),
                        roster=dict(table="T2", day="stamp", keys=control),
                        variants=[dict(quote=quote, meaning=title, left=term)])
            control_text = "T2 是应报清单" if case == "no_origin" else ROSTER
            shared = "双方采用业务日 stamp"
            day_a = "T1 业务日 stamp" if case in {"separate", "missing_day"} else shared
            day_b = "T2 业务日 stamp" if case == "separate" else day_a

            def calendar_claim(alias, literal):
                return dict(kind="identity", slot="time", table=alias, field="stamp",
                            start=text.index(literal), quote=literal)

            if grounded:
                plan["grounding"] = dict(version=1, claims=[
                    dict(kind="source", slot="fact", table="T1", quote=FACT),
                    dict(kind="source", slot="roster", table="T2", quote=FACT if case == "wrong_ref" else control_text),
                    calendar_claim("T1", day_a), calendar_claim("T2", day_b),
                    dict(kind="measure", slot="left", quote=quote),
                ])
            body = learning.Begin(sources=sources, consent=consent, zone="UTC", materials=text, request_id=new_id())
            # Independent transport fixture: from the two physical projections,
            # never from the candidate's potentially swapped columns.
            alternative = dict(name=title, unit="", axes={}, fact=dict(table="T1", day="stamp", keys=[*common, x]),
                               roster=dict(table="T2", day="stamp", keys=[*common, y]),
                               variants=[dict(quote=quote, meaning=title, left=term)])
            if grounded:
                alternative["grounding"] = dict(version=1, claims=[
                    dict(kind="source", slot="fact", table="T1", quote=FACT),
                    dict(kind="source", slot="roster", table="T2", quote=control_text),
                    calendar_claim("T1", day_a),
                    dict(kind="measure", slot="left", quote=quote)])
                # Independently scripted alternatives, not an interpretation of the prose by Host.
                if case != "missing_day":
                    alternative["grounding"]["claims"].append(calendar_claim("T2", day_b))
                if case in {"copy", "no_origin"} or counter_notice:
                    alternative["issues"] = [dict(kind="material", slot="roster", quote=counter or control_text)]
            wire.responses.extend(reply(json.dumps(p, ensure_ascii=False)) for p in (plan, alternative))
            saved = await learning.begin(session, person, body)
            assert not saved["progress"]["can_submit"] and not wire.responses
            return saved, plan

        yield begin, person, consent, wire, members, amounts
        await session.delete(provider)
        await session.commit()


async def check_unsigned(person, saved):
    async with SessionLocal() as session:
        task = await learning.study(session, person, saved["id"], saved["revision"])
        assert learning.view(task)["progress"] == saved["progress"]
        assert not learn_eligibility.current(task) and not task.live_signature
        assert not saved["progress"]["can_submit"]
        assert not saved["progress"]["verification"]["submit"]
        state = learn_signing.projection(task)["current"]
        assert learn_registration.confirmed(state) is None
        assert not learn_registration.coverage(state)
        option, = learn_registration.options(state["mandate"])
        assert [option["execution"][role] for role in ("fact", "roster")] == [
            saved["proposal"][role] for role in ("fact", "roster")]
        await learn_signing._independent_receipt(session, task, state)
        with pytest.raises(Refusal) as refused:
            await trials.decide(session, person, task.id, trials.Decision(
                revision=task.revision, index=0, independent=False, basis="复核未签草案"), preview=True)
        assert refused.value.code == "pending_knowledge"
        return learn_dispositions.checklist(state, option)


def check_result(saved, members, amounts, *, substitution=False):
    trial = saved["trial"]
    result, = trial["feedback"]["results"]
    assert trial["feedback"]["period"] == PERIOD
    proof = result["proof"]
    assert proof["complete"] and "external" not in proof
    assert result["value"] == str(sum(map(int, amounts)))
    assert proof["observed"] == proof["expected"] == len(members)
    assert proof["keys"] == digest(members)
    records = [(key, dict(scope=True, population=True, left=True, values={"left": amount}))
               for key, amount in zip(members, amounts, strict=True)]
    assert proof["membership"] == digest(records)
    # The untrusted report can differ without changing either original. This
    # is the pure set comparator; no attestation or registration is created.
    # The fixture writes a natural-language list. This test supplies an independent
    # literal annotation and pins it to the source before using the annotated keys.
    # Do not select the comparator output just from the case flag.
    if len(members[0]) == 2:
        annotations = {"A7、B9": [(DAY, "A7"), (DAY, "B9")],
                       "A7、C8": [(DAY, "A7"), (DAY, "C8")]}
    else:
        annotations = {"(P3, U5)、(P3, U6)": [(DAY, "P3", "U5"), (DAY, "P3", "U6")],
                       "(P3, U5)、(P3, U8)": [(DAY, "P3", "U5"), (DAY, "P3", "U8")]}
    literal, = [text for text in annotations if "每日应报成员为 " + text + "。" in saved["materials"]]
    start = saved["materials"].index(literal)
    assert saved["materials"].count(literal) == 1 and saved["materials"][start:start + len(literal)] == literal
    reference = annotations[literal]
    assert (reference != list(members)) is substitution
    external = dict(id="comparison-only", period=PERIOD, members=digest(reference))
    compared, _ = learn_registration.compare_external(external, PERIOD, result, dict(records))
    assert compared["proof"]["external"]["complete"] is (not substitution)
    assert "external" not in result["proof"]


@pytest.mark.parametrize("case,grounded", [
    *((case, False) for case in ("base", "unrelated", "reversed_counter", "reversed_link", "past", "conflict",
                                 "reversed_conflict", "ambiguous", "same_name", "swapped", "no_link")),
    *((case, True) for case in ("base", "unrelated", "reversed_counter", "conflict", "wrong_ref")),
])
async def test_counterevidence_is_specific_to_the_endpoints(study, case, grounded):
    begin, person, _, wire, members, amounts = study
    saved, plan = await begin(case, grounded=grounded)
    checks = await check_unsigned(person, saved)
    counts = saved["resources"]["used"]
    assert counts["read_dispatches"] == 1 and len(wire.requests) == 2
    assert checks["independent"] == "compared" and checks["paragraphs"][0]["text"] == saved["materials"]
    for role in ("fact", "roster"):
        assert all(saved["proposal"][role][key] == value for key, value in plan[role].items())
    if case in {"same_name", "swapped"}:
        result, = saved["trial"]["feedback"]["results"]
        assert result["issue"]["code"] == "population_gap" and "census" in checks["missing"]
        assert any(d["path"].startswith("roster") for d in checks["differences"])
    else:
        check_result(saved, members, amounts)
        # Independent expectations for the synthetic declaration itself. Reversing
        # a counterexample cannot restore a missing affirmative declaration.
        x, y = plan["fact"]["keys"][-1], plan["roster"]["keys"][-1]
        forward = f"T1 {x} 对应 T2 {y}。"
        reverse = f"T2 {y} 对应 T1 {x}。"
        assert saved["materials"].count(forward) == int(case not in {"no_link", "reversed_link"})
        assert saved["materials"].count(reverse) == int(case == "reversed_link")
        if case in {"unrelated", "reversed_link", "no_link"}:
            assert f"T2 {x} 不对应 T1 {y}。" in saved["materials"]
        if case == "reversed_counter":
            assert f"T1 {y} 不对应 T2 {x}。" in saved["materials"]
    if grounded:
        assert bool(checks["differences"]) is (case == "wrong_ref")
        if case == "wrong_ref":
            delta, = checks["differences"]
            assert (delta["path"], delta["kind"]) == ("grounding.claims", "different")
            for key, quoted in (("first", FACT), ("second", ROSTER)):
                ref, = [r for r in delta[key] if r["slot"] == "roster"]
                a, b = ref["position"]
                assert ref["table"] == "T2" and saved["materials"][a:b] == quoted
        if case == "conflict":
            # Both transports can miss a contradiction. A literal match never resolves it.
            changed, _ = await begin(case, grounded=True, counter_notice=True)
            assert changed["materials"] == saved["materials"]
            other = await check_unsigned(person, changed)
            delta, = other["differences"]
            assert delta["path"] == "notices" and delta["kind"] == "unresolved"
            notice, = delta["second"]
            assert not delta["first"] and notice["slot"] == "roster"
            assert notice["quote"] == f'T1 {plan["fact"]["keys"][-1]} 不对应 T2 {plan["roster"]["keys"][-1]}。'
    else:
        missing, = [d for d in checks["differences"] if d["path"] == "grounding.claims"]
        assert missing["kind"] == "unavailable" and missing["first"] is missing["second"] is None
        # Separate absent grounding from evidence that the second pass actually
        # disputes. Keep both independent requests and the original text fixed.
        explicit, _ = await begin(case, grounded=True)
        assert explicit["materials"] == saved["materials"]
        grounded_checks = await check_unsigned(person, explicit)
        assert not any(d["path"] == "grounding.claims" for d in grounded_checks["differences"])
        if case in {"same_name", "swapped"}:
            assert any(d["path"].startswith("roster") for d in grounded_checks["differences"])
            assert explicit["trial"]["feedback"]["results"][0]["issue"]["code"] == "population_gap"
            return
        check_result(explicit, members, amounts)
        # The scripted pair can miss the same distinction. That remains an
        # unknown, never an attestation of independence or current validity.
        assert not grounded_checks["differences"]
        if case in {"conflict", "reversed_conflict", "ambiguous", "past", "no_link"}:
            x, y = plan["fact"]["keys"][-1], plan["roster"]["keys"][-1]
            expected = {
                "conflict": f"T1 {x} 不对应 T2 {y}。",
                "reversed_conflict": f"T2 {y} 不对应 T1 {x}。",
                "ambiguous": f"{x} 不对应 {y}。",
                "past": f"旧版 T1 {x} 不对应 T2 {y}。",
                "no_link": f"T2 {x} 不对应 T1 {y}。",
            }[case]
            assert expected in saved["materials"]
            alerted, _ = await begin(case, grounded=True, counter_notice=True)
            assert alerted["materials"] == saved["materials"] and alerted["proposal"] == explicit["proposal"]
            disputed = await check_unsigned(person, alerted)
            delta, = disputed["differences"]
            assert (delta["path"], delta["kind"]) == ("notices", "unresolved")
            notice, = delta["second"]
            assert not delta["first"] and (notice["slot"], notice["quote"]) == ("roster", expected)
            check_result(alerted, members, amounts)


@pytest.mark.parametrize("case", ["separate", "missing_day", "no_origin", "copy", "substitution"])
async def test_endpoint_and_set_guards(study, case):
    begin, person, _, _, members, amounts = study
    saved, _ = await begin(case, grounded=True)
    checks = await check_unsigned(person, saved)
    text = saved["materials"]
    assert checks["paragraphs"][0]["text"] == text
    assert checks["independent"] == "compared" and not checks["missing"]
    assert not saved["progress"]["registration"]["actions"]
    if case == "missing_day":
        delta, = checks["differences"]
        assert (delta["path"], delta["kind"]) == ("grounding.claims", "different")
        lost, = [a for a in delta["first"] if a not in delta["second"]]
        assert (lost["table"], lost["slot"], lost["field"]) == ("T2", "time", "stamp")
        a, b = lost["position"]
        assert text[a:b] == "T1 业务日 stamp"
        assert all(r in delta["first"] for r in delta["second"])
    elif case in {"copy", "no_origin"}:
        delta, = checks["differences"]
        assert delta["path"] == "notices" and delta["kind"] == "unresolved"
        notice, = delta["second"]
        assert not delta["first"] and notice["slot"] == "roster" and notice["kind"] == "material"
        assert notice["quote"] == ("T2 是 T1 的副本。" if case == "copy" else "T2 是应报清单")
        assert notice["quote"] in text
    else:
        # Matching transports can both miss a substituted required member.
        assert not checks["differences"]
        if case == "separate":
            entries = [c for c in saved["grounding"]["claims"] if c["slot"] == "time"]
            assert [(c["table"], c["start"], c["quote"]) for c in entries] == [
                (t, text.index(t + " 业务日 stamp"), t + " 业务日 stamp") for t in ("T1", "T2")]
    check_result(saved, members, amounts, substitution=case == "substitution")


@pytest.mark.parametrize("case", ["base", "unrelated"])
async def test_same_receipt_loses_eligibility_after_withdrawal(study, case):
    begin, person, consent, wire, members, amounts = study
    first, plan = await begin(case)
    await check_unsigned(person, first)
    uid = first["id"]
    action = trials.Trial(revision=first["revision"], period=PERIOD, request_id=new_id())
    async with SessionLocal() as session:
        saved = await trials.trial(session, person, uid, action)
        assert not saved["progress"]["can_submit"]
        assert saved["trial"]["receipts"] != first["trial"]["receipts"]
        check_result(saved, members, amounts)
    async with SessionLocal() as session:
        replay = await trials.trial(session, person, uid, action)
        assert replay == saved and len(wire.requests) == 2
        x, y = plan["fact"]["keys"][-1], plan["roster"]["keys"][-1]
        change = learning.Continue(revision=saved["revision"], consent=consent, answer_kind="correction",
                                   issue_id=saved["progress"]["issue_id"],
                                   response=f"撤回 T1 {x} 对应 T2 {y} 的声明。", request_id=new_id())
        wire.responses.extend(reply(json.dumps(plan, ensure_ascii=False)) for _ in range(2))
        revised = await learning.respond(session, person, uid, change)
        assert not revised["progress"]["can_submit"]
        assert revised["materials"] == saved["materials"] and revised["answers"][-1]["response"] == change.response
        assert revised["progress"]["issue_id"] != saved["progress"]["issue_id"]
        assert revised["inventory"]["version"] != saved["inventory"]["version"]
        assert revised["resources"]["used"]["read_dispatches"] == saved["resources"]["used"]["read_dispatches"]
    checks = await check_unsigned(person, revised)
    assert checks["paragraphs"][-1]["text"] == change.response
    async with SessionLocal() as session:
        old = await trials.trial(session, person, uid, action)
        assert old["historical"] and not old["progress"]["can_submit"]
        assert old["trial"] == saved["trial"] and old["resources"] == saved["resources"]
        assert learning.view(await learning.study(session, person, uid)) == revised
        with pytest.raises(Refusal) as stale:
            await trials.decide(session, person, uid, trials.Decision(
                revision=saved["revision"], index=0, independent=False, basis="旧版本"), preview=True)
        assert stale.value.status == 409
