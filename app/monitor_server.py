#!/usr/bin/env python3
"""Serves the OpenBot Monitor live at http://localhost:8799 with Kill/Retry buttons.

GET  /            live dashboard (regenerated every request)
POST /api/kill    {"pid": N}   stops a process listed on the page
POST /api/start   {"app": label} restarts a known stopped app
POST /api/export  {}           builds a full OpenBot backup zip (db, files, keys)
GET  /api/export/download?file=name   downloads a created backup zip
POST /api/import  raw zip      merges a backup into this PC, add-only
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__)) or os.getcwd()
import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location("openbot_watch", os.path.join(HERE, "monitor_watch.py"))
ow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ow)
_spec2 = importlib.util.spec_from_file_location("backup_sync", os.path.join(HERE, "backup_sync.py"))
bs = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(bs)

PORT = int(ow.CFG.get("port", 8799))
KILLLOG = os.path.join(ow.DATA, "kill-log.jsonl")

APPS = ow.APPS
APP_CFG = ow.APP_CFG


def start_spec(app):
    """Launch config from config.json, per app:
    start_shell: list of sh -c lines, {root} expands to the app folder;
    start_argv:  argv list run with cwd = start_cwd or the app folder."""
    cfg = APP_CFG.get(app) or {}
    root = APPS.get(app, "")
    shell = cfg.get("start_shell")
    if shell:
        for line in shell:
            subprocess.Popen(["sh", "-c", line.replace("{root}", root)],
                             start_new_session=True)
        return None, None  # already launched
    argv = cfg.get("start_argv")
    if argv:
        return cfg.get("start_cwd") or root, argv
    return None, None


WEBHOOK_URL = ow.CFG.get("webhook_url", "")
SECRET_NAME = ow.CFG.get("webhook_secret_name", "")
EVENTLOG = os.path.join(ow.DATA, "pending-events.jsonl")


def vault_secret():
    vault = os.path.expanduser("~/Library/Application Support/OpenBot/agent-api-keys/.vault")
    for dirpath, _dirs, files in os.walk(vault):
        if SECRET_NAME in files:
            try:
                return open(os.path.join(dirpath, SECRET_NAME)).read().strip()
            except OSError:
                return None
    return None


def push_event(etype, data):
    """Send the user's dashboard action to the OpenBot webhook routine so it
    lands in chat. Falls back to a local pending log when no secret yet."""
    import hashlib
    import urllib.request
    from hmac import new as hmac_new
    ev = {"type": etype, "occurredAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "data": data}
    delivered = False
    secret = vault_secret()
    if secret:
        body = json.dumps(ev).encode()
        ts = str(int(time.time()))
        did = f"{etype}-{int(time.time() * 1000)}-{os.getpid()}"
        sig = "sha256=" + hmac_new(secret.encode(), f"{ts}.{did}.{body}".encode(),
                                   hashlib.sha256).hexdigest()
        req = urllib.request.Request(WEBHOOK_URL, data=body, method="POST", headers={
            "Content-Type": "application/json", "x-openbot-timestamp": ts,
            "x-openbot-delivery-id": did, "x-openbot-signature": sig})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                delivered = r.status in (200, 202)
        except OSError:
            pass
    ev["delivered"] = delivered
    with open(EVENTLOG, "a") as f:
        f.write(json.dumps(ev) + "\n")
    return delivered


EXPORTS_DIR = os.path.join(ow.DATA, "exports")
EXPORT_LOCK = {"running": False}
IMPORT_LOCK = {"running": False}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode())

    def do_GET(self):
        if self.path.split("?")[0] in ("/", "/index.html"):
            d = ow.collect()
            html = ow.render(d, interactive=True).encode()
            return self._send(200, html, "text/html")
        if self.path.split("?")[0] == "/files":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            search = str((qs.get("search") or [""])[0]).strip()[:80]
            d = ow.collect()
            html = ow.render_files(d, interactive=True, search=search).encode()
            return self._send(200, html, "text/html")
        if self.path == "/saved":
            d = ow.collect()
            html = ow.render_inventory(d, interactive=True).encode()
            return self._send(200, html, "text/html")
        if self.path == "/api/health":
            return self._json({"ok": True})
        if self.path.startswith("/api/search"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            needle = str((q.get("q") or [""])[0])[:80]
            rows, total = ow.file_search(needle)
            return self._json({"ok": True, "q": needle, "results": rows, "total": total})
        if self.path.startswith("/api/export/download"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = os.path.basename((q.get("file") or [""])[0])
            path = os.path.join(EXPORTS_DIR, name)
            if not name.endswith(".zip") or not os.path.isfile(path):
                return self._json({"error": "no such backup"}, 404)
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path == "/api/import":
            return self._import()
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json({"ok": False, "error": "bad json"}, 400)

        if self.path == "/api/setname":
            path = str(body.get("path") or "")
            name = str(body.get("name") or "").strip()
            real = os.path.realpath(os.path.expanduser(path))
            if not any(real == p or real.startswith(p + os.sep) for p in ow.WATCH_ROOTS):
                return self._json({"ok": False, "error": "path not allowed"}, 403)
            if not os.path.exists(real):
                return self._json({"ok": False, "error": "file does not exist"}, 404)
            saved = ow.save_display_name(path, name)
            with open(KILLLOG, "a") as f:
                f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                    "display_name": name or "(removed)",
                                    "for": saved, "by": "dashboard"}) + "\n")
            return self._json({"ok": True, "name": name})

        if self.path == "/api/export":
            return self._export()

        d = ow.collect()
        allowed = {p["pid"]: p for p in d["procs"]}

        if self.path == "/api/kill":
            try:
                pid = int(body.get("pid"))
            except (TypeError, ValueError):
                return self._json({"ok": False, "error": "bad pid"}, 400)
            p = allowed.get(pid)
            if not p:
                return self._json({"ok": False, "error": "pid not on the monitor page"}, 403)
            try:
                os.kill(pid, signal.SIGTERM)
                for _ in range(30):
                    time.sleep(0.1)
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        break
                else:
                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                return self._json({"ok": False, "error": "not allowed"}, 403)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(KILLLOG, "a") as f:
                f.write(json.dumps({"at": stamp, "pid": pid,
                                    "app": p["app"], "by": "dashboard"}) + "\n")
            push_event("kill", {"app": p["app"], "pid": pid, "at": stamp})
            return self._json({"ok": True, "stopped": p["app"], "at": stamp})

        if self.path == "/api/start":
            app = str(body.get("app") or "")
            if app not in APPS:
                return self._json({"ok": False, "error": "unknown app"}, 400)
            if any(p["app"] == app for p in d["procs"]):
                return self._json({"ok": False, "error": "already running"}, 409)
            cwd, argv = start_spec(app)
            if argv is None:
                return self._json({"ok": True, "started": app})
            log = open(os.path.join(cwd, ".restart.log"), "a")
            subprocess.Popen(argv, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True)
            return self._json({"ok": True, "started": app})

        if self.path == "/api/open":
            path = str(body.get("path") or "")
            real = os.path.realpath(os.path.expanduser(path))
            allowed = ow.WATCH_ROOTS
            if not any(real == p or real.startswith(p + os.sep) for p in allowed):
                return self._json({"ok": False, "error": "path not allowed"}, 403)
            if not os.path.exists(real):
                return self._json({"ok": False, "error": "path does not exist"}, 404)
            if os.path.isfile(real) and real.lower().endswith((".command", ".sh")) \
                    and not os.access(real, os.X_OK):
                os.chmod(real, 0o755)
            subprocess.Popen(["open", real])
            return self._json({"ok": True, "opened": real})

        if self.path == "/api/delete":
            path = str(body.get("path") or "")
            real = os.path.realpath(os.path.expanduser(path))
            allowed = ow.WATCH_ROOTS
            if not any(real == p or real.startswith(p + os.sep) for p in allowed):
                return self._json({"ok": False, "error": "path not allowed"}, 403)
            if not os.path.isfile(real):
                return self._json({"ok": False, "error": "only files can be deleted here (folders stay)"}, 400)
            trash = os.path.expanduser("~/.Trash")
            dest = os.path.join(trash, os.path.basename(real))
            stem, ext = os.path.splitext(dest)
            n = 1
            while os.path.exists(dest):
                dest = f"{stem} {n}{ext}"
                n += 1
            try:
                os.rename(real, dest)
            except OSError:
                shutil.move(real, dest)
            with open(KILLLOG, "a") as f:
                f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                    "kind": "trash", "file": real, "as": dest}) + "\n")
            return self._json({"ok": True, "trashed": os.path.basename(dest)})

        if self.path == "/api/delkey":
            path = str(body.get("path") or "")
            real = os.path.realpath(os.path.expanduser(path))
            vault = os.path.realpath(os.path.expanduser(
                "~/Library/Application Support/OpenBot/agent-api-keys/.vault"))
            if not real.startswith(vault + os.sep):
                return self._json({"ok": False, "error": "path is not a key in the vault"}, 403)
            name = os.path.basename(real)
            if name.startswith("."):
                return self._json({"ok": False, "error": "hidden vault files cannot be deleted"}, 403)
            if not os.path.isfile(real):
                return self._json({"ok": False, "error": "not a key file"}, 404)
            os.remove(real)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            where = os.path.dirname(real).split(os.sep)[-1]
            with open(KILLLOG, "a") as f:
                f.write(json.dumps({"at": stamp, "deleted_key_copy": name,
                                    "in": where, "by": "dashboard"}) + "\n")
            push_event("delkey", {"name": name, "in": where, "at": stamp})
            return self._json({"ok": True, "deleted": name, "at": stamp})

        return self._json({"ok": False, "error": "not found"}, 404)

    def _export(self):
        if EXPORT_LOCK["running"]:
            return self._json({"ok": False, "error": "a backup is already being created"}, 409)
        EXPORT_LOCK["running"] = True
        try:
            r = bs.export_zip(EXPORTS_DIR,
                              include_keys=bool(ow.CFG.get("export_include_keys", True)))
        except OSError as e:
            r = {"ok": False, "error": f"export failed: {e}"}
        finally:
            EXPORT_LOCK["running"] = False
        if r.get("ok"):
            push_event("export", {"file": r["file"], "size_mb": r["size_mb"],
                                  "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        return self._json(r)

    def _import(self):
        if IMPORT_LOCK["running"]:
            return self._json({"ok": False, "error": "another import is running"}, 409)
        IMPORT_LOCK["running"] = True
        tmp_path = ""
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > bs.MAX_ENTRY_BYTES:
                return self._json({"ok": False, "error": "backup too large"}, 413)
            os.makedirs(EXPORTS_DIR, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(suffix=".zip", dir=EXPORTS_DIR)
            os.close(fd)
            remaining = n
            with open(tmp_path, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(bs.UPLOAD_CHUNK, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            r = bs.import_zip(tmp_path)
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            r = {"ok": False, "error": f"import failed: {e}"}
        finally:
            IMPORT_LOCK["running"] = False
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return self._json(r)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
