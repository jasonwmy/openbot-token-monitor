#!/usr/bin/env python3
"""OpenBot monitor: everything that can spend tokens or run in the background.

Collects OpenBot agents, routines, running sessions, local app servers and
model-call activity, then writes openbot-monitor.html + openbot-monitor.json
into ../data.

Prints a short alert list and exits 0.
"""
import glob
import json
import os
import re
import sqlite3
import subprocess
import time
import zipfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HOME = os.path.expanduser("~")
DATA = os.path.join(ROOT, "data")
os.makedirs(DATA, exist_ok=True)
DB = f"{HOME}/Library/Application Support/OpenBot/openbot.db"
HTML = os.path.join(DATA, "openbot-monitor.html")
JSON = os.path.join(DATA, "openbot-monitor.json")
PHIST = os.path.join(DATA, "process-history.json")
FSTATE = os.path.join(DATA, "files-state.json")


def load_config():
    """Reads config.json from the repo root (see config.example.json)."""
    try:
        return json.load(open(os.path.join(ROOT, "config.json")))
    except (OSError, ValueError):
        return {}


CFG = load_config()
WATCH_ROOTS = [os.path.expanduser(r) for r in CFG.get("watch_roots", ["~/OpenBot", "~/Projects"])]
WATCH_PREFIXES = tuple(WATCH_ROOTS)
SELF_AGENT = CFG.get("watch_agent_id", "")

# Local apps that can call a model. Each entry: {"path": ..., "depth": n,
# "start_argv": [...], "start_shell": ["...", ...]} — see config.example.json.
APP_CFG = CFG.get("apps", {})
APPS = {k: os.path.expanduser(v.get("path", "")) for k, v in APP_CFG.items()}
SKIP = {".venv", "node_modules", "site-packages", "__pycache__", ".git", "dist", "build",
        ".hf_cache"}
PROVIDER_RE = re.compile(r"https?://[A-Za-z0-9.\-]*(?:gpt-agent|zhi-api|openai|anthropic|deepseek|bigmodel|moonshot|siliconflow|dashscope)[A-Za-z0-9.\-]*")
KEY_RE = re.compile(r"\b([A-Z][A-Z0-9_]*_(?:API_KEY|KEY_TOKEN|TOKEN|KEY))\b")
SKIP_CMDS = re.compile(r"OpenBot\.app|opencode|mcp-server|cua-driver|chrome|Helper|Electron|Finder|browsermcp|opencode-pty|token-watch|openbot-watch|openbot_watch|monitor-watch|monitor_watch|monitor-server|monitor_server")


def q(sql, args=()):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def cache_dirs(root):
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP]
        if dirpath.count(os.sep) - root.count(os.sep) > 4:
            dirnames[:] = []
        if os.path.basename(dirpath) in ("llm_cache", ".llm_cache"):
            found.append(dirpath)
    return found


def scan_app(label, root):
    if not os.path.isdir(root):
        return None
    files, newest = 0, 0.0
    for d in cache_dirs(root):
        for name in os.listdir(d):
            files += 1
            newest = max(newest, os.path.getmtime(os.path.join(d, name)))
    providers, keys = set(), set()
    for c in glob.glob(os.path.join(root, "config*.py")) + glob.glob(os.path.join(root, ".env*")):
        try:
            text = open(c, errors="ignore").read()
        except OSError:
            continue
        providers |= {m.group(0).rstrip("/") for m in PROVIDER_RE.finditer(text)}
        keys |= set(KEY_RE.findall(text))
    mins = int((time.time() - newest) / 60) if newest else None
    return {"label": label, "root": root, "calls": files, "last_call_min": mins,
            "providers": sorted(providers), "keys": sorted(keys)}


def listening_ports():
    out = {}
    try:
        txt = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return out
    for line in txt.splitlines()[1:]:
        p = line.split()
        if len(p) > 8:
            try:
                out.setdefault(int(p[1]), []).append(p[8].replace("127.0.0.1:", ":").replace("*:", ":"))
            except ValueError:
                pass
    return out


def parse_etime(s):
    days = 0
    if "-" in s:
        days, s = s.split("-", 1)
        days = int(days)
    p = [int(x) for x in s.split(":")]
    secs = days * 86400
    if len(p) == 3:
        secs += p[0] * 3600 + p[1] * 60 + p[2]
    else:
        secs += p[0] * 60 + p[1]
    return secs


def load_phist():
    try:
        return json.load(open(PHIST))
    except (OSError, ValueError):
        return {"active": {}, "stopped": []}


def reconcile(cur, apps):
    """Track start/stop: move vanished pids from active to stopped history."""
    hist = load_phist()
    now = time.time()
    seen = set()
    for p in cur:
        key = f"{p['pid']}:{p['app']}"
        seen.add(key)
        a = hist["active"].get(key)
        if a:
            a["last_seen"] = now
        else:
            hist["active"][key] = {"pid": p["pid"], "app": p["app"],
                                   "started_epoch": now - p["etime_secs"],
                                   "first_seen": now, "last_seen": now,
                                   "command": p["command"]}
    for key, a in list(hist["active"].items()):
        if key not in seen:
            a["stopped_at"] = a["last_seen"]
            hist["stopped"].insert(0, a)
            del hist["active"][key]
    hist["stopped"] = hist["stopped"][:30]
    tmp = PHIST + ".tmp"
    json.dump(hist, open(tmp, "w"))
    os.replace(tmp, PHIST)
    # decorate current rows
    calls = {a["label"]: a["last_call_min"] for a in apps}
    for p in cur:
        key = f"{p['pid']}:{p['app']}"
        a = hist["active"].get(key) or {}
        p["started_epoch"] = a.get("started_epoch")
        last = calls.get(p["app"])
        p["spends"] = last is not None and last <= 60
    return hist


def processes():
    ports = listening_ports()
    try:
        ps = subprocess.run(["ps", "-Ao", "pid,etime,%cpu,command"],
                            capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return []
    rows = []
    cwds = {}
    try:
        # one bulk call: working directory of every process
        out = subprocess.run(["lsof", "-nP", "-d", "cwd", "-Fn"],
                             capture_output=True, text=True, timeout=20).stdout
        pid = None
        for line in out.splitlines():
            if line.startswith("p"):
                pid = line[1:]
            elif line.startswith("n") and pid:
                cwds[int(pid)] = line[1:]
    except Exception:
        pass
    for line in ps.splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        pid, etime, cpu, cmd = parts
        if SKIP_CMDS.search(cmd):
            continue
        if re.search(r"login -pflq|SCREEN -dmS", cmd):
            continue
        cwd = cwds.get(int(pid), "")
        root = next((r for r in APPS.values() if cwd.startswith(r)), "")
        if not root and not cwd.startswith(WATCH_PREFIXES):
            continue
        app = next((k for k, v in APPS.items() if v == root), cwd.rsplit("/", 1)[-1] or "?")
        rows.append({"pid": int(pid), "app": app, "etime": etime.strip(), "cpu": float(cpu),
                     "etime_secs": parse_etime(etime.strip()),
                     "command": cmd[:180], "port": ",".join(ports.get(int(pid), [])),
                     "cwd": cwd})
    return rows


def human_schedule(s):
    k = s.get("kind")
    if k == "hourly":
        return f"hourly at :{int(s.get('minute', 0)):02d}"
    if k in ("daily", "weekdays"):
        return f"{k} {s.get('time')}"
    if k == "weekly":
        return f"weekly day {s.get('weekday')} {s.get('time')}"
    if k == "monthly":
        return f"monthly day {s.get('day')} {s.get('time')}"
    if k == "interval":
        return f"every {s.get('amount')} {s.get('unit')}"
    if k == "once":
        return f"once {s.get('date')} {s.get('time')}"
    return k or "?"


# Files/folders to track: (label, root, max depth below root)
FILE_WATCH = [(k, v.get("path"), v.get("depth", 3)) for k, v in APP_CFG.items()] + [
    (x.get("label") or os.path.basename(os.path.expanduser(x.get("path", ""))),
     os.path.expanduser(x.get("path", "")), x.get("depth", 2))
    for x in CFG.get("extra_file_watch", [])]
FILE_SKIP = SKIP | {".runtime", "runs", "attachments", "Transfers", "generated", "Cache"}
FILE_CAP = 400
# Files page full-tree limits
TREE_MAX_DEPTH = 6
TREE_CHILD_CAP = 400
TREE_NODE_CAP = 8000


def fmt_size(n):
    if n is None:
        return "—"
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def scan_files():
    """Top files/folders created under watched roots, newest first. Marks
    items that appeared since the previous scan."""
    try:
        state = json.load(open(FSTATE))
    except (OSError, ValueError):
        state = {}
    seen = state.get("seen", {})
    first_run = not seen
    out = []
    for label, root, depth in FILE_WATCH:
        base = root.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [x for x in dirnames if x not in FILE_SKIP]
            if dirpath.count("/") - base >= depth:
                dirnames[:] = []
            for name in dirnames + filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path)
                    created = getattr(st, "st_birthtime", st.st_mtime)
                    out.append({"path": path, "label": label, "name": name,
                                "is_dir": os.path.isdir(path), "created": created,
                                "size": None if os.path.isdir(path) else st.st_size,
                                "new": (not first_run) and path not in seen})
                except OSError:
                    pass
    for e in out:
        seen[e["path"]] = e["created"]
    if len(seen) > 8000:
        keep = sorted(seen.items(), key=lambda kv: -kv[1])[:4000]
        seen = dict(keep)
    json.dump({"seen": seen, "checked": time.time()}, open(FSTATE, "w"))
    out.sort(key=lambda e: -e["created"])
    return out[:FILE_CAP]


def collect():
    now = datetime.now(timezone.utc)
    agents = q("""SELECT agent_id, json_extract(agent_json,'$.name') name, model,
                         json_extract(agent_json,'$.title') title FROM projection_agents""")
    usage = {r["agent_id"]: r for r in q("""
        SELECT agent_id,
          SUM(CASE WHEN occurred_at >= datetime('now','-1 day') THEN
              COALESCE(json_extract(tokens_json,'$.uncachedInput'),0)
              + COALESCE(json_extract(tokens_json,'$.output'),0) ELSE 0 END) tok_day,
          SUM(CASE WHEN occurred_at >= datetime('now','-1 hour') THEN
              COALESCE(json_extract(tokens_json,'$.uncachedInput'),0)
              + COALESCE(json_extract(tokens_json,'$.output'),0) ELSE 0 END) tok_hour,
          SUM(CASE WHEN occurred_at >= datetime('now','-1 day') THEN 1 ELSE 0 END) turns_day,
          MAX(occurred_at) last
        FROM agent_usage_records GROUP BY agent_id""")}
    for a in agents:
        u = usage.get(a["agent_id"], {})
        a.update(tok_day=int(u.get("tok_day") or 0), tok_hour=int(u.get("tok_hour") or 0),
                 turns_day=int(u.get("turns_day") or 0), last=u.get("last"))
        a["short"] = (a.get("name") or a["agent_id"][:8])

    routines = q("""
        SELECT r.routine_id, r.name, r.agent_id, r.active,
               json_extract(a.agent_json,'$.name') agent,
               t.schedule_json, t.next_run_at,
               (SELECT status FROM projection_routine_runs x WHERE x.routine_id=r.routine_id
                ORDER BY scheduled_for DESC LIMIT 1) last_status,
               (SELECT scheduled_for FROM projection_routine_runs x WHERE x.routine_id=r.routine_id
                ORDER BY scheduled_for DESC LIMIT 1) last_run
        FROM projection_agent_routines r
        LEFT JOIN projection_agents a USING(agent_id)
        LEFT JOIN projection_routine_triggers t ON t.routine_id=r.routine_id
        WHERE r.active=1 ORDER BY t.next_run_at""")
    for r in routines:
        try:
            r["schedule"] = human_schedule(json.loads(r["schedule_json"] or "{}"))
        except ValueError:
            r["schedule"] = "?"

    runs = q("""SELECT routine_name, agent_id, status, scheduled_for, error
                FROM projection_routine_runs ORDER BY scheduled_for DESC LIMIT 300""")
    # keep only today's and yesterday's runs (local time)
    day_now = now.astimezone().date()
    day_yes = day_now - timedelta(days=1)
    runs = [r for r in runs
            if _iso(r["scheduled_for"]) and _iso(r["scheduled_for"]).astimezone().date() in (day_now, day_yes)]
    # routines whose next run falls tomorrow (local time) — shown as upcoming
    day_tom = day_now + timedelta(days=1)
    tomorrow_tasks = []
    for r in routines:
        nxt = _iso(r.get("next_run_at"))
        if nxt and nxt.astimezone().date() == day_tom:
            tomorrow_tasks.append({"name": r["name"], "agent": r.get("agent") or "",
                                   "at": iso_local(r["next_run_at"])})
    tomorrow_tasks.sort(key=lambda x: x["at"])
    live_runs = q("""SELECT routine_name, agent_id, status FROM projection_routine_runs
                     WHERE status IN ('running','queued')""")

    apps = [x for x in (scan_app(k, v) for k, v in APPS.items()) if x]
    procs = processes()
    anames = {a["agent_id"].removeprefix("agent-"): a["short"] for a in agents}
    for p in procs:
        m = re.search(r"/OpenBot/Agents/agent-([0-9a-f-]{36})", p["cwd"])
        p["agent"] = anames.get(m.group(1), "") if m and p["app"] not in APPS else ""
        if p["agent"]:
            p["app"] = p["agent"]
    hist = reconcile(procs, apps)
    spending = sum(1 for p in procs if p["spends"])
    bots = sum(1 for p in procs if p.get("agent"))
    watch_next = None
    rows = q("""SELECT t.next_run_at FROM projection_routine_triggers t
                JOIN projection_agent_routines r ON r.routine_id = t.routine_id
                WHERE r.agent_id = ? AND r.name LIKE 'OpenBot watch%'
                ORDER BY t.next_run_at LIMIT 1""", (SELF_AGENT,))
    if rows:
        watch_next = rows[0]["next_run_at"]

    alerts = []
    live_apps = {p["app"] for p in procs if p.get("app")}
    for a in apps:
        if a["label"] not in live_apps:
            continue  # nothing live to stop → model calls / token spend alone never alarm
        if a["last_call_min"] is not None and a["last_call_min"] <= 10:
            alerts.append({"level": "hot", "text": f"{a['label']} is calling a model right now "
                                                  f"(last call {a['last_call_min']} min ago)"})
        elif a["last_call_min"] is not None and a["last_call_min"] <= 60:
            alerts.append({"level": "warm", "text": f"{a['label']} called a model {a['last_call_min']} min ago"})
    for a in agents:
        if a["tok_hour"] > 300_000:
            alerts.append({"level": "warm", "text": f"{a['short']} used {a['tok_hour']:,} tokens in the last hour"})
    for r in live_runs:
        alerts.append({"level": "info", "text": f"Routine '{r['routine_name']}' is {r['status']}"})
    for p in procs:
        if p["port"] and p["app"] in APPS:
            pass
    if spending or bots:
        alerts.append({"level": "info", "text": f"{spending} app(s) making model calls · "
                      f"{bots} agent bot(s) running now"})

    return {"generated": time.strftime("%Y-%m-%d %H:%M") + " " + tz_label(),
            "agents": agents, "routines": routines, "runs": runs,
            "tomorrow_tasks": tomorrow_tasks,
            "apps": apps, "procs": procs, "hist": hist, "alerts": alerts,
            "files": scan_files(), "watch_next": watch_next}


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


CSS = """
:root{--bg:#0b0e14; --card:#12161f; --card2:#161b26; --line:#1e2430; --line2:#28303f;
  --txt:#e8edf4; --dim:#8b94a7; --faint:#5b6472;
  --hot:#f85149; --warm:#e3b341; --ok:#3fb950; --info:#58a6ff; --violet:#bc8cff;
  --mono:'SF Mono','Cascadia Mono',Menlo,Consolas,monospace}
*{box-sizing:border-box}
html,body{margin:0}
body{background:radial-gradient(1200px 500px at 80% -200px, rgba(88,166,255,.07), transparent 60%),
  radial-gradient(900px 420px at 10% -160px, rgba(188,140,255,.05), transparent 60%), var(--bg);
  color:var(--txt);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1240px;margin:0 auto;padding:28px 28px 64px}
header.top{display:flex;flex-wrap:wrap;align-items:flex-end;justify-content:space-between;gap:14px;margin-bottom:20px}
.brand{display:flex;align-items:center;gap:12px}
h1{margin:0;font-size:22px;font-weight:800;letter-spacing:-.3px}
h1 small{display:block;font-size:12px;font-weight:500;color:var(--dim);letter-spacing:0;margin-top:2px}
.pulse{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--line);
  border-radius:99px;padding:7px 14px;font-size:12.5px;color:var(--dim)}
.pulse b{color:var(--txt);font-weight:600}
.dot{width:8px;height:8px;border-radius:50%;flex:none}
.dot.live{background:var(--ok);box-shadow:0 0 0 3px rgba(63,185,80,.18)}
.mono{font-family:var(--mono);font-size:12px}
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:16px}
.kpi{background:linear-gradient(180deg,var(--card2),var(--card));border:1px solid var(--line);border-radius:14px;padding:14px 16px 12px;position:relative;overflow:hidden}
.kpi .lbl{font-size:11px;font-weight:700;letter-spacing:.09em;text-transform:uppercase;color:var(--dim)}
.kpi .val{font-size:26px;font-weight:800;letter-spacing:-.5px;margin-top:6px;font-variant-numeric:tabular-nums}
.kpi .val .unit{font-size:14px;font-weight:700;color:var(--dim);margin-left:2px}
.kpi .sub{font-size:11.5px;color:var(--faint);margin-top:3px;font-variant-numeric:tabular-nums}
.kpi.hl{border-color:#233a5c}
.kpi.hl .val{background:linear-gradient(90deg,#79b8ff,#bc8cff);-webkit-background-clip:text;background-clip:text;color:transparent}
.kpi.warn .val{color:var(--warm)}
.kpi .bar{position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--line2)}
.kpi.hl .bar{background:linear-gradient(180deg,#58a6ff,#bc8cff)}
.kpi.warn .bar{background:var(--warm)}
.kpi.okk .bar{background:var(--ok)}
.alerts{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:12px;margin-bottom:24px}
.alert{border-radius:13px;padding:12px 14px;border:1px solid;display:flex;gap:10px;align-items:flex-start;font-size:13px;line-height:1.45}
.alert .ic{width:22px;height:22px;border-radius:7px;flex:none;display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:800;margin-top:1px}
.alert.warm{background:rgba(227,179,65,.08);border-color:rgba(227,179,65,.35);color:#ecd39a}
.alert.warm .ic{background:rgba(227,179,65,.16);color:var(--warm)}
.alert.hot{background:rgba(248,81,73,.09);border-color:rgba(248,81,73,.4);color:#ffb3ae}
.alert.hot .ic{background:rgba(248,81,73,.18);color:var(--hot)}
.alert.ok{background:rgba(63,185,80,.08);border-color:rgba(63,185,80,.35);color:#a3e0b1}
.alert.ok .ic{background:rgba(63,185,80,.16);color:var(--ok)}
.alert.info{background:rgba(88,166,255,.07);border-color:rgba(88,166,255,.3);color:#a9cdf3}
.alert.info .ic{background:rgba(88,166,255,.15);color:var(--info)}
.alert b{font-weight:700}
.duo{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px}
section{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden;margin-bottom:16px}
.duo section{margin-bottom:0}
h2{margin:0;padding:13px 18px;font-size:12px;text-transform:uppercase;letter-spacing:.1em;color:var(--dim);
  border-bottom:1px solid var(--line);display:flex;align-items:center;gap:9px;background:rgba(255,255,255,.015)}
h2 .hicon{width:20px;height:20px;border-radius:6px;display:inline-flex;align-items:center;justify-content:center;font-size:11px;flex:none}
h2 .count{margin-left:auto;font-family:var(--mono);font-size:11px;color:var(--faint);letter-spacing:0;text-transform:none}
h2 .hicon.a{background:rgba(88,166,255,.14);color:var(--info)}
h2 .hicon.p{background:rgba(188,140,255,.14);color:var(--violet)}
h2 .hicon.g{background:rgba(63,185,80,.14);color:var(--ok)}
h2 .hicon.r{background:rgba(227,179,65,.14);color:var(--warm)}
h2 .hicon.b{background:rgba(255,255,255,.07);color:var(--dim)}
.body{padding:14px 18px}
.spend{display:flex;flex-direction:column;gap:10px}
.spendrow{display:grid;grid-template-columns:170px 1fr 92px;gap:12px;align-items:center}
.spendrow .nm{font-weight:600;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.spendrow .nm small{display:block;font-weight:400;color:var(--faint);font-size:11px;font-family:var(--mono)}
.spendrow .nm.hot{color:#ffb3ae}
.spendrow .nm.warm{color:#ecd39a}
.track{height:14px;border-radius:7px;background:#0d1119;border:1px solid var(--line);position:relative;overflow:hidden}
.track i{position:absolute;left:0;top:0;bottom:0;border-radius:6px}
.track i.hot{background:linear-gradient(90deg,rgba(248,81,73,.85),rgba(248,81,73,.45))}
.track i.warm{background:linear-gradient(90deg,rgba(227,179,65,.85),rgba(227,179,65,.4))}
.track i.cool{background:linear-gradient(90deg,rgba(88,166,255,.75),rgba(88,166,255,.3))}
.track i.calm{background:linear-gradient(90deg,rgba(63,185,80,.7),rgba(63,185,80,.25))}
.spendrow .amt{text-align:right;font-family:var(--mono);font-size:13px;font-weight:700;font-variant-numeric:tabular-nums}
.spendrow .amt small{display:block;color:var(--faint);font-weight:400;font-size:10.5px}
.idle-agents{margin-top:12px;padding-top:12px;border-top:1px dashed var(--line2);display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.idle-agents .cap{font-size:11px;color:var(--faint);letter-spacing:.06em;text-transform:uppercase;margin-right:4px}
.chip{font-size:11.5px;color:var(--dim);background:#0d1119;border:1px solid var(--line);border-radius:99px;padding:2px 10px;font-family:var(--mono)}
.nextup{display:flex;flex-direction:column}
.nu{display:grid;grid-template-columns:14px 1fr auto;gap:12px;padding:10px 0;border-bottom:1px solid var(--line);align-items:baseline}
.nu:last-child{border-bottom:none}
.nu .rail{width:10px;height:10px;border-radius:50%;border:2px solid var(--line2);align-self:center;position:relative}
.nu.soon .rail{border-color:var(--info);background:rgba(88,166,255,.35)}
.nu .rt{font-weight:600;font-size:13.5px}
.nu .rt small{display:block;font-weight:400;color:var(--faint);font-size:11.5px;margin-top:1px}
.nu .when{text-align:right;font-family:var(--mono);font-size:12px;color:var(--dim);font-variant-numeric:tabular-nums}
.nu .when b{display:block;color:var(--txt);font-weight:700;font-size:12.5px}
.nu.soon .when b{color:var(--info)}
table{width:100%;border-collapse:collapse}
th{text-align:left;padding:9px 18px;font-size:10.5px;text-transform:uppercase;letter-spacing:.09em;color:var(--faint);
  border-bottom:1px solid var(--line);font-weight:700;white-space:nowrap}
td{padding:10px 18px;border-bottom:1px solid rgba(30,36,48,.6);vertical-align:top;font-size:13px}
tr:last-child td{border-bottom:none}
tbody tr:hover td{background:rgba(255,255,255,.015)}
td.num,th.num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums;font-size:12.5px}
td .nm{font-weight:650}
td .path,td .sub{color:var(--faint);font-size:11.5px;margin-top:2px;font-family:var(--mono);word-break:break-all}
.dimtxt{color:var(--dim)}
code{background:#0b0f14;border:1px solid var(--line);padding:2px 8px;border-radius:6px;font-size:11.5px;color:#79b8ff;font-family:var(--mono);white-space:nowrap}
.b{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:99px;font-size:11px;font-weight:700;border:1px solid;white-space:nowrap}
.b::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.b-ok{color:#7ee2a0;border-color:rgba(63,185,80,.4);background:rgba(63,185,80,.1)}
.b-warn{color:#ecd39a;border-color:rgba(227,179,65,.4);background:rgba(227,179,65,.1)}
.b-hot{color:#ffb3ae;border-color:rgba(248,81,73,.45);background:rgba(248,81,73,.12)}
.b-info{color:#a9cdf3;border-color:rgba(88,166,255,.4);background:rgba(88,166,255,.1)}
.b-dim{color:var(--dim);border-color:var(--line2);background:#0d1119}
.tokcell{min-width:130px}
.tokcell .v{font-family:var(--mono);font-weight:700;font-variant-numeric:tabular-nums;font-size:12.5px}
.tokcell .t{height:4px;border-radius:3px;background:#0d1119;margin-top:4px;overflow:hidden}
.tokcell .t i{display:block;height:100%;border-radius:3px}
.tokcell.hot .v{color:#ffb3ae}
.tokcell.hot .t i{background:var(--hot)}
.tokcell.warm .v{color:#ecd39a}
.tokcell.warm .t i{background:var(--warm)}
.tokcell.cool .t i{background:var(--info)}
td .err{color:#e0a07a;font-size:11.5px;margin-top:3px;max-width:520px;
  display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical;overflow:hidden}
.grouphead{padding:10px 18px 2px;color:var(--dim);font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase}
.btn{background:#21262d;color:var(--txt);border:1px solid var(--line2);border-radius:7px;padding:4px 14px;font-size:12px;cursor:pointer}
.btn:hover{background:#2d333b}
.btn.danger{color:#ffb3ae;border-color:rgba(248,81,73,.45)}
.btn.danger:hover{background:#3a1614}
.tabs{display:flex;gap:10px;margin-bottom:22px}
.tabs a{color:var(--txt);text-decoration:none;font-size:14px;font-weight:700;padding:10px 22px;border-radius:11px;
  border:1px solid var(--line2);background:var(--card2);transition:background .15s}
.tabs a:hover{background:#1d2432}
.tabs a.on{color:#fff;background:linear-gradient(135deg,#1f6feb,#58a6ff);border-color:#58a6ff;
  box-shadow:0 2px 14px rgba(88,166,255,.35)}
footer{display:flex;flex-wrap:wrap;gap:8px 20px;justify-content:space-between;color:var(--faint);font-size:11.5px;padding-top:6px}
@media (max-width:1080px){.kpis{grid-template-columns:repeat(3,1fr)}.duo{grid-template-columns:1fr}}
@media (max-width:900px){.wrap{padding:20px 16px 48px}.kpis{grid-template-columns:repeat(2,1fr)}
  .spendrow{grid-template-columns:120px 1fr 72px}.sec-scroll{overflow-x:auto}table{min-width:720px}}
details.fdetails>summary{list-style:none;cursor:pointer}
details.fdetails>summary::-webkit-details-marker{display:none}
details.fdetails>summary .srow{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
details.fdetails>summary:hover .nm,details.fdetails>summary:hover code{color:#fff}
.chev{display:inline-block;font-size:9px;color:var(--dim);transition:transform .15s}
details.fdetails[open] .chev{transform:rotate(90deg)}
.frow>td{vertical-align:top;padding-top:14px}
table.kids{margin:10px 0 4px;width:100%;border-collapse:collapse;background:var(--card2);border:1px solid var(--line)}
table.kids th{text-align:left;font-size:10px;letter-spacing:.08em;text-transform:uppercase;color:var(--dim);padding:6px 10px;border-bottom:1px solid var(--line)}
table.kids td{padding:5px 10px;border-top:1px solid var(--line);font-size:12px}
table.kids th.num,table.kids td.num{text-align:right}
table.kids .kname{font-weight:600}
table.kids .kpath{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;color:var(--dim)}
.btn-sm{padding:2px 10px;font-size:11px}
"""


def nav(active="", interactive=False):
    def link(href, label, key):
        cls = ' class="on"' if key == active else ""
        return f'<a href="{href}"{cls}>{label}</a>'
    refresh = ('<a href="#" onclick="location.reload();return false" '
               'style="margin-left:auto;background:#21262d;border:1px solid var(--line2)">'
               '&#10226; Refresh</a>') if interactive else ""
    return (f'<nav class="tabs">{link("/", "Monitor", "monitor")}'
            f'{link("/files", "Files &amp; folders", "files")}'
            f'{link("/saved", "Keys &amp; skills", "saved")}{refresh}</nav>')


def tz_label():
    off = -(time.altzone if (time.daylight and time.localtime().tm_isdst) else time.timezone) / 3600
    return f"GMT {'+' if off >= 0 else '-'}{abs(int(off))}"


def _iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def iso_local(s, fmt="%m-%d %H:%M"):
    dt = _iso(s)
    if dt is None:
        return str(s)[:16].replace("T", " ") if s else "—"
    return dt.astimezone().strftime(fmt)


def rel(s):
    dt = _iso(s)
    if dt is None:
        return ""
    m = int(max(0, (datetime.now(timezone.utc) - dt).total_seconds()) // 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m} min ago"
    if m < 1440:
        return f"{m // 60}h {m % 60:02d}m ago"
    return f"{m // 1440} days ago"


def in_rel(s):
    dt = _iso(s)
    if dt is None:
        return ""
    m = int(max(0, (dt - datetime.now(timezone.utc)).total_seconds()) // 60)
    if m < 60:
        return f"in {m} min" if m else "now"
    if m < 1440:
        return f"in {m // 60}h"
    return f"in {m // 1440}d"


def badge(txt, kind="ok"):
    if kind.startswith("b-"):
        kind = kind[2:]
    return f'<span class="b b-{kind}">{esc(txt)}</span>'


def script_tags(interactive):
    if not interactive:
        return ""
    return """<div id="flash" style="position:fixed;top:14px;right:14px;z-index:50;display:none;max-width:460px;background:#12161f;border:1px solid #28303f;border-radius:10px;padding:10px 14px;font-size:13px;box-shadow:0 6px 24px rgba(0,0,0,.5)"></div>
<script>
function flash(ok, msg){
  const f = document.getElementById('flash');
  f.style.display = 'block';
  f.style.color = ok ? '#7ee2a0' : '#ffb3ae';
  f.textContent = msg;
}
function act(kind, target, label){
  const verbs = {kill: 'Kill process ', start: 'Restart ', open: 'Open ',
                 delete: 'Move this file to Trash? (recoverable from Trash) — ',
                 delkey: 'Permanently delete this saved key copy (cannot be undone) — '};
  const msg = verbs[kind] + (label || target);
  if (!confirm(msg)) return;
  const body = kind === 'kill' ? {pid: target} : kind === 'start' ? {app: target} : {path: target};
  fetch('/api/' + kind, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})
    .then(r => r.json()).then(j => {
      flash(j.ok, j.ok ? ('\u2713 ' + (j.stopped ? j.stopped + ' (PID ' + (j.pid || target) + ') stopped at ' + (j.at || '') + ' \u2014 verified gone'
              : j.trashed ? 'Moved to Trash: ' + j.trashed
              : j.deleted ? 'Deleted key copy ' + j.deleted
              : j.started ? 'Started ' + j.started : 'Opened')) : ('\u2717 Failed: ' + (j.error || '?')));
      setTimeout(() => location.reload(), 1400);
    })
    .catch(e => flash(false, '\u2717 Failed: ' + e));
}
const PG = {};
function pgShow(id){
  const rows = document.querySelectorAll('#' + id + ' > tr');
  const per = 10, pages = Math.max(1, Math.ceil(rows.length / per));
  PG[id] = Math.min(Math.max(1, PG[id] || 1), pages);
  rows.forEach((tr, i) => { tr.style.display = (Math.floor(i / per) + 1) === PG[id] ? '' : 'none'; });
  const lbl = document.getElementById(id + '-lbl');
  if (lbl) lbl.textContent = 'Page ' + PG[id] + ' of ' + pages;
  const sel = document.getElementById(id + '-sel');
  if (sel) { sel.innerHTML = ''; for (let p = 1; p <= pages; p++) {
    const o = document.createElement('option'); o.value = p;
    o.textContent = 'Page ' + p + ' of ' + pages;
    if (p === PG[id]) o.selected = true; sel.appendChild(o); } }
}
function pg(id, d){ PG[id] = (PG[id] || 1) + d; pgShow(id); }
function pgSel(id, sel){ PG[id] = parseInt(sel.value, 10); pgShow(id); }
document.querySelectorAll('tbody[id]').forEach(t => pgShow(t.id));
let SQ_TIMER = null;
function liveSearch(){
  const q = document.getElementById('fileq').value.trim();
  const sec = document.getElementById('search');
  if (!q){ sec.style.display = 'none'; return; }
  fetch('/api/search?q=' + encodeURIComponent(q))
    .then(r => r.json()).then(j => {
      const tb = document.getElementById('search-t');
      const rs = j.results || [];
      tb.innerHTML = rs.length ? '' : '<tr><td colspan="5" class="dimtxt">No files matching that name.</td></tr>';
      rs.forEach(r => {
        const tr = document.createElement('tr');
        tr.innerHTML = '<td><span class="kname">' + r.n + '</span><div class="path">' + r.p + '</div></td>'
          + '<td>' + r.l + '</td><td class="num dimtxt">' + r.c + '</td><td class="num dimtxt">' + r.s + '</td>'
          + '<td><button class="btn btn-sm" data-open="' + r.p.replace(/"/g, '&quot;') + '">Open</button>'
          + '<button class="btn btn-sm danger" style="margin-left:6px" data-del="' + r.p.replace(/"/g, '&quot;') + '">Delete</button></td>';
        tb.appendChild(tr);
      });
      document.getElementById('search-count').textContent = j.q + ' · ' + rs.length + ' shown' + (j.total > 300 ? ' of ' + j.total + ' found' : '');
      sec.style.display = '';
      PG['search-t'] = 1; pgShow('search-t');
    }).catch(() => {});
}
document.addEventListener('input', e => {
  if (e.target.id !== 'fileq') return;
  clearTimeout(SQ_TIMER); SQ_TIMER = setTimeout(liveSearch, 250);
});
document.addEventListener('click', e => {
  const b = e.target.closest('button[data-open]');
  if (b) act('open', b.getAttribute('data-open'));
  const d = e.target.closest('button[data-del]');
  if (d) act('delete', d.getAttribute('data-del'));
});
if (document.getElementById('fileq') && document.getElementById('fileq').value.trim()) liveSearch();
function alias_name(path, old){
  const nn = prompt('Display name for:\\n' + old + '\\n\\nThe real file name and every link stay untouched — this saves a label only. Leave empty to remove the label.', '');
  if (nn === null) return;
  fetch('/api/setname', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path: path, name: nn})})
    .then(r => r.json()).then(j => {
      flash(j.ok, j.ok ? (j.name ? '\u2713 Display name saved: ' + j.name : '\u2713 Display name removed') : '\u2717 Failed: ' + (j.error || '?'));
      if (j.ok) setTimeout(() => location.reload(), 1000);
    })
    .catch(e => flash(false, '\u2717 Failed: ' + e));
}
function backup_export(){
  if (!confirm('Create a full backup zip? It includes all conversations, files and saved API keys — keep it private.')) return;
  flash(true, 'Creating backup — this can take a few minutes…');
  fetch('/api/export', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'})
    .then(r => r.json()).then(j => {
      if (!j.ok) { flash(false, '\u2717 Failed: ' + (j.error || '?')); return; }
      const a = document.getElementById('dl');
      a.href = '/api/export/download?file=' + encodeURIComponent(j.file);
      a.style.display = 'inline-block';
      a.textContent = 'Download backup (' + j.size_mb + ' MB)';
      flash(true, '\u2713 Backup ready: ' + j.file + ' · ' + j.size_mb + ' MB zipped in ' + j.seconds + 's');
    })
    .catch(e => flash(false, '\u2717 Failed: ' + e));
}
function backup_merge(input){
  const f = input.files[0]; if (!f) return;
  if (!confirm('Merge ' + f.name + ' into this PC?\\n\\nOnly new items are added — anything already on this PC is kept exactly as it is.')) { input.value=''; return; }
  flash(true, 'Merging backup — only new items are added, this can take a few minutes…');
  fetch('/api/import', {method:'POST', headers:{'Content-Type':'application/zip'}, body: f})
    .then(r => r.json()).then(j => {
      if (!j.ok) { flash(false, '\u2717 Failed: ' + (j.error || '?')); input.value=''; return; }
      const rows = j.db ? Object.values(j.db.added || {}).reduce((a,b) => a+b, 0) : 0;
      const notes = ((j.db && j.db.warnings ? j.db.warnings.length : 0) + (j.warnings || []).length);
      flash(true, '\u2713 Merged in ' + j.seconds + 's — added ' + rows + ' data rows (chats, agents, routines), '
        + j.files_added + ' new files, ' + j.keys_added + ' new keys. Existing items untouched.'
        + (notes ? ' (' + notes + ' skipped items, e.g. different schema or machine-local data)' : '')
        + (j.db_new_copy ? ' Database was new here — copied in whole.' : ''));
      input.value='';
    })
    .catch(e => flash(false, '\u2717 Failed: ' + e));
}
</script>"""


def tok(n):
    return f"{n/1e6:.2f}M" if n >= 1e6 else f"{n/1e3:.0f}k" if n >= 1e3 else str(n)


def fmt_ts(epoch):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch else "—"


def file_search(needle):
    """Every file whose name contains needle under the watched roots, newest
    first (max 300). Returns JSON-ready rows with pre-escaped HTML fields."""
    needle = (needle or "").strip().lower()
    if not needle:
        return [], 0
    found = []
    for label, root, _depth in FILE_WATCH:
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [x for x in dirnames if x not in FILE_SKIP]
            if dirpath.count("/") - base_depth >= TREE_MAX_DEPTH:
                dirnames[:] = []
            for name in filenames:
                if needle in name.lower():
                    p = os.path.join(dirpath, name)
                    try:
                        st = os.stat(p)
                        found.append({"path": p, "name": name, "label": label,
                                      "created": getattr(st, "st_birthtime", st.st_mtime),
                                      "size": st.st_size})
                    except OSError:
                        pass
    found.sort(key=lambda x: -x["created"])
    rows = [{"n": esc(r["name"]), "p": esc(r["path"].replace(HOME, "~")),
             "l": badge(r["label"], "b-info" if r["label"] == "Shared" else "b-dim"),
             "c": fmt_ts(r["created"]), "s": fmt_size(r["size"])}
            for r in found[:300]]
    return rows, len(found)


def act_kill(pid, interactive):
    if not interactive:
        return f"<code>kill {pid}</code>"
    return f'<button class="btn danger" onclick="act(\'kill\',{pid})">Kill</button>'


def act_start(app, interactive):
    if not interactive:
        return "—"
    if app not in APPS:
        return '<span class="dimtxt">transient</span>'
    return f'<button class="btn" onclick="act(\'start\',\'{esc(app)}\')">Retry</button>'


FILENAMES_JSON = os.path.join(DATA, "file-names.json")


def load_display_names():
    """User-given display names (aliases) for files, keyed by full path.
    Purely cosmetic: the real file name and every link stay untouched."""
    try:
        return json.load(open(FILENAMES_JSON))
    except (OSError, ValueError):
        return {}


def save_display_name(path, name):
    names = load_display_names()
    path = os.path.realpath(os.path.expanduser(path))
    if name:
        names[path] = str(name)[:120]
    else:
        names.pop(path, None)
    tmp = FILENAMES_JSON + ".tmp"
    json.dump(names, open(tmp, "w"))
    os.replace(tmp, FILENAMES_JSON)
    return path


def render_files(d, interactive=False, search=""):
    def fmt_ts(epoch):
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch else "—"

    def open_btn(path, small=False):
        if not interactive:
            return f"<code>open {esc(path.replace(HOME, '~'))}</code>"
        jp = esc(path).replace("'", "\\'")
        cls = "btn btn-sm" if small else "btn"
        return f'<button class="{cls}" onclick="act(\'open\',\'{jp}\')">Open</button>'

    def del_btn(path):
        if not interactive:
            return ""
        jp = esc(path).replace("'", "\\'")
        return f'<button class="btn btn-sm danger" onclick="act(\'delete\',\'{jp}\')" style="margin-left:6px">Delete</button>'

    def dir_stats(path):
        """(item count, direct file bytes) for a folder, skipping FILE_SKIP names."""
        try:
            names = [n for n in os.listdir(path) if n not in FILE_SKIP]
        except OSError:
            return 0, None
        gsz = 0
        for n in names:
            sp = os.path.join(path, n)
            try:
                if os.path.isfile(sp):
                    gsz += os.stat(sp).st_size
            except OSError:
                pass
        return len(names), gsz

    files = d.get("files", [])
    new_paths = {e["path"] for e in files if e["new"]}
    aliases = load_display_names()

    def alias_cell(path, name):
        """Second column: the user's display name for the file — click to edit
        (a label only; the real file name and every link stay untouched)."""
        alias = aliases.get(path)
        if not interactive:
            return f'<span class="dimtxt">{esc(alias)}</span>' if alias else '<span class="dimtxt">—</span>'
        jp = esc(path).replace("'", "\\'")
        cur = esc(name).replace("'", "\\'")
        label = esc(alias) if alias else '<span style="color:#58a6ff">add ✎</span>'
        return (f'<span class="kname" style="cursor:pointer" '
                f'title="Click to give this file a clearer display name (label only)" '
                f'onclick="alias_name(\'{jp}\',\'{cur}\')">{label}</span>')
    stats = {"dirs": 0, "files": 0, "new": 0, "nodes": 0}
    KID_HEAD = ('<table class="kids"><thead><tr><th>Name</th>'
                '<th class="num">Created</th>'
                '<th class="num">Size</th><th></th></tr></thead><tbody>')

    search = (search or "").strip()
    search_box = (f'<div style="display:flex;gap:8px;margin-bottom:16px">'
                  f'<input type="search" id="fileq" value="{esc(search)}" '
                  f'placeholder="Search file names across watched folders — results appear as you type…" '
                  f'style="flex:1;padding:9px 14px;border-radius:9px;border:1px solid #28303f;'
                  f'background:#0d1119;color:#e8edf4;font-size:13.5px"></div>')


    def rows_for(path, depth):
        if depth > TREE_MAX_DEPTH:
            return '<tr><td colspan="5" class="dimtxt">Deeper folders not expanded (depth limit).</td></tr>'
        if stats["nodes"] >= TREE_NODE_CAP:
            return '<tr><td colspan="5" class="dimtxt">Monitor item limit reached — use Open to browse further in Finder.</td></tr>'
        try:
            names = sorted(os.listdir(path))
        except OSError:
            return '<tr><td colspan="5" class="dimtxt">Cannot read folder.</td></tr>'
        kids = []
        for name in names:
            if name in FILE_SKIP:
                continue
            p = os.path.join(path, name)
            try:
                st = os.stat(p)
                k = {"path": p, "name": name, "is_dir": os.path.isdir(p),
                     "created": getattr(st, "st_birthtime", st.st_mtime),
                     "size": None if os.path.isdir(p) else st.st_size}
                if k["is_dir"]:
                    k["n_items"], k["gsz"] = dir_stats(p)
                kids.append(k)
            except OSError:
                pass
        kids.sort(key=lambda k: -k["created"])
        rows, shown = "", 0
        for k in kids:
            if shown >= TREE_CHILD_CAP:
                rows += f'<tr><td colspan="5" class="dimtxt">+{len(kids) - shown} more not shown (per-folder limit).</td></tr>'
                break
            if stats["nodes"] >= TREE_NODE_CAP:
                rows += '<tr><td colspan="4" class="dimtxt">Monitor item limit reached.</td></tr>'
                break
            stats["nodes"] += 1
            shown += 1
            new = ('<span class="b b-info">new</span>' if k["path"] in new_paths else "")
            if new:
                stats["new"] += 1
            if k["is_dir"]:
                stats["dirs"] += 1
                sub = rows_for(k["path"], depth + 1)
                rows += (f'<tr class="frow"><td><details class="fdetails"><summary>'
                         f'<span class="srow"><span class="chev">▶</span>'
                         f'<span class="kname">{esc(k["name"])}</span>'
                         f'<span class="b b-dim">folder · {k["n_items"]} items</span> {new}</span></summary>'
                         f'{KID_HEAD}{sub}</tbody></table></details></td>'
                         f'<td class="num dimtxt">{fmt_ts(k["created"])}</td>'
                         f'<td class="num dimtxt">{fmt_size(k["gsz"])}</td>'
                         f'<td>{open_btn(k["path"], small=True)}</td></tr>')
            else:
                stats["files"] += 1
                rows += (f'<tr><td><span class="kname">{esc(k["name"])}</span> {new}</td>'
                         f'<td class="num dimtxt">{fmt_ts(k["created"])}</td>'
                         f'<td class="num dimtxt">{fmt_size(k["size"])}</td>'
                         f'<td>{open_btn(k["path"], small=True)}{del_btn(k["path"])}</td></tr>')
        if not rows:
            rows = '<tr><td colspan="5" class="dimtxt">Empty folder (or contents skipped by the monitor).</td></tr>'
        return rows

    def scan_by_ext(exts, dedupe=True):
        """Every file ending in exts under the watched roots, newest first.
        dedupe keeps only the newest copy of each file name (for launchers)."""
        found = []
        for label, root, _d in FILE_WATCH:
            if not os.path.isdir(root):
                continue
            base = root.rstrip("/").count("/")
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [x for x in dirnames if x not in FILE_SKIP]
                if dirpath.count("/") - base >= TREE_MAX_DEPTH:
                    dirnames[:] = []
                for name in filenames:
                    if name.lower().endswith(exts):
                        fpath = os.path.join(dirpath, name)
                        try:
                            st = os.stat(fpath)
                            found.append({"path": fpath, "name": name, "label": label,
                                          "created": getattr(st, "st_birthtime", st.st_mtime),
                                          "size": st.st_size})
                        except OSError:
                            pass
        found.sort(key=lambda x: -x["created"])
        if dedupe:
            latest = {}
            for x in found:
                latest.setdefault(x["name"].lower(), x)
            return list(latest.values())[:200]
        return found[:200]

    run_rows = ""
    run_list = scan_by_ext((".command", ".bat"))
    for r in run_list:
        if not interactive:
            btn = f"<code>open {esc(r['path'].replace(HOME, '~'))}</code>"
        else:
            jp = esc(r["path"]).replace("'", "\\'")
            btn = f'<button class="btn btn-sm" onclick="act(\'open\',\'{jp}\')">Run</button>'
        new = '<span class="b b-info">new</span>' if r["path"] in new_paths else ""
        run_rows += (f'<tr><td>{alias_cell(r["path"], r["name"])}</td>'
                     f'<td><span class="kname">{esc(r["name"])}</span> {new}'
                     f'<div class="path">{esc(r["path"].replace(HOME, "~"))}</div></td>'
                     f'<td>{badge(r["label"], "b-info" if r["label"] == "Shared" else "b-dim")}</td>'
                     f'<td class="num dimtxt">{fmt_ts(r["created"])}</td>'
                     f'<td class="num dimtxt">{fmt_size(r["size"])}</td>'
                     f'<td>{btn}{del_btn(r["path"])}</td></tr>')
    if not run_rows:
        run_rows = '<tr><td colspan="6" class="dimtxt">No .command or .bat files in the watched folders.</td></tr>'

    html_rows = ""
    html_list = scan_by_ext((".html", ".htm"), dedupe=False)
    for r in html_list:
        if not interactive:
            btn = f"<code>open {esc(r['path'].replace(HOME, '~'))}</code>"
        else:
            jp = esc(r["path"]).replace("'", "\\'")
            btn = f'<button class="btn btn-sm" onclick="act(\'open\',\'{jp}\')">Open</button>'
        new = '<span class="b b-info">new</span>' if r["path"] in new_paths else ""
        html_rows += (f'<tr><td>{alias_cell(r["path"], r["name"])}</td>'
                      f'<td><span class="kname">{esc(r["name"])}</span> {new}'
                      f'<div class="path">{esc(r["path"].replace(HOME, "~"))}</div></td>'
                      f'<td>{badge(r["label"], "b-info" if r["label"] == "Shared" else "b-dim")}</td>'
                      f'<td class="num dimtxt">{fmt_ts(r["created"])}</td>'
                      f'<td class="num dimtxt">{fmt_size(r["size"])}</td>'
                      f'<td>{btn}{del_btn(r["path"])}</td></tr>')
    if not html_rows:
        html_rows = '<tr><td colspan="6" class="dimtxt">No .html files in the watched folders.</td></tr>'

    docs_rows = ""
    docs_list = scan_by_ext((".xlsx", ".xls", ".csv", ".docx"), dedupe=False)
    for r in docs_list:
        if not interactive:
            btn = f"<code>open {esc(r['path'].replace(HOME, '~'))}</code>"
        else:
            jp = esc(r["path"]).replace("'", "\\'")
            btn = f'<button class="btn btn-sm" onclick="act(\'open\',\'{jp}\')">Open</button>'
        new = '<span class="b b-info">new</span>' if r["path"] in new_paths else ""
        docs_rows += (f'<tr><td><span class="kname">{esc(r["name"])}</span> {new}'
                      f'<div class="path">{esc(r["path"].replace(HOME, "~"))}</div></td>'
                      f'<td>{badge(r["label"], "b-info" if r["label"] == "Shared" else "b-dim")}</td>'
                      f'<td class="num dimtxt">{fmt_ts(r["created"])}</td>'
                      f'<td class="num dimtxt">{fmt_size(r["size"])}</td>'
                      f'<td>{btn}{del_btn(r["path"])}</td></tr>')
    if not docs_rows:
        docs_rows = '<tr><td colspan="6" class="dimtxt">No Excel, CSV or Word files in the watched folders.</td></tr>'

    folder_list = [(label, root, _depth) for label, root, _depth in FILE_WATCH
                   if os.path.isdir(root)]
    rows = ""
    for label, root, _depth in folder_list:
        stats["dirs"] += 1
        stats["nodes"] += 1
        try:
            st_root = os.stat(root)
            created = getattr(st_root, "st_birthtime", st_root.st_mtime)
        except OSError:
            created = None
        n_items, gsz = dir_stats(root)
        new = ('<span class="b b-info">new</span>' if root in new_paths else "")
        sub = rows_for(root, 1)
        rows += (f'<tr class="frow"><td><details class="fdetails"><summary>'
                 f'<span class="srow"><span class="chev">▶</span>'
                 f'<span class="nm">{esc(os.path.basename(root))}</span>'
                 f'<span class="b b-dim">watched root · {n_items} items</span> {new}</span>'
                 f'<div class="path">{esc(root.replace(HOME, "~"))}</div></summary>'
                 f'{KID_HEAD}{sub}</tbody></table></details></td>'
                 f'<td>{badge(label, "b-info" if label == "Shared" else "b-dim")}</td>'
                 f'<td class="num">{fmt_ts(created)}</td>'
                 f'<td class="num dimtxt">{fmt_size(gsz)}</td>'
                 f'<td>{open_btn(root)}</td></tr>')
    if not rows:
        rows = '<tr><td colspan="5" class="dimtxt">Watched folders not found.</td></tr>'

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenBot Monitor · Files &amp; folders</title>
<style>{CSS}</style></head>
<body><div class="wrap">
{nav("files", interactive)}
<header class="top">
  <div class="brand"><h1>Files &amp; folders
    <small>everything inside the watched app and agent folders</small></h1></div>
</header>
{search_box}
<section id="commands"><h2><span class="hicon r">▶</span> Runnable commands <span class="count">{len(run_list)} files · Run launches them</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Name</th><th>File</th><th>Location</th><th class="num">Created</th><th class="num">Size</th><th>Action</th></tr></thead>
<tbody id="run-t">{run_rows}</tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('run-t',-1)">&#8249; Prev</button><select id="run-t-sel" onchange="pgSel('run-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('run-t',1)">Next &#8250;</button></div></div></section>
<section id="html"><h2><span class="hicon a">◈</span> HTML pages <span class="count">{len(html_list)} files · Open shows them in your browser</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Name</th><th>File</th><th>Location</th><th class="num">Created</th><th class="num">Size</th><th>Action</th></tr></thead>
<tbody id="html-t">{html_rows}</tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('html-t',-1)">&#8249; Prev</button><select id="html-t-sel" onchange="pgSel('html-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('html-t',1)">Next &#8250;</button></div></div></section>
<section id="docs"><h2><span class="hicon g">▤</span> Documents <span class="count">{len(docs_list)} Excel · CSV · Word files</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>File</th><th>Location</th><th class="num">Created</th><th class="num">Size</th><th>Action</th></tr></thead>
<tbody id="docs-t">{docs_rows}</tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('docs-t',-1)">&#8249; Prev</button><select id="docs-t-sel" onchange="pgSel('docs-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('docs-t',1)">Next &#8250;</button></div></div></section>
<section id="folders"><h2><span class="hicon b">⌘</span> OpenBot Folders <span class="count">{stats['new']} new · {stats['dirs']} folders · {stats['files']} files</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Folder</th><th>Location</th><th class="num">Created</th><th class="num">Size</th><th>Action</th></tr></thead>
<tbody id="folders-t">{rows}</tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('folders-t',-1)">&#8249; Prev</button><select id="folders-t-sel" onchange="pgSel('folders-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('folders-t',1)">Next &#8250;</button></div></div></section>
<section id="search" style="display:none"><h2><span class="hicon a">🔍</span> Search results <span class="count" id="search-count"></span></h2>
<div class="sec-scroll">
<table><thead><tr><th>File</th><th>Location</th><th class="num">Created</th><th class="num">Size</th><th>Action</th></tr></thead>
<tbody id="search-t"></tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('search-t',-1)">&#8249; Prev</button><select id="search-t-sel" onchange="pgSel('search-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('search-t',1)">Next &#8250;</button></div></div></section>
<footer>
  <span>Open opens the folder in Finder (or the file in its default app); only paths under your configured watch roots are allowed.</span>
  <span>All times {tz_label()} · this run {esc(d['generated'])}</span>
</footer>
</div>{script_tags(interactive)}</body></html>"""


VAULT_DIR = f"{HOME}/Library/Application Support/OpenBot/agent-api-keys/.vault"
SKILLS_DIR = f"{HOME}/Library/Application Support/OpenBot/local-skills"
PROVIDERS_JSON = f"{HOME}/Library/Application Support/OpenBot/openbot-custom-providers-v1.json"


def skill_meta(md_text):
    """Human title and description from a SKILL.md frontmatter block."""
    title, desc = "", ""
    lines = md_text.splitlines()
    if lines and lines[0].strip() == "---":
        i = 1
        while i < len(lines) and lines[i].strip() != "---":
            m = re.match(r"^(name|title|description):\s*(.*)$", lines[i])
            if m:
                key, val = m.group(1), m.group(2).strip()
                if key == "description" and val in (">", ">-", "|", "|-", ""):
                    buf = []
                    j = i + 1
                    while j < len(lines) and lines[j][:1] in (" ", "\t"):
                        buf.append(lines[j].strip())
                        j += 1
                    desc = " ".join(buf)
                    i = j - 1
                elif key in ("name", "title") and not title:
                    title = val
                elif key == "description" and not desc:
                    desc = val
            i += 1
    return title, desc


def scan_inventory():
    """Saved key names, custom providers, and skills. Names only, never values.
    Keys are grouped by name, with every vault copy listed per name."""
    names = {}
    try:
        names = {r["agent_id"]: (r.get("name") or "") for r in q(
            "SELECT agent_id, json_extract(agent_json,'$.name') name FROM projection_agents")}
    except Exception:
        pass
    copies = {}
    if os.path.isdir(VAULT_DIR):
        for agent in sorted(os.listdir(VAULT_DIR)):
            d = os.path.join(VAULT_DIR, agent)
            if agent.startswith("."):
                continue
            if not os.path.isdir(d):
                continue
            for name in sorted(os.listdir(d)):
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    where = names.get(agent) or agent[:13] + "…"
                    copies.setdefault(name, []).append(
                        {"where": f"agent vault · {where}", "agent": agent,
                         "path": p, "mtime": os.path.getmtime(p)})
        for name in sorted(os.listdir(VAULT_DIR)):
            p = os.path.join(VAULT_DIR, name)
            if os.path.isfile(p) and not name.startswith("."):
                copies.setdefault(name, []).insert(0,
                    {"where": "shared vault root", "agent": "",
                     "path": p, "mtime": os.path.getmtime(p)})
    keys = [{"name": k, "copies": v, "n": len(v),
             "newest": max(c["mtime"] for c in v)}
            for k, v in sorted(copies.items())]
    keys.sort(key=lambda x: -x["newest"])
    provs = []
    try:
        data = json.load(open(PROVIDERS_JSON))
        for p in data.get("providers", []):
            provs.append({"name": p.get("name") or p.get("id"), "url": p.get("baseUrl", ""),
                          "models": len(p.get("models", []))})
    except (OSError, ValueError):
        pass
    skills = []
    if os.path.isdir(SKILLS_DIR):
        for s in sorted(os.listdir(SKILLS_DIR)):
            p = os.path.join(SKILLS_DIR, s)
            if os.path.isdir(p) and not s.startswith("."):
                title, desc = "", ""
                versions = []
                for v in os.listdir(p):
                    b = os.path.join(p, v, "bundle.zip")
                    if os.path.isfile(b):
                        try:
                            versions.append((int(v), b))
                        except ValueError:
                            pass
                if versions:
                    versions.sort()
                    try:
                        with zipfile.ZipFile(versions[-1][1]) as z:
                            md = next((n for n in z.namelist() if n.lower() == "skill.md"), None)
                            if md:
                                title, desc = skill_meta(z.read(md).decode("utf-8", "replace"))
                    except (OSError, RuntimeError, zipfile.BadZipFile):
                        pass
                skills.append({"name": s, "title": title or s, "desc": desc,
                               "mtime": os.path.getmtime(p)})
    return {"keys": keys, "providers": provs, "skills": skills}


def render_inventory(d, interactive=False):
    inv = scan_inventory()

    def del_btn(path, label):
        if not interactive:
            return '<span class="dimtxt">delete on the live dashboard</span>'
        jp = esc(path).replace("'", "\\'")
        return f'<button class="btn danger btn-sm" onclick="act(\'delkey\',\'{jp}\',\'{esc(label).replace("'", "\\'")}\')">Delete</button>'

    n_copies = sum(k["n"] for k in inv["keys"])
    key_rows = ""
    for k in inv["keys"]:
        crows = ""
        for c in k["copies"]:
            crows += (f'<tr><td>{badge("value hidden", "b-dim")}</td>'
                      f'<td><span class="kname">{esc(c["where"])}</span>'
                      f'<div class="kpath">{esc(c["path"].replace(HOME, "~"))}</div></td>'
                      f'<td class="num dimtxt">{fmt_ts(c["mtime"])}</td>'
                      f'<td>{del_btn(c["path"], c["where"])}</td></tr>')
        dup = ('<span class="b b-warn">duplicated</span>' if k["n"] > 1 else "")
        key_rows += (
            f'<tr class="frow"><td><details class="fdetails"><summary>'
            f'<span class="srow"><span class="chev">▶</span><code>{esc(k["name"])}</code>'
            f'<span class="b {"b-warn" if k["n"] > 1 else "b-ok"}">{k["n"]} cop{"ies" if k["n"] != 1 else "y"}</span> {dup}</span></summary>'
            f'<table class="kids"><thead><tr><th>Value</th><th>Saved in</th>'
            f'<th class="num">Updated</th><th></th></tr></thead>'
            f'<tbody>{crows}</tbody></table></details></td>'
            f'<td class="num dimtxt">{k["n"]}</td>'
            f'<td class="num">{fmt_ts(k["newest"])}</td>'
            f'<td>{badge("value hidden", "b-dim")}</td></tr>')
    if not key_rows:
        key_rows = '<tr><td colspan="4" class="dimtxt">No saved keys.</td></tr>'
    prov_rows = "".join(
        f'<tr><td><span class="nm">{esc(p["name"])}</span><div class="path">{esc(p["url"])}</div></td>'
        f'<td class="num">{p["models"]}</td><td class="dimtxt">OpenBot custom provider</td></tr>'
        for p in inv["providers"]) or '<tr><td colspan="3" class="dimtxt">No custom providers.</td></tr>'
    skill_rows = "".join(
        f'<tr><td><span class="nm">{esc(s["title"])}</span><div class="path">{esc(s["name"])}</div>'
        + (f'<div class="dimtxt" style="margin-top:4px;max-width:680px">{esc(s["desc"])}</div>'
           if s.get("desc") else "")
        + f'</td><td class="num dimtxt">{fmt_ts(s["mtime"])}</td><td class="dimtxt">local skill</td></tr>'
        for s in inv["skills"]) or '<tr><td colspan="3" class="dimtxt">No local skills.</td></tr>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenBot Monitor · Keys &amp; skills</title>
<style>{CSS}</style></head>
<body><div class="wrap">
{nav("saved", interactive)}
<header class="top">
  <div class="brand"><h1>Saved keys, providers &amp; skills
    <small>what this machine's agents have stored · names only, secret values are never shown</small></h1></div>
</header>
<section><h2><span class="hicon r">🔑</span> Saved API keys <span class="count">{len(inv['keys'])} names · {n_copies} copies · expand to see every vault copy</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Key name</th><th class="num">Copies</th><th class="num">Last updated</th><th>Value</th></tr></thead>
<tbody>{key_rows}</tbody></table></div></section>
<section><h2><span class="hicon a">⇄</span> Custom model providers <span class="count">{len(inv['providers'])}</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Provider</th><th class="num">Models</th><th>Kind</th></tr></thead>
<tbody>{prov_rows}</tbody></table></div></section>
<section><h2><span class="hicon g">✦</span> Local skills <span class="count">{len(inv['skills'])}</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Skill</th><th class="num">Updated</th><th>Kind</th></tr></thead>
<tbody>{skill_rows}</tbody></table></div></section>
<footer>
  <span>Key names only — values stay in the OpenBot vault and are never rendered here. Delete removes that one copy from that vault (confirm first, cannot be undone).</span>
  <span>All times {tz_label()} · this run {esc(d['generated'])}</span>
</footer>
</div>{script_tags(interactive)}</body></html>"""


def render(d, interactive=False):
    # ---- header stats
    agents = sorted(d["agents"], key=lambda a: -a["tok_day"])
    tot_day = sum(a["tok_day"] for a in agents)
    tot_hour = sum(a["tok_hour"] for a in agents)
    burning = sum(1 for a in agents if a["tok_hour"] > 0)
    procs = d["procs"]
    n_spend = sum(1 for p in procs if p["spends"])
    n_bots = sum(1 for p in procs if p.get("agent") and not p["spends"])
    calls_total = sum(a["calls"] for a in d["apps"])
    last_call = min((a["last_call_min"] for a in d["apps"] if a["last_call_min"] is not None), default=None)
    nxt = min((r for r in d["routines"] if r.get("next_run_at")),
              key=lambda r: r["next_run_at"], default=None)
    failed = sum(1 for r in d["runs"] if r["status"] == "failed")

    def kpi(cls, lbl, val, unit, sub):
        u = f'<span class="unit">{unit}</span>' if unit else ""
        return (f'<div class="kpi {cls}"><span class="bar"></span><div class="lbl">{lbl}</div>'
                f'<div class="val">{val}{u}</div><div class="sub">{sub}</div></div>')

    if nxt:
        m = in_rel(nxt["next_run_at"])
        kpi5 = kpi("", "Next routine in", (m.split()[1] if "in" in m else "now"),
                   ("min" if "min" in m else ""), f"{esc(nxt['name'][:34])} · {iso_local(nxt['next_run_at'], '%H:%M')}")
    else:
        kpi5 = kpi("", "Next routine in", "—", "", "no scheduled runs")

    kpis_html = "".join([
        kpi("hl", "Tokens · 24h", tok(tot_day), "M" if tot_day >= 1e6 else "k",
            f"{tot_day:,} exact · {sum(1 for a in agents if a['tok_day']>0)} active agents"),
        kpi("warn" if tot_hour > 0 else "", "Tokens · last hour", tok(tot_hour),
            "M" if tot_hour >= 1e6 else "k", f"{tot_hour:,} exact · {burning} agents burning"),
        kpi("okk" if n_spend + n_bots else "", "Processes active", str(n_spend + n_bots), "",
            f"{n_spend} making model calls · {n_bots} agent bots · {len(procs)} total on Mac"),
        kpi("", "Model calls · apps", str(calls_total), "",
            f"last call {last_call} min ago" if last_call is not None else "no calls logged"),
        kpi5,
    ])

    # ---- alerts
    parts = {"hot": "▲", "warm": "▲", "ok": "✓", "info": "i"}
    alert_html = "".join(
        f'<div class="alert {esc(a["level"])}"><span class="ic">{parts.get(a["level"], "i")}</span>'
        f'<span>{esc(a["text"])}</span></div>'
        for a in d["alerts"]) or '<div class="alert ok"><span class="ic">✓</span><span>Nothing is spending tokens right now.</span></div>'

    # ---- spend by agent
    spend_html, idle_chips = [], []
    top = max((a["tok_day"] for a in agents), default=0) or 1
    for a in agents:
        if a["tok_day"] <= 0:
            idle_chips.append(f'<span class="chip">{esc(a["short"])}</span>')
            continue
        cls = "hot" if a["tok_hour"] > 300_000 else "warm" if a["tok_hour"] > 0 else \
              "cool" if a["tok_day"] > 1_000_000 else "calm"
        nmcls = f" {cls}" if cls in ("hot", "warm") else ""
        sub = f"{a['tok_day']/top*100:.1f}% · {tok(a['tok_hour'])} last hr" if a["tok_hour"] else \
              f"{a['tok_day']/top*100:.1f}% · idle {rel(a['last']).replace(' ago','')}"
        spend_html.append(
            f'<div class="spendrow"><div class="nm{nmcls}">{esc(a["short"])}<small>{esc(a["model"] or "")}</small></div>'
            f'<div class="track"><i class="{cls}" style="width:{a["tok_day"]/top*100:.1f}%"></i></div>'
            f'<div class="amt">{tok(a["tok_day"])}<small>{sub}</small></div></div>')
    chips = f'<div class="idle-agents"><span class="cap">Idle 24h:</span>{"".join(idle_chips)}</div>' if idle_chips else ""

    # ---- next up timeline
    nu_html = "".join(
        f'<div class="nu{" soon" if in_rel(r["next_run_at"]) and "min" in in_rel(r["next_run_at"]) else ""}">'
        f'<span class="rail"></span><div class="rt">{esc(r["name"][:60])}'
        f'<small>{esc(r["agent"] or r["agent_id"][:8])} · {esc(r["schedule"])}</small></div>'
        f'<div class="when"><b>{esc(in_rel(r["next_run_at"]))}</b>{iso_local(r["next_run_at"])}</div></div>'
        for r in sorted((r for r in d["routines"] if r.get("next_run_at")),
                        key=lambda r: r["next_run_at"])[:5]) or \
        '<div class="nu"><span class="rail"></span><div class="rt">No scheduled runs</div><div class="when"></div></div>'

    # ---- processes (grouped)
    def proc_row(p):
        port = f"<code>{esc(p['port'])}</code>" if p["port"] else '<span class="dimtxt">—</span>'
        return (f'<tr><td><span class="nm">{esc(p["app"])}</span>'
                f'<div class="path">{esc(p["cwd"])}</div></td>'
                f'<td class="num">{p["pid"]}</td><td class="num">{fmt_ts(p.get("started_epoch"))}</td>'
                f'<td class="num">{esc(p["etime"])}</td><td class="num dimtxt">{p["cpu"]:.0f}%</td>'
                f'<td>{port}</td>'
                f'<td>{act_kill(p["pid"], interactive)}</td></tr>')

    spend_rows = "".join(proc_row(p) for p in procs if p["spends"])
    bot_rows = "".join(proc_row(p) for p in procs if p.get("agent") and not p["spends"])
    empty = '<tr><td colspan="7" class="dimtxt">None.</td></tr>'

    # ---- recently stopped + retryable apps
    stopped = list(d["hist"].get("stopped", []))
    hist_apps = {s["app"] for s in stopped}
    running_apps = {p["app"] for p in procs}
    stopped_row_list = [
        f'<tr><td><span class="nm">{esc(s["app"])}</span><div class="path">{esc(s.get("command", ""))[:90]}</div></td>'
        f'<td class="num">{s["pid"]}</td><td class="num">{fmt_ts(s.get("started_epoch"))}</td>'
        f'<td class="num">{fmt_ts(s.get("stopped_at"))}</td><td>{act_start(s["app"], interactive)}</td></tr>'
        for s in stopped]
    for label in APPS:
        if label in hist_apps or label in running_apps:
            continue
        stopped_row_list.append(
            f'<tr><td><span class="nm dimtxt">{esc(label)}</span>'
            f'<div class="path">not seen running since tracking began</div></td>'
            f'<td class="num dimtxt">—</td><td class="num dimtxt">—</td>'
            f'<td class="num dimtxt">—</td><td>{act_start(label, interactive)}</td></tr>')
    stopped_rows = "".join(stopped_row_list) if stopped_row_list \
        else '<tr><td colspan="5" class="dimtxt">Nothing stopped yet.</td></tr>'


    # ---- agents table
    def agent_row(a):
        if a["agent_id"] == SELF_AGENT:
            state, sk = "self", "b-info"
        elif a["tok_hour"] > 300_000:
            state, sk = "spending", "b-hot"
        elif a["tok_hour"] > 0:
            state, sk = "warm", "b-warn"
        elif a["tok_day"] > 0:
            state, sk = "idle", "b-ok"
        else:
            state, sk = "dormant", "b-dim"
        if a["tok_day"] > 0:
            top = max(x["tok_day"] for x in agents) or 1
            cls = "hot" if a["tok_hour"] > 300_000 else "warm" if a["tok_hour"] > 0 else "cool"
            cell = (f'<td class="tokcell {cls}"><span class="v">{tok(a["tok_day"])}</span>'
                    f'<div class="t"><i style="width:{a["tok_day"]/top*100:.0f}%"></i></div></td>')
            hr = f'<td class="num" style="color:{"#ffb3ae" if cls=="hot" else "#ecd39a"};font-weight:700">{tok(a["tok_hour"])}</td>'
        else:
            cell = '<td class="num dimtxt">0</td>'
            hr = '<td class="num dimtxt">0</td>'
        return (f'<tr><td><span class="nm{" dimtxt" if state=="dormant" else ""}">{esc(a["short"])}</span></td>'
                f'<td class="dimtxt">{esc(a["model"] or "—")}</td>{cell}{hr}'
                f'<td class="num{"" if a["turns_day"] else " dimtxt"}">{a["turns_day"]}</td>'
                f'<td><span class="dimtxt">{iso_local(a["last"], "%m-%d %H:%M")} · {esc(rel(a["last"]))}</span></td>'
                f'<td>{badge(state, sk)}</td></tr>')

    agent_rows = "".join(agent_row(a) for a in agents)

    total_routines = len(d["routines"])

    # ---- routines
    routine_rows = "".join(
        f'<tr><td><span class="nm">{esc(r["name"])}</span></td><td class="dimtxt">{esc(r["agent"] or r["agent_id"][:8])}</td>'
        f'<td>{badge(r["schedule"], "b-info" if any(k in r["schedule"] for k in ("hourly", "every")) else "b-dim")}</td>'
        f'<td class="num">{iso_local(r["next_run_at"])} <span class="dimtxt">· {esc(in_rel(r["next_run_at"]))}</span></td>'
        f'<td>{badge(r["last_status"] or "first run pending", "ok" if r["last_status"] == "succeeded" else "warn")}</td></tr>'
        for r in d["routines"]) or '<tr><td colspan="5" class="dimtxt">No active routines.</td></tr>'

    # ---- apps
    def fmt_dur(secs):
        secs = int(secs)
        if secs >= 86400:
            return f"{secs // 86400}d {(secs % 86400) // 3600}h"
        if secs >= 3600:
            return f"{secs // 3600}h {(secs % 3600) // 60}m"
        return f"{max(secs // 60, 0)}m"

    def last_run_cell(label):
        running = [p for p in d["procs"] if p["app"] == label]
        if running:
            p = min(running, key=lambda x: x.get("etime_secs", 0))
            return f'<td class="num dimtxt">{fmt_dur(p.get("etime_secs", 0))}</td>'
        for s in d["hist"].get("stopped", []):
            if s.get("app") == label:
                st, sp = s.get("started_epoch"), s.get("stopped_at")
                if st and sp:
                    return f'<td class="num dimtxt">{fmt_dur(sp - st)}</td>'
        return '<td class="num dimtxt">—</td>'

    def app_state(a):
        m = a["last_call_min"]
        if m is not None and m <= 10:
            return badge("spending", "b-hot")
        if m is not None and m <= 60:
            return badge("recently active", "b-warn")
        return badge("idle", "b-ok")

    app_rows = ""
    now_ep = time.time()
    for a in d["apps"]:
        calls_cell = (f'<td class="num" style="font-weight:700">{a["calls"]}</td>' if a["calls"]
                      else '<td class="num dimtxt">0</td>')
        if a["last_call_min"] is not None:
            last_ep = now_ep - a["last_call_min"] * 60
            last = f'<td class="num dimtxt">{fmt_ts(last_ep)}</td>'
        else:
            last = '<td class="num dimtxt">—</td>'
        provs = " · ".join(p.replace("https://", "") for p in a["providers"]) or "—"
        app_rows += (f'<tr><td><span class="nm">{esc(a["label"])}</span><div class="path">{esc(a["root"])}</div></td>'
                     f'{calls_cell}{last}{last_run_cell(a["label"])}'
                     f'<td class="dimtxt">{esc(provs)}</td>'
                     f'<td class="dimtxt">{esc(" · ".join(a["keys"]) or "—")}</td>'
                     f'<td>{app_state(a)}</td></tr>')

    # ---- runs
    run_rows = "".join(
        f'<tr><td class="num dimtxt">{iso_local(r["scheduled_for"])}</td>'
        f'<td><span class="nm">{esc(r["routine_name"])}</span>'
        + (f'<div class="err">{esc(r["error"])}</div>' if r.get("error") else "") +
        f'</td><td>{badge(r["status"], "ok" if r["status"] == "succeeded" else "hot")}</td></tr>'
        for r in d["runs"]) or '<tr><td colspan="3" class="dimtxt">No runs today or yesterday.</td></tr>'

    tomorrow_rows = "".join(
        f'<tr><td class="num dimtxt">{esc(t["at"])} <span class="b b-info">upcoming</span></td>'
        f'<td><span class="nm">{esc(t["name"])}</span>'
        + (f'<div class="path">{esc(t["agent"])}</div>' if t["agent"] else "") +
        f'</td><td>{badge("scheduled", "b-info")}</td></tr>'
        for t in d.get("tomorrow_tasks", []))
    if tomorrow_rows:
        tomorrow_rows += '<tr><td colspan="3" style="border-bottom:3px double var(--line2)"></td></tr>'

    refresh = f" · auto-refresh {iso_local(d.get('watch_next'), '%H:%M')} ({esc(in_rel(d.get('watch_next')))})" \
        if d.get("watch_next") else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenBot Monitor</title>
<style>{CSS}</style></head>
<body><div class="wrap">
{nav("monitor", interactive)}
<header class="top">
  <div class="brand">
    <h1>OpenBot Monitor
      <small>token spend &amp; background processes on this PC</small>
    </h1>
  </div>
  <div class="pulse"><span class="dot live"></span> generated <b class="mono">{esc(d['generated'])}{refresh}</b></div>
</header>
<div class="kpis">{kpis_html}</div>
<div class="alerts">{alert_html}</div>
<section><h2><span class="hicon p">⇩</span> Backup &amp; sync <span class="count">conversations · files · keys → one zip · merge adds only</span></h2>
<div class="body">
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <button class="btn" onclick="backup_export()">Create backup (.zip)</button>
    <a id="dl" class="btn" style="display:none;text-decoration:none" href="#">Download backup</a>
    <label class="btn" style="cursor:pointer">Merge a backup into this PC<input type="file" accept=".zip,application/zip" style="display:none" onchange="backup_merge(this)"></label>
  </div>
  <div class="dimtxt" style="margin-top:8px;font-size:11.5px">The zip includes your saved API keys — keep it private. To move to another computer: download it, upload it to your Dropbox or Drive (or ask TokenMonitor in chat to upload it for you), then open the monitor on that PC and press Merge. Merging never overwrites: only new chats, files and keys are added; what the other PC already has stays exactly as it is. Mac &lt;-&gt; Windows works (folders are matched automatically).</div>
</div></section>
<div class="duo">
  <section><h2><span class="hicon a">∑</span> Token spend by agent · 24h <span class="count">share of {tok(tot_day)}</span></h2>
    <div class="body spend">{"".join(spend_html)}{chips}</div></section>
  <section><h2><span class="hicon p">→</span> Next up · routine schedule <span class="count">next 5 of {len(d['routines'])}</span></h2>
    <div class="body nextup">{nu_html}</div></section>
</div>
<section><h2><span class="hicon g">⚙</span> Local processes <span class="count">{n_spend} with model calls · {n_bots} agent bots</span></h2>
<div class="sec-scroll">
<div class="grouphead">Making model calls (last 60 min)</div>
<table><thead><tr><th>App</th><th class="num">PID</th><th class="num">Started</th><th class="num">Uptime</th><th class="num">CPU</th><th>Port</th><th>Action</th></tr></thead>
<tbody>{spend_rows or empty}</tbody></table>
<div class="grouphead">Agent bots running now</div>
<table><thead><tr><th>App</th><th class="num">PID</th><th class="num">Started</th><th class="num">Uptime</th><th class="num">CPU</th><th>Port</th><th>Action</th></tr></thead>
<tbody>{bot_rows or empty}</tbody></table></div></section>
<section id="stopped"><h2><span class="hicon r">⏹</span> Recently stopped <span class="count">{len(stopped_row_list)} tracked</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>App</th><th class="num">PID</th><th class="num">Started</th><th class="num">Stopped</th><th>Action</th></tr></thead>
<tbody id="stopped-t">{stopped_rows}</tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('stopped-t',-1)">&#8249; Prev</button><select id="stopped-t-sel" onchange="pgSel('stopped-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('stopped-t',1)">Next &#8250;</button></div></div></section>
<section id="agents"><h2><span class="hicon a">◍</span> OpenBot agents <span class="count">{len(agents)} · sorted by 24h tokens</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Agent</th><th>Model</th><th style="text-align:right">24h tokens</th><th style="text-align:right">Last hour</th><th style="text-align:right">Turns 24h</th><th>Last active</th><th>State</th></tr></thead>
<tbody id="agents-t">{agent_rows}</tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('agents-t',-1)">&#8249; Prev</button><select id="agents-t-sel" onchange="pgSel('agents-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('agents-t',1)">Next &#8250;</button></div></div></section>
<section id="routines"><h2><span class="hicon r">⏱</span> Active routines <span class="count">{total_routines} scheduled</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>Routine</th><th>Agent</th><th>Schedule</th><th>Next run</th><th>Last status</th></tr></thead>
<tbody id="routines-t">{routine_rows}</tbody></table>
<div style="display:flex;gap:10px;align-items:center;padding:8px 18px 12px"><button class="btn" onclick="pg('routines-t',-1)">&#8249; Prev</button><select id="routines-t-sel" onchange="pgSel('routines-t',this)" style="padding:4px 8px;border-radius:7px;border:1px solid #28303f;background:#21262d;color:#e8edf4;font-size:12px"></select><span class="dimtxt" style="font-size:12px">10 per page</span><button class="btn" onclick="pg('routines-t',1)">Next &#8250;</button></div></div></section>
<section><h2><span class="hicon b">⌘</span> Apps that call models <span class="count">{len(d['apps'])} tracked</span></h2>
<div class="sec-scroll">
<table><thead><tr><th>App</th><th class="num">Calls</th><th class="num">Last call</th><th>Last run</th><th>Providers</th><th>Keys</th><th>State</th></tr></thead>
<tbody>{app_rows}</tbody></table></div></section>
<section><h2><span class="hicon r">≡</span> Recent routine runs <span class="count">yesterday, today &amp; tomorrow · {len(d['runs'])} runs · {failed} failed</span></h2>
<div class="sec-scroll">
<table><thead><tr><th style="width:150px">When</th><th>Routine</th><th>Status</th></tr></thead>
<tbody>{tomorrow_rows}{run_rows}</tbody></table></div></section>
<footer>
  <span>Kill asks to confirm and stops only processes listed here; Retry restarts an app the way it ran before. Only active work is listed (model calls, agent bots) — idle background servers stay out of sight but keep running.</span>
  <span>All times {tz_label()} · data openbot-monitor.json · this run {esc(d['generated'])}</span>
</footer>
</div>{script_tags(interactive)}</body></html>"""


KILLLOG = os.path.join(DATA, "kill-log.jsonl")
KSTATE = os.path.join(DATA, "kill-notify-state.json")


def new_kill_events():
    """Unreported kill-log entries (kills and key deletions) as short lines."""
    try:
        wm = json.load(open(KSTATE)).get("last", 0)
    except (OSError, ValueError):
        wm = 0
    out, newest = [], wm
    try:
        for ln in open(KILLLOG):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            try:
                ts = time.mktime(time.strptime(e.get("at", ""), "%Y-%m-%d %H:%M:%S"))
            except (ValueError, TypeError):
                continue
            if ts > wm:
                if "deleted_key_copy" in e:
                    out.append(f"KEYDEL {e['deleted_key_copy']} in {e.get('in', '?')} at {e['at']} by {e.get('by', '?')}")
                else:
                    out.append(f"KILLED {e.get('app', '?')} (PID {e.get('pid', '?')}) at {e['at']} by {e.get('by', '?')}")
                newest = max(newest, ts)
    except OSError:
        pass
    if newest > wm:
        json.dump({"last": newest}, open(KSTATE, "w"))
    return out


def main():
    d = collect()
    with open(JSON, "w") as f:
        json.dump(d, f, indent=1, default=str)
    with open(HTML, "w") as f:
        f.write(render(d))
    with open(os.path.join(DATA, "openbot-monitor-files.html"), "w") as f:
        f.write(render_files(d))
    with open(os.path.join(DATA, "openbot-monitor-saved.html"), "w") as f:
        f.write(render_inventory(d))
    hot = [a["text"] for a in d["alerts"] if a["level"] == "hot"]
    warm = [a["text"] for a in d["alerts"] if a["level"] == "warm"]
    print(f"OPENBOT WATCH {d['generated']} -> {HTML}")
    for k in new_kill_events():
        print("KILL " + k)
    for t in hot:
        print("HOT  " + t)
    for t in warm:
        print("WARM " + t)
    if not hot and not warm:
        print("QUIET nothing is spending tokens")
    else:
        print("Processes: " + "; ".join(f"{p['pid']} {p['app']}" for p in d["procs"]) or "none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
