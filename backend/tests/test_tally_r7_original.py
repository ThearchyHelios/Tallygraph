"""Synthetic checks of original spans, independent of any proposed execution."""
import json

import pytest

from app.tally.host.learn_review import anchors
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
