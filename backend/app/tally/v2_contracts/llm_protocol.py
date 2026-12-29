"""Contract 4: Thin Decoupled LLM Adapter & Repairable Native Tool Protocol.

Replaces:
- 5 cross-layer `ContextVar`s smuggled across Host -> Harness -> Provider.
- Private SDK attribute assertions (`_async_client`, `_transport`, `_mounts`).
- Overfitted envelope checks (`call.keys() == ...`, non-stripped `content`, missing `"thinking"`).
- Fatal zero-repair 422 aborts with erased diagnostic context.
"""
from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field

from ..contracts import Contract, Json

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
    "budget_exhausted",
]


class ProtocolPolicy(Contract):
    """Explicit provider-compatible tolerance & repair rules (R-A5)."""

    allow_extra_tool_call_keys: tuple[str, ...] = ("index",)
    strip_whitespace_content: bool = True
    allow_reasoning_content: bool = True
    require_optional_nullable_keys: bool = False
    allowed_extra_body_keys: tuple[str, ...] = (
        "enable_thinking",
        "chat_template_kwargs",
        "thinking",
        "reasoning_effort",
    )
    max_repair_attempts: int = Field(default=2, ge=0, le=5)


class ModelCallSpec(Contract):
    """Explicit request handed from Host to `LearningModelClient` (no ContextVars)."""

    stage: Literal["propose", "revise_rules", "revise_fields", "select_evidence", "reextract", "intent", "probe"]
    messages: list[Json] = Field(min_length=1, max_length=64)
    tools: list[Json] = Field(default_factory=list, max_length=16)
    tool_choice: Literal["required", "auto", "none"] | Json = "required"
    strict_mode: Literal["provider_native", "json_schema", "prompt_validated"] = "provider_native"
    thinking: Literal["off", "auto"] = "off"
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=3200, ge=128, le=16384)
    timeout_s: int = Field(default=90, ge=5, le=300)
    policy: ProtocolPolicy = Field(default_factory=ProtocolPolicy)


class ModelDecodeDiagnostic(Contract):
    """Structured diagnostic preserved on every decode failure — never erased by `from None`."""

    category: DecodeCategory
    recoverable: bool = False
    field_path: str | None = None
    detail: str = Field(default="", max_length=1000)
    finish_reason: str | None = None
    tool_name: str | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class ModelResponseEnvelope(Contract):
    """Normalized model output returned by `LearningModelClient`."""

    ok: bool
    tool_name: str | None = None
    arguments: Json | None = None
    raw_text: str = ""
    reasoning_text: str = ""
    model_id: str = ""
    diagnostic: ModelDecodeDiagnostic


@runtime_checkable
class LearningModelClient(Protocol):
    """Clean async dependency-injected model transport & decoder contract."""

    async def invoke(self, spec: ModelCallSpec) -> ModelResponseEnvelope:
        ...
