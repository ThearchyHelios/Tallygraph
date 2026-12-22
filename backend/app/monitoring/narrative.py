"""Convert proposals into selections. No model-supplied business text is a display value.

Only the deterministic computation can supply the text of a selected item. The
legacy adapter understands a small set of unambiguous comparisons. A rejected
or ambiguous proposal never becomes a second, less governed presentation path.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
import re
import unicodedata
from typing import Any


def selectable_claims(conclusions: Mapping[str, Any]) -> dict[str, str]:
    result = {}
    for section, prefix in (("verified_facts", "observation"), ("quantified_contributions", "contribution"),
                            ("evidenced_associations", "association")):
        for index, row in enumerate(conclusions.get(section) or []):
            if not isinstance(row, Mapping) or not row.get("claim"):
                continue
            if prefix == "contribution" and not row.get("closure_verified"):
                continue
            if prefix == "observation" and row.get("kind") != "metric_change":
                continue
            result[f"{prefix}.{index}"] = str(row["claim"])
    return result


def _normalize(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold().strip()


def _equal(a: Any, b: Any) -> bool:
    try:
        return abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal("0.005")
    except (ValueError, InvalidOperation):
        return False


_NUM = r"([+-]?\d+(?:\.\d+)?)"
_MEASURE = re.compile(_NUM + r"\s*(个百分点|百分点|pp|%)")
_CONTRIB = re.compile(r"(?:贡献|影响)[为了约值大小是达\s:]*" + _NUM + r"\s*(个百分点|百分点|pp|%)?")
_PRIMARY = re.compile(r"主要|最大|首要|首位|第一|居首|最为显著|最[高大]|集中[在于]|主导|largest|leading")
_SECONDARY = re.compile(r"次要|较小|最小|其次|次之|第二|最低|smallest")
_PERIOD = re.compile(r"\d{4}-\d{2}(?:-\d{2})?")


def _unit(text: str) -> str:
    norm = _normalize(text)
    return "pp" if norm in ("pp", "个百分点", "百分点") else norm


def _legacy_selection(
    text: str, *, metric_name: str, metric_key: str, unit: str, base_period: str, target_period: str,
    base_value: float, target_value: float, dimension_breakdowns: Sequence[Mapping[str, Any]],
    factor_decomp: Mapping[str, Any], conclusions: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Bind old summaries to periods and subjects. Unrecognized text is never echoed."""
    norm = _normalize(text)
    signals: list[str] = []
    selected: list[str] = []
    for named in re.findall(r"指标[「《]([^」》]+)[」》]", norm):
        if named not in _normalize(metric_name) and named != _normalize(metric_key):
            signals.append("metric_mismatch")

    # A period/value claim is checked as an ordered pair, with direction
    # independent of whether the author wrote an arrow, a verb or just dates.
    for sentence in re.split(r"[。;\n]", norm):
        amounts = [(m.group(1), m.group(2)) for m in _MEASURE.finditer(sentence)
                   if _unit(m.group(2)) == _unit(unit)]
        periods = _PERIOD.findall(sentence)
        if len(amounts) >= 2 and ("由" in sentence or "从" in sentence or len(periods) >= 2 or "基期" in sentence):
            reverse = (bool(periods) and periods[0] == target_period) or (
                "基期" in sentence and re.search("本期|目标期", sentence[:sentence.index("基期")])
            )
            expected = (target_value, base_value) if reverse else (base_value, target_value)
            if not all(_equal(num, value) for (num, _), value in zip(amounts[:2], expected)):
                signals.append("subject_value_mismatch")
            else:
                selected.append("observation.0")
        for match in re.finditer(r"(基期|目标期|本期|\d{4}-\d{2}-\d{2})[ 的值为是:]*" + _NUM + r"\s*(%|个百分点|pp)", sentence):
            label, number, measure = match.groups()
            if label not in ("基期", "本期", "目标期", base_period, target_period):
                signals.append("period_mismatch")
            elif _unit(measure) != _unit(unit):
                signals.append("unit_mismatch")
            elif not _equal(number, base_value if label in ("基期", base_period) else target_value):
                signals.append("subject_value_mismatch")
            else:
                selected.append("observation.0")

    groups = [(g, "slice", "top_items") for g in dimension_breakdowns]
    groups.append((factor_decomp, "metric_name", "factors"))
    candidates: dict[str, list[tuple[Mapping, Mapping, Sequence, str]]] = {}
    for group, key, field in groups:
        rows = [r for r in group.get(field) or [] if r.get("contribution") is not None]
        for row in rows:
            if not row.get(key):
                continue
            for i, claim in enumerate(conclusions.get("quantified_contributions") or []):
                if key == "slice" and claim.get("dimension_key") != group.get("dimension_key"):
                    continue
                if claim.get(key) == row[key] or (key == "metric_name" and claim.get("metric_key") == row.get("metric_key")):
                    candidates.setdefault(_normalize(row[key]), []).append((row, group, rows, f"contribution.{i}"))
                    break

    for clause in re.split(r"[。;,\n]", norm):
        # Bind to complete identifiers (e.g. A1 must not match A10).
        hits = [label for label in candidates if label and re.search(
            r"(?<![a-z0-9_])" + re.escape(label) + r"(?![a-z0-9_])", clause)]
        for label in sorted(hits, key=len, reverse=True):
            if any(label in other and label != other for other in hits):
                continue
            matches = candidates[label]
            if len(matches) != 1:
                signals.append("ambiguous_subject")
                continue
            row, group, rows, ref = matches[0]
            if not group.get("closure_verified"):
                signals.append("unclosed_contribution")
                continue
            pos = clause.index(label) + len(label)
            end = min((clause.index(x, pos) for x in hits if x in clause[pos:]), default=len(clause))
            fragment = clause[pos:end]
            contribution = _CONTRIB.search(fragment)
            if contribution:
                value, suffix = contribution.groups()
                if not _equal(value, row["contribution"]):
                    signals.append("subject_value_mismatch")
                elif _unit(suffix or "") != _unit(row.get("contribution_unit") or group.get("contribution_unit") or unit):
                    signals.append("unit_mismatch")
                else:
                    selected.append(ref)
            role = clause if len(hits) == 1 else fragment
            if _PRIMARY.search(role) or _SECONDARY.search(role):
                if group.get("others") or group.get("truncated") or group.get("unallocated_deduction"):
                    signals.append("insufficient_coverage")
                    continue
                direction = -1 if target_value < base_value else 1
                scores = [direction * float(x["contribution"]) for x in rows]
                winner = max(scores)
                score = direction * float(row["contribution"])
                if (winner <= 0 or (_PRIMARY.search(role) and score != winner)
                        or (_SECONDARY.search(role) and score >= winner)
                        or (scores.count(winner) > 1 and "并列" not in role)):
                    signals.append("rank_mismatch")
                else:
                    selected.append(ref)
    return list(dict.fromkeys(selected)), list(dict.fromkeys(signals))


def project_proposal(
    *, text: str, references: Sequence[str] | None, conclusions: Mapping[str, Any], **facts: Any,
) -> tuple[str | None, list[dict[str, str]], dict[str, Any] | None]:
    """Focus is advisory only. The subject, value, direction and wording stay server-owned."""
    choices = selectable_claims(conclusions)
    if references is None:
        ids, problems = _legacy_selection(text, conclusions=conclusions, **facts)
    else:
        ids, problems = list(dict.fromkeys(references)), []
    if any(i not in choices for i in ids):
        problems.append("unknown_ref")
    if not ids and not problems:
        problems.append("unbound_claim")
    if "observation.0" not in choices:
        problems.append("observation_unavailable")
    if problems:
        return None, [{"code": c, "message": "摘要提议无法与本次核验依据对应，已显示系统事实卡。"}
                      for c in dict.fromkeys(problems)], None
    focus = list(dict.fromkeys(["observation.0", *ids]))[:4]
    rendered = "\n".join(choices[i] for i in focus)
    return rendered, [], {"selected_refs": focus, "executive_summary": rendered}
