"""Two conflicting sources produce a measured choice. An answer alone remains a supplement."""
import pytest

from tests.m6_interviews import interview, single, wire  # noqa: F401
from tests.m6_studies import conflict, reload_study, supplement


@pytest.fixture(params=[("shelf", "format_id", "open", "audio"), ("plot", "phase", "south", "bud")],
                ids=["library", "greenhouse"])
async def study(request, interview):
    return interview, await conflict(interview, *request.param)


@pytest.mark.parametrize("choice", [0, 1, None])
async def test_two_sources_in_conflict_offer_an_actual_choice(study, choice):
    flow, before = study
    initial = await reload_study(flow, before.view)
    assert initial.options == before.options
    assert [o["index"] for o in before.options] == [0, 1]
    assert [o["execution"]["population"] for o in before.options] == [
        v["population"] for v in before.state["proposal"]["variants"]]
    assert all(not o["execution"]["left"]["where"] for o in before.options)
    reply = ("选择第一项。", "选择第二项。")[choice] if choice is not None else "我反对第二项。"
    # Preserve the original adversarial first-item proposal even for an objection.
    candidate = single(flow.plan, choice or 0)
    after = await supplement(flow, initial, reply, plan=candidate, kind="decision")
    after.offered_only(initial, choice or 0)
    after.charge(1)
    assert after.state["answers"][-1]["kind"] == "supplement"
    assert after.state["answers"][-1]["issue_id"] == initial.offer["issue_id"]
    assert after.offer["confirmed_option"] is None
    if choice is None:
        reopened = await supplement(flow, after, "未决定采用第一项，仍需比较。")
        assert reopened.state["proposal"] == initial.state["proposal"]
        assert reopened.results == initial.results
        assert reopened.state["inquiry"]["stop"] == "already_asked"
        reopened.charge(1)
    else:
        assert after.results[0]["proof"]["membership"] != before.results[1-choice]["proof"]["membership"]
