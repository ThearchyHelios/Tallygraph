"""Synthetic, in-memory Tally records. Exercise the real planner, sealing and replay paths."""
import asyncio
import json
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.api.deps import Principal
from app.db.base import new_id, utcnow
from app.db.models import DataSource
from app.db.models_tally import TallyAction, TallyHead, TallyMaterial, TallyRecord, TallyRelease
from app.tally import editions
from app.tally.contracts import FORMAT, AnalysisOptions, Refusal, digest
from app.tally.host import actions, followup, gateway, governance, intent, records, reports, service
from app.tally.tse import reader
from app.tally.tse.request import Request
from app.tally.tsm import graph
from app.tally.tsm.binding import Definition


ACTOR = Principal(username=None, mode="off", via="off")
PERIOD = {"start": "2024-05-02", "end": "2024-05-03"}
ROWS = [("a", 5), ("b", 19), ("a", 8)]


def definition():
    return Definition.model_validate({
        "model": {"object_id": "m", "name": "M", "owner": "test", "basis": "test", "population": "all",
                  "dimensions": {"d": {"label": "D", "entity": "d", "role": "d"}},
                  "facts": {"f": {"label": "F", "grain": "row"}},
                  "measures": {"x": {"label": "X", "fact": "f"}}, "output": "x"},
        "binding": {"basis": "test", "implementations": [{"kind": "tables", "facts": {"f": {
            "source_id": "s", "table": "t", "date_column": "day", "snapshot_id": "snap",
            "fields": {"x": "v"}, "roles": {"d": {"column": "g"}}}}}]}})


def scoped_definition():
    tables = {name: {"source_id": "s", "snapshot_id": "snap", "table": name,
                     "columns": {"day": "TEXT", "k": "INTEGER", "v": "INTEGER"}} for name in ("t", "u")}
    proposal = {"name": "M", "unit": "", "axes": {},
                "fact": {"table": "t", "keys": ["k"], "day": "day"},
                "roster": {"table": "u", "keys": ["k"], "day": "day"},
                "variants": [{"quote": "M", "meaning": "M", "left": {"op": "sum", "field": "v"}}]}
    state = {"proposal": proposal, "object": "m", "tables": tables}
    return graph.compile_rule(SimpleNamespace(state=state, id="study", revision=1), 0, "test")


class Store:
    """No connections. Keep separate JSON copies as independent sealed rows."""
    def __init__(self, d):
        self.rows = {}
        self.reads = 0
        self.event = None
        src = DataSource(id="s", kind="sqlite", origin="upload", enabled=True, readonly=True, options={})
        self.add(src)
        self.vector = {src.id: {"domain": reader.domain(src, ACTOR), "source": reader.source_identity(src),
                                "snapshot": "snap", "schemas": {}}}
        self.head = TallyHead(family="fam", release_id="r", generation=1, disabled=[])
        self.add(self.head)
        manifest = {"definition": d.wire(), "release_id": "r", "family": "fam", "version": 1,
                    "format": graph.FORMAT if isinstance(d, graph.Scoped) else FORMAT,
                    "model_revision": "m1", "binding_revision": "b1",
                    "contracts": {"paths": {"native": governance.pin_metadata({"vector": self.vector})}}}
        self.release = TallyRelease(id="r", family="fam", version=1, manifest=manifest,
                                    fingerprint=digest(manifest), created_at=utcnow())
        self.add(self.release)

    def add(self, row):
        if isinstance(row, TallyRecord):
            row.body, row.created_at = deepcopy(row.body), utcnow()
        if isinstance(row, TallyMaterial):
            row.content = deepcopy(row.content)
        key = row.record_id if isinstance(row, TallyMaterial) else row.family if isinstance(row, TallyHead) else row.id
        self.rows[type(row), key] = row

    async def get(self, model, key, **kwargs):
        return self.rows.get((model, key))

    async def scalars(self, statement):
        return []

    async def scalar(self, statement):
        return self.event

    def verify(self, uid):
        return asyncio.run(gateway.invoke(self, ACTOR, "verify", {"id": uid}))


def archived_request(store, params, q, monkeypatch):
    """Read immutable, synthetic pre-confirmation inputs. Never issue an old-style text query."""
    path = Path(__file__).parent / "fixtures" / "tally-seals-63632e66.json"
    archive = json.loads(path.read_text(encoding="utf-8"))
    assert archive["producer"] == "63632e662cfb0090bcaa542f3650648459ac9382"
    assert digest(archive["cases"]) == archive["proof"] == "7bb0798fdb87e68f730acc9ff62952501e5ffa491cb442b161c37f0b25b13f87"
    case = archive["cases"][digest({**params, "legacy": params["legacy"].wire() if "legacy" in params else None})]
    assert store.reads == 0 and case["reads"] == 1
    store.reads = case["reads"]  # cumulative, including the original recorded dispatch
    classes = {c.__name__: c for c in (TallyAction, TallyMaterial, TallyRecord)}
    for name, fields in case["content"]:
        for key in ("created_at", "expires_at"):
            if key in fields:
                fields[key] = datetime.fromisoformat(fields[key]["@iso"])
        store.add(classes[name](**fields))
    row = store.rows[TallyRecord, case["anchor"]]
    obs = store.rows[TallyRecord, case["point"]]
    assert row.body["request"] == row.body["plan"]["request"] == obs.body["request"] == q.wire()
    assert row.body["endpoints"]["target"] == obs.id
    # Replay at capture time. Do not change expiration timestamps or resign envelopes.
    captured = max(row.created_at, obs.created_at)
    assert captured < min(row.expires_at, obs.expires_at)
    monkeypatch.setattr(records, "utcnow", lambda: captured)
    return store, row, obs


@pytest.fixture
def seal(monkeypatch):
    # Substitute in-memory source and dispatch boundaries only. No model or external reads.
    async def existing(*args):
        return None

    async def reserve(s, p, rel, *, kind, purpose, intent, budget, **kwargs):
        action = TallyAction(id=new_id(), actor_id="off", release_id=rel.row.id, purpose=purpose,
                             kind=kind, intent=intent, attempt=1, lease="test",
                             reserved={**budget, "generation": rel.head.generation})
        s.add(action)
        return action

    @asynccontextmanager
    async def dispatch(s, p, action):
        work = actions.Dispatch(action, s, p)
        yield work
        action.state, action.result_id = "committed", work.result

    async def describe(s, links, p, **kwargs):
        return {"vector": s.vector, "queries": 1}

    async def read(s, links, vector, p, *, action, attempt, meter, **kwargs):
        s.reads += 1
        query = new_id()
        raw, index = {}, 0
        for key, link in links.items():
            raw[key] = []
            for k, (group, value) in enumerate(ROWS):
                sample = {"day": PERIOD["start"], "k": k, "g": group, "v": value}
                row = {col: sample[col] for col in reader.columns(link)}
                raw[key].append({"row": row, "query_id": query, "index": index})
                index += 1
        meter.cost.update(queries=1, rows=index)
        return raw, [{"execution_id": action, "attempt": attempt, "query_id": query, "source_id": "s",
                      "snapshot": "snap", "domain": vector["s"]["domain"], "row_count": index, "truncated": False}]

    monkeypatch.setattr(actions, "existing", existing)
    monkeypatch.setattr(actions, "reserve", reserve)
    monkeypatch.setattr(actions, "dispatch", dispatch)
    monkeypatch.setattr(reader, "describe_sources", describe)
    monkeypatch.setattr(reader, "read", read)

    async def create(params, *, filtered=True, text=True, scoped=False, allow_partial=False, legacy=None, **options):
        d = scoped_definition() if scoped else legacy or definition()
        s = Store(d)
        wording = "D=a" if filtered and not scoped else ""
        question = "M " + PERIOD["start"] + (" " + wording if wording else "") if text else ""
        filters = [dict(dimension="d", members=["a"], wording=wording)] if wording else []
        options.setdefault("operations", ["C01"])
        q = Request(release_id="r", period=PERIOD, question=question, filters=filters, **options)
        if scoped and text:
            reading = intent.Reading(metric="r", clauses=[{"use": "metric", "quote": "M"},
                                    {"use": "period", "quote": PERIOD["start"], "period": PERIOD}])
            trace = {"schema": 3, "reading": reading.wire(), "prior": None, "manifest": s.release.fingerprint,
                     "routes": intent.destinations(reading, q, d.model), "summary": intent.title(q, d.model),
                     "request_hash": digest(q.wire())}
            s.event = SimpleNamespace(details=trace)
        if text:
            # A current unverified session may neither regenerate a legacy text request nor use a v3 receipt.
            with pytest.raises(Refusal) as denied:
                await service.prepare(s, ACTOR, q)
            assert denied.value.code == "question_owner"
            return archived_request(s, params, q, monkeypatch)
        planned = await service.prepare(s, ACTOR, q)
        uid = await service.execute(s, ACTOR, q, plan_id=planned.plan["plan_id"], key=new_id(), allow_partial=allow_partial)
        analysis = await s.get(TallyRecord, uid)
        observation = await s.get(TallyRecord, analysis.body["endpoints"]["target"])
        assert analysis.body["plan"] == planned.plan
        return s, analysis, observation

    return lambda **kwargs: asyncio.run(create(kwargs, **kwargs))


@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize("text", [True, False])
def test_legacy_replays_original_without_conflating_text_and_intent(seal, filtered, text):
    s, row, obs = seal(filtered=filtered, text=text)
    before = asyncio.run(records.present(s, ACTOR, row.id))
    keys = set(s.rows)
    assert "intent" not in row.body["plan"]["context"]
    expected = sum(value for group, value in ROWS if not filtered or group == "a")
    assert row.body["analysis"]["claims"][0]["payload"]["value"] == str(expected)
    assert obs.body["endpoint"]["parent"]["value"] == str(expected)
    assert row.body["tier"] == "formal"
    assert bool(row.body["request"]["question"]) is text
    assert row.body["request"] == row.body["plan"]["request"] == obs.body["request"]
    # A later policy change must not replace the frozen one.
    s.head.generation += 1
    s.head.disabled = ["C01"]
    response = s.verify(row.id)
    assert response["id"] == row.id and response["verified"] is True
    assert response["method_fingerprint"] == editions.active("analysis")["fingerprint"]
    assert response["edition"] == row.body["analysis"]["edition"]
    assert response["checks"] == ["identity", "source_coordinates", "values", "coverage",
                                  "operations", "claims", "limits", "issuance"]
    assert response["endpoints"] == [{"id": obs.id, "coordinate": obs.body["endpoint"]["coordinate"], "verified": True}]
    levels = response["levels"]
    assert {k: v["status"] for k, v in levels.items()} == {
        "text": "verified" if text else "not_applicable", "intent": "limited" if text else "not_applicable",
        "request": "verified", "plan": "verified", "analysis": "verified", "issuance": "verified"}
    assert all(set(v) == {"status", "reason"} and v["reason"].strip() for v in levels.values())
    assert s.verify(obs.id)["verified"] is True
    assert s.reads == 1 and set(s.rows) == keys
    s.head.generation, s.head.disabled = 1, []
    assert asyncio.run(records.present(s, ACTOR, row.id)) == before


@pytest.mark.parametrize("target", ["analysis", "observation"])
@pytest.mark.parametrize("change", ["excluded_row", "swap_rows", "query_id"])
def test_unkeyed_fact_must_match_its_own_receipt_coordinate(seal, target, change):
    s, row, obs = seal(filtered=change != "swap_rows")
    uid = row.id if target == "analysis" else obs.id
    assert s.verify(uid)["verified"] is True
    material = s.rows[TallyMaterial, obs.id]
    items = material.content["facts"]["f"]
    receipt = obs.body["receipts"][0]
    if change == "excluded_row":
        retained = {item["coordinate"][1] for item in items}
        excluded = set(range(receipt["row_count"])) - retained
        assert len(excluded) == 1
        items[0]["coordinate"][1] = excluded.pop()
    elif change == "swap_rows":
        items[0]["coordinate"], items[1]["coordinate"] = items[1]["coordinate"], items[0]["coordinate"]
    else:
        receipt["query_id"] = new_id()
        for item in items:
            item["coordinate"][0] = receipt["query_id"]
    # The synthetic envelopes agree and every position is unique and in range.
    # The retained fact IDs still refer to the original positions.
    material.content_hash = obs.body["material_hash"] = digest(material.content)
    obs.fingerprint = digest(obs.body)
    with pytest.raises(Refusal) as exc:
        s.verify(uid)
    assert exc.value.code == "invalid_coordinate"
    assert s.reads == 1

def test_captured_record_expiry_is_still_enforced(seal, monkeypatch):
    s, row, _ = seal()
    monkeypatch.setattr(records, "utcnow", lambda: row.expires_at)
    with pytest.raises(Refusal) as expired:
        s.verify(row.id)
    assert expired.value.code == "expired"
    assert s.reads == 1


@pytest.mark.parametrize("revision", ["rows", "unique", "latest", "increments"])
def test_legacy_business_keys_keep_their_own_identity_rules(seal, revision):
    data = definition().wire()
    data["model"]["facts"]["f"]["revision"] = revision
    link = data["binding"]["implementations"][0]["facts"]["f"]
    if revision in ("latest", "increments"):
        link.update(key=["g"], revision="k")
    else:
        link["key"] = ["k"]
    s, row, obs = seal(legacy=Definition.model_validate(data))
    values = [value for group, value in ROWS if group == "a"]
    expected = values[-1] if revision == "latest" else sum(values)
    assert obs.body["endpoint"]["parent"]["value"] == str(expected)
    assert s.verify(row.id)["verified"] is True and s.verify(obs.id)["verified"] is True
    assert s.reads == 1


@pytest.mark.parametrize(("field", "code"), [
    ("plan", "contract_drift"), ("plan_id", "coordinate_drift"), ("release", "contract_drift"),
    ("empty_plan", "contract_drift"), ("null_plan", "contract_drift"), ("route", "contract_drift"),
    ("question", "coordinate_drift"), ("parent", "coordinate_drift"), ("coordinate", "coordinate_drift"),
    ("all_questions", "contract_drift"), ("action", "bad_result"), ("disabled", "contract_drift"),
    ("methods", "method_unavailable"), ("observation_method", "method_unavailable"),
    ("legacy_trace", "intent_drift"), ("receipt", "invalid_coordinate"), ("missing", "material_expired"),
    ("no_receipt", "invalid_coordinate"), ("fact_coordinate", "invalid_coordinate"),
    ("material", "evidence_corrupt"), ("membership", "scope_mismatch"), ("value", "state_mismatch"),
    ("options", "analysis_mismatch"), ("claim", "claim_mismatch"), ("checks", "analysis_mismatch"),
    ("tier", "tier_mismatch"),
])
def test_missing_or_inconsistent_evidence_is_not_a_limited_success(seal, field, code):
    s, row, obs = seal()
    body, source = row.body, obs.body
    analysis, plan = body["analysis"], body["plan"]
    mat = s.rows[TallyMaterial, obs.id]
    if field == "plan":
        del body["plan"]
    elif field == "empty_plan":
        body["plan"] = {}
    elif field == "null_plan":
        body["plan"] = None
    elif field == "route":
        plan["choices"][0]["routes"].clear()
    elif field == "plan_id":
        source["plan_id"] = new_id()
    elif field == "release":
        body["request"]["release_id"] = new_id()
    elif field == "question":
        source["request"]["question"] = ""
    elif field == "all_questions":
        source["request"]["question"] = body["request"]["question"] = plan["request"]["question"] = ""
        source["plan_id"] = digest({k: v for k, v in plan.items() if k != "plan_id"})
    elif field == "action":
        s.rows[TallyAction, row.action_id].result_id = new_id()
    elif field == "disabled":
        body["disabled"].append("C01")
    elif field == "parent":
        body["endpoints"]["target"] = new_id()
    elif field == "coordinate":
        source["endpoint"]["coordinate"]["execution"] = new_id()
    elif field == "methods":
        del plan["context"]["methods"]["observation"]
    elif field == "observation_method":
        del source["method_manifest"]
    elif field == "legacy_trace":
        plan["context"]["intent"] = {"schema": 3}
    elif field == "receipt":
        source["receipts"][0]["truncated"] = True
    elif field == "no_receipt":
        source["receipts"].clear()
    elif field == "fact_coordinate":
        mat.content["facts"]["f"][0]["coordinate"].pop()
        mat.content_hash = source["material_hash"] = digest(mat.content)
    elif field == "missing":
        del s.rows[TallyMaterial, obs.id]
    elif field == "material":
        mat.content["facts"]["f"].pop()
    elif field == "membership":
        mat.content["facts"]["f"][0]["members"]["d"] = "b"
        mat.content_hash = source["material_hash"] = digest(mat.content)
    elif field == "value":
        source["endpoint"]["parent"]["value"] = "0"
    elif field == "options":
        analysis["options"]["players"] = "underlying"
    elif field == "claim":
        analysis["claims"].clear()
    elif field == "checks":
        analysis["checks"].clear()
    elif field == "tier":
        body["tier"] = "withheld"
    # Simulate internally inconsistent synthetic rows, even when outer hashes agree.
    plan["plan_id"] = digest({k: v for k, v in plan.items() if k != "plan_id"})
    row.fingerprint, obs.fingerprint = digest(body), digest(source)
    with pytest.raises(Refusal) as exc:
        s.verify(row.id)
    assert exc.value.code == code
    assert s.reads == 1


@pytest.mark.parametrize(("fault", "code"), [
    ("observation", "unbound_logic"), ("plan", "unbound_logic"), ("hash", "unbound_logic"),
    ("reading", "intent_drift"), ("manifest", "intent_drift"), ("routes", "intent_drift"),
])
def test_learned_reading_must_still_reconstruct_from_both_seals(seal, fault, code):
    s, row, obs = seal(scoped=True)
    assert s.verify(row.id)["levels"]["intent"]["status"] == "verified"
    plan = row.body["plan"]
    trace = plan["context"]["intent"]
    if fault == "observation":
        del obs.body["binding"]["intent"]
    elif fault == "plan":
        del plan["context"]["intent"]
    elif fault == "hash":
        trace["request_hash"] = new_id()
    elif fault == "reading":
        trace["reading"]["clauses"][0]["quote"] = "X"
    elif fault == "manifest":
        trace["manifest"] = new_id()
    elif fault == "routes":
        del trace["routes"]
    plan["plan_id"] = digest({k: v for k, v in plan.items() if k != "plan_id"})
    row.fingerprint, obs.fingerprint = digest(row.body), digest(obs.body)
    with pytest.raises(Refusal) as exc:
        s.verify(row.id)
    assert exc.value.code == code


@pytest.mark.parametrize(("options", "grade", "expected_gap"), [
    ({"preferred": ["C02"]}, "degraded", "期望项缺口 1 项"),
    ({"operations": ["C02"]}, "withheld", "必需项缺口 1 项"),
    ({"reference": {"kind": "actual", "previous": True}}, "withheld", "必需项缺口 1 项"),
])
def test_replay_of_an_original_gap_does_not_upgrade_issuance(seal, options, grade, expected_gap):
    s, row, _ = seal(allow_partial=True, **options)
    levels = s.verify(row.id)["levels"]
    assert levels["issuance"]["status"] == "verified" and expected_gap in levels["issuance"]["reason"]
    assert row.body["tier"] == grade


def test_explicit_supplement_keeps_both_observation_coordinates(seal):
    s, row, obs = seal()
    plan, pins, origin = asyncio.run(followup.supplement_plan(s, ACTOR, row.id, AnalysisOptions(groups=["d"])))
    uid = asyncio.run(service.execute(s, ACTOR, plan.bound.request, plan_id=plan.plan["plan_id"], key=new_id(),
                                      pins=pins, origin=origin))
    response = s.verify(uid)
    assert response["levels"]["plan"]["status"] == "verified"
    assert response["levels"]["text"]["status"] == "not_applicable"
    assert {v["id"] for v in response["endpoints"]} == {obs.id, *s.rows[TallyRecord, uid].parents}
    assert s.reads == 2


def test_scoped_fixed_workflow_rechecks_bound_observation_without_inheriting_text(seal):
    s, row, obs = seal(scoped=True)
    q = Request.model_validate({**row.body["request"], "question": "", "implementation": obs.body["path"]})
    planned = asyncio.run(service.prepare(s, ACTOR, q, purpose="workflow"))
    origin = {"kind": "workflow", "node": "n", "anchor": row.id}
    uid = asyncio.run(service.execute(s, ACTOR, q, plan_id=planned.plan["plan_id"], key=new_id(),
                                      purpose="workflow", origin=origin))
    result = s.verify(uid)
    assert result["levels"]["plan"]["status"] == "verified"
    assert result["levels"]["intent"]["status"] == "not_applicable"
    assert result["endpoints"][0]["id"] == obs.id and s.reads == 1
    del obs.body["binding"]["intent"]
    obs.fingerprint = digest(obs.body)
    with pytest.raises(Refusal) as exc:
        s.verify(uid)
    assert exc.value.code == "unbound_logic"


def test_existing_observations_and_reports_do_not_claim_a_new_plan_or_intent(seal):
    s, row, obs = seal()
    uid = asyncio.run(followup.reanalyze(s, ACTOR, followup.Reuse(anchor=row.id, options=AnalysisOptions()), new_id()))
    levels = s.verify(uid)["levels"]
    assert all(levels[k]["status"] == "not_applicable" for k in ("text", "intent", "plan"))
    report = asyncio.run(reports.issue(s, ACTOR, reports.Issue(points=[row.id], key=new_id())))
    assert s.verify(report)["scope"] == "points_and_methods"
    assert "question" not in s.rows[TallyRecord, report].body["report"]["panels"][0]
    del s.rows[TallyMaterial, obs.id]
    for record_id in (report, uid):
        with pytest.raises(Refusal) as exc:
            s.verify(record_id)
        assert exc.value.code == "material_expired" and exc.value.status == 410
    assert s.reads == 1
