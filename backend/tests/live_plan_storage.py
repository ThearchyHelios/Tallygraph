"""Exercise the configured disposable application DB, including PostgreSQL. Run alone."""
import os

from httpx import ASGITransport, AsyncClient

from app.db.base import engine
from app.main import app
from tests.test_attribution_plans import PATH, api, prepare
from tests.test_plan_trials import action
from tests.test_plan_versions import publish
from tests.test_plan_worker import watch, pin, observe


async def test_plan_storage_with_separate_workbook_source():
    assert engine.dialect.name == ("postgresql" if os.getenv("AGENTLAB_TEST_DATABASE_URL") else "sqlite")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        key, draft = await prepare(client, "配送件数", "sum", "件")
        monitor = await watch(client, key)
        plan = await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
        path = PATH + "/" + plan["id"]
        original = await pin(client, await publish(client, path, plan), monitor)
        edited = await api(client, "PUT", path, json={"expected_revision": original["revision"],
                           "draft": dict(draft, title="干线调整后复盘")})
        latest = await publish(client, path, edited)
        report = await observe(client, monitor["id"])
        result = await api(client, "GET", PATH + "/by-report/" + report["diagnosis_run_id"])
        link, = result["plans"]
        assert link["status"] == "passed" and link["version"] == 1
        assert latest["active_version"] == 2 and link["title"] == draft["title"]
        restored = await action(client, path, latest, "rollback", version=1, reason="恢复旧流程")
        assert restored["active_version"] == 3 and restored["bindings"] == original["bindings"]
        assert restored["runs"][0]["id"] == link["run_id"]
