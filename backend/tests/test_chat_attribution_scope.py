import pytest

from app.chat.attribution_scope import periods


@pytest.mark.parametrize(("grain", "start", "end", "base", "target"), [
    ("total", "2026-12-21", "2026-12-21", "2026-12-20", "2026-12-21"),
    ("total", "2026-12-20", "2026-12-21", "", ""),
    ("week", "2026-12-01", "2026-12-20", "2026-12-07", "2026-12-14"),
    ("week", "2026-12-01", "2026-12-21", "", ""),
    ("month", "2026-12-01", "2027-01-31", "2026-12", "2027-01"),
    ("total", "2024-02-01", "2024-02-29", "2024-01", "2024-02"),
    ("month", "2026-12-01", "2026-12-21", "", ""),
    ("total", None, None, "", ""),
])
def test_comparison_requires_complete_dates_and_exact_metric(grain, start, end, base, target):
    members = [{"metric_key": k} for k in ("count", "amount")]
    binding = periods(dict(grain=grain, start=start, end=end, metrics=members))
    assert binding.base == base and binding.target == target
    assert binding.choose(None) is None
    assert binding.choose("unknown") is None
    if target:
        assert binding.choose("amount") == members[1]
        assert not binding.reason
    else:
        assert binding.reason and binding.choose("count") is None
