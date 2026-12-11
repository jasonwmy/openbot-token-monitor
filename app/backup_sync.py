#!/usr/bin/env python3
"""Backup & sync for OpenBot: pack this PC's OpenBot data into one zip, then
merge that zip into another PC's OpenBot. Merge is add-only: anything the other
PC already has is kept untouched; only new items are added. Works on macOS and
Windows (plain Python 3 standard library).

What is packed:
  db/openbot.db          conversations, agents, routines, usage (live SQLite backup)
  vault/                 saved API keys (agent-api-keys/.vault) — keep the zip private!
  skills/                local skills
  providers/             custom model providers json
  files/OpenBot/         the ~/OpenBot tree (agent workspaces, Shared), minus
                         code caches (node_modules, .venv, .git, ...) and this
                         monitor's own repo

CLI (same on both platforms):
  python3 backup_sync.py export [--out DIR] [--no-keys] [--cap-mb N]
  python3 backup_sync.py import BACKUP.zip [--data-dir D] [--home-openbot D]

Paths on the other PC are auto-detected; override in config.json:
  "openbot_data_dir":   folder holding openbot.db + agent-api-keys
  "home_openbot_dir":   the OpenBot folder (Agents, Shared)
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def load_config():
    try:
        return json.load(open(os.path.join(ROOT, "config.json")))
    except (OSError, ValueError):
        return {}


CFG = load_config()
CAP_MB = int(CFG.get("export_cap_mb", 3000))

HOME = os.path.expanduser("~")
DATA_DIR_CANDIDATES = [
    CFG.get("openbot_data_dir"),
    os.path.join(HOME, "Library", "Application Support", "OpenBot"),   # macOS
    os.path.join(HOME, "AppData", "Roaming", "OpenBot"),              # Windows
    os.path.join(HOME, ".config", "OpenBot"),                         # Linux
    os.path.join(HOME, "OpenBot"),
]
HOME_OPENBOT = os.path.expanduser(CFG.get("home_openbot_dir") or "~/OpenBot")

DIR_SKIP = {".venv", "venv", "node_modules", "site-packages", "__pycache__", ".git",
            "dist", "build", ".hf_cache", ".cache", "Cache", "Code Cache", ".runtime",
            ".mono", ".pytest_cache", ".mypy_cache"}
FILE_SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}

# Tables never merged: app migrations, search indexes (rebuilt by OpenBot),
# and machine-local queues/state that must not travel between PCs.
DB_SKIP_TABLES = {
    "schema_migrations", "sqlite_sequence", "sync_message_changes",
    "file_deletion_outbox", "orchestration_command_receipts",
    "projection_webhook_receipts", "projection_mailbox_idempotency",
    "agent_waits", "projection_queue_state", "provider_history_staging",
}
DB_SKIP_PREFIXES = ("agent_memory_search", "thread_message_search")  # FTS index family

MAX_ENTRY_BYTES = 6 * 1024**3      # refuse backups claiming more than 6 GB unpacked
MAX_ENTRIES = 400_000
UPLOAD_CHUNK = 8 * 1024**2


def find_data_dir(need_db=True):
    for cand in DATA_DIR_CANDIDATES:
        if not cand:
            continue
        cand = os.path.expanduser(cand)
        if need_db:
            if os.path.isfile(os.path.join(cand, "openbot.db")):
                return cand
        elif os.path.isdir(cand):
            return cand
    return ""


def human_mb(n):
    return f"{n / 1024**2:.1f} MB"


def safe_walk(root):
    """Yield (dirpath, filenames) under root, skipping cache/OS-junk folders."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in DIR_SKIP and not d.startswith(".Trash")]
        dirnames.sort()
        yield dirpath, sorted(f for f in filenames if f not in FILE_SKIP_NAMES)


def export_zip(out_dir=None, include_keys=True, cap_mb=None, file_cap_mb=200):
    """Create one zip with this PC's OpenBot data. Returns a summary dict."""
    started = time.time()
    out_dir = out_dir or os.path.join(ROOT, "data", "exports")
    os.makedirs(out_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    zip_path = os.path.join(out_dir, f"openbot-backup-{stamp}.zip")
    data_dir = find_data_dir()
    if not data_dir:
        return {"ok": False, "error": "OpenBot data folder with openbot.db not found "
                "— set openbot_data_dir in config.json"}
    cap = (cap_mb or CAP_MB) * 1024**2
    file_cap = file_cap_mb * 1024**2

    # ---- pass 1: plan entries
    plan, skipped = [], []
    total = 0

    def add(src, arc):
        nonlocal total
        try:
            size = os.path.getsize(src)
        except OSError:
            return
        if size > file_cap:
            skipped.append({"file": arc, "reason": f"larger than {file_cap_mb} MB per-file cap"})
            return
        if total + size > cap:
            skipped.append({"file": arc, "reason": f"total cap {cap_mb} MB reached"})
            return
        total += size
        plan.append((src, arc))

    db_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    db_tmp.close()
    try:
        src = sqlite3.connect(f"file:{os.path.join(data_dir, 'openbot.db')}?mode=ro", uri=True)
        dst = sqlite3.connect(db_tmp.name)
        src.backup(dst)
        dst.close()
        src.close()
        # the database is the essential part — never dropped by the size cap
        plan.append((db_tmp.name, "db/openbot.db"))
        total += os.path.getsize(db_tmp.name)
    except sqlite3.Error as e:
        os.unlink(db_tmp.name)
        return {"ok": False, "error": f"cannot back up openbot.db while OpenBot runs: {e}"}

    for base, arc_prefix in (
            (os.path.join(data_dir, "agent-api-keys"), "vault") if include_keys else (None, None),
            (os.path.join(data_dir, "local-skills"), "skills"),
            (os.path.join(data_dir, "openbot-custom-providers-v1.json"), "providers")):
        if not base or not os.path.exists(base):
            continue
        if os.path.isfile(base):
            add(base, f"{arc_prefix}/{os.path.basename(base)}")
            continue
        for dirpath, files in safe_walk(base):
            for name in files:
                src_path = os.path.join(dirpath, name)
                rel = os.path.relpath(src_path, base).replace(os.sep, "/")
                add(src_path, f"{arc_prefix}/{rel}")

    if os.path.isdir(HOME_OPENBOT):
        for dirpath, files in safe_walk(HOME_OPENBOT):
            if os.path.realpath(dirpath).startswith(os.path.realpath(ROOT) + os.sep):
                continue  # never pack the monitor repo into its own backup
            for name in files:
                src_path = os.path.join(dirpath, name)
                rel = os.path.relpath(src_path, HOME_OPENBOT).replace(os.sep, "/")
                add(src_path, f"files/OpenBot/{rel}")

    manifest = {
        "app": "openbot-token-monitor backup", "version": 1,
        "created": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "platform": sys.platform,
        "source": {"data_dir": data_dir, "home_openbot": HOME_OPENBOT},
        "include_keys": include_keys, "entries": len(plan),
        "unpacked_bytes": total, "skipped": skipped,
    }

    # ---- pass 2: write
    counts = {"db": 0, "keys": 0, "skills": 0, "files": 0, "other": 0}
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=1))
        for src_path, arc in plan:
            try:
                z.write(src_path, arc)
            except OSError as e:
                skipped.append({"file": arc, "reason": f"read failed: {e}"})
                continue
            counts["keys" if arc.startswith("vault/") else
                   "skills" if arc.startswith("skills/") else
                   "db" if arc.startswith("db/") else
                   "files" if arc.startswith("files/") else "other"] += 1
    os.unlink(db_tmp.name)
    size = os.path.getsize(zip_path)
    return {"ok": True, "file": os.path.basename(zip_path), "path": zip_path,
            "size": size, "size_mb": round(size / 1024**2, 1),
            "unpacked_mb": round(total / 1024**2, 1), "counts": counts,
            "skipped_n": len(skipped), "skipped": skipped[:20],
            "seconds": round(time.time() - started, 1), "include_keys": include_keys}


def _entry_ok(name):
    """Zip-slip guard: only known top-level folders, no absolute or .. paths."""
    n = name.replace("\\", "/").lstrip("/")
    if n.startswith("..") or "/../" in n or os.path.isabs(name):
        return None
    top = n.split("/", 1)[0]
    if top not in ("db", "vault", "skills", "providers", "files") and n != "manifest.json":
        return None
    return n


def _fts_table(con, table):
    try:
        sql = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                          (table,)).fetchone()
    except sqlite3.Error:
        return True
    return sql is None or "fts" in (sql[0] or "").lower() or "rtree" in (sql[0] or "").lower()


def _merge_db(src_path, dst_path):
    """INSERT OR IGNORE every row of every safe table: existing rows (matched by
    primary key) are never touched, only new rows are added."""
    added, kept, skipped_tables, warnings = {}, 0, [], []
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(dst_path, timeout=30)
    dst.execute("PRAGMA busy_timeout=15000")
    tables = [r[0] for r in src.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for t in tables:
        low = t.lower()
        if (low.startswith("sqlite_") or t in DB_SKIP_TABLES
                or any(low.startswith(p) for p in DB_SKIP_PREFIXES) or _fts_table(src, t)):
            skipped_tables.append(t)
            continue
        cols_src = [r[1] for r in src.execute(f'PRAGMA table_info("{t}")')]
        cols_dst = [r[1] for r in dst.execute(f'PRAGMA table_info("{t}")')]
        if not cols_src or set(cols_src) != set(cols_dst):
            skipped_tables.append(t)
            warnings.append(f"table {t}: different schema on this PC — skipped, nothing overwritten")
            continue
        collist = ",".join(f'"{c}"' for c in cols_src)
        q = f'SELECT {collist} FROM "{t}"'
        ins = f'INSERT OR IGNORE INTO "{t}" ({collist}) VALUES ({",".join("?" * len(cols_src))})'
        try:
            cur = src.execute(q)
            t_added, batch = 0, 0
            while True:
                rows = cur.fetchmany(500)
                if not rows:
                    break
                before = dst.total_changes
                dst.executemany(ins, rows)
                dst.commit()
                t_added += dst.total_changes - before
                batch += len(rows)
            added[t] = t_added
            kept += batch - t_added
        except sqlite3.Error as e:
            try:
                dst.rollback()
            except sqlite3.Error:
                pass
            warnings.append(f"table {t}: {e} — stopped on that table only")
    src.close()
    dst.close()
    return {"added": added, "kept_existing_rows": kept,
            "skipped_tables": skipped_tables, "warnings": warnings}


def import_zip(zip_path, data_dir=None, home_openbot=None):
    """Add-only merge of a backup zip into this PC's OpenBot. Never overwrites."""
    started = time.time()
    data_dir = os.path.expanduser(data_dir or CFG.get("openbot_data_dir") or "")
    home_openbot = os.path.expanduser(home_openbot or CFG.get("home_openbot_dir") or HOME_OPENBOT)
    warnings = []
    if not data_dir:
        data_dir = find_data_dir()
    if not data_dir:
        return {"ok": False, "error": "OpenBot data folder not found on this PC — "
                "set openbot_data_dir in config.json"}
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        if len(names) > MAX_ENTRIES:
            return {"ok": False, "error": f"backup has too many entries ({len(names)})"}
        total = sum(i.file_size for i in z.infolist())
        if total > MAX_ENTRY_BYTES:
            return {"ok": False, "error": f"backup unpacks to {human_mb(total)} — over the safety limit"}
        try:
            manifest = json.loads(z.read("manifest.json"))
        except (KeyError, ValueError):
            manifest, _ = {}, warnings.append("manifest.json missing — imported as plain backup")
        if manifest and manifest.get("app") and "openbot" not in manifest.get("app", "").lower():
            return {"ok": False, "error": "not an OpenBot backup zip"}

        # ---- db merge (or first-copy when this PC has no openbot.db yet)
        db_result, db_copied = None, False
        target_db = os.path.join(data_dir, "openbot.db")
        if "db/openbot.db" in names:
            os.makedirs(data_dir, exist_ok=True)
            if os.path.isfile(target_db):
                tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
                tmp.close()
                with z.open("db/openbot.db") as f, open(tmp.name, "wb") as out:
                    while chunk := f.read(UPLOAD_CHUNK):
                        out.write(chunk)
                db_result = _merge_db(tmp.name, target_db)
                os.unlink(tmp.name)
            else:
                with z.open("db/openbot.db") as f, open(target_db, "wb") as out:
                    while chunk := f.read(UPLOAD_CHUNK):
                        out.write(chunk)
                db_copied = True

        def copy_add_only(prefix, target_root):
            added, kept = 0, 0
            for info in z.infolist():
                if info.is_dir():
                    continue
                name = _entry_ok(info.filename)
                if not name or not name.startswith(prefix + "/"):
                    continue
                rel = name[len(prefix) + 1:]
                target = os.path.join(target_root, *rel.split("/"))
                if os.path.lexists(target):
                    kept += 1
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(info) as f, open(target, "wb") as out:
                    while chunk := f.read(UPLOAD_CHUNK):
                        out.write(chunk)
                added += 1
            return added, kept

        keys_added, keys_kept = copy_add_only("vault", os.path.join(data_dir, "agent-api-keys"))
        skills_added, skills_kept = copy_add_only("skills", os.path.join(data_dir, "local-skills"))
        prov_added, prov_kept = copy_add_only("providers", data_dir)
        files_added, files_kept = copy_add_only("files/OpenBot", home_openbot)

    result = {"ok": True, "data_dir": data_dir, "home_openbot": home_openbot,
              "db_new_copy": db_copied,
              "files_added": files_added, "files_kept_existing": files_kept,
              "keys_added": keys_added, "keys_kept_existing": keys_kept,
              "skills_added": skills_added, "skills_kept_existing": skills_kept,
              "providers_added": prov_added, "providers_kept_existing": prov_kept,
              "seconds": round(time.time() - started, 1), "warnings": warnings}
    if db_result:
        result["db"] = db_result
    return result


def main():
    ap = argparse.ArgumentParser(description="OpenBot backup & sync (add-only merge)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--out"); e.add_argument("--no-keys", action="store_true")
    e.add_argument("--cap-mb", type=int, default=None)
    e.add_argument("--file-cap-mb", type=int, default=200)
    i = sub.add_parser("import")
    i.add_argument("zip"); i.add_argument("--data-dir"); i.add_argument("--home-openbot")
    a = ap.parse_args()
    if a.cmd == "export":
        r = export_zip(a.out, include_keys=not a.no_keys, cap_mb=a.cap_mb,
                       file_cap_mb=a.file_cap_mb)
    else:
        r = import_zip(a.zip, a.data_dir, a.home_openbot)
    print(json.dumps(r, indent=1)[:4000])
    sys.exit(0 if r.get("ok") else 1)


if __name__ == "__main__":
    main()
