"""hermes-trading monitor - deterministic one-line state of the Railway worker.

Run by the Hermes cron scheduler each tick. Output must be deterministic
(no timestamps/prices) so identical output skips the agent entirely; any
change (trade closed, position opened/closed, reflection due, equity moved,
worker unreachable) wakes the agent with the diff.
"""

import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(r"C:\Users\hanol\hermes-trading")
VOL = "50e3d240-064d-44c8-bc99-754e7fea4726"
RAILWAY = (
    shutil.which("railway.exe")
    or r"C:\Users\hanol\AppData\Local\hermes\tools\node-26.12.1-win32-x64"
      r"\node_modules\@railway\cli\bin\railway.exe"
)


def main():
    r = subprocess.run(
        [RAILWAY, "volume", "files", "--volume", VOL, "download",
         "/heartbeat.json", "state/heartbeat.json", "--overwrite"],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        print("HEARTBEAT_PULL_FAILED")
        return
    try:
        hb = json.loads((ROOT / "state" / "heartbeat.json").read_text())
    except (json.JSONDecodeError, OSError):
        print("HEARTBEAT_UNREADABLE")
        return
    pos = hb.get("position")
    pos_s = "flat" if pos is None else str(pos.get("side", "?"))
    # pending dashboard chat messages wake the brain even when nothing else changed
    pending_chat = 0
    try:
        r2 = subprocess.run(
            [RAILWAY, "volume", "files", "--volume", VOL, "download",
             "/chat.jsonl", "state/chat.jsonl", "--overwrite"],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )
        if r2.returncode == 0:
            msgs = []
            for line in (ROOT / "state" / "chat.jsonl").read_text().splitlines():
                line = line.strip()
                if line:
                    try:
                        msgs.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
            replied = {m.get("reply_to") for m in msgs if m.get("reply_to")}
            pending_chat = sum(1 for m in msgs
                               if m.get("role") == "user"
                               and m.get("id") not in replied)
    except Exception:
        pending_chat = 0
    print(f"due={hb.get('reflection_due')}|closed={hb.get('closed_trades')}|"
          f"pos={pos_s}|eq={round(hb.get('equity') or 0)}|chat={pending_chat}")


if __name__ == "__main__":
    main()
