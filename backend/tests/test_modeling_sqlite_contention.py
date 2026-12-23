"""Replay modeling writes against a real WAL database with a competing writer."""
from __future__ import annotations

from contextlib import closing, contextmanager
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event

from app.core.config import settings
from app.db import base
from app.db.safety import assert_sqlite_path_owned_for_test
from app.main import app
from tests import appdb


pytestmark = pytest.mark.sqlite_only


@pytest.fixture
async def workspace(tmp_path):
    async with appdb.isolated_sqlite_app_db(tmp_path):
        assert appdb.query("PRAGMA journal_mode") == [("wal",)]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/api/modeling/workspaces", json={"name": "生产指标"})
            assert created.status_code == 201, created.text
            yield client, created.json()


def _writer():
    assert_sqlite_path_owned_for_test(settings.db_path)
    return closing(sqlite3.connect(settings.db_path, timeout=0))


@contextmanager
def _competing_commit(workspace_id, sql_prefix):
    """Invalidate the request's first read snapshot immediately before its write.

    sqlite3 legacy mode doesn't start transactions on SELECT. Pin the snapshot
    explicitly to make the race deterministic, without mocking the DB error.
    """
    engine = base.engine.sync_engine
    attempted = blocked = False
    errors = []
    update = "UPDATE modeling_workspaces SET description = '并发保存' WHERE id = ?"

    def before_write(conn, cursor, statement, parameters, context, executemany):
        nonlocal attempted, blocked
        if attempted or not statement.startswith(sql_prefix):
            return
        attempted = True
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN DEFERRED")
        conn.exec_driver_sql("SELECT id FROM modeling_workspaces").all()
        with _writer() as other:
            try:
                other.execute(update, (workspace_id,))
                other.commit()
            except sqlite3.OperationalError as exc:
                # A writer that reserved the lock before reading is also safe.
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                blocked = True

    def capture_error(context):
        errors.append(getattr(context.original_exception, "sqlite_errorcode", None))

    event.listen(engine, "before_cursor_execute", before_write)
    event.listen(engine, "handle_error", capture_error)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", before_write)
        event.remove(engine, "handle_error", capture_error)
    assert attempted, sql_prefix
    if blocked:
        appdb.execute((update, (workspace_id,)))
    else:
        assert errors == [sqlite3.SQLITE_BUSY_SNAPSHOT]


@pytest.fixture
async def factory(workspace):
    client, ws = workspace
    url = f"/api/modeling/workspaces/{ws['id']}"
    data = await client.get("/api/modeling/samples/mfg_teep_pack/download/data_xlsx")
    imported = await client.post(
        "/api/datasources/upload", files={"file": ("factory.xlsx", data.raise_for_status().content)},
        data={"name": "factory"},
    )
    assert imported.status_code == 201, imported.text
    return client, ws, url, imported.json()["source"]["id"]


async def test_attach_source_during_competing_commit(factory):
    client, ws, url, source_id = factory
    with _competing_commit(ws["id"], "UPDATE modeling_workspaces"):
        result = await client.patch(url, json={"source_ids": [source_id]})
    assert result.status_code == 200, result.text
    saved = (await client.get(url)).raise_for_status().json()
    assert saved["source_ids"] == [source_id]
    assert saved["revision"] == ws["revision"] + 1
    assert saved["description"] == "并发保存"


@pytest.fixture
async def spec_upload(factory):
    client, ws, url, source_id = factory
    assert (await client.patch(url, json={"source_ids": [source_id]})).status_code == 200
    spec = await client.get("/api/modeling/samples/mfg_teep_pack/download/spec_docx")
    return client, ws, url, {"file": ("spec.docx", spec.raise_for_status().content)}


async def test_upload_document_during_competing_commit(spec_upload):
    client, ws, url, files = spec_upload
    with _competing_commit(ws["id"], "INSERT INTO modeling_source_docs"):
        result = await client.post(f"{url}/documents/upload", files=files)
    assert result.status_code == 201, result.text
    saved = (await client.get(url)).raise_for_status().json()
    [doc] = saved["documents"]
    assert doc["id"] == result.json()["document"]["id"]
    assert doc["attachment_id"]
    again = await client.post(f"{url}/documents/upload", files=files)
    assert again.status_code == 201 and again.json()["deduplicated"] is True
    assert again.json()["document"]["id"] == doc["id"]
    attachments = appdb.query("SELECT id FROM artifacts WHERE kind = 'entity_doc_attachment'")
    assert attachments == [(doc["attachment_id"],)]
    assert saved["description"] == "并发保存"


async def test_answer_question_during_competing_commit(spec_upload):
    client, ws, url, files = spec_upload
    assert (await client.post(f"{url}/documents/upload", files=files)).status_code == 201
    analysis = await client.post(f"{url}/analyze")
    assert analysis.status_code == 200, analysis.text
    question = next(q for q in analysis.json()["questions"] if q["question_key"] == "cross_day_shift_attribution")
    resolve_url = f"{url}/questions/{question['id']}/resolve"
    answer = {"expected_revision": question["revision"], "action": "answer", "selected_option": "shift_start_date"}
    with _competing_commit(ws["id"], "UPDATE modeling_questions"):
        result = await client.post(resolve_url, json=answer)
    assert result.status_code == 200, result.text
    assert (await client.post(resolve_url, json=answer)).status_code == 409
    saved = (await client.get(url)).raise_for_status().json()
    current = next(q for q in saved["questions"] if q["id"] == question["id"])
    assert current["status"] == "answered"
    assert current["selected_option"] == answer["selected_option"]
    assert current["revision"] == question["revision"] + 1
    assert [entry["action"] for entry in current["audit_log"]] == ["answer"]
    assert saved["description"] == "并发保存"


@pytest.mark.parametrize("release", [True, False], ids=["temporary", "exhausted"])
async def test_workspace_write_busy_retry_and_recovery(workspace, release):
    client, ws = workspace
    url = f"/api/modeling/workspaces/{ws['id']}"
    payload = {"draft_checkpoint": {"draft_note": "交班前确认"}}
    engine = base.engine.sync_engine
    busy_count = 0

    def short_timeout(connection, *args):
        with closing(connection.cursor()) as cursor:
            cursor.execute("PRAGMA busy_timeout=5")

    def on_error(context):
        nonlocal busy_count
        if getattr(context.original_exception, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
            busy_count += 1
            if release:
                writer.commit()

    with _writer() as writer:
        writer.execute("UPDATE modeling_workspaces SET description = '排队保存' WHERE id = ?", (ws["id"],))
        event.listen(engine, "checkout", short_timeout)
        event.listen(engine, "handle_error", on_error)
        try:
            result = await client.patch(url, json=payload)
        finally:
            event.remove(engine, "checkout", short_timeout)
            event.remove(engine, "handle_error", on_error)
        assert busy_count >= 1
        if not release:
            assert result.status_code == 503, result.text
            assert result.json()["code"] == "modeling_database_busy"
            assert busy_count > 1
            writer.commit()
            assert (await client.get(url)).raise_for_status().json()["revision"] == ws["revision"]
            result = await client.patch(url, json=payload)
        assert result.status_code == 200, result.text
    saved = (await client.get(url)).raise_for_status().json()
    assert saved["description"] == "排队保存"
    assert saved["revision"] == ws["revision"] + 1
    assert saved["last_analysis_summary"]["draft_checkpoint"]["draft_note"] == "交班前确认"
