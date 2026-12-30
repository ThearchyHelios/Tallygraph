"""V4 through host releases, real read-only SQLite probes and HTTP replay."""
from __future__ import annotations

import inspect
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import AsyncExitStack, closing
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.data import engine, table_versions, tally_readonly
from app.db.base import new_id
from app.db.models import DataSource, User
from app.db.models_tally import (
    TallyAction, TallyAmendmentProposal, TallyDependencyEdge, TallyEvent, TallyHead,
    TallyMaterial, TallyRecord,
)
from app.tally.contracts import Refusal, digest
from app.tally.host import access, actions, agent, learn_completeness, learning, records, reports, service
from app.tally.host.investigate_agent import DualModelInvestigationClient
from app.tally.v2_contracts import INVESTIGATION_EDITION_V4, ExecutionRequestV2, KnowledgeDiffPreview
from tests import test_tally_p2_host_bitemporal_ui as phase2
from tests import test_tally_p3_host_api_ui as phase3
from tests import test_tally_p4_investigate_agent as autonomous

ROOT = "v2/investigations/v4"
START, END, KNOWN = "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-02T02:00:00Z"
TABLE = "private_log"
EMBEDDED_STATUSES = ("hit_BCount", "hit_bcount", "reviewHit_B", "reviewhit_b", "reviewHitB",
                     "hit-BCount", "openCheck", "isOpen", "状态OPEN待确认", "OPEN订单", "status_OpEn",
                     "状态OPENCount", "isOPEN订单")


def approved_graph(*args, **kwargs):
    # Fixture for an explicitly C09 + report approved graph. The default Phase 2
    # compiler grants neither. Apply before review, never edit a sealed release.
    graph = compile_graph(*args, **kwargs)
    graph.binding.uses.extend(["investigation", "report"])
    graph.policy.allowed.append("C09")
    return graph


compile_graph = learn_completeness.graph_for


def test_empty_identifier_suffix_does_not_disable_catalog_screening():
    names = {"   ", "\u3000", "audit.", "schema.RawEventLog", "EventCodeKey"}
    access.check_investigation_labels(names, ["Scope narrowed"])
    for label in ("RawEventLog", "RawEventLogCount", "perEventCodeKey"):
        with pytest.raises(Refusal) as denied:
            access.check_investigation_labels(names, [label])
        assert denied.value.code == "private_label"


def _write_status_history():
    """Run in the archived e569b6a1 host, including its own fixture and seal implementation."""
    import aiosqlite
    from tests.test_tally_p4_host_api_ui import InvestigationHost, ROOT

    class Writer(InvestigationHost):
        async def emit(self):
            await self.post("v2/mechanisms", template_id="independent", name="Scope narrowed",
                            applicable_metric_kinds=["amount"], preconditions=["同一对象"],
                            discriminating_predictions=["对应事件"], failure_conditions=["条件不满足"])
            for status in ("P", "1", "01", "Closed."):
                body = self.request_v4()
                body["bindings"]["log_B"]["refute_statuses"] = [status]
                body["hypotheses"][0]["proposition"] = "Check unit-01 on 2026-01-09."
                await self.post(ROOT, **body)
            await self.s.commit()
            async with self.s.bind.connect() as conn, aiosqlite.connect("history.db") as dest:
                raw = await conn.get_raw_connection()
                await raw.driver_connection.backup(dest)

    Writer("emit").debug()  # Removes the business databases before replay.


@pytest.fixture
def status_history(tmp_path):
    archive = tmp_path / "writer.tar"
    subprocess.run(["git", "archive", "-o", str(archive), "e569b6a1", "backend/app", "backend/tests",
                    "packages/harness/src"], cwd=Path(__file__).resolve().parents[2], check=True)
    with tarfile.open(archive) as files:
        files.extractall(tmp_path, filter="data")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "AGENTLAB_SECRET_KEY") if k in os.environ}
    env.update(PYTHONPATH=os.pathsep.join(["backend", "packages/harness/src"]),
               AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_DATA_DIR=str(tmp_path / "data"))
    script = inspect.getsource(_write_status_history) + "\n_write_status_history()"
    subprocess.run([sys.executable, "-B", "-c", script], env=env, cwd=tmp_path, check=True, timeout=120)
    return tmp_path / "history.db"


async def test_archived_short_status_replay_and_exact_template_denials(status_history, monkeypatch):
    from tests.test_tally_p3_e2e_integration import api_client, offline

    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    db = create_async_engine(f"sqlite+aiosqlite:///{status_history}")
    async with AsyncExitStack() as stack:
        stack.push_async_callback(db.dispose)
        session = await stack.enter_async_context(async_sessionmaker(db, expire_on_commit=False)())
        rows = (await session.scalars(select(TallyRecord).where(TallyRecord.kind == "investigation"))).all()
        assert len(rows) == 4
        actor = await access.resolve_person(session, uid=rows[0].actor_id)
        stack.enter_context(offline(session))
        client = await stack.enter_async_context(api_client(session, actor))
        for row in rows:
            path = f"investigations/v4/{row.id}"
            assert (await client.get(path)).status_code == 200
            replay = await client.post(path + "/verify")
            assert replay.status_code == 200 and replay.json()["verified"] and replay.json()["scope"] == "offline"
        template = dict(applicable_metric_kinds=["amount"], preconditions=["同一对象"],
                        discriminating_predictions=["对应事件"], failure_conditions=["条件不满足"])
        for i, status in enumerate(("P", "1", "01", "Closed.")):
            data = dict(template, template_id=f"exact{i}", name=status)
            denied = await client.post("mechanisms", json=data)
            assert denied.status_code == 422 and denied.json()["code"] == "private_label"
        safe = dict(template, template_id="fresh", name="Review P_A for unit-01 on 2026-01-09")
        assert (await client.post("mechanisms", json=safe)).status_code == 200
        for params in ({}, dict(metric_kind="amount", active_preconditions=template["preconditions"])):
            items = (await client.get("mechanisms", params=params)).raise_for_status().json()["templates"]
            assert {item["template_id"] for item in items} == {"independent", "fresh"}


class InvestigationHost(phase2.PhaseTwoFixture):
    async def asyncSetUp(self):
        # A physical table named "b" would independently block the control label "Exhibit B".
        publish = table_versions.publish_upload

        async def fixture_upload(session, source, raw, filename):
            return await publish(session, source, raw, "fixture_" + filename)

        with patch.object(table_versions, "publish_upload", fixture_upload):
            await super().asyncSetUp()
        self.enterContext(patch.object(learn_completeness, "graph_for", approved_graph))
        await self.setup_sources(immutable=True)
        self.release = await self.publish(phase2.proposal(), readers=[self.actor.username])
        self.immutable = False
        choice, = await self.database(f"""
            CREATE TABLE {TABLE}(private_event TEXT, private_subject TEXT, private_state TEXT,
                private_start TEXT, private_end TEXT, private_seen TEXT, private_unused TEXT);
            INSERT INTO {TABLE} VALUES
              ('hidden-event','unit-1','hit_B','{START}','{END}','{END}','other'),
              ('late-event','unit-1','hit_A','{START}','{END}','2026-01-03T00:00:00Z','other');
        """, [TABLE])
        source = await self.s.get(DataSource, choice.source_id)
        schema = deepcopy(source.schema_cache)
        schema["tables"][TABLE]["watermark_utc"] = KNOWN
        source.schema_cache = schema
        await self.s.commit()
        self.source_id = choice.source_id
        _, self.client = await self.api_client(self.actor)

    def request_v4(self, *, defect=False, **changes):
        bindings = {f"log_{key}": dict(
            binding_id=f"log_{key}", source_id=self.source_id, table=TABLE, source_origin_id="private_origin",
            event_id_column="private_event", subject_column="private_subject", status_column="private_state",
            event_start_column="private_start", event_end_column="private_end", known_at_column="private_seen",
            obligation_attested=True, visibility_attested=True, detection_capability_attested=True,
            support_statuses=["hit_" + key], late_minutes=60,
        ) for key in "AB"}
        rid = self.release.row.id
        window = dict(subject="unit-1", window_start=START, window_end=END)
        items = autonomous.proposals()["hypotheses"]
        for h in items:
            h.update(subject=window["subject"], metric_release_id=rid)
            h["predictions"][0].update(**window, hypothesis_id=h["hypothesis_id"])
        if defect:
            items[1].update(origin="definition_defect", is_definition_defect=True)
        return dict(key=new_id(), release_id=rid, **window, known_at=KNOWN, hypotheses=items,
                    bindings=bindings) | changes

    async def post(self, path, **body):
        response = await self.client.post(path, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def masked(self, data):
        text = json.dumps(data)
        for secret in ["private_", self.source_id, "hidden-event", "coordinate", "statement_digest",
                       "source_id", "source_origin_id", "SELECT ", "log_binding_id", "proposed_patch"]:
            assert secret not in text, secret

    async def test_redirect_meter_material_idempotence_and_offline_replay(self):
        request = self.request_v4()
        result = await self.post(ROOT, **request)
        uid, plan = result["id"], result["investigation"]
        self.masked(result)
        assert plan["edition"] == INVESTIGATION_EDITION_V4 and plan["stopping_reason"] == "confirmed"
        redirect, = plan["redirects"]
        assert redirect["trigger_evidence_direction"] == "refuted" and redirect["at_round"] == 1
        assert redirect["trigger_coverage_proof_id"] == plan["probes"][0]["coverage_proof"]["proof_id"]
        assert [h["status"] for h in plan["hypotheses"]] == ["refuted", "supported"]
        row = await self.s.get(TallyRecord, uid)
        material = await self.s.get(TallyMaterial, uid)
        action = await self.s.get(TallyAction, row.action_id)
        assert row.kind == "investigation" and row.body["method_manifest"]["edition"] == INVESTIGATION_EDITION_V4
        assert "hidden-event" not in json.dumps(row.body) and "hidden-event" in json.dumps(material.content["events"])
        assert action.consumed["queries"] == action.consumed["rows"] == plan["consumed"]["queries_used"] == 2
        assert await self.s.scalar(select(TallyDependencyEdge.id).where(
            TallyDependencyEdge.upstream_kind == "release", TallyDependencyEdge.upstream_id == row.release_id,
            TallyDependencyEdge.downstream_kind == "investigation", TallyDependencyEdge.downstream_id == uid))
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("business DB opened")), \
                patch.object(engine, "stream_tally_query", side_effect=AssertionError("business query")):
            assert await self.post(ROOT, **request) == result
            for path in (ROOT, "records"):
                assert (await self.client.get(f"{path}/{uid}")).json() == result
                assert (await self.post(f"{path}/{uid}/verify"))["verified"]
            with self.assertRaises(Refusal) as conflict:
                await self.post(ROOT, **dict(request, subject="other"))
            assert conflict.exception.status == 409

    async def scoped_release(self):
        pipeline = phase2.unified.UnifiedPipeline
        with patch.object(learn_completeness, "graph_for", compile_graph):
            await pipeline.source(self, "L2")
            text = "按时间汇总各区域的数值。"
            raw = dict(name="汇总值", unit="个", axes={"private_region": "区域"},
                       fact=dict(table="T1", day="private_day", keys=["private_key"]),
                       variants=[dict(meaning="数值合计", quote=text, left=dict(op="sum", field="private_amount"))])
            study = await learning.begin_manual(self.s, self.actor, learning.ManualStudy(
                sources=self.choices, materials=text, proposal=raw, zone="UTC"))
            self.release = await pipeline.publish(self, study, "L2")
        return raw

    async def test_scoped_release_uses_standard_grants_and_revision_sources(self):
        raw = await self.scoped_release()
        result = await self.post(ROOT, **self.request_v4(defect=True))
        assert (await self.post(f"{ROOT}/{result['id']}/verify"))["verified"]
        pid = result["investigation"]["amendment_proposals"][0]["proposal_id"]
        diff = await self.post(f"v2/amendments/{pid}/preview-diff")
        submitted = await self.post(f"v2/amendments/{pid}/submit", approved=True, diff_digest=diff["diff_digest"])
        study = await learning.study(self.s, self.actor, submitted["linked_study_id"])
        assert set(study.state["tables"]) == {"T1", "T2"}
        assert study.state["base"]["name"] == raw["name"]
        assert study.state["amendment"]["preview"] == diff

    async def test_autonomous_via_consented_provider_and_offline_model_steps(self):
        consent = dict(provider=self.provider.id, approved=True, destination=agent.destination(self.provider))
        call = self.request_v4(hypotheses=[], consent=consent,
                               anomaly=dict(metric_name="指标", subject="unit-1", window_start=START,
                                            window_end=END, delta=-5))
        runner, requests = autonomous.gateway(autonomous.proposals(), autonomous.SELECT_A, autonomous.SELECT_B)
        with patch.object(DualModelInvestigationClient, "from_provider", return_value=runner.client):
            result = await self.post(ROOT, **call)
        assert len(requests) == result["investigation"]["consumed"]["model_calls_used"] == 3
        assert len(result["investigation"]["redirects"]) == 1
        assert (await self.post(f"{ROOT}/{result['id']}/verify"))["verified"]
        self.masked(result)

    async def test_open_coverage_and_truncation(self):
        q = self.request_v4(rounds=1)
        q["bindings"]["log_A"]["visibility_attested"] = False
        plan = (await self.post(ROOT, **q))["investigation"]
        assert not plan["redirects"] and plan["hypotheses"][0]["predictions"][0]["direction"] == "unobserved"
        assert plan["probes"][0]["coverage_proof"]["gaps"]
        short = await self.post(ROOT, **self.request_v4(budget={"max_rows": 1}, known_at=phase2.AFTER))
        proof = short["investigation"]["probes"][0]["coverage_proof"]
        assert proof["truncated"] and not proof["absent_refutation_allowed"]
        assert (await self.post(f"{ROOT}/{short['id']}/verify"))["verified"]

    async def test_advance_partition_late_evidence_and_restatement_are_distinct(self):
        rid = self.release.row.id
        q = ExecutionRequestV2(release_id=rid, period=phase2.WINDOW, as_of=phase2.AFTER)
        anchor = await service.execute_v2(self.s, self.actor, q, key=new_id(),
                                          plan_id=(await service.plan_v2(self.s, self.actor, q))["plan_id"])
        first = await self.post(ROOT, **self.request_v4(anchor_record_id=anchor["id"], rounds=1))
        prior = await self.s.get(TallyRecord, first["id"])
        original = deepcopy(prior.body)
        next_step = f"{ROOT}/{first['id']}/advance"
        key = new_id()
        result = await self.post(next_step, key=key)
        assert await self.post(next_step, key=key) == result
        assert result["investigation"]["stopping_reason"] == "confirmed"
        with self.assertRaises(Refusal):
            await self.post(next_step, key=new_id())

        async def advance(record, kind, mode, probe_id=None, **extra):
            base = anchor["id"] if kind == "same_version_partition_completion" else record["id"]
            material = dict(update_id=new_id(), base_release_id=rid, base_record_id=base,
                            target_release_id=rid, preserves_prior_comparison=True, triggers_recomputation=mode,
                            kind=kind, summary="复核新增材料") | extra
            data = await self.post(f"{ROOT}/{record['id']}/advance", key=new_id(), material_update=material,
                                   probe_id=probe_id)
            assert (await self.post(f"{ROOT}/{data['id']}/verify"))["verified"]
            row = await self.s.get(TallyRecord, data["id"])
            assert row.body["comparison_digest"] == original["comparison_digest"]
            return data

        with patch.object(tally_readonly, "batch", side_effect=AssertionError("partition opened logs")):
            partition = await advance(result, "same_version_partition_completion", "partition_only")
            assert partition["investigation"]["consumed"] == result["investigation"]["consumed"]
            with self.assertRaises(Refusal):
                await advance(partition, "late_arriving_evidence", "hypothesis_update_only",
                              prior_known_at=KNOWN, new_known_at=phase2.AFTER, probe_id="unknown")
        late = await advance(partition, "late_arriving_evidence", "hypothesis_update_only",
                             prior_known_at=KNOWN, new_known_at=phase2.AFTER,
                             probe_id=result["investigation"]["probes"][0]["probe_id"])
        assert late["investigation"]["hypotheses"][0]["status"] == "conflicted"
        assert late["investigation"]["probes"][0] == result["investigation"]["probes"][0]
        with self.assertRaises(Refusal):
            await advance(late, "late_arriving_evidence", "hypothesis_update_only",
                          prior_known_at=KNOWN, new_known_at=phase2.AFTER)
        current = await self.publish(phase2.proposal(rule=True), self.release)
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("restatement opened logs")):
            with self.assertRaises(Refusal):
                await advance(late, "cross_version_restatement", "full_restatement", prior_known_at=KNOWN,
                              new_known_at=START, target_release_id=current.row.id, preserves_prior_comparison=False)
            cross = await advance(late, "cross_version_restatement", "full_restatement",
                                  target_release_id=current.row.id, preserves_prior_comparison=False)
            assert cross["investigation"]["hypotheses"] == late["investigation"]["hypotheses"]
            assert len(cross["investigation"]["material_updates"]) == 3
            assert (await self.post(f"{ROOT}/{first['id']}/verify"))["verified"]
        assert prior.body == original

    async def test_selective_pause_diff_submit_rechecks_head_and_leaves_originals_immutable(self):
        a, b = [await self.post(ROOT, **self.request_v4()) for _ in range(2)]
        first, second = a["id"], b["id"]
        issue = reports.Issue(points=[first], key=new_id())
        report = await reports.issue(self.s, self.actor, issue)
        preserved = await reports.issue(self.s, self.actor, reports.Issue(points=[second], key=new_id()))
        delivery = reports.Delivery(channel="export")
        exported = await reports.deliver(self.s, self.actor, report, delivery)
        self.masked(exported)
        payload = exported["report"]["panels"][0]["claims"][0]["payload"]
        assert payload["support"] == payload["contradict"] == 1 and payload["assessment"] == "supported"
        assert payload["start"] == a["investigation"]["window_start"] and payload["limit"]
        defect = await self.post(ROOT, **self.request_v4(
            defect=True, affected_record_ids=[first], preserved_record_ids=[second],
            proposed_patch={"name": "建议名称", "binding": {"basis": "private_unused"}}))
        self.masked(defect)
        plan = defect["investigation"]
        assert plan["stopping_reason"] == "definition_amendment_required"
        pause, = plan["claim_pauses"]
        assert pause["affected_record_ids"] == [first] and pause["preserved_record_ids"] == [second]
        proposal, = plan["amendment_proposals"]
        pid = proposal["proposal_id"]
        path = f"v2/amendments/{pid}"
        listing = (await self.client.get("v2/amendments")).json()
        self.masked(listing)
        assert listing["amendments"][0]["proposal_id"] == pid
        for item in [issue, issue.model_copy(update={"key": new_id()})]:
            with self.assertRaises(Refusal) as denied:
                await reports.issue(self.s, self.actor, item)
            assert denied.exception.code == "claim_paused"
        with self.assertRaises(Refusal):
            await reports.deliver(self.s, self.actor, report, delivery)
        before = KnowledgeDiffPreview.model_validate(await self.post(path + "/preview-diff"))
        assert not before.has_conflicts
        changed = phase2.proposal(rule=True)
        changed["name"] = "本地名称"
        current = await self.publish(changed, self.release, readers=[self.actor.username])
        preview = KnowledgeDiffPreview.model_validate(await self.post(path + "/preview-diff"))
        assert preview.has_conflicts and "rule_layers" in preview.local_exceptions_preserved
        assert preview.invalidated_record_ids == [first] and preview.preserved_record_ids == [second]
        for approved, checksum in [(False, preview.diff_digest), (True, before.diff_digest)]:
            with self.assertRaises(Refusal):
                await self.post(path + "/submit", approved=approved, diff_digest=checksum)
        submitted = await self.post(path + "/submit", approved=True, diff_digest=preview.diff_digest)
        assert submitted["status"] == "submitted_to_study"
        study = await learning.study(self.s, self.actor, submitted["linked_study_id"])
        assert study.state["amendment"]["proposal"]["proposal_id"] == pid and study.state["previous"] == current.row.id
        assert (await self.s.get(TallyHead, current.row.family)).release_id == current.row.id
        invalid = list(await self.s.scalars(select(TallyDependencyEdge).where(
            TallyDependencyEdge.relation == "invalidates")))
        assert {e.downstream_id for e in invalid} == {first}
        assert {e.upstream_id for e in invalid} == {pause["pause_id"], pid}
        for record in (a, b, defect):
            assert (await self.s.get(TallyRecord, record["id"])).fingerprint == record["fingerprint"]
            assert (await self.post(f"{ROOT}/{record['id']}/verify"))["verified"]
        assert (await reports.verify(self.s, self.actor, preserved))["verified"]
        assert (await self.s.get(TallyAmendmentProposal, pid)).status == "submitted_to_study"

    async def test_preserved_points_can_issue_and_deliver_after_submission(self):
        a, b = [await self.post(ROOT, **self.request_v4()) for _ in range(2)]
        defect = await self.post(ROOT, **self.request_v4(
            defect=True, affected_record_ids=[a["id"]], preserved_record_ids=[b["id"]]))
        pid = defect["investigation"]["amendment_proposals"][0]["proposal_id"]
        preview = await self.post(f"v2/amendments/{pid}/preview-diff")
        await self.post(f"v2/amendments/{pid}/submit", approved=True, diff_digest=preview["diff_digest"])
        report = await reports.issue(self.s, self.actor, reports.Issue(points=[b["id"]], key=new_id()))
        assert (await reports.deliver(self.s, self.actor, report, reports.Delivery()))["delivery"]
        assert (await self.client.get(f"records/{b['id']}")).json() == b
        assert (await reports.verify(self.s, self.actor, report))["verified"]

    async def test_replay_rejects_broken_seals_event_lists_receipts_and_pauses(self):
        result = await self.post(ROOT, **self.request_v4())
        uid = result["id"]
        row = await self.s.get(TallyRecord, uid)
        body = deepcopy(row.body)
        for path in [("redirects", 0, "redirect_digest"), ("probes", 0, "coverage_proof", "proof_digest"),
                     ("probes", 1, "support_count"), ("envelope_digest",)]:
            modified = deepcopy(body)
            target = modified["investigation"]
            for k in path[:-1]:
                target = target[k]
            target[path[-1]] = 99 if path[-1] == "support_count" else "0" * 64
            await self.s.execute(update(TallyRecord).where(TallyRecord.id == uid).values(
                body=modified, fingerprint=digest(modified)))
            with self.assertRaises(Refusal) as denied:
                await self.post(f"{ROOT}/{uid}/verify")
            assert denied.exception.status == 409
        await self.s.execute(update(TallyRecord).where(TallyRecord.id == uid).values(body=body, fingerprint=digest(body)))
        material = await self.s.get(TallyMaterial, uid)
        raw = deepcopy(material.content)
        altered = deepcopy(raw)
        next(iter(altered["events"].values()))[0]["role"] = "refute"
        material.content = altered
        await self.s.commit()
        with self.assertRaises(Refusal) as refused:
            await self.post(f"{ROOT}/{uid}/verify")
        assert refused.exception.status == 409
        material.content = raw
        await self.s.commit()
        assert (await self.post(f"{ROOT}/{uid}/verify"))["verified"]
        defect = await self.post(ROOT, **self.request_v4(defect=True, affected_record_ids=[uid]))
        event = await self.s.scalar(select(TallyEvent).where(
            TallyEvent.kind == "claim_paused", TallyEvent.subject_id == uid))
        event.details = {"cause": "altered"}
        await self.s.commit()
        with self.assertRaises(Refusal) as refused:
            await self.post(f"{ROOT}/{defect['id']}/verify")
        assert refused.exception.status == 409

    async def test_template_matching_and_reader_masking(self):
        template = dict(template_id="paired", name="双向验证", applicable_metric_kinds=["ratio"],
                        preconditions=["时间一致", "对象一致"], discriminating_predictions=["出现对应事件"],
                        failure_conditions=["观察到相反事件"], approved_at=KNOWN, approved_by="not-the-actor")
        path = "v2/mechanisms"
        for field in ["never_default_conclusion", "sanitized_no_client_facts"]:
            assert (await self.client.post(path, json=template | {field: False})).status_code == 422
        for label in ["private_unused", "prefixPrivateAmountSuffix", "SELECT x FROM t"]:
            with self.assertRaises(Refusal):
                await self.post(path, **dict(template, name=label))
        signed = await self.post(path, **template)
        assert signed["approved_by"] == self.actor.user_id
        params = dict(metric_kind="ratio", active_preconditions=["对象一致"])
        assert not (await self.client.get(path, params=params)).json()["templates"]
        params["active_preconditions"].append("时间一致")
        items = (await self.client.get(path, params=params)).json()["templates"]
        assert [t["template_id"] for t in items] == ["paired"]
        assert items[0]["never_default_conclusion"] and items[0]["sanitized_no_client_facts"]
        assert "approved_by" not in items[0]
        q = self.request_v4(metric_kind="ratio", active_preconditions=["对象一致"])
        q["hypotheses"][0].update(origin="mechanism_template", mechanism_template_id="paired",
                                  required_prerequisites=template["preconditions"])
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("unmatched template")):
            with self.assertRaises(Refusal):
                await self.post(ROOT, **q)
        q.update(key=new_id(), active_preconditions=template["preconditions"])
        matched = await self.post(ROOT, **q)
        assert matched["investigation"]["hypotheses"][0]["status"] == "refuted"
        public = {k: v for k, v in template.items() if not k.startswith("approved_")}
        with self.assertRaises(Refusal):
            await self.post(path, **dict(public, template_id="copy", name="unit-1",
                                        origin_investigation_id=matched["id"]))
        assert (await self.post(path, **dict(public, template_id="fresh")))["approved_by"] == self.actor.user_id
        result = await self.post(ROOT, **self.request_v4(defect=True, proposed_patch={"private_unused": "secret"}))
        proposal = result["investigation"]["amendment_proposals"][0]["proposal_id"]
        user = await self.s.get(User, self.actor.user_id)
        user.role = "user"
        await self.s.commit()
        reader = await access.resolve_person(self.s, uid=user.id)
        _, self.client = await self.api_client(reader)
        self.masked((await self.client.get(f"{ROOT}/{result['id']}")).raise_for_status().json())
        self.masked((await self.client.get("v2/amendments")).raise_for_status().json())
        diff = await self.post(f"v2/amendments/{proposal}/preview-diff")
        self.masked(diff)
        assert KnowledgeDiffPreview.model_validate(diff).changes
        with self.assertRaises(Refusal):
            await self.post(path, **dict(template, template_id="other"))
        with self.assertRaises(Refusal):
            await self.post(ROOT, **self.request_v4())

    async def test_unlinked_templates_screen_every_investigation_even_for_a_separate_reader(self):
        from app.main import tally_refusal

        path = "v2/mechanisms"
        origin = await self.post(ROOT, **self.request_v4())
        material = (await self.s.get(TallyMaterial, origin["id"])).content
        event = next(iter(material["events"].values()))[0]
        tokens = [event["event_id"], event["source_origin_id"], event["coordinate"][0],
                  origin["investigation"]["subject"], "log_A", event["source_id"], TABLE, "private_event",
                  self.release.row.id, origin["id"]]
        template = dict(applicable_metric_kinds=["ratio"], preconditions=["时间一致"],
                        discriminating_predictions=["出现对应事件"], failure_conditions=["观察到相反事件"])
        author = User(username="template-builder", role="builder", kind="person")
        user = User(username="template-reader", role="user", kind="person")
        self.s.add_all([author, user])
        await self.s.commit()
        builder_app, builder = await self.api_client(await access.resolve_person(self.s, uid=author.id))
        reader_app, reader = await self.api_client(await access.resolve_person(self.s, uid=user.id))
        for app in (builder_app, reader_app):
            app.add_exception_handler(Refusal, tally_refusal)
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("business DB opened")), \
                patch.object(engine, "stream_tally_query", side_effect=AssertionError("business query")):
            for client in (builder, reader):
                assert (await client.get(f"{ROOT}/{origin['id']}")).status_code == 404
            for i, token in enumerate(tokens):
                with self.subTest(token=token):
                    response = await builder.post(path, json=dict(template, template_id=f"unsafe{i}", name=token))
                    assert response.status_code == 422 and response.json()["code"] == "private_label"
            safe = dict(template, template_id="independent", name="配对检查")
            assert (await builder.post(path, json=dict(safe, origin_investigation_id=origin["id"]))).status_code == 404
            assert (await builder.post(path, json=safe)).status_code == 200
            # Simulate unlinked templates approved before the workspace-wide screen.
            with patch("app.tally.host.amendments._check_template"):
                for i, token in enumerate(tokens[:5]):
                    await self.post(path, **template, template_id=f"legacy{i}", name=token)
            for params in ({}, dict(metric_kind="ratio", active_preconditions=template["preconditions"])):
                items = (await reader.get(path, params=params)).raise_for_status().json()["templates"]
                assert [item["template_id"] for item in items] == ["independent"]
                assert all(token not in json.dumps(items) for token in tokens)

    async def test_unlinked_templates_hide_observed_and_binding_only_statuses(self):
        from app.main import tally_refusal

        source = await self.s.get(DataSource, self.source_id)
        neutral = "CobaltLineQuarantine846"
        with closing(sqlite3.connect(source.database)) as db, db:
            db.execute(f"INSERT INTO {TABLE} VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("neutral-event", "unit-1", neutral, START, END, END, "other"))
        request = self.request_v4()
        binding = request["bindings"]["log_B"]
        binding.update(refute_statuses=["RestrictedReversal928", "Closed."], window_statuses=["ReservedWindow", "OPEN"],
                       response_statuses=["ReservedResponse"])
        tokens = ["hidden-event", "hit_B", neutral, "hit_A", "RestrictedReversal928", "ReservedWindow",
                  "ReservedResponse", "review_hit_B", "review_hit-B", "review_hidden_event",
                  "case_CobaltLineQuarantine846", "caseCobaltLineQuarantine846",
                  "qa_RestrictedReversal928", "qaRestrictedReversal928", "status_OPEN", "review_Closed.",
                  "casecobaltlinequarantine846", "qarestrictedreversal928", "reviewhiddenevent", *EMBEDDED_STATUSES]
        path = "v2/mechanisms"
        template = dict(applicable_metric_kinds=["amount"], preconditions=["同一对象"],
                        discriminating_predictions=["对应事件"], failure_conditions=["条件不满足"])
        # Previously approved templates can collide with a newly sealed investigation.
        for i, name in enumerate(tokens):
            await self.post(path, **template, template_id=f"prior{i}", name=name)
        origin = await self.post(ROOT, **request)
        assert (await self.post(f"{ROOT}/{origin['id']}/verify"))["verified"]
        material = (await self.s.get(TallyMaterial, origin["id"])).content
        observed = {e["status"] for group in material["events"].values() for e in group}
        assert observed == {"hit_B", neutral}
        user = User(username="unrelated-reader", role="user", kind="person")
        self.s.add(user)
        await self.s.commit()
        app, writer = await self.api_client(self.actor)
        app.add_exception_handler(Refusal, tally_refusal)
        reader_app, reader = await self.api_client(await access.resolve_person(self.s, uid=user.id))
        reader_app.add_exception_handler(Refusal, tally_refusal)
        assert (await reader.get(f"{ROOT}/{origin['id']}")).status_code == 404
        for i, name in enumerate(tokens):
            with self.subTest(name=name):
                response = await writer.post(path, json=dict(template, template_id=f"new{i}", name=name))
                assert response.status_code == 422 and response.json()["code"] == "private_label"
        await self.post(path, **template, template_id="independent", name="独立检查")
        await self.post(path, **template, template_id="scope", name="Scope narrowed")
        await self.post(path, **template, template_id="exhibit", name="Exhibit B")
        for params in ({}, dict(metric_kind="amount", active_preconditions=template["preconditions"])):
            items = (await reader.get(path, params=params)).raise_for_status().json()["templates"]
            assert {item["template_id"] for item in items} == {"independent", "scope", "exhibit"}

    async def test_dotted_status_keeps_unrelated_templates_and_investigation_readable(self):
        from app.main import tally_refusal

        path = "v2/mechanisms"
        template = dict(applicable_metric_kinds=["amount"], preconditions=["同一对象"],
                        discriminating_predictions=["对应事件"], failure_conditions=["条件不满足"])
        await self.post(path, **template, template_id="prior", name="Scope narrowed")
        source = await self.s.get(DataSource, self.source_id)
        with closing(sqlite3.connect(source.database)) as db, db:
            db.execute(f"INSERT INTO {TABLE} VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("observed-event", "unit-1", "OPEN", START, END, END, "other"))
        request = self.request_v4()
        request["bindings"]["log_B"].update(refute_statuses=["Closed."], window_statuses=["OPEN"],
                                             response_statuses=["workflow.Review"])
        request["hypotheses"][0]["label"] = "Scope narrowed"
        result = await self.post(ROOT, **request)
        uid = result["id"]
        stored = (await self.s.get(TallyMaterial, uid)).content
        assert any(e["status"] == "OPEN" for group in stored["events"].values() for e in group)
        app, client = await self.api_client(self.actor)
        app.add_exception_handler(Refusal, tally_refusal)
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("business DB opened")):
            assert (await client.get(f"{ROOT}/{uid}")).raise_for_status().json() == result
            assert (await client.post(f"{ROOT}/{uid}/verify")).raise_for_status().json()["verified"]
            await self.post(path, **template, template_id="fresh", name="Review reopened")
            for params in ({}, dict(metric_kind="amount", active_preconditions=template["preconditions"])):
                items = (await client.get(path, params=params)).raise_for_status().json()["templates"]
                assert {item["name"] for item in items} == {"Scope narrowed", "Review reopened"}
            for i, name in enumerate(("Closed.", "Check closed. now", "workflow.Review", "OPEN", "State ＯＰＥＮ!",
                                      "hit_B", "hidden-event")):
                with self.subTest(name=name):
                    response = await client.post(path, json=dict(template, template_id=f"unsafe{i}", name=name))
                    assert response.status_code == 422 and response.json()["code"] == "private_label"
            for name in ("State OPEN", "State Closed.", *EMBEDDED_STATUSES):
                with self.subTest(label=name):
                    request["hypotheses"][0]["label"] = name
                    response = await client.post(ROOT, json=dict(request, key=new_id()))
                    assert response.status_code == 422 and response.json()["code"] == "private_label"

    async def test_expired_template_origin_leaves_independent_matches_usable_after_maintenance(self):
        path = "v2/mechanisms"
        origin = await self.post(ROOT, **self.request_v4())
        template = dict(preconditions=["时间一致"], discriminating_predictions=["出现对应事件"],
                        failure_conditions=["观察到相反事件"])
        await self.post(path, **template, template_id="linked", name="配对检查", applicable_metric_kinds=["ratio"],
                        origin_investigation_id=origin["id"])
        await self.post(path, **template, template_id="standalone", name="独立检查",
                        applicable_metric_kinds=["count"])
        assert len((await self.client.get(path)).raise_for_status().json()["templates"]) == 2
        expiry = (await self.s.get(TallyRecord, origin["id"])).expires_at
        with patch.object(records, "utcnow", return_value=expiry):
            items = (await self.client.get(path)).raise_for_status().json()["templates"]
            assert [item["template_id"] for item in items] == ["standalone"]
        await self.s.commit()
        sessions = async_sessionmaker(self.s.bind, expire_on_commit=False)
        with patch.object(actions, "SessionLocal", sessions), patch.object(actions, "_last_cleanup", None):
            await actions.maintenance(expiry + timedelta(seconds=1))
        self.s = await self.enterAsyncContext(sessions())
        _, self.client = await self.api_client(self.actor)
        assert await self.s.get(TallyRecord, origin["id"]) is None
        assert await self.s.get(TallyMaterial, origin["id"]) is None
        params = dict(metric_kind="count", active_preconditions=template["preconditions"])
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("business DB opened")):
            for query in ({}, params, dict(params, metric_kind="ratio")):
                items = (await self.client.get(path, params=query)).raise_for_status().json()["templates"]
                expected = [] if query.get("metric_kind") == "ratio" else ["standalone"]
                assert [item["template_id"] for item in items] == expected
        q = self.request_v4(**params)
        q["hypotheses"][0].update(origin="mechanism_template", mechanism_template_id="standalone",
                                  required_prerequisites=template["preconditions"])
        investigation = await self.post(ROOT, **q)
        assert investigation["investigation"]["hypotheses"][0]["mechanism_template_id"] == "standalone"
        assert (await self.post(f"{ROOT}/{investigation['id']}/verify"))["verified"]

    async def test_transitive_label_and_source_admission(self):
        self.release = await phase3.PhaseThree.parent(self, [self.release])
        for name in ("private_amount", "testPrivateStaffLabel", "private_origin", self.source_id, "SELECT x FROM y"):
            q = self.request_v4()
            q["hypotheses"][0]["label"] = name
            with patch.object(tally_readonly, "batch", side_effect=AssertionError("unauthorized probe")):
                with self.assertRaises(Refusal) as denied:
                    await self.post(ROOT, **q)
                assert denied.exception.code == "private_label"
        source = await self.s.get(DataSource, self.source_id)
        source.readonly = False
        await self.s.commit()
        with self.assertRaises(Refusal):
            await self.post(ROOT, **self.request_v4())

    async def test_private_event_binding_and_compact_sql_are_never_public_text(self):
        self.release = await phase3.PhaseThree.parent(self, [self.release])
        origin = await self.post(ROOT, **self.request_v4())
        material = (await self.s.get(TallyMaterial, origin["id"])).content
        event = next(iter(material["events"].values()))[0]
        template = dict(applicable_metric_kinds=["ratio"], preconditions=["时间一致"],
                        discriminating_predictions=["出现对应事件"], failure_conditions=["观察到相反事件"],
                        origin_investigation_id=origin["id"])
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("business DB opened")):
            for i, token in enumerate([event["event_id"], event["source_origin_id"], event["coordinate"][0],
                                       event["source_id"], TABLE, "private_event", "SELECT(1)"]):
                with self.subTest(token=token), self.assertRaises(Refusal) as denied:
                    await self.post("v2/mechanisms", **template, template_id=f"unsafe{i}", name=token)
                assert denied.exception.code == "private_label"
            await self.post("v2/mechanisms", **template, template_id="clean", name="配对检查")
            self.masked((await self.client.get("v2/mechanisms")).raise_for_status().json())
            assert (await self.post(f"{ROOT}/{origin['id']}/verify"))["verified"]
        seed = self.request_v4()
        for field, value in [("label", "SELECT(1)"), ("proposition", "The hidden-event was recorded."),
                             ("label", "Check log_A"), ("proposition", "Check hit_B in the period."),
                             ("proposition", "Check " + event["coordinate"][0])]:
            q = dict(deepcopy(seed), key=new_id())
            q["hypotheses"][0][field] = value
            with self.subTest(field=field), self.assertRaises(Refusal) as denied:
                await self.post(ROOT, **q)
            assert denied.exception.code == "private_label"

        # Recreate the old catalog-only screen to exercise already sealed data.
        with patch.object(access, "investigation_identifiers", return_value=set()):
            seed["hypotheses"][0]["proposition"] = "The hidden-event was recorded."
            historical = await self.post(ROOT, **seed)
            await self.post("v2/mechanisms", **template, template_id="prior", name=event["event_id"])
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("reader opened a business DB")):
            for path in (f"{ROOT}/{historical['id']}", f"records/{historical['id']}"):
                with self.assertRaises(Refusal) as denied:
                    await self.client.get(path)
                assert denied.exception.code == "private_label"
            visible = (await self.client.get("v2/mechanisms")).raise_for_status().json()["templates"]
            assert [item["template_id"] for item in visible] == ["clean"]

    async def test_definition_defect_origin_requires_hold_before_formal_reporting(self):
        original = await self.post(ROOT, **self.request_v4())
        report = await reports.issue(self.s, self.actor, reports.Issue(points=[original["id"]], key=new_id()))
        request = self.request_v4(affected_record_ids=[original["id"]])
        seed = request["hypotheses"][1]
        seed.update(origin="definition_defect")
        seed.pop("is_definition_defect", None)
        result = await self.post(ROOT, **request)
        plan = result["investigation"]
        assert plan["stopping_reason"] == "definition_amendment_required"
        assert plan["hypotheses"][1]["is_definition_defect"] and plan["amendment_proposals"]
        assert plan["claim_pauses"][0]["affected_record_ids"] == [original["id"]]
        with self.assertRaises(Refusal) as paused:
            await reports.deliver(self.s, self.actor, report, reports.Delivery(channel="export"))
        assert paused.exception.code == "claim_paused"
        uid = await reports.issue(self.s, self.actor, reports.Issue(points=[result["id"]], key=new_id()))
        summary = (await self.s.get(TallyRecord, uid)).body["report"]
        assert summary["tier"] != "formal"
        assert summary["panels"][0]["claims"][0]["payload"]["assessment"] != "supported"
        seed["is_definition_defect"] = False
        with patch("app.tally.host.actions.reserve", side_effect=AssertionError("premature dispatch")):
            with self.assertRaises(Refusal) as refused:
                await self.post(ROOT, **dict(request, key=new_id()))
            assert refused.exception.status == 422

    async def test_pause_and_invalidation_preserve_per_record_operations(self):
        await self.scoped_release()
        q = service.Request(release_id=self.release.row.id, period=phase2.unified.BASE,
                            operations=["C01", "C02"], groups=list(self.release.d.program.roles))
        planned = await service.prepare(self.s, self.actor, q)
        rid = await service.execute(self.s, self.actor, q, plan_id=planned.plan["plan_id"], key=new_id())
        claims = (await self.s.get(TallyRecord, rid)).body["analysis"]["claims"]
        selected = next(c["id"] for c in claims if c["kind"] == "C02")
        other = await service.execute(self.s, self.actor, q, plan_id=planned.plan["plan_id"], key=new_id())
        second = (await self.s.get(TallyRecord, other)).body["analysis"]["claims"]
        total = next(c["id"] for c in second if c["kind"] == "C01")
        defect = await self.post(ROOT, **self.request_v4(
            defect=True, affected_record_ids=[rid, other], affected_claim_ids=[selected, total]))
        pid = defect["investigation"]["amendment_proposals"][0]["proposal_id"]
        path = f"v2/amendments/{pid}"
        for kind in ("claim_paused", "claim_invalidated"):
            if kind == "claim_invalidated":
                preview = await self.post(path + "/preview-diff")
                await self.post(path + "/submit", approved=True, diff_digest=preview["diff_digest"])
            item = (await self.client.get(f"records/{rid}")).raise_for_status().json()
            assert item["validity"]["remaining"] == ["C01"] and item["validity"]["invalidated"] == ["C02"]
            graph = await records.load(self.s, self.actor, rid)
            await records.ensure_usable(self.s, graph, {"C01"})
            with self.assertRaises(Refusal):
                await records.ensure_usable(self.s, graph, {"C02"})
            event = await self.s.scalar(select(TallyEvent).where(
                TallyEvent.subject_id == rid, TallyEvent.kind == kind))
            assert event.details["operations"] == ["C02"]
            dependent = await self.s.scalar(select(TallyEvent).where(
                TallyEvent.subject_id == other, TallyEvent.kind == kind))
            assert dependent.details["operations"] == ["C01", "C02"]
            assert (await self.post(f"{ROOT}/{defect['id']}/verify"))["verified"]
        event.details = {**event.details, "operations": []}
        await self.s.commit()
        with self.assertRaises(Refusal) as mismatch:
            await self.post(f"{ROOT}/{defect['id']}/verify")
        assert mismatch.exception.status == 409

    async def test_existing_study_handoff_is_atomic_signed_and_cited(self):
        study = await self.post(f"releases/{self.release.row.id}/revise")
        uid = study["id"]
        before = (await self.client.get(f"learning/{uid}")).raise_for_status().json()
        result = await self.post(ROOT, **self.request_v4(defect=True, proposed_patch={"name": "建议名称"}))
        pid = result["investigation"]["amendment_proposals"][0]["proposal_id"]
        path = f"v2/amendments/{pid}"
        preview = await self.post(path + "/preview-diff")
        command = dict(approved=True, diff_digest=preview["diff_digest"], study_id=uid)
        with self.assertRaises(Refusal):
            await self.post(path + "/submit", **dict(command, study_id=new_id()))
        with patch.object(learning.learn_signing, "seal", side_effect=Refusal("simulated", "写入中断。")):
            with self.assertRaises(Refusal) as failure:
                await self.post(path + "/submit", **command)
            assert failure.exception.code == "simulated"
        assert (await self.s.get(TallyAmendmentProposal, pid)).status == "draft_proposal"
        assert not await self.s.scalar(select(TallyDependencyEdge.id).where(TallyDependencyEdge.upstream_id == pid))
        assert not await self.s.scalar(select(TallyEvent.id).where(
            TallyEvent.kind == "submitted_to_study", TallyEvent.subject_id == pid))
        current = (await self.client.get(f"learning/{uid}")).raise_for_status().json()
        assert current["revision"] == before["revision"] and "amendment" not in current
        submitted = await self.post(path + "/submit", **command)
        assert submitted["linked_study_id"] == uid
        after = (await self.client.get(f"learning/{uid}")).raise_for_status().json()
        assert after["revision"] == before["revision"] + 1 and after["materials"] == before["materials"]
        attached = after["amendment"]
        assert attached["proposal"]["proposal_id"] == pid and attached["record_id"] == result["id"]
        assert attached["proposal"]["counterexample_refs"] and attached["preview"] == preview
        assert attached["diff_digest"] == command["diff_digest"]
        assert (await learning.study(self.s, self.actor, uid)).learning_head
        assert (await self.post(f"{ROOT}/{result['id']}/verify"))["verified"]

    async def test_partition_rejects_self_references_and_inverted_cutoffs(self):
        original = await self.post(ROOT, **self.request_v4(rounds=1))
        uid, rid = original["id"], self.release.row.id
        update = dict(update_id=new_id(), base_release_id=rid, target_release_id=rid,
                      kind="same_version_partition_completion", preserves_prior_comparison=True,
                      triggers_recomputation="partition_only", summary="复核新增分区")
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("unexpected probe")):
            for fields in [dict(base_record_id=uid, new_record_id=uid), dict(base_record_id=uid),
                           dict(new_record_id=uid), dict(prior_known_at=KNOWN, new_known_at=START),
                           dict(prior_known_at=KNOWN, new_known_at=KNOWN), dict(summary="含有 hidden-event 的补充")]:
                with self.subTest(fields=fields), self.assertRaises(Refusal):
                    await self.post(f"{ROOT}/{uid}/advance", key=new_id(), material_update=update | fields)
            valid = await self.post(f"{ROOT}/{uid}/advance", key=new_id(), material_update=update)
            assert (await self.post(f"{ROOT}/{valid['id']}/verify"))["verified"]

    async def test_no_op_preview_keeps_active_holds_out_of_preserved_records(self):
        a, b = [await self.post(ROOT, **self.request_v4()) for _ in range(2)]
        result = await self.post(ROOT, **self.request_v4(
            defect=True, proposed_patch={"name": self.release.d.name},
            affected_record_ids=[a["id"]], preserved_record_ids=[b["id"]]))
        pid = result["investigation"]["amendment_proposals"][0]["proposal_id"]
        path = f"v2/amendments/{pid}"
        preview = KnowledgeDiffPreview.model_validate(await self.post(path + "/preview-diff"))
        assert not preview.changes and not preview.invalidated_record_ids
        assert preview.preserved_record_ids == [b["id"]]
        await self.post(path + "/submit", approved=True, diff_digest=preview.diff_digest)
        assert not await self.s.scalar(select(TallyDependencyEdge.id).where(TallyDependencyEdge.upstream_id == pid))
        with self.assertRaises(Refusal) as paused:
            await reports.issue(self.s, self.actor, reports.Issue(points=[a["id"]], key=new_id()))
        assert paused.exception.code == "claim_paused"
        report = await reports.issue(self.s, self.actor, reports.Issue(points=[b["id"]], key=new_id()))
        assert (await reports.deliver(self.s, self.actor, report, reports.Delivery()))["delivery"]
        assert (await self.post(f"{ROOT}/{result['id']}/verify"))["verified"]
