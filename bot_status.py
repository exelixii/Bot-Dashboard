"""Writes bot_status.json: is each trading bot up, down or paused? Theo's morning brief reads it.

PUBLIC FILE. It may only ever hold bot names, their state, and times. Never balances, trades or error text.
Read-only towards the bots: looks at the process list, their STOP files and BitBot's safety state.

  up       running
  down     not running, or BitBot stopped its own trading after a problem
  paused   stopped on purpose (a STOP file, or an operator disarm for BitBot)
  unknown  couldn't be checked

run_dashboard.bat calls it twice. Before the collector it writes the file and stages it, so it goes out in
the collector's normal commit. After the collector, --push sends it by itself only if the collector failed.

To add PolyBot once it runs live: add ("PolyBot", "poly_mirror.py", Path("C:/PolyBot")) to BOTS.
"""
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "bot_status.json"
HOME = Path("C:/Users/l3van")
BOTS = [
    ("BitBot", "btc_watcher.py", HOME / "BitBot"),
    ("KalshiBot", "kalshi_mirror_manual.py", HOME / "Kalshi Mirror"),
    ("NoviBot", "novig_mirror.py", HOME / "NoviBot"),
]
LIVE_FLAG = {"kalshi_mirror_manual.py", "novig_mirror.py", "poly_mirror.py"}    # without --live it's a dry run


def python_command_lines():
    ps = ("$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
          "Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%.exe'\" | ForEach-Object { $_.CommandLine }")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, text=True, encoding="utf-8", timeout=45)
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    if r.returncode != 0 or not lines:      # this script is itself python, so an empty list means a failed check
        raise RuntimeError("process list unavailable")
    return lines


def is_running(script, lines):
    pat = re.compile(r'(?:^|[\s"\\/])' + re.escape(script) + r'(?=["\s]|$)')
    return any(pat.search(x) and (script not in LIVE_FLAG or re.search(r"\s--live(?:\s|$)", x)) for x in lines)


def state_of(script, folder, lines):
    if (folder / "STOP").exists():
        return "paused"
    if script == "btc_watcher.py":
        try:
            s = json.loads((folder / "live_safety_state.json").read_text(encoding="utf-8"))
            if s.get("halted") or not s.get("armed"):
                return "paused" if "operator" in str(s.get("reason") or "").lower() else "down"
        except (OSError, ValueError):
            return "unknown" if is_running(script, lines) else "down"
    return "up" if is_running(script, lines) else "down"


def build(lines, previous, now, bots=BOTS):
    old = {b.get("name"): b for b in (previous or {}).get("bots", [])}
    out = []
    for name, script, folder in bots:
        state = "unknown" if lines is None else state_of(script, folder, lines)
        was = old.get(name, {})
        since = was.get("since") if was.get("state") == state and was.get("since") else now
        out.append({"name": name, "state": state, "since": since})
    return {"checked": now, "bots": out}


def git(*a):
    return subprocess.run(["git", *a], cwd=HERE, capture_output=True, text=True, timeout=60)


def main():
    if "--push" in sys.argv:
        if git("diff", "--cached", "--quiet", "--", NAME).returncode == 1:
            git("commit", "-m", "bot status", "--", NAME)
            r = git("push")
            print(time.strftime("%H:%M:%S"), NAME, "pushed by itself" if r.returncode == 0 else "PUSH FAILED")
        return
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = HERE / NAME
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    try:
        lines = python_command_lines()
    except Exception:
        lines = None
    result = build(lines, previous, now)
    if "--dry" in sys.argv:
        print(json.dumps(result, indent=1))
        return
    path.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    git("add", NAME)


if __name__ == "__main__":
    main()
