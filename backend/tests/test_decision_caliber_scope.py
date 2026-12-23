"""Decision inputs retain the scope and provenance of the issued figure."""
from contextlib import closing
from datetime import timedelta
import sqlite3

import pytest

from agentlab_harness.decision.schema import utc_iso
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.api.deps import Principal
from app.db.models import Run
from app.engine.evidence_reader import metric_cards, open_masks, read_sealed, resolve_metric_masks
from app.engine.validation import metric_quality
from app.decision.adapters import PlatformFactSource
from tests import ledger_samples as S
from tests.publication_samples import add_record, add_version, confirm, launch_formal, publish, wait_run
from tests.test_ledger_nlchange import _auto_asset, cleanup_own_rows, client, engine_up  # noqa: F401
from tests.test_metric_promotion import sales_source  # noqa: F401


@pytest.fixture
async def business_source(sales_source, tmp_path):
    with closing(sqlite3.connect(tmp_path / "querycore.db")) as db, db:
        db.executescript("""
            CREATE TABLE receipts (posted TEXT, area TEXT, amount INTEGER, state TEXT);
            INSERT INTO receipts VALUES
              ('2026-08-31 23:59:59','华东',500,'settled'), ('2026-09-01','华东',20,'settled'),
              ('2026-09-30 23:59:59','华东',15,'settled'), ('2026-09-10','华东',800,'void'),
              ('2026-09-20','华西',60,'settled'), ('2026-10-01','华东',77,'settled');
            CREATE TABLE tickets (closed TEXT, area TEXT, ticket TEXT, state TEXT);
            INSERT INTO tickets VALUES
              ('2026-09-01','华东','A','solved'), ('2026-09-29','华东','B','solved'),
              ('2026-09-11','华东','C','reopened'), ('2026-09-30','华西','D','solved'),
              ('2026-10-01','华东','E','solved');
            CREATE TABLE sessions (seen TEXT, area TEXT, member TEXT, plan TEXT);
            INSERT INTO sessions VALUES
              ('2026-09-01','华东','会员甲','paid'), ('2026-09-30','华东','会员甲','paid'),
              ('2026-09-13','华东','会员乙','trial'), ('2026-09-30','华西','会员丙','paid'),
              ('2026-10-01','华东','会员丁','paid'), ('2026-10-02','华东','会员戊','paid');
        """)
    return sales_source


INDUSTRIES = [
    ("net_receipts", "零售实收金额", "receipts", "posted", "state = 'settled'", "SUM(amount)", (35, 77)),
    ("resolved_cases", "客服已解决工单数", "tickets", "closed", "state = 'solved'", "COUNT(*)", (2, 1)),
    ("active_members", "订阅活跃会员数", "sessions", "seen", "plan = 'paid'", "COUNT(DISTINCT member)", (1, 2)),
]


@pytest.mark.parametrize("key,name,table,date,valid,formula,expected", INDUSTRIES)
async def test_reuse_the_selected_statement_after_next_month_is_issued(
    client, business_source, key, name, table, date, valid, formula, expected,
):
    window = f"AND {date} >= '{{{{ input.start }}}}' AND {date} < '{{{{ input.end }}}}' AND area = '{{{{ input.area }}}}'"
    graph = S.chain(
        S.node("start", "input", fields=[{"name": k, "type": "string", "required": True}
                                         for k in ("start", "end", "area")]),
        S.node("sales", "tool", tool=S.tool(), args={
            "sql": f"SELECT {formula} AS figure FROM {table} WHERE {valid} {window}"}),
        S.node("card", "metrics", caliber=name, caliber_version="v1", metrics=[
            {"id": "actual", "name": name, "expression": "cell(nodes.sales, 0, 'figure')"}]),
        S.node("out", "output", fields=[{"name": name, "value": "{{ nodes.card.text }}"}]))
    asset = await _auto_asset(graph=graph)
    await confirm(asset, await add_record(asset, metric_ids=("actual",)))
    await publish(client, asset)
    runs = []
    for month in (9, 10):
        scope = {"area": "华东", "start": f"2026-{month:02d}-01", "end": f"2026-{month+1:02d}-01"}
        run = await wait_run((await launch_formal(asset, input_payload=scope)).id)
        assert run.status == "succeeded", run.error
        runs.append(run)
    source = PlatformFactSource()
    uri = f"caliber://{asset['workflow_id']}?metric=actual"
    for run, value in zip(runs, expected, strict=True):
        ref = uri + f"&area=华东&start={run.input['start']}&end={run.input['end']}"
        facts = await source.resolve([], fact_bindings={"基准": ref})
        assert facts.facts == {"基准": value}, facts.unresolved_refs
        assert facts.fact_timestamps == {"基准": utc_iso(run.finished_at)}
        assert run.id in facts.evidence_refs[0]["formula_or_query"]
        assert facts.evidence_refs[0]["snapshot_time"] == utc_iso(run.finished_at)
        assert (await source.resolve([uri + f"&run_id={run.id}"])).facts == {"actual": value}
    for suffix, rejected in (
        ("&metric=absent", "参数重复或缺少口径标识"), ("&card=wrong", NOT_UNIQUE),
        ("&version=2", "没有可用的已发布版本"), ("&area=华东&end=2026-10-01&start=2026-08-01", NO_RUN),
    ):
        result = await source.resolve([uri + f"&run_id={runs[0].id}" + suffix])
        assert not result.facts and not result.evidence_refs
        assert result.unresolved_refs[0]["reason"] == f"读取受管口径工作流失败：{rejected}"
    assert not (await source.resolve([uri.replace("actual", "missing") + f"&run_id={runs[0].id}"])).facts
    assert not (await source.resolve([uri])).facts
    assert not (await source.resolve([uri + "&start=2026-09-01"])).facts

    later = await add_version(asset, graph, version=2)
    await confirm(later, await add_record(later, metric_ids=("actual",)))
    await publish(client, later)
    pinned = uri + f"&run_id={runs[0].id}"
    assert not (await source.resolve([pinned])).facts
    old = await source.resolve([pinned + "&version=1"])
    assert old.facts == {"actual": expected[0]}
    assert "v1" in old.evidence_refs[0]["formula_or_query"]


NO_RUN = "未找到匹配的正式运行，请指定完整的报表参数或运行编号"
NOT_UNIQUE = "没有唯一匹配的已出具指标，请核对口径卡和指标标识"
BAD_VALUE = "该指标受遮罩保护或未通过取值质量检查"


@pytest.mark.parametrize("case,reason", [
    ("version", NO_RUN), ("period", NO_RUN), ("exploratory", NO_RUN), ("unknown", NOT_UNIQUE),
    ("ambiguous", NOT_UNIQUE), ("omitted", NOT_UNIQUE), ("quality", BAD_VALUE), ("expired", NO_RUN), ("future", NO_RUN),
    ("card", NOT_UNIQUE), ("unsealed", "正式运行证据未封存或核对失败"), ("changed", NO_RUN),
    ("duplicate", "参数重复或缺少口径标识"), ("retired", "没有可用的已发布版本"),
    ("area", NO_RUN), ("masked", BAD_VALUE), ("permission", "工作流未发布或当前账号无权使用"),
])
async def test_never_substitute_unrelated_or_unusable_values(client, business_source, tmp_path, case, reason):
    graph = S.chain(
        S.node("start", "input", fields=[{"name": k, "type": "string", "required": True}
                                        for k in ("start", "end", "area")]),
        S.node("sales", "tool", tool=S.tool(), args={
            "sql": "SELECT SUM(amount) AS received, SUM(CASE WHEN state = 'refund' THEN amount ELSE 0 END) AS refunds "
                   "FROM receipts WHERE state != 'void' AND posted >= '{{ input.start }}' "
                   "AND posted < '{{ input.end }}' AND area = '{{ input.area }}'"}),
        S.node("card", "metrics", caliber="收款", caliber_version="v1", metrics=[
            {"id": "actual", "name": "发生金额", "expression": "cell(nodes.sales, 0, 'received')"},
            {"id": "checked", "name": "待核高额交易", "expression": "cell(nodes.sales, 0, 'received')",
             "contract": {"minimum": 100}}]),
        S.node("refund", "metrics", caliber="退款", caliber_version="v1", metrics=[
            {"id": "actual", "name": "发生金额", "expression": "cell(nodes.sales, 0, 'refunds')"}]),
        S.node("out", "output", fields=[{"name": "收款", "value": "{{ nodes.card.text }}"},
                                       {"name": "退款", "value": "{{ nodes.refund.text }}"}]))

    async def issue(asset):
        for card, ids in (("card", ("actual", "checked")), ("refund", ("actual",))):
            await confirm(asset, await add_record(asset, card_id=card, metric_ids=ids))
        await publish(client, asset)

    asset = await _auto_asset(graph=graph)
    await issue(asset)
    args = {"start": "2026-09-01", "end": "2026-10-01", "area": "华东"}
    run = await wait_run((await launch_formal(asset, input_payload=args)).id)
    assert run.status == "succeeded", run.error
    sealed = await read_sealed(run.id)
    assert sealed.trusted
    metrics = {(node, m["id"]): m for node, _, card in metric_cards(sealed) for m in card["metrics"]}
    assert metrics["card", "actual"]["name"] == metrics["refund", "actual"]["name"] == "发生金额"
    quality = metric_quality(metrics["card", "checked"])
    assert metrics["card", "checked"]["value"] == 35
    assert quality["status"] == "fail" and quality["checks"][0]["code"] == "metric_contract"
    source = PlatformFactSource()
    root = f"caliber://{asset['workflow_id']}?start=2026-09-01&end=2026-10-01&area=华东"
    uri = root + "&card=card&metric=actual"
    at = utc_iso(run.finished_at)
    for card, expected in (("card", 35), ("refund", 0)):
        ok = await source.resolve([root + f"&card={card}&metric=actual"], as_of_iso=at)
        assert ok.facts == {"actual": expected}, ok.unresolved_refs
        assert not ok.unresolved_refs and ok.fact_timestamps == {"actual": at}
        assert run.id in ok.evidence_refs[0]["formula_or_query"]
    principal = None
    if case in ("version", "retired"):
        await issue(await add_version(asset, graph, version=2))
        previous = await source.resolve([uri + "&version=1"], as_of_iso=at)
        assert previous.facts == {"actual": 35} and not previous.unresolved_refs
        if case == "retired":
            response = await client.post(f"/api/workflows/{asset['workflow_id']}/versions/1/retire", json={})
            assert response.status_code == 200, response.text
            uri += "&version=1"
    elif case in ("exploratory", "unsealed", "changed"):
        async with SessionLocal() as session:
            row = await session.get(Run, run.id)
            if case == "exploratory":
                row.run_class = "exploratory"
            elif case == "unsealed":
                row.manifest_hash = None
            else:
                row.version_hash = "changed"
            await session.commit()
    elif case == "period":
        uri = uri.replace("end=2026-10-01", "end=2026-09-29")
    elif case == "area":
        uri = uri.replace("华东", "华西")
    elif case == "unknown":
        uri = uri.replace("metric=actual", "metric=absent")
    elif case == "ambiguous":
        uri = root + "&metric=actual"
    elif case == "omitted":
        uri = root + "&card=card"
    elif case == "quality":
        uri = uri.replace("metric=actual", "metric=checked")
    elif case == "expired":
        uri += "&run_id=missing"
    elif case == "future":
        at = utc_iso(run.finished_at - timedelta(seconds=1))
    elif case == "card":
        uri = uri.replace("card=card", "card=other")
    elif case == "duplicate":
        uri += "&metric=checked"
    elif case == "masked":
        await S.set_source(tmp_path / "querycore.db", options={"mask_columns": ["received"]})
        node, artifact, card = next(item for item in metric_cards(sealed) if item[0] == "card")
        _, mask = await resolve_metric_masks(metrics[node, "actual"], node, artifact, sealed, open_masks(sealed), card=card)
        assert mask and metric_quality(metrics[node, "actual"])["status"] == "pass"
    elif case == "permission":
        principal = Principal(username="other", role="user", mode="local", verified=True)
    else:
        raise AssertionError(case)
    result = await source.resolve([uri], as_of_iso=at, principal=principal)
    assert result.unresolved_refs == [{"ref": uri, "reason": f"读取受管口径工作流失败：{reason}"}]
    assert not result.facts and not result.evidence_refs and not result.fact_timestamps and result.grounded_count == 0


@pytest.mark.parametrize("key,name,table,date,valid,expr,values", INDUSTRIES)
async def test_decision_and_preview_use_identical_business_parameters(
    business_source, client, key, name, table, date, valid, expr, values,
):
    expected = values[0]
    async with SessionLocal() as db:
        row, _ = await create_metric(db, dict(
            key=key, name=name, source_id=business_source, table_name=table, sql_expression=expr,
            date_column=date, filter_sql=valid, status="enabled",
            dimensions=[dict(key="region", label="区域", column="area")]))
        await db.commit()
    dates = {"date_from": "2026-09-01", "date_to": "2026-09-30"}
    preview = await client.post("/api/semantic-metrics/preview", json={
        "metric_id": row.id, **dates, "filters": {"region": "华东"}})
    assert preview.json()["rows"] == [[expected]]
    uri = f"metric://{key}?date_from=2026-09-01&date_to=2026-09-30&region=华东"
    result = await PlatformFactSource().resolve([], fact_bindings={"实际值": uri})
    assert result.facts == {"实际值": expected}, result.unresolved_refs
    for suffix in ("&region=华西", "&version=99", "&unknown=1", "&date_from="):
        result = await PlatformFactSource().resolve([uri + suffix])
        assert result.unresolved_refs and not result.facts


@pytest.mark.parametrize("key,name,table,date,valid,expr,values", INDUSTRIES)
async def test_decision_catalog_and_business_figures_follow_the_same_grant_in_a_worker(
    client, business_source, tmp_path, key, name, table, date, valid, expr, values,
):
    """同一位业务负责人在应用内选择指标和后台生成决策时，只能使用授权给本人的经营范围。"""
    from sqlalchemy import delete

    from app.api import deps
    from app.data.entities import create_entity, delete_entity
    from app.db.models import Conversation, ConversationTurn, User
    from app.db.models_metrics import SemanticMetric
    from app.decision.adapters import PlatformCatalogPort
    from tests.fixtures.sources import forget_source, sqlite_source
    from tests.test_ledger_nlchange import _grant_app

    user = Principal(username=f"owner_{key}", role="user", mode="local", verified=True)
    graph = S.chain(
        S.node("start", "input", fields=[]),
        S.node("report", "tool", tool=S.tool(), args={"sql": f"SELECT {expr} AS figure FROM {table} WHERE {valid}"}),
        S.node("card", "metrics", caliber=name, caliber_version="v1", metrics=[
            {"id": key, "name": name, "expression": "cell(nodes.report, 0, 'figure')"}]),
        S.node("out", "output", fields=[{"name": name, "value": "{{ nodes.card.text }}"}]))
    asset = await _auto_asset(graph=graph)
    await confirm(asset, await add_record(asset, metric_ids=(key,)))
    await publish(client, asset)
    await _grant_app(asset["workflow_id"], asset["version"], who=user.username)
    own_name = S.CURRENT["source"]
    other_name = f"{own_name}_other"
    other_id = await sqlite_source(other_name, tmp_path / "querycore.db")
    other_key = f"other_{key}"
    entities = []
    account = User(username=user.username, role=user.role)
    conversation = Conversation(kind="chat", created_by=user.username, title=f"{name}业务决策")
    try:
        async with SessionLocal() as db:
            for metric, source_id, source in ((key, business_source, own_name), (other_key, other_id, other_name)):
                label = "本部门" if metric == key else "其他部门"
                await create_metric(db, dict(key=metric, name=f"{label}{name}", source_id=source_id, table_name=table,
                                             date_column=date, filter_sql=valid, sql_expression=expr, status="enabled",
                                             dimensions=[dict(key="region", label="区域", column="area")]))
                entity = await create_entity(db, dict(key=f"{metric}_area", label=f"{source}业务区域",
                                                      bindings=[dict(source_id=source_id, source_name=source,
                                                                     table_name=table, column_name="area")]))
                entities.append(entity.id)
            db.add_all([account, conversation])
            await db.flush()
            turn = ConversationTurn(conversation_id=conversation.id, seq=1, status="done",
                                    question=f"上月本部门{name}和其他部门{name}分别是多少？")
            db.add(turn)
            await db.commit()

        catalog, facts = PlatformCatalogPort(), PlatformFactSource()
        allowed = f"metric://{key}?date_from=2026-09-01&date_to=2026-09-30&region=华东"
        outside = f"metric://{other_key}"

        async def business_view(principal=None):
            context = await facts.describe_turn(turn.id, principal=principal)
            assert context and context.question == turn.question
            assert {m["key"] for m in context.matched_metrics} & {key, other_key} == {key}
            metrics = {m.key for m in await catalog.list_metrics(principal=principal)}
            assert metrics & {key, other_key} == {key}
            tables = {(t["datasource"], t["table"]) for t in await catalog.list_tables(principal=principal)}
            assert (own_name, table) in tables and (other_name, table) not in tables
            areas = {m.key for m in await catalog.list_entities(principal=principal)}
            assert areas & {f"{key}_area", f"{other_key}_area"} == {f"{key}_area"}
            result = await facts.resolve([allowed, outside], principal=principal)
            assert result.facts == {key: values[0]} and result.grounded_count == 1
            assert [ref["source"] for ref in result.evidence_refs] == [allowed]
            assert result.unresolved_refs == [{"ref": outside, "reason": f"当前账号无权读取指标 `{other_key}` 所属数据源"}]
            sample = await facts.sample_table(own_name, table, principal=principal)
            assert sample and sample.sampled_rows > 0
            assert await facts.sample_table(other_name, table, principal=principal) is None
            history = await catalog.get_metric_history(key, principal=principal)
            assert history and history.stats["count"] > 0
            assert await catalog.get_metric_history(other_key, principal=principal) is None
            assert await catalog.forecast_metric(other_key, principal=principal) is None
            return sample.rows, history.stats, await catalog.forecast_metric(key, principal=principal)

        before = deps.current_principal()
        token = deps.set_principal(user)
        try:
            requested = await business_view()
            assert await business_view(before) == requested
            assert deps.current_principal() == user
        finally:
            deps.reset_principal(token)
        assert await business_view(user) == requested
        assert await business_view(user.username) == requested
        with pytest.raises(PermissionError, match="账号不存在或已停用"):
            await catalog.list_metrics(principal=f"absent_{key}")
        assert deps.current_principal() == before
        assert {m.key for m in await catalog.list_metrics()} >= {key, other_key}
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(ConversationTurn).where(ConversationTurn.conversation_id == conversation.id))
            await db.execute(delete(Conversation).where(Conversation.id == conversation.id))
            await db.execute(delete(User).where(User.id == account.id))
            for entity_id in entities:
                await delete_entity(db, entity_id)
            await db.execute(delete(SemanticMetric).where(SemanticMetric.source_id == other_id))
            await db.commit()
        await forget_source(other_id)
