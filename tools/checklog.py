"""Check the newest game log for Lua errors and crashes.

Run through gamma.py:  python gamma.py check-log [--all]

Reads the newest appdata/logs/xray_*.log (start the game, load or start a game, close it, then run
this). Lists each distinct error once, with how often it appeared. Errors listed under
"known_log_errors" in _updater/config.json (any part of the line) are counted but not listed,
unless --all. Exits with an error when there is an unknown one, so it can gate a script.
"""
import datetime
import glob
import os

from tools import update as U
from tools.common import Fail

MARKERS = ("[SCRIPT ERROR]", "FATAL ERROR", "Failed to load script", "LUA error")


def run(root, show_all=False):
    logs = glob.glob(os.path.join(root, "appdata", "logs", "xray_*.log"))
    if not logs:
        raise Fail("No game log in %s. Start the game once first." % os.path.join(root, "appdata", "logs"))
    log = max(logs, key=os.path.getmtime)
    when = datetime.datetime.fromtimestamp(os.path.getmtime(log)).strftime("%Y-%m-%d %H:%M")
    U.configure(root)
    known = [k for k in U.load_config().get("known_log_errors", []) if k]
    lines = open(log, encoding="utf-8", errors="replace").read().splitlines()
    found = {}
    for i, l in enumerate(lines):
        if any(m.lower() in l.lower() for m in MARKERS):
            key = l.strip()
            found.setdefault(key, [0, i + 1])[0] += 1
    reached_level = any(l.startswith("CLevel::CLevel()") for l in lines)
    unknown = {k: v for k, v in found.items() if not any(x in k for x in known)}
    print("Newest log: %s, %d lines%s" % (when, len(lines), "" if reached_level else " (no game was loaded)"))
    shown = found if show_all else unknown
    for k, (n, first) in sorted(shown.items(), key=lambda x: x[1][1]):
        print("  line %6d  x%-3d %s" % (first, n, k[:220]))
    hidden = len(found) - len(unknown)
    if hidden and not show_all:
        print("  (%d known error%s not shown: --all lists them)" % (hidden, "" if hidden == 1 else "s"))
    if unknown:
        raise Fail("%d new error%s in the log. The lines before each one in the log show the cause."
                   % (len(unknown), "" if len(unknown) == 1 else "s"))
    print("No new errors.")
