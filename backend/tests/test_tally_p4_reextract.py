"""Synthetic, unsigned studies. Real serialization and read receipts, isolated offline transport."""
from copy import deepcopy
import json

import httpx2
import pytest

from app.data import engine
from app.tally.contracts import Refusal
from app.tally.host import agent, learn_reextract, learn_signing, learning, learning_turn
from tests.test_tally_learning_runtime import task
from tests.test_tally_p3_model_output import configure, native, plain, proposal
from tests.test_tally_r4_guard_models import reply, wire


@pytest.fixture
async def isolated(task):
    source = task.src.id
    # Give the public display name and the private identifier distinct test values.
    task.src.name = "合成目录"
    await task.s.commit()
    yield task
    await engine.engines.invalidate(source, broadcast=False)


async def begin(t, **fields):
    body = t.body.model_copy(update=fields)
    result = await learning.begin(t.s, t.p, body)
    assert not result["progress"]["can_submit"]
    return await opened(t, result)


async def opened(t, result):
    async with t.sessions() as session:
        row = await learning.study(session, t.p, result["id"])
        event = learn_signing.projection(row)
        action = next(a for a in await learning_turn.actions(session, t.p) if a["action"] == event["action_id"])
        assert not learning.view(row)["progress"]["can_submit"]
        return row.state, event, action["usage"]


@pytest.mark.parametrize("mode", [None, "json_object", "json_schema"])
async def test_blind_request_sees_full_original_but_no_proposal_or_query_response(isolated, wire, mode):
    t = isolated
    if mode:
        await configure(t, mode)
    first = {**proposal(t), "name": "PRIVATE_DRAFT"}
    probe = dict(table="T1", columns=["day"])
    if mode == "json_schema":
        wire.responses.extend([native(profile=probe), native(proposal=first), native(proposal=proposal(t))])
    else:
        wire.responses.extend([reply(json.dumps(dict(tool="profile", args=probe))),
                               plain(t, name=first["name"]), plain(t)])
    state, event, usage = await begin(t, share_values=True, share_trial=True)
    assert len(wire.requests) == 3
    assert "2025-01-01" in wire.requests[1].content.decode()
    request = wire.requests[-1]
    assert request.url == wire.requests[0].url
    payload = json.loads(request.content)
    system, human = payload["messages"]
    assert system["role"] == "system" and human["role"] == "user"
    assert system != json.loads(wire.requests[0].content)["messages"][0]
    context = json.loads(human["content"])
    assert context.keys() == {"materials", "answers", "catalog"}
    assert context["materials"] == t.body.materials and not context["answers"]
    assert [c["table"] for c in context["catalog"]] == ["events", "expected"]
    assert all(c["columns"] == [["day", "DATE"], ["seq", "INTEGER"]] for c in context["catalog"])
    for private in ("PRIVATE_DRAFT", "2025-01-01", t.src.id, t.snap.id, t.prov.id, "query_id"):
        assert private not in request.content.decode()
    if mode == "json_schema":
        spec = payload["response_format"]["json_schema"]
        assert spec["name"] == "learning_independent" and spec["strict"] is True
        assert list(spec["schema"]["properties"]["action"]["properties"]) == ["proposal"]
    record = state["independent_extraction"]
    assert record["step"] == 3 and state["proposal"]["name"] == first["name"]
    assert usage["models"][-1]["stage"] == "independent"
    assert usage["independent_extraction"] == record["version"]
    assert learn_reextract.verify(event, usage)
    report = learn_reextract.review(state)
    assert report["status"] == "compared" and [p["path"] for p in report["pending"]] == ["name"]
    assert state["resources"]["used"]["model_dispatches"] == 3
    assert state["resources"]["used"]["output_tokens"] == 39
    assert state["resources"]["used"]["queries"] == 2
    assert "PRIVATE_DRAFT" not in json.dumps(usage)


async def test_equal_shape_is_a_comparison_only_and_receipts_are_required(isolated, wire):
    t = isolated
    wire.responses.extend([plain(t), plain(t)])
    state, event, usage = await begin(t)
    record = state["independent_extraction"]
    assert learn_reextract.review(state) == dict(version=record["version"], status="compared", reason="", pending=[])
    assert learn_reextract.verify(event, usage)
    assert not learn_reextract.verify(event, {})
    for key in ("independent_input", "input", "extraction", "returned", "endpoint", "model_match", "decision",
                "format_status", "http_status"):
        broken = deepcopy(usage)
        broken["models"][-1].pop(key)
        assert not learn_reextract.verify(event, broken)
    for key in ("actor_id", "task_id", "revision", "action_id", "kind"):
        assert not learn_reextract.verify({**event, key: "other"}, usage)
    for key in ("method", "destination", "scope", "action", "independent_extraction"):
        assert not learn_reextract.verify(event, {**usage, key: "other"})
    for key in ("materials", "answers", "tables", "inventory", "locations"):
        stale = {**state, key: "other"}
        result = learn_reextract.review(stale)
        assert result["status"] == "stale" and result["pending"][0]["kind"] == "unavailable"
    before = deepcopy(state)
    state.pop("independent_extraction")
    assert learn_reextract.review(state)["reason"] == "missing"
    assert not learn_reextract.verify({**event, "current": state}, usage)
    assert state == {k: v for k, v in before.items() if k != "independent_extraction"}


async def test_original_unselected_offer_remains_recheckable_but_unsigned(isolated, wire):
    from app.tally.host import learn_dispositions, learn_registration, trials

    t = isolated
    wire.responses.extend([plain(t), plain(t)])
    _, original, _ = await begin(t)
    uid = original["task_id"]
    updated = await trials.trial(t.s, t.p, uid, trials.Trial(revision=1))
    assert not updated["progress"]["can_submit"]
    row = await learning.study(t.s, t.p, uid, revision=2)
    state = row.state
    await learn_signing._independent_receipt(t.s, row, state)
    choice = next(learn_registration.options(state["mandate"]))
    view = learn_dispositions.checklist(state, choice)
    assert view["paragraphs"] and view["missing"] == [] and not view["differences"]
    assert learn_registration.confirmed(state) is None
    changed = deepcopy(state)
    changed["trial"]["feedback"]["results"][0]["census"]["groups"].append({"kind": "new"})
    assert learn_dispositions.checklist(changed, choice)["version"] != view["version"]
    changed["trial"]["feedback"]["results"][0]["census"]["complete"] = False
    assert "census" in learn_dispositions.checklist(changed, choice)["missing"]


async def test_primary_retrieval_leaves_the_last_step_for_blind_extraction(isolated, wire):
    t = isolated
    wire.responses.extend([reply(json.dumps(dict(tool="retrieve", args=dict(offset=i)))) for i in range(4)]
                          + [plain(t), plain(t)])
    state, event, usage = await begin(t)
    assert len(wire.requests) == 6 and len(state["retrievals"]) == 4
    assert len(json.loads(wire.requests[-1].content)["messages"]) == 2
    assert usage["models"][-1]["stage"] == "independent" and learn_reextract.verify(event, usage)


@pytest.mark.parametrize("extra_first", [True, False])
async def test_unpaired_variant_and_its_question_are_reserved_for_a_person(isolated, wire, extra_first):
    t = isolated
    base, = proposal(t)["variants"]
    extra = {**base, "meaning": "单独一项", "population": dict(field="seq", op="eq", values=[1])}
    two = plain(t, variants=[base, extra], question="限定一项吗？")
    wire.responses.extend([two, plain(t)] if extra_first else [plain(t), two])
    state, event, usage = await begin(t)
    assert len(wire.requests) == 2 and learn_reextract.verify(event, usage)
    report = learn_reextract.review(state)
    change, question = report["pending"]
    assert change["kind"] == ("first_only" if extra_first else "second_only")
    assert change["path"] == ("variants[1]" if extra_first else "second.variants[1]")
    assert change["first" if extra_first else "second"]["population"] == [[extra["population"]]]
    assert question["kind"] == "unresolved" and question["path"] == "question"
    assert change["id"] != question["id"] and report == learn_reextract.review(state)


@pytest.mark.parametrize("group", ["all", "any"])
async def test_rule_order_is_irrelevant_but_grouping_matters(isolated, wire, group):
    t = isolated
    base, = proposal(t)["variants"]
    a = dict(field="seq", op="in", values=[1, 2])
    b = dict(field="seq", op="ne", values=[3])
    wire.responses.extend([plain(t, variants=[{**base, "population": {"all": [a, b]}}]),
                           plain(t, variants=[{**base, "meaning": "另一种表述",
                                               "population": {group: [b, {**a, "values": [2, 1]}]}}])])
    state, event, usage = await begin(t)
    assert learn_reextract.verify(event, usage)
    pending = learn_reextract.review(state)["pending"]
    assert [(p["kind"], p["path"]) for p in pending] == (
        [] if group == "all" else [("different", "variants[0].population")])


async def test_unchanged_rule_does_not_cover_an_unmatched_source_interval(isolated, wire):
    t = isolated
    proposal2 = proposal(t)
    quote = t.body.materials[:3]
    proposal2["variants"][0]["quote"] = quote
    proposal2["grounding"]["claims"][0]["quote"] = quote
    wire.responses.extend([plain(t), plain(t, variants=proposal2["variants"], grounding=proposal2["grounding"])])
    state, event, usage = await begin(t)
    assert learn_reextract.verify(event, usage)
    claims, variant = learn_reextract.review(state)["pending"]
    assert claims["path"] == "grounding.claims" and claims["second"][0]["position"] == [0, 3]
    assert variant["path"] == "variants[0].position" and variant["second"] == [0, 3]
    assert variant["first"] == [0, len(t.body.materials)]


async def test_two_absent_sources_are_not_an_agreement(isolated, wire):
    t = isolated
    wire.responses.extend([plain(t, grounding=None), plain(t, grounding=None)])
    state, event, usage = await begin(t)
    assert learn_reextract.verify(event, usage)
    item, = learn_reextract.review(state)["pending"]
    assert item["path"] == "grounding.claims" and item["kind"] == "unavailable"


@pytest.mark.parametrize("bad", ["{", '{"tool":"profile","args":{}}', '{"question":"?"}'])
async def test_invalid_second_reply_cannot_repair_or_replace_first(isolated, wire, bad):
    t = isolated
    wire.responses.extend([plain(t), reply(bad), plain(t)])
    state, event, usage = await begin(t)
    report = learn_reextract.review(state)
    assert len(wire.requests) == 2 and report["status"] == "failed"
    assert report["pending"][0]["kind"] == "unavailable" and not learn_reextract.verify(event, usage)
    assert state["proposal"]["name"] == "合计" and not usage["models"][-1]["adopted"]
    assert state["resources"]["used"]["model_dispatches"] == 2


@pytest.mark.parametrize(("prior_proposal", "response", "forward"), [
    (True, "PRIVATE_CHOICE 采用前一版本", False),
    (True, "按日 [0,24) 核对 {实际} 记录", True),
    (False, '{"proposal":{"name":"PRIVATE_CHOICE"}}', False),
    (False, '补充原件 {"proposal":{"name":"PRIVATE_CHOICE"}}', False),
    (False, "补充原始资料，按天核对", True),
])
async def test_only_unrelated_original_facts_can_be_forwarded(isolated, wire, prior_proposal, response, forward):
    t = isolated
    wire.responses.extend([plain(t, name="PRIVATE_CHOICE"), plain(t)] if prior_proposal else [reply("{"), reply("{")])
    prior, _, _ = await begin(t)
    assert bool(prior.get("proposal")) is prior_proposal
    wire.responses.extend([plain(t), plain(t)])
    uid = prior["learning_events"][0]["task_id"]
    request = learning.Continue(revision=1, response=response, answer_kind="fact", consent=t.body.consent)
    result = await learning.respond(t.s, t.p, uid, request)
    assert not result["progress"]["can_submit"]
    state, event, usage = await opened(t, result)
    assert learn_reextract.verify(event, usage)
    payload = json.loads(wire.requests[-1].content)
    assert len(payload["messages"]) == 2 and "PRIVATE_CHOICE" not in wire.requests[-1].content.decode()
    assert json.loads(payload["messages"][1]["content"])["answers"] == ([response] if forward else [])
    assert state["independent_extraction"]["withheld"] == ([] if forward else [0])
    report = learn_reextract.review(state)
    assert [p["path"] for p in report["pending"]] == ([] if forward else ["answers[0]"])


@pytest.mark.parametrize("echo", [
    "确认使用 PRIVATE_AXIS 这一角色",
    "换算为 PRIVATE_UNIT",
    '沿用 "unit": "其他" 的设置',
    "核对 PRIVATE_BLIND_AXIS",
])
async def test_revision_three_omits_first_draft_axis_and_unit_but_keeps_source_fact(isolated, wire, echo):
    t = isolated
    wire.responses.extend([plain(t, axes={"seq": "PRIVATE_AXIS"}, unit="PRIVATE_UNIT"),
                           plain(t, axes={"seq": "PRIVATE_BLIND_AXIS"}, unit="按天")])
    state, event, usage = await begin(t)
    assert state["proposal"]["axes"] == {"seq": "PRIVATE_AXIS"}
    assert learn_reextract.verify(event, usage)
    fact = "按天核验 [A1] 中的 seq。"
    for revision, answer in enumerate((fact, echo), 1):
        wire.responses.extend([plain(t), plain(t)])
        request = learning.Continue(revision=revision, response=answer, answer_kind="fact",
                                    issue_id=state["mandate"]["issue_id"], consent=t.body.consent)
        result = await learning.respond(t.s, t.p, event["task_id"], request)
        state, event, usage = await opened(t, result)
        assert event["revision"] == revision + 1
        _, human = json.loads(wire.requests[-1].content)["messages"]
        assert json.loads(human["content"])["answers"] == [fact]
        assert state["independent_extraction"]["withheld"] == ([] if revision == 1 else [1])
        assert learn_reextract.verify(event, usage)
        assert learn_reextract.verify({**event, "current": state}, usage)


async def test_reextract_follows_amendment_without_sharing_the_menu_or_the_amendment(isolated, wire):
    t = isolated
    await configure(t, "json_schema")

    async def choose(request):
        menu = json.loads(json.loads(request.content)["messages"][1]["content"])["menu"]
        choice = dict(action_id=menu["actions"][0]["action_id"], fingerprint=menu["fingerprint"])
        return httpx2.Response(200, request=request, json=reply(json.dumps(choice)))

    wire.responses.extend([native(proposal={**proposal(t), "roster": None, "name": "EARLY"}),
                           choose, native(proposal={**proposal(t), "name": "AMENDED"}),
                           native(proposal={**proposal(t), "unit": "次"})])
    state, event, usage = await begin(t, share_values=True)
    assert state["proposal"]["name"] == "AMENDED"
    assert [m["stage"] for m in usage["models"]] == ["proposal", "inquiry", "amend", "independent"]
    assert all(s not in wire.requests[-1].content.decode() for s in
               ("EARLY", "AMENDED", "action_id", "fingerprint", "query_id", "2025-01-01"))
    assert learn_reextract.verify(event, usage)
    assert {p["path"] for p in learn_reextract.review(state)["pending"]} == {"name", "unit"}


async def test_full_original_including_unpaged_middle_or_no_dispatch(isolated, wire):
    t = isolated
    text = t.body.materials + ("x" * 6800) + "VISIBLE_MIDDLE" + ("y" * 1050)
    wire.responses.extend([plain(t), plain(t)])
    state, event, usage = await begin(t, materials=text)
    assert "VISIBLE_MIDDLE" not in wire.requests[0].content.decode()
    assert json.loads(json.loads(wire.requests[1].content)["messages"][1]["content"])["materials"] == text
    assert learn_reextract.verify(event, usage)
    wire.responses.append(plain(t))
    large = text + "\x01" * 7000 + "z" * 900
    state, event, usage = await begin(t, materials=large)
    assert len(wire.requests) == 3
    report = learn_reextract.review(state)
    assert report["status"] == "not_run" and report["reason"] == "context_limit"
    assert report["pending"] and not learn_reextract.verify(event, usage)


@pytest.mark.parametrize("change", ["history", "role", "previous_response", "catalog", "cookie"])
async def test_serialized_blind_request_rejects_history_or_substitution(isolated, wire, monkeypatch, change):
    t = isolated
    original = httpx2.AsyncClient.send

    async def alter(client, request, *args, **kwargs):
        if wire.requests:
            data = json.loads(request.content)
            if change == "history":
                data["messages"].append(dict(role="assistant", content="old"))
            elif change == "role":
                data["messages"][1]["role"] = "assistant"
            elif change == "previous_response":
                data["previous_response_id"] = "previous"
            elif change == "catalog":
                data["messages"][1]["content"] = "{}"
            else:
                request.headers["cookie"] = "session=old"
            request = httpx2.Request(request.method, request.url, headers=request.headers, json=data)
        return await original(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "send", alter)
    wire.responses.extend([plain(t), plain(t)])
    with pytest.raises(Refusal) as caught:
        await begin(t)
    assert caught.value.code == "consent" and len(wire.requests) == 1
    action, = await learning_turn.actions(t.s, t.p)
    assert action["status"] == "failed" and action["counts"]["model_dispatches"] == 1
    assert action["counts"]["step_metrics"]["not_sent"] == 1


async def test_independent_refusal_preserves_primary_and_the_known_cost(isolated, wire):
    t = isolated

    async def decline(request):
        return httpx2.Response(400, request=request, json={"error": {"message": "private diagnostic"},
                                                        "usage": {"prompt_tokens": 17, "completion_tokens": 9}})

    wire.responses.extend([plain(t), decline, plain(t)])
    state, event, usage = await begin(t)
    result = learn_reextract.review(state)
    assert result["status"] == "failed" and not learn_reextract.verify(event, usage)
    assert state["resources"]["used"]["output_tokens"] == 22 and len(wire.requests) == 2
    assert "private diagnostic" not in json.dumps(usage)


async def test_sdk_may_not_select_a_single_choice_from_an_ambiguous_response(isolated, wire):
    t = isolated
    ambiguous = plain(t)
    ambiguous["choices"].append(plain(t, name="第二项")["choices"][0])
    wire.responses.extend([plain(t), ambiguous, plain(t)])
    state, event, usage = await begin(t)
    assert len(wire.requests) == 2 and not learn_reextract.verify(event, usage)
    assert usage["models"][-1]["format_status"] == "invalid_envelope"
    assert learn_reextract.review(state)["status"] == "failed"


async def test_indeterminate_dispatch_never_retries_or_claims_a_comparison(isolated, wire):
    t = isolated
    wire.responses.extend([plain(t), httpx2.ReadTimeout("private diagnostic"), plain(t)])
    with pytest.raises(Refusal) as caught:
        await begin(t)
    assert caught.value.code == "outcome_unknown" and len(wire.requests) == 2
    action, = await learning_turn.actions(t.s, t.p)
    assert action["usage"]["models"][-1]["status"] == "unknown"
    assert action["counts"]["output_unknown"] == 1 and "independent_extraction" not in action["usage"]


async def test_anthropic_starts_an_independent_messages_request(isolated, wire, monkeypatch):
    from app.providers import factory

    t = isolated
    monkeypatch.setattr(factory, "_resolve_key", lambda _: "local-placeholder")
    t.prov.kind = "anthropic"
    await t.s.commit()
    await t.s.refresh(t.prov)
    t.body.consent.destination = agent.destination(t.prov)
    for name in ("PRIVATE_NAME", "合计"):
        body = plain(t, name=name)["choices"][0]["message"]["content"]
        wire.responses.append(dict(id="local", type="message", model="unused", role="assistant",
                                   content=[dict(type="text", text=body)], stop_reason="end_turn",
                                   usage=dict(input_tokens=71, output_tokens=13)))
    _, event, usage = await begin(t)
    assert len(wire.requests) == 2 and learn_reextract.verify(event, usage)
    data = json.loads(wire.requests[1].content)
    assert data["system"] == learn_reextract.PROMPT and len(data["messages"]) == 1
    assert data["messages"][0]["role"] == "user" and "PRIVATE_NAME" not in wire.requests[1].content.decode()
