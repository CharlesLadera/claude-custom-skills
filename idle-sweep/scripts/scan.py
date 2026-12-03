#!/usr/bin/env python3
"""Find idle Docker stacks, orphaned dev processes and unused leftovers.

Read-only by construction: every external command goes through run_read(), which only
accepts the argv prefixes in READ_ONLY_COMMANDS, and tests/test_safety.py fails the
suite if this file gains a kill, delete, write or any other way to run a process.
Stopping, killing and removing happen in SKILL.md, after the user approves the items.

Usage:
  scan.py               table grouped by status (with container memory)
  scan.py --json        the full report as JSON
  scan.py --no-stats    skip `docker stats` (about 2 s faster, no container memory)

"In use" means the thing's project (the main git repo of its working folder or Docker
project) has a live Claude session, or a dev process a person started. Everything else
is classified as idle, orphan, leftover or review. See SKILL.md for what each means.
"""
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"
SESSIONS_DIR = Path.home() / ".claude" / "sessions"

# The only commands this scanner may run. Prefix match on argv. Changing this set fails
# tests/test_safety.py on purpose: a new entry must be read-only and reviewed as such.
READ_ONLY_COMMANDS = (
    ("docker", "ps"),
    ("docker", "inspect"),
    ("docker", "images"),
    ("docker", "volume", "ls"),
    ("docker", "network", "ls"),
    ("docker", "stats", "--no-stream"),
    ("ps",),
    ("lsof",),
    ("brew", "services", "info"),
)

# Hooks can start with a short PATH, so fall back to the usual install locations.
TOOL_FALLBACKS = {
    "docker": ["/usr/local/bin/docker", "/opt/homebrew/bin/docker",
               "/Applications/Docker.app/Contents/Resources/bin/docker"],
    "brew": ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"],
    "ps": ["/bin/ps"],
    "lsof": ["/usr/sbin/lsof"],
}

DEFAULT_CONFIG = {
    "dev_roots": [],
    "keep": [],
    "min_age_minutes": 30,
    "session_stale_hours": 24,
    "alert_cooldown_hours": 12,
    # Shared parents of many sessions' folders (temp roots). A session in one of these, in
    # an ancestor of one, or in a direct child of one covers only its own folder. Same for
    # /, $HOME and dev_roots (and their ancestors), so no session masks a whole tree.
    "shared_roots": [],
}

# Names that reach the table, the hook's session context and the stop commands. Compose and
# Supabase project names come from container labels, which `docker run --label` can set to
# any text, including instructions aimed at the reader or shell metacharacters. Docker's own
# rule for project names is ^[a-z0-9][a-z0-9_-]*$; this also allows the upper case and dots
# container names may use. A label that fails is never shown or proposed.
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def safe_name(name):
    return isinstance(name, str) and bool(SAFE_NAME.match(name))


def safe_dir(path):
    """A label claiming to be a folder counts only if it is an existing absolute folder
    with no control characters, so free text can't pose as a repo path in the table."""
    return (isinstance(path, str) and os.path.isabs(path) and path.isprintable()
            and os.path.isdir(path))


STATUS_ORDER = ["idle", "orphan", "leftover", "review", "kept", "in_use"]

# Processes worth judging: runtimes, package-manager runners, test runners, dev servers
# and automation browsers. Anything under /Applications or /System is an app, not a
# dev process, and is never matched.
DEV_PROCESS = re.compile(
    r"(^|[/\s])(node|bun|deno|npm|npx|pnpm|yarn|vite|vitest|jest|esbuild|tsx|ts-node|"
    r"next-server|uvicorn|gunicorn|celery|pytest|stryker|playwright|agent-browser"
    r"[\w-]*|headless_shell|chromium)(\s|$)"
    r"|manage\.py\s+runserver|Google Chrome for Testing|ms-playwright|http\.server"
)
DEV_SERVER = re.compile(
    r"next dev|next-server|\bvite\b(?!st)|manage\.py\s+runserver|\buvicorn\b|"
    r"\bgunicorn\b|astro dev|wrangler dev|webpack serve|(npm|pnpm|yarn|bun) (run )?dev\b|"
    r"functions serve"
)
APP_PREFIXES = ("/Applications/", "/System/", "/usr/libexec/", "/usr/sbin/")
CLAUDE_BINARY = re.compile(r"(^|/)claude$")
PROJECT_ID_LINE = re.compile(r'^\s*project_id\s*=\s*"([^"]+)"', re.M)
WALK_PRUNE = {"node_modules", ".git", ".worktrees", "worktrees", ".next", ".venv",
              "venv", "dist", "build", ".turbo", "target", "__pycache__"}
DEFAULT_NETWORKS = {"bridge", "host", "none"}


# ---------------------------------------------------------------------------
# Running commands (read-only)
# ---------------------------------------------------------------------------

def is_read_only(argv):
    return any(tuple(argv[:len(p)]) == p for p in READ_ONLY_COMMANDS)


def resolve_tool(name):
    found = shutil.which(name)
    if found:
        return found
    for candidate in TOOL_FALLBACKS.get(name, []):
        if os.path.exists(candidate):
            return candidate
    return None


def run_read(argv, timeout=8):
    """Run an allowlisted read-only command; return stdout, or None on any failure."""
    if not is_read_only(argv):
        raise ValueError("not a read-only command: %r" % (argv,))
    exe = resolve_tool(argv[0])
    if not exe:
        return None
    try:
        result = subprocess.run([exe] + list(argv[1:]), capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 and not result.stdout:
        return None
    return result.stdout


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_etime(text):
    """ps etime ([[dd-]hh:]mm:ss) to seconds."""
    text = text.strip()
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
    parts = [int(p) for p in text.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, s = parts
    return days * 86400 + h * 3600 + m * 60 + s


def parse_docker_time(text):
    """Docker RFC 3339 timestamp to epoch seconds; None for the zero time."""
    if not text or text.startswith("0001-"):
        return None
    try:
        dt = datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc).timestamp()


def parse_mem(text):
    """`74.2MiB / 3.8GiB` (docker stats MemUsage) to MB."""
    m = re.match(r"\s*([\d.]+)\s*([KMGT]?i?B)", text or "")
    if not m:
        return None
    value, unit = float(m.group(1)), m.group(2)
    scale = {"B": 1 / 1048576, "KiB": 1 / 1024, "KB": 1 / 1024, "MiB": 1, "MB": 1,
             "GiB": 1024, "GB": 1024, "TiB": 1048576, "TB": 1048576}
    return value * scale.get(unit, 1)


def json_lines(text):
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def label_map(text):
    """docker --format json Labels string (`a=b,c=d`) to a dict."""
    out = {}
    for part in (text or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
        elif part:
            out[part] = ""
    return out


def project_root(path):
    """The main git repo a folder belongs to (worktrees map to their main repo)."""
    if not path:
        return None
    p = Path(path)
    for candidate in [p] + list(p.parents):
        git = candidate / ".git"
        try:
            if git.is_dir():
                return str(candidate)
            if git.is_file():
                text = git.read_text(errors="replace")
                m = re.search(r"gitdir:\s*(.+)", text)
                if m:
                    gitdir = Path(m.group(1).strip())
                    if not gitdir.is_absolute():
                        gitdir = (candidate / gitdir).resolve()
                    parts = gitdir.parts
                    if ".git" in parts:
                        return str(Path(*parts[:parts.index(".git")]))
                return str(candidate)
        except OSError:
            return None
    return None


def human_age(seconds):
    if seconds is None:
        return "-"
    seconds = int(seconds)
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 172800:
        return "%dh" % (seconds // 3600)
    return "%dd" % (seconds // 86400)


def short_path(path):
    if not path:
        return "-"
    return os.path.basename(path.rstrip("/")) or path


# ---------------------------------------------------------------------------
# Collecting a snapshot
# ---------------------------------------------------------------------------

def load_config(path=CONFIG_PATH):
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(Path(path).read_text()))
    except (OSError, ValueError):
        pass
    return cfg


def collect_procs():
    out = run_read(["ps", "-axo", "pid=,ppid=,uid=,etime=,rss=,command="])
    uid = os.getuid()
    procs = {}
    for line in (out or "").splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid, ppid, puid, rss = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[4])
            etime = parse_etime(parts[3])
        except ValueError:
            continue
        if puid != uid:
            continue
        procs[pid] = {"ppid": ppid, "etime": etime, "rss_kb": rss,
                      "command": parts[5], "cwd": None}
    return procs


def collect_cwds(procs, pids):
    if not pids:
        return
    out = run_read(["lsof", "-a", "-d", "cwd", "-p", ",".join(str(p) for p in sorted(pids)),
                    "-Fpn"])
    current = None
    for line in (out or "").splitlines():
        if line.startswith("p"):
            try:
                current = int(line[1:])
            except ValueError:
                current = None
        elif line.startswith("n") and current in procs:
            procs[current]["cwd"] = line[1:]
            procs[current]["cwd_exists"] = os.path.isdir(line[1:])


def collect_sessions(procs):
    sessions = []
    for f in sorted(SESSIONS_DIR.glob("*.json")):
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        pid = data.get("pid")
        proc = procs.get(pid)
        if not proc or not is_claude(proc["command"]):
            continue
        if not same_process(data.get("startedAt"), proc["etime"], time.time()):
            continue  # pid reused by a newer claude: this registry file is a dead session's
        updated = data.get("updatedAt") or data.get("statusUpdatedAt") or 0
        sessions.append({
            "pid": pid,
            "cwd": data.get("cwd"),
            "name": data.get("name"),
            "status": data.get("status"),
            "updated_at": updated / 1000 if updated > 1e11 else updated,
        })
    return sessions


def same_process(started_at_ms, etime, now, slack=120):
    """A session can't predate its own process. A process that started well after the
    session did is a newer one that reused the pid. (/clear starts a new session inside an
    old process, so only the one direction is checked.)"""
    if not started_at_ms:
        return True
    started = started_at_ms / 1000 if started_at_ms > 1e11 else started_at_ms
    return now - etime <= started + slack


def collect_docker(with_stats):
    ids = run_read(["docker", "ps", "-aq"], timeout=6)
    if ids is None:
        return {"available": False}
    ids = ids.split()
    containers = []
    if ids:
        inspected = run_read(["docker", "inspect"] + ids, timeout=10)
        try:
            containers = json.loads(inspected or "[]")
        except ValueError:
            containers = []
    mem = {}
    if with_stats and ids:
        for row in json_lines(run_read(["docker", "stats", "--no-stream", "--format", "json"],
                                       timeout=15)):
            mb = parse_mem(row.get("MemUsage"))
            if mb is not None:
                mem[row.get("Name")] = mb
    return {
        "available": True,
        "containers": containers,
        "images": json_lines(run_read(["docker", "images", "--format", "json"])),
        "volumes": json_lines(run_read(["docker", "volume", "ls", "--format", "json"])),
        "networks": json_lines(run_read(["docker", "network", "ls", "--format", "json"])),
        "mem": mem,
    }


def collect_services(procs):
    out = run_read(["brew", "services", "info", "--all", "--json"], timeout=10)
    try:
        rows = json.loads(out or "[]")
    except ValueError:
        rows = []
    services = [{"name": r.get("name"), "pid": r.get("pid")}
                for r in rows if r.get("running") and r.get("pid")]
    clients = {}
    if services:
        owner = {}
        for s in services:
            for pid in [s["pid"]] + descendants(procs, s["pid"]):
                owner[pid] = s["name"]
        out = run_read(["lsof", "-nP", "-a", "-p", ",".join(str(p) for p in owner),
                        "-iTCP", "-sTCP:ESTABLISHED", "-Fpf"])
        name = None
        for line in (out or "").splitlines():
            if line.startswith("p"):
                try:
                    name = owner.get(int(line[1:]))
                except ValueError:
                    name = None
            elif line.startswith("f") and name:
                clients[name] = clients.get(name, 0) + 1  # one f line per socket
        for s in services:
            clients.setdefault(s["name"], 0)
    return services, clients


def find_supabase_projects(dev_roots, max_depth=6):
    """project_id -> [repo folders], from every supabase/config.toml under dev_roots."""
    found = {}
    for root in dev_roots:
        root = os.path.expanduser(root)
        base_depth = root.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.count("/") - base_depth
            dirnames[:] = [d for d in dirnames
                           if d not in WALK_PRUNE and depth < max_depth]
            if os.path.basename(dirpath) == "supabase" and "config.toml" in filenames:
                try:
                    text = Path(dirpath, "config.toml").read_text(errors="replace")
                except OSError:
                    continue
                m = PROJECT_ID_LINE.search(text)
                if m:
                    found.setdefault(m.group(1), []).append(os.path.dirname(dirpath))
    return found


def collect(cfg, with_stats=True):
    procs = collect_procs()
    interesting = {pid for pid, p in procs.items()
                   if is_dev(p["command"]) or is_claude(p["command"])}
    collect_cwds(procs, interesting)
    services, clients = collect_services(procs)
    return {
        "now": time.time(),
        "procs": procs,
        "sessions": collect_sessions(procs),
        "docker": collect_docker(with_stats),
        "services": services,
        "service_clients": clients,
        "supabase_projects": find_supabase_projects(cfg.get("dev_roots") or []),
    }


# ---------------------------------------------------------------------------
# Classifying (pure: everything comes from the snapshot)
# ---------------------------------------------------------------------------

def is_app(command):
    return command.startswith(APP_PREFIXES) and "Google Chrome for Testing" not in command


def is_dev(command):
    return not is_app(command) and bool(DEV_PROCESS.search(command))


def is_claude(command):
    head = command.split(" ", 1)[0]
    return bool(CLAUDE_BINARY.search(head)) and "--chrome-native-host" not in command


def descendants(procs, pid):
    children = {}
    for p, info in procs.items():
        children.setdefault(info["ppid"], []).append(p)
    out, stack = [], list(children.get(pid, []))
    while stack:
        p = stack.pop()
        out.append(p)
        stack.extend(children.get(p, []))
    return out


def owning_claude(procs, pid):
    """The pid of the Claude process this one descends from, or None."""
    seen = set()
    cur = procs.get(pid, {}).get("ppid")
    while cur and cur > 1 and cur not in seen:
        seen.add(cur)
        info = procs.get(cur)
        if not info:
            return None
        if is_claude(info["command"]):
            return cur
        cur = info["ppid"]
    return None


def is_kept(item, keep):
    return any(fnmatch.fnmatch(item["name"], k) or fnmatch.fnmatch(item["id"], k)
               or fnmatch.fnmatch(item["key"], k) for k in keep)


def make_item(kind, name, status, reason, **extra):
    ident = "%s:%s" % (kind, name)
    if kind == "process" and extra.get("pids"):
        ident += ":%d" % extra["pids"][0]  # names can repeat (two dev servers in one repo)
    # key: the pid-less identity, stable across restarts (keep list, alert cooldown)
    item = {"id": ident, "key": "%s:%s" % (kind, name), "kind": kind, "name": name,
            "status": status,
            "reason": reason, "project": None, "age_s": None, "mem_mb": None,
            "size": None, "pids": [], "action": None, "data": False}
    item.update(extra)
    return item


def build_report(snap, cfg, root_of=project_root):
    now = snap["now"]
    min_age = cfg["min_age_minutes"] * 60
    stale = cfg["session_stale_hours"] * 3600
    procs = snap["procs"]
    items = []

    # Which projects are in use.
    def spellings(paths):
        out = set()
        for r in paths or []:
            r = os.path.expanduser(r)
            out.update({r.rstrip("/"), os.path.realpath(r).rstrip("/")})
        return {r for r in out if r}

    shared = spellings(cfg.get("shared_roots"))
    wide = spellings(cfg.get("dev_roots")) | shared | spellings(["~"])
    git_keys = set()

    def broad(key):
        """Too high in the tree for a non-git session folder to cover what's below it."""
        key = key.rstrip("/")
        if not key:
            return True
        if any(w == key or w.startswith(key + "/") for w in wide):
            return True
        return os.path.dirname(key) in shared

    def key_of(path):
        root = root_of(path)
        if root:
            git_keys.add(root)
        return root or path

    session_roots, stale_sessions = {}, []
    for s in snap["sessions"]:
        if s["status"] == "busy" or now - (s["updated_at"] or 0) < stale:
            if s.get("cwd"):  # a live session with no folder protects nothing, but
                session_roots.setdefault(key_of(s["cwd"]), []).append(s)
        else:
            stale_sessions.append(s)  # a stale one still disowns its children

    service_pids = set()
    for svc in snap["services"]:
        service_pids.add(svc["pid"])
        service_pids.update(descendants(procs, svc["pid"]))

    orphan_roots = [pid for pid, p in procs.items()
                    if p["ppid"] == 1 and is_dev(p["command"]) and pid not in service_pids]
    in_orphan_tree = set(orphan_roots)
    for pid in orphan_roots:
        in_orphan_tree.update(descendants(procs, pid))

    # A stale session's own children (its MCP servers run with the session's cwd) are not
    # use either; otherwise they would keep its project "in use" forever.
    stale_by_pid = {s["pid"]: s for s in stale_sessions}
    active_roots = set()
    user_dev = []   # dev processes a person started (not under Claude, not orphaned)
    stale_dev = []  # dev processes left running under a stale session
    for pid, p in procs.items():
        if pid in in_orphan_tree or pid in service_pids or not is_dev(p["command"]):
            continue
        owner = owning_claude(procs, pid)
        root = key_of(p["cwd"]) if p["cwd"] else None
        if owner in stale_by_pid:
            stale_dev.append((pid, root, stale_by_pid[owner]))
            continue
        if root:
            active_roots.add(root)
        if owner is None:
            user_dev.append((pid, root))

    def covers(key, path):
        if not key or not path:
            return False
        if path == key:
            return True
        if not path.startswith(key.rstrip("/") + "/"):
            return False
        if key in git_keys:
            return True
        # A non-git folder covers non-git folders below it, unless it is too broad. A git
        # repo below it is its own project and never covered from outside.
        return not broad(key) and root_of(path) is None

    def under(path, keys):
        """The key that covers path: itself, its git repo, or a non-git folder above it."""
        return next((key for key in keys if covers(key, path)), None)

    def session_state(path):
        key = under(path, session_roots) if path else None
        if key is None:
            return None
        n = len(session_roots[key])
        return "%d live Claude session%s in %s" % (n, "" if n == 1 else "s", short_path(key))

    def project_state(path):
        busy = session_state(path)
        if busy or not path:
            return busy
        key = under(path, active_roots)
        return "a dev process is running in %s" % short_path(key) if key else None

    def topmost_dev_server(pid):
        p = procs[pid]
        if not DEV_SERVER.search(p["command"]):
            return False
        parent = procs.get(p["ppid"])
        return not (parent and DEV_SERVER.search(parent["command"]))

    def tree_of(pid):
        tree = [pid] + descendants(procs, pid)
        return sorted(tree), round(sum(procs[t]["rss_kb"] for t in tree if t in procs) / 1024, 1)

    # Orphaned process trees, grouped by working folder and program.
    groups = {}
    for pid in orphan_roots:
        p = procs[pid]
        if p["etime"] < min_age:
            continue  # judged per root, so a young one never rides an old sibling's age
        m = DEV_PROCESS.search(p["command"])
        family = (m.group(2) or m.group(0)).strip() if m else "process"
        if "Chrome for Testing" in p["command"] or "chromium" in p["command"]:
            family = "automation browser"
        if "agent-browser" in p["command"]:
            family = "agent-browser"
        groups.setdefault((p["cwd"], family), []).append(pid)
    for (cwd, family), roots in sorted(groups.items(), key=lambda kv: str(kv[0])):
        tree = set(roots)
        for r in roots:
            tree.update(descendants(procs, r))
        age = max(procs[r]["etime"] for r in roots)
        rss = sum(procs[t]["rss_kb"] for t in tree if t in procs) / 1024
        root = root_of(cwd) if cwd else None
        cwd_gone = any(procs[r].get("cwd_exists") is False for r in roots)
        name = "%s (%s)" % (family, short_path(cwd)) if cwd else family
        extra = dict(project=root, age_s=age, mem_mb=round(rss, 1), pids=sorted(roots),
                     tree=sorted(tree),
                     action={"verb": "kill_tree", "targets": sorted(roots)})
        busy = project_state(root or cwd)
        if cwd_gone:
            items.append(make_item("process", name, "orphan",
                                   "parent exited; its working folder was deleted", **extra))
        elif busy:
            items.append(make_item("process", name, "review",
                                   "detached from its parent, but %s: may still be used"
                                   % busy, **extra))
        else:
            items.append(make_item("process", name, "orphan",
                                   "parent exited; no live session in %s"
                                   % short_path(root or cwd), **extra))

    # Dev servers a person started, in a project with no Claude session.
    for pid, root in user_dev:
        p = procs[pid]
        if p["etime"] < min_age or not topmost_dev_server(pid) or session_state(root):
            continue
        tree, rss = tree_of(pid)
        items.append(make_item(
            "process", "dev server (%s)" % short_path(root or p["cwd"]), "review",
            "started by hand, no Claude session in this project", project=root,
            age_s=p["etime"], mem_mb=rss, pids=[pid], tree=tree,
            action={"verb": "kill_tree", "targets": [pid]}))

    # Dev servers still running under a session nobody has touched in a while.
    for pid, root, sess in stale_dev:
        p = procs[pid]
        if p["etime"] < min_age or not topmost_dev_server(pid) or session_state(root):
            continue
        tree, rss = tree_of(pid)
        items.append(make_item(
            "process", "dev server (%s)" % short_path(root or p["cwd"]), "idle",
            "left running by session %s, idle for %s" % (
                sess.get("name") or sess["pid"], human_age(now - (sess["updated_at"] or 0))),
            project=root, age_s=p["etime"], mem_mb=rss, pids=[pid], tree=tree,
            action={"verb": "kill_tree", "targets": [pid]}))

    # Docker.
    docker = snap["docker"]
    if docker.get("available"):
        items.extend(docker_items(docker, snap, now, min_age, root_of, project_state))

    # Homebrew services.
    for svc in snap["services"]:
        proc = procs.get(svc["pid"], {})
        clients = snap["service_clients"].get(svc["name"], 0)
        tree = [svc["pid"]] + descendants(procs, svc["pid"])
        rss = sum(procs[t]["rss_kb"] for t in tree if t in procs) / 1024
        extra = dict(age_s=proc.get("etime"), mem_mb=round(rss, 1), pids=[svc["pid"]],
                     action={"verb": "brew_service_stop", "targets": [svc["name"]]})
        if clients:
            items.append(make_item("brew-service", svc["name"], "in_use",
                                   "%d client connection%s open"
                                   % (clients, "" if clients == 1 else "s"), **extra))
        else:
            items.append(make_item("brew-service", svc["name"], "review",
                                   "background service with no client connected right now",
                                   **extra))

    keep = cfg.get("keep") or []
    for item in items:
        if item["status"] != "in_use" and is_kept(item, keep):
            item["status"] = "kept"
            item["reason"] = "on the keep list (config.json)"

    items.sort(key=lambda i: (STATUS_ORDER.index(i["status"]), i["kind"], i["name"]))
    counts = {s: sum(1 for i in items if i["status"] == s) for s in STATUS_ORDER}
    freeable = sum(i["mem_mb"] or 0 for i in items if i["status"] in ("idle", "orphan"))
    return {
        "generated_at": now,
        "docker_running": bool(docker.get("available")),
        "live_sessions": sum(len(v) for v in session_roots.values()),
        "stale_sessions": [{"name": s["name"], "cwd": s["cwd"]} for s in stale_sessions],
        "counts": counts,
        "idle_orphan_mem_mb": round(freeable, 1),
        "items": items,
    }


def docker_items(docker, snap, now, min_age, root_of, project_state):
    items = []
    containers = docker["containers"]
    mem = docker.get("mem") or {}
    used_images, used_volumes, used_networks = set(), set(), set()
    stacks = {}
    for c in containers:
        name = c.get("Name", "").lstrip("/")
        labels = (c.get("Config") or {}).get("Labels") or {}
        used_images.add((c.get("Image") or "").replace("sha256:", "")[:12])
        for m in c.get("Mounts") or []:
            if m.get("Type") == "volume" and m.get("Name"):
                used_volumes.add(m["Name"])
        used_networks.update(((c.get("NetworkSettings") or {}).get("Networks") or {}).keys())
        project = labels.get("com.docker.compose.project")
        stacks.setdefault(project, []).append((name, c, labels))

    for project, members in sorted(stacks.items(), key=lambda kv: str(kv[0])):
        if project is None:
            for name, c, labels in members:
                state = c.get("State") or {}
                if state.get("Running"):
                    age = now - (parse_docker_time(state.get("StartedAt")) or now)
                    if age >= min_age:
                        items.append(make_item(
                            "container", name, "review",
                            "standalone container, not part of a project",
                            age_s=age, mem_mb=mem.get(name),
                            action={"verb": "container_stop", "targets": [name]}))
                else:
                    items.append(exited_item(name, state, now, min_age))
            continue

        supabase_id = next((l.get("com.supabase.cli.project") for _, _, l in members
                            if l.get("com.supabase.cli.project")), None)
        if not safe_name(project) or (supabase_id is not None and not safe_name(supabase_id)):
            # Never echo the raw label: stand in a stable hash so the keep list and the
            # alert cooldown still work, and propose nothing.
            digest = hashlib.sha256(("%s|%s" % (project, supabase_id)).encode()).hexdigest()[:8]
            items.append(make_item(
                "compose-stack", "unsafe-name-" + digest, "review",
                "project label is not a valid Docker project name, so it is not shown "
                "or proposed; inspect these containers by hand",
                containers=[n for n, _, _ in members if safe_name(n)]))
            continue
        workdir = next((l.get("com.docker.compose.project.working_dir") for _, _, l in members
                        if l.get("com.docker.compose.project.working_dir")), None)
        if not safe_dir(workdir):
            workdir = None  # free-text label: only a real folder may reach the table
        folders = snap["supabase_projects"].get(supabase_id) if supabase_id else workdir
        folders = [folders] if isinstance(folders, str) else list(folders or [])
        roots = list(dict.fromkeys(root_of(f) or f for f in folders))
        root = roots[0] if roots else None
        folder = folders[0] if folders else None
        running = [(n, c) for n, c, _ in members if (c.get("State") or {}).get("Running")]
        exited = [(n, c) for n, c, _ in members if not (c.get("State") or {}).get("Running")]
        kind = "supabase-stack" if supabase_id else "compose-stack"
        verb = "supabase_stop" if supabase_id else "compose_stop"

        if running:
            starts = [parse_docker_time(c["State"].get("StartedAt")) for _, c in running]
            newest = max((s for s in starts if s), default=now)
            age = now - min(s for s in starts if s) if any(starts) else None
            stack_mem = sum(mem.get(n, 0) for n, _ in running) if mem else None
            extra = dict(project=root or folder, age_s=age,
                         mem_mb=round(stack_mem, 1) if stack_mem else None,
                         containers=[n for n, _, _ in members],
                         action={"verb": verb, "targets": [project]})
            busy = next((b for b in map(project_state, roots) if b), None)
            label = "%d/%d containers up" % (len(running), len(members))
            if busy:
                items.append(make_item(kind, project, "in_use", "%s; %s" % (label, busy),
                                       **extra))
            elif now - newest < min_age:
                items.append(make_item(kind, project, "in_use",
                                       "%s; started %s ago" % (label, human_age(now - newest)),
                                       **extra))
            elif not folder:
                items.append(make_item(kind, project, "review",
                                       "%s; can't tell which repo it belongs to" % label,
                                       **extra))
            elif len(roots) > 1:
                items.append(make_item(kind, project, "review",
                                       "%s; project_id is in %d repos (%s), none in use"
                                       % (label, len(roots),
                                          ", ".join(short_path(r) for r in roots)),
                                       **extra))
            else:
                items.append(make_item(kind, project, "idle",
                                       "%s; no live session or dev process in %s"
                                       % (label, short_path(root or folder)), **extra))
            if busy or now - newest < min_age:
                for n, c in exited:
                    items.append(exited_item(n, c.get("State") or {}, now, min_age, project))
        else:
            finished = [parse_docker_time((c.get("State") or {}).get("FinishedAt"))
                        for _, c in exited]
            if any(f and now - f < min_age for f in finished):
                continue  # stopped just now: maybe on purpose, maybe about to restart
            names = [n for n, _, _ in members]
            if supabase_id:
                items.append(make_item(
                    kind, project, "leftover", "all %d containers stopped" % len(members),
                    project=root, containers=names,
                    action={"verb": "supabase_stop", "targets": [project]}))
            else:
                items.append(make_item(
                    kind, project, "review",
                    "all %d containers stopped; `docker compose -p %s start` brings it back"
                    % (len(members), project), project=root, containers=names,
                    action={"verb": "container_rm", "targets": names}))

    for img in docker.get("images") or []:
        image_id = img.get("ID", "")[:12]
        if image_id in used_images:
            continue
        repo, tag = img.get("Repository"), img.get("Tag")
        dangling = repo in (None, "<none>")
        ref = image_id if dangling or tag in (None, "<none>") else "%s:%s" % (repo, tag)
        items.append(make_item(
            "image", ref, "leftover",
            "dangling image" if dangling else "no container uses it (%s)"
            % img.get("CreatedSince", "?"),
            size=img.get("Size"), action={"verb": "image_rm", "targets": [ref]}))

    for vol in docker.get("volumes") or []:
        name = vol.get("Name")
        if not name or name in used_volumes:
            continue
        labels = label_map(vol.get("Labels"))
        if "com.docker.volume.anonymous" in labels:
            items.append(make_item("volume", name, "leftover", "anonymous volume, no container",
                                   action={"verb": "volume_rm", "targets": [name]}))
        else:
            owner = labels.get("com.supabase.cli.project") or labels.get(
                "com.docker.compose.project")
            if owner and not safe_name(owner):
                owner = "(label withheld: not a valid project name)"
            items.append(make_item(
                "volume", name, "review",
                "named volume, holds data%s; no container uses it"
                % (" of stopped project %s" % owner if owner else ""),
                data=True, action={"verb": "volume_rm", "targets": [name]}))

    for net in docker.get("networks") or []:
        name = net.get("Name")
        if name and name not in DEFAULT_NETWORKS and name not in used_networks:
            items.append(make_item("network", name, "leftover", "no container attached",
                                   action={"verb": "network_rm", "targets": [name]}))

    if not any((c.get("State") or {}).get("Running") for c in containers):
        desktop = [p for p in snap["procs"].values()
                   if p["command"].startswith("/Applications/Docker.app/")]
        age = max((p["etime"] for p in desktop), default=None)
        finished = [parse_docker_time((c.get("State") or {}).get("FinishedAt"))
                    for c in containers]
        finished = [f for f in finished if f]
        if age is not None and finished:
            age = min(age, now - max(finished))  # quiet since the last container stopped
        if desktop and age is not None and age >= min_age:
            items.append(make_item(
                "app", "Docker Desktop", "idle",
                "running with no containers up; its VM still holds memory", age_s=age,
                action={"verb": "docker_quit", "targets": ["Docker"]}))
    return [i for i in items if i]


def exited_item(name, state, now, min_age, project=None):
    finished = parse_docker_time(state.get("FinishedAt"))
    if finished and now - finished < min_age:
        return None
    code = state.get("ExitCode")
    why = "exited with code %s" % code
    if code == 137:
        why += " (killed, often out of memory)"
    return make_item("container", name, "leftover", why, project=project,
                     age_s=(now - finished) if finished else None,
                     action={"verb": "container_rm", "targets": [name]})


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def render_table(report):
    lines = []
    if not report["docker_running"]:
        lines.append("Docker: not running.")
    lines.append("Live Claude sessions: %d" % report["live_sessions"])
    if report["stale_sessions"]:
        lines.append("Sessions idle past session_stale_hours (not counted as use): %s"
                     % ", ".join(s["name"] or "?" for s in report["stale_sessions"]))
    for status in STATUS_ORDER:
        rows = [i for i in report["items"] if i["status"] == status]
        if not rows:
            continue
        lines.append("")
        lines.append("== %s (%d)" % (status.upper().replace("_", " "), len(rows)))
        for i in rows:
            size = ("%.0f MB" % i["mem_mb"]) if i["mem_mb"] else (i["size"] or "-")
            pids = (" pids=%s" % ",".join(str(p) for p in i["pids"])) if i["pids"] else ""
            lines.append("  %-15s %-42s %5s %9s  %s%s" % (
                i["kind"], i["name"][:42], human_age(i["age_s"]), size, i["reason"], pids))
    lines.append("")
    lines.append("Idle + orphan memory: ~%.0f MB" % report["idle_orphan_mem_mb"])
    return "\n".join(lines)


def scan(with_stats=True, cfg=None):
    cfg = cfg or load_config()
    return build_report(collect(cfg, with_stats), cfg)


def main(argv):
    with_stats = "--no-stats" not in argv
    report = scan(with_stats)
    if "--json" in argv:
        print(json.dumps(report, indent=2))
    else:
        print(render_table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
