"""Allowlisted replay packages.

No code is read from a record or supplied by a client. An edition names the
implementation, its numerical runtime and the code that enforces its contract.
An unavailable edition still has a readable original, never a silent upgrade.
"""
from __future__ import annotations

import ast
import decimal
import platform
from functools import lru_cache
from importlib.resources import files

import pydantic

from .contracts import Json, Refusal, digest, require

_SHARED = ("contracts", "tsm/model", "tsm/evaluation", "tsm/capabilities")
_METHODS = {
    "observation": ("tse/1.0.0", ("tsm/binding", "tse/calendar", "tse/facts", "tse/aggregate")),
    "analysis": ("tae/1.0.0", (
        "tse/materials", "tse/planning", "tae/requirements", "tae/analysis", "tae/contributions", "tae/formula", "tae/search", "tse/rollup",
        "host/service:calculate,reference_of", "app/analysis/decompose:_as_fraction_or_zero,ratio_effects",
        "app/engine/issuance:decide_tier")),
    "investigation": ("tae.investigation/1.0.0", (
        "tae/investigation", "tae/drivers", "tsm/binding", "tse/evidence", "tse/facts", "tse/calendar")),
    "probe": ("tae.probe/1.0.0", (
        "host/probing", "host/probe_replay", "tae/probes", "tae/requirements:contribution", "tae/contributions",
        "app/analysis/decompose:_as_fraction_or_zero,ratio_effects", "tsm/binding", "tsm/graph", "tsm/knowledge",
        "tsm/predicates", "tsm/identity:predicate,slots", "tse/qualified:test", "tse/reader", "tse/request",
        "host/learning:Source,TrialMeter,tables,projection,read_trial", "host/agent:Consent,destination,ask",
        "app/ledger/docdraft:_normalized,verify_quote", "app/db/base:new_id,utcnow,UTCDateTime",
        "host/service:check_enabled",
        "host/access:authorize,definition,audience,identity,manager,current_sources,validate_actor,signer,event",
        "host/records:load,original,materials,ensure_usable,notices,applies,_depends_on,claim_sides,validity",
        "host/correction:_check,_Budget,_Atom,_atom,_query,_normal,_cases,_same_truth,"
        "_Scope,_scope,_SealedScope,_scope_pair,_check_point,disproved",
        "app/api/deps:current_principal",
        "app/data/rls", "app/data/guard", "app/data/names", "app/data/catalog:resolve_table_name",
        "app/data/semantic_metrics:_quote_single_part,_quote_ident,_format_table_ref,_lookup_column_meta,_format_col_ref",
        "app/data/table_versions:upload_options,verify_snapshot_manifest,bind_snapshot,resolve_source",
        "app/data/engine")),
    "version": ("tae.versions/1.0.0", ("tae/version", "tse/aggregate", "host/versions:common_domain,evaluate")),
    "report": ("tally.report/1.0.0", ("host/reports:panel,compose", "app/engine/issuance:decide_tier",
                                      "tae/analysis:claim")),
}


@lru_cache(maxsize=None)
def _fingerprint(spec: str) -> str:
    path, _, symbols = spec.partition(":")
    name = path[4:] if path.startswith("app/") else "tally/" + path
    try:
        tree = ast.parse(files("app").joinpath(name + ".py").read_text(encoding="utf-8"))
    except (OSError, ValueError, SyntaxError) as exc:
        raise Refusal("missing_code", "本机未安装可定位的复算组件。", status=409) from exc
    if symbols:
        wanted = set(symbols.split(","))
        tree.body = [f for f in tree.body if getattr(f, "name", None) in wanted]
        require(len(tree.body) == len(wanted), "registry_mismatch", "方法登记与安装内容不符。", status=409)
    # Exclude filenames, source line offsets and formatting from the identity.
    return digest(ast.dump(tree, include_attributes=False))


@lru_cache(maxsize=None)
def active(kind: str, scoped: bool = False) -> Json:
    edition, units = _METHODS[kind]
    if scoped and kind == "observation":
        edition += ".scoped-3"
        units = (*units, "tse/reader:columns,compile_projection,read", "tsm/identity", "tsm/knowledge", "tsm/graph", "tsm/predicates", "tse/qualified", "tse/request")
    if scoped and kind == "analysis":
        edition += ".scoped-3"
        units = (*units, "host/service:demands", "host/intent:assemble,check_reading,title,destinations", "tae/axes", "tse/request", "tsm/predicates")
    runtime = {"python": platform.python_implementation() + " " + platform.python_version(),
               "decimal": decimal.__libmpdec_version__, "pydantic": pydantic.__version__}
    manifest = {"edition": edition, "runtime": runtime, "sources": {u: _fingerprint(u) for u in (*_SHARED, *units)}}
    return {"fingerprint": digest(manifest), **manifest}


def available(body: Json) -> bool:
    try:
        return body.get("method_manifest") == active(body["kind"], body.get("scoped", False))
    except (KeyError, Refusal):
        return False


def check(body: Json) -> None:
    require(available(body), "method_unavailable", "原始计算方法或依赖版本未安装。可按权限阅读原件，不能以新方法代替复核。",
            status=409)
