from __future__ import annotations

from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field

from app.sandbox.artifacts import collect_new_artifacts, snapshot_workspace
from app.sandbox.base import ExecResult, SandboxLimits
from app.sandbox.manager import sandbox_manager
from app.tools.registry import ToolContext, register


async def _run_with_artifact_bridge(
    ctx: ToolContext,
    code: str,
    *,
    language: Literal["python", "bash", "node"],
    limits: SandboxLimits,
) -> tuple[ExecResult, list[dict[str, Any]]]:
    ephemeral = not bool(ctx.sandbox_session)
    session_id = ctx.sandbox_session or f"ephemeral_{uuid.uuid4().hex[:12]}"
    try:
        workspace = await sandbox_manager.workspace_for(session_id)
        before = snapshot_workspace(workspace)
        result = await sandbox_manager.run(
            code,
            language=language,
            limits=limits,
            session_id=session_id,
        )
        after_ws = await sandbox_manager.workspace_for(session_id)
        saved_files = await collect_new_artifacts(
            after_ws,
            before,
            run_id=ctx.run_id or None,
            uploaded_by=ctx.started_by,
        )
        return result, saved_files
    finally:
        if ephemeral:
            await sandbox_manager.cleanup(session_id)


class PythonExecArgs(BaseModel):
    code: str = Field(description="要执行的 Python 代码。用 print() 输出结果。")
    timeout: int = Field(default=30, ge=1, le=300, description="超时秒数")


@register(
    name="python_exec",
    category="沙箱",
    description=(
        "在隔离沙箱里执行 Python 代码并返回 stdout/stderr。"
        "默认断网、只读根文件系统，/workspace 可写且在同一次运行内持久。"
    ),
    args_schema=PythonExecArgs,
    dangerous=True,
)
async def python_exec(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    args = PythonExecArgs(**kwargs)
    result, saved_files = await _run_with_artifact_bridge(
        ctx,
        args.code,
        language="python",
        limits=SandboxLimits(timeout=args.timeout),
    )
    out = result.model_dump(exclude={"files_written"} if not result.files_written else set())
    if saved_files:
        out["saved_files"] = saved_files
    return out


class ShellExecArgs(BaseModel):
    command: str = Field(description="要执行的 shell 命令")
    timeout: int = Field(default=30, ge=1, le=300)


@register(
    name="shell_exec",
    category="沙箱",
    description="在隔离沙箱里执行 shell 命令。同样断网、非 root。",
    args_schema=ShellExecArgs,
    dangerous=True,
)
async def shell_exec(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    args = ShellExecArgs(**kwargs)
    result, saved_files = await _run_with_artifact_bridge(
        ctx,
        args.command,
        language="bash",
        limits=SandboxLimits(timeout=args.timeout),
    )
    out = result.model_dump()
    if saved_files:
        out["saved_files"] = saved_files
    return out


class RunCodeArgs(BaseModel):
    code: str
    language: Literal["python", "bash", "node"] = "python"
    timeout: int = Field(default=30, ge=1, le=300)
    network: bool = Field(default=False, description="是否允许联网")


@register(
    name="run_code",
    category="沙箱",
    description="在沙箱里执行任意支持语言的代码，可单独打开网络。",
    args_schema=RunCodeArgs,
    dangerous=True,
)
async def run_code(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    args = RunCodeArgs(**kwargs)
    result, saved_files = await _run_with_artifact_bridge(
        ctx,
        args.code,
        language=args.language,
        limits=SandboxLimits(timeout=args.timeout, network=args.network),
    )
    out = result.model_dump()
    if saved_files:
        out["saved_files"] = saved_files
    return out
