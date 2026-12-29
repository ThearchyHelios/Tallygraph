"""Turn-local OpenAI strict functions. No provider selection, retries or approval operations."""
from __future__ import annotations

import json
from copy import deepcopy

from ..contracts import Refusal, digest, require
from . import learn_output, learn_tasks

INVALID = "接入没有返回本步菜单内唯一、完整的函数调用。"
CONSENT = "实际函数菜单、上下文或模型授权与本步不一致。"
_META = {"retrieve", "profile", "check_identity", "check_distribution", "check_correspondence"}
_TASK = {"retrieve": "metadata", "profile": "metadata", "check_identity": "relations",
         "check_correspondence": "relations", "check_distribution": "fields",
         "select_evidence": "evidence", "report_gap": "draft", "submit_proposal": "rules"}


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _load(raw):
    return json.loads(raw, object_pairs_hook=learn_output._unique, parse_constant=learn_output._invalid_constant)


def _closed(parameters, defs):
    """Only include definitions reachable from this function's own parameters."""
    refs = {}

    def visit(node):
        if type(node) is list:
            for child in node:
                visit(child)
        elif type(node) is dict:
            if "$ref" in node:
                key = node["$ref"].removeprefix("#/$defs/")
                if key not in refs:
                    refs[key] = defs[key]
                    visit(refs[key])
            for child in node.values():
                visit(child)

    visit(parameters)
    return {**parameters, "$defs": refs} if refs else parameters


def _function(name, description, parameters):
    return dict(type="function", function=dict(name=name, strict=True, description=description, parameters=parameters))


def _functions(stage, tools, allow_question):
    contract = learn_output.schema(stage, tools)
    if stage == "inquiry":
        yield _function("select_evidence", "只选择本轮已给出的查证动作。", contract)
        return
    root = contract["properties"]["action"]
    descriptions = {tool.name: tool.description for tool in tools}
    for action in root.get("anyOf", [root]):
        properties = action["properties"]
        if "question" in properties:
            if allow_question:
                yield _function("report_gap", "完整解释仍缺必要依据时，提供一项明确问题。",
                                _closed(action, contract["$defs"]))
            continue
        name, = properties
        params = _closed(properties[name], contract["$defs"])
        if name == "proposal":
            yield _function("submit_proposal", "提出可核对的完整候选，保留每种解释及其原文引用。", params)
        else:
            yield _function(name, learn_tasks.prompt(_TASK[name]) + descriptions[name], params)


def _revision(task):
    contract = learn_output.schema("independent", ())
    properties = contract["properties"]["action"]["properties"]["proposal"]["properties"]
    fields = {key: properties[key] for key in learn_tasks.FIELDS[task]}
    return _function("revise_" + task, learn_tasks.PROMPTS[task] + "只重交本项。不修改其他已核对字段。",
                     _closed(learn_output._object(**fields), contract["$defs"]))


def _call(tool_calls):
    if type(tool_calls) is not list or len(tool_calls) != 1:
        raise ValueError
    call = tool_calls[0]
    if (type(call) is not dict or call.keys() != {"id", "type", "function"} or call["type"] != "function"
            or type(call["id"]) is not str or not 0 < len(call["id"]) <= 256
            or not all(32 < ord(c) < 127 for c in call["id"])):
        raise ValueError
    fun = call["function"]
    if (type(fun) is not dict or fun.keys() != {"name", "arguments"}
            or type(fun["name"]) is not str or type(fun["arguments"]) is not str):
        raise ValueError
    return call["id"], fun["name"], fun["arguments"]


def _history(messages, sdk):
    """Compare message roles, function IDs, parsed parameters and tool results after SDK serialization."""
    if type(messages) is not list or len(messages) < 2 or len(messages) % 2:
        raise ValueError
    result = []
    for i, m in enumerate(messages):
        if sdk:
            kind, content = m.type, m.content
        else:
            if type(m) is not dict:
                raise ValueError
            kind, content = m["role"], m["content"]
        if i < 2:
            role = ("system", "human" if sdk else "user")[i]
            if kind != role or type(content) is not str or not sdk and m.keys() != {"role", "content"}:
                raise ValueError
            result.append([i, content])
        elif i % 2 == 0:
            if kind != ("ai" if sdk else "assistant") or content not in ("", None):
                raise ValueError
            if sdk:
                call, = m.tool_calls
                uid, name, args = call["id"], call["name"], call["args"]
            else:
                if m.keys() != {"role", "content", "tool_calls"}:
                    raise ValueError
                uid, name, raw = _call(m["tool_calls"])
                args = _load(raw)
            result.append(["assistant", uid, name, args])
        else:
            if (kind != "tool" or type(content) is not str
                    or not sdk and m.keys() != {"role", "content", "tool_call_id"}):
                raise ValueError
            uid = m.tool_call_id if sdk else m["tool_call_id"]
            if uid != result[-1][1]:
                raise ValueError
            result.append(["tool", uid, content])
    return result


class Menu:
    def __init__(self, turn, stage, tools):
        require(stage in ("proposal", "amend", "inquiry", "independent")
                and (not tools or stage == "proposal") and all(t.name in _META for t in tools)
                and len(tools) == len({t.name for t in tools}), "consent", CONSENT)
        self.turn, self.stage, self.tools = turn, stage, tuple(tools)
        self.seen = set()
        self.task = self.original = None

    def focus(self, task, proposal):
        require(self.stage in ("proposal", "amend") and task in learn_tasks.FIELDS, "consent", CONSENT)
        self.task, self.original = task, deepcopy(proposal)

    def options(self):
        if self.task:
            return dict(tools=[_revision(self.task)], tool_choice="required", parallel_tool_calls=False)
        turn = self.turn
        left = turn.resources["remaining"]
        follow_up = min(turn.steps_left, left["steps"], left["seconds"]) > 0 and left["output_tokens"] >= 3200
        probes = sum(r["kind"] == "probe" and r["status"] != "reused" for r in turn.usage["reads"])
        may_read = turn.share_values and left["reads"] and probes < 3
        tools = [tool for tool in self.tools if follow_up and (tool.name == "retrieve" or may_read)
                 and (tool.name != "check_correspondence" or len(turn.state["tables"]) > 1)]
        functions = list(_functions(self.stage, tools, not follow_up))
        return dict(tools=functions, tool_choice="required", parallel_tool_calls=False)

    def prepare(self, item, messages):
        options = self.options()
        history = _history(messages, True)
        require(len(_compact(options)) + len(_compact(history)) <= 42000,
                "agent_incomplete", "材料和函数菜单超过上下文预算，请缩小本次材料范围。")
        self.functions = {f["function"]["name"]: f["function"]["parameters"] for f in options["tools"]}
        item.update(schema=digest(options), native_messages=digest(history), menu=list(self.functions))
        return options

    def check(self, payload, item):
        try:
            allowed = {"model", "messages", "temperature", "max_tokens", "max_completion_tokens",
                       "stream", "n", "reasoning_effort", "enable_thinking", "chat_template_kwargs",
                       "tools", "tool_choice", "parallel_tool_calls"}
            valid = (payload.keys() <= allowed and payload.get("temperature", 0) == 0
                     and payload.get("reasoning_effort", "low") == "low"
                     and payload.get("enable_thinking", False) is False
                     and payload.get("chat_template_kwargs") in (None, {"enable_thinking": False})
                     and digest({k: payload[k] for k in ("tools", "tool_choice", "parallel_tool_calls")})
                     == item["schema"] == digest(self.options())
                     and digest(_history(payload["messages"], False)) == item["native_messages"])
        except (KeyError, TypeError, ValueError, RecursionError):
            valid = False
        require(valid, "consent", CONSENT)

    def decode(self, data, message, item):
        """Verify the raw choice and the SDK's selected call before giving any arguments to the Harness."""
        try:
            choice, = data["choices"]
            raw = choice["message"]
            if raw.get("refusal"):
                raise Refusal("model_output_refused", "接入拒绝提供本步函数调用。")
            if (choice["finish_reason"] != "tool_calls" or raw["role"] != "assistant"
                    or raw.get("content") not in (None, "") or raw.get("function_call") is not None
                    or message.content not in ("", []) or message.invalid_tool_calls):
                raise ValueError
            uid, name, arguments = _call(raw["tool_calls"])
            params = self.functions[name]
            args = learn_output.decode(arguments, None, self.stage)
            sdk, = message.tool_calls
            if (uid != sdk["id"] or name != sdk["name"] or digest(args) != digest(sdk["args"])):
                raise ValueError
            from jsonschema import Draft202012Validator
            if not Draft202012Validator(params).is_valid(args):
                raise ValueError
            if self.task or name == "submit_proposal":
                obj = dict(args)
                for key in ("axes", "types", "basis"):
                    if key in obj:
                        obj[key] = learn_output._mapping(obj[key])
                if self.task:
                    obj = {**self.original, **obj}
            elif name in ("report_gap", "select_evidence"):
                obj = args
            else:
                adapted = dict(args)
                if name == "check_distribution":
                    adapted["types"] = learn_output._mapping(args["types"])
                if name == "profile":
                    adapted["columns"] = sorted(args["columns"])
                obj = dict(tool=name, args=adapted)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise Refusal("model_protocol_invalid", INVALID) from None
        state = self.turn.state
        # A materialized observation can change a candidate's basis. It cannot make
        # the same physical lookup fresh within the immutable authorized catalog.
        observations = ([] if name in _META else
                        [read["digest"] for read in self.turn.usage["reads"] if read.get("adopted")])
        key = digest([self.stage, self.turn.vector, self.turn.input_hash, self.turn.answers_hash,
                      state.get("proposal"), state.get("trial"), observations, name, obj])
        repeated = key in self.seen
        self.seen.add(key)
        item.update(format_status="tool_checked", function=name, native_call=digest([uid, name, args]),
                    task=self.task or ("independent" if self.stage == "independent" else _TASK[name]),
                    call_key=key, repeated=repeated)
        return message.model_copy(update={"content": _compact(obj), "additional_kwargs": {"repeated": repeated},
                                          "tool_calls": [] if self.stage == "independent" else message.tool_calls})
