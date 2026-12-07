"""Reflection cycle - run manually, via cron, or forced on the worker.

--fallback  deterministic rule (used before/without the Hermes CLI):
              * drawdown above goal.max_drawdown -> tighten stop_loss_pct by 0.2
                (floor 0.5) - risk guard has priority
              * else realized return below target -> loosen the entry:
                  rsi engine:     entry.threshold + 2 (cap 50)
                  ema_rth engine:  ema_rth.take_profit_rr - 0.25 (floor 0.5,
                                   take profits earlier)
              * else: no change, no version bump
            Always changes exactly ONE variable. Bumps version, saves the
            prior strategy to state/history/v{NN}.yaml, appends the
            hypothesis to state/hypotheses.jsonl, resets the trade counter.

--hermes    production mode: formats the latest 25 trades + current strategy
            + stats as a prompt, calls `hermes` as a subprocess, parses the
            JSON hypothesis, validates ONE allowlisted variable, applies it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import score

STATE = Path(__file__).resolve().parents[1] / "state"
ALLOWLIST = [
    "entry.indicator", "entry.threshold", "entry.direction",
    "stop_loss_pct", "position_size_r",
    "ema_rth.ema_len", "ema_rth.htf_len", "ema_rth.use_htf", "ema_rth.use_vwap",
    "ema_rth.vwap_anchor", "ema_rth.no_lunch", "ema_rth.direction",
    "ema_rth.take_profit_rr",
]


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load(name):
    with open(STATE / name) as f:
        return yaml.safe_load(f) or {}


def _read_trades():
    p = STATE / "trades.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def _get_path(d, path):
    cur = d
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_path(d, path, value):
    parts = path.split(".")
    cur = d
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def _stats(trades, goal):
    return {
        "n_trades": len(trades),
        "realized_return": round(score.realized_return(trades), 6),
        "max_drawdown": round(score.max_drawdown(trades), 6),
        "sharpe": round(score.sharpe(trades), 4),
        "score": round(score.score(trades, goal), 4),
    }


def _commit(strategy, variable, old, new, expected, mode, stats):
    """Bump version, archive the prior strategy, write the new one, log."""
    old_version = str(strategy.get("version", "01"))
    (STATE / "history").mkdir(exist_ok=True)
    with open(STATE / "history" / f"v{old_version}.yaml", "w") as f:
        yaml.safe_dump(strategy, f, sort_keys=False)
    new_version = "%02d" % (int(old_version) + 1)
    _set_path(strategy, "version", new_version)
    _set_path(strategy, variable, new)
    with open(STATE / "strategy.yaml", "w") as f:
        yaml.safe_dump(strategy, f, sort_keys=False)
    hypothesis = {
        "ts": _now(), "mode": mode, "variable": variable,
        "old": old, "new": new, "expected": expected, "stats": stats,
    }
    with open(STATE / "hypotheses.jsonl", "a") as f:
        f.write(json.dumps(hypothesis) + "\n")
    counters_path = STATE / "counters.json"
    counters = {}
    if counters_path.exists():
        try:
            counters = json.loads(counters_path.read_text() or "{}")
        except json.JSONDecodeError:
            counters = {}
    counters["trades_since_reflection"] = 0
    counters_path.write_text(json.dumps(counters, indent=2))
    print(f"[reflect] strategy v{old_version} -> v{new_version}: "
          f"{variable} {old!r} -> {new!r} (expected: {expected})", flush=True)
    print(f"[reflect] prior version archived at state/history/v{old_version}.yaml",
          flush=True)


def _log_nochange(reason, mode, stats):
    with open(STATE / "hypotheses.jsonl", "a") as f:
        f.write(json.dumps({"ts": _now(), "mode": mode, "action": "none",
                            "reason": reason, "stats": stats}) + "\n")
    print(f"[reflect] no change - {reason}", flush=True)
    print(f"[reflect] stats: {json.dumps(stats)}", flush=True)


def reflect_fallback():
    goal = _load("goal.yaml")
    strategy = _load("strategy.yaml")
    trades = _read_trades()
    stats = _stats(trades, goal)
    if not trades:
        _log_nochange("no closed trades to reflect on yet", "fallback", stats)
        return

    indicator = (strategy.get("entry") or {}).get("indicator", "rsi")
    target = float(goal.get("target_return_30d", 0.05))
    max_dd = float(goal.get("max_drawdown", 0.08))

    # 1) risk guard has priority
    if stats["max_drawdown"] > max_dd:
        old = float(strategy.get("stop_loss_pct", 2.0))
        if goal.get("instrument") == "options":
            # premium stops live on a ~50% scale - a 0.2 step is invisible
            new = max(10.0, round(old - 5.0, 2))
        else:
            new = max(0.5, round(old - 0.2, 2))
        _commit(strategy, "stop_loss_pct", old, new,
                "smaller drawdown", "fallback", stats)
        return

    # 2) underperforming -> loosen the entry (one variable, engine-aware)
    if stats["realized_return"] < target:
        if indicator == "ema_rth":
            old = float((strategy.get("ema_rth") or {}).get("take_profit_rr", 2.0))
            new = max(0.5, round(old - 0.25, 2))
            _commit(strategy, "ema_rth.take_profit_rr", old, new,
                    "more trades reach their target", "fallback", stats)
        else:
            old = int((strategy.get("entry") or {}).get("threshold", 30))
            new = min(50, old + 2)
            _commit(strategy, "entry.threshold", old, new,
                    "more entries fire", "fallback", stats)
        return

    _log_nochange("on target - nothing to fix", "fallback", stats)


def _build_prompt(goal, strategy, trades, stats):
    last = trades[-25:]
    return (
        "You are the reflection engine of a paper-trading agent. Change "
        "EXACTLY ONE variable in the strategy below based on the trade "
        "outcomes.\n\n"
        f"GOAL:\n{yaml.safe_dump(goal, sort_keys=False)}"
        f"CURRENT STRATEGY:\n{yaml.safe_dump(strategy, sort_keys=False)}"
        f"STATS: {json.dumps(stats)}\n\n"
        f"LAST {len(last)} TRADES (jsonl):\n"
        + "\n".join(json.dumps(t) for t in last)
        + "\n\nAllowed variables (dotted paths): "
        + ", ".join(ALLOWLIST)
        + "\n\nReply with ONLY a JSON object, no prose:\n"
        '{"variable": "<dotted path>", "new_value": <value>, '
        '"expected": "<one line: why this improves the score>"}'
    )


def _parse_hypothesis(stdout):
    match = re.search(r"\{.*\}", stdout, re.DOTALL)
    if not match:
        raise RuntimeError("no JSON object found in hermes output")
    hyp = json.loads(match.group(0))
    for key in ("variable", "new_value", "expected"):
        if key not in hyp:
            raise RuntimeError(f"hypothesis missing {key!r}")
    if hyp["variable"] not in ALLOWLIST:
        raise RuntimeError(f"variable {hyp['variable']!r} not in allowlist")
    return hyp


def reflect_hermes():
    goal = _load("goal.yaml")
    strategy = _load("strategy.yaml")
    trades = _read_trades()
    stats = _stats(trades, goal)
    if not trades:
        _log_nochange("no closed trades to reflect on yet", "hermes", stats)
        return

    prompt = _build_prompt(goal, strategy, trades, stats)
    hermes_bin = __import__("os").environ.get("HERMES_BIN", "hermes")
    proc = subprocess.run([hermes_bin, "-p", prompt], capture_output=True,
                          text=True, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"hermes CLI failed ({proc.returncode}): "
                           f"{proc.stderr[-500:]}")
    hyp = _parse_hypothesis(proc.stdout)
    old = _get_path(strategy, hyp["variable"])
    _commit(strategy, hyp["variable"], old, hyp["new_value"],
            hyp["expected"], "hermes", stats)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hermes_trading.reflect")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--fallback", action="store_true",
                      help="deterministic rule (no LLM)")
    mode.add_argument("--hermes", action="store_true",
                      help="call the hermes CLI as the reflection brain")
    args = ap.parse_args(argv)
    if not args.fallback and not args.hermes:
        ap.error("choose exactly one mode: --fallback or --hermes")
    if args.hermes:
        reflect_hermes()
    else:
        reflect_fallback()


if __name__ == "__main__":
    main()
