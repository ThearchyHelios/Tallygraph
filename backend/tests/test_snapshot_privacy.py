"""Fault injection is confined to a synthetic local artifact store."""
from datetime import timedelta
import json
import socket

import pytest
from sqlalchemy import event

from app.core.artifact_store import _path_of, content_hash
from app.data.engine import engines
from app.db import base
from app.db.models import Artifact
from app.monitoring import runtime_snapshot as snapshot
from tests.fakes import auth_env
from tests.test_snapshot_sampling import NOW, PATH, artifact, observation, samples, watch  # noqa: F401

LIMIT = 4 * 1024 * 1024


def _raw(session, i, data, *, size=None):
    digest = content_hash(data)
    p = _path_of(digest)
    p.parent.mkdir(exist_ok=True, parents=True)
    p.write_bytes(data)
    session.add(Artifact(id=digest, run_id=f"raw{i}", kind="diagnosis_report",
                         created_at=NOW - timedelta(seconds=i), size=len(data) if size is None else size))
    return p


async def test_actual_bytes_limit_corrupt_files_and_structure_faults_are_independent(samples):
    ok = b'{"status":"completed"}'
    _raw(samples, 0, ok.ljust(LIMIT), size=1)
    _raw(samples, 1, ok.ljust(LIMIT + 1), size=1)
    _raw(samples, 2, ok, size=LIMIT + 1)
    _raw(samples, 3, b'{"status":"failed","status":"completed"}')
    _raw(samples, 4, b'{"status":"completed","field":NaN}')
    _raw(samples, 5, b'{"status":"completed","field":1e9999}')
    _raw(samples, 6, b'{"status":"completed","investigation":[]}')
    _raw(samples, 7, b'{"field":' + b'[' * 1500 + b']' * 1500 + b'}')
    _raw(samples, 8, b'["internal"]')
    _raw(samples, 9, b'{"status":}x')
    _raw(samples, 10, b'\xff')
    _raw(samples, 11, b'{"status":"missing"}').unlink()
    _raw(samples, 12, b'{"status":"other"}').write_bytes(b'{}')
    _raw(samples, 13, b'{"status":"failed"}')
    await samples.commit()
    reports = (await snapshot.runtime_snapshot(samples, 1))["recent_reports"]
    assert [r["status"] for r in reports] == ["completed", "size_limit", "size_limit", *(["unreadable"] * 10), "failed"]


async def test_no_follow_of_symlink_even_for_correct_content(samples, tmp_path):
    raw = b'{"status":"completed","source":"REMOTE_PATH_CANARY"}'
    path = _raw(samples, 0, raw)
    other = tmp_path / "other.json"
    other.write_bytes(raw)
    path.unlink()
    path.symlink_to(other)
    await samples.commit()
    assert (await snapshot.runtime_snapshot(samples, 1))["recent_reports"] == [{"status": "unreadable"}]


async def test_no_network_no_customer_queries_no_writes_or_untrusted_strings(samples, monkeypatch, caplog):
    marker = "SITE_DO_NOT_DISCLOSE"
    w = watch()
    w.last_error = marker + "_SERVER cannot connect with credentials"
    w.state = marker[:18]
    samples.add(w)
    await samples.flush()
    samples.add(observation(1, gate_status=marker + "_GATE", last_error=marker + "_ERROR",
                            trigger_kind=marker + "_T", metric_value=43215.1234567,
                            quality_summary={"source": marker + "_SOURCE", marker + "_KEY": "internal"}))
    digest = artifact(samples, marker + "_RUN", NOW, **{
        marker + "_UNKNOWN": marker + "_SECRET", "status": marker + "_STATUS",
        "ai_runtime": {"model": marker + "_MODEL", "is_real_llm": "yes"},
        "investigation": {"planner_mode": marker + "_PLANNER"},
        "factor_decomposition": {"status": marker + "_FACTOR", "closure_verified": "YES"},
        "conclusions": {"evidenced_associations": [{"kind": "enriched_event", "event_type": marker + "_EVENT"}]},
        "summary_markdown": marker + "_NARRATIVE", "sql": marker + "_SQL",
    })
    await samples.commit()

    def prohibited(*args, **kwargs):
        pytest.fail("unexpected remote operation")

    monkeypatch.setattr(socket.socket, "connect", prohibited)
    monkeypatch.setattr(engines, "get", prohibited)
    commands = []

    def audit(conn, cursor, statement, *unused):
        commands.append(statement.partition(" ")[0].strip().upper())

    event.listen(base.engine.sync_engine, "before_cursor_execute", audit)
    caplog.clear()
    try:
        async with auth_env.client() as client:
            response = await client.get(PATH)
        assert response.status_code == 200
        doc = response.json()
        assert doc["current"]["watches"] == {"other": 1}
        assert doc["observations"]["gate"] == {"other": 1}
        assert doc["recent_reports"][0]["planner"] == "other"
        assert doc["recent_reports"][0]["real_model"] is False
        for hidden in (marker, digest, marker[:18], "43215.1234567", "o000001", str(_path_of(digest))):
            assert hidden not in json.dumps(doc) and hidden not in caplog.text
        assert commands and set(commands) == {"SELECT"}
    finally:
        event.remove(base.engine.sync_engine, "before_cursor_execute", audit)


async def test_nesting_limit_counts_structure_only(samples):
    artifact(samples, "quoted", NOW, status="completed", title='[[[\\"}}}' * 230)
    await samples.commit()
    assert (await snapshot.runtime_snapshot(samples, 7))["recent_reports"][0]["status"] == "completed"
