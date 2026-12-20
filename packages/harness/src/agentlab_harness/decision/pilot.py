"""确定性小范围试点实验设计器与证据升级（Wave F3，纯内核零 `app.*` 依赖）。

当工作表中的决定性假设仍停留在「统计相关」或「主观假设」级别时，不靠大模型猜样本量，
而是用标准两样本双侧假设检验公式确定性计算：
1. 每组样本量（`sample_size_per_arm`）与总样本量（`total_sample_size`）；
2. 按日均流量/样本量折算的预计试点周期（`estimated_days`）；
3. 明确的成功准则与早停保护规则；
4. 试点结束后支持一键回填观测结果，并将该参数的证据等级升级为 `controlled_enrichment`（受控实验或规则校验）。
"""
from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, Field

from agentlab_harness.decision.model import Worksheet
from agentlab_harness.decision.schema import utc_iso


def _norm_ppf(p: float) -> float:
    """标准正态分布分位点（Acklam 近似，最大绝对误差 < 1.15e-9，零外部依赖）。"""
    if p <= 0.0 or p >= 1.0:
        raise ValueError("分位点 p 必须在 (0, 1) 区间内")
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


class PilotDesignRequest(BaseModel):
    """小范围试点实验设计输入。"""

    param_key: str
    param_label: str = ""
    metric_kind: Literal["proportion", "mean"] = "proportion"
    baseline_value: float
    mde: float = Field(gt=0.0)
    std_dev: float | None = Field(default=None, gt=0.0)
    daily_traffic: int = Field(default=500, ge=1)
    alpha: float = Field(default=0.05, gt=0.0001, lt=0.5)
    power: float = Field(default=0.80, gt=0.5, lt=0.999)
    treatment_share: float = Field(default=0.5, gt=0.05, lt=0.95)


class PilotDesignResult(BaseModel):
    """确定性试点实验方案（样本量、周期、分组与成功/早停准则）。"""

    param_key: str
    param_label: str
    metric_kind: Literal["proportion", "mean"]
    baseline_value: float
    target_value: float
    mde: float
    alpha: float
    power: float
    z_alpha: float
    z_power: float
    sample_size_per_arm: int
    treatment_sample_size: int
    control_sample_size: int
    total_sample_size: int
    daily_traffic: int
    estimated_days: int
    recommended_split: str
    success_criterion: str
    stop_rules: list[str] = Field(default_factory=list)
    formula_note: str


class PilotCompleteRequest(BaseModel):
    """试点完成回填请求（通过后升级对应参数证据等级为 `controlled_enrichment`）。"""

    param_key: str
    observed_value: float
    sample_size: int = Field(ge=2)
    p_value: float | None = Field(default=None, ge=0.0, le=1.0)
    passed: bool = True
    notes: str = ""


def design_pilot_experiment(req: PilotDesignRequest) -> PilotDesignResult:
    """用标准两样本双侧假设检验公式确定性计算试点样本量与周期。"""
    z_alpha = _norm_ppf(1.0 - req.alpha / 2.0)
    z_power = _norm_ppf(req.power)
    share = float(req.treatment_share)
    # 针对不等分流 r = (1 - share) / share，按标准方差比调整所需实验组与对照组样本量
    r = (1.0 - share) / share  # control / treatment ratio

    if req.metric_kind == "proportion":
        p0 = float(req.baseline_value)
        if not (0.0 < p0 < 1.0):
            raise ValueError("比例类指标（如转化率/良率）的基准值必须在 (0, 1) 之间（例如 0.12 表示 12%）")
        p1 = p0 + float(req.mde)
        if p1 >= 1.0:
            p1 = p0 - float(req.mde)
        if not (0.0 < p1 < 1.0):
            raise ValueError("基准值加减最小可检测效应（MDE）超出了 (0, 1) 合法比例范围")
        p_bar = (p0 + r * p1) / (1.0 + r)
        num = (
            z_alpha * math.sqrt(p_bar * (1.0 - p_bar) * (1.0 + 1.0 / r))
            + z_power * math.sqrt(p0 * (1.0 - p0) / r + p1 * (1.0 - p1))
        ) ** 2
        n_treat = max(10, int(math.ceil(num / ((p1 - p0) ** 2))))
        n_ctrl = max(10, int(math.ceil(n_treat * r)))
        target_val = round(p1, 6)
        formula_note = (
            f"两样本双侧比例 Z 检验（α={req.alpha}, 检验效能={int(req.power * 100)}%, "
            f"p0={p0:.4f}, p1={p1:.4f}, Δ={req.mde:.4f}）"
        )
        success_criterion = (
            f"试点结束时实验组相对对照组的绝对提升不低于 {req.mde * 100:.2f} 个百分点"
            f"（目标值达到 {p1 * 100:.2f}%）且双侧检验 p < {req.alpha}。"
        )
    else:
        sigma = float(req.std_dev) if req.std_dev is not None else max(abs(float(req.baseline_value)) * 0.5, 1.0)
        n_treat = max(10, int(math.ceil(((z_alpha + z_power) ** 2) * (sigma**2) * (1.0 + 1.0 / r) / (req.mde**2))))
        n_ctrl = max(10, int(math.ceil(n_treat * r)))
        target_val = round(float(req.baseline_value) + float(req.mde), 6)
        formula_note = (
            f"两样本双侧均值 Z 检验（α={req.alpha}, 检验效能={int(req.power * 100)}%, "
            f"σ={sigma:.4g}, Δ={req.mde:.4g}）"
        )
        success_criterion = (
            f"试点结束时实验组均值较对照组改善达到 {req.mde:g}（目标均值 {target_val:g}）且双侧检验 p < {req.alpha}。"
        )

    total_n = n_treat + n_ctrl
    est_days = max(1, int(math.ceil(total_n / float(req.daily_traffic))))
    t_pct = round(share * 100)
    c_pct = 100 - t_pct

    stop_rules = [
        f"至少持续 {max(7, min(est_days, 14))} 天或达到总样本量 {total_n:,} 后再做最终结论，避免周期性波动导致的提前偷看误判。",
        "若试点期间核心护栏指标（客诉率、不良率或毛利底线）恶化超过容忍阈值，立即触发早停并切回对照组方案。",
        "试点结束后将实测值回填本工作表，对应参数的证据等级将自动升级为「受控实验或规则校验」。",
    ]
    return PilotDesignResult(
        param_key=req.param_key,
        param_label=req.param_label or req.param_key,
        metric_kind=req.metric_kind,
        baseline_value=round(float(req.baseline_value), 6),
        target_value=target_val,
        mde=round(float(req.mde), 6),
        alpha=req.alpha,
        power=req.power,
        z_alpha=round(z_alpha, 4),
        z_power=round(z_power, 4),
        sample_size_per_arm=max(n_treat, n_ctrl),
        treatment_sample_size=n_treat,
        control_sample_size=n_ctrl,
        total_sample_size=total_n,
        daily_traffic=req.daily_traffic,
        estimated_days=est_days,
        recommended_split=f"{t_pct}% 实验组 / {c_pct}% 对照组",
        success_criterion=success_criterion,
        stop_rules=stop_rules,
        formula_note=formula_note,
    )


def apply_pilot_completion(ws: Worksheet, req: PilotCompleteRequest) -> tuple[Worksheet, dict[str, Any]]:
    """将试点观测结果写回工作表并将目标参数升级为 `controlled_enrichment`（受控实验证据）。"""
    target_idx = next((i for i, p in enumerate(ws.parameters) if p.key == req.param_key), None)
    if target_idx is None:
        raise LookupError(f"工作表 `{ws.worksheet_id}` 中未找到参数 `{req.param_key}`")

    orig = ws.parameters[target_idx]
    obs = float(req.observed_value)
    lo, hi = float(orig.range[0]), float(orig.range[1])
    new_lo = min(lo, obs)
    new_hi = max(hi, obs)
    if abs(new_hi - new_lo) < 1e-9:
        span = max(abs(obs) * 0.2, 0.05)
        new_lo, new_hi = obs - span, obs + span

    new_grade = "controlled_enrichment" if req.passed else "explicit_assumption"
    ev_src = f"pilot://{ws.worksheet_id}/{req.param_key}"
    p_txt = f", p={req.p_value:.4f}" if req.p_value is not None else ""
    src_label = f"受控试点实测（N={req.sample_size}{p_txt}）" if req.passed else f"试点未通过（N={req.sample_size}{p_txt}）"
    note_txt = (
        f"试点完成（{utc_iso()[:10]}）：实测值 {obs:g}，样本量 {req.sample_size}{p_txt}"
        + (f"；备注：{req.notes.strip()}" if req.notes.strip() else "")
    )

    updated_param = orig.model_copy(
        update={
            "value": obs,
            "provenance": "measured" if req.passed else orig.provenance,
            "source": src_label,
            "range": (round(new_lo, 6), round(new_hi, 6)),
            "evidence_grade": new_grade,
            "evidence_source": ev_src,
            "note": note_txt,
        }
    )
    new_params = list(ws.parameters)
    new_params[target_idx] = updated_param
    new_notes = list(ws.notes)
    new_notes.append(f"参数「{orig.label}」已通过试点实验回填（N={req.sample_size}，证据等级升级为 {new_grade}）。")
    updated_ws = ws.model_copy(
        update={
            "parameters": new_params,
            "notes": new_notes,
            "updated_at": utc_iso(),
        }
    )
    return updated_ws, updated_param.model_dump(mode="json")


__all__ = [
    "PilotCompleteRequest",
    "PilotDesignRequest",
    "PilotDesignResult",
    "apply_pilot_completion",
    "design_pilot_experiment",
]
