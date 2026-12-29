"""Independent document controls. Offsets always refer to the authorized original."""
import json

import pytest

from app.tally.host import learning_checks
from app.tally.tsm import predicates
from tests.tally_source_controls import audit, role_check, span


@pytest.mark.parametrize("prefix,kind", [
    ("当前抽样记录中", "observation"),
    ("本批实测", "observation"),
    ("当前假设", "hypothesis"),
    ("上批实现", "history"),
    ("系统默认值", "default"),
    ("现行规定", "rule"),
])
def test_force_is_independent_of_currency_and_of_a_literal(prefix, kind):
    text = prefix + "分子只计 weight>8。"
    place = span(text, "weight>8")
    assert len(audit(text, (place, "weight>8"))["partial"]) == 1
    # Same occurrence and currency. The separately supplied evidence class
    # matters even if a current observation and a rule quote identical text.
    result = role_check(text, [("entry", kind, True, text)], [place])
    assert (result["proofs"][0]["state"] == "proven") is (kind == "rule")
    assert json.loads(json.dumps(result)) == result
    expired = role_check(text, [("entry", kind, False, text)], [place])
    assert expired["proofs"][0]["state"] == "unknown"
    assert expired["plan"] == result["plan"]


@pytest.mark.parametrize("parts", [
    [("现行规定分子仅计 weight>8", "rule"), ("当前样本只见 weight>10", "observation")],
    [("本批观察到 seat=Z", "observation"), ("正式规定分母只计 seat=Y", "rule")],
    [("旧版分母 seat=X", "history"), ("现行分母只计 seat=Y", "rule")],
    [("假设分子 weight>6", "hypothesis"), ("现行分子仅计 weight>8", "rule")],
    [("现行规定分母只计 seat=“旧版，抽样”", "rule"), ("上批分母仅计 seat=X", "history")],
])
def test_mixed_evidence_does_not_waive_a_rule_or_promote_an_observation(parts):
    text = "  " + "，".join(s for s, _ in parts) + "。"
    entries = [(str(i), kind, True, part) for i, (part, kind) in enumerate(parts)]
    for i, (literal, kind) in enumerate(parts):
        pos = span(text, literal)
        assert len(audit(text, (pos, literal))["partial"]) == 1
        current = role_check(text, entries, [pos])
        assert current["proofs"][0]["evidence"] == ([str(i)] if kind == "rule" else [])
    merged = role_check(text, entries, [dict(start=2, end=len(text))])
    assert merged["proofs"][0]["state"] == "unknown"
    assert any(g["reason"] == "unresolved_quote" for g in merged["gaps"])


def test_unresolved_is_visible_and_an_unanchored_interval_cannot_authorize():
    text = "分母是否计入 seat=C 待确认？"
    records = [("question", "unresolved", True, text)]
    assert len(audit(text, (span(text, text), text))["matched"]) == 1
    assert role_check(text, records, [span(text, text)])["proofs"][0]["state"] == "unknown"
    for a, b in ((-1, 4), (3, 3), (0, len(text)+1)):
        pos = dict(start=a, end=b)
        assert audit(text, (pos, text))["rejected"]
        assert role_check(text, [("full", "rule", True, text)], [pos])["proofs"][0]["state"] == "unknown"


def test_inherited_heading_and_postfix_qualification_retain_their_own_evidence():
    text = "抽样观测：\n分母 seat=J。\n分子 weight>3，仅供参考。\n现行分母 seat=K。"
    annotations = [("seat=J", "observation", "抽样观测"), ("weight>3", "history", "仅供参考"),
                   ("seat=K", "rule", "现行分母")]
    for literal, kind, basis in annotations:
        pos, outer = span(text, literal), span(text, basis)
        report = audit(text, (pos, literal), (outer, basis))
        assert len(report["units"]) == 4 and len(report["partial"]) == 2 and not report["rejected"]
        assert len({row["unit_id"] for row in report["partial"]}) == (2 if literal == "seat=J" else 1)
        result = role_check(text, [("entry", kind, True, literal)], [pos])
        assert (result["proofs"][0]["state"] == "proven") is (kind == "rule")
        swapped = role_check(text, [("entry", kind, True, literal)], [outer])
        assert not swapped["proofs"][0]["evidence"]


def test_observed_window_is_a_fact_and_does_not_decide_eligibility():
    window, rule = "本期共观察七天。", "现行规定只计抽样检测合格的记录。"
    text = window + rule
    rows = [("week", "observation", True, window), ("criterion", "rule", True, rule)]
    at = span(text, window)
    observed = role_check(text, rows, [at], demanded="observation", positions={"purpose": "observed-days"})
    assert observed["proofs"][0]["evidence"] == ["week"]
    assert role_check(text, rows, [at])["proofs"][0]["state"] == "unknown"
    assert role_check(text, rows, [span(text, rule)])["proofs"][0]["evidence"] == ["criterion"]


@pytest.mark.parametrize("premise,tokens", [
    ("同时包含 J9 和 K4 的那一列", ["J9", "K4"]),
    ("同时出现 C、D、F 的列", ["C", "D", "F"]),
    ("同时包含 D 和 D 的那一列", []), ("同时出现 C 的列", []), ("仅核对列名", []),
])
def test_column_discovery_and_verification_use_the_same_independent_premise(premise, tokens):
    text = "weight 和 seat 中，" + premise + "。"
    assert audit(text, (span(text, premise), premise))["partial"]
    fields = {"weight": predicates.domain("INTEGER"), "seat": predicates.domain("TEXT")}
    data = [{"row": {"weight": None, "seat": "Z"}}]
    profile = learning_checks._profile(data, fields)
    assert profile["seat"]["distinct"] == 1 and profile["weight"]["nulls"] == 1
    # No lexical extraction in the Host. A comparison needs independently
    # specified, distinct target values and the actual observed column.
    if not tokens:
        assert all(p["distinct"] <= 1 for p in profile.values())
        assert role_check(text, [], [span(text, premise)])["proofs"][0]["state"] == "unknown"
        return
    assert len(set(tokens)) == len(tokens) >= 2
    for token in tokens:
        expr = learning_checks._expression(dict(field="seat", op="eq", values=[token]))
        absent = learning_checks._distribution(data, ["seat"], fields, expr, None)
        assert absent["matched"] == 0
        data.append({"row": {"weight": 1, "seat": token}})
        assert learning_checks._distribution(data, ["seat"], fields, expr, None)["matched"] == 1
    assert learning_checks._profile(data, fields)["seat"]["distinct"] == len(tokens) + 1
