"""内置交互澄清工具：elicit_clarification。

当问数 Agent 发现关键时间范围、同名业务实体或近似指标口径存在歧义时，输出结构化澄清规格，
供前端渲染可点击选择胶囊，同时供 MCP Streamable HTTP 服务端生成标准 elicitation 表单 Schema。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.tools.registry import ToolContext, ToolGuide, register

ELICIT_TOOL_NAME = "elicit_clarification"

ELICIT_GUIDE = ToolGuide(
    id="interaction.elicit@1",
    text=(
        "【歧义澄清纪律】\n"
        "当用户提问缺少关键时间范围、存在同名业务实体或命中多个近似语义指标口径时，"
        "优先调用 `elicit_clarification` 输出结构化澄清项（`select` 或 `date_range`），"
        "不要擅自猜测口径或静默任选其一。"
    ),
)


class ElicitFieldSpec(BaseModel):
    """单个待澄清字段定义。"""

    name: str = Field(min_length=1, max_length=80, description="字段机器标识，如 date_range、metric_key、entity_id")
    type: Literal["select", "date_range", "multi_select", "text"] = Field(
        default="select",
        description="控件类型：select（单选胶囊） | date_range（日期区间） | multi_select（多选） | text（补充文本）",
    )
    label: str = Field(default="", max_length=120, description="展示给用户的中文字段标题")
    options: list[Any] = Field(
        default_factory=list,
        description="候选项列表（可为字符串或含 value / label / description 的对象；date_range 可提供快捷区间）",
    )
    required: bool = Field(default=True, description="是否为必填澄清项")
    default: Any = Field(default=None, description="可选默认值")


class ElicitClarificationArgs(BaseModel):
    """结构化澄清请求参数。"""

    question: str = Field(min_length=1, max_length=500, description="向用户展示的澄清问题说明")
    fields: list[ElicitFieldSpec] = Field(min_length=1, max_length=8, description="需要用户确认的结构化字段列表")
    ambiguity: Literal["time_range", "entity", "metric_caliber", "dimension", "general"] = Field(
        default="general",
        description="歧义类别：时间范围、同名实体、近似口径、维度选择或通用澄清",
    )


def _normalize_options(raw_options: list[Any]) -> list[Any]:
    out: list[Any] = []
    for item in raw_options or []:
        if isinstance(item, str):
            val = item.strip()
            if val:
                out.append(val)
        elif isinstance(item, dict):
            val = str(item.get("value") if item.get("value") is not None else item.get("label") or "").strip()
            label = str(item.get("label") if item.get("label") is not None else val).strip()
            if not val:
                continue
            cleaned: dict[str, Any] = {"value": val, "label": label or val}
            if item.get("description"):
                cleaned["description"] = str(item["description"]).strip()
            out.append(cleaned)
    return out


def build_elicitation_json_schema(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """将澄清字段列表转换为符合 MCP 2025/2026 elicitation/create 规范的平面 JSON Schema。"""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for item in fields:
        fname = str(item.get("name") or "").strip()
        if not fname:
            continue
        ftype = str(item.get("type") or "select")
        title = str(item.get("label") or fname)
        opts = item.get("options") or []
        if ftype == "date_range":
            properties[f"{fname}_from"] = {
                "type": "string",
                "format": "date",
                "title": f"{title}（起始日期）",
                "description": "格式 YYYY-MM-DD",
            }
            properties[f"{fname}_to"] = {
                "type": "string",
                "format": "date",
                "title": f"{title}（结束日期）",
                "description": "格式 YYYY-MM-DD",
            }
            if opts:
                enum_vals = [o["value"] if isinstance(o, dict) else str(o) for o in opts]
                properties[fname] = {
                    "type": "string",
                    "title": title,
                    "enum": enum_vals,
                }
            if item.get("required", True):
                required.extend([f"{fname}_from", f"{fname}_to"])
        elif ftype == "multi_select":
            enum_vals = [o["value"] if isinstance(o, dict) else str(o) for o in opts]
            prop: dict[str, Any] = {
                "type": "array",
                "title": title,
                "items": {"type": "string", **({"enum": enum_vals} if enum_vals else {})},
            }
            properties[fname] = prop
            if item.get("required", True):
                required.append(fname)
        else:
            prop = {"type": "string", "title": title}
            if opts:
                enum_vals = [o["value"] if isinstance(o, dict) else str(o) for o in opts]
                enum_names = [o.get("label", o["value"]) if isinstance(o, dict) else str(o) for o in opts]
                prop["enum"] = enum_vals
                if enum_names != enum_vals:
                    prop["enumNames"] = enum_names
            if item.get("default") is not None:
                prop["default"] = item["default"]
            properties[fname] = prop
            if item.get("required", True):
                required.append(fname)
    return {
        "type": "object",
        "properties": properties,
        **({"required": required} if required else {}),
    }


def build_elicitation_payload(
    question: str,
    fields: list[ElicitFieldSpec | dict[str, Any]],
    *,
    ambiguity: str = "general",
) -> dict[str, Any]:
    """构造统一的结构化澄清载荷，前后端与 MCP 协议共用。"""
    normalized_fields: list[dict[str, Any]] = []
    for raw in fields:
        spec = raw if isinstance(raw, ElicitFieldSpec) else ElicitFieldSpec.model_validate(raw)
        entry: dict[str, Any] = {
            "name": spec.name.strip(),
            "type": spec.type,
            "options": _normalize_options(spec.options),
        }
        if spec.label:
            entry["label"] = spec.label.strip()
        entry["required"] = bool(spec.required)
        if spec.default is not None:
            entry["default"] = spec.default
        normalized_fields.append(entry)

    return {
        "kind": "elicitation",
        "question": question.strip(),
        "ambiguity": ambiguity,
        "fields": normalized_fields,
        "requestedSchema": build_elicitation_json_schema(normalized_fields),
    }


@register(
    name=ELICIT_TOOL_NAME,
    category="交互",
    description=(
        "当发现关键时间范围缺失、同名业务实体存在歧义或命中多个近似口径指标时，"
        "向用户发起结构化澄清（渲染可点击选择胶囊或日期区间选择器）。"
    ),
    args_schema=ElicitClarificationArgs,
    dangerous=False,
    needs_context=True,
    guide=ELICIT_GUIDE,
)
async def elicit_clarification(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    args = ElicitClarificationArgs(**kwargs)
    payload = build_elicitation_payload(args.question, args.fields, ambiguity=args.ambiguity)
    if ctx.emit is not None:
        try:
            ctx.emit("elicitation.requested", payload)
        except Exception:  # noqa: BLE001
            pass
    return payload
