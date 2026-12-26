"""Disposable end-to-end studies. The model transport alone is scripted."""
from copy import deepcopy
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.api.deps import Principal
from app.db.base import SessionLocal, new_id
from app.db.models import DataSource, Provider, SourceSnapshot
from app.providers import factory
from app.tally.contracts import Period, Refusal
from app.tally.host import agent, learning, trials
from app.tally.tsm.graph import compile_rule
from tests.test_tally_r4_guard_models import reply, wire  # noqa: F401


@pytest.fixture(params=[("shelf", "format_id", "open", "audio"), ("plot", "phase", "south", "bud")],
                ids=["library", "greenhouse"])
async def study(request, monkeypatch, wire, scratch_source, tmp_path):
    monkeypatch.setattr(factory, "_resolve_key", lambda _: "synthetic")
    x, y, p, q = request.param
    day = "2033-07-09"
    path = tmp_path / "local.sqlite"
    rows = [(day, str(i), a, b) for i, (a, b) in enumerate(((p, q), (p, "other"), ("other", q),
                                                           ("other", "other")))]
    with sqlite3.connect(path) as db:
        db.execute(f"CREATE TABLE records (stamp TEXT, serial TEXT, {x} TEXT, {y} TEXT)")
        db.execute("CREATE TABLE register (stamp TEXT, serial TEXT)")
        db.executemany("INSERT INTO records VALUES (?,?,?,?)", rows)
        db.executemany("INSERT INTO register VALUES (?,?)", [row[:2] for row in rows])
    db.close()
    sid = await scratch_source(new_id(), path, schema=True)
    principal = Principal(username=None, via="off")
    async with SessionLocal() as session:
        src = await session.get(DataSource, sid)
        snap = SourceSnapshot(id=new_id(), source_id=sid, schema_cache=src.schema_cache, db_path=str(path),
                              db_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        src.origin = "upload"
        src.current_snapshot_id = snap.id
        provider = Provider(name=new_id(), kind="openai_compatible",
                            base_url="http://127.0.0.1:1", default_model="unused")
        session.add_all([snap, provider])
        await session.commit()
        await session.refresh(provider)
        consent = agent.Consent(provider=provider.id, destination=agent.destination(provider), approved=True)
        quote = f"分子计数，排除满足 {x}={p} 或 {y}={q} 的记录。"
        text = ("计算记录数。records 为事实明细表。register 为独立应报清单。"
                "业务日 stamp。唯一键 serial。两表按相同业务日和标识逐项核对。" + quote)
        sources = [learning.Source(source_id=sid, table=t) for t in ("records", "register")]
        begin = learning.Begin(materials=text, sources=sources, consent=consent, zone="UTC")
        link = dict(day="stamp", keys=["serial"])
        left = dict(op="count", field=None, where={"all": [
            dict(field=y, op="ne", values=[q]), dict(field=x, op="ne", values=[p])]})
        plan = dict(name="记录数", unit="", fact=dict(table="T1", **link), roster=dict(table="T2", **link),
                    axes={}, variants=[dict(quote=quote, meaning="符合条件的记录数", left=left)])
        mutant = deepcopy(plan)
        mutant["variants"][0]["left"]["where"]["all"][1]["op"] = "eq"
        yield SimpleNamespace(s=session, p=principal, wire=wire, body=begin, plan=plan, mutant=mutant,
                              operands=[f"{x}={p}", f"{y}={q}"], day=day, rows=rows, names=[x, y])
        await session.delete(snap)
        await session.delete(provider)
        await session.commit()


def scripted(study, *plans):
    for plan in plans:
        study.wire.responses.append(reply(json.dumps(plan, ensure_ascii=False)))


async def test_scope_is_checked_before_trial_and_preserved_after_reload(study):
    t = study
    scripted(t, t.plan)
    response = await learning.begin(t.s, t.p, t.body)
    assert response["progress"]["can_submit"], response["progress"]
    assert len(t.wire.requests) == 1
    async with SessionLocal() as other:
        task = await learning.study(other, t.p, response["id"], response["revision"])
        view = learning.view(task)
        assert view["progress"]["can_submit"]
        for key in ("id", "revision", "proposal", "locations", "knowledge", "trial", "review_basis"):
            assert response[key] == view[key]
        claim, = task.state["knowledge"]["claims"]
        refs = claim["conditions"]
        assert [task.state["materials"][r["ref"][0]:r["ref"][1]] for r in refs] == t.operands
        assert all(r["branch"] == [0] and r["negated"] for r in refs)
        assert [r["path"] for r in refs] == [["not", "any", 0], ["not", "any", 1]]
        saved, = view["trial"]["feedback"]["results"]
        assert saved["value"] == "1" and saved["proof"]["complete"]
        assert saved["proof"]["expected"] == saved["proof"]["observed"] == 4
        body = trials.Decision(revision=task.revision, index=0, basis="核对作用范围", independent=True)
        assert (await trials.decide(other, t.p, task.id, body, preview=True))["risk"] == "new"


async def test_same_total_is_not_support_for_a_different_population(study):
    t = study
    tables = await learning.tables(t.s, t.body.sources, t.p)
    raw = {"base": [], "expected": []}
    for index, row in enumerate(t.rows):
        for role, names in (("base", ["stamp", "serial", *t.names]), ("expected", ["stamp", "serial"])):
            raw[role].append(dict(index=index, query_id=role, row=dict(zip(names, row))))
    eligible = []
    for plan in (t.plan, t.mutant):
        prop = learning.validate_proposal(plan, tables, t.body.materials)
        task = SimpleNamespace(id="trial", revision=1, state={**prop, "object": "records", "tables": tables})
        result, members = trials._result(compile_rule(task, 0, "local"), raw, Period(start=t.day, end="2033-07-10"))
        assert result["value"] == "1"
        eligible.append({k[1] for k, s in members.items() if s["left"]})
    assert eligible == [{"3"}, {"1"}]
    scripted(t, *([t.mutant] * 6))
    rejected = await learning.begin(t.s, t.p, t.body)
    assert not rejected["progress"]["can_submit"]
    assert any(g["kind"] == "logic" and "多计又漏计" in g["problem"] for g in rejected["knowledge"]["gaps"])
    assert not rejected.get("trial")
    bad = trials.Decision(revision=rejected["revision"], index=0, basis="检查条件", independent=True)
    with pytest.raises(Refusal) as err:
        await trials.decide(t.s, t.p, rejected["id"], bad, preview=True)
    assert err.value.code in ("pending_knowledge", "trial_missing")
