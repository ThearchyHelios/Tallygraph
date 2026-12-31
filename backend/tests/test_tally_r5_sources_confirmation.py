"""A statement about a pair is not an authorized choice or a new decision."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent, learn_registration
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.tally_source_changes import open_pair, supplement
from tests.tally_source_controls import audit, span


@pytest.fixture(params=["satellite", "tunnel"])
def pair(request):
    key = "orbit" if request.param == "satellite" else "passage"
    before = f"N6 是事实来源。Z3 为独立应报清单。业务日 cycle。唯一键 {key}。逐日计数。"
    return before, key


async def initial(flow, pair):
    text, key = pair
    return await open_pair(flow, text, ("north", "west", "east"), day="cycle", key=key, quote="逐日计数")


@pytest.mark.parametrize("body", [
    "Z3 没有复制 N6，Z3 仍为独立应报名册。",
    "经核对，west 未复制 north。west 是独立应报清单。",
    "Z3 并非 N6 的副本，Z3 为独立清单。N6 为事实来源。",
    "确认 Z3 是独立应报清单，Z3 没有复制 N6。",
])
async def test_reasserted_source_and_explicit_dependency_denial_are_both_required(pair, body, interview):
    before = await initial(interview, pair)
    after, _ = await supplement(interview, before, body)
    unchanged = after.options[0]["execution"]
    assert unchanged == before.options[0]["execution"]
    assert after.options[0]["id"] != before.options[0]["id"]
    assert after.options[0]["items"] == before.options[0]["items"]
    claims = [dict(slot="fact", table="T1", kind="source", quote="N6 是事实来源"),
              dict(slot="roster", table="T2", kind="source", quote="Z3 为独立应报清单")]
    anchored = dict(interview.plan, grounding=dict(version=1, claims=claims))
    valid = active_learning.candidate(after.state, anchored)
    assert valid["proposal"] == after.state["proposal"]
    reversed_pair = dict(anchored, fact=anchored["roster"], roster=anchored["fact"])
    substitute = deepcopy(anchored)
    substitute["roster"]["table"] = "T3"
    for proposed in (reversed_pair, substitute):
        with pytest.raises(agent.Repair, match="来源绑定"):
            active_learning.candidate(after.state, proposed)
    await interview.stale(after, before, text=body)


PURE = "Z3 没有复制 N6，Z3 仍为独立应报清单。"


@pytest.mark.parametrize("body", [
    "Z3 没有复制 N6。", "Z3 仍为独立应报清单。", "N6 没有复制 Z3，Z3 仍为独立应报清单。",
    "Z3 没有复制 B4，Z3 为独立应报清单。", "Z3 没有复制 N6，B4 仍为独立应报清单。",
    "Z3 没有复制 N6，Z3 为事实来源。", "Z3 复制了 N6，Z3 是独立清单。",
    "上期 Z3 没有复制 N6，Z3 仍为独立清单。", "Z3 没有复制 N6，Z3 应当改为独立清单。",
    "Z3 没有复制 N6，Z3 可能是独立应报清单。", "Z3 没有复制 N6，Z3 不是独立应报清单。",
    "Z3 没有复制 N6，Z3 未确认是独立应报清单。", "Z3 没有复制 N6，Z3 是独立清单但改为求和。",
    "Z3 没有复制 N6，Z3 仍为独立应报清单？", "“" + PURE + "”", "假如" + PURE,
    PURE + "另外决定第一项。", PURE + "但撤回昨天的决定。", PURE + "从今天起只计 cycle 非空。",
    PURE + "Z3 来源待确认。", PURE + "N6 是另一份独立清单。", PURE + "请以附件为准。",
    "我方决定使用 Z3，" + PURE, "因此按第一种解释。" + PURE,
])
async def test_every_additional_commitment_or_unresolved_part_prevents_confirmation(pair, body, interview):
    before = await initial(interview, pair)
    after, check = await supplement(interview, before, body)
    assert not check["missing"] and after.state["mandate"]["status"] == "open"
    assert after.state["proposal"] == before.state["proposal"]
    assert after.offer["receipt"]["action_id"] != before.offer["receipt"]["action_id"]
    assert after.view["resources"]["used"]["registration_actions"] == 0
    assert (await interview.reload(after.view)).state["answers"] == after.state["answers"]


async def test_cut_or_changed_reference_cannot_hide_a_decision(pair, interview):
    prior = await initial(interview, pair)
    for body in ("另择第二种解释。\n" + PURE + "选择第一项。", "另择第二种解释，" + PURE):
        after, check = await supplement(interview, prior, body)
        report = audit(body, (span(body, PURE), PURE))
        assert report["partial"] and not report["matched"]
        assert len(report["missing"]) == len(body.splitlines())
        assert check["paragraphs"][-1]["text"] == body.splitlines()[-1]
        prior = after
    assert audit(PURE, (span(PURE, PURE), "tampered"))["rejected"]
    assert learn_registration.confirmed({}) is None


def test_a_current_reassertion_cannot_supply_missing_or_revoked_prior_authority(pair):
    from tests.tally_source_controls import role_check

    before, _ = pair
    for original in [before.partition("。")[2], before.replace("独立", ""),
                     before + "Z3 为 N6 的副本。", before + "撤回 Z3 的独立性认定。"]:
        full = original + "\n" + PURE
        result = role_check(full, [("old", "rule", False, original),
                                   ("supplement", "literal", True, PURE)], [span(full, PURE)])
        assert result["proofs"][0]["state"] == "unknown"
        assert not result["proofs"][0]["evidence"]
