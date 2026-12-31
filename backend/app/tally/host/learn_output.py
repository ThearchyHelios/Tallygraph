"""Declared, destination-specific learning output and its data-free transport schema."""
from __future__ import annotations

import json
import re
from copy import deepcopy

import app.harness_path  # noqa: F401
from agentlab_harness.dispatch import strict_json, unique_pairs

from ..contracts import Refusal, digest
from ..v2_contracts.llm_protocol import ModelCallSpec, ModelDecodeDiagnostic, ModelResponseEnvelope, ProtocolMode

VERSION = "tally.learning.output/1"
SETTING = "tally_learning_output"
TOOLS = "openai_tools_strict"  # Existing destination-bound declarations remain valid.
NATIVE = (TOOLS, "native_tools_strict", "native_tools_tolerant")
# Destination aliases resolve to the frozen provider modes before constructing ModelCallSpec.
_ALIASES = {"tool_call": "native_tools_tolerant", "repair_only": "prompt_validated"}


def protocol(mode: str) -> ProtocolMode:
    return {TOOLS: "native_tools_strict", "prompt": "prompt_validated", **_ALIASES}.get(mode, mode)


def profile(row, *, retry=False):
    """No inference from model names or general connection health. Preserve undeclared connections."""
    target = digest([VERSION, row.id, row.kind, row.base_url, row.default_model])
    extra = getattr(row, "extra", None) or {}
    compatible = row.kind in ("openai", "openai_compatible")
    if SETTING not in extra:
        mode = "json_object" if retry and row.kind == "openai_compatible" else "prompt"
        status = "undeclared"
    else:
        spec = extra[SETTING]
        mode = spec.get("format") if type(spec) is dict else None
        if (mode not in ("json_schema", "json_object", "prompt", "prompt_validated", *NATIVE, *_ALIASES)
                or spec != dict(version=VERSION, target=target, format=mode)
                or (protocol(mode) != "prompt_validated" and not compatible)):
            mode, status = "unsupported", "unsupported"
        else:
            mode = _ALIASES.get(mode, mode)
            status = {"json_object": "syntax_only", "prompt_validated": "prompt_only"}.get(
                protocol(mode), "declared")
    return dict(version=VERSION, target=target, format=mode, status=status)


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _array(items):
    return {"type": "array", "items": items}


def _ref(name):
    return {"$ref": "#/$defs/" + name}


def _portable(node, strict):
    """Keep the supported structural subset, preserving Pydantic defaults in tolerant mode."""
    def visit(child):
        return _portable(child, strict)

    if "properties" in node:
        result = _object(**{k: visit(v) for k, v in node["properties"].items()})
        if not strict:
            result["required"] = node.get("required", [])
        return result
    values = node.get("additionalProperties")
    if node.get("patternProperties"):
        values, = node["patternProperties"].values()
    if isinstance(values, dict):
        # A strict object cannot have arbitrary user keys. Use a reversible list of pairs.
        return _array(_object(key={"type": "string"}, value=visit(values)))
    if "items" in node:
        return _array(visit(node["items"]))
    if "anyOf" in node:
        return {"anyOf": [visit(v) for v in node["anyOf"]]}
    if node.get("type") == "object":
        raise ValueError("An open object needs an explicit transport mapping")
    return {k: node[k] for k in ("type", "enum", "$ref") if k in node}


def schema(stage, tools, *, strict=True, table_tags=(), metric_tags=()):
    """Compile the actual learning wire, including the input expression tree before normalization."""
    if stage == "inquiry":
        return _object(action_id={"type": "string"}, fingerprint={"type": "string"})
    from ..tsm.knowledge import Proposal
    from .active_learning import Notes
    from .learn_protocol import Grounding

    defs = {}
    condition = {"anyOf": [_ref("Condition"), {"type": "null"}]}

    def contract(model):
        node = model.model_json_schema()
        defs.update(node.pop("$defs", {}))
        return node

    proposal, notes = contract(Proposal), contract(Notes)
    fields = proposal["properties"]
    # Storage accepts immutable pins. No transport accepts a model-authored pin.
    defs.pop("MetricRefProposal")
    variant = defs["Interpretation"]["properties"]
    if metric_tags:
        if (len(metric_tags) > 32 or set(metric_tags) != {f"M{i + 1}" for i in range(len(metric_tags))}):
            raise Refusal("consent", "发布指标编号必须来自授权目录。")
        defs["FormulaProposal"]["properties"]["metric_ref"] = {
            "anyOf": [{"type": "string", "enum": sorted(metric_tags)}, {"type": "null"}]}
        if not table_tags:
            fields["fact"] = fields["roster"] = variant["left"] = variant["right"] = {"type": "null"}
    else:
        # Replay the pre-composite transport exactly, including its non-nullable links.
        fields["fact"] = _ref("Fact")
        variant["left"] = _ref("Input")
        variant.pop("formulas")
        variant.pop("output")
        defs.pop("FormulaProposal")
        defs["Input"]["properties"].pop("unit")
    fields.update(notes["properties"])
    fields["grounding"] = _ref("Grounding")
    proposal["required"].append("grounding")
    defs["Grounding"] = contract(Grounding)
    defs["Grounding"]["properties"]["version"] = {"type": "integer", "enum": [1]}
    variant["population"] = {"type": "null"} if metric_tags and not table_tags else condition
    defs["Input"]["properties"]["where"] = condition
    defs["Condition"] = {"anyOf": [
        _ref("Test"), _object(all=_array(_ref("Condition"))), _object(any=_array(_ref("Condition"))),
        _object(**{"not": _ref("Condition")}),
    ]}
    gap = _object(question=fields["question"], issues=fields["issues"])
    gap["required"] = ["question"]
    actions = [_object(proposal=proposal), gap]
    if stage == "independent" and tools:
        raise Refusal("consent", "独立抽取不能使用工具。")
    for tool in tools:
        args = contract(tool.get_input_schema())
        if tool.name == "check_distribution":
            args["properties"].update(where=condition, against=condition)
        actions.append(_object(**{tool.name: args}))
    action = actions[0] if stage == "independent" else {"anyOf": actions}
    root = _portable(_object(action=action), strict)
    root["$defs"] = {name: _portable(spec, strict) for name, spec in defs.items()}
    # Only host-issued ordinals can enter the schema, never physical names or row values.
    if any(not isinstance(t, str) or not re.fullmatch(r"T[1-9][0-9]*", t) for t in table_tags):
        raise Refusal("consent", "目录标识必须是宿主生成的 T 编号。")
    table = {"type": "string", **({"enum": list(table_tags)} if table_tags else {"pattern": r"^T[1-9]\d*$"})}
    if metric_tags and not table_tags:
        table = {"type": "null"}
    for name in ("Fact", "Relation"):
        root["$defs"][name]["properties"]["table"] = table
    root["$defs"]["RelationCandidate"]["properties"]["dimension_table"] = table
    for action in root["properties"]["action"].get("anyOf", ()):
        for name, params in action["properties"].items():
            if name in ("check_relation_cardinality", "check_temporal_coverage"):
                params["properties"]["table"] = table
                if name == "check_relation_cardinality":
                    params["properties"]["dimension_table"] = table
    root["$defs"]["Claim"] = _claims(root["$defs"]["Claim"], table, strict, composite=bool(metric_tags))
    if stage == "independent":
        from .learn_tasks import PHASE2, PHASE3

        description = PHASE2 if table_tags or not metric_tags else ""
        if metric_tags:
            description = (description + "\n" + PHASE3).strip()
        root["properties"]["action"]["properties"]["proposal"]["description"] = description
    return root


def _claims(definition, table, strict, *, composite=False):
    """The same kind-to-slot vocabulary for native functions, scoped repairs and JSON Schema."""
    fields = definition["properties"].copy()
    kind = fields.pop("kind")
    fields.pop("slot")
    fields["table"] = {"anyOf": [table, {"type": "null"}]}
    for key in ("start", "branch", "variant"):
        fields[key]["anyOf"].sort(key=lambda opt: opt.get("type") != "null")

    def claim(kinds, slots, **required):
        path = {"enum": slots} if isinstance(slots, list) else {} if composite else {"pattern": slots}
        props = dict(kind={"type": "string", "enum": kinds}, slot={"type": "string", **path})
        if strict:
            return _object(**props, **(fields | required))
        return {"properties": props | required, "required": ["kind", "slot", "quote", *required]}

    choices = [
        claim(["source"], ["fact", "roster"], table=table),
        claim(["identity"], ["time", "identity"], field={"type": "string"}),
        claim(["measure"], ["left", "right"]),
        claim(["requirement"], ["goal", "scope"]),
        claim(["axis"], r"^axes\..+$"),
        claim(["condition", "exception"], r"^(population|left|right)\..+$",
              op={"type": "string"}, values=next(v for v in fields["values"]["anyOf"] if v["type"] == "array")),
    ]
    if table["type"] == "null":
        # No physical claim or table can be grounded in a metrics-only study.
        return claim(["requirement"], ["goal", "scope"], table=table, field={"type": "null"}) if strict else {
            **definition, "properties": dict(fields, kind={"type": "string", "enum": ["requirement"]},
                                              slot={"type": "string", "enum": ["goal", "scope"]},
                                              field={"type": "null"}, table=table)}
    if strict:
        return {"anyOf": choices}
    # Tolerant gateways often display only the common properties. Keep the required
    # triple and put the discriminator before the dependent slot in that view too.
    slot = dict(type="string", description=(
        "source 用 fact 或 roster，identity 用 time 或 identity，measure 用 left 或 right，"
        "requirement 用 goal 或 scope，axis 用 axes.列名，condition/exception 用 population.列名、left.列名或 right.列名。"))
    return {**definition, "properties": dict(kind=kind, slot=slot, **fields), "anyOf": choices}


def _mapping(entries):
    if any(p["key"].strip() != p["key"] for p in entries):
        raise ValueError("Ambiguous key")
    return unique_pairs((p["key"], p["value"]) for p in entries)


def proposal_maps(args):
    """Convert all transport maps, including those nested in alternative role selections."""
    obj = deepcopy(args)
    for key in ("axes", "types", "basis"):
        if key in obj:
            obj[key] = _mapping(obj[key])
    for owner in [obj, *obj.get("variants", [])]:
        for edge in owner.get("relations", []):
            if "exposed_terms" in edge:
                edge["exposed_terms"] = _mapping(edge["exposed_terms"])
    return obj


def _validation_view(contract, data):
    """Expand only additive empty defaults for old strict responses, never a citation or an old field."""
    defs = contract.get("$defs", {})
    if (not isinstance(data, dict) or
            ("fact_id" not in defs.get("Fact", {}).get("required", ())
             and "relations" not in defs.get("Interpretation", {}).get("required", ()))):
        return data
    action = data.get("action", {})
    if not isinstance(action, dict):
        return data
    target = action.get("proposal") if "action" in data else data
    if not isinstance(target, dict):
        return data
    obj = deepcopy(target)
    if "action" in data:
        props = {"relations", "rule_layers", "extra_facts"}
    else:
        props = contract.get("properties", {})
    for name in ("relations", "rule_layers", "extra_facts"):
        if name in props:
            obj.setdefault(name, [])
    extras = obj.get("extra_facts")
    for fact in [obj.get("fact"), *(extras if isinstance(extras, list) else [])]:
        if isinstance(fact, dict):
            for name in ("fact_id", "revision_mode", "revision_col", "known_at_col",
                         "cancelled_col", "moved_day_policy", "missing_group"):
                fact.setdefault(name, None)
    variants = obj.get("variants")
    for variant in variants if isinstance(variants, list) else []:
        if not isinstance(variant, dict):
            continue
        variant.setdefault("relations", [])
        variant.setdefault("rule_layers", [])
        if "FormulaProposal" in defs:
            variant.setdefault("formulas", [])
            variant.setdefault("output", None)
            nodes = variant["formulas"]
            for node in nodes if isinstance(nodes, list) else []:
                if isinstance(node, dict):
                    for key, default in (("inputs", []), ("metric_ref", None), ("constant_value", None),
                                         ("label", "计算项"), ("unit", ""), ("denominator", "positive")):
                        node.setdefault(key, default)
        for slot in ("left", "right"):
            if isinstance(variant.get(slot), dict):
                variant[slot].setdefault("fact_id", None)
                if "FormulaProposal" in defs:
                    variant[slot].setdefault("unit", None)
    return {**data, "action": {**action, "proposal": obj}} if "action" in data else obj


def decode(text, contract, stage):
    """A gateway can ignore response_format. Validate exactly what was requested before unwrapping."""
    from jsonschema import Draft202012Validator

    try:
        data = strict_json(text)
    except (ValueError, TypeError, RecursionError) as exc:
        raise Refusal("model_json_invalid", "接入未返回唯一、完整的 JSON 对象。") from exc
    try:
        if type(data) is not dict:
            raise ValueError
        if contract is None:
            return data
        if not Draft202012Validator(contract).is_valid(_validation_view(contract, data)):
            raise ValueError
        if stage == "inquiry":
            return data
        action = data["action"]
        if "question" in action:
            return action
        if "proposal" in action:
            return proposal_maps(action["proposal"])
        name, = action
        result = action[name]
        if name == "check_distribution" and "types" in result:
            result["types"] = _mapping(result["types"])
        return {"tool": name, "args": result}
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise Refusal("model_protocol_invalid", "接入未遵守本次声明的输出结构。") from exc


def schema_problem(contract, value):
    """Return only schema-controlled locations and constraint names, never rejected values."""
    from jsonschema import Draft202012Validator

    issue = next(Draft202012Validator(contract).iter_errors(_validation_view(contract, value)), None)
    if not issue:
        return None
    # anyOf includes disjoint actions. Prefer the branch that matched the
    # most structure over an unrelated alternative missing its root field.
    while issue.context:
        options = issue.context
        if isinstance(issue.instance, dict) and "kind" in issue.instance:
            for i, branch in enumerate(issue.schema.get("anyOf", [])):
                if issue.instance["kind"] in branch.get("properties", {}).get("kind", {}).get("enum", []):
                    options = [err for err in options if err.relative_schema_path[0] == i] or options
                    break
        issue = max(options, key=lambda err: (len(err.absolute_path), err.validator != "type"))
    path = list(issue.absolute_path)
    category = "schema_validation"
    if issue.validator == "required":
        missing = next(k for k in issue.validator_value if k not in issue.instance)
        path.append(missing)
        field = issue.schema.get("properties", {}).get(missing, {})
        if any(branch.get("type") == "null" for branch in field.get("anyOf", ())):
            category = "missing_optional_fields"
    detail = str(issue.validator)
    if len(path) >= 3 and path[-3] == "claims" and path[-1] == "slot":
        detail = ("slot 只能按 kind 选择。source 用 fact/roster，identity 用 time/identity，measure 用 left/right，"
                  "requirement 用 goal/scope，axis 用 axes.列名，condition/exception 用 population.列名 或 left/right.列名。")
    return category, ".".join(map(str, path)) or "$", detail


def usage_counts(usage):
    """Charge a known count once. A contradictory alias never authorizes adoption."""
    counts = {}
    valid = all(type(n) is int and 0 <= n < 2**63 for n in usage.values())
    for canonical, alias in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
        values = {usage[k] for k in (canonical, alias)
                  if type(usage.get(k)) is int and 0 <= usage[k] < 2**63}
        counts[canonical] = max(values, default=None)
        valid &= len(values) <= 1
    return counts, valid


def truncated(reason):
    return isinstance(reason, str) and reason.strip().lower() in (
        "length", "max_tokens", "max_output_tokens", "incomplete", "model_context_window_exceeded",
        "context_window_exceeded", "context_length_exceeded",
    )


def _prompt_json(text: str, *, allow_intro: bool) -> str:
    """Blind extraction may unwrap a sole fence but must account for the entire reply."""
    raw = text.strip()
    parts = raw.split("```", 2)
    if len(parts) != 3 or parts[2]:
        return raw
    intro = parts[0].strip()
    if intro and (not allow_intro or len(intro) > 256 or len(intro.splitlines()) > 1
                  or any(c in intro for c in "{}[]<>`")
                  or not intro[0].isalpha() or intro in {"true", "false", "null", "NaN", "Infinity"}):
        return raw
    language, _, body = parts[1].partition("\n")
    if language.strip().lower() not in ("", "json") or not body.lstrip().startswith("{"):
        return raw
    return body.strip()


def decode_response(spec: ModelCallSpec, data: dict, *, usage: dict) -> ModelResponseEnvelope:
    """Normalize a single assistant response before exposing an action to any tool."""
    policy = spec.policy
    model = data.get("model")
    result = dict(model_id=model if isinstance(model, str) else "")
    details, consistent = usage_counts(usage)

    def outcome(category, field=None, detail="", *, repair=False):
        diagnostic = ModelDecodeDiagnostic(category=category, recoverable=repair, field_path=field,
                                           detail=detail, **details)
        return ModelResponseEnvelope(ok=category == "ok", diagnostic=diagnostic, **result)

    choices = data.get("choices")
    single = isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict)
    choice = choices[0] if single else {}
    stop = choice.get("finish_reason")
    if isinstance(stop, str):
        details["finish_reason"] = stop[:80]
    if (details["output_tokens"] or 0) > spec.max_tokens or truncated(stop):
        return outcome("budget_exhausted", "max_tokens", "模型回复超限或被截断。")
    if not consistent:
        return outcome("transport_error", "usage", "模型用量回执无效或计数不一致。")
    if not single:
        return outcome("multiple_tool_calls", "choices", "要求唯一回复。")
    if model != spec.destination_model:
        return outcome("transport_error", "model", "模型标识与授权不一致。")
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant" or message.get("function_call"):
        return outcome("schema_validation", "message", "要求单一助手回复。")
    if message.get("refusal"):
        return outcome("transport_error", "message.refusal", "接入拒绝输出。")
    reasoning = {k: message[k] for k in ("reasoning_content", "reasoning", "reasoning_details")
                 if message.get(k) is not None}
    if reasoning and not policy.allow_reasoning_content:
        return outcome("envelope_extra_keys", "message.reasoning_content", "本次未授权推理内容。")
    if reasoning:
        result["reasoning_payload"] = reasoning
        text = reasoning.get("reasoning_content", reasoning.get("reasoning"))
        if isinstance(text, str):
            result["reasoning_text"] = text
    content = message.get("content")
    calls = message.get("tool_calls")
    native = spec.mode in NATIVE
    if native and spec.tool_choice != "none" and (calls or spec.tool_choice != "auto"):
        if stop != "tool_calls":
            return outcome("finish_reason_mismatch", "finish_reason", "原生函数调用须以 tool_calls 结束。", repair=True)
        if content is not None and (type(content) is not str or
                                    (content.strip() if policy.strip_whitespace_content else content)):
            return outcome("non_empty_content", "message.content", "只返回函数调用，不写正文。", repair=True)
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            return outcome("multiple_tool_calls", "tool_calls", "每步只允许一次函数调用。", repair=True)
        call = calls[0]
        if call.keys() - {"function", "id", "type", *policy.allow_extra_tool_call_keys}:
            return outcome("envelope_extra_keys", "tool_calls.0", "函数调用外层包含未声明字段。", repair=True)
        uid, fun = call.get("id"), call.get("function")
        if (call.get("type") != "function" or not isinstance(uid, str) or not 0 < len(uid) <= 256
                or not all(32 < ord(c) < 127 for c in uid) or not isinstance(fun, dict)
                or fun.keys() != {"name", "arguments"} or not isinstance(fun["arguments"], str)):
            return outcome("schema_validation", "tool_calls.0.function", "函数调用结构无效。", repair=True)
        name = fun["name"]
        menu = {tool["function"]["name"]: tool["function"]["parameters"] for tool in spec.tools}
        if (not isinstance(name, str) or name not in menu or
                isinstance(spec.tool_choice, dict) and spec.tool_choice.get("function", {}).get("name") != name):
            return outcome("tool_not_found", "tool_calls.0.function.name", "只允许当前菜单中的函数。", repair=True)
        result.update(tool_call_id=uid, tool_name=name)
        details["tool_name"] = name
        raw, contract = fun["arguments"], menu[name]
    else:
        if calls or not isinstance(content, str):
            return outcome("schema_validation", "message.content", "必须返回单一文本对象。")
        if stop not in ("stop", "end_turn", "stop_sequence", "completed"):
            return outcome("finish_reason_mismatch", "finish_reason", "回复未正常结束。", repair=True)
        raw, contract = content, spec.output_schema
        if spec.mode == "prompt_validated":
            raw = _prompt_json(raw, allow_intro=spec.stage != "reextract")
    result["raw_text"] = raw
    try:
        if spec.mode == "prompt_validated" and spec.stage != "reextract" and raw.startswith("<tool_call>"):
            from agentlab_harness.agent.structured import action
            obj = action(raw)
        else:
            obj = strict_json(raw)
        if not isinstance(obj, dict):
            return outcome("schema_validation", "$", "回复须为 JSON 对象。", repair=True)
        result["arguments"] = obj
        if contract and (issue := schema_problem(contract, obj)):
            return outcome(*issue, repair=True)
    except (ValueError, TypeError, RecursionError) as exc:
        where = f"line {exc.lineno} column {exc.colno}" if isinstance(exc, json.JSONDecodeError) else "$"
        return outcome("json_syntax", where, "请返回完整 JSON 对象，属性名不能重复。", repair=True)
    return outcome("ok")
