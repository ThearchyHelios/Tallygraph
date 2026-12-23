"""Validate every supplied ledger period, including a late error and a changed receipt."""
import pytest

from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _team, _ok, _catalog, _request
from tests.test_definition_rules import _trial
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def _next(expected):
    return dict(date_from="2026-12-21", date_to="2026-12-21", expected_value=expected)


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_preview_publish_and_undo_cover_every_period(iso_env, scene):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    before, after, later = (1, 2, 1) if scene[0] == "subscriptions" else (53, 853, 71)
    async with _team(session, "caliber_owner") as (reader, reviewer, builder, *_):
        target = dict(datasource_ids=[sid], ref=(await _catalog(builder, sid))["metric"]["ref"])
        draft = dict(changes={"population": "all"}, reason="用两个独立的日汇总核对", trial=_trial(after))
        bad = await _request(builder, target, "preview", **draft, samples=[_next(later+1)])
        assert bad.status_code == 422 and "第 2" in bad.text and "台账" in bad.text
        duplicate = await _request(builder, target, "preview", **draft, samples=[draft["trial"]])
        assert duplicate.status_code == 422 and "重复" in duplicate.text
        draft["samples"] = [_next(later)]
        assert (await _request(reviewer, target, "preview", **draft)).status_code == 403
        review = await _ok(builder, target, "preview", **draft)
        evidence = review["trial"]["samples"]
        assert len(evidence) == 1 and evidence[0]["previous_value"] == evidence[0]["new_value"] == later
        changed = dict(draft, samples=[], receipt=review["receipt"])
        assert (await _request(builder, target, "publish", **changed)).status_code == 409
        assert not (await _ok(builder, target))["history"]
        target["ref"] = (await _ok(builder, target, "publish", **draft, receipt=review["receipt"]))["ref"]
        record, = (await _ok(builder, target))["history"]
        assert record["trial"]["samples"] == evidence
        assert "samples" not in (await _request(reader, target)).text
        undo = dict(reason="恢复每日有效记录", restore_id=record["id"], trial=_trial(before), samples=[_next(later)])
        undo_review = await _ok(builder, target, "preview", **undo)
        assert undo_review["trial"]["samples"] == evidence
        target["ref"] = (await _ok(builder, target, "publish", **undo, receipt=undo_review["receipt"]))["ref"]
        assert (await _ok(builder, target))["current"]["edition"] == "3"
