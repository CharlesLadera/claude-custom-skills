#!/usr/bin/env python3
"""SessionStart hook: say so when idle Docker stacks or orphaned dev processes exist.

Symlink it into ~/.claude/hooks/ and wire it in ~/.claude/settings.json (SKILL.md, The hook).
It only reports. Nothing is stopped or killed here; the idle-sweep skill does that after
the user approves each item.

Throttled, so a burst of sessions (a terminal restoring a dozen panes, headless `claude -p`
children) costs one scan and one alert:
  - one hook at a time (an flock on the cache folder): the rest find it taken and exit at
    once, and the state file is only read and written under the lock;
  - no scan at all within MIN_SCAN_MINUTES of the previous one;
  - no repeat within alert_cooldown_hours for items already alerted. Only an item not in
    the last alert alerts at once; handling some of them doesn't re-alert the rest.

Fails open: any error exits 0 with no output.
"""
import json
import os
import re
import sys
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR / "scripts"))

CACHE_DIR = Path.home() / ".cache" / "idle-sweep"
STATE_FILE = CACHE_DIR / "alert-state.json"
MIN_SCAN_MINUTES = 10
ALERT_STATUSES = ("idle", "orphan")
# Same rule as scan.SAFE_NAME, kept here too so the hook's own output stays safe even if
# a scanner change lets a label through: names reach the session's context.
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def safe_name(name):
    return isinstance(name, str) and bool(SAFE_NAME.match(name))


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, "w") as fh:
        json.dump(state, fh)


def scan_lock():
    """A read-only fd holding an exclusive flock on CACHE_DIR if this hook got it, else
    None (another hook is scanning). Locking the folder itself needs no extra file."""
    import fcntl  # POSIX only; imported here so the module still imports elsewhere
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(CACHE_DIR, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def summarize(report):
    alert = [i for i in report["items"] if i["status"] in ALERT_STATUSES]
    if not alert:
        return None, []
    parts = []
    stacks = [i["name"] for i in alert if i["kind"].endswith("-stack")]
    procs = [i for i in alert if i["kind"] == "process"]
    # Names go into the session's context, so only names that pass the scanner's check
    # are shown; any other one is counted but never echoed.
    other_items = [i for i in alert if not i["kind"].endswith("-stack")
                   and i["kind"] != "process"]
    other_all = [i["name"] for i in other_items]
    # "app" names are fixed strings the scanner writes ("Docker Desktop"), never labels.
    other = [i["name"] for i in other_items if i["kind"] == "app" or safe_name(i["name"])]
    hidden = len(other_all) - len(other)
    if stacks:
        shown = [n for n in stacks if safe_name(n)]
        parts.append("%d idle Docker stack%s%s"
                     % (len(stacks), "" if len(stacks) == 1 else "s",
                        " (%s)" % ", ".join(shown) if shown else ""))
    if procs:
        parts.append("%d orphaned process group%s"
                     % (len(procs), "" if len(procs) == 1 else "s"))
    if other:
        parts.append(", ".join(other) + " idle")
    if hidden:
        parts.append("%d other idle item%s" % (hidden, "" if hidden == 1 else "s"))
    mem = report.get("idle_orphan_mem_mb") or 0
    line = "idle-sweep: " + "; ".join(parts)
    if mem >= 1:
        line += " (~%.0f MB)" % mem
    extra = report["counts"].get("leftover", 0) + report["counts"].get("review", 0)
    if extra:
        line += ", plus %d leftover/review item%s" % (extra, "" if extra == 1 else "s")
    return line + ". Run /idle-sweep to review.", sorted({i["key"] for i in alert})  # pid-less: a restart is not new


def sweep(scan, cfg):
    """Scan and maybe alert. Runs only while this hook holds the lock."""
    state = load_state()
    now = time.time()
    if now - state.get("scanned_at", 0) < MIN_SCAN_MINUTES * 60:
        return
    # Claim the slot before scanning: a scan killed at the hook timeout must still
    # throttle the next session, or every session start pays for a scan that never ends.
    save_state(dict(state, scanned_at=now))
    report = scan.build_report(scan.collect(cfg, with_stats=False), cfg)
    message, ids = summarize(report)
    cooldown = cfg.get("alert_cooldown_hours", 12) * 3600
    repeat = (set(ids) <= set(state.get("alerted_ids") or [])
              and now - state.get("alerted_at", 0) < cooldown)
    new_state = {"scanned_at": now, "alerted_ids": state.get("alerted_ids"),
                 "alerted_at": state.get("alerted_at", 0)}
    if not message:
        new_state.update(alerted_ids=None, alerted_at=0)  # a comeback alerts again
    elif not repeat:
        new_state.update(alerted_ids=ids, alerted_at=now)
        print(json.dumps({
            "systemMessage": message,
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": (
                    message + " Mention this to the user in one line at the start of "
                    "your reply. Don't stop, kill or remove anything yourself: the "
                    "idle-sweep skill does that, one approved item at a time."),
            },
        }))
    save_state(new_state)


def main():
    if sys.platform != "darwin":
        return 0
    try:
        json.load(sys.stdin)
    except Exception:
        pass
    try:
        import scan
        cfg = scan.load_config()
        lock = scan_lock()
        if lock is None:
            return 0
        try:
            sweep(scan, cfg)
        finally:
            os.close(lock)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
