"""Method names describe semantics. Historical manifests are never upgraded on read."""
from __future__ import annotations

import decimal
import platform

import pydantic

from .contracts import Json, Refusal, require
from .tae.analysis import EDITION as _ANALYSIS

# Breaking changes require a new major. Never infer an edition from source text,
# filenames, the local installation, a client field or a model response.
LEARNING_METHOD = "tally.learning/2.0.0"
AXIS_METHOD = "tae.axes/1.0.0"
_OBSERVATION = "tse/2.0.0"
_SCOPED_OBSERVATION = "tse.scoped/2.0.0"
_SCOPED_ANALYSIS = "tae.scoped/2.0.0"
_METHODS = {
    "observation": (_OBSERVATION, {}),
    "analysis": (_ANALYSIS, {"observation": _OBSERVATION, "tae/axes": AXIS_METHOD}),
    "investigation": ("tae.investigation/2.0.0", {"observation": _OBSERVATION}),
    "probe": ("tae.probe/2.0.0", {
        "host/probing": "2.0.0", "host/probe_replay": "2.0.0", "tae/probes": "1.0.0",
        "observation": _SCOPED_OBSERVATION, "analysis": _SCOPED_ANALYSIS,
    }),
    "version": ("tae.versions/2.0.0", {"observation": _OBSERVATION}),
    "report": ("tally.report/2.0.0", {"analysis": _ANALYSIS, "scoped_analysis": _SCOPED_ANALYSIS}),
}
_SCOPED = {
    "observation": (_SCOPED_OBSERVATION, {"observation": _OBSERVATION}),
    "analysis": (_SCOPED_ANALYSIS, {"observation": _SCOPED_OBSERVATION,
                                    "analysis": _ANALYSIS, "tae/axes": AXIS_METHOD}),
}


def active(kind: str, scoped: bool = False) -> Json:
    """Return a fresh receipt. Runtime compatibility is checked separately from identity."""
    edition, dependencies = (_SCOPED if scoped and kind in _SCOPED else _METHODS)[kind]
    runtime = {"python": platform.python_implementation() + " " + platform.python_version(),
               "decimal": decimal.__libmpdec_version__, "pydantic": pydantic.__version__}
    # Keep the field consumed by historical clients, with an explicit semantic ID.
    return {"edition": edition, "fingerprint": edition, "runtime": runtime,
            "sources": dict(dependencies)}


def available(body: Json) -> bool:
    try:
        scope = body.get("scoped", False)
        return type(scope) is bool and body.get("method_manifest") == active(body["kind"], scope)
    except (KeyError, TypeError, Refusal):
        return False


def check(body: Json) -> None:
    require(available(body), "method_unavailable", "原始计算方法或依赖版本未安装。可按权限阅读原件，不能以新方法代替复核。",
            status=409)
