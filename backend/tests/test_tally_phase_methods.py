"""Compatibility and semantic identity checks independent of checkout paths."""
from __future__ import annotations

from copy import deepcopy

import pytest

from app.tally import editions
from app.tally.contracts import Refusal
from app.tally.host import learning_turn
from app.tally.tae import analysis


CASES = [
    ("observation", False), ("observation", True), ("analysis", False),
    ("analysis", True), ("investigation", False), ("probe", False),
    ("version", False), ("report", False),
]


def test_all_method_ids_are_distinct_explicit_semantic_versions():
    names = [editions.active(kind, scoped)["edition"] for kind, scoped in CASES]
    names += [learning_turn.implementation(), editions.AXIS_METHOD]
    assert editions.active("analysis")["edition"] == analysis.EDITION
    assert len(names) == len(set(names))
    for name in names:
        family, version = name.split("/")
        assert family and len(version.split(".")) == 3
        assert all(str(int(field)) == field for field in version.split("."))


@pytest.mark.parametrize("kind,scoped", CASES)
def test_replay_requires_pinned_dependencies_and_unmodified_edition(kind, scoped):
    manifest = editions.active(kind, scoped)
    original = deepcopy(manifest)
    body = {"kind": kind, "scoped": scoped, "method_manifest": manifest}
    assert editions.available(body)
    assert manifest["fingerprint"] == manifest["edition"]
    for field in ["runtime", "sources"]:
        manifest[field]["unknown"] = "changed"
        assert not editions.available(body)
        assert editions.active(kind, scoped) == original
        del manifest[field]["unknown"]
    manifest["edition"] = "legacy/1.0.0"
    with pytest.raises(Refusal) as exc:
        editions.check(body)
    assert exc.value.code == "method_unavailable"
    assert body["method_manifest"]["edition"] == "legacy/1.0.0"


def test_method_identity_never_opens_or_hashes_the_source_tree(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("method identity must not read local program files")

    monkeypatch.setattr("pathlib.Path.read_text", forbidden)
    monkeypatch.setattr("pathlib.Path.read_bytes", forbidden)
    for kind, scoped in CASES:
        editions.active(kind, scoped)
    assert learning_turn.implementation() == editions.LEARNING_METHOD


def test_legacy_receipts_remain_identifiable_but_cannot_issue_new_actions():
    assert learning_turn.prior_method({"resources": {"method": "1" * 64}})
    assert learning_turn.prior_method({"resources": {"action": "before-versions"}})
    assert not learning_turn.prior_method({"resources": {"method": editions.LEARNING_METHOD}})
    assert not learning_turn.prior_method({})
    assert not editions.available({"kind": "unsupported", "method_manifest": {}})
    assert not editions.available({"kind": "observation", "method_manifest":
                                   editions.active("observation", True)})
