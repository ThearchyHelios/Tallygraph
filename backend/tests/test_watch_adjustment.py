"""Only requested, literal changes can reach a watch draft for explicit review."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, update

from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from app.monitoring import watch_adjustment as adjustments
from app.monitoring.ai_runtime import parse_nl_watch_draft
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401

SETTINGS = {
    "grain": "week", "schedule": {"cron": "10 7 * * 3"}, "baseline": {"kind": "previous_period"},
    "rule": {"direction": "both", "change_unit": "pp", "drop_pp": 2, "rise_pp": 7},
    "notifications": [{"id": "private-channel"}],
}


def options(text, config=SETTINGS, unit="%"):
    return {item["field"]: item["value"] for item in adjustments.candidates(text, config, unit)}


def test_weekday_direction_and_recovery_have_independent_evidence():
    assert options("检查时间改到下午三点半，连续两周触发，恢复要连续三期，下降阈值改为5个百分点，上升改为8个百分点") == {
        "cron": "30 15 * * 3", "consecutive": 2, "recover_periods": 3, "threshold": 5, "upper": 8,
    }
    assert options("检查改为09:05，恢复阈值改为1.5个百分点") == {"cron": "5 9 * * 3", "recover_threshold": 1.5}
    limits = {"baseline": {"kind": "fixed_threshold"}, "rule": {"op": "outside"}}
    assert options("上限改为100人", limits, "人") == {"upper": 100}
    assert options("阈值改成4分", {"baseline": {"kind": "fixed_threshold"}}, "分") == {"threshold": 4}


@pytest.mark.parametrize("text", [
    "连续两天", "连续31期", "连续2期，连续3期", "连续三期或者四期", "不要改到早上9点", "改到25:30", "每天上午9点",
    "星期一早上8点", "下降阈值改成3%", "下降5人", "阈值设为3个百分点", "降低一些", "连续3.5期",
])
def test_mismatches_and_ambiguous_values_do_not_become_changes(text):
    assert not options(text)


class Model:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        assert "private-channel" not in str(messages)
        assert "10 7 * * 3" not in str(messages)
        return SimpleNamespace(content=self.response)


async def test_length_limited_advice_cannot_pass_as_a_complete_object(iso_env):
    session, _, _ = iso_env

    class Truncated:
        async def ainvoke(self, messages):
            return SimpleNamespace(
                content=json.dumps({"name": "不完整的建议", "selected": [0], "unclear": False}),
                response_metadata={"finish_reason": "length"},
            )

    draft = await parse_nl_watch_draft(session, prompt="按月对比不同会员数", injected_model=Truncated())
    assert draft["parser_source"] == "deterministic_parser"
    assert draft["model_meta"]["fallback_reason"] == "truncated"
    assert draft["name"] != "不完整的建议"
    adjustment = await adjustments.suggest_adjustments(
        session, prompt="改为早上九点检查", config=SETTINGS, unit="%", injected_model=Truncated(),
    )
    assert adjustment["source"] == "unavailable" and not adjustment["changes"]


@pytest.mark.parametrize("response", [
    "bad", '{"selected":[-1],"unclear":false}', '{"selected":[true],"unclear":false}',
    '{"selected":[0,0],"unclear":false}', '{"selected":[5],"unclear":false}', '{"selected":[0]}',
])
async def test_bad_model_output_never_changes_configuration(response):
    result = await adjustments.suggest_adjustments(
        None, prompt="改为上午9点检查", config=SETTINGS, unit="%", injected_model=Model(response),
    )
    assert result["changes"] == [] and result["source"] == "unavailable"


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_business_user_can_review_only_own_current_watch_without_writing(iso_env, scene, monkeypatch):
    session, _, _ = iso_env
    sid, _, _ = await setup_metrics(iso_env, scene)
    model = Model(json.dumps({"selected": [0], "unclear": False}))

    async def resolve(*args, **kwargs):
        return await real_resolve(None, injected_model=model)

    real_resolve = adjustments.resolve_monitoring_llm
    monkeypatch.setattr(adjustments, "resolve_monitoring_llm", resolve)
    async with _team(session, "domain_owner") as (reader, other, _, _, _):
        config = dict(metric_key="eligible_total", scope={}, explicit_all_scope=True,
                      baseline={"kind": "previous_period"}, rule={"threshold_delta": 1},
                      schedule={"cron": "10 7 * * 3"})
        result = await reader.post("/api/monitoring/watches", json=dict(
            name="业务提醒", metric_key=config["metric_key"], draft_config=config,
        ))
        assert result.status_code == 201, result.text
        watch = result.json()
        path = "/api/monitoring/watches/" + watch["id"]
        before = (await reader.get(path)).json()
        async def current_refs():
            entries = (await reader.post("/api/chat/definitions", json={"datasource_ids": [sid]})).json()
            refs = {}
            for item in entries["items"]:
                if item["kind"] == "metric":
                    info = await reader.get("/api/monitoring/metrics/definition?ref=" + item["ref"])
                    refs[info.json()["metric_key"]] = item["ref"]
            return refs

        refs = await current_refs()
        request = {"expected_revision": watch["revision"], "prompt": "改为上午9点检查，其他不变",
                   "definition_ref": refs["eligible_total"]}
        assert (await other.post(path + "/suggest", json=request)).status_code == 403
        mismatch = dict(request, definition_ref=refs["other_total"])
        assert (await reader.post(path + "/suggest", json=mismatch)).status_code == 409
        wrong = dict(config, metric_key="other_total", definition_ref=refs["other_total"])
        patch = dict(expected_revision=watch["revision"], draft_config=wrong)
        assert (await reader.patch(path, json=patch)).status_code == 409
        assert (await reader.post(path + "/validate", json={"config": wrong})).status_code == 409
        stale = dict(request, expected_revision=watch["revision"] + 1)
        assert (await reader.post(path + "/suggest", json=stale)).status_code == 409
        assert model.calls == 0
        answer = await reader.post(path + "/suggest", json=request)
        assert answer.status_code == 200, answer.text
        assert answer.json()["changes"] == [dict(field="cron", value="0 9 * * 3", evidence="改为上午9点检查")]
        assert answer.json()["model_meta"]["is_real_llm"] is False
        assert (await reader.get(path)).json() == before
        assert model.calls == 1

        async def publish_during_inference(*args):
            await session.execute(update(SemanticMetric).where(SemanticMetric.key == "eligible_total")
                                  .values(version=SemanticMetric.version + 1))
            await session.commit()
            return SimpleNamespace(content=model.response)

        model.ainvoke = publish_during_inference
        assert (await reader.post(path + "/suggest", json=request)).status_code == 409
        request["definition_ref"] = (await current_refs())["eligible_total"]
        assert request["definition_ref"] != refs["eligible_total"]

        async def revoke_during_inference(*args):
            await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
            await session.commit()
            return SimpleNamespace(content=model.response)

        model.ainvoke = revoke_during_inference
        assert (await reader.post(path + "/suggest", json=request)).status_code == 403
        assert (await reader.post(path + "/suggest", json=request)).status_code == 403
