"""Loopback IPC client shared by the CLI and the daemon."""
import json
from pathlib import Path

import hosts_store

DEFAULT_PORT = 24088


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


def _request(info, method, path, payload, timeout, limit):
    # Direct loopback only. Never route the local token through a proxy or redirect.
    from http.client import HTTPConnection, HTTPException

    port = int(info["port"])
    headers = {
        # The daemon validates the exact host:port, even for HTTP's default port.
        "Host": f"127.0.0.1:{port}",
        "X-GPU-Token": info["token"],
        "X-GPU-Requested": "1",
        "Accept": "application/json",
    }
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method.upper(), path, body, headers)
        with conn.getresponse() as resp:
            if resp.status != 200:
                raw = resp.read(65536).decode("utf-8", errors="replace")
                try:
                    err = json.loads(raw).get("error") or raw
                except (ValueError, AttributeError):
                    err = raw or resp.reason
                raise RuntimeError(err)
            raw = resp.read(limit)
            return json.loads(raw.decode("utf-8")) if raw else {}
    except (OSError, HTTPException) as exc:
        raise RuntimeError(f"无法连接本机守护服务：{exc}") from exc
    finally:
        conn.close()


def probe_daemon(timeout: float = 2.0):
    """Return live daemon info dict if daemon is running and responsive, else None."""
    info = read_daemon_info()
    if not info:
        return None
    try:
        data = _request(info, "GET", "/api/health", None, timeout, 65536)
        if data.get("ok"):
            info["health"] = data
            return info
    except Exception:
        return None
    return None


def daemon_request(method: str, path: str, payload=None, *, timeout: float = 60.0, info=None) -> dict:
    if info is None:
        info = probe_daemon(timeout=2.5)
    if not info:
        raise RuntimeError("后台服务未运行。请先执行 `gpu-share daemon start`（或在 Linux 启用 systemd 用户服务）。")
    return _request(info, method, path, payload, timeout, 8 * 1024 * 1024)
