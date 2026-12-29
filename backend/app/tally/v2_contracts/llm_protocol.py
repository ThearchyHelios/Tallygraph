"""Contract 4: Thin Decoupled LLM Adapter & Repairable Native Tool Protocol (R1-hardened).

Fixes every R1 P0 finding:
- Explicit tagged `ProtocolMode` (native strict/tolerant, json_schema, json_object, prompt_validated).
- Rejects empty `tools` when `tool_choice == "required"` in native tool modes.
- Rejects inconsistent `ok=True` with non-`ok` diagnostic category, requires `tool_call_id` for tool calls.
- Binds destination/model/keyless policy, supports verbatim multi-turn `reasoning_payload` replay,
  nullable token usage per attempt, reserved budget for independent re-extraction, and strict
  no-retry on uncertain dispatch.
"""
from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, StrictBool, model_validator

from ..contracts import Contract, Json

ProtocolMode = Literal[
    "native_tools_strict",
    "native_tools_tolerant",
    "json_schema",
    "json_object",
    "prompt_validated",
]

RepairScope = Literal[
    "full_proposal",
    "rules_with_grounding",
    "fields_and_types",
    "relation_keys",
    "draft_only",
]

DecodeCategory = Literal[
    "ok",
    "envelope_extra_keys",
    "non_empty_content",
    "finish_reason_mismatch",
    "missing_optional_fields",
    "schema_validation",
    "json_syntax",
    "tool_not_found",
    "multiple_tool_calls",
    "transport_error",
    "uncertain_dispatch",
    "budget_exhausted",
]


class ProtocolPolicy(Contract):
    """Explicit provider-compatible tolerance, budget & repair rules (R-A5)."""

    allow_extra_tool_call_keys: tuple[str, ...] = ("index",)
    strip_whitespace_content: StrictBool = True
    allow_reasoning_content: StrictBool = True
    replay_reasoning_verbatim: StrictBool = True
    require_optional_nullable_keys: StrictBool = False
    allowed_extra_body_keys: tuple[str, ...] = (
        "enable_thinking",
        "chat_template_kwargs",
        "thinking",
        "reasoning_effort",
    )
    max_repair_attempts: int = Field(default=2, ge=0, le=5)
    reserve_reextract_steps: int = Field(default=1, ge=1, le=2)
    max_repair_feedback_chars: int = Field(default=1200, ge=128, le=4000)
    # Never auto-retry when dispatch state is unknown (prevents duplicate billing/side effects).
    uncertain_dispatch_retry: Literal["forbid"] = "forbid"


class ModelCallSpec(Contract):
    """Explicit request handed from Host to `LearningModelClient` (no ContextVars)."""

    stage: Literal["propose", "revise_rules", "revise_fields", "select_evidence", "reextract", "intent", "probe"]
    repair_scope: RepairScope = "full_proposal"
    destination_model: str = Field(min_length=1, max_length=256)
    endpoint_url: str = Field(default="", max_length=512)
    keyless: StrictBool = False
    mode: ProtocolMode = "native_tools_tolerant"
    messages: list[Json] = Field(min_length=1, max_length=64)
    tools: list[Json] = Field(default_factory=list, max_length=16)
    output_schema: Json | None = None
    tool_choice: Literal["required", "auto", "none"] | Json = "required"
    thinking: Literal["off", "auto"] = "off"
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=3200, ge=128, le=16384)
    timeout_s: int = Field(default=90, ge=5, le=300)
    policy: ProtocolPolicy = Field(default_factory=ProtocolPolicy)

    @model_validator(mode="after")
    def validate_mode_and_menu(self) -> Self:
        if self.mode in ("native_tools_strict", "native_tools_tolerant"):
            if self.tool_choice == "required" and not self.tools:
                raise ValueError("原生工具必选模式下 tools 菜单不能为空。")
        elif self.mode == "json_schema" and not self.output_schema:
            raise ValueError("json_schema 模式必须提供 output_schema。")
        return self


class ModelDecodeDiagnostic(Contract):
    """Structured diagnostic preserved on every decode failure — never erased by `from None`."""

    category: DecodeCategory
    recoverable: StrictBool = False
    field_path: str | None = None
    detail: str = Field(default="", max_length=1000)
    finish_reason: str | None = None
    tool_name: str | None = None
    # Nullable per attempt because transport/timeout failures may not return token usage.
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def uncertain_never_recoverable(self) -> Self:
        if self.category in ("uncertain_dispatch", "budget_exhausted") and self.recoverable:
            raise ValueError("uncertain_dispatch 与 budget_exhausted 不得标为可自动重试修复。")
        return self


class ModelResponseEnvelope(Contract):
    """Normalized model output returned by `LearningModelClient`."""

    ok: StrictBool
    tool_call_id: str | None = Field(default=None, max_length=256)
    tool_name: str | None = None
    arguments: Json | None = None
    raw_text: str = ""
    reasoning_text: str = ""
    # Verbatim provider reasoning payload preserved for multi-turn DeepSeek/Kimi replay.
    reasoning_payload: Json | None = None
    model_id: str = ""
    diagnostic: ModelDecodeDiagnostic

    @model_validator(mode="after")
    def validate_outcome_consistency(self) -> Self:
        if self.ok:
            if self.diagnostic.category != "ok":
                raise ValueError("ok=True 时 diagnostic.category 必须为 'ok'。")
            if self.tool_name and not self.tool_call_id:
                raise ValueError("成功解码工具调用时必须保留 tool_call_id。")
        else:
            if self.diagnostic.category == "ok":
                raise ValueError("ok=False 时必须记录具体失败类别，不能为 'ok'。")
        return self


from typing import Protocol, runtime_checkable


@runtime_checkable
class LearningModelClient(Protocol):
    """Clean async dependency-injected model transport & decoder contract."""

    async def invoke(self, spec: ModelCallSpec) -> ModelResponseEnvelope:
        ...
