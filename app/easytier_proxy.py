"""OpenSSH ProxyCommand helper for built-in rootless EasyTier links (Windows & Linux).

Usage (written automatically into ~/.ssh/config by gpu-share-manager):
  ProxyCommand "<python>" "<app>/easytier_proxy.py" "<alias>"

Starts or reuses the per-alias detached easytier-core --no-tun tunnel,
completes the 0-RTT authenticated device-lock handshake (GPE1), and splices
stdin/stdout to the host SSH stream with 64 KiB chunks.
"""
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import time

APP_DIR = str(Path(__file__).resolve().parent)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import easytier_engine


def _set_binary_stdio():
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)
        msvcrt.setmode(1, os.O_BINARY)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("对端在设备校验阶段关闭了连接（请确认机主授权仍在生效）。")
        buf.extend(chunk)
    return bytes(buf)


def _connect_and_handshake(
    alias: str,
    local_port: int,
    room_secret: str,
    timeout: float = 24.0,
    ts_id: str = "",
) -> socket.socket:
    dev_id = easytier_engine.get_or_create_device_id()
    dev_name = easytier_engine.local_device_name()
    started = time.monotonic()
    deadline = started + timeout
    restarted = False
    cur_port = int(local_port)
    last_err = None
    while time.monotonic() < deadline:
        sock = None
        try:
            rem = max(1.0, min(3.0, deadline - time.monotonic()))
            sock = socket.create_connection(("127.0.0.1", cur_port), timeout=rem)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(max(1.5, min(5.0, deadline - time.monotonic())))
            sock.sendall(easytier_engine.pack_handshake(room_secret, dev_id, dev_name, ts_id=ts_id))
            status = _recv_exact(sock, 1)
            if status == b"\x00":
                sock.settimeout(None)
                return sock
            if status == b"\x01":
                elen = struct.unpack(">H", _recv_exact(sock, 2))[0]
                if elen > 1024:
                    raise RuntimeError("主机返回了异常的错误信息长度")
                msg = _recv_exact(sock, elen).decode("utf-8", errors="replace")
                sock.close()
                raise PermissionError(msg)
            sock.close()
            raise RuntimeError("主机返回了未知握手状态")
        except PermissionError:
            raise
        except Exception as exc:
            last_err = exc
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            # Auto-heal a dead or disconnected client tunnel (e.g. after laptop sleep/wake or Wi-Fi switch)
            if not restarted and timeout >= 12.0 and (time.monotonic() - started) >= 8.0 and (deadline - time.monotonic()) >= 6.0:
                restarted = True
                try:
                    cst = easytier_engine.client_tunnel_status(alias)
                    # Public relays can remain reachable after the host has restarted.
                    # Do not interrupt a visible host, or another SSH client's repair.
                    if cst.get("running") and cst.get("local_port") != cur_port:
                        cur_port = int(cst["local_port"])
                        continue
                    if not cst.get("running") or not cst.get("host_visible"):
                        nst = easytier_engine.ensure_client_tunnel(
                            alias, wait_ready=5.0, force_restart=True, expected_pid=cst.get("pid") or 0,
                        )
                        cur_port = int(nst["local_port"])
                        continue
                except Exception:
                    pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
    raise RuntimeError(f"无法通过 EasyTier 连接到机主主机（请确认机主在线且授权生效）：{last_err}")


def _connect_ts_fallback(fb: dict, timeout: float = 6.0) -> socket.socket:
    host = str(fb.get("host") or "").strip()
    port = int(fb.get("port") or 0)
    if not host or not (1 <= port <= 65535):
        raise RuntimeError("Tailscale 备用通道地址无效。")
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(None)
    return sock


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        sys.stderr.write("Usage: easytier_proxy.py <alias>\n")
        return 2
    _set_binary_stdio()
    try:
        alias = easytier_engine.validate_alias(args[0])
        cfg = easytier_engine.load_client_et_config(alias)
        if not cfg:
            raise RuntimeError(f"找不到连接「{alias}」的 EasyTier 配置，请重新导入连接码。")
        if cfg.get("data_dir"):
            os.environ.setdefault("GPU_MANAGER_DATA_DIR", str(cfg["data_dir"]))
        ts_fb = cfg.get("ts_fallback") if isinstance(cfg.get("ts_fallback"), dict) and cfg["ts_fallback"].get("host") else None
        passive = os.environ.get("GPU_MANAGER_MONITOR_PASSIVE") == "1"
        if passive:
            # Background monitoring must never start or repair a stopped user tunnel.
            st = easytier_engine.client_tunnel_status(alias)
            if not st.get("running"):
                return 2
        ts_id = easytier_engine.local_tailscale_self_id()
        try:
            wait_sec = 6.0 if ts_fb else 14.0
            hs_sec = 7.0 if ts_fb or passive else 24.0
            if not passive:
                st = easytier_engine.ensure_client_tunnel(alias, wait_ready=wait_sec)
            sock = _connect_and_handshake(alias, int(st["local_port"]), str(cfg["room_secret"]), timeout=hs_sec, ts_id=ts_id)
        except PermissionError:
            raise
        except Exception as et_exc:
            if not ts_fb:
                raise
            sys.stderr.write("[GPU Share] EasyTier 通道暂不可达，自动切换至 Tailscale 备用通道…\n")
            sys.stderr.flush()
            try:
                sock = _connect_ts_fallback(ts_fb, timeout=6.0)
            except Exception as fb_exc:
                raise RuntimeError(
                    f"EasyTier 与 Tailscale 备用通道均连接失败（EasyTier: {et_exc}；Tailscale: {fb_exc}）"
                ) from fb_exc
    except Exception as exc:
        sys.stderr.write(f"[GPU Share EasyTier] {exc}\n")
        sys.stderr.flush()
        return 2

    done = threading.Event()

    def _stdin_to_sock():
        try:
            while not done.is_set():
                data = os.read(0, 65536)
                if not data:
                    break
                sock.sendall(data)
        except OSError:
            done.set()
        finally:
            # Half-close write side only so remaining stdout from the SSH server still drains cleanly.
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _sock_to_stdout():
        try:
            while not done.is_set():
                data = sock.recv(65536)
                if not data:
                    break
                view = memoryview(data)
                written = 0
                while written < len(data):
                    n = os.write(1, view[written:])
                    if n <= 0:
                        return
                    written += n
        except OSError:
            pass
        finally:
            done.set()

    t1 = threading.Thread(target=_stdin_to_sock, daemon=True)
    t2 = threading.Thread(target=_sock_to_stdout, daemon=True)
    t1.start()
    t2.start()
    while not done.is_set():
        done.wait(0.2)
    try:
        sock.close()
    except OSError:
        pass
    t2.join(timeout=0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
