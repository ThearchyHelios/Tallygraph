"""Method names describe semantics. Historical manifests are never upgraded on read."""
from __future__ import annotations

import decimal
import platform

import pydantic

from .contracts import Json, Refusal, require
from .tae.analysis import EDITION as _ANALYSIS
from .tae.analysis import EDITION_V2 as _GRAPH_ANALYSIS

# Breaking changes require a new major. Never infer an edition from source text,
# filenames, the local installation, a client field or a model response.
LEARNING_METHOD = "tally.learning/3.0.0"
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
_GRAPH = {
    "observation": ("tse.graph/2.0.0", {}),
    "analysis": (_GRAPH_ANALYSIS, {"observation": "tse.graph/2.0.0"}),
    "analysis_v2": (_GRAPH_ANALYSIS, {"observation": "tse.graph/2.0.0"}),
    "version": ("tae.versions.graph/2.0.0", {"observation": "tse.graph/2.0.0"}),
}


def active(kind: str, scoped: bool = False, *, unified: bool = False) -> Json:
    """Return a fresh receipt. Runtime compatibility is checked separately from identity."""
    require(not (unified and scoped), "method_unavailable", "不能混合历史和统一图版本。")
    methods = _GRAPH if unified else _SCOPED if scoped and kind in _SCOPED else _METHODS
    edition, dependencies = methods[kind]
    runtime = {"python": platform.python_implementation() + " " + platform.python_version(),
               "decimal": decimal.__libmpdec_version__, "pydantic": pydantic.__version__}
    # Keep the field consumed by historical clients, with an explicit semantic ID.
    return {"edition": edition, "fingerprint": edition, "runtime": runtime,
            "sources": dict(dependencies)}


def available(body: Json) -> bool:
    try:
        scope = body.get("scoped", False)
        unified = body.get("unified", False)
        if type(scope) is not bool or type(unified) is not bool:
            return False
        expected = active(body["kind"], scope, unified=True) if unified else active(body["kind"], scope)
        return body.get("method_manifest") == expected
    except (KeyError, TypeError, Refusal):
        return False


def check(body: Json) -> None:
    require(available(body), "method_unavailable", "原始计算方法或依赖版本未安装。可按权限阅读原件，不能以新方法代替复核。",
            status=409)
