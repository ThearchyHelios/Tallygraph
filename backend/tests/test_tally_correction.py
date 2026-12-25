"""Only synthetic releases, facts and records in the unit test database."""
from itertools import product
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.api.deps import Principal
from app.db.base import SessionLocal, new_id, utcnow
from app.db.models_tally import TallyAction, TallyEvent, TallyHead, TallyRecord, TallyRelease
from app.tally.contracts import AnalysisOptions, Refusal, digest
from app.tally.host import actions, correction, followup, governance, records, reports, service
from app.tally.host.access import Release, event, signer
from app.tally.host.investigation import Inquiry
from app.tally.tae.investigation import assess
from app.tally.tae.version import allocate
from app.tally.tse import planning, qualified
from app.tally.tse.request import Request, member_scope, obligations
from app.tally.tsm import graph, predicates
from app.tally.tsm.binding import ApprovedReference, Definition, EvidenceBinding, InquiryScope
from app.tally.tsm.knowledge import Test as Atom
from app.tally.tsm.model import Hypothesis


P = Principal(username=None, mode="off", via="off")
PERIOD = {"start": "2024-02-02", "end": "2024-02-03"}
EARLIER = {"start": "2024-02-01", "end": "2024-02-02"}
PREVIOUS = {"kind": "actual", "previous": True}
AND = {"all": [0, 1]}
OR = {"any": [0, 1]}
EQUIVALENT = {"not": {"any": [{"not": 1}, {"not": 0}]}}


@pytest_asyncio.fixture
async def db():
    async with SessionLocal() as s:
        yield s


def definition(*, legacy=False):
    fact = dict(table="F", keys=["k"], day="d")
    roster = dict(fact, table="R")
    rule = dict(meaning="set", quote="basis", left=dict(op="sum", field="v"))
    proposal = dict(name="N", unit="u", fact=fact, roster=roster, axes={"a": "A", "b": "B"},
                    types={"v": "number"}, variants=[rule])
    tables = {t: dict(source_id=t, table=t, snapshot_id=new_id(), columns=dict.fromkeys("kdabv", "TEXT"))
              for t in ("F", "R")}
    state = dict(proposal=proposal, tables=tables, object="m" + new_id())
    d = graph.compile_rule(SimpleNamespace(id=new_id(), revision=1, state=state), 0, "u")
    if legacy:
        d.binding.uses.append("report")
        d.model.policy.allowed.append("C10")
        return Definition(model=d.model, binding=d.binding)
    return d


async def publish(db, d, previous=None):
    uid, family = new_id(), governance.family(d)
    version = previous.head.generation + 1 if previous else 1
    manifest = dict(release_id=uid, version=version, family=family, definition=d.wire(),
                    model_revision=new_id(), binding_revision=new_id(),
                    previous=previous.row.id if previous else None)
    row = TallyRelease(id=uid, **signer(P), version=version, family=family, manifest=manifest,
                       space_id=d.binding.space_id, object_id=d.model.object_id, binding_key=d.binding.key,
                       fingerprint=digest(manifest), draft_id=new_id())
    head = previous.head if previous else TallyHead(family=family)
    head.release_id, head.generation = uid, version
    db.add_all([head, row])
    await db.commit()
    return Release(row, head, d)


def seal(db, rel, kind, body, parents=(), purpose="explore", uid=None):
    action = TallyAction(id=new_id(), actor_id=signer(P)["actor_id"], release_id=rel.row.id,
                         kind=kind, purpose=purpose, state="committed", lease=new_id(), attempt=1, expires_at=utcnow(),
                         dedupe=new_id(), intent=new_id(), reserved={}, consumed={})
    db.add(action)
    material = {} if kind == "observation" else None
    return actions.seal(db, P, rel, action, kind=kind, body=body, parents=list(parents), uid=uid, material=material)


async def measure(db, rel, *, purpose="explore", origin=None, disabled=(), **options):
    d = rel.d
    defaults = dict(period=PERIOD, operations=["C01"])
    if isinstance(d, graph.Scoped):
        defaults.update(filters=[dict(dimension=k, members=["1"]) for k in d.model.dimensions], logic=AND)
    q = Request(release_id=rel.row.id, **{**defaults, **options})
    bound = planning.bind(d, q, purpose)
    points = {}
    if isinstance(d, graph.Scoped):
        raw = {"base": [], "expected": []}
        for day in (EARLIER["start"], PERIOD["start"]):
            for i, (x, y) in enumerate(product("01", repeat=2)):
                key = {"k": str(i), "d": day}
                for name, row in (("expected", key), ("base", dict(key, a=x, b=y, v=str(i + 1)))):
                    raw[name].append(dict(row=row, query_id=name, index=len(raw[name])))
        points, _, issue = qualified.compute(bound, q.groups, raw)
        assert not issue
    else:
        for side, window in bound.windows.items():
            points[side] = dict(window=window, groups=q.groups, parent={"value": "1"}, coverage={"base": {"complete": True}},
                                cells=[{"members": ["1"], "labels": ["s"], "value": "1"}] if q.groups else [])
    if isinstance(d, graph.Scoped):
        binding = {"obligations": obligations(d, q)}
        scope = digest([rel.row.id, "native", member_scope(q, d.program), {}])
    else:
        binding, scope = {}, "shared"
    for side, ep in points.items():
        ep.update(id=new_id(), release=rel.row.id, side=side, kind="actual", scope=scope,
                  coordinate=dict(side=side, output=d.model.output, cell="parent", path="native"))
        parents = [origin["observations"][side]] if (origin or {}).get("kind") == "supplement" else []
        seal(db, rel, "observation", dict(endpoint=ep, request=q.wire(), path="native", vector={}, receipts=[],
                                         binding=binding, origin=origin or {}), parents, purpose, uid=ep["id"])
    reference = points.get("reference") or service.reference_of(rel, points["target"], bound.approval)
    analysis = service.calculate(d.model, service.options_of(q), points["target"], reference,
                                 disabled=list(disabled), needs=service.demands(bound))
    endpoints = {k: ep["id"] for k, ep in points.items()}
    result = seal(db, rel, "analysis", dict(request=q.wire(), endpoints=endpoints, analysis=analysis,
                                           approval=bound.approval, tier="degraded" if disabled else "formal",
                                           origin=origin or {}),
                  endpoints.values(), purpose=purpose)
    await db.commit()
    return result


def endpoint(row, side="target"):
    return row.body["endpoints"][side]


async def change(db, old, new, operation=None):
    return await reports.correct(db, P, old, reports.Change(reason="review", replacement=new, operation=operation))


async def rejected(db, old, new, operation=None, code="different_coordinate"):
    with pytest.raises(Refusal) as error:
        await change(db, old, new, operation)
    assert (error.value.status, error.value.code) == (422, code)
    assert not await records.notices(db, await records.load(db, P, old))
    return error.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["analysis", "observation", "claim"])
@pytest.mark.parametrize("logic", [AND, EQUIVALENT])
async def test_correction_checks_the_entire_tree_before_writing(db, path, logic):
    rel = await publish(db, definition())
    old = await measure(db, rel)
    different = await measure(db, rel, logic=OR)
    wrong_period = await measure(db, rel, period=EARLIER)
    same = await measure(db, rel, logic=logic)
    assert [r.body["analysis"]["claims"][0]["payload"]["value"] for r in
            (old, different, wrong_period, same)] == ["4", "9", "4", "4"]
    op = "C01" if path == "claim" else None

    def select(row):
        return endpoint(row) if path == "observation" else row.id

    before = await records.load(db, P, old.id)
    fingerprints = {k: v.fingerprint for k, v in before.items()}
    for invalid in (different, wrong_period):
        await rejected(db, select(old), select(invalid), op)
        assert not await records.notices(db, before)
    event = await change(db, select(old), select(same), op)
    assert event["details"] == dict(replacement=select(same), operations=[op] if op else [])
    assert (await change(db, select(old), select(same), op))["id"] == event["id"]
    db.expire_all()
    after = await records.load(db, P, next(iter(before)))
    updates = await records.notices(db, after)
    assert [e["id"] for e in updates] == [event["id"]]
    assert records.validity(old, updates, after)["invalidated"] == ["C01"]
    assert {k: digest(v.body) for k, v in after.items()} == fingerprints
    assert not await records.notices(db, await records.load(db, P, event["details"]["replacement"]))

def test_typed_equivalence_and_unknown_are_independent_of_current_rows():
    d = definition()
    a, b = d.model.dimensions
    d.program.domains["a"] = predicates.domain("TEXT", "number")
    d.program.domains["b"] = predicates.domain("TEXT", "code")

    def expr(logic, *terms):
        filters = [dict(dimension=role, members=members) for role, *members in terms]
        q = Request(release_id="r", period=PERIOD, logic=logic, filters=filters)
        return correction._query(d, q)

    def same(left, right):
        correction._equivalent(left, right, correction._Budget())

    same(expr(0, (a, "1", "2")), expr(OR, (a, "1.00"), (a, "02")))
    same(expr(0, (a, "1")), expr(AND, (a, "1", "2"), (a, "3", "1")))
    same(expr(0, (a, "1")), expr({"any": [0, {"all": [1, 2]}]}, (a, "1"), (a, "1"), (b, "0")))
    with pytest.raises(Refusal, match="真值"):
        same(expr(0, (b, "01")), expr(0, (b, "1")))
    with pytest.raises(Refusal, match="真值"):
        same(expr({"not": 0}, (a, "1")), expr(0, (a, "1")))
    # Excluded middle is UNKNOWN at NULL, whereas no restriction is TRUE.
    with pytest.raises(Refusal, match="真值"):
        same(expr({"any": [0, {"not": 1}]}, (a, "1"), (a, "1")), expr(None))
    with pytest.raises(Refusal):
        expr({"any": [0, 0]}, (a, "1"), (a, "2"))


def test_rule_proof_uses_typed_order_and_explicit_nulls():
    pg = definition().program

    def term(op, *values):
        return Atom(field="v", op=op, values=list(values))

    def same(left, right):
        correction._equivalent(correction._rule(pg, left), correction._rule(pg, right), correction._Budget())

    same([[term("ge", "10")]], [[term("eq", 10)], [term("gt", "10.0")]])
    same([], [[term("is_null")], [term("present")]])
    with pytest.raises(Refusal):
        same([[term("gt", 2)]], [[term("gt", 10)]])
    with pytest.raises(Refusal):
        same([[term("present")]], [[term("gt", 2)], [term("le", 2)]])


def test_large_proof_is_bounded_but_structural_equivalence_is_linear():
    atoms = [dict(dimension="x" + str(i), members=["v"]) for i in range(32)]
    indexes = list(range(len(atoms)))
    d = definition()
    q = Request(release_id="r", period=PERIOD, filters=atoms)
    for atom in atoms:
        name = atom["dimension"]
        d.program.roles[name] = name
        d.program.domains[name] = predicates.domain("TEXT")
        d.program.slots[name] = name

    def compare(logic):
        correction._equivalent(correction._query(d, q), correction._query(
            d, q.model_copy(update={"logic": logic})), correction._Budget())

    compare({"not": {"any": [{"not": i} for i in reversed(indexes)]}})
    with pytest.raises(Refusal, match="上限") as err:
        compare({"any": indexes})
    assert err.value.code == "different_coordinate"


@pytest.mark.asyncio
async def test_purpose_time_reference_and_goals(db):
    rel = await publish(db, definition(legacy=True))
    old = await measure(db, rel)
    another = await publish(db, definition(legacy=True))
    await rejected(db, old.id, (await measure(db, another)).id, code="wrong_release")
    for options in [
        dict(purpose="workflow", origin={"node": "x"}),
        dict(purpose="restate", origin={"original": old.id}),
        dict(as_of="2024-03-01T00:00:00Z"),
        dict(reference=PREVIOUS), dict(groups=[next(iter(rel.d.model.dimensions))]),
        dict(preferred=["C02"]), dict(operations=["C07"]), dict(method="integral"),
        dict(players="underlying"), dict(search={"support": 2}),
    ]:
        new = await measure(db, rel, **options)
        await rejected(db, old.id, new.id)
        await rejected(db, endpoint(old), endpoint(new))
    # The reference and the standalone target have the exact same day.
    paired = await measure(db, rel, reference=PREVIOUS)
    single = await measure(db, rel, period=EARLIER)
    await rejected(db, endpoint(paired, "reference"), endpoint(single))
    await rejected(db, old.id, single.id, "C08", "not_claim")


@pytest.mark.asyncio
async def test_actual_endpoint_role_and_cutoff_when_reusing_points(db):
    rel = await publish(db, definition(legacy=True))
    old = await measure(db, rel, reference=PREVIOUS)
    target = await measure(db, rel)
    for cutoff in ("2024-03-01T00:00:00Z", None):
        ref = await measure(db, rel, period=EARLIER, as_of=cutoff)
        reuse = followup.Reuse(anchor=target.id, reference_id=endpoint(ref),
                               options=AnalysisOptions(operations=["C01"]))
        uid = await followup.reanalyze(db, P, reuse, new_id())
        assert (await records.original(db, uid)).body["tier"] == "formal"
        if cutoff:
            await rejected(db, old.id, uid)
        else:
            event = await change(db, old.id, uid)
            assert event["details"]["replacement"] == uid


async def report(db, rel, *parents):
    panels = [reports.panel(r, await records.load(db, P, r.id)) for r in parents]
    body = reports.compose(panels)
    row = seal(db, rel, "report", dict(report=body, tier=body["tier"]), [r.id for r in parents], "report")
    await db.commit()
    return row


@pytest.mark.asyncio
async def test_republication_is_allowed_but_changed_population_is_not(db):
    d = definition(legacy=True)
    one = await publish(db, d)
    original = await measure(db, one)
    old_report = await report(db, one, original)
    two = await publish(db, d, one)
    same = await measure(db, two)
    same_report = await report(db, two, same)
    unrelated = await measure(db, two, period=EARLIER)
    other_report = await report(db, two, unrelated)
    changed = d.model_copy(deep=True)
    changed.model.population = "subset"
    three = await publish(db, changed, two)
    different = await measure(db, three)
    changed_report = await report(db, three, different)
    await rejected(db, original.id, different.id)
    await rejected(db, endpoint(original), endpoint(different))
    await rejected(db, old_report.id, changed_report.id)
    await rejected(db, old_report.id, other_report.id)
    # An intermediate break must not disappear when the final text is restored.
    restored = await publish(db, d, three)
    await rejected(db, original.id, (await measure(db, restored)).id)
    await change(db, old_report.id, same_report.id)
    await change(db, original.id, same.id)


@pytest.mark.asyncio
async def test_reviewed_slot_continuity_and_local_qualification(db):
    d = definition()
    first = await publish(db, d)
    original = await measure(db, first)
    revised = d.model_copy(deep=True)
    pg = revised.program
    pg.evidence = {"previous": first.row.id, "continuity": {k: k for k in pg.domains}}
    pg.study = new_id()
    pg.rule.meaning = revised.model.population = "updated description"
    second = await publish(db, revised, first)
    same = await measure(db, second, logic=EQUIVALENT)
    for drift in ("global", "local", "slot", "time"):
        changed = revised.model_copy(deep=True)
        pg = changed.program
        pg.evidence["previous"] = second.row.id
        if drift in {"global", "local"}:
            condition = [[Atom(field="v", op="gt", values=[0])]]
            if drift == "global":
                pg.rule.population = condition
            else:
                pg.rule.left.where = condition
        else:
            key = "d" if drift == "time" else "v"
            pg.evidence["continuity"][key] = None
            pg.slots[key] = new_id()
        third = await publish(db, changed, second)
        await rejected(db, original.id, (await measure(db, third)).id)
    await change(db, original.id, same.id)

@pytest.mark.asyncio
async def test_version_correction_pins_both_ordered_releases_and_mode(db):
    d = definition(legacy=True)
    one = await publish(db, d)
    a = await measure(db, one)
    two = await publish(db, d, one)
    b = await measure(db, two)
    three = await publish(db, d, two)
    c = await measure(db, three)

    async def version(start, mode="ordered"):
        parents = [endpoint(start), endpoint(c)]
        q = dict(old=parents[0], new=parents[1], mode=mode)
        cells = {i + j: dict(input=parents[int(j)], rules=[start, c][int(i)].release_id, value="1")
                 for i, j in product("01", repeat=2) if i + j != "10" or mode == "symmetric"}
        result = allocate(d.model, cells, mode)
        row = seal(db, three, "version", dict(request=q, version_analysis=result), parents, "restate")
        await db.commit()
        return row

    old = await version(a)
    await rejected(db, old.id, (await version(b)).id)
    await rejected(db, old.id, (await version(a, "symmetric")).id)
    await change(db, old.id, (await version(a)).id)


def investigation_definition():
    d = definition(legacy=True)
    role = next(iter(d.model.dimensions))
    d.model.hypotheses["h"] = Hypothesis(label="h", subject=role, proposition="p", alternative="q",
                                          support=["yes"], contradict=["no"], evidence_limit="event")
    d.binding.evidence["h"] = [EvidenceBinding(source_id="e", table="t", subject="k", event_id="i",
                                                start="s", end="e", known_at="t", status="v", proof="p")]
    d.binding.inquiry_scopes["i"] = InquiryScope(label="i", hypothesis="h", subject="1", authority="a",
                                                  start="2024-02-01T00:00:00Z", end="2024-02-03T00:00:00Z")
    return d


async def inquiry(db, rel, anchor=None, known_at="2024-02-03T01:00:00Z"):
    rule = rel.d.model.hypotheses["h"]
    fields = dict(anchor=anchor.id) if anchor else dict(scope_id="i", release_id=rel.row.id)
    q = Inquiry(**fields, hypothesis="h", subject="1", start="2024-02-02T00:00:00Z",
                end="2024-02-02T01:00:00Z", known_at=known_at)
    context = dict(anchor_point=endpoint(anchor) if anchor else None, role=rule.subject,
                   request=q.wire(), coverage=[], asset=None)
    body = dict(request=q.wire(), vector={}, investigation=assess(rule, [], context=context))
    row = seal(db, rel, "investigation", body, [anchor.id] if anchor else [], "investigation")
    await db.commit()
    return row


@pytest.mark.asyncio
async def test_inquiries_bind_knowledge_time_and_anchor_through_report(db):
    rel = await publish(db, investigation_definition())
    direct = await inquiry(db, rel)
    late = await inquiry(db, rel, known_at="2024-02-04T00:00:00Z")
    await rejected(db, direct.id, late.id)
    await change(db, direct.id, (await inquiry(db, rel)).id)
    groups = [rel.d.model.hypotheses["h"].subject]
    first = await inquiry(db, rel, await measure(db, rel, groups=groups))
    second = await inquiry(db, rel, await measure(db, rel, groups=groups, reference=PREVIOUS))
    await rejected(db, first.id, second.id)
    original = await report(db, rel, first)
    different = await report(db, rel, second)
    await rejected(db, original.id, different.id)
    same = await inquiry(db, rel, await measure(db, rel, groups=groups))
    await change(db, first.id, same.id)
    assert len(await records.notices(db, await records.load(db, P, original.id))) == 1


@pytest.mark.asyncio
async def test_reference_correction_spares_target_only_claims_and_inquiries(db):
    rel = await publish(db, investigation_definition())
    groups = [rel.d.model.hypotheses["h"].subject]
    target = await measure(db, rel, groups=groups)
    # A reused, ungrouped reference supplies the comparison but cannot
    # participate in the independently verified target partition.
    ref = await measure(db, rel, period=EARLIER)
    options = AnalysisOptions(groups=groups)
    reuse = followup.Reuse(anchor=target.id, reference_id=endpoint(ref), options=options)
    uid = await followup.reanalyze(db, P, reuse, new_id())
    paired = await records.original(db, uid)
    case = await inquiry(db, rel, paired)
    document = await report(db, rel, case)
    claims = {c["kind"]: c["basis"] for c in paired.body["analysis"]["claims"]}
    assert claims == {"C01": [endpoint(target)], "C02": [endpoint(target)],
                      "C04": [endpoint(target), endpoint(ref)]}
    revised = await measure(db, rel, period=EARLIER)
    await change(db, endpoint(ref), endpoint(revised))
    deps = await records.load(db, P, uid)
    state = records.validity(paired, await records.notices(db, deps), deps)
    assert state["invalidated"] == ["C04"]
    assert state["remaining"] == ["C01", "C02"]
    for row in (target, revised, case, document):
        assert not await records.notices(db, await records.load(db, P, row.id))
    await change(db, endpoint(target), None)
    for row in (case, document):
        events = await records.notices(db, await records.load(db, P, row.id))
        assert [e["record_id"] for e in events] == [endpoint(target)]


@pytest.mark.asyncio
async def test_operation_propagation_is_limited_to_its_dependencies(db):
    rel = await publish(db, definition())
    options = dict(groups=[next(iter(rel.d.model.dimensions))], reference=PREVIOUS, operations=["C03", "C05"])
    old = await measure(db, rel, **options)
    new = await measure(db, rel, **{**options, "operations": ["C05", "C03"]})
    change_id = (await change(db, old.id, new.id, "C02"))["id"]
    deps = await records.load(db, P, old.id)
    state = records.validity(old, await records.notices(db, deps), deps)
    assert state["invalidated"] == ["C02", "C03", "C05"]
    assert state["remaining"] == ["C01", "C04"]
    assert all(c["events"] == ([] if c["valid"] else [change_id]) for c in state["claims"])
    await records.ensure_usable(db, deps, {"C04"})
    with pytest.raises(Refusal) as error:
        await records.ensure_usable(db, deps, {"C03"})
    assert error.value.code == "withdrawn"
    for uid in old.parents + [new.id]:
        assert not await records.notices(db, await records.load(db, P, uid))


@pytest.mark.asyncio
async def test_supplement_lineage_and_indirect_comparison_claims(db):
    rel = await publish(db, definition())
    options = dict(groups=[next(iter(rel.d.model.dimensions))], reference=PREVIOUS, operations=["C03", "C05"])
    parent = await measure(db, rel, **options)
    inherited = dict(kind="supplement", anchor=parent.id, observations=parent.body["endpoints"])
    child = await measure(db, rel, origin=inherited, **options)
    # A supplement inherits the very observation that would be invalidated.
    await rejected(db, endpoint(parent), endpoint(child))
    replacement = await measure(db, rel, **options)
    event = await change(db, endpoint(parent, "reference"), endpoint(replacement, "reference"))
    for row in (parent, child):
        deps = await records.load(db, P, row.id)
        state = records.validity(row, await records.notices(db, deps), deps)
        assert state["invalidated"] == ["C02", "C03", "C04", "C05"]
        assert state["remaining"] == ["C01"]
        assert all(c["events"] == [event["id"]] for c in state["claims"] if not c["valid"])


@pytest.mark.asyncio
async def test_replacement_must_actually_supply_the_selected_claim(db):
    rel = await publish(db, definition())
    options = dict(groups=[next(iter(rel.d.model.dimensions))], preferred=["C03"])
    old = await measure(db, rel, **options)
    limited = await measure(db, rel, disabled=["C03"], **options)
    await rejected(db, old.id, limited.id, "C03", "missing_claim")
    await rejected(db, old.id, limited.id)
    revised = await measure(db, rel, **options)
    await change(db, old.id, revised.id, "C03")


@pytest.mark.asyncio
async def test_logically_equivalent_member_routes_and_opaque_codes(db):
    rel = await publish(db, definition())
    a, b = rel.d.program.roles
    original = await measure(db, rel)
    reordered = [dict(dimension=b, members=["0"], op="exclude"),
                 dict(dimension=a, members=["1", "1"], wording="select")]
    # Same current membership, but an unseen code also satisfies the
    # exclusion. The two opaque text predicates are not interchangeable.
    ambiguous = await measure(db, rel, filters=reordered)
    await rejected(db, original.id, ambiguous.id)
    reordered[0]["members"] = ["1"]
    same = await measure(db, rel, filters=reordered, logic={"all": [1, {"not": 0}]})
    await change(db, original.id, same.id)


@pytest.mark.asyncio
async def test_report_with_an_explicit_panel_tracks_it_even_if_another_cites_only_the_target(db):
    rel = await publish(db, investigation_definition())
    groups = [rel.d.model.hypotheses["h"].subject]
    paired = await measure(db, rel, groups=groups, reference=PREVIOUS)
    case = await inquiry(db, rel, paired)
    only_case = await report(db, rel, case)
    mixed = await report(db, rel, case, paired)
    newer = await measure(db, rel, groups=groups, reference=PREVIOUS)
    event = await change(db, paired.id, newer.id, "C04")
    for row in (case, only_case):
        assert not await records.notices(db, await records.load(db, P, row.id))
    assert [e["id"] for e in await records.notices(db, await records.load(db, P, mixed.id))] == [event["id"]]


@pytest.mark.asyncio
async def test_approved_reference_identity_and_revision(db):
    d = definition(legacy=True)
    target = ApprovedReference(kind="target", label="goal", revision="v1", authority="a",
                               period=PERIOD, value="1", unit=d.model.unit)
    d.binding.references = {"x": target, "y": target}
    one = await publish(db, d)
    ref = dict(kind="target", approved_id="x")
    old = await measure(db, one, reference=ref)
    other = await measure(db, one, reference=dict(ref, approved_id="y"))
    await rejected(db, old.id, other.id)
    await rejected(db, endpoint(old), endpoint(other))
    same = await measure(db, one, reference=ref)
    changed = d.model_copy(deep=True)
    changed.binding.references["x"].revision = "v2"
    two = await publish(db, changed, one)
    await rejected(db, old.id, (await measure(db, two, reference=ref)).id)
    await change(db, old.id, same.id)


@pytest.mark.asyncio
async def test_legacy_member_mapping_is_distinct_from_its_label_and_batch(db):
    d = definition(legacy=True)
    role = next(iter(d.model.dimensions))
    options = dict(filters=[dict(dimension=role, members=["1"])])
    one = await publish(db, d)
    first = await measure(db, one, **options)
    renamed = d.model_copy(deep=True)
    renamed.model.dimensions[role].label = "alias"
    renamed.binding.implementations[0].facts["base"].snapshot_id = new_id()
    two = await publish(db, renamed, one)
    same = await measure(db, two, **options)
    remapped = renamed.model_copy(deep=True)
    remapped.binding.implementations[0].facts["base"].roles[role].column = "z"
    three = await publish(db, remapped, two)
    await rejected(db, first.id, (await measure(db, three, **options)).id)
    await change(db, first.id, same.id)


async def prior_event(db, source, replacement, operations=()):
    # Seed an append-only event as written by the earlier handler. No update
    # or migration of the records, event, or material is part of this test.
    row = event(P, source, "corrected", "private note", replacement=replacement, operations=list(operations))
    db.add(row)
    await db.commit()
    return row.id


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["analysis", "observation", "claim"])
async def test_historical_counterexample_is_audit_only_then_same_question_can_be_corrected(db, path):
    rel = await publish(db, definition())
    old = await measure(db, rel)
    other = await measure(db, rel, logic=OR)
    valid = await measure(db, rel, logic=EQUIVALENT)
    old_analysis, old_point = old.id, endpoint(old)
    subject, peer, replacement = [endpoint(r) if path == "observation" else r.id for r in (old, other, valid)]
    ops = ["C01"] if path == "claim" else []
    originals = {k: row.fingerprint for k, row in (await records.load(db, P, old_analysis)).items()}
    eid = await prior_event(db, subject, peer, ops)
    db.expire_all()
    for key in (old_analysis, old_point):
        view = await records.present(db, P, key)
        assert view["validity"]["state"] == "original" and not view["notices"]
        assert not view["validity"]["invalidated"]
        if key == subject or key == old_analysis:
            warning, = view["excluded_corrections"]
            assert set(warning) == {"id", "reason"} and warning["id"] == eid
            assert "逻辑" in warning["reason"] and peer not in str(warning) and "private note" not in str(warning)
        else:
            assert "excluded_corrections" not in view
    deps = await records.load(db, P, old_analysis)
    await records.ensure_usable(db, deps, {"C01"})
    reuse = followup.Reuse(anchor=old_analysis, options=AnalysisOptions(operations=["C01"]))
    reused = await followup.reanalyze(db, P, reuse, new_id())
    assert (await records.present(db, P, reused))["validity"]["state"] == "original"
    assert (await records.present(db, P, old_analysis))["tier"] == "formal"
    assert "excluded_corrections" not in await records.present(db, P, peer)
    # An invalid old link does not grant permission to register another one.
    await rejected(db, subject, peer, ops[0] if ops else None)
    valid_event = await change(db, subject, replacement, ops[0] if ops else None)
    db.expire_all()
    after = await records.present(db, P, old_analysis)
    assert [item["id"] for item in after["excluded_corrections"]] == [eid]
    assert [n["id"] for n in after["notices"]] == [valid_event["id"]]
    assert after["validity"]["invalidated"] == ["C01"]
    assert after["validity"]["claims"][0]["events"] == [valid_event["id"]]
    expected_state = "changed" if path == "observation" else "original"
    assert (await records.present(db, P, reused))["validity"]["state"] == expected_state
    stored = await db.get(TallyEvent, eid)
    assert (stored.kind, stored.subject_id, stored.reason) == ("corrected", subject, "private note")
    assert stored.details == dict(replacement=peer, operations=ops)
    assert {k: digest(r.body) for k, r in (await records.load(db, P, old_analysis)).items()} == originals


@pytest.mark.asyncio
@pytest.mark.parametrize("logic", [AND, EQUIVALENT, None])
async def test_effective_history_including_withdrawal_still_blocks_conflicts(db, logic):
    rel = await publish(db, definition())
    old = await measure(db, rel)
    if logic is None:
        active = (await change(db, old.id, None))["id"]
    else:
        valid = await measure(db, rel, logic=logic)
        active = await prior_event(db, old.id, valid.id)
    after = await records.present(db, P, old.id)
    assert [n["id"] for n in after["notices"]] == [active]
    assert "excluded_corrections" not in after and after["validity"]["invalidated"] == ["C01"]
    with pytest.raises(Refusal) as err:
        await change(db, old.id, (await measure(db, rel)).id)
    assert (err.value.status, err.value.code) == (409, "already_changed")


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertainty", ["budget", "authorization", "expired", "fingerprint", "release", "missing"])
async def test_unprovable_history_never_restores_an_original(db, monkeypatch, uncertainty):
    rel = await publish(db, definition())
    old = await measure(db, rel)
    same = await measure(db, rel)
    peer = await measure(db, rel, logic=OR)
    replacement = peer.id
    if uncertainty == "budget":
        budget = correction._Budget(remaining=0)
        monkeypatch.setattr(correction, "_Budget", lambda: budget)
    elif uncertainty == "authorization":
        async def denied(*args, **kwargs):
            raise Refusal("permission_changed", "denied", status=403)
        monkeypatch.setattr(correction, "validate_actor", denied)
    elif uncertainty in {"expired", "fingerprint"}:
        # Create a separate invalid fixture without editing a sealed record.
        attrs = {c.name: getattr(peer, c.name) for c in TallyRecord.__table__.columns}
        attrs["id"] = replacement = new_id()
        attrs["body"] = dict(peer.body, id=replacement)
        if uncertainty == "expired":
            attrs["expires_at"] = utcnow()
            attrs["body"]["expires_at"] = attrs["expires_at"].isoformat()
            attrs["fingerprint"] = digest(attrs["body"])
        db.add(TallyRecord(**attrs))
    elif uncertainty == "release":
        different = await publish(db, rel.d, rel)
        replacement = (await measure(db, different, logic=OR)).id
    elif uncertainty == "missing":
        replacement = new_id()
    prior = await prior_event(db, old.id, replacement)
    view = await records.present(db, P, old.id)
    assert "excluded_corrections" not in view
    assert [e["id"] for e in view["notices"]] == [prior]
    assert view["validity"]["state"] == "changed"
    with pytest.raises(Refusal) as err:
        await change(db, old.id, same.id)
    assert err.value.code == "already_changed"


@pytest.mark.asyncio
async def test_interrupted_reference_approval_blocks_only_that_question(db):
    d = definition(legacy=True)
    d.binding.references["x"] = ApprovedReference(kind="target", label="goal", revision="v1", authority="a",
                                                   period=PERIOD, value="1", unit=d.model.unit)
    one = await publish(db, d)
    ref = dict(kind="target", approved_id="x")
    original = await measure(db, one, reference=ref)
    original_report = await report(db, one, original)
    unrelated = await measure(db, one)
    middle = d.model_copy(deep=True)
    middle.binding.references = {}
    two = await publish(db, middle, one)
    restored = await publish(db, d, two)
    candidate = await measure(db, restored, reference=ref)
    await rejected(db, original.id, candidate.id)
    await rejected(db, endpoint(original), endpoint(candidate))
    await rejected(db, original_report.id, (await report(db, restored, candidate)).id)
    await change(db, unrelated.id, (await measure(db, restored)).id)


@pytest.mark.asyncio
@pytest.mark.parametrize("change_kind", ["scope", "rule", "evidence"])
async def test_interrupted_inquiry_approval_blocks_only_affected_cases(db, change_kind):
    d = investigation_definition()
    one = await publish(db, d)
    direct = await inquiry(db, one)
    options = dict(groups=[d.model.hypotheses["h"].subject])
    first = await measure(db, one, **options)
    anchored = await inquiry(db, one, first)
    middle = d.model_copy(deep=True)
    if change_kind == "scope":
        middle.binding.inquiry_scopes = {}
    elif change_kind == "rule":
        middle.model.hypotheses["h"].proposition = "different"
    else:
        middle.binding.evidence["h"][0].table = "other"
    two = await publish(db, middle, one)
    restored = await publish(db, d, two)
    await rejected(db, direct.id, (await inquiry(db, restored)).id)
    second = await measure(db, restored, **options)
    candidate = await inquiry(db, restored, second)
    if change_kind == "scope":
        await change(db, anchored.id, candidate.id)
    else:
        await rejected(db, anchored.id, candidate.id)
    await change(db, first.id, second.id)


@pytest.mark.asyncio
async def test_inconsistent_observation_binding_is_not_a_counterexample(db):
    rel = await publish(db, definition())
    old = await measure(db, rel)
    different = await measure(db, rel, logic=OR)
    source = await records.original(db, endpoint(old))
    other = await records.original(db, endpoint(different))
    key = new_id()
    # Synthetic inconsistency inside a new seal with a valid outer fingerprint.
    body = dict(other.body, binding=source.body["binding"], endpoint=dict(other.body["endpoint"], id=key))
    seal(db, rel, "observation", body, uid=key)
    active = await prior_event(db, source.id, key)
    view = await records.present(db, P, old.id)
    assert view["validity"]["invalidated"] == ["C01"]
    assert [e["id"] for e in view["notices"]] == [active]
    assert "excluded_corrections" not in view


@pytest.mark.asyncio
async def test_interrupted_operation_checks_issued_claims_and_report_but_not_unrelated_value(db):
    d = investigation_definition()
    d.binding.references["x"] = ApprovedReference(kind="target", label="goal", revision="v1", authority="a",
                                                   period=PERIOD, value="1", unit=d.model.unit)
    options = dict(reference=dict(kind="target", approved_id="x"), groups=[d.model.hypotheses["h"].subject])
    one = await publish(db, d)
    old = await measure(db, one, **options)
    original = await report(db, one, old)
    case = await inquiry(db, one, old)
    optional = await measure(db, one, preferred=["C04"], disabled=["C04"])
    middle = d.model_copy(deep=True)
    middle.model.policy.allowed.remove("C04")
    two = await publish(db, middle, one)
    three = await publish(db, d, two)
    new = await measure(db, three, **options)
    replacement = await report(db, three, new)
    for row in (old, new):
        assert "C04" in {c["kind"] for c in row.body["analysis"]["claims"]}
    assert "C04" in await rejected(db, old.id, new.id, "C04")
    assert "C04" in await rejected(db, old.id, new.id)
    assert "C04" in await rejected(db, original.id, replacement.id)
    # The investigation used the grouped target, not its comparison.
    await change(db, case.id, (await inquiry(db, three, new)).id)
    assert [c["kind"] for c in optional.body["analysis"]["claims"]] == ["C01"]
    limited = await measure(db, three, preferred=["C04"], disabled=["C04"])
    await change(db, optional.id, limited.id)
    await change(db, old.id, new.id, "C01")


@pytest.mark.asyncio
async def test_interrupted_prerequisite_of_selected_operation_does_not_block_withdrawal(db):
    d = definition()
    options = dict(groups=[next(iter(d.model.dimensions))], reference=PREVIOUS, operations=["C05"])
    one = await publish(db, d)
    old = await measure(db, one, **options)
    middle = d.model_copy(deep=True)
    middle.model.policy.allowed.remove("C04")
    two = await publish(db, middle, one)
    three = await publish(db, d, two)
    new = await measure(db, three, **options)
    assert "C04" in await rejected(db, old.id, new.id, "C05")
    assert (await change(db, old.id, None, "C05"))["kind"] == "withdrawn"


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["report", "explore"])
async def test_purpose_gap_only_blocks_objects_using_it(db, purpose):
    d = definition(legacy=True)
    one = await publish(db, d)
    old = await measure(db, one)
    original = await report(db, one, old)
    middle = d.model_copy(deep=True)
    middle.binding.uses.remove(purpose)
    two = await publish(db, middle, one)
    three = await publish(db, d, two)
    new = await measure(db, three)
    replacement = await report(db, three, new)
    assert "用途" in await rejected(db, original.id, replacement.id)
    if purpose == "explore":
        assert "用途" in await rejected(db, endpoint(old), endpoint(new))
        assert "用途" in await rejected(db, old.id, new.id, "C01")
    else:
        await change(db, old.id, new.id)


@pytest.mark.asyncio
async def test_runtime_pause_does_not_change_publication_permissions(db):
    d = definition(legacy=True)
    one = await publish(db, d)
    old = await measure(db, one, reference=PREVIOUS)
    two = await publish(db, d, one)
    new = await measure(db, two, reference=PREVIOUS)
    two.head.paused, two.head.disabled = True, ["C04"]
    await db.commit()
    await change(db, old.id, new.id, "C04")


@pytest.mark.asyncio
async def test_reused_reference_purpose_is_required_only_for_claims_that_cite_it(db):
    async def paired(rel):
        target = await measure(db, rel)
        source = await measure(db, rel, period=EARLIER, purpose="workflow", origin={"node": "n"})
        reuse = followup.Reuse(anchor=target.id, reference_id=endpoint(source),
                               options=AnalysisOptions(operations=["C01"]))
        return await followup.reanalyze(db, P, reuse, new_id())

    d = definition(legacy=True)
    one = await publish(db, d)
    original = await paired(one)
    middle = d.model_copy(deep=True)
    middle.binding.uses.remove("workflow")
    two = await publish(db, middle, one)
    three = await publish(db, d, two)
    replacement = await paired(three)
    assert "用途" in await rejected(db, original, replacement, "C04")
    await change(db, original, replacement, "C01")
