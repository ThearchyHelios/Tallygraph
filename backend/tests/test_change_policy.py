"""Preview the business effect and reject a confirmation when usage changes in place."""
import pytest

from app.semantics.changes import policy
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _request, _team
from tests.test_definition_periods import _next, _trial
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_watch_version_binding import _save


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_confirmation_covers_each_watch_revision_not_only_its_count(iso_env, scene):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (reader, _, client, *_):
        target = dict(datasource_ids=[sid], ref=(await _catalog(client, sid))["metric"]["ref"])
        path = await _save(client, target["ref"])
        draft = dict(changes={"owner": "值班组"}, reason="更换复核负责人")
        review = await _ok(client, target, "preview", **draft)
        assert review["change_policy"]["kinds"] == ["owner"]
        assert not review["change_policy"]["recalculates"]
        assert review["impact"]["watches"] == 1
        previous = (await client.get(path)).json()
        changed = await client.post(path + "/state", json=dict(expected_revision=previous["revision"], state="paused"))
        assert changed.is_success
        stale = await _request(client, target, "publish", **draft, receipt=review["receipt"])
        assert stale.status_code == 409
        fresh = await _ok(client, target, "preview", **draft)
        assert fresh["impact"] == review["impact"] and fresh["receipt"] != review["receipt"]
        assert "dependency_ref" not in fresh and "related" not in fresh["impact"]
        assert [row["id"] for row in fresh["related"]["watches"]] == [path.split("/")[-1]]
        assert fresh["related"]["watches"][0]["state"] == "paused"
        item = await _ok(client, target, "publish", **draft, receipt=fresh["receipt"])
        target.update(ref=item["ref"])
        saved = (await _ok(client, target))["history"][0]
        assert saved["change_policy"] == fresh["change_policy"]
        full, later = (2, 1) if scene[0] == "subscriptions" else (853, 71)
        calculation = await _ok(client, target, "preview", changes={"population": "all"}, reason="比较全部记录",
                                trial=_trial(full), samples=[_next(later)])
        assert calculation["change_policy"]["kinds"] == ["population"]
        assert calculation["change_policy"]["recalculates"]
        assert (await client.get(path)).json()["state"] == "paused"
        restricted = await _ok(reader, target, "preview", changes={"definition": "供核对时使用"}, reason="补充用途")
        assert restricted["impact"] == {"scope": "restricted"}
        assert "dependency_ref" not in restricted and "related" not in restricted


def test_compound_changes_keep_every_independent_effect():
    result = policy(["date_column", "default_time_grain", "source_id", "sql_template", "valid_filter_sql", "owner"])
    assert set(result["kinds"]) == {"source", "population", "calculation", "calendar", "grain", "owner"}
    assert result["recalculates"]
