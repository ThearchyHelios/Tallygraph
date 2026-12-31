"""Offline tests for the outer batch host, including real learning, review and publication."""
from __future__ import annotations

import csv
import io
import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import tally as api
from app.auth.sessions import principal_of
from app.data import tally_readonly
from app.db.base import Base, new_id
from app.db.models import CatalogNote, DataSource, Provider, User
from app.db.models_tally import TallyRegistration, TallyRelease, TallyStudy
from app.db.models_tally_batch import TallyModelingBatch, TallyModelingBatchItem
from app.tally.contracts import Refusal
from app.tally.host import agent, batch_modeling as bm, governance, learn_registration, learning, trials
from tests import test_tally_m1_registration as fixtures
from tests import test_tally_p3_active_learning_composite as composite

ROOT = "http://test/api/tally/v2/batch-modeling/"


def _app(principal, session):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.current_principal] = principal
    app.dependency_overrides[api.get_session] = session

    @app.exception_handler(Refusal)
    async def refused(_, exc):
        return JSONResponse(status_code=exc.status, content=exc.wire())

    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=ROOT)


async def _ok(response):
    response = await response
    assert response.status_code == 200, response.text
    return response.json()


async def _rejected(response, code, status=422):
    response = await response
    assert response.status_code == status, response.text
    assert response.json()["code"] == code, response.text
    return response.json()


def _by_key(batch):
    return {item["metric_key"]: item for item in batch["items"]}


def _inbox(batch, bucket):
    return [entry["metric_key"] for entry in batch["inbox"][bucket]]


class PublishedWave(unittest.IsolatedAsyncioTestCase):
    """The only test double on the signed path is the model's HTTP transport."""

    asyncSetUp = fixtures.Offline.asyncSetUp
    transport = fixtures.Offline.transport
    request = fixtures.Offline.request

    async def _approve(self, uid, check=None):
        command = await fixtures.review_command(self.s, self.actor, {"id": uid, "revision": 1})
        await learn_registration.register_v2(self.s, self.actor, command)
        if check:
            await check("needs_trial")
        await trials.trial(self.s, self.actor, uid, trials.Trial(revision=2, request_id=new_id()))
        if check:
            await check("ready_to_submit")
        draft = await trials.decide(self.s, self.actor, uid, trials.Decision(
            revision=3, request_id=new_id(), basis="口径已核对", independent=True, index=0))
        if check:
            await check("draft_pending_review", draft.id)
        for step in ("model", "binding"):
            await governance.review(self.s, self.actor, draft.id, step=step, reason="已核对",
                                    fingerprint=draft.fingerprint)
        return await governance.publish(self.s, self.actor, draft.id)

    async def test_real_two_step_review_and_link_unlock_composite(self):
        consent = self.request().consent.wire()
        sources = [choice.wire() for choice in self.choices]
        client = await self.enterAsyncContext(_app(lambda: self.actor, lambda: self.s))
        with self.transport(dict(fixtures.proposed(), name="成本", unit="元")):
            other = await learning.begin(self.s, self.actor, self.request())
        cost = await self._approve(other["id"])
        cost_id = cost.row.id
        payload = dict(name="业务复核", zone="UTC", items=[
            dict(metric_key="income", name="收入", unit="元", materials="αβ γδ", selected_sources=sources),
            dict(metric_key="cost", name="成本", unit="元", materials="已审核的成本", selected_sources=sources),
            dict(metric_key="rate", name="毛利率", unit="%", materials=composite.TEXT,
                 depends_on=["income", "cost"], external_release_ids=[cost_id])])
        batch = await _ok(client.post("batches", json=payload))
        path = "batches/" + batch["id"]
        items = _by_key(batch)
        cost_link = f"{path}/items/{items['cost']['id']}/link-release"
        assert not items["rate"]["can_launch"]
        assert items["rate"]["diagnostics"]["missing_upstream"] == ["income", "cost"]
        blocked = await _ok(client.post(path + "/launch", json=dict(consent=consent, layer=1)))
        assert blocked["results"] == []
        batch = await _ok(client.post(cost_link, json={"release_id": cost_id}))
        assert _by_key(batch)["rate"]["diagnostics"]["resolved_upstream"] == {"cost": cost_id}
        assert (await _ok(client.get("catalog")))["published_metrics_count"] == 1

        async def check(status, draft_id=None):
            live = await _ok(client.get(path))
            row = _by_key(live)["income"]
            assert row["status"] == status, row
            assert row["draft_id"] == draft_id
            assert _inbox(live, status) == ["income"]
            entry = live["inbox"][status][0]
            assert entry["action_href"] == ("/tally/models" if draft_id else "/tally/models?study=" + row["study_id"])
            assert not _by_key(live)["rate"]["can_launch"]

        with self.transport(dict(fixtures.proposed(), name="收入", unit="元")):
            launched = await _ok(client.post(path + "/launch", json=dict(consent=consent)))
        result, = launched["results"]
        assert result["outcome"] == "launched", result
        uid = result["study_id"]
        await check("needs_registration")
        assert await self.s.scalar(select(func.count()).select_from(TallyRegistration)
                                   .where(TallyRegistration.study_id == uid)) == 0
        await _rejected(client.patch(f"{path}/items/{items['income']['id']}", json={"unit": "kg"}),
                        "item_locked", 409)
        income = await self._approve(uid, check)
        income_id = income.row.id
        live = await _ok(client.get(path))
        rows = _by_key(live)
        assert rows["income"]["release_id"] == income_id
        assert rows["income"]["status"] == "published"
        assert _inbox(live, "ready_to_launch_next_wave") == ["rate"]
        assert rows["rate"]["can_launch"] and not rows["rate"]["diagnostics"]["missing_upstream"]
        assert rows["rate"]["diagnostics"]["resolved_upstream"] == {"income": income_id, "cost": cost_id}
        assert (await _ok(client.get("catalog")))["published_metrics_count"] == 2

        cost.head.paused = True
        await self.s.commit()
        await _rejected(client.post(cost_link, json={"release_id": cost_id}), "paused", 409)
        paused = _by_key(await _ok(client.get(path)))
        assert not paused["cost"]["can_launch"] and not paused["cost"]["release_id"]
        assert not paused["rate"]["can_launch"] and "cost" in paused["rate"]["diagnostics"]["missing_upstream"]
        assert (await _ok(client.post(path + "/launch", json={"consent": consent})))["results"] == []
        assert (await _ok(client.get("catalog")))["published_metrics_count"] == 1
        cost.head.paused = False
        await self.s.commit()
        assert _by_key(await _ok(client.get(path)))["rate"]["can_launch"]
        with self.transport(composite.candidate()), patch.object(learning, "begin", wraps=learning.begin) as begin:
            launched = await _ok(client.post(path + "/launch", json=dict(consent=consent, layer=1)))
        assert begin.await_count == 1
        start = begin.await_args.args[2]
        assert isinstance(start, learning.Begin)
        assert start.sources == [] and start.published_metrics == [income_id, cost_id]
        assert "income=M1" in start.materials and "cost=M2" in start.materials
        result, = launched["results"]
        assert result["outcome"] == "launched", result
        assert _inbox(launched["batch"], "needs_registration") == ["rate"]
        study = await learning.study(self.s, self.actor, result["study_id"])
        assert study.state["tables"] == {} and study.state["proposal"]["fact"] is None
        assert len(study.state["published_metrics"]) == 2
        assert await self.s.scalar(select(func.count()).select_from(TallyRelease)) == 2

        mismatch = await _ok(client.post("batches", json=dict(payload, zone="Asia/Shanghai")))
        target = mismatch["items"][0]
        await _rejected(client.post(f"batches/{mismatch['id']}/items/{target['id']}/link-release",
                                    json={"release_id": income_id}), "metric_scope")

    async def test_private_schema_never_reaches_learning_inventory_or_model(self):
        choice = self.choices[0]
        db = await self.s.get(DataSource, choice.source_id)
        meta = db.schema_cache["tables"][choice.table]
        db.schema_cache = {"tables": {choice.table: dict(meta, columns=[*meta["columns"],
            {"name": "Private_SECRET", "type": "TEXT"}, {"name": "payment_card", "type": "TEXT"}])}}
        db.options = {"mask_columns": ["payment_card"]}
        db.name = "交易 payment_card"
        await self.s.commit()
        data = dict(name="目录验证", zone="UTC", items=[dict(name="计数", materials="αβ γδ",
                                                    selected_sources=[c.wire() for c in self.choices])])
        batch = await bm.create_batch(self.s, self.actor, data)
        calls = []

        def answer(messages):
            calls.append(json.dumps(messages))
            return fixtures.proposed()

        with self.transport(answer):
            result = await bm.launch_wave(self.s, self.actor, batch["id"], {"consent": self.request().consent})
        row, = result["results"]
        assert row["outcome"] == "launched", row
        study = await learning.study(self.s, self.actor, row["study_id"])
        visible = json.dumps([study.state["tables"], calls]).lower()
        assert calls and "private_secret" not in visible and "payment_card" not in visible
        await self.s.refresh(db)
        assert "Private_SECRET" in json.dumps(db.schema_cache)
        assert db.name == "交易 payment_card"


def _note(value, status="confirmed"):
    return {"value": value, "status": status, "source": "human"}


def _table(*columns, **meta):
    return dict(meta, columns=[dict(name=name, type=typ) for name, typ in columns])


def _databases():
    sensitive = [("Private_Secret_Col", "TIMESTAMP"), ("bank_token", "DECIMAL"), ("card_no", "TEXT")]
    erp = {
        "salesOrders": _table(("businessDate", "DATE"), ("store_id", "BIGINT"), ("net_amount", "DECIMAL"),
                              ("division_id", "TEXT"), *sensitive,
                              comment="已完成订单，排除 BANK_TOKEN（do.not.expose:39991）",
                              foreign_keys=[
                                  dict(columns=["store_id"], to_table="dim_store", to_columns=["id"]),
                                  dict(columns=["card_no"], to_table="sensitive_target", to_columns=["id"]),
                                  dict(columns=["division_id"], to_table="sensitive_target", to_columns=["bank_token"]),
                                  dict(columns=["division_id"], to_table="Private_lookup", to_columns=["id"])]),
        "dim_store": _table(("id", "INTEGER"), ("shopName", "TEXT")),
        "dim_region": _table(("division_id", "TEXT"), ("region", "TEXT")),
        "order_control": _table(("day", "DATE"), ("order_count", "BIGINT")),
        "sensitive_target": _table(("id", "TEXT"), ("hidden_date", "DATE"), *sensitive),
        "Private_lookup": _table(("id", "TEXT"), ("public_name", "TEXT")),
    }
    mes = {
        "production_log": _table(("period", "TEXT"), ("completed_qty", "INTEGER"), *sensitive),
        "daily_roster": _table(("day", "DATE"), ("worker_id", "TEXT")),
    }
    finance = {
        "ledger_cost": _table(("cost_day", "TEXT"), ("costTotal", "NUMERIC"), *sensitive,
                              comment="成本 /secret/private.db"),
        "summary": _table(("business_date", "DATE"), ("qty", "INTEGER")),
    }
    sources = []
    for sid, name, kind, tables, description in [
        ("erp", "ERP 业务库", "postgres", erp, "销售与发货"),
        ("mes", "MES 工厂", "mysql", mes, "生产完工"),
        ("fin", "财务核算", "sqlite", finance, "财务成本"),
    ]:
        sources.append(DataSource(id=sid, name=name, kind=kind, description=description, readonly=True,
                                  origin="upload" if sid == "fin" else "manual",
                                  current_snapshot_id="snap_fin" if sid == "fin" else None,
                                  schema_cache={"tables": tables}, options={"mask_columns": ["salesOrders.BANK_TOKEN"],
                                      "masked_columns": "card_no,hidden_date", "dsn": "never_echo_dsn"},
                                  host="do.not.expose", port=39991, database="/secret/private.db",
                                  password="hidden-password", username="hidden-user"))
    for sid, settings in [("disabled", {"enabled": False}), ("writer", {"readonly": False}),
                          ("unsupported", {"origin": "other"})]:
        sources.append(DataSource(id=sid, name=sid, kind="postgres", schema_cache={"tables": erp}, **settings))
    return sources


def _notes():
    return [
        CatalogNote(source_id="erp", table_name="salesOrders", notes=dict(
            label=_note("销售订单明细"), description=_note("主营业务开票记录"), kind=_note("fact"),
            columns=dict(net_amount=dict(meaning=_note("扣除退货后的净营收"), label=_note("收入"), unit=_note("人民币")),
                         card_no=dict(meaning=_note("泄漏术语")), Private_Secret_Col=dict(label=_note("保密术语")),
                         store_id=dict(meaning=_note("已驳回术语", "rejected"))),
            relations=[dict(columns=["division_id"], to_table="dim_region", to_columns=["division_id"],
                            status="confirmed"),
                       dict(columns=["store_id"], to_table="sensitive_target", to_columns=["id"], status="rejected")])),
        CatalogNote(source_id="erp", table_name="dim_store", notes=dict(kind=_note("dimension"), label=_note("门店"))),
        CatalogNote(source_id="erp", table_name="sensitive_target",
                    notes=dict(label=_note("隐私", "rejected"), business_date=_note({"column": "hidden_date"}))),
        CatalogNote(source_id="erp", table_name="Private_lookup", notes=dict(label=_note("隐藏维表"))),
        CatalogNote(source_id="mes", table_name="production_log", notes=dict(
            label=_note("日报"), business_date=_note({"column": "period"}),
            columns={"completed_qty": {"meaning": _note("产量"), "measure": _note("flow")}})),
        CatalogNote(source_id="fin", table_name="ledger_cost", notes=dict(label=_note("成本明细"), kind=_note("fact"))),
    ]


@pytest.fixture
async def lab(monkeypatch):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with maker() as s:
            users = [User(username=name, kind="person", role=role)
                     for name, role in [("actor_a", "builder"), ("actor_b", "admin"), ("viewer", "user")]]
            provider = Provider(id="p1", name="offline", kind="openai_compatible", enabled=True,
                                default_model="offline", base_url="https://offline.invalid/v1")
            s.add_all([*users, provider, *_databases()])
            await s.flush()
            s.add_all(_notes())
            await s.commit()
            people = [await principal_of(s, u, "local") for u in users]
            context = SimpleNamespace(s=s, actor=people[0], other=people[1], viewer=people[2],
                                      consent=dict(provider=provider.id, approved=True,
                                                   destination=agent.destination(provider)))

            async def session():
                async with maker() as scoped:
                    yield scoped

            async with _app(lambda: context.actor, session) as client:
                context.client = client
                yield context
    finally:
        await engine.dispose()


def _ref(table="salesOrders", sid="erp"):
    return dict(source_id=sid, table=table)


def _assert_public(value):
    raw = json.dumps(value, ensure_ascii=False).lower()
    for secret in ("private_", "card_no", "bank_token", "hidden_date", "never_echo_dsn", "hidden-password",
                   "hidden-user", "/secret/", "do.not.expose", ":39991", "source_pins", "full_partitions",
                   "payload", "泄漏术语", "已驳回术语", "保密术语", "隐藏维表"):
        assert secret not in raw


async def test_three_database_metadata_only_ranking_and_masks(lab, monkeypatch):
    def no_reads(*args, **kwargs):
        pytest.fail("planning opened a business data reader")

    monkeypatch.setattr(tally_readonly, "batch", no_reads)
    monkeypatch.setattr(learning, "read_trial", no_reads)
    client = lab.client
    overview = await _ok(client.get("catalog"))
    assert (overview["total_sources"], overview["total_tables"], overview["published_metrics_count"]) == (3, 9, 0)
    _assert_public(overview)
    sources = {db["id"]: db for db in overview["sources"]}
    assert set(sources) == {"erp", "mes", "fin"}
    assert sources["fin"]["snapshot_id"] == "snap_fin"
    assert sources["erp"]["annotated_table_count"] == 2
    assert sources["erp"]["table_count"] == 5
    tables = {t["table"]: t for db in sources.values() for t in db["tables"]}
    assert tables["salesOrders"]["column_count"] == 4
    assert tables["salesOrders"]["fk_targets"] == ["dim_store", "dim_region"]
    assert tables["sensitive_target"]["column_count"] == 1
    assert not tables["sensitive_target"]["has_date_column"]
    assert tables["production_log"]["has_date_column"]

    req = dict(name="门店营收、产量与成本", materials="逐日核对订单，扣除退货后计算净收入，按大区分组。",
               dimensions=["store", "region"], top_k=12)
    result = await _ok(client.post("retrieve", json=req))
    _assert_public(result)
    rows = {c["table"]: c for c in result["candidates"]}
    assert result["diagnostics"]["scanned_sources"] == 3 and result["diagnostics"]["scanned_tables"] == 9
    assert set(result["diagnostics"]["cross_db_sources"]) == {"erp", "fin", "mes"}
    assert "逐行关联" in result["diagnostics"]["cross_db_join_warning"]
    assert result["candidates"][0]["table"] == "salesOrders"
    assert "net_amount" in rows["salesOrders"]["matched_columns"]
    assert "completed_qty" in rows["production_log"]["matched_columns"]
    assert "costTotal" in rows["ledger_cost"]["matched_columns"]
    for table in ("dim_store", "dim_region"):
        assert "外键/目录关联维表" in rows[table]["reasons"]
    for table in ("order_control", "daily_roster", "summary"):
        assert "独立控制/应报清单候选" in rows[table]["reasons"]
    for name, expect in [("主营业务开票", "salesOrders"), ("revenue", "salesOrders"),
                         ("productionOutput", "production_log"), ("财务成本", "ledger_cost"),
                         ("netAmount", "salesOrders"), ("人民币", "salesOrders")]:
        reply = await _ok(client.post("retrieve", json=dict(name=name, top_k=1)))
        assert [r["table"] for r in reply["candidates"]] == [expect]
    scoped = await _ok(client.post("retrieve", json=dict(req, source_ids=["erp"])))
    assert scoped["diagnostics"] == dict(scanned_sources=1, scanned_tables=5,
                                          cross_db_sources=["erp"], cross_db_join_warning=None)
    hidden = await _ok(client.post("retrieve", json=dict(name="泄漏术语", materials="保密术语 已驳回术语")))
    assert hidden["candidates"] == []


@pytest.mark.parametrize("sid", ["unknown", "writer", "disabled", "unsupported"])
async def test_reject_ineligible_sources_on_retrieval_create_and_patch(lab, sid):
    client = lab.client
    spec = dict(name="计划", raw_spec="1. 营业收入：汇总订单", source_ids=[sid])
    await _rejected(client.post("retrieve", json=dict(name="营业收入", source_ids=[sid])), "unknown_source")
    await _rejected(client.post("batches", json=spec), "unknown_source")
    batch = await _ok(client.post("batches", json=dict(spec, source_ids=[])))
    item = batch["items"][0]
    await _rejected(client.patch(f"batches/{batch['id']}/items/{item['id']}",
                                 json=dict(selected_sources=[_ref(sid=sid)])), "unknown_source")


def _spec(fmt):
    rows = []
    for i in range(21):
        source, name, definition = [("erp", "营收", "ERP 销售订单净金额"), ("mes", "产量", "MES 完工数量"),
                                    ("fin", "成本", "财务核算成本金额")][i % 3]
        rows.append([f"{source}_{i}", f"{name}科目{i:02d}", definition])
    rows.extend([["profit", "本期毛利", "营收科目00 - 成本科目02"],
                 ["ratio", "经营绩效", "本期毛利 / 产量科目01"]])
    if fmt == "numbered":
        return "\n".join(f"{n+1}. {name}：{formula}" for n, (_, name, formula) in enumerate(rows))
    if fmt == "markdown":
        return "| 指标键 | 指标 | 口径 |\n| :-- | --- | ---: |\n" + "\n".join(
            "| " + " | ".join(row) + " |" for row in rows)
    out = io.StringIO()
    writer = csv.writer(out, delimiter="," if fmt == "csv" else "\t")
    writer.writerow(["指标键", "指标名称", "口径定义"] if fmt == "csv" else ["key", "name", "formula"])
    writer.writerows(rows)
    return out.getvalue()


@pytest.mark.parametrize("fmt", ["csv", "tsv", "markdown", "numbered"])
async def test_twenty_three_metrics_across_three_sources_and_layers(lab, fmt):
    body = dict(name="经营指标", raw_spec=_spec(fmt), zone="Asia/Shanghai", top_k=1)
    batch = await _ok(lab.client.post("batches", json=body))
    _assert_public(batch)
    assert batch["summary"] == dict(total=23, leaf=21, composite=2, layers=3, distinct_databases=3,
                                     ready_to_launch=21, in_progress=0, needs_action=0, published=0, failed=0)
    rows = batch["items"]
    assert [row["layer"] for row in rows] == [0] * 21 + [1, 2]
    assert [r["selected_sources"][0]["source_id"] for r in rows[:21]] == ["erp", "mes", "fin"] * 7
    assert rows[-2]["depends_on"] == [rows[0]["metric_key"], rows[2]["metric_key"]]
    assert rows[-1]["depends_on"] == [rows[-2]["metric_key"], rows[1]["metric_key"]]
    assert not rows[-1]["selected_sources"] and not rows[-2]["can_launch"]
    assert all(re.fullmatch("[A-Za-z0-9_]{1,64}", r["metric_key"]) for r in rows)
    again = await _ok(lab.client.post("batches", json=body))
    assert batch["plan_digest"] == again["plan_digest"]
    assert [r["metric_key"] for r in rows] == [r["metric_key"] for r in again["items"]]


@pytest.mark.parametrize("spec", [
    "## 营业收入\n汇总已完成订单\n## 营业成本\n财务核算\n## 毛利率\n(营业收入 - 营业成本) / 营业收入",
    "- 营业收入：汇总已完成订单\n- 营业成本：财务核算\n- 毛利率 = (营业收入 - 营业成本) / 营业收入",
    "1、营业收入：汇总已完成订单\n2、营业成本：财务核算\n3、毛利率 = (营业收入 - 营业成本) / 营业收入",
    json.dumps([dict(name="营业收入", definition="汇总已完成订单"), dict(name="营业成本", materials="财务核算"),
                dict(name="毛利率", formula="(营业收入 - 营业成本) / 营业收入")], ensure_ascii=False),
])
async def test_implicit_references_are_stable_unique_and_ordered(lab, spec):
    batch = await bm.create_batch(lab.s, lab.actor, {"name": "盈利", "raw_spec": spec})
    first, second, result = batch["items"]
    assert result["kind"] == "composite" and result["layer"] == 1
    assert result["depends_on"] == [first["metric_key"], second["metric_key"]]
    assert result["diagnostics"]["missing_upstream"] == result["depends_on"]


async def test_import_headers_hints_and_normalized_keys(lab):
    raw = ('指标名称,指标键,类型,口径定义,依赖指标,维度,单位,表提示\n'
           'Gross Sales,sales,原子,票据,,门店,元,salesOrders\n'
           'Net Costs,costs,叶子,支出,,region,元,ledger_cost\n'
           'Margin,,组合,"净额, 扣减","sales,costs","大区;门店",%,\n')
    batch = await bm.create_batch(lab.s, lab.actor, dict(name="模板", raw_spec=raw))
    items = _by_key(batch)
    assert items["sales"]["selected_sources"][0] == _ref()
    assert items["costs"]["selected_sources"][0] == _ref("ledger_cost", "fin")
    assert items["margin"]["depends_on"] == ["sales", "costs"]
    assert items["margin"]["unit"] == "%" and items["margin"]["materials"] == "净额, 扣减"
    assert batch["conformed_dimensions"] == [
        dict(key="store", label="门店", metrics=["sales", "margin"], conflict=None),
        dict(key="region", label="大区", metrics=["costs", "margin"], conflict=None)]
    duplicate = [dict(name="Very Long " * 14, materials="订单") for _ in range(3)]
    rows = (await bm.create_batch(lab.s, lab.actor, dict(name="测试", items=duplicate)))["items"]
    assert len({r["metric_key"] for r in rows}) == 3
    assert all(len(r["metric_key"]) <= 64 for r in rows)


def _leaf(key, **fields):
    return dict(dict(metric_key=key, name=key, materials="汇总订单"), **fields)


def _chain(length):
    return [_leaf(f"k{i}", depends_on=[f"k{i-1}"] if i else []) for i in range(length)]


@pytest.mark.parametrize(("fields", "code"), [
    (dict(items=[_leaf("a", depends_on=["b"]), _leaf("b", depends_on=["a"])]), "metric_cycle"),
    (dict(items=[_leaf("a", materials="b + 1"), _leaf("b", materials="a + 1")]), "metric_cycle"),
    (dict(items=[_leaf("a", depends_on=["a"])]), "metric_cycle"),
    (dict(items=[_leaf("a", depends_on=["absent"])]), "unknown_dependency"),
    (dict(items=_chain(18)), "dag_depth_exceeded"),
    (dict(items=[_leaf("dup"), _leaf("dup")]), "duplicate_metric_key"),
    (dict(items=_chain(1), zone="Asia/Atlantis"), "unknown_zone"),
    (dict(raw_spec="  ", items=[]), "empty_batch"),
    (dict(raw_spec="[oops"), "invalid_spec"),
    (dict(raw_spec="a" * 200001), "invalid_request"),
    (dict(items=_chain(101)), "invalid_request"),
    (dict(raw_spec="\n".join(f"- 指标{i}：订单" for i in range(101))), "batch_size"),
    (dict(items=[_leaf("a")], top_k=13), "invalid_request"),
    (dict(items=[_leaf("a", selected_sources=[_ref("Private_lookup")])]), "unknown_table"),
    (dict(items=[_leaf("a", selected_sources=[_ref("ledger_cost", "fin")])], source_ids=["erp"]), "unknown_source"),
])
async def test_invalid_plans_are_rejected_without_persistence(lab, fields, code):
    await _rejected(lab.client.post("batches", json=dict(name="校验", **fields)), code)
    assert await lab.s.scalar(select(func.count()).select_from(TallyModelingBatch)) == 0
    assert await lab.s.scalar(select(func.count()).select_from(TallyModelingBatchItem)) == 0


async def test_warnings_and_no_match_diagnostics(lab):
    leaves = [_leaf(f"m{i}") for i in range(33)]
    leaves[0].update(dimensions=["region:code"], selected_sources=[_ref(), _ref("production_log", "mes")])
    leaves[1].update(dimensions=["大区（文本）"])
    leaves[2].update(materials="zyxwvutsrq", name="Unrelated")
    kpi = _leaf("kpi", depends_on=[m["metric_key"] for m in leaves])
    batch = await bm.create_batch(lab.s, lab.actor, dict(name="风险", items=[*leaves, kpi], top_k=1))
    assert {w["code"] for w in batch["warnings"]} == {
        "cross_db_multi_fact", "fan_in_exceeds_32", "dimension_conflict", "no_candidate_tables"}
    assert all(w["severity"] == "caution" for w in batch["warnings"])
    assert batch["conformed_dimensions"][0]["conflict"]
    rows = _by_key(batch)
    assert "组合指标" in rows["m0"]["diagnostics"]["cross_db_join_warning"]
    assert not rows["m2"]["can_launch"] and rows["m2"]["selected_sources"] == []
    assert not rows["kpi"]["can_launch"] and len(rows["kpi"]["diagnostics"]["missing_upstream"]) == 33


async def test_optional_model_uses_explicit_consent_and_normal_validation(lab, monkeypatch):
    seen = []
    output = [_leaf("orders", materials="订单"), _leaf("total", materials="orders / 100")]

    async def ask(s, p, consent, prompt, context, validate, **options):
        seen.append(context)
        assert consent.approved and consent.provider == "p1" and p == lab.actor
        return await validate({"items": output}), {}

    monkeypatch.setattr(agent, "ask", ask)
    payload = dict(name="模型计划", use_model=True, raw_spec="请核算订单。bank_token Private_secret_col。")
    for consent in (None, dict(lab.consent, approved=False), dict(lab.consent, destination="obsolete")):
        await _rejected(lab.client.post("batches", json=dict(payload, consent=consent)), "consent")
    assert not seen
    payload.update(consent=lab.consent)
    result = await _ok(lab.client.post("batches", json=payload))
    assert len(seen) == 1 and list(seen[0]) == ["raw_spec"]
    _assert_public([seen, result])
    assert result["items"][0]["selected_sources"][0] == _ref()
    assert result["items"][1]["kind"] == "composite"
    output[0]["depends_on"] = ["total"]
    await _rejected(lab.client.post("batches", json=payload), "metric_cycle")


async def test_patch_twelve_table_limit_retrieval_layers_and_atomic_rejection(lab):
    db = await lab.s.get(DataSource, "erp")
    extra = {f"orders_{i}": _table(("day", "DATE"), ("amount", "NUMERIC")) for i in range(13)}
    db.schema_cache = {"tables": {**db.schema_cache["tables"], **extra}}
    await lab.s.commit()
    client = lab.client
    sources = [_ref(key) for key in extra]
    initial = await _ok(client.post("batches", json=dict(name="编辑", items=[
        _leaf("first", dimensions=["地区"]), _leaf("second"), _leaf("third", depends_on=["second"])],
        top_k=12)))
    assert len(initial["items"][0]["recommended_sources"]) == 12
    assert len(initial["items"][0]["selected_sources"]) == 6
    path = f"batches/{initial['id']}"
    first, second, third = [path + "/items/" + row["id"] for row in initial["items"]]
    for refs, code in [(sources, "too_many_tables"), ([_ref(), _ref()], "duplicate_table"),
                       ([_ref("absent")], "unknown_table"), ([_ref("PRIVATE_hidden")], "unknown_table")]:
        await _rejected(client.patch(first, json=dict(selected_sources=refs)), code)
    twelve = await _ok(client.patch(first, json=dict(selected_sources=sources[:12], unit="元")))
    assert twelve["items"][0]["selected_sources"] == sources[:12]
    assert twelve["plan_digest"] != initial["plan_digest"] and twelve["revision"] == initial["revision"] + 1
    changed = await _ok(client.patch(second, json=dict(depends_on=["first"], dimensions=["region", "store"])))
    assert [row["layer"] for row in changed["items"]] == [0, 1, 2]
    assert changed["items"][1]["selected_sources"] == []
    assert changed["conformed_dimensions"][0]["metrics"] == ["first", "second"]
    await _rejected(client.patch(first, json=dict(depends_on=["third"])), "metric_cycle")
    assert (await _ok(client.get(path)))["plan_digest"] == changed["plan_digest"]
    fresh = await _ok(client.patch(first, json=dict(name="MES", materials="完工产量", dimensions=[],
                                                   re_retrieve=True, top_k=1)))
    assert fresh["items"][0]["selected_sources"] == [_ref("production_log", "mes")]
    assert fresh["conformed_dimensions"][0]["metrics"] == ["second"]
    skipped = await _ok(client.patch(third, json=dict(status="skipped")))
    assert skipped["items"][2]["status"] == "skipped" and not skipped["items"][2]["can_launch"]
    rows = (await _ok(client.get("batches")))["batches"]
    assert len(rows) == 1 and rows[0]["layers"] == 3
    assert rows[0]["item_counts"] == dict(total=3, leaf=1, composite=2, ready=1, studying=0,
                                          needs_action=0, published=0, failed=0)
    restored = await _ok(client.patch(second, json=dict(depends_on=[])))
    assert restored["items"][1]["kind"] == "leaf"
    assert restored["items"][1]["selected_sources"] and restored["items"][2]["layer"] == 1


async def test_all_routes_manager_revalidation_and_batch_owner_boundaries(lab):
    client = lab.client
    batch = await _ok(client.post("batches", json=dict(name="个人计划", items=[_leaf("sales")])))
    path = f"batches/{batch['id']}"
    target = path + "/items/" + batch["items"][0]["id"]
    lab.actor = lab.other
    assert await _ok(client.get("batches")) == {"batches": []}
    for call in (client.get(path), client.patch(target, json={"name": "攻击"}),
                 client.post(target + "/link-release", json=dict(release_id="missing")),
                 client.post(path + "/launch", json=dict(consent=lab.consent))):
        reply = await _rejected(call, "batch_not_found", 404)
        assert reply["message"] == "找不到对应的批量建模计划。"
    lab.actor = lab.viewer
    for method, endpoint in [("GET", "catalog"), ("POST", "retrieve"), ("POST", "batches"), ("GET", "batches"),
                             ("GET", path), ("PATCH", target), ("POST", target + "/link-release"),
                             ("POST", path + "/launch")]:
        await _rejected(client.request(method, endpoint, json={}), "manage_required", 403)
    lab.actor = lab.other
    user = await lab.s.get(User, lab.actor.user_id)
    user.disabled = True
    await lab.s.commit()
    await _rejected(client.get("catalog"), "identity_changed", 403)


async def test_real_begin_contract_wave_rollback_isolation_and_review_inbox(lab, monkeypatch):
    client = lab.client
    refs = [_ref(), _ref("dim_store"), _ref("production_log", "mes"), _ref("ledger_cost", "fin")]
    db = await lab.s.get(DataSource, "erp")
    extra = {f"permitted_{i}": _table(("day", "DATE"), ("value", "NUMERIC")) for i in range(8)}
    db.schema_cache = {"tables": {**db.schema_cache["tables"], **extra}}
    await lab.s.commit()
    refs.extend(_ref(key) for key in extra)
    inputs = [_leaf(key, selected_sources=refs, dimensions=["region"], unit="元", materials="净额" * 13000)
              for key in ("clarify", "fail", "register", "trial", "review", "wait")]
    inputs.append(_leaf("kpi", depends_on=["clarify", "register"]))
    batch = await _ok(client.post("batches", json=dict(name="操作", items=inputs)))
    path = f"batches/{batch['id']}"
    calls = []
    real_view = learning.view

    async def begin(s, p, request):
        assert isinstance(request, learning.Begin)
        calls.append(request)
        pos = len(calls)
        uid = new_id()
        s.add(TallyStudy(id=uid, actor_id=p.user_id, revision=pos,
                         state=dict(object="m_" + uid, zone=request.zone, tables={}, materials=request.materials)))
        await s.flush()
        if pos == 2:
            raise RuntimeError("token=super_secret bank_token Private_Secret_Col stack trace")
        if pos == 6:
            raise Refusal("model_timeout", "token=super_secret", source_pins="restricted")
        return {"id": uid}

    def view(study):
        result = real_view(study)
        if study.revision == 1:
            result.update(question="是否含退货？", progress={"status": "interview"})
        if study.revision == 3:
            result.update(progress={"registration": {"lifecycle": "pending"}})
        if study.revision == 4:
            result.update(progress={"status": "trial"})
        if study.revision == 5:
            result.update(progress={"can_submit": True})
        return result

    monkeypatch.setattr(learning, "begin", begin)
    monkeypatch.setattr(learning, "view", view)
    for consent in (dict(lab.consent, approved=False), dict(lab.consent, destination="bad")):
        await _rejected(client.post(path + "/launch", json=dict(consent=consent)), "consent")
    for maximum in (0, 21):
        await _rejected(client.post(path + "/launch", json=dict(consent=lab.consent, max_items=maximum)),
                        "invalid_request")
    assert calls == []
    result = await _ok(client.post(path + "/launch", json=dict(consent=lab.consent, observed_only=True,
                                                              share_trial=True, share_values=True, max_items=5)))
    _assert_public(result)
    assert "super_secret" not in json.dumps(result)
    assert len(calls) == 5 and len({r.request_id for r in calls}) == 5
    for req, source in zip(calls, batch["items"]):
        assert req.request_id.startswith(f"batch:{batch['id']}:{source['id']}:")
        assert len(req.materials) == 24000 and "大区" in req.materials and "元" in req.materials
        assert req.observed_only and req.share_trial and req.share_values and req.published_metrics == []
        assert len(req.sources) == 12 and [choice.wire() for choice in req.sources] == refs
    assert [r["outcome"] for r in result["results"]] == ["launched", "failed", "launched", "launched", "launched"]
    assert await lab.s.scalar(select(func.count()).select_from(TallyStudy)) == 4
    live = await _ok(client.get(path))
    for bucket, key in [("needs_clarification", "clarify"), ("needs_registration", "register"),
                        ("needs_trial", "trial"), ("ready_to_submit", "review"),
                        ("ready_to_launch_next_wave", "wait"), ("failed", "fail")]:
        assert _inbox(live, bucket) == [key]
    rows = _by_key(live)
    assert rows["fail"]["can_launch"] and rows["fail"]["last_error"]
    assert rows["clarify"]["study_question"] == "是否含退货？"
    assert rows["kpi"]["diagnostics"]["missing_upstream"] == ["clarify", "register"]
    assert not rows["kpi"]["can_launch"]
    ids = [rows[k]["id"] for k in ("wait", "kpi", "register")]
    result = await _ok(client.post(path + "/launch", json=dict(consent=lab.consent, item_ids=ids)))
    assert [r["metric_key"] for r in result["results"]] == ["wait"]
    assert "超时" in result["results"][0]["error"]
    _assert_public(result)
    retry = await _ok(client.post(path + "/launch", json=dict(consent=lab.consent, item_ids=[rows["fail"]["id"]])))
    assert retry["results"][0]["outcome"] == "launched"
    assert calls[-1].request_id != calls[1].request_id
    assert _by_key(retry["batch"])["fail"]["last_error"] is None


async def test_mask_change_and_source_revocation_block_stale_selection(lab):
    batch = await bm.create_batch(lab.s, lab.actor, dict(name="销售", items=[
        _leaf("income", materials="netAmount 净营收", selected_sources=[_ref()])]))
    assert "net_amount" in batch["items"][0]["recommended_sources"][0]["matched_columns"]
    db = await lab.s.get(DataSource, "erp")
    db.options = dict(db.options, mask_columns=["bank_token", "net_amount"])
    await lab.s.commit()
    updated = await bm.get_batch(lab.s, lab.actor, batch["id"])
    assert "net_amount" not in json.dumps(updated)
    db.enabled = False
    await lab.s.commit()
    live = await bm.get_batch(lab.s, lab.actor, batch["id"])
    row, = live["items"]
    assert not row["can_launch"] and row["blocked_reason"] and row["recommended_sources"] == []
    results = await bm.launch_wave(lab.s, lab.actor, batch["id"], dict(consent=lab.consent))
    assert results["results"] == []


async def test_retroactive_mask_hides_batch_name_keys_dependencies_and_inbox(lab):
    batch = await bm.create_batch(lab.s, lab.actor, dict(name="net_amount 季度口径", items=[
        _leaf("net_amount", name="净额", materials="统计 net_amount 总额", selected_sources=[_ref()]),
        dict(metric_key="finance_net", name="财务净额", kind="composite", unit="元",
             materials="直接引用 net_amount", depends_on=["net_amount"]),
    ]))
    db = await lab.s.get(DataSource, "erp")
    db.options = dict(db.options, mask_columns=["bank_token", "net_amount"])
    await lab.s.commit()

    listed = await bm.list_batches(lab.s, lab.actor)
    assert "net_amount" not in json.dumps(listed, ensure_ascii=False)
    detail = await bm.get_batch(lab.s, lab.actor, batch["id"])
    assert "net_amount" not in json.dumps(detail, ensure_ascii=False)
    leaf, comp = detail["items"]
    assert leaf["metric_key"].startswith("m_")
    assert comp["depends_on"] == [leaf["metric_key"]]
    assert comp["diagnostics"]["missing_upstream"] == [leaf["metric_key"]]


async def test_cancelled_wave_keeps_unstarted_item_unlocked_and_reconciles_interrupted(lab, monkeypatch):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from app.db.models_tally import TallyLearningAction
    from app.tally.contracts import digest

    batch = await bm.create_batch(lab.s, lab.actor, dict(name="中断恢复", items=[
        _leaf("first", name="第一项", selected_sources=[_ref("salesOrders", "erp")]),
        _leaf("second", name="第二项", selected_sources=[_ref("production_log", "mes")]),
    ]))
    entered = asyncio.Event()
    recorded = {}

    async def slow_begin(s, p, request):
        recorded["req_id"] = request.request_id
        # Simulate durable TallyLearningAction created as unknown when model call is cancelled mid-flight.
        s.add(TallyLearningAction(
            id=new_id(), actor_id=p.user_id, study_id=new_id(), revision=1,
            request_key=digest([p.user_id, None, request.request_id]), intent=digest(["i", request.request_id]),
            slot=digest(["s", request.request_id]), kind="begin", status="unknown",
            expires_at=datetime.now(UTC) + timedelta(seconds=260),
            usage={"kind": "begin", "models": [], "reads": []}, evidence={},
        ))
        await s.commit()
        entered.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(learning, "begin", slow_begin)
    task = asyncio.create_task(bm.launch_wave(lab.s, lab.actor, batch["id"], dict(consent=lab.consent)))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    live = await bm.get_batch(lab.s, lab.actor, batch["id"])
    rows = _by_key(live)
    # First item has an unknown durable action -> failed, visible in inbox, blocked from duplicate launch.
    assert rows["first"]["status"] == "failed" and not rows["first"]["can_launch"]
    assert _inbox(live, "failed") == ["first"]
    # Second item was NEVER marked launching -> stays ready, editable, linkable, launchable.
    assert rows["second"]["status"] == "ready" and rows["second"]["can_launch"]
    edited = await bm.update_item(lab.s, lab.actor, batch["id"], rows["second"]["id"],
                                  dict(selected_sources=[_ref("production_log", "mes")]))
    assert _by_key(edited)["second"]["status"] == "ready"
    # Once operator marks the unknown action abandoned, first item unlocks for edit/retry cleanly.
    action = await lab.s.scalar(select(TallyLearningAction).where(
        TallyLearningAction.request_key == digest([lab.actor.user_id, None, recorded["req_id"]])))
    action.status, action.slot = "abandoned", None
    await lab.s.commit()
    reconciled = await bm.get_batch(lab.s, lab.actor, batch["id"])
    assert _by_key(reconciled)["first"]["can_launch"]


class PausedPublicationRegression(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.Offline.asyncSetUp
    transport = fixtures.Offline.transport
    request = fixtures.Offline.request
    _approve = PublishedWave._approve

    async def test_pausing_published_study_does_not_reenter_draft_review_inbox(self):
        consent = self.request().consent.wire()
        sources = [choice.wire() for choice in self.choices]
        client = await self.enterAsyncContext(_app(lambda: self.actor, lambda: self.s))
        payload = dict(name="暂停复核", zone="UTC", items=[
            dict(metric_key="income", name="收入", unit="元", materials="αβ γδ", selected_sources=sources),
            dict(metric_key="margin", name="衍生率", kind="composite", unit="%",
                 materials=composite.TEXT, depends_on=["income"]),
        ])
        batch = await _ok(client.post("batches", json=payload))
        path = "batches/" + batch["id"]
        with self.transport(dict(fixtures.proposed(), name="收入", unit="元")):
            launched = await _ok(client.post(path + "/launch", json=dict(consent=consent, layer=0)))
        study_id = launched["results"][0]["study_id"]
        published = await self._approve(study_id)

        live = await _ok(client.get(path))
        assert _by_key(live)["income"]["status"] == "published"
        assert _by_key(live)["margin"]["can_launch"]

        # Pause the published release head: item must NOT revert to draft_pending_review!
        paused_rel = await governance.activate(self.s, self.actor, published.row.id,
                                               generation=published.head.generation, paused=True, disabled=[], reason="临时暂停核对")
        paused = await _ok(client.get(path))
        inc = _by_key(paused)["income"]
        assert inc["status"] != "draft_pending_review"
        assert inc["can_edit"] is False
        assert inc["draft_id"] is None and inc["release_id"] is None
        assert "暂停" in (inc["blocked_reason"] or "")
        assert _inbox(paused, "draft_pending_review") == []
        assert not _by_key(paused)["margin"]["can_launch"]

        # Reactivating restores published status and unlocks downstream composite.
        reloaded = await governance.activate(self.s, self.actor, published.row.id,
                                             generation=paused_rel.head.generation, paused=False, disabled=[], reason="恢复启用")
        assert reloaded.head.paused is False
        restored = await _ok(client.get(path))
        assert _by_key(restored)["income"]["status"] == "published"
        assert _by_key(restored)["margin"]["can_launch"]

    async def test_rebinding_upstream_release_changes_plan_digest_and_blocks_stale_composite_launch(self):
        consent = self.request().consent.wire()
        sources = [choice.wire() for choice in self.choices]
        client = await self.enterAsyncContext(_app(lambda: self.actor, lambda: self.s))
        with self.transport(dict(fixtures.proposed(), name="ERP 收入", unit="元")):
            s1 = await learning.begin(self.s, self.actor, self.request())
        rel_erp = (await self._approve(s1["id"])).row.id
        with self.transport(dict(fixtures.proposed(), name="MES 收入", unit="元")):
            s2 = await learning.begin(self.s, self.actor, self.request())
        rel_mes = (await self._approve(s2["id"])).row.id

        batch = await _ok(client.post("batches", json=dict(name="跨页签改绑上游", zone="UTC", items=[
            dict(metric_key="rev", name="上游收入", unit="元", materials="αβ γδ", selected_sources=sources),
            dict(metric_key="comp", name="派生指标", kind="composite", unit="%",
                 materials=composite.TEXT, depends_on=["rev"]),
        ])))
        path = "batches/" + batch["id"]
        leaf_id = _by_key(batch)["rev"]["id"]
        link_url = f"{path}/items/{leaf_id}/link-release"

        # Tab A binds ERP and captures plan_digest before approval.
        tab_a = await _ok(client.post(link_url, json=dict(release_id=rel_erp)))
        assert tab_a["plan_digest"] != batch["plan_digest"]
        assert _by_key(tab_a)["comp"]["diagnostics"]["resolved_upstream"] == {"rev": rel_erp}
        assert _by_key(tab_a)["comp"]["can_launch"]

        # Tab B rebinds the same leaf to MES -> plan_digest MUST change!
        tab_b = await _ok(client.post(link_url, json=dict(release_id=rel_mes)))
        assert tab_b["plan_digest"] != tab_a["plan_digest"]
        assert _by_key(tab_b)["comp"]["diagnostics"]["resolved_upstream"] == {"rev": rel_mes}

        # Tab A attempts to launch the composite using its stale digest -> HTTP 409 BEFORE any model call!
        before_studies = await self.s.scalar(select(func.count()).select_from(TallyStudy))
        await _rejected(
            client.post(path + "/launch", json=dict(
                layer=1, consent=consent, expected_plan_digest=tab_a["plan_digest"])),
            "plan_changed",
            status=409,
        )
        after_studies = await self.s.scalar(select(func.count()).select_from(TallyStudy))
        assert after_studies == before_studies


async def test_refresh_during_pre_action_prep_keeps_lease_and_attaches_study(lab, monkeypatch):
    import asyncio

    batch = await bm.create_batch(lab.s, lab.actor, dict(name="双页签刷新竞争", items=[
        _leaf("rev", name="净营收", selected_sources=[_ref("salesOrders", "erp")]),
    ]))
    in_prep = asyncio.Event()
    release_prep = asyncio.Event()
    created = []

    async def slow_begin(s, p, request):
        in_prep.set()
        await release_prep.wait()
        uid = new_id()
        s.add(TallyStudy(id=uid, actor_id=p.user_id, revision=1,
                         state=dict(object="m_" + uid, zone=request.zone, tables={}, materials=request.materials)))
        await s.commit()
        created.append(uid)
        return {"id": uid}

    monkeypatch.setattr(learning, "begin", slow_begin)
    launch_task = asyncio.create_task(bm.launch_wave(lab.s, lab.actor, batch["id"], dict(consent=lab.consent)))
    await in_prep.wait()

    # Tab B refreshes BEFORE TallyLearningAction exists: lease must remain active (launching, not failed/retryable).
    mid = await bm.get_batch(lab.s, lab.actor, batch["id"])
    mid_row = _by_key(mid)["rev"]
    assert mid_row["status"] == "launching"
    assert not mid_row["can_launch"] and not mid_row["can_edit"]

    # Tab A completes: study_id must be attached and a subsequent launch must NOT create a duplicate study.
    release_prep.set()
    launched = await launch_task
    assert launched["results"][0]["outcome"] == "launched"
    assert launched["results"][0]["study_id"] == created[0]
    after_row = _by_key(launched["batch"])["rev"]
    assert after_row["study_id"] == created[0]
    assert not after_row["can_launch"]
    retry = await bm.launch_wave(lab.s, lab.actor, batch["id"], dict(consent=lab.consent))
    assert retry["results"] == [] and len(created) == 1


async def test_concurrent_edit_to_later_leaf_blocks_stale_consent_dispatch(lab, monkeypatch):
    import asyncio

    batch = await bm.create_batch(lab.s, lab.actor, dict(name="双页签改表", items=[
        _leaf("first", name="第一项", selected_sources=[_ref("salesOrders", "erp")]),
        _leaf("second", name="第二项", selected_sources=[_ref("salesOrders", "erp"), _ref("production_log", "mes")]),
    ]))
    second_id = _by_key(batch)["second"]["id"]
    dispatched = []

    async def fake_begin(s, p, request):
        dispatched.append(request)
        if len(dispatched) == 1:
            # While first item's model call is in flight, Tab B adds Finance ledger_cost to second item!
            await bm.update_item(s, p, batch["id"], second_id, dict(selected_sources=[
                _ref("salesOrders", "erp"), _ref("production_log", "mes"), _ref("ledger_cost", "fin"),
            ]))
        uid = new_id()
        s.add(TallyStudy(id=uid, actor_id=p.user_id, revision=1,
                         state=dict(object="m_" + uid, zone=request.zone, tables={}, materials=request.materials)))
        await s.commit()
        return {"id": uid}

    monkeypatch.setattr(learning, "begin", fake_begin)
    out = await bm.launch_wave(lab.s, lab.actor, batch["id"], dict(
        consent=lab.consent, expected_plan_digest=batch["plan_digest"]))
    # First item succeeded; second item MUST NOT be dispatched with unapproved Finance table under earlier consent!
    assert len(dispatched) == 1
    assert [(r["metric_key"], r["outcome"]) for r in out["results"]] == [("first", "launched"), ("second", "failed")]
    assert "变更" in out["results"][1]["error"]
    sec = _by_key(out["batch"])["second"]
    assert sec["study_id"] is None and sec["status"] == "ready" and sec["can_launch"]

    # Also verify stale expected_plan_digest is rejected upfront with 409 plan_changed.
    with pytest.raises(Refusal) as exc:
        await bm.launch_wave(lab.s, lab.actor, batch["id"], dict(
            consent=lab.consent, expected_plan_digest=batch["plan_digest"]))
    assert exc.value.code == "plan_changed" and exc.value.status == 409
