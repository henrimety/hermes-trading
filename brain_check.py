"""Hermes brain check - cheap poll of the Railway worker's heartbeat.

Run by the Hermes cron job every 30 minutes. Prints REFLECTION_DUE when
`trades_since_reflection >= reflection_every`, else a one-line NOT_DUE.
Pulls the live heartbeat from the Railway volume first (pull-run-push
pattern; `railway run` no longer executes inside the container).
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VOLUME = "50e3d240-064d-44c8-bc99-754e7fea4726"


def main():
    r = subprocess.run(
        ["railway", "volume", "files", "--volume", VOLUME, "download",
         "/heartbeat.json", "state/heartbeat.json", "--overwrite"],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        print("HEARTBEAT_PULL_FAILED:", r.stdout.strip(), r.stderr.strip())
        sys.exit(1)
    hb = json.loads((ROOT / "state" / "heartbeat.json").read_text())
    print("HEARTBEAT:", json.dumps(hb))
    if hb.get("reflection_due"):
        print("REFLECTION_DUE")
    else:
        print(f"NOT_DUE trades_since_reflection="
              f"{hb.get('trades_since_reflection')} "
              f"closed_trades={hb.get('closed_trades')} "
              f"pos={'flat' if hb.get('position') is None else hb['position']['side']}")


if __name__ == "__main__":
    main()
