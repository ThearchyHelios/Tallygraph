"""The named measures in one question must remain independently verifiable."""
from dataclasses import replace

import pytest
from sqlalchemy import select

from app.chat import clarification, meaning
from app.db.models_metrics import SemanticMetric
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401

NAMES = {"retail": ("有效收款总额", "付款客户数"), "support": ("结案总量", "服务客户数"),
         "subscriptions": ("会员人数", "订阅收入")}


async def setup_metrics(env, scene):
    session, client, _ = env
    sid, _ = await prepare_guide(env, scene)
    primary, other = NAMES[scene[0]]
    initial = await session.scalar(select(SemanticMetric).where(SemanticMetric.key == "eligible_total"))
    initial.aliases = [primary]
    await session.commit()
    revenue = scene[0] == "subscriptions"
    result = await client.post("/api/semantic-metrics", json=dict(
        name=other, key="other_total", unit="元" if revenue else "人", source_id=sid, table_name="facts",
        sql_expression="SUM(amount)" if revenue else "COUNT(DISTINCT visitor)", date_column="biz_day",
        filter_sql="eligible = 1", description=other, status="enabled",
    ))
    assert result.status_code == 201, result.text
    return sid, primary, other


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_set_uses_exact_members_and_rechecks_on_reply(iso_env, scene):
    session, _, _ = iso_env
    sid, first, other = await setup_metrics(iso_env, scene)
    from app.chat.metric_set import resolve

    question = f"2026年12月20日{first}和{other}分别是多少？"
    def subject(q):
        return clarification.Subject(q, meaning.question_period(q, meaning.business_day()))
    s, scope, error = await resolve(session, subject(question), [sid], None)
    assert not error and scope["grain"] == "total"
    assert [m["metric_key"] for m in scope["metrics"]] == ["eligible_total", "other_total"]
    assert meaning.member_scope(scope, "wrong") is None
    assert meaning.member_scope(scope, "eligible_total")["metric_name"] == scene[1]
    assert meaning.checked_sql("anything", None, {}, scope)[1]
    assert (await resolve(session, subject(question.replace("和", "和北区的")), [sid], None))[2]
    assert (await resolve(session, subject(question.replace(first, scene[1])), [sid], None))[2]
    assert (await resolve(session, subject(question.replace(first, "内部草案")), [sid], None))[2]
    pending, _, _ = await resolve(session, subject(f"{first}和{other}分别是多少？"), [sid], None)
    assert pending.period.options
    amended = clarification.reply(pending.dump(), "2026年12月20日", meaning.business_day())
    assert amended.members == s.members
    assert (await resolve(session, amended, [sid], None))[1]["start"] == "2026-12-20"
    from app.chat.intent_reply import Prior, _compose, _spoken_term
    from app.chat.period import resolve_period

    source_metrics = [await session.get(SemanticMetric, key) for key, _ in s.members]
    terms = tuple(_spoken_term(m, question) for m in source_metrics)
    assert terms == (first, other)
    prior = Prior(s, {}, {}, {}, source_metrics[0], "turn", {}, terms=terms)
    edited = _compose(prior, replace(resolve_period("2026年12月21日", meaning.business_day()), grain="total"), {}, None)
    revised, scope, issue = await resolve(session, edited, [sid], None)
    assert not issue and revised.members == s.members and scope["start"] == scope["end"] == "2026-12-21"
    original = clarification.Subject.load(s.dump())
    assert (await resolve(session, replace(original, members=original.members[:1]), [sid], None))[2]
    row = await session.scalar(select(SemanticMetric).where(SemanticMetric.key == "other_total"))
    row.version += 1
    await session.flush()
    assert (await resolve(session, original, [sid], None))[2]
    row.status = "disabled"
    await session.flush()
    assert (await resolve(session, subject(question), [sid], None))[2]


def test_only_the_complete_group_can_show_numbers(monkeypatch):
    from app.chat import direct_evidence as evidence

    measures = [dict(metric_name=name, metric_version=2, metric_id=key, metric_key=key, unit=unit)
                for name, key, unit in [("实收", "amount", "元"), ("人数", "buyers", "人")]]
    scope = dict(start="2026-12-20", end="2026-12-20", grain="total", metrics=measures)
    snapshots = {"Q" + str(i): {"columns": ["value"], "rows": [[i * 5]], meaning.OPTION: {**scope, **item}}
                 for i, item in enumerate(measures, 1)}
    catalog = {k: dict(kind="query", artifact=k, columns=["value"]) for k in snapshots}
    monkeypatch.setattr(evidence, "load_artifact", snapshots.__getitem__)
    answer = evidence.period_answer(scope, catalog, {})
    assert "实收" in answer and "人数" in answer and answer.count("[[v:") == 2
    masked = evidence.period_answer(scope, catalog, {"Q1": ["value"]})
    assert "受权限保护" in masked and masked.count("[[v:") == 1
    assert "[[v:" not in evidence.period_answer(scope, {"Q2": catalog["Q2"]}, {})
    for key, change in (("metric_version", 5), ("start", "2026-01-01"), ("metric_id", "other")):
        old = snapshots["Q2"][meaning.OPTION][key]
        snapshots["Q2"][meaning.OPTION][key] = change
        assert "[[v:" not in evidence.period_answer(scope, catalog, {})
        snapshots["Q2"][meaning.OPTION][key] = old
