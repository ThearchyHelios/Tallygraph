"""A pure confirmation can reaffirm an original pair. It cannot decide a new rule."""
from copy import deepcopy

import pytest

from app.tally.host import learn_evidence
from app.tally.host.learn_sources import Sources, ref


@pytest.fixture(params=["satellite", "tunnel"])
def pair(request):
    key = "orbit" if request.param == "satellite" else "passage"
    tables = {tag: dict(table=alias, source_id=tag, snapshot_id=alias,
                        columns={"cycle": "DATE", key: "TEXT"})
              for tag, alias in [("N6", "north"), ("Z3", "west"), ("B4", "east")]}
    before = f"N6 是事实来源。Z3 为独立应报清单。业务日 cycle。唯一键 {key}。逐日计数。"
    prop = dict(fact=dict(table="N6", day="cycle", keys=[key]), roster=dict(table="Z3", day="cycle", keys=[key]))
    return before, tables, prop


def answer(pair, body):
    before, tables, prop = pair
    prefix = before + "\n业务方补充或纠正（最新）："
    book = Sources(dict(materials=prefix+body, tables=tables))
    return book, prop, ref(book.text, len(prefix), len(book.text))


@pytest.mark.parametrize("body", [
    "Z3 没有复制 N6，Z3 仍为独立应报名册。",
    "经核对，west 未复制 north。west 是独立应报清单。",
    "Z3 并非 N6 的副本，Z3 为独立清单。N6 为事实来源。",
    "确认 Z3 是独立应报清单，Z3 没有复制 N6。",
])
def test_reasserted_source_and_explicit_dependency_denial_are_both_required(pair, body):
    book, prop, pointer = answer(pair, body)
    assert learn_evidence.source_confirmation(book, prop, pointer) is True
    assert book.read(pointer) == body
    reversed_pair = {"fact": prop["roster"], "roster": prop["fact"]}
    assert not learn_evidence.source_confirmation(book, reversed_pair, pointer)
    substitute = deepcopy(prop)
    substitute["roster"]["table"] = "B4"
    assert not learn_evidence.source_confirmation(book, substitute, pointer)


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
def test_every_additional_commitment_or_unresolved_part_prevents_confirmation(pair, body):
    assert learn_evidence.source_confirmation(*answer(pair, body)) is False


def test_cut_or_changed_reference_cannot_hide_a_decision(pair):
    book, prop, pointer = answer(pair, "另择第二种解释。\n" + PURE + "选择第一项。")
    assert not learn_evidence.source_confirmation(book, prop, book.cite(PURE))
    book, prop, pointer = answer(pair, "另择第二种解释，" + PURE)
    assert not learn_evidence.source_confirmation(book, prop, book.cite(PURE))
    book, prop, pointer = answer(pair, PURE)
    assert not learn_evidence.source_confirmation(book, prop, [*pointer[:2], "tampered"])
    assert not learn_evidence.source_confirmation(book, {}, pointer)


def test_a_current_reassertion_cannot_supply_missing_or_revoked_prior_authority(pair):
    before, tables, prop = pair
    for original in [before.partition("。")[2], before.replace("独立", ""),
                     before + "Z3 为 N6 的副本。", before + "撤回 Z3 的独立性认定。"]:
        assert not learn_evidence.source_confirmation(*answer((original, tables, prop), PURE))
