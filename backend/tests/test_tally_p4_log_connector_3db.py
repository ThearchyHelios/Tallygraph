"""Phase 4 log probes on the shared SQLite / TALLY_P2_{POSTGRES,MYSQL}_URL fixture."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from unittest.mock import AsyncMock

import pytest
from app.data import engine
from app.data import tally_readonly as ro
from app.tally.contracts import Refusal, digest
from app.tally.tse.executor_v2 import PlanExecutor
from app.tally.tse.log_connector import (
    ReadOnlyLogConnector,
    verify_coverage,
    verify_probe_offline,
)
from app.tally.tse.pushdown import SQL
from app.tally.tsm.binding import Calendar
from app.tally.v2_contracts import (
    EvidencePrediction,
    HypothesisInstance,
    InvestigationStep,
    LogEvidenceConnector,
    LogSourceBinding,
    seal_investigation_plan,
)
from pydantic import ValidationError
from sqlalchemy import text
from test_tally_p2_tse_temporal_multifact import ACTOR
from test_tally_p2_tse_temporal_multifact import db as db  # noqa: PLC0414 - re-export the shared pytest fixture

START = datetime(2026, 1, 10, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
TICK = timedelta(microseconds=1)
END = START + 60 * MINUTE
DEADLINE = END + 10 * MINUTE
REQUEST = {"subject": "unit", "window_start": START, "window_end": END, "known_at": DEADLINE, "row_budget": 20}


def _row(key="a", *, rev=1, cancelled=0, subject="unit", status="on", start=START, end=END, known=START):
    return {
        "key": key,
        "rev": rev,
        "cancelled": cancelled,
        "subject": subject,
        "status": status,
        "start": start,
        "end": end,
        "known": known,
    }


async def _logs(db, *rows, kind="timestamp", fixed_width=False, text_known=False):
    wall = {"sqlite": "TEXT", "postgres": "TIMESTAMP", "mysql": "DATETIME(6)"}
    clock = {"timestamp": db.clock, "datetime": wall[db.dialect], "date": "DATE"}[kind]
    recorded = "VARCHAR(48)" if text_known else clock
    reserved = db.engine.dialect.identifier_preparer.quote_identifier("order")
    identity, revision, subject, status = (
        ("CHAR(8)",) * 4 if fixed_width else ("VARCHAR(32)", "INTEGER", "VARCHAR(64)", "VARCHAR(20)")
    )
    await db.execute(
        f"CREATE TABLE {{returns}} (event_id {identity}, rev {revision}, cancelled INTEGER, unit_id {subject}, "
        f"{reserved} {status}, ts_from {clock}, ts_to {clock}, recorded {recorded})"
    )
    if rows:

        def native(v):
            if db.dialect == "sqlite" and isinstance(v, date):
                return v.isoformat()
            if db.dialect == "mysql" and isinstance(v, datetime) and v.tzinfo:
                return v.astimezone(UTC).replace(tzinfo=None)
            return v

        async with db.engine.begin() as conn:
            if db.dialect == "mysql":
                await conn.exec_driver_sql("SET time_zone='+00:00'")
            await conn.execute(
                text(
                    f"INSERT INTO {db.tables['returns']} VALUES "
                    "(:key, :rev, :cancelled, :subject, :status, :start, :end, :known)"
                ),
                [{k: native(v) for k, v in row.items()} for row in rows],
            )
    return LogSourceBinding(
        binding_id="logs",
        source_id="sales",
        source_origin_id="controller",
        table=db.tables["returns"],
        event_id_column="event_id",
        subject_column="unit_id",
        status_column="order",
        event_start_column="ts_from",
        event_end_column="ts_to",
        known_at_column="recorded",
        revision_column="rev",
        cancelled_column="cancelled",
        time_kind=kind,
        support_statuses=["on"],
        refute_statuses=["off"],
        window_statuses=["shift"],
        response_statuses=["repair"],
        late_minutes=10,
        obligation_attested=True,
        visibility_attested=True,
        detection_capability_attested=True,
    )


async def test_empty_read_closes_at_exact_deadline_with_independent_watermark(db):
    binding = await _logs(db)
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc={"logs": DEADLINE})
    assert isinstance(connector, LogEvidenceConnector)
    probe = await connector.probe(binding, **REQUEST)
    cp = probe.coverage_proof
    assert cp.obligation_proven and cp.visibility_proven and cp.closed_watermark_proven
    assert cp.detection_capability_proven and cp.absent_refutation_allowed
    assert cp.scanned_rows == cp.matched_events == probe.support_count == probe.refute_count == 0
    assert cp.watermark_utc == DEADLINE and not cp.gaps and not cp.truncated
    assert probe.events == [] and probe.overlap_minutes is None and probe.elapsed_exposure_only_notice
    assert (await connector.probe(binding, **REQUEST)).wire() == probe.wire()
    other = await connector.probe(binding.model_copy(update={"binding_id": "elsewhere"}), **REQUEST)
    assert other.coverage_proof.watermark_utc is None and not other.coverage_proof.absent_refutation_allowed


@pytest.mark.parametrize(
    ("unattested", "mark", "known", "gap"),
    [
        ("obligation", DEADLINE, DEADLINE, "obligation"),
        ("visibility", DEADLINE, DEADLINE, "visibility"),
        ("detection_capability", DEADLINE, DEADLINE, "detection_capability"),
        (None, DEADLINE - MINUTE, DEADLINE, "watermark_immature"),
        (None, None, DEADLINE, "watermark_missing"),
        (None, DEADLINE, DEADLINE - TICK, "known_at_immature"),
    ],
)
async def test_each_open_condition_prevents_absence_refutation(db, unattested, mark, known, gap):
    binding = await _logs(db)
    if unattested:
        setattr(binding, unattested + "_attested", False)
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=mark)
    probe = await connector.probe(binding, **(REQUEST | {"known_at": known}))
    cp = probe.coverage_proof
    assert not cp.absent_refutation_allowed and not cp.truncated and not probe.events
    assert cp.obligation_proven == (unattested != "obligation")
    assert cp.visibility_proven == (unattested != "visibility")
    assert cp.detection_capability_proven == (unattested != "detection_capability")
    assert cp.closed_watermark_proven == (unattested is not None)
    assert len(cp.gaps) == 1 and f"[{gap}]" in cp.gaps[0]
    assert verify_coverage(cp) and verify_probe_offline(probe.wire()) == probe


async def test_every_gap_reported_together_and_budget_counts_before_scope(db):
    binding = await _logs(db, _row("a", subject="other"), _row("b"))
    binding.obligation_attested = binding.visibility_attested = binding.detection_capability_attested = False
    probe = await ReadOnlyLogConnector(await db.executor()).probe(
        binding, **(REQUEST | {"known_at": END, "row_budget": 1})
    )
    cp = probe.coverage_proof
    assert cp.truncated and cp.scanned_rows == 1 and not cp.absent_refutation_allowed
    assert not cp.visibility_proven and not cp.closed_watermark_proven and not probe.events
    assert {g.split()[0] for g in cp.gaps} == {
        "[obligation]",
        "[visibility]",
        "[truncated]",
        "[watermark_missing]",
        "[known_at_immature]",
        "[detection_capability]",
    }


async def test_cancelled_chain_as_of_boundary_and_overflow_by_one(db):
    binding = await _logs(db, _row(), _row(rev=2, cancelled=1, known=DEADLINE + TICK))
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    early = await connector.probe(binding, **(REQUEST | {"row_budget": 1}))
    assert early.support_count == 1 and early.events[0].revision == "1" and early.overlap_minutes == "60"
    assert early.coverage_proof.scanned_rows == 1 and not early.coverage_proof.truncated
    later = REQUEST | {"known_at": DEADLINE + TICK}
    cancelled = await connector.probe(binding, **(later | {"row_budget": 2}))
    assert cancelled.events == [] and cancelled.overlap_minutes is None
    assert cancelled.coverage_proof.scanned_rows == 2 and cancelled.coverage_proof.absent_refutation_allowed
    short = await connector.probe(binding, **(later | {"row_budget": 1}))
    cp = short.coverage_proof
    assert cp.truncated and cp.scanned_rows == 1 and not short.events
    assert not cp.absent_refutation_allowed and not cp.visibility_proven and not cp.closed_watermark_proven
    assert any("truncated" in gap for gap in cp.gaps) and verify_coverage(cp)


async def test_fixed_width_subject_status_and_revision_match_canonical_members(db):
    binding = await _logs(
        db,
        _row("alpha", rev="1", subject="unit", status="on"),
        _row(" alpha ", rev="\t1 ", subject=" unit ", status="\ton "),
        _row(" beta ", rev=" 2 ", subject=" unit  ", status=" on "),
        fixed_width=True,
    )
    probe = await ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE).probe(binding, **REQUEST)
    assert [(e.event_id, e.subject, e.status, e.role, e.revision) for e in probe.events] == [
        ("alpha", "unit", "on", "support", "1"),
        ("beta", "unit", "on", "support", "2"),
    ]
    assert probe.coverage_proof.support_events == probe.support_count == 2
    assert verify_probe_offline(probe.wire()) == probe


async def test_fixed_width_cancellation_and_lookahead_share_normalized_order(db):
    binding = await _logs(
        db,
        _row("alpha", rev="1"),
        _row("alpha   ", rev=" 2 ", cancelled=1),
        # This key sorts between the two raw spellings on SQLite.
        _row("alpha\t!", rev="1", subject="other"),
        fixed_width=True,
    )
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    complete = await connector.probe(binding, **REQUEST)
    assert not complete.events and complete.coverage_proof.scanned_rows == 3
    assert complete.coverage_proof.absent_refutation_allowed
    short = await connector.probe(binding, **(REQUEST | {"row_budget": 1}))
    assert not short.events and short.coverage_proof.truncated
    assert not short.coverage_proof.absent_refutation_allowed


@pytest.mark.parametrize("kind", ["timestamp", "datetime", "date"])
async def test_null_knowledge_clock_cannot_establish_absence(db, kind):
    at = {"timestamp": START, "datetime": START.replace(tzinfo=None), "date": START.date()}[kind]
    binding = await _logs(db, _row(start=at, end=at + timedelta(days=1), known=None), kind=kind)
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    with pytest.raises(Refusal) as err:
        await connector.probe(binding, **REQUEST)
    assert err.value.code == "bad_instant"


async def test_null_knowledge_clock_is_checked_before_the_row_limit(db):
    binding = await _logs(db, _row("a"), _row("b"), _row("z", known=None))
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    with pytest.raises(Refusal) as err:
        await connector.probe(binding, **(REQUEST | {"row_budget": 1}))
    assert err.value.code == "bad_instant"


async def test_unparseable_knowledge_clock_cannot_establish_absence(db):
    binding = await _logs(db, _row(known="unparseable"), text_known=True)
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    with pytest.raises(Refusal) as err:
        await connector.probe(binding, **REQUEST)
    assert err.value.code == ("bad_instant" if db.dialect == "sqlite" else "unsupported_as_of")


@pytest.mark.parametrize(
    ("unresolved", "window_end", "cutoff"),
    [
        ("2026-11-01T01:45:00", "2026-11-01T01:00:00-04:00", "2026-11-01T01:15:00-05:00"),
        ("2026-03-08T02:15:00", "2026-03-08T01:00:00-05:00", "2026-03-08T01:55:00-05:00"),
    ],
    ids=["fall-back", "spring-forward"],
)
async def test_unresolved_local_knowledge_clock_after_wall_cutoff_fails_closed(db, unresolved, window_end, cutoff):
    end, known = datetime.fromisoformat(window_end), datetime.fromisoformat(cutoff)
    start = end - 60 * MINUTE
    binding = await _logs(
        db,
        _row(
            start=start.replace(tzinfo=None),
            end=(end - MINUTE).replace(tzinfo=None),
            known=datetime.fromisoformat(unresolved),
        ),
        kind="datetime",
    )
    binding.late_minutes = 7
    connector = ReadOnlyLogConnector(
        await db.executor(), calendar=Calendar(zone="America/New_York"), watermark_utc=known
    )
    with pytest.raises(Refusal) as err:
        await connector.probe(binding, subject="unit", window_start=start, window_end=end, known_at=known, row_budget=1)
    assert err.value.code == "ambiguous_time"


async def test_valid_future_local_revision_stays_out_of_the_visible_chain(db):
    first = datetime(2026, 1, 9, 19)
    last = first + 60 * MINUTE
    cutoff = last + 10 * MINUTE
    # SQLite's ISO text can place the cancellation a single nanosecond after the cutoff.
    later = cutoff.isoformat() + ".000000001" if db.dialect == "sqlite" else cutoff + TICK
    binding = await _logs(
        db,
        _row(start=first, end=last, known=first),
        _row(rev=2, cancelled=1, start=first, end=last, known=later),
        kind="datetime",
    )
    connector = ReadOnlyLogConnector(
        await db.executor(), calendar=Calendar(zone="America/New_York"), watermark_utc=DEADLINE
    )
    early = await connector.probe(binding, **REQUEST)
    assert early.support_count == 1 and early.events[0].revision == "1"
    assert early.coverage_proof.scanned_rows == 2 and not early.coverage_proof.truncated
    short = await connector.probe(binding, **(REQUEST | {"row_budget": 1}))
    assert short.support_count == 1 and short.events[0].revision == "1"
    assert short.coverage_proof.scanned_rows == 1 and short.coverage_proof.truncated
    corrected = await connector.probe(binding, **(REQUEST | {"known_at": DEADLINE + TICK}))
    assert not corrected.events and corrected.coverage_proof.scanned_rows == 2


def _seal_probe_plan(probes, *, max_rows, rows_read):
    predictions = [
        EvidencePrediction(
            prediction_id=f"p{i}",
            hypothesis_id="activity",
            subject=probe.subject,
            target_role="site",
            window_start=probe.coverage_proof.window_start,
            window_end=probe.coverage_proof.window_end,
            expected_outcome="present",
            log_binding_id=probe.binding_id,
            direction="refuted",
            coverage_proof=probe.coverage_proof,
        )
        for i, probe in enumerate(probes)
    ]
    hypothesis = HypothesisInstance(
        hypothesis_id="activity",
        label="Activity",
        proposition="The unit logged activity in each window.",
        origin="driver_edge",
        status="refuted",
        subject="unit",
        metric_release_id="release",
        predictions=predictions,
    )
    steps = [
        InvestigationStep(
            step_index=i,
            round_number=1,
            action_kind="log_probe",
            target_hypothesis_ids=[hypothesis.hypothesis_id],
            discriminating_prediction_ids=[predictions[i].prediction_id],
            executed=True,
            probe_result_id=probe.probe_id,
            step_digest=digest([i, probe.probe_id]),
        )
        for i, probe in enumerate(probes)
    ]
    return seal_investigation_plan(
        {
            "investigation_id": "metered_logs",
            "plan_revision": 1,
            "release_id": hypothesis.metric_release_id,
            "subject": hypothesis.subject,
            "window_start": START,
            "window_end": END,
            "known_at": probes[0].coverage_proof.known_at,
            "budget": {"max_rows": max_rows},
            "consumed": {"rounds_used": 1, "queries_used": len(probes), "rows_read": rows_read},
            "hypotheses": [hypothesis],
            "steps": steps,
            "probes": probes,
        }
    )


async def test_future_local_rows_count_against_the_sealed_investigation_budget(db):
    first = datetime(2026, 1, 9, 19)
    last = first + 60 * MINUTE
    cutoff = END + 7 * MINUTE  # 20:07 in New York
    rows = [_row(str(i), start=first, end=last, known=last + i * MINUTE) for i in range(8, 12)]
    binding = await _logs(db, *rows, kind="datetime")
    binding.late_minutes = 7
    executor = await db.executor()
    executor.meter = AsyncMock()
    connector = ReadOnlyLogConnector(executor, calendar=Calendar(zone="America/New_York"), watermark_utc=cutoff)
    probes = [
        await connector.probe(binding, **(REQUEST | {"window_start": start, "known_at": cutoff, "row_budget": 4}))
        for start in (START, START + 30 * MINUTE)
    ]
    for probe in probes:
        assert not probe.events and not probe.coverage_proof.truncated
        assert verify_probe_offline(probe.wire()) == probe
    metered = [call.kwargs["rows"] for call in executor.meter.received.await_args_list]
    scanned = [p.coverage_proof.scanned_rows for p in probes]
    assert metered == [4, 4]
    assert scanned == metered
    total = sum(scanned)
    assert total == 8
    for underreported in (0, 4):
        with pytest.raises(ValidationError, match="rows_read 不得小于"):
            _seal_probe_plan(probes, max_rows=4, rows_read=underreported)
    with pytest.raises(ValidationError, match=r"rows_read 超出 budget\.max_rows"):
        _seal_probe_plan(probes, max_rows=4, rows_read=total)
    assert _seal_probe_plan(probes, max_rows=8, rows_read=total).consumed.rows_read == 8


async def test_executor_ceiling_and_protocol_budget_share_one_lookahead(db):
    binding = await _logs(db, _row("a"), _row("b"))
    executor = await db.executor()
    executor.row_budget = 1
    executor.meter = AsyncMock()
    connector = ReadOnlyLogConnector(executor, watermark_utc=DEADLINE)
    probe = await connector.probe(binding, **REQUEST)
    assert [event.event_id for event in probe.events] == ["a"]
    assert probe.coverage_proof.scanned_rows == 1 and probe.coverage_proof.truncated
    assert not probe.coverage_proof.absent_refutation_allowed
    assert executor.meter.received.await_args.kwargs["rows"] == 2
    assert verify_probe_offline(probe) == probe


async def test_revision_winners_precede_subject_status_and_time_filters(db):
    binding = await _logs(
        db,
        _row("subject"),
        _row("subject", rev=2, subject="other"),
        _row("time"),
        _row("time", rev=2, start=END, end=END + MINUTE),
        _row("revision", rev=2, known=DEADLINE),
        _row("revision", rev=10, status="off"),
        _row("moved", subject="other", status="off", start=END, end=END),
        _row("moved", rev=2),
        _row("moved", rev=2),
        _row("neutral"),
        _row("neutral", rev=2, status="note"),
    )
    probe = await ReadOnlyLogConnector(await db.executor()).probe(binding, **REQUEST)
    assert [(e.event_id, e.revision, e.role) for e in probe.events] == [
        ("moved", "2", "support"),
        ("neutral", "2", "neutral"),
        ("revision", "10", "refute"),
    ]
    assert probe.support_count == probe.refute_count == 1
    assert probe.coverage_proof.scanned_rows == 11 and probe.coverage_proof.matched_events == 3
    assert not probe.coverage_proof.closed_watermark_proven  # no inference from MAX(recorded)


async def test_exact_exposure_merges_both_sets_and_clips_at_window_and_knowledge_time(db):
    binding = await _logs(
        db,
        _row("a", start=START - MINUTE, end=START + 30 * MINUTE),
        _row("b", start=START + 20 * MINUTE, end=START + 40 * MINUTE + TICK),
        _row("c", start=START + 50 * MINUTE, end=END + MINUTE),
        _row("d", status="shift", start=START + 10 * MINUTE, end=START + 25 * MINUTE),
        _row("e", status="shift", start=START + 22 * MINUTE, end=START + 55 * MINUTE),
        _row("f", status="repair", start=START + 20 * MINUTE, end=START + 21 * MINUTE),
        _row("g", status="off"),
        _row("h", status="note"),
        _row("left", start=START - MINUTE, end=START),
        _row("right", start=END, end=END + MINUTE),
    )
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    probe = await connector.probe(binding, **REQUEST)
    assert probe.support_count == 3 and probe.refute_count == 1
    assert [e.role for e in probe.events] == [
        "support",
        "support",
        "support",
        "window",
        "window",
        "response",
        "refute",
        "neutral",
    ]
    assert probe.events[0].start_utc == START and probe.events[2].end_utc == END
    assert len({(ev.stream_digest, ev.event_id) for ev in probe.events}) == 8
    assert probe.overlap_minutes == str(35 + Fraction(1, 60_000_000))
    assert probe.elapsed_exposure_only_notice and verify_probe_offline(probe) == probe
    cutoff = START + 52 * MINUTE
    early = await connector.probe(binding, **(REQUEST | {"known_at": cutoff}))
    assert early.events[2].end_utc == cutoff and all(e.end_utc <= cutoff for e in early.events)
    assert early.overlap_minutes == str(32 + Fraction(1, 60_000_000))
    assert not early.coverage_proof.absent_refutation_allowed


@pytest.mark.parametrize("kind", ["timestamp", "datetime", "date"])
async def test_offsets_civil_clocks_and_business_dates_at_cutoff(db, kind):
    calendar = Calendar(zone="Asia/Shanghai", cutoff="08:00:00")
    day = timedelta(days=1)

    def stamp(day_index):
        if kind == "date":
            return date(2026, 1, 10 + day_index)
        wall = datetime(2026, 1, 10 + day_index, 8)
        return wall if kind == "datetime" else datetime.fromisoformat(wall.isoformat() + "+08:00")

    binding = await _logs(db, _row(start=stamp(0), end=stamp(2), known=stamp(1)), kind=kind)
    connector = ReadOnlyLogConnector(await db.executor(), calendar=calendar)
    earlier = await connector.probe(binding, **(REQUEST | {"known_at": START + day - TICK}))
    assert not earlier.events and earlier.coverage_proof.scanned_rows == (1 if kind == "datetime" else 0)
    at_cut = await connector.probe(binding, **(REQUEST | {"known_at": START + day}))
    (event,) = at_cut.events
    assert event.start_utc == START and event.end_utc == END and event.known_at_utc == START + day
    assert at_cut.overlap_minutes == "60"


async def test_naive_driver_and_request_clocks_default_to_utc(db):
    first, last = START.replace(tzinfo=None), END.replace(tzinfo=None)
    binding = await _logs(db, _row(start=first, end=last, known=first), kind="datetime")
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    probe = await connector.probe(binding, **(REQUEST | {"window_start": first, "window_end": last}))
    assert probe.events[0].start_utc == START and probe.events[0].end_utc == END
    assert probe.coverage_proof.absent_refutation_allowed


@pytest.mark.parametrize(
    ("rows", "code"),
    [
        ([_row(), _row(status="off")], "revision_conflict"),
        ([_row(cancelled=2)], "invalid_cancellation"),
        ([_row(start=END)], "event_duration"),
        ([_row(key=None)], "missing_identity"),
    ],
)
async def test_invalid_active_data_cannot_become_negative_evidence(db, rows, code):
    binding = await _logs(db, *rows)
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    with pytest.raises(Refusal) as err:
        await connector.probe(binding, **REQUEST)
    assert err.value.code == code


async def test_unversioned_key_must_be_unique(db):
    binding = await _logs(db, _row(), _row())
    binding.revision_column = binding.cancelled_column = None
    with pytest.raises(Refusal) as err:
        await ReadOnlyLogConnector(await db.executor()).probe(binding, **REQUEST)
    assert err.value.code == "duplicate_fact"


async def test_offline_verifiers_revalidate_mutable_objects_and_wire_without_io(db, monkeypatch):
    binding = await _logs(db, _row())
    connector = ReadOnlyLogConnector(await db.executor(), watermark_utc=DEADLINE)
    probe = await connector.probe(binding, **REQUEST)
    cp = probe.coverage_proof

    def no_read(*args, **kwargs):
        pytest.fail("offline verification attempted a database read")

    monkeypatch.setattr(ro, "connection", no_read)
    monkeypatch.setattr(ro, "batch", no_read)
    monkeypatch.setattr(engine, "stream_tally_query", no_read)
    monkeypatch.setattr(connector.executor, "snapshot", no_read)
    assert connector.verify_coverage(cp)
    assert connector.verify_probe_offline(probe) == verify_probe_offline(probe.wire()) == probe
    for update in (
        {"proof_digest": "a" * 64},
        {"watermark_utc": None},
        {"statement_digest": "b" * 64},
        {"scanned_rows": 25},
        {"gaps": ["unsealed text"]},
    ):
        bad = cp.model_copy(update=update)
        assert not connector.verify_coverage(bad)
        with pytest.raises(Refusal):
            verify_probe_offline(probe.model_copy(update={"coverage_proof": bad}))
    for update in (
        {"receipt_digest": "c" * 64},
        {"support_count": 0},
        {"overlap_minutes": None},
        {"elapsed_exposure_only_notice": "discard this warning"},
        {"subject": "unit "},
    ):
        with pytest.raises(Refusal):
            verify_probe_offline(probe.wire() | update)
    wire = probe.wire()
    del wire["coverage_proof"]["gaps"]
    with pytest.raises(Refusal):
        verify_probe_offline(wire)
    probe.events[0].event_id = "replaced"
    with pytest.raises(Refusal):
        verify_probe_offline(probe)


async def test_bound_single_select_quotes_reserved_names_and_rejects_non_select(db, monkeypatch):
    subject = "unit' OR 'anything"
    binding = await _logs(db, _row(subject=subject))
    connector = ReadOnlyLogConnector(await db.executor())
    original = engine.stream_tally_query
    seen = []

    def inspect(batch, statement):
        seen.append(statement)
        return original(batch, statement)

    monkeypatch.setattr(engine, "stream_tally_query", inspect)
    probe = await connector.probe(binding, **(REQUEST | {"subject": subject}))
    (statement,) = seen
    assert statement.sql.startswith("SELECT ") and " LIMIT :p" in statement.sql
    assert subject not in statement.sql and START.date().isoformat() not in statement.sql
    assert ("`order`" if db.dialect == "mysql" else '"order"') in statement.sql
    assert [p.kind for p in statement.params] == ["timestamp", "int"]
    assert statement.params[1].value == REQUEST["row_budget"] + 1
    assert statement.statement_digest == probe.coverage_proof.statement_digest and probe.support_count == 1

    def non_select(self, query, sid, nodes):
        stmt = statement.model_copy(update={"sql": "SHOW TABLES", "params": []})
        stmt.statement_digest = digest([sid, stmt.dialect, nodes, stmt.sql, []])
        return stmt

    monkeypatch.setattr(SQL, "statement", non_select)
    with pytest.raises(Refusal) as err:
        await connector.probe(binding, **REQUEST)
    assert err.value.code == "read_unavailable"


async def test_invalid_scope_identifiers_and_unverified_access_fail_closed(db, monkeypatch):
    binding = await _logs(db)
    sources = await db.sources()
    sources["sales"].options["mask_columns"] = ["order"]
    restricted = ReadOnlyLogConnector(PlanExecutor(sources, principal=ACTOR), watermark_utc=DEADLINE)
    with pytest.raises(Refusal) as err:
        await restricted.probe(binding, **REQUEST)
    assert err.value.code == "masked_input"
    sources["sales"].readonly = False
    with pytest.raises(Refusal) as err:
        PlanExecutor(sources, principal=ACTOR)
    assert err.value.code == "readonly_unavailable"
    connector = ReadOnlyLogConnector(await db.executor())
    monkeypatch.setattr(ro, "batch", lambda *a, **kw: pytest.fail("invalid input opened a transaction"))
    for update in (
        {"table": "t; SELECT 1"},
        {"table": "a.b.c"},
        {"known_at_column": "instant()"},
        {"revision_column": "rev --"},
        {"subject_column": "x.y"},
        {"status_column": "*"},
        {"source_id": "other"},
        {"snapshot_id": "wrong"},
        {"refute_statuses": ["on"]},
    ):
        with pytest.raises(Refusal):
            await connector.probe(binding.model_copy(update=update), **REQUEST)
    for update in ({"row_budget": True}, {"row_budget": 0}, {"window_end": START}, {"known_at": START - TICK}):
        with pytest.raises(Refusal):
            await connector.probe(binding, **(REQUEST | update))
