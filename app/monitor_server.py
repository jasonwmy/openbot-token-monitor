#!/usr/bin/env python3
"""Serves the OpenBot Monitor live at http://localhost:8799 with Kill/Retry buttons.

GET  /            live dashboard (regenerated every request)
POST /api/kill    {"pid": N}   stops a process listed on the page
POST /api/start   {"app": label} restarts a known stopped app
"""
import json
import os
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__)) or os.getcwd()
import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location("openbot_watch", os.path.join(HERE, "monitor_watch.py"))
ow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ow)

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


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode())

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            d = ow.collect()
            html = ow.render(d, interactive=True).encode()
            return self._send(200, html, "text/html")
        if self.path == "/files":
            d = ow.collect()
            html = ow.render_files(d, interactive=True).encode()
            return self._send(200, html, "text/html")
        if self.path == "/saved":
            d = ow.collect()
            html = ow.render_inventory(d, interactive=True).encode()
            return self._send(200, html, "text/html")
        if self.path == "/api/health":
            return self._json({"ok": True})
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json({"ok": False, "error": "bad json"}, 400)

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
            subprocess.Popen(["open", real])
            return self._json({"ok": True, "opened": real})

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

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
