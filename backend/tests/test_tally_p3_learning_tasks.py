"""Narrow learning tasks tested through real SDK serialization and isolated unsigned studies."""
import json
import sqlite3
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import httpx2
import pytest
from pydantic import ValidationError

from app.tally.contracts import digest
from app.tally.host import active_learning, agent, learn_reextract, learn_tasks, learning
from tests.test_tally_m1_registration import proposed, structural
from tests.test_tally_learning_runtime import task
from tests.test_tally_p3_model_output import proposal
from tests.test_tally_p3_native_tools import call, configured, menu, submit
from tests.test_tally_p4_reextract import begin, isolated, opened
from tests.test_tally_r4_guard_models import wire


def tasks(state, usage):
    run = state["learning_tasks"]
    assert run["version"] == usage["learning_tasks"] == digest({k: v for k, v in run.items() if k != "version"})
    assert run["action"] == usage["action"]
    assert set(run["nodes"]) == set(learn_tasks.DEPENDENCIES)
    for key, parents in learn_tasks.DEPENDENCIES.items():
        node = run["nodes"][key]
        assert node["parents"] == {p: run["nodes"][p]["fingerprint"] for p in parents}
        assert node["runs"] >= 1 and node["output"]
    return run["nodes"]


async def test_one_packet_supplies_six_separately_bound_results_without_forcing_six_calls(configured, wire):
    t = configured
    wire.responses.extend([submit(t), submit(t)])
    state, event, usage = await begin(t)
    report = tasks(state, usage)
    assert learn_reextract.verify(event, usage)
    assert len(wire.requests) == 2 and all(n["runs"] == 1 for n in report.values())
    assert [m["task"] for m in usage["models"]] == ["rules", "independent"]
    assert state["learning_tasks"]["draft"]["options"][0]["positions"][:3] == ["goal", "fact", "fact.day"]
    assert state["learning_tasks"]["draft"]["contrasts"]
    assert "signed" not in state["mandate"]
    assert "learning_tasks" not in wire.requests[-1].content.decode()


def invalid(t, name):
    obj = proposal(t)
    if name == "relations":
        obj["fact"]["keys"] = ["not_visible"]
    elif name == "fields":
        obj["axes"] = [{"key": "not_visible", "value": "axis"}]
    elif name == "rules":
        obj["variants"][0]["left"].update(field="seq")
    else:
        obj["grounding"]["claims"][0]["quote"] = "not_in_this_material"
    return obj


@pytest.mark.parametrize(("change", "field"), [
    (dict(basis={"fact.table": "T1.amount"}), "basis.fact.table"),
    (dict(aside=[dict(quote="SUM(T1.amount)", reason="计量")]), "aside[0].quote"),
    (dict(issues=[dict(slot="scope", quote="SUM(T1.amount)")]), "issues[0].quote"),
    (dict(grounding=dict(version=1, claims=[dict(kind="measure", slot="time", quote="αβ")])),
     "grounding.claims[0].slot"),
    (dict(grounding=dict(version=1, claims=[dict(kind="requirement", slot="scope", quote="αβ", table="T2")])),
     "grounding.claims[0].table"),
    (dict(axes={"d": "业务日"}), "axes"),
    (dict(types={"id": "identity"}), "types[0].key"),
])
def test_candidate_repair_identifies_location_without_echoing_generated_notes(change, field):
    obj = dict(proposed(), roster=None, **change)
    with pytest.raises(agent.Repair) as error:
        active_learning.candidate(structural(), obj)
    assert field in str(error.value) and "SUM(T1.amount)" not in str(error.value)


@pytest.mark.parametrize(("parent", "column", "value", "visible"), [
    ("types", "meaning", "unsupported", True),
    ("axes", "unit", "bad", False),
    ("axes", "fact", "", True),
    ("types", "name", "number", False),
])
def test_field_component_errors_keep_private_keys_below_their_parent(parent, column, value, visible):
    raw = proposed()
    raw[parent] = {column: value}
    raw["variants"][0]["population"] = {"any": []}
    columns = structural()["tables"]["T1"]["columns"]
    if visible:
        columns[column] = "TEXT"
    with pytest.raises(ValidationError) as error:
        learn_tasks._fields(raw, columns, raw["fact"])
    assert error.value.errors()[0]["loc"][:2] == (parent, column)
    diagnostic = active_learning.proposal_diagnostic(error.value, {"diagnostic": {}})
    assert diagnostic.field_path == parent + ".*"
    assert diagnostic.field_path in diagnostic.detail and column not in diagnostic.detail


@pytest.mark.parametrize(("error", "task_name", "path"), [
    ("identity", "fields", "types.*"),
    ("measure", "rules", "variants[0].left.field"),
    ("unordered", "rules", "where"),
])
async def test_native_repairs_do_not_echo_physical_identifiers(configured, wire, error, task_name, path):
    t = configured
    key, amount = "sensitive_customer_key", "sensitive_amount"
    with sqlite3.connect(t.snap.db_path) as db:
        db.execute(f"ALTER TABLE events ADD COLUMN {key} INTEGER")
        db.execute(f"ALTER TABLE events ADD COLUMN {amount} TEXT")
        db.execute(f"UPDATE events SET {key}=seq")
    db.close()
    schema = deepcopy(t.src.schema_cache)
    schema["tables"]["events"]["columns"].extend([
        {"name": key, "type": "INTEGER"}, {"name": amount, "type": "TEXT"}])
    t.src.schema_cache = t.snap.schema_cache = schema
    t.snap.db_sha256 = sha256(Path(t.snap.db_path).read_bytes()).hexdigest()
    await t.s.commit()

    valid = proposal(t)
    valid["fact"]["keys"] = [key]
    broken = deepcopy(valid)
    left = broken["variants"][0]["left"]
    if error == "identity":
        broken["types"] = [dict(key=key, value="number")]
    elif error == "measure":
        left.update(op="sum", field=amount)
    else:
        left.update(where=dict(field=amount, op="gt", values=["10"]))
    fix = {k: valid[k] for k in learn_tasks.FIELDS[task_name]}
    wire.responses.extend([call("submit_proposal", broken), call("revise_" + task_name, fix),
                           call("submit_proposal", valid)])
    state, event, usage = await begin(t)
    assert learn_reextract.verify(event, usage)
    assert usage["models"][0]["repair_task"] == task_name
    repair = json.loads(wire.requests[1].content)["messages"][-1]
    assert repair["role"] == "tool" and path in repair["content"]
    for payload in (repair, state["audit"]["steps"][0]["reason"], [m["diagnostic"] for m in usage["models"]]):
        assert key not in json.dumps(payload) and amount not in json.dumps(payload)


@pytest.mark.parametrize("name", ["relations", "fields", "rules", "draft"])
async def test_only_the_failed_scope_can_be_replaced(configured, wire, name):
    t = configured
    args = {k: proposal(t)[k] for k in learn_tasks.FIELDS[name]}
    wire.responses.extend([call("submit_proposal", invalid(t, name)), call("revise_" + name, args), submit(t)])
    state, event, usage = await begin(t)
    first, repair, independent = wire.requests
    assert list(menu(first)) == ["submit_proposal"] and list(menu(independent)) == ["submit_proposal"]
    patch = menu(repair)
    assert list(patch) == ["revise_" + name]
    assert set(patch["revise_" + name]["properties"]) == set(args)
    assert "not_visible" not in independent.content.decode() and "revise_" not in independent.content.decode()
    assert learn_reextract.verify(event, usage)
    assert usage["models"][0]["repair_task"] == name and usage["models"][1]["correction"] is True
    assert usage["models"][1]["task"] == name
    assert state["resources"]["used"]["queries"] == 1
    assert state["resources"]["used"]["model_dispatches"] == 3
    nodes = tasks(state, usage)
    assert {n: v["runs"] for n, v in nodes.items()} == {n: 2 if n == name else 1 for n in nodes}


@pytest.mark.parametrize("earlier", ["relations", "fields", "rules"])
async def test_draft_notes_never_preempt_a_failing_dependency(configured, wire, earlier):
    t = configured
    broken = invalid(t, earlier)
    broken["basis"] = [{"key": "left", "value": "SUM(T1.amount)"}]
    fixes = [call("revise_" + name, {k: proposal(t)[k] for k in learn_tasks.FIELDS[name]})
             for name in (earlier, "draft")]
    wire.responses.extend([call("submit_proposal", broken), *fixes, submit(t)])
    _, event, usage = await begin(t)
    assert [m.get("repair_task") for m in usage["models"][:2]] == [earlier, "draft"]
    assert learn_reextract.verify(event, usage)
    for name, request in zip((earlier, "draft"), wire.requests[1:3], strict=True):
        tool, = json.loads(request.content)["tools"]
        assert tool["function"]["name"] == "revise_" + name
        assert set(tool["function"]["parameters"]["properties"]) == set(learn_tasks.FIELDS[name])
        assert all(key in tool["function"]["description"] for key in learn_tasks.FIELDS[name])
    assert "basis.left" in json.loads(wire.requests[2].content)["messages"][-1]["content"]


@pytest.mark.parametrize("change", ["different_task", "extra"])
async def test_narrow_retry_cannot_change_verified_siblings(configured, wire, change):
    t = configured
    answer = call("revise_fields", dict(axes=[], types=[], name="other")) if change == "extra" else submit(t)
    corrected = call("revise_fields", dict(axes=[], types=[]))
    wire.responses.extend([call("submit_proposal", invalid(t, "fields")), answer, corrected, submit(t)])
    state, event, usage = await begin(t)
    assert len(wire.requests) == 4 and learn_reextract.verify(event, usage)
    assert not any(m["adopted"] for m in usage["models"][:2])
    assert usage["models"][1]["decision"] == "repair"
    assert [list(menu(r)) for r in wire.requests[1:3]] == [["revise_fields"], ["revise_fields"]]
    assert state["proposal"]["name"] == proposal(t)["name"]
    assert [r["model_step"] for r in usage["reads"]] == [3]


async def test_catalog_changes_and_amended_links_invalidate_dependent_checks(configured, wire):
    t = configured

    async def choose(request):
        options = json.loads(json.loads(request.content)["messages"][1]["content"])["menu"]
        row = options["actions"][0]
        return httpx2.Response(200, request=request, json=call("select_evidence",
                              dict(action_id=row["action_id"], fingerprint=options["fingerprint"])))

    wire.responses.extend([call("profile", dict(table="T1", columns=["seq"])), submit(t, roster=None),
                           choose, submit(t), submit(t)])
    state, event, usage = await begin(t, share_values=True)
    assert learn_reextract.verify(event, usage)
    nodes = tasks(state, usage)
    assert {k: v["runs"] for k, v in nodes.items()} == {
        "metadata": 2, "relations": 2, "fields": 2, "rules": 2, "evidence": 1, "draft": 1}
    assert [m["task"] for m in usage["models"]] == ["metadata", "rules", "evidence", "rules", "independent"]
    assert [r["kind"] for r in usage["reads"]] == ["probe", "probe", "trial"]


@pytest.mark.parametrize(("kind", "task_name"), [("check_identity", "relations"), ("profile", "fields")])
async def test_new_measured_evidence_limits_the_amendment_menu(configured, wire, kind, task_name):
    t = configured

    async def choose(request):
        options = json.loads(json.loads(request.content)["messages"][1]["content"])["menu"]
        row = next(item for item in options["actions"] if item["kind"] == kind)
        return httpx2.Response(200, request=request, json=call("select_evidence",
                              dict(action_id=row["action_id"], fingerprint=options["fingerprint"])))

    first = proposal(t)
    first["variants"][0]["population"] = dict(field="seq", op="eq", values=[1])
    first["issues"] = [dict(slot="types", kind="fact", quote=t.body.materials, question="核实字段", impact="")]
    patch = {key: first[key] for key in learn_tasks.FIELDS[task_name]}
    wire.responses.extend([call("submit_proposal", first), choose, call("revise_" + task_name, patch), submit(t)])
    state, event, usage = await begin(t, share_values=True, share_trial=True)
    assert list(menu(wire.requests[2])) == ["revise_" + task_name]
    assert usage["models"][2]["task"] == task_name and len(wire.requests) == 4
    assert state["proposal"]["variants"][0]["population"] == [[first["variants"][0]["population"]]]
    assert [r["kind"] for r in usage["reads"]] == ["trial", "probe"]
    assert learn_reextract.verify(event, usage)
    nodes = tasks(state, usage)
    assert nodes["metadata"]["runs"] == (2 if kind == "profile" else 1)
    assert nodes["relations"]["runs"] == nodes["fields"]["runs"] == nodes["rules"]["runs"] == 2
    assert nodes["draft"]["status"] == "draft" and state["learning_tasks"]["draft"]["issues"] == 1


async def test_new_answer_rebinds_rule_and_descendants_without_granting_new_authority(configured, wire):
    t = configured
    wire.responses.extend([submit(t), submit(t)])
    prior, event, first = await begin(t)
    before = tasks(prior, first)
    uid = event["task_id"]
    wire.responses.extend([submit(t), submit(t)])
    answer = learning.Continue(revision=1, response="补充待核实的依据", answer_kind="correction",
                               consent=t.body.consent)
    result = await learning.respond(t.s, t.p, uid, answer)
    assert not result["progress"]["can_submit"]
    state, event, usage = await opened(t, result)
    after = tasks(state, usage)
    assert learn_reextract.verify(event, usage)
    assert {k for k in before if before[k]["fingerprint"] != after[k]["fingerprint"]} == {
        "rules", "evidence", "draft"}
    assert prior["learning_tasks"]["version"] != state["learning_tasks"]["version"]
    assert not state["learning_tasks"]["draft"]["pending"] and "signed" not in state["mandate"]
    context = json.loads(json.loads(wire.requests[-1].content)["messages"][1]["content"])
    assert context["answers"] == [answer.response] and "proposal" not in context
    assert len(wire.requests) == 4
