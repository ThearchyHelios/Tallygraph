"""A verified reinstatement retains history. Only its effective retirement can authorize an edit."""
import pytest

from app.db.base import SessionLocal
from app.tally.host import learning
from app.tally.host.learn_sources import Sources
from tests.test_tally_r5_logic_trial import study, wire  # noqa: F401
from tests.test_tally_r8_choice_retraction import advance, preview
from tests.test_tally_r8_choice_source import DOMAINS, original, edit_plan, check_execution


@pytest.mark.parametrize("study", DOMAINS, indirect=True, ids=["population", "conjunction"])
@pytest.mark.parametrize("mode", ["T", "E", "F", "X", "U", "G", "B"])
async def test_original_basis_and_revival(study, mode):
    t = study
    body, plan, (path, role, operand, members) = original(t)
    revived = f"重新确认{role} {operand}"
    text = body.materials + f"撤回{role} {operand}。{revived}。"
    prior, receipt = await advance(t, None, body.model_copy(update={"materials": text}), plan)
    book = Sources(prior)
    refs = [b["ref"] for b in prior["knowledge"]["bindings"].values() if b["slot"] == path]
    assert prior["progress"]["can_submit"]
    assert not prior["knowledge"]["answers"] and not prior["knowledge"]["issues"]
    check_execution(t, prior, {"0"}, {"0", "1"} if role == "总体" else {"0", "1", "2", "3"})
    await preview(t, prior, True)
    pointer, = refs
    assert book.read(pointer) == revived
    literal = operand.split("=")[0] + "=other" if mode == "X" else operand
    notice = ("" if mode == "E" else "我") + f"撤回{role} {literal}。"
    correction = learning.Continue(revision=1, consent=body.consent, response=notice, scope=path,
                                  answer_kind="correction")
    current, _ = await advance(t, prior["id"], correction, plan if mode == "F" else edit_plan(plan, mode))
    now = Sources(current)
    status = now.disposition(*pointer[:2])
    overlap = [p for p in status["basis"] if p in status["opposition"]]
    answer, = current["knowledge"]["answers"]
    async with SessionLocal() as s:
        historical = await learning.begin(s, t.p, receipt)
    assert historical["historical"] and not historical["progress"]["can_submit"]
    assert historical["knowledge"] == prior["knowledge"]
    assert await preview(t, prior, False) == "stale_study"
    if mode == "X":
        assert not overlap and not answer.get("edit")
    else:
        assert len(status["opposition"]) == 2 and len(overlap) == 1
        assert notice[:-1] in now.read(overlap[0])
        assert status["currency"] == "retired"
    valid = mode in ("T", "E")
    assert current["progress"]["can_submit"] is valid
    await preview(t, current, valid)
    if valid:
        assert answer["edit"]["remove"] and answer["applies"] == [path]
        check_execution(t, current, members, {"0", "1", "2", "3"})
