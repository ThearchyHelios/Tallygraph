"""Inventory from authorized input; demand from signed rules; supply from actual read receipts."""
from __future__ import annotations

from collections import Counter

from ..contracts import Refusal, digest, require
from ..tsm.knowledge import Proposal, composite, metric_catalog
from . import learn_coverage


def checked_refs(state, proposal):
    """A proposal can cite a catalog entry, never introduce one or alter a pin."""
    if not composite(proposal):
        return {}
    try:
        pins = metric_catalog(state.get("published_metrics", {}), object_id=state.get("object"),
                              previous=state.get("previous"))
        refs = Proposal.model_validate(proposal).metric_refs()
        require(all(pins.get(tag) == ref for tag, ref in refs.items()),
                "metric_mismatch", "组合提议与授权发布目录不一致。")
        return refs
    except (ValueError, TypeError):
        raise Refusal("metric_mismatch", "无法验证组合提议的发布版本。") from None


def public_metrics(state):
    """The same complete projection for primary and independent requests. No private identifiers."""
    return {tag: {k: row[k] for k in ("name", "unit", "assurance_level")}
            for tag, row in sorted(state["published_metrics"].items())}


def original(text):
    return dict(kind="text", source_id="original", version=digest(text), complete=True,
                shape=[len(text)], text=text)


def _sources(state):
    yield original(state["materials"])
    for answer in state.get("answers", []):
        text = answer["response"]
        yield dict(kind="text", source_id="answer-" + answer["action"], version=digest(answer),
                   complete=True, shape=[len(text)], text=text)
    if snapshot := state.get("published_metrics"):
        for tag, ref in metric_catalog(snapshot, object_id=state["object"], previous=state.get("previous")).items():
            yield dict(kind="metric", source_id=tag, version=digest(snapshot[tag]), complete=True,
                       shape=[1], metric_ref=ref.wire())
    for tag, asset in state["tables"].items():
        # This ordinal belongs to the authorized projection. Masked columns
        # never enter this namespace. Persist the order independently of JSONB.
        columns = [dict(name=c, type=asset["columns"][c]) for c in asset["column_order"]]
        require(len(columns) == len(asset["columns"]), "coverage_missing", "缺少原有列位置。")
        yield dict(kind="catalog", source_id=tag, version=digest(asset), complete=True,
                   table=asset["table"], shape=[len(columns)], columns=columns)


def _inputs(task_id, state):
    parts = [state["object"], state["zone"], state["tables"]]
    if state.get("published_metrics"):
        parts.append(state["published_metrics"])
    scope = digest(parts)
    return dict(task_id=task_id, scope=scope, sources=list(_sources(state)))


def pin(task_id, state):
    try:
        plan = learn_coverage.inventory(**_inputs(task_id, state))
    except (KeyError, ValueError, TypeError, Refusal):
        raise Refusal("coverage_missing", "未能逐项登记授权材料，不能使用不完整的清单。") from None
    state["inventory"] = dict(version=plan["version"], units=len(plan["units"]))


def _required(rule):
    """Enumerate the registered execution fields without a proposal, query or quote."""
    base = rule["fact"]
    if not base:
        return {}
    columns = {base["day"], *base["keys"], *rule["axes"]}
    expressions = [rule["population"]]
    for side in (rule["left"], rule["right"]):
        if side:
            expressions.append(side["where"])
            if side["field"]:
                columns.add(side["field"])
    for expr in expressions:
        columns.update(atom["field"] for branch in expr for atom in branch)
    roster = rule["roster"]
    result = {"base": (base["table"], columns)}
    if roster:
        result["expected"] = (roster["table"], {roster["day"], *roster["keys"]})
    return result


def _graph_requirements(state, *, observed=False):
    from . import access, learn_completeness
    ctl = state.get("control") or {}
    tags = {(t["source_id"], t["table"]): tag for tag, t in state["tables"].items()}
    result = {}
    for i, entry in enumerate(state["trial"]["feedback"]["results"]):
        graph = learn_completeness.graph_for(state, i, trial=True, overrides=ctl.get("overrides"))
        proof = entry["execution"]["replay_material"]["proof_inputs"]
        for branch, (sid, table, names) in access.graph_fields(graph).items():
            tag = tags[sid, table]
            kind, key = branch.split("/", 1)
            if observed:
                if kind == "fact":
                    names = names.intersection(proof[key]["fact_types"])
                elif kind == "role":
                    parent = graph.binding.relations[key].from_fact
                    names = names.intersection(proof[parent]["lookup_types"][key])
                # The roster and dated control statements, including the
                # ordered columns, are reconstructed by verify_replay_proofs.
            result[f"{i}/{branch}"] = tag, names
    return result


def _references(state, units):
    proposal = state.get("proposal") or {}
    references = checked_refs(state, proposal)
    for unit in units:
        tag = unit["source_id"]
        if unit["kind"] == "metric" and tag in references:
            yield dict(item_id="metric/" + tag, unit_id=unit["id"], source_id=tag,
                       version=unit["version"], position=dict(metric_tag=tag), value=references[tag].wire())
    index = {(u["source_id"], u["position"]["name"]): u for u in units if u["kind"] == "catalog"}
    trial = state.get("trial") or {}
    native = trial.get("feedback", {}).get("graph_trial")
    if native:
        for branch, (tag, names) in _graph_requirements(state, observed=True).items():
            table = state["tables"][tag]
            for name in sorted(names):
                yield dict(item_id=branch, unit_id=index[tag, name]["id"], source_id=tag, version=digest(table),
                           position=dict(table=table["table"], column=table["column_order"].index(name), name=name),
                           value=dict(name=name, type=table["columns"][name]))
    for receipt in ([] if native else trial.get("receipts", [])):
        layout = receipt["layout"]
        positions = []
        require(set(layout) == {str(i) for i in range(len(layout))},
                "coverage_branch", "缺少应核对的投影分支。")
        for ordinal in range(len(layout)):
            branch, mapping = layout[str(ordinal)]
            if branch == "batch":
                control = state.get("control")
                binding = ({"table": control.get("batch_tag", control["tag"])} if control else
                           state["observation"]["decision"]["batch"])
            else:
                binding = proposal[{"base": "fact", "expected": "roster"}[branch]]
            tag = binding["table"]
            table = state["tables"][tag]
            require(table["source_id"] == receipt["source_id"] and table["snapshot_id"] == receipt["snapshot"],
                    "coverage_source", "读取回执和已绑定来源不一致。")
            for name in sorted(mapping):
                output = mapping[name]
                u = index[tag, name]
                require(type(output) is int and output == len(positions) + 1 and output < len(receipt["columns"])
                        and receipt["columns"][output] == f"tg_{output}",
                        "coverage_column", "读取回执未绑定到原投影列。")
                positions.append(output)
                yield dict(item_id=branch, unit_id=u["id"], source_id=tag, version=digest(table),
                           position=dict(table=table["table"], column=table["column_order"].index(name), name=name),
                           value=dict(name=name, type=table["columns"][name]))
        require(sorted(positions) == list(range(1, len(receipt["columns"]))),
                "coverage_column", "读取回执中的列位置重复或有缺失。")
    text = state["materials"]
    for i, (start, end) in enumerate(state.get("locations", [])):
        if proposal["variants"][i]["quote"] != text[start:end]:
            raise Refusal("coverage_text", "引文与原件坐标不一致。")
        for unit in units:
            if unit["source_id"] != "original":
                continue
            a, b = max(start, unit["position"]["start"]), min(end, unit["position"]["end"])
            if a < b:
                yield dict(item_id=f"quote-{i}", unit_id=unit["id"], source_id="original", version=digest(text),
                           position=dict(start=a, end=b), value=text[a:b])


def audit(task_id, state, verified=None):
    """No escalation on a keyword or on agreement between two text extractions."""
    inputs = _inputs(task_id, state)
    plan = learn_coverage.inventory(**inputs)
    units = plan["units"]
    require(state.get("inventory") == dict(version=plan["version"], units=len(units)),
            "coverage_drift", "登记后的原件或授权目录发生变化。")
    required = None
    dispositions = []
    if verified:
        from . import learn_dispositions, learn_registration
        chosen = next((o for o in learn_registration.options(state["mandate"])
                       if o["id"] == verified["option_id"]), None)
        require(chosen, "option_missing", "缺少当前登记的执行定义。")
        dispositions = learn_dispositions.reviewed(state, chosen, verified["agreement"])
        index = {(u["source_id"], u["position"]["name"]): u["id"] for u in units if u["kind"] == "catalog"}
        sources = (_graph_requirements(state) if verified["agreement"].get("fact_controls") else _required(verified["rule"]))
        if batch := (state.get("control") or {}).get("batch"):
            tag = state["control"].get("batch_tag", state["control"]["tag"])
            sources["batch"] = (tag, {batch["control_day_column"], batch["control_count_column"]})
        required = [dict(item_id=branch, unit_ids=[index[tag, name] for name in sorted(names)])
                    for branch, (tag, names) in sources.items()]
        refs = checked_refs(state, state["proposal"])
        required.extend(dict(item_id="metric/" + u["source_id"], unit_ids=[u["id"]])
                        for u in units if u["kind"] == "metric" and u["source_id"] in refs)

    def lookup(task, scope, version):
        if required is not None:
            return dict(task_id=task, scope=scope, version=version, registration_id=verified["registration_id"],
                        actor_id=verified["actor"], authority=verified["authority"],
                        requirements=required, dispositions=dispositions)

    report = learn_coverage.check(**inputs, lookup=lookup, citations=list(_references(state, units)))
    gaps = report["registry_only"]
    reasons = Counter(r for x in report["residual"] for r in x["reasons"])
    shared = set(report["common_omissions"] or [])
    missing = set(report["missing"])
    return dict(version=plan["version"], units=len(units), partial=len(report["partial"]),
                paragraphs=sum(u["kind"] == "text" for u in units),
                disposed=len(dispositions), residual_exclusions=sum(
                    d["action"] == "not_applicable" for d in dispositions),
                rejected=len(report["rejected"]), missing=len(report["missing"]),
                unproved_columns=len(gaps) if gaps is not None else None,
                common_omissions=sum(u["id"] in shared for u in units) if verified else None,
                residual=dict(reasons), semantic_coverage=report["semantic_coverage"],
                pending=[dict(source=u["source_id"], position=u["position"]) for u in units
                         if u["id"] in shared or (not verified and u["id"] in missing)])
