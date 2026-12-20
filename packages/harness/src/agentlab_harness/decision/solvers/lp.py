"""线性规划 / 混合整数规划（LP/MILP）基础求解封装（纯内核，零 `app.*` 依赖）。"""
from __future__ import annotations

from typing import Any, Sequence


def solve_linear_program(
    c: Sequence[float],
    *,
    A_ub: Sequence[Sequence[float]] | None = None,
    b_ub: Sequence[float] | None = None,
    A_eq: Sequence[Sequence[float]] | None = None,
    b_eq: Sequence[float] | None = None,
    bounds: Sequence[tuple[float | None, float | None]] | None = None,
    integrality: Sequence[int] | None = None,
) -> dict[str, Any]:
    """优先使用 SciPy HiGHS，无 SciPy 时自动降级至纯 Python 确定性有界 LP 求解。"""
    n = len(c)
    eff_bounds = list(bounds) if bounds is not None else [(0.0, None)] * n
    try:
        from scipy.optimize import linprog  # type: ignore[import-untyped]

        kwargs: dict[str, Any] = {
            "A_ub": list(A_ub) if A_ub else None,
            "b_ub": list(b_ub) if b_ub else None,
            "A_eq": list(A_eq) if A_eq else None,
            "b_eq": list(b_eq) if b_eq else None,
            "bounds": eff_bounds,
            "method": "highs",
        }
        if integrality is not None:
            kwargs["integrality"] = list(integrality)
        res = linprog(list(c), **kwargs)
        return {
            "success": bool(res.success),
            "engine": "scipy_highs_lp",
            "x": [float(v) for v in res.x] if res.x is not None else None,
            "fun": float(res.fun) if res.fun is not None else None,
            "message": str(res.message),
        }
    except Exception:  # noqa: BLE001
        pass

    if n == 2 and A_eq and b_eq and len(A_eq) == 1 and abs(A_eq[0][0]) > 1e-9 and abs(A_eq[0][1]) > 1e-9:
        a0, a1 = float(A_eq[0][0]), float(A_eq[0][1])
        rhs = float(b_eq[0])
        lo0 = float(eff_bounds[0][0] or 0.0)
        hi0 = float(eff_bounds[0][1] if eff_bounds[0][1] is not None else rhs / a0)
        lo1 = float(eff_bounds[1][0] or 0.0)
        hi1 = float(eff_bounds[1][1] if eff_bounds[1][1] is not None else rhs / a1)
        x0_min = max(lo0, (rhs - a1 * hi1) / a0)
        x0_max = min(hi0, (rhs - a1 * lo1) / a0)
        if x0_min > x0_max + 1e-9:
            return {"success": False, "engine": "python_lp_fallback", "x": None, "fun": None, "message": "无可行解"}
        candidates = [x0_min, x0_max, (x0_min + x0_max) / 2.0]
        if A_ub and b_ub:
            for row, bval in zip(A_ub, b_ub):
                coef = float(row[0]) - float(row[1]) * (a0 / a1)
                const = float(row[1]) * (rhs / a1)
                if abs(coef) > 1e-9:
                    crit = (float(bval) - const) / coef
                    if x0_min - 1e-9 <= crit <= x0_max + 1e-9:
                        candidates.append(max(x0_min, min(x0_max, crit)))
        best_x: list[float] | None = None
        best_fun = float("inf")
        for x0 in candidates:
            x1 = (rhs - a0 * x0) / a1
            if integrality and any(integrality):
                x0 = round(x0)
                x1 = round((rhs - a0 * x0) / a1)
            if x0 < lo0 - 1e-7 or x0 > hi0 + 1e-7 or x1 < lo1 - 1e-7 or x1 > hi1 + 1e-7:
                continue
            ok = True
            if A_ub and b_ub:
                for row, bval in zip(A_ub, b_ub):
                    if float(row[0]) * x0 + float(row[1]) * x1 > float(bval) + 1e-6:
                        ok = False
                        break
            if not ok:
                continue
            val = float(c[0]) * x0 + float(c[1]) * x1
            if val < best_fun:
                best_fun = val
                best_x = [round(x0, 6), round(x1, 6)]
        if best_x is not None:
            return {"success": True, "engine": "python_lp_fallback", "x": best_x, "fun": round(best_fun, 6), "message": "最优解"}
    return {"success": False, "engine": "python_lp_fallback", "x": None, "fun": None, "message": "请安装 scipy 以求解高维 LP/MILP"}
