"""Runtime invariants tested with disposable sessions, never an external provider."""
from copy import deepcopy
from hashlib import sha256
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import Principal
from app.data import engine as data_engine
from app.db.base import Base, new_id, utcnow
from app.db.models import DataSource, Provider, SourceSnapshot
from app.db.models_tally import TallyEvent, TallyLearningAction, TallyStudy
from app.tally.contracts import Refusal
from app.tally.v2_contracts.llm_protocol import ModelDecodeDiagnostic, ModelResponseEnvelope
from app.tally.host import learn_signing, learning, learning_turn, trials
from app.tally.host.agent import Consent, destination
from app.tally.host.learn_guard_reads import current_read
from app.tally.host.trials import Trial


def write_tables(path, rows):
    with sqlite3.connect(path) as db:
        for name in ("events", "expected"):
            db.execute(f"CREATE TABLE {name} (day DATE, seq INTEGER PRIMARY KEY)")
            db.executemany(f"INSERT INTO {name} VALUES (?, ?)", rows)
    db.close()


async def unsigned_proposal(session, principal, body, *, variants=None, question=""):
    """Two typed table references for diagnostic reads. No authority, approval, or registration."""
    tables = await learning.tables(session, body.sources, principal)
    raw = dict(name="备选", unit="项", axes={},
               fact=dict(table="T1", keys=["seq"], day="day"),
               roster=dict(table="T2", keys=["seq"], day="day"),
               question=question,
               variants=variants if variants is not None else [
                   dict(meaning="计数", quote=body.materials, left=dict(op="count"))])
    return dict(tables=tables, materials=body.materials, zone=body.zone, object="m_" + new_id(),
                **learning.validate_proposal(raw, tables, body.materials))


@pytest.fixture
async def task(tmp_path):
    # Do not make this synthetic provider visible to other application tests.
    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "study.db"))
    async with engine.begin() as conn:
        # The current event and authorization records share the disposable test database.
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as s:
        user = Principal(username=None, via="off")
        source, snapshot = new_id(), new_id()
        schema = {"tables": {name: {"columns": [{"name": "day", "type": "DATE"},
                                                  {"name": "seq", "type": "INTEGER"}]}
                             for name in ("events", "expected")}}
        src = DataSource(name=source, id=source, kind="sqlite", origin="upload",
                         schema_cache=schema, current_snapshot_id=snapshot)
        path = tmp_path / "trial.sqlite"
        write_tables(path, [("2025-01-01", 1), ("2025-01-01", 2), ("2025-01-02", 3)])
        snap = SourceSnapshot(id=snapshot, source_id=source, db_path=str(path),
                              db_sha256=sha256(path.read_bytes()).hexdigest(), schema_cache=schema)
        prov = Provider(name=new_id(), kind="openai_compatible", base_url="http://127.0.0.1:1", default_model="unused")
        s.add_all([src, snap, prov])
        await s.commit()
        await s.refresh(prov)
        body = learning.Begin(materials="一般技术记录，按天核验", zone="UTC",
                              sources=[learning.Source(source_id=source, table=t) for t in ("events", "expected")],
                              consent=Consent(provider=prov.id, destination=destination(prov), approved=True))
        state = await unsigned_proposal(s, user, body)
        saved = await learning.save(s, user, None, state)
        assert not saved["progress"]["can_submit"]
        row = await learning.study(s, user, saved["id"])
        yield SimpleNamespace(sessions=sessions, s=s, p=user, row=row, body=body, src=src, snap=snap, prov=prov,
                              state=deepcopy(row.state), uid=row.id)
    await engine.dispose()


@pytest.fixture
async def trial_reads(task, monkeypatch):
    """Observe physical dispatches without replacing the reader or its receipts."""
    calls = []
    run_query = data_engine.run_query
    source = task.src.id

    async def observe(*args, **kwargs):
        calls.append(current_read.get().turn.body.period)
        return await run_query(*args, **kwargs)

    monkeypatch.setattr(data_engine, "run_query", observe)
    yield calls
    await data_engine.engines.invalidate(source, broadcast=False)


class Metered:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    async def invoke(self, spec):
        self.calls += 1
        if self.fail:
            raise TimeoutError()
        return ModelResponseEnvelope(ok=True, arguments={"ok": True}, model_id=spec.destination_model,
                                     diagnostic=ModelDecodeDiagnostic(category="ok", input_tokens=10,
                                                                      output_tokens=25))


async def invoke(turn, client):
    from langchain_core.messages import HumanMessage

    messages = [HumanMessage(content="meter")]
    if turn.binding is not None:
        return await turn.invoke(client, messages)
    with turn.model_scope(client=client) as binding:
        await binding.resolve()
        return await turn.invoke(client, messages)


def answer(t, **kw):
    return learning.Continue(revision=t.row.revision, response="收到本次记录。", consent=t.body.consent, **kw)


def turn(t, **kw):
    body = answer(t, **kw)
    state = deepcopy(t.row.state)  # The reply belongs to the pending event, not the original.
    class AnswerTurn(learning_turn.Turn):
        async def reserve(self):
            result = await super().reserve()
            if result is None:
                self.attach_answer(self.state, learn_signing.projection(t.row))
            return result

    return AnswerTurn(t.s, t.p, state, t.row, body, "answer")


async def test_charges_survive_rollback_and_reconnect(task):
    x = turn(task)
    assert await x.reserve() is None
    model = Metered()
    await invoke(x, model)
    with pytest.raises(Refusal):
        await x.reserve()
    await x.abort(Refusal("conflict", "rollback"))
    async with task.sessions() as s:
        op = await s.get(TallyLearningAction, x.action_id)
        assert op.status == "failed"
        assert op.usage["models"][0]["output_tokens"] == 25
        assert op.usage["models"][0]["diagnostic"]["input_tokens"] == 10
        assert (await s.get(TallyStudy, task.uid)).revision == 1
    assert model.calls == 1


async def test_concurrent_slots_and_revision_replay(task):
    x = turn(task, request_id="once")
    await x.reserve()
    async with task.sessions() as s:
        other = learning_turn.Turn(s, task.p, task.state, task.row, answer(task, request_id="another"), "answer")
        with pytest.raises(Refusal) as caught:
            await other.reserve()
        assert caught.value.status == 409
    state = await x.finish({**x.state, "progress": {"status": "interview"}, "question": "确认？"})
    result = await learning.save(task.s, task.p, task.row, state, turn=x)
    assert result["resources"]["used"]["interviews"] == 1
    retry = await learning.respond(task.s, task.p, task.uid, x.body)
    assert retry == result
    changed = x.body.model_copy(update={"response": "其他"})
    with pytest.raises(Refusal, match="请求编号"):
        await learning.respond(task.s, task.p, task.uid, changed)
    event = await task.s.scalar(select(TallyEvent).where(TallyEvent.subject_id == task.uid,
                                                         TallyEvent.kind == "study_revision"))
    assert "materials" not in event.details["delta"]["replaced"]
    assert learning.restore_prior(task.row.state, event.details) == task.state
    assert learning.restore_prior({}, {"prior": task.state}) == task.state
    with pytest.raises(Refusal):
        learning.restore_prior({}, event.details)


async def test_unknown_does_not_retry(task):
    x = turn(task, request_id="one")
    await x.reserve()
    model = Metered(True)
    with pytest.raises(TimeoutError):
        await invoke(x, model)
    await x.abort(TimeoutError())
    await task.s.refresh(task.row)
    with pytest.raises(Refusal) as caught:
        await turn(task, request_id="two").reserve()
    assert caught.value.code == "outcome_unknown"
    y = turn(task, request_id="two", acknowledge_action=x.action_id)
    await y.reserve()
    assert y.resources["used"]["output_unknown"] == 1
    assert y.resources["used"]["turns"] == 2
    assert y.resources["remaining"]["output_tokens"] == y.caps["output_tokens"] - 3200
    assert model.calls == 1


async def test_step_and_interview_budget(task, monkeypatch):
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_INTERVIEWS", "0")
    x = turn(task)
    await x.reserve()
    model = Metered()
    with x.model_scope(client=model) as binding:
        await binding.resolve()
        for _ in range(6):
            await invoke(x, model)
        with pytest.raises(Refusal, match="预算"):
            await invoke(x, model)
    with pytest.raises(Refusal, match="访谈"):
        await x.finish({"progress": {"status": "interview"}, "question": "?"})
    assert model.calls == 6


async def test_unsigned_trial_separates_status_census_and_untrusted_reference(task, trial_reads):
    period = dict(start="2025-01-01", end="2025-01-03")
    report = dict(source="display", version="v1", position="B2", period=period, unit="项", value="1")
    async def run(rev, **updates):
        return await trials.trial(task.s, task.p, task.uid, Trial(revision=rev, period=period, **updates))
    before = await run(1)
    first = await run(2, additional_status=["seq"], reported=report)
    assert not first["progress"]["can_submit"]
    assert not before["trial"]["feedback"]["results"][0]["census"]["fields"]
    assert first["trial"]["feedback"]["results"][0]["census"]["fields"] == ["seq"]
    assert first["reconciliation"]["investigations"][0]["difference"] == "2"
    second = await run(3, reported={**report, "value": "3"})
    assert second["reconciliation"]["status"] == "matched" and not second["progress"]["can_submit"]
    assert first["trial"]["feedback"] == second["trial"]["feedback"]
    assert len(trial_reads) == 2 and second["resources"]["used"]["cache_hits"] == 1
    async with task.sessions() as session:
        restored = learning.view(await learning.study(session, task.p, task.uid, revision=4))
        assert restored["reconciliation"] == second["reconciliation"]
        assert not restored["progress"]["can_submit"]


async def test_same_pinned_proof_is_not_re_read_or_recharged(task, trial_reads):
    seen = trial_reads
    trial = Trial(revision=1)
    a = await trials.trial(task.s, task.p, task.uid, trial)
    assert not a["progress"]["can_submit"]
    receipt, = a["trial"]["receipts"]
    assert receipt["row_count"] == 6 and receipt["execution_id"] == a["resources"]["action"]
    b = await trials.trial(task.s, task.p, task.uid, trial)
    assert a == b
    c = await trials.trial(task.s, task.p, task.uid, Trial(revision=2))
    assert not c["progress"]["can_submit"]
    assert c["trial"]["receipts"] == [receipt] and c["resources"]["action"] != receipt["execution_id"]
    assert c["resources"]["used"]["reads"] == c["resources"]["used"]["cache_hits"] == 1
    assert len(seen) == 1
    task.snap.retired_at = utcnow()
    await task.s.commit()
    with pytest.raises(Refusal, match="批次"):
        await trials.trial(task.s, task.p, task.uid, Trial(revision=3))
    assert len(seen) == 1


@pytest.mark.parametrize("lost", ["source", "domain", "destination"])
async def test_lost_consent_stops_next_step(task, lost):
    x = turn(task)
    await x.reserve()
    model = Metered()
    if lost == "source":
        task.src.enabled = False
    elif lost == "domain":
        task.src.options = {"masked_columns": ["day"]}
    else:
        task.prov.default_model = "changed"
    await task.s.commit()
    with pytest.raises(Refusal):
        await invoke(x, model)
    assert model.calls == 0


async def test_conflicting_save_retains_usage_but_no_interview(task, monkeypatch):
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_TURNS", "1")
    x = turn(task)
    await x.reserve()
    await invoke(x, Metered())
    # Force a lost compare-and-swap after dispatch. Never overwrite the committed winner.
    async with task.sessions() as other:
        row = await other.get(TallyStudy, task.uid)
        row.revision = 2
        row.state = {**row.state, "winner": True}
        await other.commit()
    pending = await x.finish({**x.state, "progress": {"status": "interview"}, "question": "确认？"})
    with pytest.raises(Refusal) as err:
        await learning.save(task.s, task.p, task.row, pending, turn=x)
    assert err.value.code == "stale_study"
    await x.abort(err.value)
    await task.s.refresh(task.row)
    assert task.row.revision == 2 and task.row.state["winner"]
    with pytest.raises(Refusal, match="学习操作"):
        await turn(task).reserve()
    op = next(x for x in await learning_turn.actions(task.s, task.p) if x["study"] == task.uid)
    assert op["status"] == "failed"
    assert not op["usage"]["interview"] and op["usage"]["models"][0]["output_tokens"] == 25


async def test_revalidation_for_new_snapshot_digest(task):
    x = turn(task)
    await x.reserve()
    state = await x.finish({**x.state, "progress": {"status": "stalled"}})
    await learning.save(task.s, task.p, task.row, state, turn=x)
    task.snap.db_sha256 = "c" * 64
    await task.s.commit()
    with pytest.raises(Refusal, match="证据版本"):
        await learning.study(task.s, task.p, task.uid)


async def test_approval_requires_current_basis(task, trial_reads):
    from app.tally.contracts import digest
    from app.tally.host import governance, learn_eligibility
    from app.tally.tsm.graph import compile_rule

    period = dict(start="2025-01-01", end="2025-01-03")
    view = await trials.trial(task.s, task.p, task.uid, Trial(revision=task.row.revision, period=period))
    row = await learning.study(task.s, task.p, task.uid, view["revision"])
    trial = row.state["trial"]
    assert [w.wire() for w in trial_reads] == [period] and learn_eligibility.receipts_match(trial)
    assert trial["feedback"]["results"][0]["value"] == "3"
    current = learn_signing.projection(row)
    evidence = dict(material=digest(row.state["materials"]), receipts=digest(trial["receipts"]),
                    feedback=trial["feedback"], method=trial["method"], review_basis=current["head"])
    definition = compile_rule(row, 0, "synthetic", review=evidence)
    # An exact evidence copy is necessary, yet it cannot confer the missing registration.
    with pytest.raises(Refusal, match="审批副本") as missing:
        await governance._current_learning(task.s, definition)
    assert missing.value.code == "stale_learning" and not learning.view(row)["progress"]["can_submit"]
    other = compile_rule(row, 0, "synthetic", review=dict(evidence, material=digest("依据发生变化")))
    with pytest.raises(Refusal, match="试算") as changed:
        await governance._current_learning(task.s, other)
    assert changed.value.code == "stale_learning"
    newer = await trials.trial(task.s, task.p, task.uid, Trial(revision=view["revision"], period=period))
    assert newer["revision"] == view["revision"] + 1 and not newer["progress"]["can_submit"]
    with pytest.raises(Refusal, match="学习依据") as stale:
        await governance._current_learning(task.s, definition)
    assert stale.value.code == "stale_learning"


async def test_reasoning_hint_failure_cannot_double_send(task, monkeypatch):
    import httpx2
    import json
    from langchain_core.messages import HumanMessage

    calls = []

    async def unavailable(self, request):
        calls.append(json.loads(request.content))
        return httpx2.Response(422, request=request, json={"error": {"message": "unsupported thinking parameter"}})

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", unavailable)
    task.prov.default_model = "deepseek-test"
    await task.s.commit()
    await task.s.refresh(task.prov)
    task.body.consent.destination = destination(task.prov)
    x = turn(task)
    await x.reserve()
    with x.model_scope() as binding, pytest.raises(Refusal) as caught:
        await x.invoke(await binding.resolve(), [HumanMessage(content="sample")])
    assert caught.value.code == "model_error" and len(calls) == 1
    assert calls[0]["thinking"] == {"type": "disabled"}


async def test_first_request_locked_even_when_client_changes_id(task):
    first = task.body.model_copy(update={"request_id": "new"})
    # A genuinely new action must not inherit the fixture study's event chain.
    initial = await unsigned_proposal(task.s, task.p, first)
    start = learning_turn.Turn(task.s, task.p, initial, None, first, "begin")
    await start.reserve()
    next_request = first.model_copy(update={"request_id": "refresh"})
    duplicate = learning_turn.Turn(task.s, task.p, initial, None, next_request, "begin")
    with pytest.raises(Refusal, match="正在处理"):
        await duplicate.reserve()
    with pytest.raises(TimeoutError):
        await invoke(start, Metered(True))
    await start.abort(TimeoutError())
    with pytest.raises(Refusal, match="结果未明"):
        await duplicate.reserve()
    ack = next_request.model_copy(update={"acknowledge_action": start.action_id})
    resumed = learning_turn.Turn(task.s, task.p, initial, None, ack, "begin")
    await resumed.reserve()
    assert start.uid == resumed.uid and resumed.resources["used"]["turns"] == 2
    assert resumed.resources["used"]["output_unknown"] == 1
    final = await resumed.finish({**initial, "progress": {"status": "review"}})
    saved = await learning.save(task.s, task.p, None, final, turn=resumed)
    assert saved["source_log"][0]["start"] == 0 and saved["source_log"][0]["end"] == len(first.materials)
    assert await learning.begin(task.s, task.p, ack) == saved


async def test_simultaneous_reservations_only_one_winner(task):
    import asyncio

    async def contender(number):
        async with task.sessions() as s:
            body = answer(task, request_id=str(number))
            x = learning_turn.Turn(s, task.p, task.state, task.row, body, "answer")
            try:
                await x.reserve()
                return x.action_id
            except Refusal as exc:
                assert exc.code == "busy_study" and exc.status == 409
                return None

    results = await asyncio.gather(*(contender(i) for i in range(6)))
    ids = list(await task.s.scalars(select(TallyLearningAction.id)))
    assert len(ids) == 1 and [r for r in results if r] == ids


async def test_manual_live_source_rechecks_instead_of_reusing_stale_evidence(task, tmp_path, trial_reads):
    live = tmp_path / "live.sqlite"
    write_tables(live, [("2025-01-01", 1)])
    task.src.origin = "manual"
    task.src.current_snapshot_id = None
    task.src.database = str(live)
    await task.s.commit()
    initial = await unsigned_proposal(task.s, task.p, task.body)
    task.uid = (await learning.save(task.s, task.p, None, initial))["id"]
    for i in (1, 2):
        if i == 2:
            with sqlite3.connect(live) as db:
                db.execute("UPDATE events SET day = '2025-01-02'")
                db.execute("UPDATE expected SET day = '2025-01-02'")
            db.close()
        result = await trials.trial(task.s, task.p, task.uid, Trial(revision=i))
        assert not result["progress"]["can_submit"]
        assert len(trial_reads) == i
        assert result["trial"]["feedback"]["period"]["start"] == f"2025-01-0{i}"
        receipt, = result["trial"]["receipts"]
        assert receipt["execution_id"] == result["resources"]["action"]
        assert result["resources"]["used"]["cache_hits"] == 0
        assert result["resources"]["used"]["queries"] == i
        assert result["resources"]["used"]["rows"] == 2*i


async def test_stale_or_unrelated_issue_fails_before_reservation(task):
    for body in [answer(task, issue_id="unrelated"), answer(task).model_copy(update={"revision": 900})]:
        with pytest.raises(Refusal) as exc:
            await learning.respond(task.s, task.p, task.uid, body)
        assert exc.value.code in {"stale_issue", "stale_study"}
    assert not await learning_turn.actions(task.s, task.p)


async def test_denied_data_does_not_gain_export_by_trial(task):
    x = turn(task)
    await x.reserve()
    assert not x.share_values and not x.share_trial
    with pytest.raises(Refusal, match="不得修改"):
        await x.finish({"progress": {"status": "review"}, "materials": "changed"})
    await x.abort(Refusal("lost_material", "拒绝"))
    item, = await learning_turn.actions(task.s, task.p)
    assert item["status"] == "failed" and not item["usage"]["share_values"]
    assert not item["usage"]["share_trial"] and not item["usage"]["models"]


async def test_confirmation_cannot_be_borrowed_or_bypass_dispatch(task):
    active = turn(task)
    await active.reserve()
    with pytest.raises(TimeoutError):
        await invoke(active, Metered(True))
    with pytest.raises(Refusal) as lost:
        await active.finish({**active.state, "progress": {"status": "error"}})
    assert lost.value.code == "outcome_unknown"
    await active.abort(lost.value)
    await task.s.refresh(task.row)
    with pytest.raises(Refusal) as other:
        await turn(task, request_id="different", acknowledge_action="absent").reserve()
    assert other.value.code == "stale_confirmation"
    op, = await learning_turn.actions(task.s, task.p)
    assert op["status"] == "unknown" and op["counts"]["output_unknown"] == 1 and op["saved_study"]
    assert not op["counts"]["interviews"]


def test_automatic_window_preserves_scope_and_exposes_outside_actuals():
    from app.tally.host.trials import _period
    from app.tally.tsm.binding import Calendar

    d = SimpleNamespace(binding=SimpleNamespace(calendar=Calendar(zone="UTC")))
    links = {k: SimpleNamespace(date_column="d", date_kind="business_date") for k in ("base", "expected")}
    dates = {"base": [{"row": {"d": "2027-04-09"}}],
             "expected": [{"row": {"d": "2025-01-02"}}, {"row": {"d": "2027-04-08"}}]}
    assert _period(d, links, dates).wire() == {"start": "2025-01-02", "end": "2027-04-10"}
    dates["base"].append({"row": {"d": "2001-08-09"}})
    with pytest.raises(Refusal, match="跨度"):
        _period(d, links, dates)


async def test_auto_trial_resolved_period_reuses_only_the_exact_range(task, trial_reads):
    days = {"start": "2025-01-01", "end": "2025-01-03"}
    calls = trial_reads
    first = await trials.trial(task.s, task.p, task.uid, Trial(revision=1))
    assert not first["progress"]["can_submit"]
    assert first["trial"]["feedback"]["period"] == days
    assert first["trial"]["feedback"]["results"][0]["value"] == "3"
    same = await trials.trial(task.s, task.p, task.uid, Trial(revision=2, period=days))
    assert not same["progress"]["can_submit"]
    assert same["trial"]["receipts"] == first["trial"]["receipts"]
    assert same["resources"]["used"]["cache_hits"] == 1
    another = Trial(revision=3, period={**days, "start": "2025-01-02"})
    changed = await trials.trial(task.s, task.p, task.uid, another)
    assert not changed["progress"]["can_submit"]
    assert changed["trial"]["feedback"]["period"] == another.period.wire()
    assert changed["trial"]["feedback"]["results"][0]["value"] == "1"
    assert changed["trial"]["receipts"][0]["execution_id"] == changed["resources"]["action"]
    assert len(calls) == 2 and calls[1] == another.period


async def test_probe_limit_does_not_charge_same_proof_twice(task):
    tx = turn(task)
    await tx.reserve()

    async def read():
        return {"summary": {"distinct": 3}}

    for name in ("x", "x", "y", "z"):
        await tx.evidence("probe", {"field": name}, read)
    with pytest.raises(learning_turn.agent.Repair, match="三次"):
        await tx.evidence("probe", {"field": "w"}, read)
    assert tx.resources["used"]["reads"] == 3 and tx.resources["used"]["cache_hits"] == 1


def test_types_and_document_purpose_are_not_row_filters():
    from app.tally.host import learn_registration
    from tests.tally_logic_samples import atom, both, claim, compare, plan, unsigned

    text = "仅用于教学演示。a 是数字。b 为文本。仅限辖区内对象。仅统计 b 为“文本”。a>=3。"
    columns = dict(serial="TEXT", stamp="DATE", a="INTEGER", b="TEXT")
    case = SimpleNamespace(tables={"facts": dict(name="a", table="records", columns=columns)})
    left, right = atom("b", "eq", "文本"), atom("a", "ge", "3")
    # Document purpose is not a data value. The unresolved scope stays in the source.
    references = [claim(text, left, "仅统计 b 为“文本”"), claim(text, right, "a>=3"),
                  dict(kind="requirement", slot="goal", quote="仅限辖区内对象", start=text.index("仅限辖区内对象"))]
    data = plan(text, both(left, right), case=case, claims=references)
    executable = learn_registration.execution(data["proposal"], 0)
    assert not executable["population"] and executable["right"] is None
    assert executable["left"]["where"] == [[left, right]]
    assert [x["quote"] for x in data["grounding"]["claims"]] == ["仅统计 b 为“文本”", "a>=3", "仅限辖区内对象"]
    assert compare(columns, both(left, right), left, right) == ["wider", "wider"]
    unsigned(data)


def test_unquoted_role_is_not_a_code_and_value_labels_are_not_literals():
    from app.tally.host import active_learning, agent, learn_registration
    from tests.tally_logic_samples import atom, claim, plan

    text = ("k 和 stamp 为联合主键。k 与 stamp 是独立应报依据。"
            "kind 是“联合主键”。排除 kind 等于代码 Q2 的记录。kind=编码。flag 为编码“不适用”。")
    columns = dict(serial="TEXT", k="TEXT", stamp="DATE", kind="TEXT", flag="TEXT")
    case = SimpleNamespace(tables={"facts": dict(name="records", table="records", columns=columns)})
    for item, clause in [(atom("kind", "eq", "联合主键"), "kind 是“联合主键”"),
                         (atom("kind", "ne", "Q2"), "排除 kind 等于代码 Q2 的记录"),
                         (atom("kind", "eq", "编码"), "kind=编码"),
                         (atom("flag", "eq", "不适用"), "flag 为编码“不适用”")]:
        location = claim(text, item, clause)
        ctx = plan(text, item, case=case, claims=[location])
        proposal = ctx["proposal"]
        assert learn_registration.execution(proposal, 0)["left"]["where"] == [[item]]
        assert len(ctx["grounding"]["claims"]) == 1
        assert ctx["grounding"]["claims"][0]["start"] == text.index(clause)
        # A declaration about a key has its own coordinate. It cannot be silently
        # substituted for a different literal, or for a code attached to another field.
        for change in (dict(start=0), dict(slot="left.k"), dict(values=["独立应报依据"])):
            bad = dict(proposal, grounding=dict(version=1, claims=[dict(location, **change)]))
            with pytest.raises(agent.Repair):
                active_learning.candidate(ctx, bad)


@pytest.mark.parametrize("eligible", [True, False])
async def test_manual_window_never_clears_an_unrelated_block(task, trial_reads, eligible):
    # Period completion used to write a flag. It now supplies evidence only.
    proposal = await unsigned_proposal(task.s, task.p, task.body, question="" if eligible else "尚需决定")
    opened = await learning.save(task.s, task.p, None, proposal)
    period = {"start": "2025-01-01", "end": "2025-01-03"}
    gap = {"start": "2025-01-01", "end": "2025-01-04"}
    for revision, window in enumerate((period, gap, period), 1):
        current = await trials.trial(task.s, task.p, opened["id"], Trial(revision=revision, period=window))
        report = current["trial"]["feedback"]
        assert report["period"] == window
        if window == gap:
            assert report["results"][0]["issue"]["code"] == "population_gap"
        else:
            assert report["results"][0]["proof"]["complete"] is True
        assert current["progress"]["can_submit"] is False
        assert current["progress"]["verification"]["submit"] is False
        assert current["proposal"]["question"] == proposal["question"]
        assert not current["interview_open"] and not current["question"]
        row = await learning.study(task.s, task.p, opened["id"], revision=revision + 1)
        assert learn_signing.projection(row)["current"]["question"] == proposal["question"]
    assert len(trial_reads) == 2 and current["resources"]["used"]["cache_hits"] == 1


async def test_multi_candidate_reuse_keeps_the_complete_comparison_and_its_open_issue(task, trial_reads):
    body = task.body.model_copy(update={"materials": "按天核验。按编号 9 计数、全部计数或按编号 1 计数。"})
    proposal = await unsigned_proposal(task.s, task.p, body, question="计入哪些编号？", variants=[
        dict(meaning="仅编号 9", quote="按编号 9 计数", left=dict(op="count"),
             population=dict(field="seq", op="eq", values=[9])),
        dict(meaning="全部", quote="全部计数", left=dict(op="count")),
        dict(meaning="仅编号 1", quote="按编号 1 计数", left=dict(op="count"),
             population=dict(field="seq", op="eq", values=[1])),
    ])
    opened = await learning.save(task.s, task.p, None, proposal)
    assert not opened["progress"]["can_submit"]
    uid = opened["id"]
    first = await trials.trial(task.s, task.p, uid, Trial(revision=1))
    assert not first["progress"]["can_submit"]
    feedback = first["trial"]["feedback"]
    missing, all_rows, one = feedback["results"]
    assert missing["issue"]["code"] == "empty_population"
    assert all_rows["value"] == "3" and one["value"] == "1"
    assert feedback["effects"]["complete"] == [False, True, True]
    assert [pair["status"] for pair in feedback["comparisons"]] == [
        "missing_evidence", "missing_evidence", "different"]
    assert len(feedback["examples"]) == 2

    second = await trials.trial(task.s, task.p, uid, Trial(revision=2, period=feedback["period"]))
    assert not second["progress"]["can_submit"]
    assert second["trial"]["feedback"] == feedback
    assert second["trial"]["receipts"] == first["trial"]["receipts"]
    assert len(trial_reads) == second["resources"]["used"]["cache_hits"] == 1
    async with task.sessions() as session:
        row = await learning.study(session, task.p, uid, revision=3)
        assert row.learning_head == learn_signing.projection(row)["head"]
        assert not learning.view(row)["progress"]["can_submit"]


@pytest.mark.parametrize(("override", "expected"), [
    ({}, 1), ({"projection": "other"}, 2), ({"period": {"start": "2025-01-03", "end": "2025-01-04"}}, 2),
    ({"rule": "unproven"}, 2), ({"method": "changed"}, 2)])
async def test_only_the_complete_matching_trial_can_cite_a_prior_read(
        task, monkeypatch, override, expected):
    days = {"start": "2025-01-01", "end": "2025-01-03"}
    from tests.m6_interviews import single
    from tests.m6_metering import (
        manual_pair, next_proposal, reopen, runtime_pair, watch,
    )

    plan = dict(name="备选", unit="项", axes={}, fact=dict(table="T1", keys=["seq"], day="day"),
                roster=dict(table="T2", keys=["seq"], day="day"), question="是否仅计编号 9？", variants=[
                    dict(meaning="部分", quote="编号 9", left=dict(op="count"),
                         population=dict(field="seq", op="eq", values=[9])),
                    dict(meaning="全部", quote="所有记录", left=dict(op="count"))])
    calls = watch(monkeypatch)
    try:
        flow, view = await runtime_pair(task, plan, monkeypatch)
        initial = await reopen(flow, view, calls, reads=1, hits=0, queries=1, rows=6)
        assert initial.state["trial"]["feedback"]["period"] == days
        assert initial.results[0]["issue"]["code"] == "empty_population"
        assert initial.results[1]["value"] == "3"
        request, measured, pair = await manual_pair(flow, initial, calls, period=days, reads=2, hits=0,
                                                    queries=2, rows=12)
        assert len(pair.results) == 2
        # A narrower proposal always needs a dedicated computation.
        narrow = await next_proposal(flow, pair, "单列所有记录用于对照。", single(plan, 1))
        chosen = await reopen(flow, narrow, calls, reads=3, hits=1, queries=3, rows=18)
        assert chosen.results == [measured.results[1]] and chosen.state["locations"] == [pair.state["locations"][1]]
        assert chosen.state["trial"]["receipts"] != measured.state["trial"]["receipts"]
        assert chosen.state["trial"]["feedback"]["effects"]["complete"] == [True]
        assert chosen.state["trial"]["feedback"]["comparisons"] == []
        _, saved, repeated = await manual_pair(flow, chosen, calls, period=days, reads=4, hits=1,
                                               queries=4, rows=24)
        assert saved.results == repeated.results == [measured.results[1]]
        restored_view = await next_proposal(flow, repeated, "列出本批两个原始解释。", plan)
        both = await reopen(flow, restored_view, calls, reads=4, hits=3, queries=4, rows=24, origin=initial)
        assert both.results == initial.results
        async with flow.sessions() as session:
            receipt = await trials.trial(session, flow.actor, view["id"], request)
            assert receipt["historical"] and receipt["trial"] == measured.state["trial"]
            assert receipt["resources"] == measured.view["resources"] and not receipt["progress"]["can_submit"]
        assert len(calls) == 4
        async with flow.sessions() as session:
            uid = view["id"]
            row = await learning.study(session, flow.actor, uid, both.view["revision"])
            _, links, _ = await trials._plan(session, flow.actor, row)
            key = trials._trial_key(row.state, days, measured.state["trial"]["method"], links)
            request = Trial(revision=row.revision, request_id=new_id(), period=override.get("period", days))
            op = learning_turn.Turn(session, flow.actor, deepcopy(row.state), row, request, "trial")
            await op.reserve()

            async def read():
                raw, receipts, vector = await trials.read_projection(session, flow.actor, links, meter=op.read_meter)
                return dict(receipts=receipts, vector=vector, rows=len(raw["base"]))

            try:
                value = await op.evidence("trial", {**key, **override}, read)
                lookup, = op.usage["reads"]
                assert len(calls) == 4 + expected - 1 and "option" not in lookup
                if expected == 1:
                    assert lookup["status"] == "reused" and lookup["source"] == measured.event["action_id"]
                    assert value["feedback"] == measured.state["trial"]["feedback"]
                    assert value["receipts"] == measured.state["trial"]["receipts"]
                else:
                    assert lookup["status"] == "received" and value["rows"] == 3
                    assert value["receipts"] != measured.state["trial"]["receipts"]
                # Even a synthetic choices map cannot create per-variant cache aliases.
                grouped = dict(key, choices={"1": "other-rule"})
                await op.evidence("trial", grouped, read)
                await op.evidence("trial", {**key, "rule": "other-rule"}, read)
                pair_read, narrowed = op.usage["reads"][-2:]
                assert "choices" not in pair_read and "option" not in narrowed
                assert pair_read["status"] == narrowed["status"] == "received"
                assert len(calls) == 4 + expected + 1
            finally:
                await op.abort(RuntimeError())
    finally:
        await data_engine.engines.invalidate(task.src.id, broadcast=False)


async def test_unresolved_receipt_cannot_be_pushed_out_of_the_recovery_window(task):
    x = turn(task, request_id="old-request")
    await x.reserve()
    with pytest.raises(TimeoutError):
        await invoke(x, Metered(fail=True))
    await x.abort(TimeoutError())
    for _ in range(103):
        task.s.add(TallyLearningAction(actor_id=x.actor, study_id=new_id(), revision=1,
                                      request_key=new_id(), intent=new_id(), kind="answer",
                                      status="saved", expires_at=utcnow(),
                                      usage=dict(models=[], reads=[], kind="answer", interview=False)))
    task.s.add(TallyLearningAction(actor_id="other", study_id=new_id(), revision=1,
                                  request_key=new_id(), intent=new_id(), kind="answer", status="unknown",
                                  expires_at=utcnow(), usage=dict(models=[], reads=[], kind="answer", interview=False)))
    await task.s.commit()
    receipts = await learning_turn.actions(task.s, task.p)
    assert len(receipts) == 101
    assert [r["action"] for r in receipts if r["status"] == "unknown"] == [x.action_id]
    assert receipts[-1]["counts"]["output_unknown"] == 1
