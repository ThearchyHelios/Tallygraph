"""Read-only observations of disposable Tally studies and their physical reads."""
from copy import deepcopy

import pytest
from sqlalchemy import event

from app.auth import current_mode
from app.auth.sessions import principal_of
from app.data import engine as data_engine
from app.db.base import new_id, utcnow
from app.db.models import DataSource, SourceSnapshot, User
from app.db.models_tally import TallyLearningAction
from app.tally.contracts import Refusal, digest
from app.tally.host import (
    governance, learn_eligibility, learn_registration, learn_signing, learning, learning_turn, trials,
)
from app.tally.host.access import identity
from app.tally.host.learn_guard_reads import current_read


def watch(monkeypatch):
    """Observe the engine call, forwarding its original arguments and result."""
    calls = []
    execute = data_engine.run_query

    async def record(*args, **kwargs):
        meter = current_read.get()
        query = meter.item["queries"][-1]
        assert meter.pending and query["status"] == "dispatched"
        calls.append((meter.turn.uid, meter.turn.action_id, meter.item["kind"],
                      query["source_id"], query["snapshot"], query["query_id"]))
        return await execute(*args, **kwargs)

    monkeypatch.setattr(data_engine, "run_query", record)
    return calls


async def reopen(flow, view, calls, *, reads, hits, queries, rows, probes=0, origin=None):
    """Match the action, original query IDs and receipts across independent DB sessions."""
    from tests.m6_interviews import Revision

    uid = view["id"]
    before = (len(calls), len(flow.transport.requests))
    assert not view["progress"]["can_submit"] and not view["progress"]["verification"]["submit"]
    assert view["progress"]["verification"]["trial_basis"]
    async with flow.sessions() as session:
        study = await learning.study(session, flow.actor, uid, view["revision"])
        assert not learn_eligibility.current(study) and not study.live_signature
        assert learning.view(study) == view and study.learning_head == learn_signing.projection(study)["head"]
        current = Revision(view, study.state["learning_events"])
        assert current.event["head"] == study.learning_head
        assert not learn_registration.confirmed(current.state)
        assert current.offer["confirmed_option"] is None and not current.offer["actions"]
        trial = current.state["trial"]
        assert learn_eligibility.receipts_match(trial) and trials._binding(study, trial) == trial["binding"]
        assert trial["rule"] == digest(current.state["proposal"])
        history = [x for x in await learning_turn.actions(session, flow.actor) if x["study"] == uid]
        assert len(history) == len(current.events) == view["revision"]
        records = {r["action"]: r for r in history}
        expected = []
        for e in current.events:
            record = records[e["action_id"]]
            usage = record["usage"]
            assert record["revision"] == e["revision"] and record["status"] == "saved"
            assert usage["attempt"] == 1 and not usage.get("registration")
            assert usage["scope"] == view["resources"]["scope"]
            assert record["counts"]["model_dispatches"] == len(usage["models"])
            if e["kind"] == "trial":
                assert not usage["models"]
            for read in usage["reads"]:
                assert read["complete"] and read["adopted"]
                if read["status"] == "reused":
                    assert not read["dispatched"] and not read.get("queries") and read["source"] in records
                    continue
                assert read["status"] == "received" and read["dispatched"]
                for q in read["queries"]:
                    assert q["complete"] and q["status"] == "received"
                    expected.append((uid, record["action"], read["kind"], q["source_id"], q["snapshot"], q["query_id"]))
        assert expected == [x for x in calls if x[0] == uid]
        assert len(expected) == queries
        used = view["resources"]["used"]
        assert used["reads"] == used["read_dispatches"] == used["read_adopted"] == reads
        assert used["cache_hits"] == hits and used["queries"] == used["receipts"] == queries
        assert used["rows"] == used["adopted_rows"] == rows
        assert used["probes"] == probes and used["trials"] == reads - probes
        assert used["registration_actions"] == used["read_unknown"] == used["query_unknown"] == 0
        for key in ("queries", "receipts", "rows", "trials", "cache_hits", "model_dispatches"):
            assert sum(x["counts"][key] for x in history) == used[key]
        read, = [r for r in records[current.event["action_id"]]["usage"]["reads"] if r["kind"] == "trial"]
        expected_action = current.event["action_id"] if origin is None else origin.event["action_id"]
        if origin is None:
            assert read["status"] == "received"
        else:
            assert read["status"] == "reused" and read["source"] == expected_action
            assert trial["receipts"] == origin.state["trial"]["receipts"]
            assert trial["binding"] != origin.state["trial"]["binding"]
            assert expected_action != current.event["action_id"]
        original = await session.get(TallyLearningAction, expected_action)
        assert original.study_id == uid and original.actor_id == identity(flow.actor)
        item, = [r for r in original.usage["reads"] if r["kind"] == "trial" and r["status"] == "received"]
        assert read["key"] in (item["key"], item.get("resolved"))
        saved = original.evidence[item["key"]]
        assert saved["source"] == expected_action
        assert digest(saved["value"]) == item["digest"] == read["digest"] == saved["digest"]
        for name in ("feedback", "receipts", "vector"):
            assert saved["value"][name] == trial[name]
        for q, receipt in zip(item["queries"], trial["receipts"], strict=True):
            assert receipt["execution_id"] == expected_action and receipt["row_count"] == q["rows"]
            for key in ("query_id", "source_id", "snapshot", "statement_hash"):
                assert q[key] == receipt[key]
    assert before == (len(calls), len(flow.transport.requests))
    return current


async def peer(flow):
    """A second unprivileged builder in the same isolated application database."""
    async with flow.sessions() as s:
        user = User(username="synthetic-peer", role="builder", kind="person")
        s.add(user)
        await s.commit()
        other = await principal_of(s, user, current_mode())
        assert other.user_id != flow.actor.user_id
        return other


async def refused_preview(session, actor, uid, revision, *, stale=True):
    """Permit only the two pre-existing rejection checks. Fail before any action."""
    expected = "stale_study" if stale else "pending_knowledge"
    basis = "旧版本" if stale else "复核未签草案"

    async def forbidden(*args, **kwargs):
        pytest.fail("A refused preview must never start a review operation")

    connection = (await session.connection()).sync_connection
    seen = []

    def select_only(conn, cursor, statement, *args):
        verb = statement.lstrip().split()[0].upper()
        assert verb == "SELECT"
        seen.append(verb)

    event.listen(connection, "before_cursor_execute", select_only)
    try:
        with pytest.MonkeyPatch.context() as guard:
            guard.setattr(governance, "impact", forbidden)
            guard.setattr(governance, "submit", forbidden)
            with pytest.raises(Refusal) as error:
                await trials.decide(session, actor, uid, trials.Decision(
                    revision=revision, index=0, independent=False, basis=basis), preview=True)
        assert seen and (error.value.status, error.value.code) == (409, expected)
        assert not session.new and not session.dirty and not session.deleted
    finally:
        event.remove(connection, "before_cursor_execute", select_only)


async def isolated_replay(flow, latest, original, request, calls):
    """The same request ID cannot be used from an unrelated identity or expired scope."""
    uid = latest.view["id"]
    other = await peer(flow)
    counts = len(calls), len(flow.transport.requests)
    async with flow.sessions() as s:
        before = await learning_turn.actions(s, flow.actor)
        assert not await learning_turn.actions(s, other)
        with pytest.raises(Refusal) as denied:
            await trials.trial(s, other, uid, request)
        assert (denied.value.status, denied.value.code) == (404, "study_missing")
        assert not await learning_turn.actions(s, other)
        await refused_preview(s, flow.actor, uid, original.view["revision"])
    table = latest.state["tables"]["T2"]
    for entity, identifier, field, change, reason in (
        (DataSource, table["source_id"], "enabled", False, "scope_changed"),
        (SourceSnapshot, table["snapshot_id"], "retired_at", utcnow(), "snapshot_expired"),
    ):
        # Transactional variations on test data only. No release or user grant is changed.
        async with flow.sessions() as s:
            target = await s.get(entity, identifier)
            setattr(target, field, change)
            await s.flush()
            with pytest.raises(Refusal) as refused:
                await trials.trial(s, flow.actor, uid, request)
            assert refused.value.code == reason
            await s.rollback()
        async with flow.sessions() as s:
            historical = await trials.trial(s, flow.actor, uid, request)
            assert historical["historical"] and not historical["progress"]["can_submit"]
            for key in ("id", "revision", "trial", "resources", "grounding", "inventory"):
                assert historical[key] == original.view[key]
            assert learning.view(await learning.study(s, flow.actor, uid)) == latest.view
            assert before == await learning_turn.actions(s, flow.actor)
        assert counts == (len(calls), len(flow.transport.requests))
    return other


def intent_keys(actor, other, uid, revision):
    """Compute the pure request fingerprints without creating an operation."""
    request = trials.Decision(revision=revision, index=0, independent=False,
                              request_id=new_id(), basis="仅核对请求键")
    target = ["study", uid]
    key, intent = governance.submission(actor, target, request)
    assert governance.submission(actor, target, request.model_copy()) == (key, intent)
    for owner, identifier in ((other, request.request_id), (actor, new_id())):
        alternate = request.model_copy(update={"request_id": identifier})
        k, i = governance.submission(owner, target, alternate)
        assert k != key and i == intent
    changes = [(target, {"basis": "另一份依据"}), (target, {"revision": revision+1}),
               (target, {"independent": True}), (["study", new_id()], {})]
    intents = {intent}
    for scope, fields in changes:
        k, i = governance.submission(actor, scope, request.model_copy(update=fields))
        assert k == key and i not in intents
        intents.add(i)
    assert governance.submission(actor, target, request.model_copy(update={"request_id": None})) is None


async def next_proposal(flow, prior, text, proposal, *, kind="fact"):
    from app.tally.host import active_learning

    request = flow.request(prior, text, kind=kind).model_copy(update={"request_id": new_id()})
    flow.script(proposal)
    async with flow.sessions() as s:
        with active_learning.without_hints():
            result = await learning.respond(s, flow.actor, prior.view["id"], request)
    assert not result["progress"]["can_submit"] and not flow.transport.responses
    assert result["answers"][-1]["response"] == text and result["answers"][-1]["kind"] == "supplement"
    assert result["answers"][-1]["prior_head"] == prior.event["head"]
    assert result["materials"] == prior.state["materials"]
    assert result["inventory"]["version"] != prior.view["inventory"]["version"]
    assert result["progress"]["issue_id"] != prior.offer["issue_id"]
    return result


async def manual_pair(flow, prior, calls, *, period, reads, hits, queries, rows, probes=0):
    """Compare a fresh manual read, a same-ID replay and a subsequent cache hit."""
    uid = prior.view["id"]
    request = trials.Trial(revision=prior.view["revision"], period=period, request_id=new_id())
    models = len(flow.transport.requests)
    async with flow.sessions() as s:
        measured = await trials.trial(s, flow.actor, uid, request)
    first = await reopen(flow, measured, calls, reads=reads, hits=hits, queries=queries, rows=rows, probes=probes)
    assert first.events[:-1] == prior.events
    assert first.state["trial"]["receipts"] != prior.state["trial"]["receipts"]
    assert first.results == prior.results
    before = len(calls)
    async with flow.sessions() as s:
        assert await trials.trial(s, flow.actor, uid, request) == measured
    async with flow.sessions() as s:
        again = await trials.trial(s, flow.actor, uid, trials.Trial(
            revision=first.view["revision"], period=period, request_id=new_id()))
    repeated = await reopen(flow, again, calls, reads=reads, hits=hits+1, queries=queries, rows=rows,
                            probes=probes, origin=first)
    assert repeated.events[:-1] == first.events and repeated.results == first.results
    assert len(calls) == before and len(flow.transport.requests) == models
    return request, first, repeated


def ready(revision, expected):
    state = revision.state
    assert learn_registration.eligible_offer(state, state["mandate"]) is expected
    assert not learn_registration.coverage(state) and not revision.offer["actions"]
    assert not revision.view["progress"]["can_submit"]
    assert len(state["trial"]["receipts"]) == (2 if expected else 1)
    for role in ("fact", "roster"):
        table = state["tables"][state["proposal"][role]["table"]]
        receipt, = [r for r in state["trial"]["receipts"] if r["source_id"] == table["source_id"]]
        assert receipt["snapshot"] == table["snapshot_id"] and receipt["domain"] == table["domain"]


async def compare_rosters(flow, calls, domain, mode):
    """Hold the facts and mirror fixed. Vary only the specified independent roster."""
    from tests.m6_evidence import coordinates, run
    from tests.m6_studies import DAY, PERIOD

    title, x, y = domain
    pair = [(DAY, "K0"), (DAY, "K1")]
    other = [*pair, (DAY, "K2")]
    if mode in ("support", "substitute", "background"):
        other = [(DAY, "K0"), (DAY, "K2")]
    if mode == "other_day":
        other = [("2037-03-12", "K0"), ("2037-03-12", "K1")]
    keys = ["stamp", "serial"]
    groups = [
        [("details", keys+[x, y], [(*pair[0], "AA", "XT"), (*pair[1], "BB", "YT")]),
         ("schedule", keys, pair)],
        [("complete", keys, pair)],
        [("changed", keys, other)],
    ]
    proof = f"第一输入只计 {x}=AA。"
    scopes = {"T2": "T2 为同批镜像。", "T3": "T3 独立清单。", "T4": "T4 另一份独立清单。"}
    text = "T1 为实际记录。业务日 stamp。唯一键 serial。" + "".join(scopes.values()) + proof

    def candidate(table):
        relation = dict(keys=["serial"], day="stamp")
        return dict(name=title+"记录数", unit="", axes={}, fact=dict(table="T1", **relation),
                    roster=dict(table=table, **relation), variants=[dict(
                        meaning="计数", quote=proof, left=dict(op="count", where=dict(field=x, op="eq", values=["AA"])))],
                    grounding=dict(version=1, claims=[
                        dict(kind="source", slot="fact", table="T1", quote="T1 为实际记录。"),
                        dict(kind="source", slot="roster", table=table, quote=scopes[table]),
                        dict(kind="identity", slot="time", field="stamp", quote="业务日 stamp。"),
                        dict(kind="identity", slot="identity", field="serial", quote="唯一键 serial。"),
                        dict(kind="condition", slot="left."+x, table="T1", op="eq", values=["AA"], quote=proof)]))

    mirror = await run(flow, text, candidate("T2"), groups=groups)
    await reopen(flow, mirror.view, calls, reads=1, hits=0, queries=1, rows=4)
    ready(mirror, False)
    consistent = await next_proposal(flow, mirror, "对照第一份独立清单", candidate("T3"))
    exact = await reopen(flow, consistent, calls, reads=2, hits=0, queries=3, rows=8)
    ready(exact, True)
    original = exact.results[0]
    assert original["proof"]["keys"] == digest(pair) and original["value"] == "1"
    assert original["proof"]["membership"] == mirror.results[0]["proof"]["membership"]
    assert original["proof"]["complete"] and "external" not in original["proof"]
    records = [(pair[0], dict(scope=True, population=True, left=True, values={"left": "1"})),
               (pair[1], dict(scope=True, population=True, left=False, values={}))]
    compare_member_reports(original, records, other)
    note = await next_proposal(flow, exact, "仅补充无关备注。", candidate("T3"))
    same = await reopen(flow, note, calls, reads=2, hits=1, queries=3, rows=8, origin=exact)
    assert same.results == exact.results and same.state["grounding"] == exact.state["grounding"]
    method = exact.state["trial"]["method"]
    original_key = trials._key(exact.state, PERIOD, method)
    assert trials._key(same.state, PERIOD, method) == original_key
    alternative = await next_proposal(flow, same, "另行对照第二份独立清单。", candidate("T4"))
    changed = await reopen(flow, alternative, calls, reads=3, hits=1, queries=5, rows=10+len(other))
    ready(changed, True)
    assert changed.state["tables"] == exact.state["tables"] == mirror.state["tables"]
    assert changed.state["proposal"]["fact"] == exact.state["proposal"]["fact"]
    assert changed.state["proposal"]["variants"] == exact.state["proposal"]["variants"]
    assert trials._key(changed.state, PERIOD, method) != original_key
    for rev, tag in ((mirror, "T2"), (exact, "T3"), (same, "T3"), (changed, "T4")):
        citation = coordinates(rev, scopes[tag])[1]
        assert citation["position"]["start"] == text.index(scopes[tag])
        assert rev.state["grounding"]["claims"][1]["quote"] == scopes[tag]
    issue = changed.results[0]["issue"]
    assert issue["code"] == "population_gap" and not issue["proof"]["complete"]
    assert issue["proof"]["keys"] == digest(other) and issue["proof"]["observed"] == 2
    assert issue["proof"]["expected"] == len(other)
    for side, members in (("missing", set(other)-set(pair)), ("extra", set(pair)-set(other))):
        assert issue["proof"]["differences"][side] == len(members)
        assert issue["examples"].get(side, []) == [list(k) for k in sorted(members)]
    period = changed.state["trial"]["feedback"]["period"]
    _, first, again = await manual_pair(flow, changed, calls, period=period, reads=4, hits=1,
                                       queries=7, rows=12+2*len(other))
    assert first.results == again.results == changed.results
    compare_member_reports(same.results[0], records, other)
    assert again.events[:len(exact.events)] == exact.events


async def open_relation(flow, study, case):
    """The two original public fixtures, without the process-wide application session."""
    from tests.m6_evidence import run, source
    from tests.m6_interviews import _projection
    from tests.m6_studies import DAY

    groups = None
    if study == "locker":
        x, y, shared = "scan_no", "order_no", []
        title, quote, term = "归还柜", "第一输入按记录计数。", dict(op="count")
        columns = ["stamp", x, y]
        groups = [[("returns_log", columns, [(DAY, "A7", "L1"), (DAY, "B9", "L2")]),
                   ("dispatch", columns, [(DAY, "Z2", "B9"), (DAY, "Z1", "A7")])]]
        roster, members, amounts = "A7、B9", [(DAY, "A7"), (DAY, "B9")], ["1", "1"]
    else:
        assert study == "bench"
        x, y, shared = "probe", "fixture", ["panel"]
        title, quote, term = "工位校验", "第一输入合计 amount。", dict(op="sum", field="amount")
        fixed = dict(stamp=[DAY, DAY], panel=["P3", "P3"])
        sources = []
        async with flow.sessions() as s:
            for name, data in (
                ("tests_done", dict(**fixed, probe=["U5", "U6"], fixture=["L1", "L2"], amount=[4, 7])),
                ("work_plan", dict(**fixed, probe=["Z2", "Z1"], fixture=["U6", "U5"])),
            ):
                src, snap, choice = _projection(flow.folder / (name+".sqlite"), name, data)
                s.add_all((src, snap))
                sources.append(choice)
            await s.commit()
        flow.sources.extend(sources)

        roster = "(P3, U5)、(P3, U6)"
        members, amounts = [(DAY, "P3", "U5"), (DAY, "P3", "U6")], ["4", "7"]
    left, right = [*shared, x], [*shared, y]
    fact, expected = "T1 是实际记录", "T2 是独立应报清单"
    grain = f"T1 联合身份 {'、'.join(left)}。T2 联合身份 {'、'.join(right)}。"
    mapping = f"T1 {x} 对应 T2 {y}。"
    opposite = f"T2 {x} 不对应 T1 {y}。" if case == "unrelated" else ""
    text = (f"计算{title}。{fact}。{expected}。双方采用业务日 stamp。"
            f"{grain}{mapping}{opposite}每日应报成员为 {roster}。{quote}")
    claims = [source("fact", "T1", fact), source("roster", "T2", expected),
              dict(kind="measure", slot="left", quote=quote)]
    for table, keys in (("T1", left), ("T2", right)):
        claims.append(dict(kind="identity", slot="time", table=table, field="stamp", quote="双方采用业务日 stamp"))
        for key in keys:
            claims.append(dict(kind="identity", slot="identity", table=table, field=key,
                               quote=f"{table} 联合身份 {'、'.join(keys)}。"))
    plan = dict(name=title, unit="", axes={}, fact=dict(table="T1", day="stamp", keys=left),
                roster=dict(table="T2", day="stamp", keys=right),
                variants=[dict(quote=quote, meaning=title, left=term)], grounding=dict(version=1, claims=claims))
    if groups is None:
        flow.body = learning.Begin(sources=sources, zone="UTC", consent=flow.consent,
                                   materials=text, request_id=new_id())
    initial = await run(flow, text, plan, groups=groups)
    return initial, members, amounts, mapping, opposite


def relation_result(revision, members, amounts):
    from tests.m6_studies import PERIOD

    assert revision.state["trial"]["feedback"]["period"] == PERIOD
    result, = revision.results
    proof = result["proof"]
    assert proof["complete"] and "external" not in proof
    assert result["value"] == str(sum(map(int, amounts)))
    assert proof["observed"] == proof["expected"] == len(members)
    assert proof["keys"] == digest(members)
    records = [(key, dict(scope=True, population=True, left=True, values={"left": value}))
               for key, value in zip(members, amounts, strict=True)]
    assert proof["membership"] == digest(records)
    assert result["inputs"]["left"]["support"] == len(records)
    replacement = [members[0], (*members[-1][:-1], {"B9": "C8", "U6": "U8"}[members[-1][-1]])]
    compare_member_reports(result, records, replacement)


def compare_member_reports(result, records, replacement):
    """Pure comparison of reported sets. No mutation, signature or persistence."""
    from tests.m6_studies import PERIOD

    members = [key for key, _ in records]
    proof = result["proof"]
    assert proof["keys"] == digest(members) and proof["membership"] == digest(records)
    assert sorted(replacement) != members
    for reference, matches in ((members, True), (replacement, False)):
        report = dict(id="comparison-only", period=PERIOD, members=digest(reference))
        compared, _ = learn_registration.compare_external(report, PERIOD, result, dict(records))
        assert compared["proof"]["external"]["complete"] is matches
        assert compared["proof"]["external"]["keys"] == proof["keys"]
        assert "external" not in result["proof"]


async def check_independent(flow, revision, *, preview=False):
    from app.tally.host import learn_dispositions

    async with flow.sessions() as session:
        row = await learning.study(session, flow.actor, revision.view["id"], revision.view["revision"])
        state = learn_signing.projection(row)["current"]
        await learn_signing._independent_receipt(session, row, state)
        option, = learn_registration.options(state["mandate"])
        for role in ("fact", "roster"):
            assert option["execution"][role] == revision.view["proposal"][role]
        assert learn_registration.confirmed(state) is None and not learn_registration.coverage(state)
        if preview:
            await refused_preview(session, flow.actor, row.id, row.revision, stale=False)
        checks = learn_dispositions.checklist(state, option)
        assert checks["independent"] == "compared" and not checks["missing"]
        return checks


async def runtime_pair(task, plan, monkeypatch):
    """Use the runtime fixture's local tables and a transport with no socket fallback."""
    import socket
    from types import SimpleNamespace

    import httpx2
    from app.providers import factory
    from app.tally.host import active_learning
    from tests.m6_interviews import Interview

    def offline(*args, **kwargs):
        pytest.fail("Unexpected connection from an isolated study")

    wire = SimpleNamespace(requests=[], responses=[])

    async def handle(transport, request):
        wire.requests.append(request)
        return httpx2.Response(200, json=wire.responses.pop(0), request=request)

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(factory, "_resolve_key", lambda _: "synthetic")
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", handle)
    flow = Interview(task.sessions, None, wire, task.p, task.body.consent)
    flow.body = task.body.model_copy(update={"materials": "编号 9 或所有记录", "request_id": new_id()})
    flow.plan = deepcopy(plan)
    flow.script(plan)
    async with task.sessions() as session:
        with active_learning.without_hints():
            opened = await learning.begin(session, task.p, flow.body)
    assert not opened["progress"]["can_submit"] and not wire.responses
    return flow, opened


async def alias_diagnostic(flow, study, chosen, calls, override, expected):
    """Exercise Turn's opt-in per-index cache independently of the public trial key.

    This diagnostic deliberately supplies the original test's extra choices
    map to the low-level read meter. Both inputs are actual managed reads.
    No option is selected on the study and no diagnostic is attached to it.
    """
    uid = study.view["id"]
    period = study.state["trial"]["feedback"]["period"]
    method = study.state["trial"]["method"]
    async with flow.sessions() as s:
        row = await learning.study(s, flow.actor, uid, study.view["revision"])
        defs, links, old = await trials._plan(s, flow.actor, row)
        assert len(defs) == 2 and old is None
        key = trials._trial_key(row.state, None, method, links)
        choice = trials._trial_key(chosen.state, period, method, links)
        assert "choices" not in key and "choices" not in choice
        assert key["rule"] != choice["rule"]
        assert {k for k in key if key[k] != choice[k]} == {"period", "rule"}
        grouped = dict(key, choices={"0": "unproven", "1": choice["rule"]})
        request = trials.Trial(revision=study.view["revision"], period=override.get("period", period),
                               request_id=new_id())
        op = learning_turn.Turn(s, flow.actor, deepcopy(row.state), row, request, "trial")
        await op.reserve()
        start = len(calls)

        async def read_pair():
            from app.tally.host import learn_omissions

            raw, receipts, vector = await trials.read_projection(s, flow.actor, links)
            window = trials._period(defs[0], links, raw)
            results, witnesses = zip(*(trials._result(d, raw, window) for d in defs), strict=True)
            for d, result, members in zip(defs, results, witnesses, strict=True):
                if members is not None:
                    result["census"] = learn_omissions.census(
                        d, raw["base"], window, members, learn_omissions.fields(row.state))
            feedback = trials._feedback(defs, old, list(results), witnesses, window)
            return dict(receipts=receipts, vector=vector, feedback=feedback)

        async def read_again():
            raw, receipts, vector = await trials.read_projection(s, flow.actor, links)
            # A changed lookup requires its own read. It cannot certify the
            # changed method, projection, rule or period with the old result.
            return dict(receipts=receipts, vector=vector, rows=len(raw["base"]))

        try:
            pair = await op.evidence("trial", grouped, read_pair)
            assert len(calls) == start+1 and pair["feedback"]["effects"]["complete"] == [False, True]
            assert pair["feedback"] == study.state["trial"]["feedback"]
            assert pair["feedback"]["results"][0]["issue"]["code"] == "empty_population"
            assert pair["feedback"]["results"][1]["value"] == "3"
            assert pair["feedback"]["comparisons"][0]["status"] == "missing_evidence"
            with pytest.raises(Refusal) as incomplete:
                trials.single_result(pair, 0)
            assert incomplete.value.code == "invalid_evidence"
            value = await op.evidence("trial", {**choice, **override}, read_again)
            original, lookup = op.usage["reads"]
            assert len(calls)-start == expected
            assert all(q[0] == uid and q[1] == op.action_id for q in calls[start:])
            assert original["status"] == "received" and set(original["choices"].values()) == {1}
            assert original["key"] != lookup["key"] and original["digest"] == digest(pair)
            assert lookup["digest"] == digest(value)
            if expected == 1:
                assert lookup["key"] in original["choices"] and lookup["option"] == 1
                assert lookup["status"] == "reused" and lookup["source"] == op.action_id
                assert not lookup["dispatched"] and lookup["original"] == original["digest"]
                assert value["receipts"] == pair["receipts"]
                assert value["feedback"]["results"] == [pair["feedback"]["results"][1]]
                assert "effects" not in value["feedback"]
                assert not value["feedback"]["examples"] and not value["feedback"]["comparisons"]
                assert value["feedback"]["different"] is None and value["feedback"]["prior"] is None
            else:
                assert lookup["key"] not in original["choices"] and "option" not in lookup
                assert lookup["status"] == "received" and lookup["dispatched"]
                assert "feedback" not in value and value["rows"] == 3
                assert value["receipts"] != pair["receipts"]
        finally:
            await op.abort(Refusal("diagnostic", "只核对原始读取，不生成决定。"))
        action = op.action_id
    async with flow.sessions() as s:
        recorded, = [a for a in await learning_turn.actions(s, flow.actor) if a["action"] == action]
        assert recorded["status"] == "failed" and recorded["counts"]["model_dispatches"] == 0
        assert recorded["counts"]["cache_hits"] == int(expected == 1)
        assert recorded["counts"]["queries"] == recorded["counts"]["read_dispatches"] == expected
        assert recorded["counts"]["rows"] == expected*6 and not recorded["counts"]["read_unknown"]
        current = await learning.study(s, flow.actor, uid, study.view["revision"])
        assert current.state["learning_events"] == study.events and current.learning_head == study.event["head"]
        assert not learning.view(current)["progress"]["can_submit"] and not current.live_signature
        assert len(calls)-start == expected


async def whole_diagnostic(flow, study, measured, calls, override, expected):
    """Reopen the stored manual pair in a separate action with no alias in its key."""
    uid = study.view["id"]
    start = len(calls)
    trial = measured.state["trial"]
    period = trial["feedback"]["period"]
    async with flow.sessions() as s:
        row = await learning.study(s, flow.actor, uid, study.view["revision"])
        _, links, _ = await trials._plan(s, flow.actor, row)
        key = trials._trial_key(row.state, period, trial["method"], links)
        request = trials.Trial(revision=row.revision, request_id=new_id(), period=override.get("period", period))
        op = learning_turn.Turn(s, flow.actor, deepcopy(row.state), row, request, "trial")
        await op.reserve()

        async def read():
            raw, receipts, vector = await trials.read_projection(s, flow.actor, links)
            return dict(receipts=receipts, vector=vector, rows=len(raw["base"]))

        try:
            prior = op.resources["used"]
            value = await op.evidence("trial", {**key, **override}, read)
            lookup, = op.usage["reads"]
            assert "option" not in lookup and lookup["digest"] == digest(value)
            assert len(calls)-start == expected-1
            assert op.resources["used"]["cache_hits"] - prior["cache_hits"] == int(expected == 1)
            if expected == 1:
                assert lookup["status"] == "reused" and lookup["source"] == measured.event["action_id"]
                assert value["receipts"] == trial["receipts"] and value["feedback"] == trial["feedback"]
                assert len(value["feedback"]["results"]) == 2
                selected = trials.single_result(value, 1)["feedback"]
                assert selected["results"] == [measured.results[1]] and "effects" not in selected
                assert not selected["examples"] and not selected["comparisons"]
            else:
                assert lookup["status"] == "received" and "feedback" not in value
                assert value["receipts"] != trial["receipts"] and value["rows"] == 3
                assert calls[-1][1] == value["receipts"][0]["execution_id"] == op.action_id
        finally:
            await op.abort(Refusal("diagnostic", "只核对整组读取，不生成决定。"))
    async with flow.sessions() as s:
        record, = [a for a in await learning_turn.actions(s, flow.actor) if a["action"] == op.action_id]
        assert record["status"] == "failed" and record["usage"]["attempt"] == 2
        assert record["counts"]["queries"] == record["counts"]["read_dispatches"] == expected-1
        assert record["counts"]["cache_hits"] == int(expected == 1) and not record["counts"]["model_dispatches"]
        current = await learning.study(s, flow.actor, uid, study.view["revision"])
        assert current.learning_head == study.event["head"] and current.state["learning_events"] == study.events
        assert not learning.view(current)["progress"]["can_submit"] and not current.live_signature
        assert len(calls)-start == expected-1
