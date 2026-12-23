"""Offline comparison of the two final case projections. Never call an investigator or a model here."""
from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Assessment:
    # None = still unlabelled, () = independent assessment says the cause is unknowable.
    confirmed: tuple[str, ...] | None
    review_seconds: tuple[float, float] | None = None

    def __post_init__(self):
        if self.confirmed is not None and (not isinstance(self.confirmed, (tuple, list))
                                           or not all(isinstance(k, str) and k for k in self.confirmed)):
            raise ValueError("原因分类须为列表")
        if self.review_seconds is not None and len(self.review_seconds) != 2:
            raise ValueError("复核计时必须成对提供")


def _compare(off, on):
    fields = ("run_id", "mode", "question", "comparison", "budget")
    if any(not job["steps"] or "checked_values" not in job["steps"][0]["output"] for job in (off, on)):
        raise ValueError("缺少本期复算结果")
    if (any(off[k] != on[k] for k in fields) or on["previous_id"] != off["id"] or off["id"] == on["id"]
            or not off["comparison"]["as_of_utc"] or off["mode"] != "deterministic"
            or off["steps"][0]["output"]["checked_values"] != on["steps"][0]["output"]["checked_values"]):
        raise ValueError("两次调查的来源、数据、截止、模式或预算不一致")
    for enabled, job in enumerate((off, on)):
        tools = [s["tool"] for s in job["steps"]]
        usage = job["usage"]
        requests = usage["source_requests"]
        if (not job["current"] or tools.count("recommend_methods") != enabled
                or job["state"] not in ("completed", "limited") or not tools or tools[0] != "verify_metric"
                or usage["llm_calls"] or type(requests) is not int
                or not 0 <= requests <= job["budget"]["max_source_requests"]):
            raise ValueError("调查未完成、开关不符或执行条件不同")


def _totals():
    return dict(labeled=0, top3_hits=0, first_hits=0, causes=0, recalled_causes=0, wrong_candidates=0, wrong_first=0,
                unknown=0, unknown_preserved=0, unlabelled=0, queries=0, review_seconds=None,
                timed_pairs=0, suggestions=0)


def _score(job, label, totals, variant):
    totals["queries"] += job["usage"]["source_requests"]
    totals["suggestions"] += len(job["method_suggestions"])
    if label.review_seconds is not None:
        elapsed = label.review_seconds[variant]
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError("复核耗时无效")
        totals["review_seconds"] = (totals["review_seconds"] or 0) + elapsed
        totals["timed_pairs"] += 1
    if label.confirmed is None:
        totals["unlabelled"] += 1
        return None
    hypotheses = job["hypotheses"]
    if not label.confirmed:
        totals["unknown"] += 1
        preserved = (any(row["gaps"] for row in hypotheses)
                     and not any(row["confirmed"] for row in hypotheses))
        totals["unknown_preserved"] += int(preserved)
        return {"unknown_preserved": int(preserved)}
    # The published order of supported candidates, never the order of historical suggestions.
    top = list(dict.fromkeys(row["category"] for row in hypotheses
                            if row["status"] in ("mixed", "supported") and row["support"]))[:3]
    truth = set(label.confirmed)
    recalled = len(truth.intersection(top))
    wrong = len(set(top) - truth)
    first = 0 if not top else 1 if top[0] in truth else -1
    totals["labeled"] += 1
    totals["top3_hits"] += int(recalled > 0)
    totals["first_hits"] += int(first > 0)
    totals["causes"] += len(truth)
    totals["recalled_causes"] += recalled
    totals["wrong_candidates"] += wrong
    totals["wrong_first"] += int(first < 0)
    return {"top3_hit": int(recalled > 0), "first_choice": first,
            "recalled_causes": recalled, "wrong_candidates": -wrong}


def _change(before, after):
    return "helped" if after > before else "harmed" if after < before else "unchanged"


def score_pairs(pairs, labels: dict[str, Assessment]) -> dict:
    """Keep the original hit test primary. Break ties by first choice, recall, then fewer errors.

    Report each comparison separately to expose tradeoffs, including an absent
    first choice (between a correct and an incorrect one). No rollout decision.
    """
    off, on = _totals(), _totals()
    changes = dict(helped=0, unchanged=0, harmed=0)
    legacy = changes.copy()
    records = []
    seen = set()
    for baseline, trial in pairs:
        _compare(baseline, trial)
        key = baseline["run_id"]
        if key in seen:
            raise ValueError("同一调查输入不可重复计算")
        seen.add(key)
        label = labels.get(key, Assessment(None))
        a, b = _score(baseline, label, off, 0), _score(trial, label, on, 1)
        axes, outcome = {}, "unlabelled"
        if a is not None:
            priority = (("top3_hit", "first_choice", "recalled_causes", "wrong_candidates")
                        if label.confirmed else ("unknown_preserved",))
            axes = {key: _change(a[key], b[key]) for key in priority}
            legacy[axes[priority[0]]] += 1
            outcome = next((result for result in axes.values() if result != "unchanged"), "unchanged")
            changes[outcome] += 1
        records.append(dict(run_id=key, off_id=baseline["id"], on_id=trial["id"],
                            outcome=outcome, changes=axes,
                            as_of_utc=trial["comparison"]["as_of_utc"], mode=trial["mode"], budget=trial["budget"],
                            off_tools=[s["tool"] for s in baseline["steps"]], on_tools=[s["tool"] for s in trial["steps"]]))
    return dict(pairs=len(records), records=records, off=off, on=on, **changes,
                legacy_changes=legacy, review_only=True)


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Compare paired offline investigations using separate independent labels.")
    parser.add_argument("pairs", type=Path, help="Local JSON array of objects containing off and on investigation views")
    parser.add_argument("labels", type=Path, help="Local JSON object mapping Run IDs to confirmed categories and review times")
    args = parser.parse_args()
    try:
        data = json.loads(args.pairs.read_text(encoding="utf-8"))
        answers = json.loads(args.labels.read_text(encoding="utf-8"))
        scores = score_pairs([(x["off"], x["on"]) for x in data],
                             {key: Assessment(**entry) for key, entry in answers.items()})
    except (OSError, ValueError, IndexError, KeyError, TypeError, AttributeError):
        parser.error("无法读取或配对，请检查调查版本、预算、固定来源与独立标签。")
    print(json.dumps(scores, ensure_ascii=False, indent=2))
