"""Independent document controls. Offsets always refer to the authorized original."""
import json

import pytest

from app.tally.host.learn_sources import Sources


def material(text):
    return Sources({"materials": text, "tables": {"M": {"columns": {"weight": "INTEGER", "seat": "TEXT"}}}})


@pytest.mark.parametrize("prefix,kind", [
    ("当前抽样记录中", "observation"),
    ("本批实测", "observation"),
    ("当前假设", "hypothesis"),
    ("上批实现", "history"),
    ("系统默认值", "default"),
    ("现行规定", "rule"),
])
def test_force_is_independent_of_currency_and_of_a_literal(prefix, kind):
    book = material(prefix + "分子只计 weight>8。")
    section, = book.parts
    assert section.background == (kind != "rule")
    evidence = book.authority(*book.cite("weight>8")[:2])
    assert (evidence["kind"], evidence["active"]) == (kind, kind == "rule")
    assert book.read(evidence["ref"]) == "weight>8"
    assert book.read(evidence["basis"][0]).startswith(prefix)
    assert json.loads(json.dumps(evidence)) == evidence


@pytest.mark.parametrize("parts", [
    [("现行规定分子仅计 weight>8", "rule"), ("当前样本只见 weight>10", "observation")],
    [("本批观察到 seat=Z", "observation"), ("正式规定分母只计 seat=Y", "rule")],
    [("旧版分母 seat=X", "history"), ("现行分母只计 seat=Y", "rule")],
    [("假设分子 weight>6", "hypothesis"), ("现行分子仅计 weight>8", "rule")],
    [("现行规定分母只计 seat=“旧版，抽样”", "rule"), ("上批分母仅计 seat=X", "history")],
])
def test_mixed_evidence_does_not_waive_a_rule_or_promote_an_observation(parts):
    book = material("  " + "，".join(s for s, _ in parts) + "。")
    assert any(not p.background for p in book.parts)
    for text, kind in parts:
        info = book.authority(*book.cite(text)[:2])
        assert info["kind"] == kind and info["active"] == (kind == "rule")
    assert not book.authority(2, len(book.text))["active"]


def test_unresolved_is_visible_and_an_unanchored_interval_cannot_authorize():
    book = material("分母是否计入 seat=C 待确认？")
    assert book.parts[0].choice and not book.parts[0].background
    question = book.authority(0, len(book.text))
    assert question["kind"] == "unresolved" and not question["active"]
    for interval in ((-1, 4), (3, 3), (0, len(book.text)+1)):
        assert book.authority(*interval)["kind"] == "unknown"
        assert not book.authority(*interval)["active"]


def test_inherited_heading_and_postfix_qualification_retain_their_own_evidence():
    book = material("抽样观测：\n分母 seat=J。\n分子 weight>3，仅供参考。\n现行分母 seat=K。")
    for text, kind, basis in [("seat=J", "observation", "抽样观测"), ("weight>3", "history", "仅供参考"),
                              ("seat=K", "rule", "现行分母")]:
        info = book.authority(*book.cite(text)[:2])
        assert info["kind"] == kind
        assert any(basis in book.read(p) for p in info["basis"])


def test_observed_window_is_a_fact_and_does_not_decide_eligibility():
    book = material("本期共观察七天。现行规定只计抽样检测合格的记录。")
    window, rule = book.parts
    evidence = book.authority(window.start, window.end)
    assert not window.background and evidence["kind"] == "observation"
    assert evidence["currency"] == "current" and not evidence["active"]
    assert book.authority(rule.start, rule.end)["active"]


@pytest.mark.parametrize("premise,tokens", [
    ("同时包含 J9 和 K4 的那一列", ["J9", "K4"]),
    ("同时出现 C、D、F 的列", ["C", "D", "F"]),
    ("同时包含 D 和 D 的那一列", []), ("同时出现 C 的列", []), ("仅核对列名", []),
])
def test_column_discovery_and_verification_use_the_same_independent_premise(premise, tokens):
    from app.tally.host.learn_sources import column_evidence, column_targets

    [part] = material("weight 和 seat 中，" + premise + "。").parts
    assert column_targets(part) == tokens
    profile = {"weight": dict(distinct=0, common=[]), "seat": dict(distinct=1, common=[["Z", 1]])}
    result = column_evidence(part, profile)
    assert not (result or {}).get("可定位")
    assert (result or {}).get("条件", []) == tokens
    assert (result is None) == (premise == "仅核对列名")
