"""Declared, destination-specific learning output and its data-free transport schema."""
from __future__ import annotations

import json

from ..contracts import Refusal, digest

VERSION = "tally.learning.output/1"
SETTING = "tally_learning_output"
TOOLS = "openai_tools_strict"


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
        if (mode not in ("json_schema", "json_object", "prompt", TOOLS)
                or spec != dict(version=VERSION, target=target, format=mode)
                or (mode != "prompt" and not compatible)):
            mode, status = "unsupported", "unsupported"
        else:
            status = {"json_schema": "declared", TOOLS: "declared",
                      "json_object": "syntax_only", "prompt": "prompt_only"}[mode]
    return dict(version=VERSION, target=target, format=mode, status=status)


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _array(items):
    return {"type": "array", "items": items}


def _ref(name):
    return {"$ref": "#/$defs/" + name}


def _strict(node):
    """Portable structural subset. The original host validators still enforce all value constraints."""
    if "properties" in node:
        return _object(**{k: _strict(v) for k, v in node["properties"].items()})
    values = node.get("additionalProperties")
    if node.get("patternProperties"):
        values, = node["patternProperties"].values()
    if isinstance(values, dict):
        # A strict object cannot have arbitrary user keys. Use a reversible list of pairs.
        return _array(_object(key={"type": "string"}, value=_strict(values)))
    if "items" in node:
        return _array(_strict(node["items"]))
    if "anyOf" in node:
        return {"anyOf": [_strict(v) for v in node["anyOf"]]}
    if node.get("type") == "object":
        raise ValueError("An open object needs an explicit transport mapping")
    return {k: node[k] for k in ("type", "enum", "$ref") if k in node}


def schema(stage, tools):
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
        for name, spec in node.pop("$defs", {}).items():
            defs[name] = spec
        return node["properties"]

    fields = {**contract(Proposal), **contract(Notes)}
    fields["grounding"] = _ref("Grounding")
    grounding = contract(Grounding)
    grounding["version"] = {"type": "integer", "enum": [1]}
    defs["Grounding"] = _object(**grounding)
    defs["Interpretation"]["properties"]["population"] = condition
    defs["Input"]["properties"]["where"] = condition
    defs["Condition"] = {"anyOf": [
        _ref("Test"), _object(all=_array(_ref("Condition"))), _object(any=_array(_ref("Condition"))),
        _object(**{"not": _ref("Condition")}),
    ]}
    actions = [_object(proposal=_object(**fields)), _object(question=fields["question"], issues=fields["issues"])]
    if stage == "independent":
        # A new one-shot extraction has no operations and cannot borrow a previous choice.
        if tools:
            raise Refusal("consent", "独立抽取不能使用工具。")
        root = _strict(_object(action=actions[0]))
        root["$defs"] = {name: _strict(spec) for name, spec in defs.items()}
        return root
    for tool in tools:
        args = contract(tool.get_input_schema())
        if tool.name == "check_distribution":
            args.update(where=condition, against=condition)
        actions.append(_object(**{tool.name: _object(**args)}))
    root = _strict(_object(action={"anyOf": actions}))
    root["$defs"] = {name: _strict(spec) for name, spec in defs.items()}
    return root


def _unique(pairs):
    out = {}
    for name, value in pairs:
        if name in out:
            raise ValueError("Duplicate property")
        out[name] = value
    return out


def _mapping(entries):
    if any(p["key"].strip() != p["key"] for p in entries):
        raise ValueError("Ambiguous key")
    return _unique((p["key"], p["value"]) for p in entries)


def _invalid_constant(_):
    raise ValueError("Non-finite number")


def decode(text, contract, stage):
    """A gateway can ignore response_format. Validate exactly what was requested before unwrapping."""
    from jsonschema import Draft202012Validator

    try:
        data = json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    except (ValueError, TypeError, RecursionError):
        raise Refusal("model_json_invalid", "接入未返回唯一、完整的 JSON 对象。") from None
    try:
        if type(data) is not dict:
            raise ValueError
        if contract is None:
            return data
        if not Draft202012Validator(contract).is_valid(data):
            raise ValueError
        if stage == "inquiry":
            return data
        action = data["action"]
        if "question" in action:
            return action
        if "proposal" in action:
            result = action["proposal"]
            fields = ("axes", "types", "basis")
        else:
            name, = action
            result = action[name]
            fields = ("types",) if name == "check_distribution" else ()
        for key in fields:
            if result[key] is not None:
                result[key] = _mapping(result[key])
        return result if "proposal" in action else {"tool": name, "args": result}
    except (KeyError, TypeError, ValueError, RecursionError):
        raise Refusal("model_protocol_invalid", "接入未遵守本次声明的输出结构。") from None
