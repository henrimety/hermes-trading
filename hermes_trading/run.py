"""Entrypoint.

Usage: uv run python -m hermes_trading.run [--asset X] [--once]

--asset overrides the asset in state/goal.yaml; --once runs a single tick
and exits (smoke test / cron probing).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import warnings
from pathlib import Path

import yaml

# yfinance triggers pandas deprecation warnings - noise from a transitive
# dependency; a headless worker's logs should carry signal, not PDEP notices
warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
DEFAULTS = Path(__file__).resolve().parent / "defaults"


def load_env():
    """Tiny .env loader - sets keys that are not already in the environment."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key and key not in os.environ:
            os.environ[key] = val


def ensure_state():
    """Self-heal the state directory (Railway mounts a fresh volume on the
    first deploy; defaults are copied in so the worker always boots)."""
    STATE.mkdir(exist_ok=True)
    (STATE / "history").mkdir(exist_ok=True)
    for name, default_name in (("goal.yaml", "goal.default.yaml"),
                               ("strategy.yaml", "strategy.default.yaml")):
        if not (STATE / name).exists():
            shutil.copy(DEFAULTS / default_name, STATE / name)
            print(f"[state] bootstrapped {name} from defaults", flush=True)
    for name in ("trades.jsonl", "hypotheses.jsonl"):
        if not (STATE / name).exists():
            (STATE / name).write_text("")
    if not (STATE / "position.json").exists():
        (STATE / "position.json").write_text("null")
    if not (STATE / "counters.json").exists():
        (STATE / "counters.json").write_text(
            '{"ticks": 0, "trades_since_reflection": 0, "last_bar_ts": 0}')
    if not (STATE / "equity.json").exists():
        start = float(os.environ.get("PAPER_EQUITY_START", "10000"))
        (STATE / "equity.json").write_text(json.dumps({"equity": start}))


def main():
    ap = argparse.ArgumentParser(prog="hermes_trading.run")
    ap.add_argument("--asset", default=None, help="override the goal.yaml asset")
    ap.add_argument("--once", action="store_true",
                    help="run a single tick and exit (smoke test)")
    args = ap.parse_args()

    load_env()
    ensure_state()

    mode = os.environ.get("HERMES_TRADING_MODE", "paper")
    if mode != "paper":
        raise SystemExit("live execution is not implemented - this worker is "
                         "paper-only. Keep HERMES_TRADING_MODE=paper.")

    with open(STATE / "goal.yaml") as f:
        goal = yaml.safe_load(f) or {}
    asset = args.asset or goal.get("asset", "QQQ")

    print(f"Booting hermes-trading worker | asset={asset} | mode={mode}", flush=True)

    if not args.once:
        from . import web
        web.start()

    from .loop import main_loop
    asyncio.run(main_loop(asset, once=args.once))


if __name__ == "__main__":
    main()
