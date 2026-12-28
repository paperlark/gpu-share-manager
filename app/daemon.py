"""Secure loopback-only HTTP daemon serving both the local Web UI and CLI IPC."""
import hmac
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import hosts_store
from leases import describe
import platform_compat
from service_core import ServiceCore
from version import APP_VERSION

DEFAULT_PORT = 24088
WEB_INDEX = APP_DIR / "web" / "index.html"
MAX_BODY_BYTES = 1024 * 1024
NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def daemon_state_file() -> Path:
    return hosts_store.data_dir() / "daemon.json"


def daemon_lock_file() -> Path:
    return hosts_store.data_dir() / "daemon.lock"


def read_daemon_info():
    p = daemon_state_file()
    if not p.is_file():
        return None
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(info, dict) and info.get("port") and info.get("token"):
            return info
    except Exception:
        pass
    return None


def probe_daemon(timeout: float = 2.0):
    """Return live daemon info dict if daemon is running and responsive, else None."""
    info = read_daemon_info()
    if not info:
        return None
    url = f"http://127.0.0.1:{int(info['port'])}/api/health"
    req = urllib.request.Request(url, headers={"X-GPU-Token": info["token"]})
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read(65536).decode("utf-8"))
                if data.get("ok"):
                    info["health"] = data
                    return info
    except Exception:
        return None
    return None


def daemon_request(method: str, path: str, payload=None, *, timeout: float = 60.0) -> dict:
    info = probe_daemon(timeout=2.5)
    if not info:
        raise RuntimeError("后台服务未运行。请先执行 `gpu-share daemon start`（或在 Linux 启用 systemd 用户服务）。")
    url = f"http://127.0.0.1:{int(info['port'])}{path}"
    headers = {
        "X-GPU-Token": info["token"],
        "X-GPU-Requested": "1",
        "Accept": "application/json",
    }
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(8 * 1024 * 1024)
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read(65536).decode("utf-8", errors="replace")
        try:
            err = json.loads(raw).get("error") or raw
        except Exception:
            err = raw or str(exc)
        raise RuntimeError(err) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接本机守护服务：{exc.reason}") from exc


def _pick_port(preferred: int) -> int:
    if preferred:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LocalDaemonServer:
    def __init__(self, port: int = DEFAULT_PORT):
        self.preferred_port = int(port or DEFAULT_PORT)
        self.port = 0
        self.token = secrets.token_hex(32)
        self.core = ServiceCore()
        self.httpd = None
        self._lock_fp = None
        self._shutdown_event = threading.Event()

    def _valid_host(self, host_header: str) -> bool:
        allowed = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        return (host_header or "").strip().lower() in allowed

    def _valid_origin(self, origin_header: str) -> bool:
        if not origin_header:
            return True
        allowed = {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}
        return origin_header.strip().lower() in allowed

    def _is_authenticated(self, handler: BaseHTTPRequestHandler) -> bool:
        hdr = (handler.headers.get("X-GPU-Token") or "").strip()
        if hdr and hmac.compare_digest(hdr, self.token):
            return True
        raw_cookie = handler.headers.get("Cookie") or ""
        if raw_cookie:
            jar = http_cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
                m = jar.get("gpu_session")
                if m and hmac.compare_digest(m.value, self.token):
                    return True
            except Exception:
                pass
        return False

    def _make_handler(self):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _send_bytes(self, code: int, body: bytes, content_type: str, extra_headers=None):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                for k, v in (extra_headers or []):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, obj: dict):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self._send_bytes(code, raw, "application/json; charset=utf-8")

            def _read_json(self) -> dict:
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    raise ValueError("无效的请求体长度。")
                if length <= 0:
                    return {}
                if length > MAX_BODY_BYTES:
                    raise ValueError("请求体过大。")
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("请求 JSON 必须为对象。")
                return data

            def _check_security(self, *, is_post: bool = False) -> bool:
                if not daemon._valid_host(self.headers.get("Host", "")):
                    self._send_json(403, {"error": "禁止非本机 Host 访问。"})
                    return False
                if is_post and not daemon._valid_origin(self.headers.get("Origin", "")):
                    self._send_json(403, {"error": "禁止跨站来源调用本地接口。"})
                    return False
                return True

            def do_GET(self):
                if not self._check_security(is_post=False):
                    return
                parsed = urllib.parse.urlsplit(self.path)
                route = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                # Bootstrap browser session via /?token=... -> set HttpOnly SameSite=Strict cookie & strip URL token
                if route in ("/", "/index.html"):
                    q_tok = (qs.get("token") or [""])[0].strip()
                    if q_tok and hmac.compare_digest(q_tok, daemon.token):
                        cookie = f"gpu_session={daemon.token}; HttpOnly; SameSite=Strict; Path=/"
                        self._send_bytes(302, b"", "text/plain; charset=utf-8",
                                         [("Set-Cookie", cookie), ("Location", "/")])
                        return
                    if not daemon._is_authenticated(self):
                        html = (
                            "<!doctype html><meta charset='utf-8'>"
                            "<title>GPU 共享管理器 · 需要本地授权访问</title>"
                            "<body style='font-family:system-ui,sans-serif;max-width:520px;margin:80px auto;padding:24px;color:#1b2434'>"
                            "<h2>本地安全校验未通过</h2>"
                            "<p>为防止其他网页跨站调用本机接口，请通过命令行打开带令牌的安全入口：</p>"
                            "<pre style='background:#f2f5fa;padding:12px;border-radius:8px'>gpu-share web</pre>"
                            "</body>"
                        ).encode("utf-8")
                        self._send_bytes(401, html, "text/html; charset=utf-8")
                        return
                    if not WEB_INDEX.is_file():
                        self._send_bytes(404, b"Web UI file missing", "text/plain; charset=utf-8")
                        return
                    self._send_bytes(200, WEB_INDEX.read_bytes(), "text/html; charset=utf-8")
                    return

                if not daemon._is_authenticated(self):
                    self._send_json(401, {"error": "未授权：缺少有效的本地访问令牌。"})
                    return

                try:
                    if route == "/api/health":
                        self._send_json(200, {
                            "ok": True, "pid": os.getpid(), "port": daemon.port,
                            "app_version": APP_VERSION,
                            "platform": "windows" if platform_compat.IS_WINDOWS else "linux",
                        })
                    elif route == "/api/state":
                        self._send_json(200, daemon.core.get_state())
                    elif route == "/api/peers":
                        self._send_json(200, daemon.core.list_peers())
                    elif route == "/api/easytier":
                        ref = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                        self._send_json(200, daemon.core.easytier_info(refresh=ref))
                    elif route == "/api/borrower/status":
                        self._send_json(200, daemon.core.borrower_status())
                    elif route == "/api/files/list":
                        self._send_json(200, daemon.core.files_list())
                    elif route == "/api/update":
                        self._send_json(200, daemon.core.check_update())
                    else:
                        self._send_json(404, {"error": "未知接口：" + route})
                except Exception as exc:
                    self._send_json(400, {"error": describe(exc)})

            def do_POST(self):
                if not self._check_security(is_post=True):
                    return
                if not daemon._is_authenticated(self):
                    self._send_json(401, {"error": "未授权：缺少有效的本地访问令牌。"})
                    return
                if not (self.headers.get("X-GPU-Token") or self.headers.get("X-GPU-Requested")):
                    self._send_json(403, {"error": "缺少防跨站请求头。"})
                    return

                route = urllib.parse.urlsplit(self.path).path
                try:
                    body = self._read_json()
                    if route == "/api/shutdown":
                        self._send_json(200, {"ok": True})
                        threading.Thread(target=daemon.request_stop, daemon=True).start()
                        return
                    elif route == "/api/peers/alias":
                        res = daemon.core.set_device_alias(body.get("peer_id", ""), body.get("alias", ""))
                    elif route == "/api/easytier/config":
                        res = daemon.core.easytier_set_config(
                            custom_relay=body.get("custom_relay"),
                            preferred_relay=body.get("preferred_relay"),
                            default_lock_device=body.get("default_lock_device"),
                        )
                    elif route == "/api/leases/et-unbind":
                        res = daemon.core.easytier_unbind(body.get("unit", ""))
                    elif route == "/api/leases/et-lock":
                        res = daemon.core.easytier_set_lock(body.get("unit", ""), bool(body.get("lock_device", True)))
                    elif route == "/api/hosts/scan":
                        res = daemon.core.scan_ssh(body.get("extra_files") or [])
                    elif route == "/api/hosts/probe":
                        res = daemon.core.probe_host(body.get("ssh_host", ""), body.get("ssh_config", ""))
                    elif route == "/api/hosts/probe-local":
                        res = daemon.core.probe_local_host(body.get("id", ""))
                    elif route == "/api/hosts/import-ssh":
                        res = daemon.core.import_ssh_entry(
                            body.get("alias", ""), body.get("hostname", ""),
                            int(body.get("port") or 22), body.get("user", ""), body.get("identity_file", ""),
                        )
                    elif route == "/api/hosts/save":
                        res = daemon.core.save_host(body.get("host") or body)
                    elif route == "/api/hosts/delete":
                        res = daemon.core.delete_host(body.get("id", ""))
                    elif route == "/api/hosts/refresh-gpus":
                        res = daemon.core.refresh_host_gpus(body.get("id", ""))
                    elif route == "/api/leases/grant":
                        res = daemon.core.grant_direct(
                            body,
                            wait_live=bool(body.get("wait_live", True)),
                            timeout=float(body.get("timeout", 45.0)),
                        )
                    elif route == "/api/leases/code":
                        res = daemon.core.get_code(body.get("unit", ""))
                    elif route == "/api/leases/adjust":
                        res = daemon.core.adjust(
                            body.get("unit", ""), int(body.get("revision", 0)),
                            int(body.get("minutes", 0)), bool(body.get("unlimited", False)),
                        )
                    elif route == "/api/leases/adjust-gpus":
                        res = daemon.core.adjust_gpus(
                            body.get("unit", ""), int(body.get("revision", 0)), str(body.get("gpus", "")),
                        )
                    elif route == "/api/leases/attach-backup":
                        res = daemon.core.attach_backup(
                            body.get("unit", ""),
                            backup_kind=str(body.get("backup_kind") or ""),
                            peer_ip=str(body.get("peer_ip") or ""),
                            et_relay=str(body.get("et_relay") or ""),
                        )
                    elif route == "/api/leases/revoke":
                        res = daemon.core.revoke(body.get("unit", ""), delete=bool(body.get("delete", False)))
                    elif route == "/api/leases/revoke-all":
                        res = daemon.core.revoke_all()
                    elif route == "/api/monitor/live":
                        res = daemon.core.monitor_live(
                            str(body.get("source_kind") or "host"),
                            str(body.get("target") or ""),
                            int(body.get("window_sec") or 3600),
                        )
                    elif route == "/api/monitor/history":
                        res = daemon.core.monitor_history(
                            str(body.get("source_kind") or "host"),
                            str(body.get("target") or ""),
                            int(body.get("window_sec") or 3600),
                        )
                    elif route == "/api/files/scan":
                        res = daemon.core.files_scan(body.get("unit", ""))
                    elif route == "/api/files/page":
                        res = daemon.core.files_page(body.get("unit", ""), int(body.get("index") or 0), body.get("disk", ""))
                    elif route == "/api/files/purge":
                        res = daemon.core.files_purge(body.get("unit", ""), body.get("token", ""), body.get("disk", ""))
                    elif route == "/api/borrower/peek":
                        res = daemon.core.borrower_peek(body.get("code", ""))
                    elif route == "/api/borrower/import":
                        res = daemon.core.borrower_import(body.get("code", ""), body.get("alias", ""))
                    elif route == "/api/borrower/remove":
                        res = daemon.core.borrower_remove(body.get("alias", ""))
                    elif route == "/api/borrower/test":
                        res = daemon.core.borrower_test(body.get("alias", ""))
                    elif route == "/api/borrower/stop-tunnel":
                        res = daemon.core.borrower_stop_tunnel(body.get("alias", ""))
                    else:
                        self._send_json(404, {"error": "未知接口：" + route})
                        return
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(400, {"error": describe(exc)})

        return Handler

    def start_background(self) -> dict:
        dd = hosts_store.data_dir()
        dd.mkdir(parents=True, exist_ok=True)
        lk_path = daemon_lock_file()
        self._lock_fp = lk_path.open("a+b")
        try:
            platform_compat.lock_file_nonblocking(self._lock_fp)
        except OSError as exc:
            self._lock_fp.close()
            self._lock_fp = None
            raise RuntimeError("当前数据目录已有 GPU 共享管理器守护进程在运行。") from exc

        self.port = _pick_port(self.preferred_port)
        self.core.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), self._make_handler())
        self.httpd.daemon_threads = True
        info = {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": self.port,
            "token": self.token,
            "started_at": time.time(),
            "app_version": APP_VERSION,
            "data_dir": str(dd),
        }
        platform_compat.write_private_file(
            daemon_state_file(),
            (json.dumps(info, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True).start()
        return info

    def request_stop(self):
        self._shutdown_event.set()
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:
                pass

    def stop(self):
        self.request_stop()
        if self.httpd is not None:
            try:
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None
        try:
            self.core.shutdown()
        finally:
            try:
                sf = daemon_state_file()
                if sf.is_file():
                    cur = json.loads(sf.read_text(encoding="utf-8"))
                    if cur.get("pid") == os.getpid():
                        sf.unlink(missing_ok=True)
            except Exception:
                pass
            if self._lock_fp is not None:
                try:
                    self._lock_fp.close()
                except Exception:
                    pass
                self._lock_fp = None

    def serve_forever(self):
        info = self.start_background()
        url = f"http://127.0.0.1:{info['port']}/?token={info['token']}"
        print(f"GPU 共享管理器守护进程已启动 (v{APP_VERSION}, PID {os.getpid()})", flush=True)
        print(f"数据目录: {info['data_dir']}", flush=True)
        print(f"本地管理页: {url}", flush=True)

        def _on_signal(signum, frame):
            self.request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass
        try:
            while not self._shutdown_event.is_set():
                self._shutdown_event.wait(0.5)
        finally:
            self.stop()


def main():
    import argparse
    p = argparse.ArgumentParser(description="GPU Share Manager local daemon")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--data-dir", default="")
    args = p.parse_args()
    if args.data_dir:
        os.environ["GPU_MANAGER_DATA_DIR"] = args.data_dir
    srv = LocalDaemonServer(port=args.port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
