"""Synthetic checks of original spans, independent of any proposed execution."""
import json
from types import SimpleNamespace

import pytest

from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, anchors
from app.tally.host.learn_sources import Sources


def original(text):
    return Sources(dict(materials=text, tables={
        "P": dict(table="parcels", columns={"weight": "INTEGER", "zone": "TEXT"}),
        "N": dict(table="nursery", columns={"grade": "TEXT", "bed": "TEXT"}),
    }))


def status(book, excerpt):
    pointer = book.cite(excerpt)
    info = book.disposition(*pointer[:2])
    assert info["ref"] == pointer
    assert json.loads(json.dumps(info)) == info
    assert {k: v for k, v in info.items() if k not in ("opposition", "conflicts")} == book.authority(*pointer[:2])
    return info


@pytest.mark.parametrize("old,live", [
    ("总体只计 weight>5，且 weight<12", "分母只计 weight>3"),
    ("独立核查 N 的 grade，必须非空", "分子只计 grade=A"),
])
def test_whole_declaration_retires_with_its_dependents_only(old, live):
    before = original(f"{old}。")
    saved = status(before, old)
    book = original(before.text + "该规定已被撤销。" + live + "。")
    first, notice, current = book.parts
    assert first.background and notice.background and not current.background
    for item in book.statements(first):
        assert item.background
        info = status(book, item.body)
        assert info["kind"] == "history" and not info["active"] and not info["conflicts"]
        assert info["opposition"] == [book.cite("该规定已被撤销")]
        assert info["opposition"][0] in info["basis"]
    assert not book.domain_checks()
    assert status(book, live)["active"]
    assert not any(not n.background and n.start < current.start for n in anchors(book))
    assert book.read(saved["ref"]) == old
    assert status(before, old) == saved


def test_mixed_invalid_and_background_are_distinct():
    book = original("历史规则分子只计 grade=A，现行分子只计 grade=B。")
    segment, = book.parts
    assert not segment.background
    assert [s.background for s in book.statements(segment)] == [True, False]
    assert status(book, "grade=A")["kind"] == "history"
    assert status(book, "grade=B")["scope"] == ["left"]
    assert status(book, segment.body)["kind"] == "unknown"
    for span in ((-1, 1), (1, 1), (False, 1), (1, None), (0, len(book.text) + 1)):
        result = book.disposition(*span)
        assert result["kind"] == "unknown" and not result["active"] and result["ref"] is None
        assert result["basis"] == result["opposition"] == result["conflicts"] == []


@pytest.mark.parametrize("old,edit,kept", [
    ("总体只计 weight>5", "总体改为 weight>=7", "总体只计 weight<12"),
    ("分子只计 grade=A", "分子改为 grade=B", "分母只计 grade=A"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_complete_named_change_is_independent_of_order_and_of_another_scope(old, edit, kept, reverse):
    rows = [old, kept, edit]
    if reverse:
        rows.reverse()
    book = original("。".join(rows) + "。")
    previous = status(book, old)
    assert not previous["active"] and previous["currency"] == "retired"
    assert previous["opposition"] == [book.cite(edit)] and previous["conflicts"] == []
    assert status(book, edit)["active"] and status(book, kept)["active"]
    assert {n.text(book) for n in anchors(book) if n.kind == "test" and not n.background} == {kept, edit}


@pytest.mark.parametrize("action", ["撤回", "反对"])
def test_withdrawal_is_not_an_inverse_and_only_a_new_occurrence_can_restore(action):
    old = "分子只计 grade=A"
    keep = "分母只计 grade=A"
    prefix = f"{old}。{keep}。"
    marker = "\n业务方补充或纠正（最新）："
    objection = action + "分子 grade=A"
    changed = original(prefix + marker + objection + "。")
    prior = status(changed, old)
    assert not prior["active"] and prior["opposition"] == [changed.cite(marker.strip() + objection)]
    assert status(changed, keep)["active"] and not status(changed, objection)["active"]
    positive = "重新确认分子 grade=A"
    restored = original(changed.text + marker + positive + "。")
    assert not status(restored, old)["active"]
    assert status(restored, positive)["active"]
    assert status(restored, positive)["opposition"] == prior["opposition"]


@pytest.mark.parametrize("aside", ["旧版分子改为 grade=B", "假设分子改为 grade=B", "有人建议分子改为 grade=B",
                                    "分母改为 grade=B", "没有撤回分子 grade=A", "转述分子改为 grade=B"])
def test_no_implicit_waiver(aside):
    old = "分子只计 grade=A"
    book = original(f"{old}。{aside}。")
    assert status(book, old)["active"] and not status(book, old)["opposition"]


@pytest.mark.parametrize("edits", [
    ["总体只计 weight>5", "总体只计 weight>6", "总体改为 weight>=7"],
    ["总体只计 weight>5", "总体改为 weight>6", "总体改为 weight>=7"],
])
def test_ambiguous_target_suspends_only_affected_scope(edits):
    kept = "分子只计 zone=E"
    book = original("。".join([*edits, kept]) + "。")
    assert status(book, kept)["active"]
    for body in edits:
        info = status(book, body)
        assert not info["active"] and info["kind"] != "history"
        assert {book.read(r) for r in info["conflicts"]} == set(edits) - {body}


def test_contrary_originals_can_be_compared_but_require_settlement():
    left, right, kept = "总体只计 grade=A", "总体只计 grade=B", "分子只计 zone=E"
    book = original(f"{left}。{kept}。{right}。")
    turn = SimpleNamespace(uid="unit", actor="synthetic", revision=1, incoming=None)
    memory = Knowledge(dict(object="synthetic", tables=book.tables), turn, book)
    review = Review(book, memory)
    review.discover([])
    issue, = memory.pending()
    assert issue["state"] == "conflict" and issue["slot"] == "population.grade"
    assert issue["conflicts"] == [[book.cite(left), book.cite(right)]]
    for body, contrary in ((left, right), (right, left)):
        info = status(book, body)
        assert info["active"] and info["opposition"] == info["conflicts"] == [book.cite(contrary)]
    assert not status(book, kept)["conflicts"]
    revised = dict(materials=book.text + "\n业务方补充或纠正（最新）：我撤回总体 grade=A。", tables=book.tables)
    for view in (Sources(revised), Sources(dict(revised, knowledge=memory.ledger))):
        assert status(view, left) == status(book, left)
        assert status(view, right) == status(book, right)
