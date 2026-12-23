"""Business plan acceptance when labels, permissions or source records change."""
import pytest
from sqlalchemy import select

from app.api import deps
from app.data.request_budget import SourceRequestLimitExceeded, source_request_guard
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.monitoring.plan_engine import validate_plan
from tests.test_attribution_plans import prepare
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_engine import retail, run
from tests.test_watch_context import watch_source  # noqa: F401


async def metric(session, key):
    return await session.scalar(select(SemanticMetric).where(SemanticMetric.key == key))


async def test_skipping_a_branch_still_checks_its_bindings_without_reading_it(iso_env):
    session, client, _ = iso_env
    total, orders, average = await retail(session, client)
    formula = dict(id="test", label="检查订单与均价", kind="formula", operands=[orders, average],
                   operation="product", condition="rise")
    evidence = dict(id="check", label="成交增加", kind="hypothesis", evidence_key=orders, condition="rise")
    counter = []

    def record(debit):
        if debit:
            counter.append(True)

    with source_request_guard(record):
        result = await run(session, total, [formula, evidence])
    assert result["status"] == "passed" and list(result["evidence"]) == [total]
    assert all(item["status"] == "skipped" for item in result["results"])
    reads = len(counter)
    counter.clear()
    with source_request_guard(record):
        await run(session, total, [dict(id="a", label="人工复核", kind="investigation")])
    assert reads == len(counter) > 0
    counter.clear()
    group = dict(id="stores", kind="dimension", label="看区域", dimension="region")
    with source_request_guard(record):
        shared = await run(session, total, [group, dict(group, id="stores_again", condition="drop")])
    assert shared["status"] == "passed" and len(counter) == reads + 2
    counter.clear()

    async def refuse(node):
        with source_request_guard(record):
            errors = await validate_plan(session, metric_key=total, draft={"title": "核对", "nodes": [node]},
                                         principal=deps.current_principal())
            blocked = await run(session, total, [node])
        assert errors and blocked["status"] == "blocked", blocked
        assert "evidence" not in blocked and not counter

    measure = await metric(session, orders)
    source = await session.get(DataSource, measure.source_id)
    for field, bad in [("status", "disabled"), ("source_id", "unrelated"),
                       ("date_column", ""), ("date_column", "invalid_day"), ("default_time_grain", "day")]:
        before = getattr(measure, field)
        setattr(measure, field, bad)
        await session.commit()
        await refuse(formula)
        await refuse(evidence)
        setattr(measure, field, before)
    sql_field = "sql_template" if measure.calc_mode == "sql_template" else "sql_expression"
    original = getattr(measure, sql_field)
    assert "visitor" in original
    setattr(measure, sql_field, original.replace("visitor", "unknown_field"))
    await session.commit()
    await refuse(formula)
    await refuse(evidence)
    setattr(measure, sql_field, original)
    source.options = {**source.options, "mask_columns": ["visitor"]}
    await session.commit()
    await refuse(evidence)
    await refuse(formula)


async def test_business_steps_follow_a_reachable_measure(iso_env):
    session, client, _ = iso_env
    key, orders, average = await retail(session, client)
    parent = dict(id="h", kind="hypothesis", label="订单下降", evidence_key=orders)
    child = dict(id="d", kind="dimension", label="分区域", dimension="region", metric_key=average)
    for nodes in [[child], [parent, dict(child, parent_id="h")], [dict(parent, evidence_key=key)]]:
        assert (await run(session, key, nodes))["status"] == "blocked"
    valid = await run(session, key, [parent, dict(child, metric_key=orders, parent_id="h")])
    assert valid["status"] == "passed" and valid["results"][1]["metric_key"] == orders


async def test_two_branches_with_the_same_name_keep_their_distinct_parents(iso_env):
    session, client, _ = iso_env
    key, _ = await prepare(client, "门店营业额", "sum", "元")
    nodes = [dict(id="branches", kind="dimension", label="按门店查", dimension="branch")]
    result = await run(session, key, nodes)
    assert result["status"] == "passed", result
    groups, = result["results"]
    assert groups["closure_verified"]
    assert [(row["scope"], row["contribution"]) for row in groups["slices"]] == [
        ({"region": "B", "branch": "X"}, -8), ({"region": "A", "branch": "X"}, 0),
    ]
    single = await run(session, key, nodes, scope={"region": "B"})
    assert len(single["results"][0]["slices"]) == 1 and single["base_value"] == 24
    for scope in [{"branch": "X"}, {"unknown": "A"}, {"region": "Z"}, {"region": ["A"]}]:
        result = await run(session, key, [dict(id="c", kind="investigation", label="检查经理反馈")], scope=scope)
        assert result["status"] == "blocked" and not result["base_value"], result


async def test_preexisting_distinct_count_never_adds_shared_customers_twice(iso_env):
    session, client, _ = iso_env
    key, draft = await prepare(client)
    source_id = (await metric(session, key)).source_id
    manual = SemanticMetric(key="active_accounts", name="旧版订阅活跃人数", source_id=source_id,
                            table_name="rows_table", unit="人", sql_expression="COUNT(DISTINCT visitor)",
                            date_column="biz_date", default_time_grain="month",
                            dimensions=[dict(key="region", column="region", label="区域")])
    session.add(manual)
    await session.commit()
    result = await run(session, manual.key, draft["nodes"])
    assert result["status"] == "passed", result
    details = result["results"][0]
    assert (result["base_value"], result["target_value"]) == (2, 3)
    assert sum(item["target_value"] for item in details["slices"]) == 4
    assert not details["closure_verified"] and all(item["contribution"] is None for item in details["slices"])


async def test_principal_and_source_budget_apply_to_totals_and_slices(iso_env, monkeypatch):
    session, client, _ = iso_env
    key, draft = await prepare(client, "营业额", "sum", "元")
    previous = deps.current_principal()
    source = await session.get(DataSource, (await metric(session, key)).source_id)
    source.options = {**source.options, "rls_policies": [
        dict(table="rows_table", column="region", enforce_all=True, user_map={"east": ["A"], "west": ["B"]})
    ]}
    await session.commit()
    for name, region, amount in [("east", "A", 24), ("west", "B", 16)]:
        actor = deps.Principal(mode="local", username=name, role="builder", verified=True)
        checked = await run(session, key, draft["nodes"], principal=actor)
        assert checked["status"] == "passed" and checked["target_value"] == amount, checked
        assert [row["member"] for row in checked["results"][0]["slices"]] == [region]
        assert deps.current_principal() == previous

    def refuse(_):
        raise SourceRequestLimitExceeded("limit")

    with source_request_guard(refuse):
        exhausted = await run(session, key, draft["nodes"], principal=actor)
    assert exhausted["status"] == "blocked" and "预算" in exhausted["issues"][0]
    monkeypatch.setattr(deps, "auth_mode", lambda: "local")
    denied = deps.Principal(mode="local", username="no_grants", role="user", verified=True)
    for actor in [denied, None]:
        rejected = await run(session, key, draft["nodes"], principal=actor)
        assert rejected["status"] == "blocked" and "evidence" not in rejected
        assert "无权" in rejected["issues"][0] and deps.current_principal() == previous


async def test_report_must_match_both_periods_and_the_exact_monitoring_scope(iso_env):
    session, client, _ = iso_env
    key, draft = await prepare(client, "客服评分", "weighted_average", "分")
    report = await execute_metric_diagnosis(session, DiagnosisRequest(
        metric_key=key, base_period="2026-04", target_period="2026-05", mode="diagnose",
        principal=deps.current_principal(),
    ))
    assert report["status"] == "completed"
    matched = await run(session, key, draft["nodes"], report=report)
    assert matched["status"] == "passed", matched
    for mismatch in [dict(status="failed"), dict(metric_version=0), dict(time_grain="day"), dict(unit="元"),
                     dict(scope={"region": "A"}), dict(base_period="2026-03"), dict(definition_hash="old"),
                     dict(target_value=8), dict(trust_level="blocked_missing")]:
        result = await run(session, key, draft["nodes"], report={**report, **mismatch})
        assert result["status"] == "blocked" and not result["results"], result


async def test_existing_confirmed_factor_scope_is_respected(watch_source):
    session, _, _, key = watch_source
    nodes = [dict(id="f", kind="formula", label="效率组成", operation="product",
                  operands=["cs_mfg_yield", "cs_mfg_output_rate"])]
    result = await run(session, key, nodes, base_period="2026-11-23", target_period="2026-11-30",
                       scope={"factory_code": "F01", "line_code": "L01"})
    assert result["status"] == "passed", result
    assert result["results"][0]["closure_verified"]
    excluded = await run(session, key, nodes, base_period="2026-11-23", target_period="2026-11-30",
                         scope={"factory_code": "F01", "line_code": "L03"})
    assert excluded["status"] == "blocked" and "核验范围" in excluded["issues"][0], excluded


@pytest.mark.parametrize("title,kind,unit", [("服务评分", "weighted_average", "分"), ("订阅月活", "distinct_count", "人")])
async def test_repair_invalid_binding_from_business_editor(iso_env, title, kind, unit):
    from tests.test_attribution_plans import PATH, api, prepare

    _, client, _ = iso_env
    key, draft = await prepare(client, title, kind, unit)
    draft["nodes"][0]["dimension"] = "missing"
    plan = await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    assert plan["issues"] and "SQL" not in str(plan["issues"])
    draft["nodes"][0]["dimension"] = "region"
    fixed = await api(client, "PUT", PATH + "/" + plan["id"], json={"expected_revision": 1, "draft": draft})
    assert not fixed["issues"]
