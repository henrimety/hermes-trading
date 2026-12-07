"""Score trades against the goal: score(trades, goal) -> float in [-1, +1].

Composite of realized return vs target, drawdown vs max, Sharpe vs min.
Returns below goal['failure_below'] are floored steeply negative.
"""

from __future__ import annotations

import math


def realized_return(trades):
    """Cumulative per-trade return on equity, as a fraction (0.02 = +2%)."""
    return sum(t.get("pnl_pct", 0.0) for t in trades)


def max_drawdown(trades):
    """Peak-to-trough drawdown of the compounded-equity curve, as a fraction."""
    equity, peak, mdd = 1.0, 1.0, 0.0
    for t in trades:
        equity *= 1.0 + t.get("pnl_pct", 0.0)
        peak = max(peak, equity)
        mdd = max(mdd, (peak - equity) / peak)
    return mdd


def sharpe(trades):
    """Per-trade Sharpe scaled to the sample size. Approximation: with few
    trades this is noisy; that is fine - it is a quality bar, not a bet."""
    rets = [t.get("pnl_pct", 0.0) for t in trades]
    n = len(rets)
    if n < 2:
        return 0.0
    mean = sum(rets) / n
    var = sum((r - mean) ** 2 for r in rets) / (n - 1)
    sd = math.sqrt(var)
    if sd == 0:
        return 0.0
    return (mean / sd) * math.sqrt(n)


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def score(trades, goal):
    if not trades:
        return 0.0
    ret = realized_return(trades)
    mdd = max_drawdown(trades)
    sh = sharpe(trades)

    target = float(goal.get("target_return_30d", 0.05)) or 0.05
    max_dd = float(goal.get("max_drawdown", 0.08)) or 0.08
    min_sh = float(goal.get("min_sharpe", 1.2)) or 1.2
    failure_below = float(goal.get("failure_below", -0.04))

    r_score = _clamp(ret / target, -1.0, 1.0)
    dd_score = _clamp(1.0 - mdd / max_dd, -1.0, 1.0)
    sh_score = _clamp(sh / min_sh, -1.0, 1.0)

    composite = 0.5 * r_score + 0.25 * dd_score + 0.25 * sh_score

    if ret <= failure_below:
        composite = min(composite, -0.85)  # steeply negative below the floor

    return _clamp(composite, -1.0, 1.0)
