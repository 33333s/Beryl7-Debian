#!/usr/bin/env python3
"""GL-MT3600BE Native Debian WebUI HTTP server and REST API (adapted from er2-debian, MIT)."""

import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BACKEND_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_DIR))

from firewall_mgr import load_firewall_config, save_firewall_config
from system_ops import (
    apply_saved_hw_config,
    enter_safe_mode,
    guard_begin,
    guard_end,
    guard_pending,
    flush_conntrack,
    get_conntrack_entries,
    get_cpu_status,
    get_firewall_and_ports,
    get_logs,
    get_network_status,
    get_ports_status,
    get_accel_status,
    get_storage_status,
    get_wifi_status,
    get_system_info,
    storage_action,
    update_cpu_config,
    update_network_config,
    update_accel_config,
    update_ports_config,
    update_wifi_config,
)
from telemetry import TelemetryCollector
import services

FRONTEND_DIR = BACKEND_DIR.parent / "frontend"
mimetypes.add_type("image/svg+xml", ".svg")
AUTH_CONFIG_FILE = Path("/etc/mt3600be-webui/auth.json")
SESSION_TTL = 86400 * 7
SESSIONS: dict[str, float] = {}  # token -> expiry on time.monotonic() (immune to the NTP jump at boot)
COLLECTOR = TelemetryCollector(history_len=90)


def _hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000).hex()


def load_auth_config() -> dict:
    AUTH_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not AUTH_CONFIG_FILE.exists():
        salt = secrets.token_hex(16)
        cfg = {
            "username": "root",
            "salt": salt,
            "password_hash": _hash_pw("debian", salt),
            "auth_required": True,
        }
        AUTH_CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.chmod(AUTH_CONFIG_FILE, 0o600)
        return cfg
    return json.loads(AUTH_CONFIG_FILE.read_text(encoding="utf-8"))


def verify_login(username: str, password: str) -> bool:
    cfg = load_auth_config()
    if username != cfg.get("username", "root"):
        return False
    expected = cfg.get("password_hash", "")
    actual = _hash_pw(password, cfg.get("salt", ""))
    return hmac.compare_digest(expected, actual)


def change_password(new_password: str) -> None:
    cfg = load_auth_config()
    salt = secrets.token_hex(16)
    cfg["salt"] = salt
    cfg["password_hash"] = _hash_pw(new_password, salt)
    AUTH_CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.chmod(AUTH_CONFIG_FILE, 0o600)


class MTHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Keep journal quiet except errors
        pass

    def _send_json(self, obj: dict, status: int = 200, extra_headers: list | None = None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 2 * 1024 * 1024:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _is_authenticated(self) -> bool:
        cfg = load_auth_config()
        if not cfg.get("auth_required", True):
            return True
        raw_cookie = self.headers.get("Cookie", "")
        c = cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return False
        morsel = c.get("mt_session")
        if not morsel:
            return False
        tok = morsel.value
        exp = SESSIONS.get(tok, 0.0)
        if exp > time.monotonic():
            return True
        SESSIONS.pop(tok, None)
        return False

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        target = (FRONTEND_DIR / rel_path).resolve()
        if not str(target).startswith(str(FRONTEND_DIR.resolve())) or not target.is_file():
            target = (FRONTEND_DIR / "index.html").resolve()
        data = target.read_bytes()
        ctype, _ = mimetypes.guess_type(str(target))
        self.send_response(200)
        self.send_header("Content-Type", (ctype or "application/octet-stream") + ("; charset=utf-8" if (ctype or "").startswith(("text/", "application/javascript")) else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            return self._serve_static(path)

        if path == "/api/auth/status":
            cfg = load_auth_config()
            return self._send_json({
                "authenticated": self._is_authenticated(),
                "auth_required": cfg.get("auth_required", True),
                "username": cfg.get("username", "root"),
            })

        if not self._is_authenticated():
            return self._send_json({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            if path == "/api/telemetry":
                return self._send_json(COLLECTOR.get_snapshot())
            if path == "/api/overview":
                snap = COLLECTOR.get_snapshot()
                return self._send_json({
                    "telemetry": snap,
                    "system": get_system_info(),
                    "ports": get_ports_status(),
                    "wifi": get_wifi_status(),
                })
            if path == "/api/accel":
                return self._send_json(get_accel_status())
            if path == "/api/cpu":
                return self._send_json(get_cpu_status())
            if path == "/api/storage":
                return self._send_json(get_storage_status())
            if path == "/api/wifi":
                return self._send_json(get_wifi_status())
            if path == "/api/ports":
                return self._send_json(get_ports_status())
            if path == "/api/network":
                return self._send_json(get_network_status())
            if path == "/api/services":
                return self._send_json(services.status())
            if path == "/api/firewall":
                return self._send_json(get_firewall_and_ports())
            if path == "/api/conntrack":
                lim = int(qs.get("limit", ["150"])[0])
                return self._send_json(get_conntrack_entries(limit=lim))
            if path == "/api/system":
                return self._send_json(get_system_info())
            if path == "/api/logs":
                src = qs.get("source", ["dmesg"])[0]
                lines = int(qs.get("lines", ["120"])[0])
                return self._send_json({"source": src, "text": get_logs(src, lines)})
            return self._send_json({"ok": False, "error": "Not found"}, status=404)
        except Exception as e:
            return self._send_json({"ok": False, "error": str(e)}, status=500)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        data = self._read_json()

        if path == "/api/auth/login":
            user = str(data.get("username", "root"))
            pw = str(data.get("password", ""))
            if verify_login(user, pw):
                tok = secrets.token_urlsafe(32)
                SESSIONS[tok] = time.monotonic() + SESSION_TTL
                hdr = [("Set-Cookie", f"mt_session={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}")]
                return self._send_json({"ok": True, "username": user}, extra_headers=hdr)
            return self._send_json({"ok": False, "error": "用户名或密码错误"}, status=401)

        if path == "/api/auth/logout":
            hdr = [("Set-Cookie", "mt_session=; Path=/; HttpOnly; Max-Age=0")]
            return self._send_json({"ok": True}, extra_headers=hdr)

        if not self._is_authenticated():
            return self._send_json({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            if path == "/api/accel":
                return self._send_json(update_accel_config(data))
            if path == "/api/cpu":
                return self._send_json(update_cpu_config(data))
            if path == "/api/storage":
                return self._send_json(storage_action(data))
            if path == "/api/wifi":
                return self._send_json(update_wifi_config(data))
            if path == "/api/ports":
                return self._send_json(update_ports_config(data))
            if path == "/api/network":
                return self._send_json(update_network_config(data))
            if path == "/api/services":
                return self._send_json(services.update(data))
            if path == "/api/firewall":
                cfg = load_firewall_config()
                for k in (
                    "nat_enabled", "nat_type", "wan_ifaces", "lan_ifaces", "ppe_offload_mode",
                    "ppe_devices", "syn_flood_protect", "wan_allow_ping",
                    "wan_allow_ssh", "wan_allow_webui", "mss_clamping",
                    "port_forwards", "custom_rules",
                ):
                    if k in data:
                        cfg[k] = data[k]
                res = save_firewall_config(cfg, apply_now=True)
                res["state"] = get_firewall_and_ports()
                return self._send_json(res)
            if path == "/api/conntrack/flush":
                return self._send_json(flush_conntrack())
            if path == "/api/system/password":
                new_pw = str(data.get("password", ""))
                if len(new_pw) < 4:
                    return self._send_json({"ok": False, "error": "密码至少 4 位"})
                change_password(new_pw)
                return self._send_json({"ok": True})
            if path == "/api/system/reboot":
                subprocess.Popen(["sh", "-c", "sleep 1 && reboot"])
                return self._send_json({"ok": True, "message": "正在重启设备..."})
            return self._send_json({"ok": False, "error": "Not found"}, status=404)
        except Exception as e:
            return self._send_json({"ok": False, "error": str(e)}, status=500)


def main():
    port = int(os.environ.get("MT_WEBUI_PORT", "80"))
    host = os.environ.get("MT_WEBUI_HOST", "0.0.0.0")
    load_auth_config()
    # Crash guard: a marker left behind means the last risky apply never returned
    # (hang -> watchdog/softlockup reset). Fall back to safe settings before applying.
    pending = guard_pending()
    if pending:
        print(f"WebUI: previous apply did not complete ({pending}) -> safe mode", flush=True)
        enter_safe_mode(pending)
        guard_end()
    # Apply firewall (live ruleset may include PPE HW offload) and saved CPU/fan/LED/IRQ settings
    guard_begin("boot: firewall + hw config apply")
    fw = services.sync_firewall(load_firewall_config())  # VPN / UPnP / SQM / isolation keys
    save_firewall_config(fw, apply_now=True)
    apply_saved_hw_config()
    threading.Timer(60.0, guard_end).start()  # survived a minute -> settings are good

    def _on_term(signum, frame):
        # a clean stop (reboot / restart) proves the box did not hang: don't let a pending
        # guard (e.g. a reboot within the first minute) push the next boot into safe mode
        guard_end()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_term)
    COLLECTOR.start()
    server = ThreadingHTTPServer((host, port), MTHandler)
    print(f"MT3600BE WebUI listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        COLLECTOR.stop()
        server.server_close()


if __name__ == "__main__":
    main()
