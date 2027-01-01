"""Desktop controller for the GPU gateways using encrypted one-shot connection codes."""
import base64
from contextlib import contextmanager
from functools import partial
import importlib.util
import ipaddress
import json
from pathlib import Path
import queue
import threading
import time

import hosts_store
from lease_state import (
    CLOSED, CONTROLLER, UNIT, data_root, describe, is_generic_peer_host, public_row, validate_unit,
)

PROBE = Path(__file__).with_name("file_probe.py")
spec = importlib.util.spec_from_file_location("gateway", CONTROLLER)
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)


def make_ephemeral_key():
    """Generate a per-grant Ed25519 keypair in temp dir and return (public_key, fingerprint, private_key)."""
    import hashlib
    import subprocess as sp
    import tempfile
    import platform_compat

    keygen_bin = platform_compat.find_exe("ssh-keygen", "ssh-keygen")
    with tempfile.TemporaryDirectory(dir=hosts_store.tmp_dir()) as d:
        k = Path(d) / "grant_key"
        sp.run(
            [keygen_bin, "-q", "-t", "ed25519", "-N", "", "-C", "gpu-link", "-f", str(k)],
            stdin=sp.DEVNULL, capture_output=True, timeout=10, check=True, **platform_compat.sp_kwargs(),
        )
        priv = k.read_text(encoding="ascii")
        pub_parts = k.with_suffix(".pub").read_text(encoding="ascii").strip().split()
        blob = base64.b64decode(pub_parts[1], validate=True)
        fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
        return f"{pub_parts[0]} {pub_parts[1]}", fp, priv


def data_dir():
    return hosts_store.data_dir()


@contextmanager
def _host_editor(target, manager):
    """离线命令也要遵守桌面端和后台持有的主机锁。"""
    if manager is not None:
        with manager.guard:
            yield manager
        return
    root = data_root(target)
    root.mkdir(parents=True, exist_ok=True)
    with (root / "manager.lock").open("a+b") as lock:
        try:
            hosts_store.lock_file_nonblocking(lock)
        except OSError as exc:
            raise RuntimeError("该主机正由另一管理器负责，请在该管理器中修改。") from exc
        config = hosts_store.load_hosts().get(target)
        yield Manager(root, target, config=config) if config else None


def edit_host(target, host, manager=None, *, expected=None):
    """共享写入入口。host 为 None 时移除配置，保留历史。"""
    cfg = hosts_store.normalize_host(host) if host is not None else None
    if cfg and cfg["id"] != target:
        raise ValueError("主机标识不一致。")
    with _host_editor(target, manager) as owner:
        if expected is not None and (not owner or owner.config != expected):
            raise ValueError("探测期间主机配置已变化，请重新刷新。")
        if owner:
            old = hosts_store.workspace_origin(owner.config)
            moved = cfg is None or old != hosts_store.workspace_origin(cfg)
            if owner.has_active() and (moved or cfg["port"] != owner.config["port"]):
                raise ValueError("该主机仍有生效中或待核实的授权，请先撤销后再移除主机或修改连接、根目录和端口。")
            # 旧记录没有主目录快照。在变更原配置前一次性补齐，不覆盖已有快照。
            if moved and any(not r.get("workspace_origin") for r in owner.rows.values()):
                owner.save({u: dict(r, workspace_origin=r.get("workspace_origin") or old)
                            for u, r in owner.rows.items()})
        if cfg is None:
            hosts_store.remove_host(target)
            if manager is not None:
                manager.stop_event.set()
            return
        saved = hosts_store.upsert_host(cfg)
        if owner:
            owner.config = saved
        return saved


def refresh_inventory(cfg, probed, manager=None):
    """桌面端、Web 和离线 CLI 的刷新方式保持一致，只替换显卡清单与卡池。"""
    count = int(probed["gpu_count"])
    inventory = probed["gpu_inventory"]
    pool = hosts_store.refreshed_gpu_pool(cfg, count, inventory)
    updated = dict(cfg, gpu_count=count, gpu_inventory=inventory,
                   gpu_model=probed["gpu_model"], enabled_gpus=pool)
    return edit_host(cfg["id"], updated, manager, expected=cfg)


def audit(unit, stop=False, *, target):
    """Read successful authentication events only for this service. Do not store log contents."""
    validate_unit(unit)
    cmd = r'''
import os, sys, json, time, subprocess as sp
name, stop, username = sys.argv[1:]
svc = name + ".service"
def state():
    return sp.run(["systemctl","--user","is-active",svc], capture_output=True,text=True).stdout.strip()
runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
root = os.path.join(runtime_dir, name)
if stop == "1" and state() not in ("inactive","failed"):
    sp.run(["systemctl","--user","stop",svc],stdout=sp.DEVNULL,stderr=sp.DEVNULL)
    for _ in range(15):
        if state() in ("inactive","failed") and not os.path.exists(root):
            break
        time.sleep(0.1)
s = state()
if s not in ("inactive", "failed", "active", "activating","deactivating"):
    raise SystemExit("Cannot verify service")
result = {"closed":s in ("inactive","failed") and not os.path.exists(root), "ok":False}
try:
    rows=sp.check_output(["journalctl","--user","_SYSTEMD_USER_UNIT="+svc,"--no-pager",
                          "-o","json","--output-fields=MESSAGE"],timeout=6)
    for raw in rows.splitlines():
        row=json.loads(raw)
        msg=row.get("MESSAGE","")
        if isinstance(msg,str) and msg.startswith("Accepted publickey for " + username + " "):
            result["used"]=int(row["__REALTIME_TIMESTAMP"])/1000000
    result["ok"]=bool(rows.strip())
except Exception:
    pass
print(json.dumps(result))
'''
    user = gateway.target_config(target)["user"]
    out = gateway.owner(f"/usr/bin/python3 -IB - {unit} {int(stop)} {user}", cmd.encode(), target=target)
    return json.loads(out.splitlines()[-1])


def purge_remote(unit, extra_dirs, *, target, origin=None):
    """Safely delete the remote workspace and extra directories when deleting a record."""
    import subprocess as sp
    import platform_compat

    validate_unit(unit)
    cfg = hosts_store.workspace_config(gateway.target_config(target), origin)
    payload = PROBE.read_bytes() + f"\ndispatch_auto_purge({unit!r},{extra_dirs!r},{cfg!r})\n".encode("utf-8")
    cmd, env = gateway.owner_python_cmd(target, host_cfg=cfg)
    result = sp.run(cmd, input=payload, env=env,
                    stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=300, **platform_compat.sp_kwargs())
    if result.returncode:
        raise RuntimeError("无法连接组机清理工作目录，记录已保留。请检查网络后重试。")
    lines = result.stdout.decode(errors="replace").splitlines()
    data = json.loads(lines[-1]) if lines else {}
    if "error" in data:
        raise ValueError(data["error"])
    if not data.get("cleaned"):
        raise RuntimeError("未能确认组机工作目录已清理，记录已保留。")
    return data


class Session:
    def __init__(self):
        from concurrent.futures import Future

        self.stop = threading.Event()
        self.stopped = Future()
        self.change = None
        self.changes = queue.Queue()
        self.writers = set()
        self.writers_lock = threading.Lock()

    @property
    def changing(self):
        return self.change is not None and not self.change.done()

    def request_change(self, *command):
        from concurrent.futures import Future

        # 调用方持有 Manager.guard，每条授权同时只允许一次变更。
        self.change = Future()
        self.changes.put(command)
        return self.change

    def register_writer(self, writer):
        with self.writers_lock:
            self.writers.add(writer)

    def unregister_writer(self, writer):
        with self.writers_lock:
            self.writers.discard(writer)

    def close_all_writers(self, loop=None):
        with self.writers_lock:
            ws = list(self.writers)
        for w in ws:
            try:
                if loop is not None:
                    loop.call_soon_threadsafe(w.close)
                else:
                    w.close()
            except Exception:
                pass


def _norm_ip(raw_ip: str) -> str:
    s = str(raw_ip or "").split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(s)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return str(addr)
    except ValueError:
        return s


def _lan_wildcard_allowed(client_ip: str, bind_ip: str = "") -> bool:
    try:
        c = ipaddress.ip_address(_norm_ip(client_ip))
    except ValueError:
        return False
    b = None
    if bind_ip:
        try:
            b = ipaddress.ip_address(_norm_ip(bind_ip))
        except ValueError:
            b = None
    if c.is_loopback:
        return b is not None and b.is_loopback
    if isinstance(c, ipaddress.IPv4Address):
        return c.is_private and not c.is_link_local
    if c.is_link_local or c.is_multicast or c.is_unspecified:
        return False
    if c.is_private:
        return True
    if isinstance(b, ipaddress.IPv6Address):
        return c in ipaddress.IPv6Network((b, 48), strict=False)
    return False


class Listener:
    """Route a target's single TCP port by verified source IP (IPv4 or IPv6, or LAN wildcard)."""
    def __init__(self, bind_ip: str = ""):
        self.bind_ip = _norm_ip(bind_ip) if bind_ip else ""
        self.routes = {}
        self.server = None

    def dispatch(self, reader, writer):
        addr = writer.get_extra_info("peername")
        if not addr:
            writer.close()
            return
        ip = _norm_ip(addr[0])
        accept = self.routes.get(ip)
        if accept is None and "*" in self.routes:
            if _lan_wildcard_allowed(ip, self.bind_ip):
                accept = self.routes["*"]
        if accept is None:
            writer.close()
        else:
            accept(reader, writer)


class Manager:
    def __init__(self, root, target, *, config=None):
        self.target = target
        self.config = config if config is not None else gateway.target_config(target)
        self.root = Path(root)
        self.root.mkdir(exist_ok=True, parents=True)
        self.path = self.root / "history.json"
        self.events = queue.Queue()
        self.guard = threading.RLock()
        self.stop_event = threading.Event()
        self.preserve_on_stop = False
        self.preserve_for_upgrade = False
        self.workers = 0
        self.delete_after = set()
        self.opening = {}
        self.sessions = {}
        self.listeners = {}
        self.et_tunnels = {}
        self._warn_last = {}
        self.loop = None
        self.rows = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        for unit, row in self.rows.items():
            validate_unit(unit)
            row_target = row.get("target") or self.target
            if row_target != self.target:
                raise ValueError("授权历史与目标主机不符。")
            row["target"] = self.target
            if row["state"] not in CLOSED:
                row["state"] = "待核实"

    def reload_config(self):
        with self.guard:
            self.config = gateway.target_config(self.target)

    @property
    def busy(self):
        return self.workers > 0

    @property
    def pending(self):
        with self.guard:
            return self.workers > sum(row["state"] == "使用中" for row in self.rows.values())

    def has_active(self):
        with self.guard:
            return self.workers > 0 or any(r["state"] not in CLOSED for r in self.rows.values())

    def event_loop(self):
        import asyncio

        with self.guard:
            if self.loop is None:
                self.loop = asyncio.new_event_loop()
                self.listener_lock = asyncio.Lock()
                def serve(loop):
                    try:
                        loop.run_forever()
                    finally:
                        loop.close()
                threading.Thread(target=serve, args=(self.loop,), daemon=True).start()
            return self.loop

    _resume_retry_delays = (0, 5, 10, 15)

    def prepare_shutdown(self, preserve_for_resume=False, *, upgrade=False):
        """Persist every host's decision before any worker starts its final cleanup."""
        if preserve_for_resume:
            with self.guard:
                self.preserve_on_stop = True
                if upgrade:
                    self.preserve_for_upgrade = True
                changed = False
                rows = self.rows.copy()
                for unit, row in rows.items():
                    if row.get("state") == "使用中" and unit in self.sessions:
                        sess = self.sessions[unit]
                        if not sess.stop.is_set():
                            upd = dict(row, state="待核实", resume_on_start=True)
                            if upgrade or self.preserve_for_upgrade:
                                upd["resume_after_upgrade"] = True
                            rows[unit] = upd
                            changed = True
                if changed:
                    self.save(rows)
        else:
            with self.guard:
                changes = {
                    unit: dict(row, resume_on_start=False, resume_after_upgrade=False)
                    for unit, row in self.rows.items()
                    if row["state"] not in CLOSED and row.get("resume_on_start")
                }
                if changes:
                    self.save(dict(self.rows, **changes))
        self.stop_event.set()

    def shutdown(self, preserve_for_resume=False, *, upgrade=False):
        if not self.stop_event.is_set():
            self.prepare_shutdown(preserve_for_resume, upgrade=upgrade)
        deadline = time.monotonic() + (4.5 if preserve_for_resume else 60.0)
        while self.busy and time.monotonic() < deadline:
            time.sleep(.1)
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.loop.stop)

    def save(self, rows):
        import secrets
        import platform_compat

        tmp = self.root / f"history.{secrets.token_hex(4)}.tmp"
        try:
            # This atomic rewrite runs under the manager guard on every state change.
            tmp.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            platform_compat.replace_file(tmp, self.path)
            self.rows = rows
        finally:
            tmp.unlink(missing_ok=True)

    def update(self, unit, **fields):
        with self.guard:
            rows = self.rows.copy()
            rows[validate_unit(unit)] = dict(rows.get(unit, {}), **fields)
            self.save(rows)
            self.events.put(("row", unit))

    def rename_lease(self, unit, who, purpose):
        unit = validate_unit(unit)
        who_clean = str(who or "").strip()
        purpose_clean = str(purpose or "").strip()
        if not who_clean or len(who_clean) > 32:
            raise ValueError("使用人 / 备注不能为空，且不能超过 32 个字符。")
        if len(purpose_clean) > 100:
            raise ValueError("用途说明不能超过 100 个字符。")
        with self.guard:
            row = self.rows.get(unit)
            if not row:
                raise ValueError("找不到该授权记录。")
            if row.get("archived"):
                raise ValueError("归档历史目录记录不支持修改。")
            if not purpose_clean:
                purpose_clean = "自用" if row.get("role") == "自用" else "共享使用"
            rows = self.rows.copy()
            rows[unit] = dict(row, who=who_clean, purpose=purpose_clean)
            self.save(rows)
            self.events.put(("row", unit))
        return {"unit": unit, "who": who_clean, "purpose": purpose_clean}

    def sync_device_alias(self, peer_id, old_alias, new_alias):
        pid = str(peer_id or "").strip()
        if not pid:
            return
        old_a = str(old_alias or "").strip()
        new_a = str(new_alias or "").strip()

        def _strip_old(dev_str):
            s = str(dev_str or "").strip()
            if old_a and s.startswith(old_a + " (") and s.endswith(")"):
                inner = s[len(old_a) + 2 : -1].strip()
                if inner:
                    return inner
            return s

        def _apply(base_str):
            b = str(base_str or "").strip()
            if not new_a:
                return b
            if not b or is_generic_peer_host(b) or new_a.lower() == b.lower():
                return new_a
            return f"{new_a} ({b})"

        with self.guard:
            changed = False
            rows = self.rows.copy()
            for u, r in list(rows.items()):
                upd = None
                if str(r.get("peer_id") or "") == pid:
                    base = str(r.get("device_base") or "").strip() or _strip_old(r.get("device"))
                    new_dev = _apply(base)
                    upd = dict(r, device_base=base, device=new_dev)
                if str(r.get("ts_backup_peer_id") or "") == pid:
                    src_r = upd if upd is not None else r
                    bbase = str(src_r.get("ts_backup_device_base") or "").strip() or _strip_old(src_r.get("ts_backup_device"))
                    new_bdev = _apply(bbase)
                    upd = dict(src_r, ts_backup_device_base=bbase, ts_backup_device=new_bdev)
                if upd is not None:
                    rows[u] = upd
                    changed = True
            if changed:
                self.save(rows)

    def has_unit(self, unit):
        with self.guard:
            return unit in self.rows

    def snapshot_row(self, unit, *, required=False):
        """Copy one row under the same lock used for full snapshots."""
        with self.guard:
            row = self.rows[unit] if required else self.rows.get(unit)
            return dict(row) if row is not None else None

    def snapshot(self):
        with self.guard:
            return {u: dict(r) for u, r in self.rows.items()}

    def package(self, unit):
        from client_profile import validate_profile

        row = self.rows.get(validate_unit(unit), {})
        alias = validate_profile(row["profile_id"]) if "profile_id" in row else unit
        return self.root / (alias + ".zip")

    def _seal_code(self, profile_id, peer_id, code_payload):
        from client_profile import windows_protect

        binding = json.dumps(["code", profile_id, self.target, peer_id]).encode("utf-8")
        raw = json.dumps(code_payload, ensure_ascii=False).encode("utf-8")
        return base64.b64encode(windows_protect(raw, binding)).decode("ascii")

    def _seal_et_room(self, profile_id, peer_id, room_cfg):
        from client_profile import windows_protect

        binding = json.dumps(["et_room", profile_id, self.target, peer_id]).encode("utf-8")
        raw = json.dumps(room_cfg, ensure_ascii=False).encode("utf-8")
        return base64.b64encode(windows_protect(raw, binding)).decode("ascii")

    def _unseal_et_room(self, row):
        from client_profile import windows_protect

        sealed = row.get("sealed_et_room")
        profile_id = row.get("profile_id")
        peer_id = row.get("peer_id") or ""
        if not sealed or not profile_id:
            return None
        binding = json.dumps(["et_room", profile_id, self.target, peer_id]).encode("utf-8")
        raw = windows_protect(base64.b64decode(sealed, validate=True), binding, decrypt=True)
        return json.loads(raw.decode("utf-8"))

    def get_et_live_stats(self, unit):
        with self.guard:
            tunnel = self.et_tunnels.get(unit)
        if tunnel is None:
            return None
        return tunnel.query_stats()

    def reset_et_binding(self, unit):
        validate_unit(unit)
        with self.guard:
            row = self.rows.get(unit)
            has_et = bool(row and ((row.get("net_mode") or "") == "easytier" or (row.get("backup_mode") or "") == "easytier"))
            if not has_et:
                raise ValueError("该记录未启用 EasyTier 通道，无法重置设备绑定。")
            locked = bool(row.get("et_lock_device", True))
            fields = dict(
                et_bound_id="",
                et_bound_name="",
                et_blocked_count=0,
                et_last_blocked="",
            )
            if (row.get("net_mode") or "") == "easytier":
                fields["et_peer_ts_id"] = ""
                fields["device"] = "EasyTier · 等待首台设备接入并锁定" if locked else "EasyTier · 凭码接入（不限设备）"
            self.update(unit, **fields)
            session = self.sessions.get(unit)
            loop = self.loop
        if session is not None:
            session.close_all_writers(loop)

    def set_et_lock(self, unit, lock_device: bool):
        validate_unit(unit)
        locked = bool(lock_device)
        disconnect_session = None
        loop = None
        with self.guard:
            row = self.rows.get(unit)
            has_et = bool(row and ((row.get("net_mode") or "") == "easytier" or (row.get("backup_mode") or "") == "easytier"))
            if not has_et:
                raise ValueError("该记录未启用 EasyTier 通道。")
            is_primary_et = (row.get("net_mode") or "") == "easytier"
            bid = str(row.get("et_bound_id") or "").strip()
            bname = str(row.get("et_bound_name") or "").strip()
            if locked:
                if bid:
                    fields = {"et_lock_device": True}
                    if is_primary_et:
                        fields["device"] = f"EasyTier · {bname or '已绑定设备'}（已锁单机）"
                    self.update(unit, **fields)
                else:
                    fields = {"et_lock_device": True, "et_bound_name": ""}
                    if is_primary_et:
                        fields["device"] = "EasyTier · 等待首台设备接入并锁定"
                    self.update(unit, **fields)
                    disconnect_session = self.sessions.get(unit)
                    loop = self.loop
            else:
                fields = {"et_lock_device": False}
                if is_primary_et:
                    fields["device"] = f"EasyTier · {bname}（不限设备）" if bname else "EasyTier · 凭码接入（不限设备）"
                self.update(unit, **fields)
        if disconnect_session is not None:
            disconnect_session.close_all_writers(loop)

    def _rebuild_dual_code(self, unit, et_room, ts_bind, ts_port):
        """Re-encode the live lease's existing keypair/cert into a dual-channel GPU-KEY-V1 token."""
        row = self.snapshot_row(validate_unit(unit))
        if not row:
            raise ValueError("找不到该授权记录。")
        cur_code = self.get_connect_code(unit)
        import link_codec
        decoded = link_codec.decode_link(cur_code["token"])
        encoded = link_codec.encode_link(
            alias=decoded["suggested_alias"],
            hostname=et_room["hip"],
            user=decoded["user"],
            port=int(et_room["hp"]),
            host_key_alias=decoded["host_key_alias"],
            known_hosts=decoded["known_hosts"],
            cert_text=decoded["cert_text"],
            private_key=decoded["private_key"],
            net_mode="easytier",
            tag=decoded["tag"],
            et_config=et_room,
            ts_fallback={"h": str(ts_bind), "p": int(ts_port)},
        )
        code_payload = {
            "token": encoded["token"],
            "short4": encoded["short4"],
            "tag": encoded["tag"],
            "net_mode": "easytier",
            "has_ts_fallback": True,
        }
        sealed = self._seal_code(row["profile_id"], row.get("peer_id") or "", code_payload)
        return sealed, encoded["short4"], encoded["tag"], encoded["token"]

    def attach_backup(self, unit, backup_kind="", peer_ip="", et_relay=""):
        """Dynamically attach Tailscale backup to a live EasyTier lease, or EasyTier acceleration to a live Tailscale lease."""
        validate_unit(unit)
        with self.guard:
            row = self.rows.get(unit)
            session = self.sessions.get(unit)
            if (not row or row["state"] != "使用中" or session is None
                    or (session.stop.is_set() or self.stop_event.is_set()) or session.changing
                    or (row["expires"] is not None and row["expires"] <= time.time())):
                raise ValueError("授权状态已变化，只有使用中的授权可以加绑备用通道。")
            if row.get("backup_mode"):
                raise ValueError("该授权已开启双通道备份，无需重复绑定。")
            if not row.get("sealed_code") or not row.get("profile_id"):
                raise ValueError("该旧版授权不支持动态加绑备用通道，请新建授权。")
            nm = (row.get("net_mode") or "tailscale").lower()
            if nm == "easytier":
                kind = (str(backup_kind or "tailscale")).lower()
                if kind != "tailscale":
                    raise ValueError("EasyTier 授权仅支持加绑 Tailscale 备用通道。")
                peer = str(peer_ip or "").strip()
                if not peer:
                    raise ValueError("请选择要绑定的 Tailscale 设备。")
                if any((r.get("peer") == peer or r.get("ts_backup_peer") == peer) and r["state"] not in CLOSED
                       for u2, r in self.rows.items() if u2 != unit):
                    raise ValueError("该 Tailscale 设备在此主机已有生效中的授权，请先结束原授权或选择另一台设备。")
                from request_info import check_tailscale_peer
                node, ts_bind, is_self, ts_status = check_tailscale_peer(peer)
                return session.request_change(
                    "backup_ts", unit, 0,
                    {"peer_ip": peer, "peer_id": node["ID"], "ts_bind": ts_bind,
                     "is_self": is_self, "node": node, "ts_status": ts_status},
                )
            elif nm == "tailscale":
                kind = (str(backup_kind or "easytier")).lower()
                if kind != "easytier":
                    raise ValueError("Tailscale 授权仅支持加绑 EasyTier 高速备用通道。")
                rel = str(et_relay or "").strip()
                if rel and rel != "auto":
                    from easytier_config import validate_relay_url
                    validate_relay_url(rel)
                return session.request_change("backup_et", unit, 0, {"et_relay": rel})
            else:
                raise ValueError("局域网直连模式无需跨网备用通道。")

    def get_connect_code(self, unit):
        from client_profile import windows_protect

        row = self.snapshot_row(validate_unit(unit))
        if not row:
            raise ValueError("找不到该授权记录。")
        sealed = row.get("sealed_code")
        profile_id = row.get("profile_id")
        peer_id = row.get("peer_id") or ""
        if not sealed or not profile_id:
            raise ValueError("该旧版历史记录未包含连接码，请新建授权生成新版加密连接码。")
        binding = json.dumps(["code", profile_id, self.target, peer_id]).encode("utf-8")
        try:
            raw = windows_protect(base64.b64decode(sealed, validate=True), binding, decrypt=True)
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("无法解锁连接码，请在原中转机使用原账户或检查本地数据目录。") from exc
        data.setdefault("net_mode", row.get("net_mode") or "tailscale")
        return data

    def build_code(self, info, bind, port, client_private=None):
        """Create (or preserve on reopen) the AEAD-encrypted connection code."""
        ident = info.get("identity") or {}
        if ident.get("reused") and ident.get("sealed_code"):
            return
        if not client_private:
            return
        import link_codec
        from client_profile import validate_profile
        alias_id = validate_profile(info["profile_id"]) if "profile_id" in info else validate_unit(info["unit"])
        cfg = info.get("host_cfg") or gateway.target_config(self.target)
        def_alias = cfg.get("default_ssh_alias") or hosts_store.sanitize_alias(cfg["id"])
        tag = link_codec.make_tag(cfg.get("label", self.target), cfg.get("gpu_model", ""))
        kh = f"{alias_id} {gateway.ed25519(info['host'])}"
        cert_txt = info.get("certificate", "") if "profile_id" in info else ""
        et_room = info.get("et_room")
        link_host = et_room["hip"] if (info.get("net_mode") == "easytier" and et_room) else bind
        link_port = int(et_room["hp"]) if (info.get("net_mode") == "easytier" and et_room) else port
        encoded = link_codec.encode_link(
            alias=def_alias,
            hostname=link_host,
            user=cfg["user"],
            port=link_port,
            host_key_alias=alias_id,
            known_hosts=kh,
            cert_text=cert_txt,
            private_key=client_private,
            net_mode=info.get("net_mode", "tailscale"),
            tag=tag,
            et_config=et_room if info.get("net_mode") == "easytier" else None,
        )
        code_payload = {
            "token": encoded["token"],
            "short4": encoded["short4"],
            "tag": encoded["tag"],
            "net_mode": info.get("net_mode", "tailscale"),
        }
        sealed = self._seal_code(alias_id, ident.get("peer_id", ""), code_payload)
        ident.update(
            sealed_code=sealed,
            has_code=True,
            code_short=encoded["short4"],
            code_tag=encoded["tag"],
        )

    def activate(self, info, port):
        """Commit the new session and move the reusable identity in one history write."""
        unit = info["unit"]
        with self.guard:
            rows = self.rows.copy()
            source = info.get("source")
            if source and source != unit:
                # A simultaneous reopen/rotation must not revive a consumed identity.
                if source not in rows or rows[source].get("archived") or rows[source]["state"] not in CLOSED:
                    raise ValueError("原授权已变化，请刷新记录后重试。")
                old = rows[source].copy()
                old["workspace_owner"] = old.get("profile_id")
                if old["state"] == "待恢复":
                    old["state"] = "已停止"
                old.pop("resume_error", None)
                for field in ("profile_id", "sealed_profile", "sealed_code", "sealed_et_room", "has_code",
                              "public_key", "peer_id", "relay_ip", "reused", "resume_on_start", "resume_after_upgrade",
                              "ts_backup_peer_id", "ts_backup_bind", "et_bound_id", "et_peer_ts_id"):
                    old.pop(field, None)
                old["archived"] = True
                rows[source] = old
            if source == unit and (unit not in rows or rows[unit]["state"] not in CLOSED or rows[unit].get("archived")):
                raise ValueError("原授权已变化，请刷新记录后重试。")
            rows[unit] = dict(
                info.get("pending_row") or rows[unit],
                state="使用中",
                port=port,
                archived=False,
                resume_on_start=not bool(info.get("demo")),
                **info.get("identity", {}),
            )
            self.save(rows)
            info["committed"] = True
            self._release_opening(info.get("reservation"))
            self.events.put(("resumed" if info.get("auto_resumed") else "live", unit))

    def archive_event(self, unit, result):
        with self.guard:
            if unit not in self.rows:
                return
            row = self.rows[unit]
            used = max(row.get("used", 0), result.get("used", 0))
            fields = {"audit_ok": bool(result.get("ok")), "used": used}
            if any(row.get(k) != v for k, v in fields.items()):
                self.update(unit, **fields)

    def read_activity(self, unit):
        try:
            result = audit(unit, target=self.target)
            self.archive_event(unit, result)
            return result
        except Exception:
            self.archive_event(unit, {"ok": False})
            return None

    def delete_closed(self, unit, *, force=False):
        with self.guard:
            if self.rows[unit]["state"] not in CLOSED or (not force and self.pending and unit not in self.delete_after):
                raise RuntimeError("服务尚未确认关闭，暂不能删除。")
            path = self.package(unit)
            rows = self.rows.copy()
            del rows[unit]
            self.save(rows)
            self.events.put(("deleted", unit))
            try:
                path.unlink(missing_ok=True)
            except OSError:
                self.events.put(("error", "记录已删除，连接配置已失效。请关闭占用旧文件的程序后手动清理残留副本。"))

    def delete_record(self, unit):
        validate_unit(unit)
        with self.guard:
            row = self.rows.get(unit)
            if not row or row["state"] not in CLOSED or unit in self.opening or unit in self.sessions:
                raise RuntimeError("服务尚未确认关闭，暂不能删除。")
            reservation = self._reserve_opening([unit])
        try:
            return self.run_task(self.purge_and_delete, unit, reservation)
        except Exception:
            self._release_opening(reservation)
            raise

    def purge_and_delete(self, unit, reservation=None):
        try:
            self._purge_closed(unit)
        finally:
            self._release_opening(reservation)

    def _purge_closed(self, unit):
        row = self.snapshot_row(unit)
        if not row or row["state"] not in CLOSED:
            raise RuntimeError("记录状态已变化，请重新选择。")
        extra_dirs = hosts_store.workspace_extra_dirs(row, self.config)
        purge_remote(unit, extra_dirs, target=self.target, origin=row.get("workspace_origin"))
        self.delete_closed(unit, force=True)

    def finish(self, unit, state):
        stopped = False
        try:
            result = audit(unit, stop=True, target=self.target)
            self.archive_event(unit, result)
            if not result["closed"]:
                raise RuntimeError("组机仍未确认服务停止。")
            self.update(unit, state=state, ended=time.time(), resume_on_start=False, resume_after_upgrade=False)
            stopped = True
            if not self.rows[unit].get("profile_id"):
                self.package(unit).unlink(missing_ok=True)
            if unit in self.delete_after:
                extra_dirs = hosts_store.workspace_extra_dirs(self.rows[unit], self.config)
                purge_remote(unit, extra_dirs, target=self.target, origin=self.rows[unit].get("workspace_origin"))
                self.delete_closed(unit, force=True)
        except Exception as exc:
            if not stopped and unit in self.rows and self.rows[unit]["state"] not in CLOSED:
                self.update(unit, state="待核实")
                raise RuntimeError("请检查该条记录并重试收回。" + describe(exc)) from exc
            else:
                raise RuntimeError("授权已停止，但未能完成组机目录清理，记录已保留。" + describe(exc)) from exc
        finally:
            self.delete_after.discard(unit)

    def _can_auto_resume(self, row):
        if not row or not row.get("resume_on_start"):
            return False
        if row.get("archived"):
            return False
        if not row.get("public_key") or not row.get("profile_id"):
            return False
        exp = row.get("expires")
        if exp is not None and exp <= time.time() + 15:
            return False
        try:
            hosts_store.workspace_config(self.config, row.get("workspace_origin"))
        except Exception:
            return False
        if row.get("net_mode") != "easytier" and row.get("port") != self.config.get("port"):
            return False
        return True

    def _resume_many(self, items):
        wait_until = time.monotonic() + 5.0
        while self.pending and not self.stop_event.is_set() and time.monotonic() < wait_until:
            time.sleep(0.05)
        for source_unit, orig in items:
            if self.stop_event.is_set():
                return
            orig_exp = orig.get("expires")
            if orig_exp is None:
                unlimited = True
                minutes = 0
            else:
                rem = orig_exp - time.time()
                if rem < 15:
                    with self.guard:
                        if self.rows.get(source_unit, {}).get("state") == "待恢复":
                            self.update(source_unit, state="已到期" if rem <= 0 else "已停止")
                    continue
                unlimited = False
                minutes = max(1, min(525600, int(rem / 60.0)))
            self.reload_config()
            extra_ids = [
                ed["id"] for ed in hosts_store.resolve_row_extra_dirs(orig, self.config)
            ]
            net_mode = (orig.get("net_mode") or "tailscale").lower()
            peer_ip = orig.get("peer") or ""
            lan_bind = orig.get("relay_ip") or ""
            expected_peer_id = orig.get("peer_id") if net_mode == "tailscale" else None
            et_lock_device = bool(orig.get("et_lock_device", True))
            who = orig.get("who") or ""
            purpose = orig.get("purpose") or ""
            role = orig.get("role") if orig.get("role") in ("自用", "外借") else "外借"
            gpus = str(orig.get("gpus") or "0")
            try:
                memory = int(orig.get("memory", 24))
                cpu = int(orig.get("cpu", 8))
            except (TypeError, ValueError):
                memory, cpu = 24, 8

            last_err = None
            resumed_unit = None
            delays = tuple(self._resume_retry_delays) or (0,)
            for delay in delays:
                if delay > 0 and self.stop_event.wait(delay):
                    return
                if self.stop_event.is_set():
                    return
                live_ev = threading.Event()
                live_holder = []

                def _on_live(u, ev=live_ev, holder=live_holder):
                    holder.append(u)
                    ev.set()

                try:
                    fut = self.run_task(
                        partial(
                            self.grant,
                            unlimited=unlimited,
                            expected_peer_id=expected_peer_id,
                            source=source_unit,
                            extra_dir_ids=extra_ids,
                            net_mode=net_mode,
                            lan_bind=lan_bind,
                            et_lock_device=et_lock_device,
                            on_live=_on_live,
                            auto_resumed=True,
                        ),
                        peer_ip, who, purpose, minutes, role, gpus, memory, cpu,
                    )
                except Exception as exc:
                    last_err = describe(exc)
                    continue

                deadline = time.monotonic() + 60.0
                while not live_ev.is_set() and not fut.done() and not self.stop_event.is_set():
                    if time.monotonic() >= deadline:
                        break
                    live_ev.wait(0.2)
                if live_ev.is_set() and live_holder:
                    resumed_unit = live_holder[0]
                    break
                if fut.done():
                    try:
                        fut.result()
                    except Exception as exc:
                        last_err = describe(exc)
                    else:
                        last_err = "授权启动后立即结束。"
                else:
                    last_err = "等待授权恢复超时。"
                    break

            if not resumed_unit and last_err and not self.stop_event.is_set():
                with self.guard:
                    row = self.rows.get(source_unit)
                    if row and row["state"] == "待恢复" and not row.get("archived"):
                        expired = orig_exp is not None and orig_exp <= time.time()
                        self.update(source_unit, state="已到期" if expired else "待恢复", resume_error=last_err)
                self.events.put(("error", f"自动恢复 {who or source_unit} 失败：{last_err}"))

    def recover(self, *, force_resume_upgrade=False):
        """Reconcile interrupted leases; auto-resume unexpired ones when enabled or after an in-place upgrade."""
        auto_resume = bool(hosts_store.load_settings().get("auto_resume", False))
        to_resume = []
        for unit, row in self.snapshot().items():
            if row["state"] != "待核实":
                continue
            orig = dict(row)
            from_upgrade = bool(orig.get("resume_after_upgrade")) or bool(force_resume_upgrade)
            want_resume = (auto_resume or from_upgrade) and self._can_auto_resume(orig)
            reason = "已到期" if row["expires"] is not None and time.time() >= row["expires"] else "已撤销"
            if not want_resume:
                if reason != "已到期" and (auto_resume or from_upgrade) and orig.get("resume_on_start") and not orig.get("archived"):
                    reason = "待恢复" if orig.get("profile_id") else "已停止"
                try:
                    self.finish(unit, reason)
                    if reason == "待恢复":
                        self.update(unit, resume_error="请核对原主机、端口和剩余时长，再重试恢复。")
                except Exception as exc:
                    # 一条授权未能收回时，其余记录仍需核实。
                    self.events.put(("error", f"{unit} · {describe(exc)}"))
                continue

            finished = False
            last_exc = None
            delays = tuple(self._resume_retry_delays) or (0,)
            for delay in delays:
                if delay > 0 and self.stop_event.wait(delay):
                    return
                try:
                    self.finish(unit, "待恢复")
                    finished = True
                    break
                except Exception as exc:
                    last_exc = exc
            if finished:
                to_resume.append((unit, orig))
            elif last_exc is not None:
                if unit in self.rows and self.rows[unit].get("state") == "待核实":
                    keep = {"resume_on_start": True}
                    if from_upgrade:
                        keep["resume_after_upgrade"] = True
                    self.update(unit, **keep)
                self.events.put(("error", f"{unit} · 自动恢复前核实失败：{describe(last_exc)}"))

        if to_resume and not self.stop_event.is_set():
            threading.Thread(target=self._resume_many, args=(to_resume,), daemon=True).start()

    def run_task(self, fn, *args, completion=None):
        from concurrent.futures import Future

        # 仅本次调用持有该回执，桌面端仍然接收原有事件。
        completion = completion or Future()
        with self.guard:
            if self.pending or self.stop_event.is_set():
                raise RuntimeError("请等待正在开通或回收的操作完成。")
            self.workers += 1

        def work():
            result = error = None
            try:
                result = fn(*args)
            except Exception as exc:
                error = describe(exc)
                self.events.put(("error", error))
            finally:
                with self.guard:
                    self.workers -= 1
                self.events.put(("ready", ""))
                if not completion.done():
                    if error is not None:
                        completion.set_exception(RuntimeError(error))
                    else:
                        completion.set_result(result)
        threading.Thread(target=work, daemon=True).start()
        return completion

    def revoke(self, unit, delete=False):
        with self.guard:
            session = self.sessions.get(validate_unit(unit))
            if session is not None:
                if self.rows[unit]["state"] != "使用中":
                    raise ValueError("正在开通或收回，请稍候。")
                if delete:
                    self.delete_after.add(unit)
                session.stop.set()
                self.update(unit, state="收回中", resume_on_start=False, resume_after_upgrade=False)
                return session.stopped
            elif not self.pending and self.rows[unit]["state"] == "待核实":
                if delete:
                    self.delete_after.add(unit)
                self.update(unit, resume_on_start=False, resume_after_upgrade=False)
                return self.run_task(self.finish, unit, "已撤销")
            else:
                raise ValueError("记录状态已变化，请重新选择。")

    def adjust(self, unit, revision, minutes, unlimited):
        with self.guard:
            row = self.rows.get(validate_unit(unit))
            session = self.sessions.get(unit)
            if (not row or row["state"] != "使用中" or session is None
                    or (session.stop.is_set() or self.stop_event.is_set()) or session.changing or revision != row["revision"]
                    or (row["expires"] is not None and row["expires"] <= time.time())):
                raise ValueError("授权状态已变化，只有使用中的授权可以调整。")
            if type(unlimited) is not bool or type(minutes) is not int or type(revision) is not int:
                raise ValueError("有效期格式错误。")
            if unlimited:
                if minutes != 0 or row["expires"] is None:
                    raise ValueError("请重新选择有效期。")
            elif not 1 <= minutes <= 525600:
                raise ValueError("每次可增加 1 至 525600 分钟。")
            return session.request_change("time", unit, revision + 1, minutes * 60)

    def adjust_gpus(self, unit, revision, gpus):
        with self.guard:
            row = self.rows.get(validate_unit(unit))
            session = self.sessions.get(unit)
            if (not row or row["state"] != "使用中" or session is None
                    or (session.stop.is_set() or self.stop_event.is_set()) or session.changing or revision != row["revision"]
                    or (row["expires"] is not None and row["expires"] <= time.time())):
                raise ValueError("授权状态已变化，只有使用中的授权可以调整显卡。")
            gateway.validate_cards(self.target, gpus)
            if gpus == row.get("gpus"):
                raise ValueError("显卡选择未发生变化。")
            return session.request_change("gpus", unit, revision + 1, gpus)

    async def apply_change(self, info, session, rev, seconds):
        import asyncio

        reply = session.change
        unit = info["unit"]
        before = time.monotonic()
        original = info["deadline"]
        try:
            _, unlimited, left, _ = await asyncio.to_thread(gateway.timer_request, unit, rev, seconds, target=self.target)
            with self.guard:
                now = time.monotonic()
                row = self.rows[unit]
                if ((session.stop.is_set() or self.stop_event.is_set()) or row["state"] != "使用中"
                        or (original is not None and now >= original)):
                    raise ValueError("授权已结束，不能继续延期。")
                limit = None if unlimited else (original if original is not None else before) + seconds
                if limit is not None and (limit <= now or limit > now + left + 3):
                    raise ValueError("组机与本机剩余时间不符。")
                expires = None if unlimited else time.time() + limit - now
                fields = dict(expires=expires, minutes=None if unlimited else max(1, round((expires - row["created"]) / 60)),
                              revision=rev, adjusted=time.time(), keep_error=False)
                self.update(unit, **fields)
                info.update(deadline=limit, revision=rev, keep_at=before)
                reply.set_result(unit)
                self.events.put(("adjusted", unit))
        except Exception as exc:
            message = "未能核实新的期限，不能按新期限继续使用。请检查网络并重试。\n" + describe(exc)
            reply.set_exception(RuntimeError(message))
            if not (session.stop.is_set() or self.stop_event.is_set()):
                self.events.put(("error", message))
        finally:
            self.events.put(("row", unit))

    async def apply_gpu_change(self, info, session, rev, new_gpus):
        import asyncio

        reply = session.change
        unit = info["unit"]
        before = time.monotonic()
        old_set = set(str(info.get("gpus", "")).split(","))
        new_set = set(new_gpus.split(","))
        removed = bool(old_set - new_set)
        try:
            _, _, _, remote_gpus = await asyncio.to_thread(gateway.timer_request, unit, rev, gpus=new_gpus, target=self.target)
            with self.guard:
                row = self.rows[unit]
                if (session.stop.is_set() or self.stop_event.is_set()) or row["state"] != "使用中":
                    raise ValueError("授权已结束，不能继续调整显卡。")
                self.update(unit, gpus=remote_gpus, revision=rev, adjusted=time.time(), keep_error=False)
                info.update(gpus=remote_gpus, revision=rev, keep_at=before)
                adjusted = {"unit": unit, "gpus": remote_gpus, "removed": removed}
                reply.set_result(adjusted)
                self.events.put(("gpus_adjusted", json.dumps(adjusted)))
        except Exception as exc:
            message = "未能确认新的显卡权限。请检查网络并重试。\n" + describe(exc)
            reply.set_exception(RuntimeError(message))
            if not (session.stop.is_set() or self.stop_event.is_set()):
                self.events.put(("error", message))
        finally:
            self.events.put(("row", unit))

    def restore_request(self, data):
        # Direct restore derives all quotas and network settings from trusted history.
        if data.get("restore_saved") is not True:
            return data
        unit = validate_unit(data.get("source") or "")
        row = self.reopen_check(unit)
        unlimited = row.get("expires") is None
        return dict(target=self.target, source=unit, role=row["role"], who=row["who"],
                    purpose=row["purpose"], gpus=row["gpus"], cpu=row["cpu"], memory=row["memory"],
                    unlimited=unlimited, minutes=0 if unlimited else row["minutes"], net_mode=row["net_mode"],
                    retry_resume=data.get("retry_resume") is True,
                    extra_dir_ids=[d["id"] for d in hosts_store.resolve_row_extra_dirs(row, self.config)])

    def _reserve_opening(self, units):
        with self.guard:
            if any(u in self.opening for u in units):
                raise ValueError("此授权或工作目录正在处理中，请稍后重试。")
            token = object()
            for u in units:
                self.opening[u] = token
            return token

    def _release_opening(self, token):
        with self.guard:
            for u in [k for k, v in self.opening.items() if v is token]:
                del self.opening[u]

    def reopen_check(self, unit, *, replacing=False, live=False):
        rows = self.snapshot()
        row = rows.get(validate_unit(unit))
        if not row or (row["state"] != "使用中" if live else row["state"] not in CLOSED):
            raise ValueError("授权状态已变化，请刷新记录后重试。")
        if row.get("archived"):
            raise ValueError("这是过往工作目录的历史。请选择“全部”中的授权记录。")
        if not row.get("public_key") or not row.get("profile_id"):
            raise ValueError("该旧版记录未保存可复用凭据，请直接新建授权。")
        hosts_store.workspace_config(self.config, row.get("workspace_origin"))
        if not replacing and row.get("net_mode") != "easytier" and row.get("port") != self.config["port"]:
            raise ValueError("主机监听端口已变化，无法沿用原连接码。请恢复原端口或新建授权。")
        return row

    def grant(self, *args, **kwargs):
        units = [validate_unit(kwargs[k]) for k in ("source", "replace_source", "workspace_unit")
                 if kwargs.get(k) and kwargs[k] != "new"]
        reservation = self._reserve_opening(units)
        try:
            return self._grant(*args, reservation=reservation, **kwargs)
        except Exception as exc:
            source = kwargs.get("source")
            with self.guard:
                row = self.rows.get(source)
                if (row and row["state"] == "待恢复" and self.opening.get(source) is reservation
                        and not row.get("archived")):
                    expired = row["expires"] is not None and row["expires"] <= time.time()
                    self.update(source, state="已到期" if expired else "待恢复", resume_error=describe(exc))
            raise
        finally:
            self._release_opening(reservation)

    def _grant(self, peer_ip, who, purpose, minutes, role, gpus="0", memory=24, cpu=8, share=False, *,
              extra_dir_ids=None, demo_seconds=0, unlimited=False, expected_peer_id=None, source=None,
              net_mode="tailscale", lan_bind="", et_lock_device=True, et_relay="", on_live=None,
              auto_resumed=False, replace_source=None, retry_resume=False,
              workspace_unit=None, reconfigure=False, expected_created=None, expected_revision=None,
              reservation=None):
        import asyncio
        from client_profile import prepare
        import easytier_engine
        from request_info import check_tailscale_peer, maybe_remember_device_alias, resolve_peer_label, validate_lan_pair

        self.reload_config()
        gateway.validate_cards(self.target, gpus)
        cfg_extras = list(self.config.get("extra_dirs") or [])
        by_id = {e["id"]: e for e in cfg_extras}
        if extra_dir_ids is None:
            if share:
                if not cfg_extras:
                    raise ValueError(f"{self.config['label']} 未配置附加目录，仅提供主工作目录。")
                selected_ids = ["Share"] if "Share" in by_id else [cfg_extras[0]["id"]]
            else:
                selected_ids = []
        else:
            selected_ids = []
            for eid in extra_dir_ids:
                es = str(eid or "").strip()
                if not es:
                    continue
                if es not in by_id:
                    raise ValueError(f"{self.config['label']} 未配置附加目录：{es}")
                if es not in selected_ids:
                    selected_ids.append(es)
        nm_raw = str(net_mode or "tailscale").lower()
        default_who = "EasyTier 借用人" if nm_raw == "easytier" else ("局域网设备" if nm_raw == "lan" else "")
        who_clean = str(who or "").strip() or default_who
        purpose_clean = str(purpose or "").strip() or ("自用" if role == "自用" else "共享使用")
        if (not who_clean or type(unlimited) is not bool or type(minutes) is not int
                or not (minutes == 0 if unlimited else 1 <= minutes <= 525600)):
            raise ValueError("请填写使用人和 1 至 525600 分钟的时长，或勾选不过期。")

        previous = {}
        if not source and (workspace_unit or reconfigure):
            raise ValueError("新授权只能使用新工作目录。")
        if replace_source:
            if source or demo_seconds or auto_resumed or retry_resume:
                raise ValueError("换码和沿用原码不能同时进行。")
            self.reopen_check(replace_source, replacing=True)
        if retry_resume and not source:
            raise ValueError("请指定待恢复的授权。")
        if source:
            previous = self.reopen_check(source, live=reconfigure)
            if auto_resumed and previous["state"] != "待恢复":
                raise ValueError("恢复请求已失效。")
            if retry_resume:
                if previous["state"] != "待恢复":
                    raise ValueError("此授权已不在待恢复列表中。")
                unlimited = previous["expires"] is None
            net_mode = previous.get("net_mode") or "tailscale"
            peer_ip = previous.get("peer") or peer_ip
            if net_mode == "lan" and not lan_bind:
                lan_bind = previous.get("relay_ip") or ""

        # A workspace has exactly one record and systemd unit. Reuse that unit only
        # after its service is stopped. Credentials are moved atomically on activation.
        workspace_unit = None if workspace_unit == "new" else (workspace_unit or source)
        workspace_row = {}
        storage = {}
        if workspace_unit:
            workspace_row = self.snapshot_row(validate_unit(workspace_unit)) or {}
            if workspace_unit != source and not (
                    workspace_row.get("archived") and workspace_row.get("state") in CLOSED
                    and workspace_row.get("fingerprint") == previous.get("fingerprint")
                    and previous.get("fingerprint")
                    and workspace_row.get("workspace_owner", previous["profile_id"]) == previous["profile_id"]):
                raise ValueError("只能选择该连接身份在本主机上的历史目录。")
            hosts_store.workspace_config(self.config, workspace_row.get("workspace_origin"))
            storage = {d["id"]: d for d in hosts_store.workspace_extra_dirs(workspace_row, self.config)}
            for eid in selected_ids:
                if eid in storage and (storage[eid]["path"] != by_id[eid]["path"] or
                        bool(storage[eid].get("require_mount")) != bool(by_id[eid].get("require_mount"))):
                    raise ValueError("原附加目录配置已变化，请核对后重试或新建工作目录。")
        if reconfigure:
            if memory not in (0, 8, 16, 24, 32, 64, 128) or cpu not in (0, 2, 4, 8, 12, 16, 24, 32):
                raise ValueError("请检查内存和 CPU 配额。")
            with self.guard:
                current = self.rows[source]
                if (current["state"] != "使用中" or self.sessions[source].changing
                        or abs(current["created"] - float(expected_created or 0)) > 0.00001 or current["revision"] != expected_revision
                        or (current["expires"] is not None and current["expires"] <= time.time() + 15)):
                    raise ValueError("授权已变化或即将到期，请刷新后重试。")
                stopped = self.revoke(source)
            stopped.result(timeout=40)
            self.update(source, state="待恢复", resume_error="正在应用资源与目录配置。")
            if self.stop_event.is_set():
                return
            previous = self.reopen_check(source)
            unlimited = previous["expires"] is None

        net_mode = str(net_mode or "tailscale").lower()
        if net_mode not in ("tailscale", "lan", "easytier"):
            net_mode = "tailscale"
        client_private = None
        if previous:
            key = previous["public_key"]
            fingerprint = previous["fingerprint"]
        else:
            key, fingerprint, client_private = make_ephemeral_key()

        identity = {}
        profile = None
        et_room = None
        if demo_seconds:
            if source:
                raise ValueError("回环自检不能使用正式授权。")
            bind = peer = "127.0.0.1"
            device = "本机回环测试"
            net_mode = "lan"
        elif net_mode == "easytier":
            easytier_engine.ensure_easytier_installed(allow_download=True)
            prev_room = self._unseal_et_room(previous) if previous else None
            if previous and (not prev_room or not all(prev_room.get(k) for k in ("n", "s", "hip", "hp", "peers"))):
                raise ValueError("无法解锁原 EasyTier 通道配置，请新建授权。")
            if previous:
                # Validate the saved SSH identity before reserving the local port.
                prev_peer = f"{prev_room['hip']}:{prev_room['hp']}"
                profile, identity = prepare(self.root, previous, key, prev_peer, f"et:{prev_room['n']}", "127.0.0.1", self.target)
                et_lock_device = bool(previous.get("et_lock_device", True))
                et_room = easytier_engine.make_room_config(
                    previous["profile_id"], prev_room.get("peers") or [],
                    lock_device=et_lock_device, existing=prev_room,
                )
            else:
                relays = easytier_engine.pick_relays_for_grant(et_relay)
                et_room = easytier_engine.make_room_config(
                    f"{self.target}:{who_clean}", relays, lock_device=bool(et_lock_device),
                )
            bind = "127.0.0.1"
            peer = f"{et_room['hip']}:{et_room['hp']}"
            peer_id = f"et:{et_room['n']}"
            bound_id = str(previous.get("et_bound_id") or "") if previous else ""
            bound_name = str(previous.get("et_bound_name") or "") if previous else ""
            if et_lock_device:
                device = f"EasyTier · {bound_name}（已锁单机）" if bound_name else "EasyTier · 等待首台设备接入并锁定"
            else:
                device = f"EasyTier · {bound_name}（不限设备）" if bound_name else "EasyTier · 凭码接入（不限设备）"
            try:
                if not previous:
                    profile, identity = prepare(self.root, previous, key, peer, peer_id, bind, self.target)
                sealed_et = self._seal_et_room(identity["profile_id"], peer_id, et_room)
            except Exception:
                easytier_engine.release_room_reservation(et_room)
                raise
            identity.update(
                public_key=key,
                peer_id=peer_id,
                net_mode="easytier",
                sealed_et_room=sealed_et,
                et_lock_device=bool(et_lock_device),
                et_relays=list(et_room["peers"]),
                et_host_vip=et_room["hip"],
                et_bound_id=bound_id,
                et_bound_name=bound_name,
                et_blocked_count=0,
                et_last_blocked="",
            )
        elif net_mode == "lan":
            bind, peer = validate_lan_pair(lan_bind, peer_ip)
            if any(row["peer"] == peer and (row.get("net_mode") or "tailscale") == "lan"
                   and row.get("relay_ip") == bind and row["state"] not in CLOSED
                   for row in self.snapshot().values()):
                raise ValueError("该局域网通道已有生效中的授权，请指定对方具体 IP 或先结束原授权。")
            peer_id = f"lan:{bind}:{peer}"
            if previous and previous.get("peer_id", peer_id) != peer_id:
                raise ValueError("原局域网配置已变化，请新建授权。")
            is_v6_lan = ":" in bind
            if is_v6_lan:
                if peer != "*":
                    device = f"局域网 IPv6 · {peer}"
                elif ipaddress.IPv6Address(bind).is_private:
                    device = "局域网 IPv6 · 私有网段"
                else:
                    device = "局域网 IPv6 · 同网段 (/48)"
            else:
                device = f"局域网 · {peer}" if peer != "*" else "局域网 · 同网段设备"
            profile, identity = prepare(self.root, previous, key, peer, peer_id, bind, self.target)
            identity.update(public_key=key, peer_id=peer_id, net_mode="lan")
        else:
            peer = str(peer_ip or "").strip()
            if any((row["peer"] == peer or row.get("ts_backup_peer") == peer) and row["state"] not in CLOSED for row in self.snapshot().values()):
                raise ValueError("该设备在此目标上已有授权。请先结束原授权，或选择另一台主机。")
            node, bind, is_self, ts_status = check_tailscale_peer(peer)
            if ((expected_peer_id is not None and node["ID"] != expected_peer_id)
                    or previous.get("peer_id", node["ID"]) != node["ID"]):
                raise ValueError("Tailscale 设备标识已变化。请刷新设备列表后新建授权。")
            maybe_remember_device_alias(node["ID"], who, (not is_self) and is_generic_peer_host(node.get("HostName")))
            device = resolve_peer_label(node, ts_status, fallback_who=who)
            profile, identity = prepare(self.root, previous, key, peer, node["ID"], bind, self.target)
            identity.update(public_key=key, peer_id=node["ID"], net_mode="tailscale")

        if previous and previous.get("sealed_code"):
            identity.update(
                sealed_code=previous["sealed_code"],
                has_code=True,
                code_short=previous.get("code_short", ""),
                code_tag=previous.get("code_tag", ""),
            )

        # Reuse both endpoints encoded in the existing link. Re-attaching a fresh
        # backup would silently change the room or the Tailscale identity.
        backup = previous.get("backup_mode") or ""
        if backup == "easytier" and net_mode == "tailscale":
            prev_room = self._unseal_et_room(previous)
            if not prev_room or not all(prev_room.get(k) for k in ("n", "s", "hip", "hp", "peers")):
                raise ValueError("原 EasyTier 备用通道配置不完整，请换码后重新导入。")
            identity.update({k: previous[k] for k in (
                "sealed_et_room", "et_lock_device", "et_relays", "et_host_vip",
                "et_bound_id", "et_bound_name", "et_peer_ts_id", "ts_same_machine",
            ) if k in previous})
            et_room = easytier_engine.make_room_config(
                previous["profile_id"], prev_room["peers"],
                lock_device=bool(previous.get("et_lock_device", True)), existing=prev_room,
            )
        elif backup == "tailscale" and net_mode == "easytier":
            identity.update({k: previous[k] for k in (
                "ts_backup_peer", "ts_backup_peer_id", "ts_backup_bind", "ts_backup_port",
                "ts_backup_device", "ts_backup_device_base", "et_peer_ts_id", "ts_same_machine",
            ) if k in previous})
        if backup:
            identity["backup_mode"] = backup

        session = Session()
        unit = None
        try:
            seconds = 0 if unlimited else demo_seconds or minutes * 60
            # Compute remaining time after network checks, on every attempt.
            if (auto_resumed or retry_resume or reconfigure) and previous.get("expires") is not None:
                seconds = int(previous["expires"] - time.time())
                if seconds < 15:
                    raise ValueError("原授权已到期或剩余不足 15 秒，请手动再次开通。")
                minutes = previous.get("minutes") or (seconds + 59) // 60
                unlimited = False
            if self.stop_event.is_set():
                return
            with gateway.lease(key, seconds, bool(demo_seconds),
                               gpus, memory, cpu, False, managed=True, profile=profile,
                               profile_id=identity.get("profile_id"), target=self.target,
                               extra_dir_ids=selected_ids, workspace_unit=workspace_unit,
                               workspace_origin=workspace_row.get("workspace_origin")) as info:
                unit = validate_unit(info["unit"])
                with self.guard:
                    self.sessions[unit] = session
                info.update(
                    source=source or replace_source, reservation=reservation,
                    on_live=on_live,
                    identity=identity,
                    client_private=client_private,
                    net_mode=net_mode,
                    et_room=et_room,
                    demo=bool(demo_seconds),
                    auto_resumed=bool(auto_resumed),
                )
                created = time.time()
                expires = None if unlimited else created + (info["deadline"] - time.monotonic())
                granted_extras = [
                    {
                        "id": ed["id"],
                        "name": ed["name"],
                        "path": ed["path"],
                        "mount": ed["mount"],
                        "require_mount": bool(ed.get("require_mount", False)),
                    }
                    for ed in (info.get("extra_dirs") or [])
                ]
                extra_row = {}
                if net_mode == "easytier" and et_room:
                    extra_row.update(
                        et_lock_device=bool(et_lock_device),
                        et_relays=list(et_room["peers"]),
                        et_host_vip=et_room["hip"],
                        et_bound_id=identity.get("et_bound_id", ""),
                        et_bound_name=identity.get("et_bound_name", ""),
                        et_blocked_count=0,
                        et_last_blocked="",
                    )
                storage.update({d["id"]: d for d in granted_extras})
                pending_row = dict(who=who_clean, purpose=purpose_clean, role=role, target=self.target,
                            storage_dirs=list(storage.values()),
                            workspace_origin=workspace_row.get("workspace_origin") or hosts_store.workspace_origin(self.config),
                            minutes=None if unlimited else minutes, revision=0, keep_error=False, peer=peer,
                            net_mode=net_mode, fingerprint=fingerprint, device=device, gpus=gpus,
                            memory=memory, cpu=cpu, share=bool(granted_extras), extra_dirs=granted_extras,
                            created=created, expires=expires, used=0, audit_ok=None,
                            state="开通中", ended=0, archived=True,
                            backup_mode="", ts_backup_peer="", ts_backup_peer_id="", ts_backup_bind="",
                            ts_backup_port=0, ts_backup_device="", ts_same_machine=None, et_peer_ts_id="",
                            **extra_row)
                if workspace_unit:
                    pending_row["used"] = workspace_row.get("used", 0)
                    info["pending_row"] = pending_row
                else:
                    self.update(unit, **pending_row)
                port = 0 if demo_seconds else (int(et_room["hp"]) if (net_mode == "easytier" and et_room) else int(self.config["port"]))
                asyncio.run_coroutine_threadsafe(self.bridge(info, bind, peer, port), self.event_loop()).result()
        finally:
            if et_room is not None:
                easytier_engine.release_room_reservation(et_room)
            if unit is not None:
                with self.guard:
                    self.sessions.pop(unit, None)
                row = self.snapshot_row(unit)
                if row and (not workspace_unit or info.get("committed")):
                    if self.preserve_on_stop and not session.stop.is_set():
                        if row.get("state") not in CLOSED:
                            extra = {"resume_after_upgrade": True} if self.preserve_for_upgrade else {}
                            self.update(unit, state="待核实", resume_on_start=True, **extra)
                        if not session.stopped.done():
                            session.stopped.set_result(unit)
                    else:
                        reason = "已撤销" if (session.stop.is_set() or self.stop_event.is_set()) else (
                            "已到期" if row["expires"] is not None and time.time() >= row["expires"] - 0.5 else "已停止")
                        try:
                            self.finish(unit, reason)
                        except Exception as exc:
                            session.stopped.set_exception(RuntimeError(describe(exc)))
                            raise
                        else:
                            session.stopped.set_result(unit)

    async def bridge(self, info, bind, peer, port):
        import asyncio
        import subprocess as sp
        import easytier_engine
        from request_info import maybe_remember_device_alias, resolve_peer_label, tailnet_endpoint

        unit = info["unit"]
        session = self.sessions[unit]
        running = set()
        accepting = False
        activity = asyncio.Event()
        info["keep_at"] = time.monotonic()
        changing = None

        async def keep_alive():
            while True:
                await asyncio.sleep(2)
                if time.monotonic() - info["keep_at"] < 90:
                    continue
                # 短租期在失联宽限期内会自然到期，无需额外 SSH 心跳。
                if info["deadline"] is not None and info["deadline"] <= info["keep_at"] + 900:
                    continue
                rev, sent = info["revision"], time.monotonic()
                try:
                    remote_rev, unlimited, left, _ = await asyncio.to_thread(gateway.timer_request, unit, target=self.target)
                    if rev != info["revision"] or session.changing:
                        continue
                    if remote_rev != rev or unlimited != (info["deadline"] is None):
                        self.events.put(("error", "组机有效期与本机不一致，已停止中转。"))
                        session.stop.set()
                        return
                    info["keep_at"] = sent
                    if self.snapshot_row(unit, required=True).get("keep_error"):
                        self.update(unit, keep_error=False)
                except Exception:
                    if rev == info["revision"] and not self.snapshot_row(unit, required=True).get("keep_error"):
                        self.update(unit, keep_error=True)
                    await asyncio.sleep(20)

        primary_mode = info.get("net_mode", "tailscale")
        et_room = info.get("et_room") or None
        backup_et_room = None
        et_tunnel = None
        channels = []  # list of (endpoint, listener, route_key)
        ts_cfg = {
            "peer": peer if primary_mode == "tailscale" else "",
            "peer_id": (info.get("identity") or {}).get("peer_id", "") if primary_mode == "tailscale" else "",
            "bind": bind if primary_mode == "tailscale" else "",
        }
        et_fatal_stopped = False

        async def verified_relay(reader, writer, via="primary"):
            session.register_writer(writer)
            try:
                relay_peer_label = peer
                if via == "easytier":
                    cur_room = et_room
                    if not cur_room:
                        return
                    try:
                        did, dname, ts_id = await easytier_engine.read_handshake_async(reader, cur_room["s"], timeout=8.0)
                    except Exception:
                        return
                    allowed = True
                    reject_msg = ""
                    warn_msg = ""
                    with self.guard:
                        row = self.rows.get(unit) or {}
                        lock_on = bool(row.get("et_lock_device", True))
                        bound_id = str(row.get("et_bound_id") or "")
                        bound_name = str(row.get("et_bound_name") or "")
                        # When EasyTier is attached as backup on a Tailscale-primary lease, enforce same Tailscale machine when reported
                        if primary_mode == "tailscale" and ts_id and ts_cfg["peer_id"] and ts_id != ts_cfg["peer_id"]:
                            allowed = False
                            cnt = int(row.get("et_blocked_count") or 0) + 1
                            self.update(unit, et_blocked_count=cnt, et_last_blocked=f"{dname} (TS不匹配)")
                            reject_msg = "Tailscale 身份不匹配：该授权已锁定至原 Tailscale 电脑，禁止其他 Tailscale 设备接入。"
                            wkey = (unit, "ts:" + ts_id)
                            now_m = time.monotonic()
                            if now_m - self._warn_last.get(wkey, 0.0) >= 30.0:
                                self._warn_last[wkey] = now_m
                                warn_msg = f"已拦截未授权接入：设备「{dname}」的 Tailscale 标识与原授权电脑不符（{unit}）。"
                        elif lock_on:
                            if not bound_id:
                                up = {"et_bound_id": did, "et_bound_name": dname}
                                if primary_mode == "easytier":
                                    up["device"] = f"EasyTier · {dname}（已锁单机）"
                                self.update(unit, **up)
                            elif did != bound_id:
                                allowed = False
                                cnt = int(row.get("et_blocked_count") or 0) + 1
                                self.update(unit, et_blocked_count=cnt, et_last_blocked=f"{dname}")
                                reject_msg = (
                                    f"设备未授权：该连接码已锁定至「{bound_name or '首台设备'}」，"
                                    f"当前设备「{dname}」已被拦截。如需更换电脑，请联系机主点击「重置设备绑定」。"
                                )
                                wkey = (unit, did)
                                now_m = time.monotonic()
                                if now_m - self._warn_last.get(wkey, 0.0) >= 30.0:
                                    self._warn_last[wkey] = now_m
                                    warn_msg = f"已拦截第 {cnt} 次未授权接入：设备「{dname}」尝试使用已锁定至「{bound_name}」的连接码（{unit}）。"
                        else:
                            if row.get("et_bound_name") != dname:
                                up = {"et_bound_name": dname}
                                if primary_mode == "easytier":
                                    up["device"] = f"EasyTier · {dname}（不限设备）"
                                self.update(unit, **up)

                        # Record / verify borrower's Tailscale NodeID whenever reported over EasyTier (even if installed later!)
                        if allowed and ts_id:
                            extra_ts = {}
                            if row.get("et_peer_ts_id") != ts_id:
                                extra_ts["et_peer_ts_id"] = ts_id
                            if primary_mode == "tailscale" and ts_cfg["peer_id"]:
                                same_v = (ts_id == ts_cfg["peer_id"])
                                if row.get("ts_same_machine") != same_v:
                                    extra_ts["ts_same_machine"] = same_v
                            elif row.get("ts_backup_peer_id"):
                                same_v = (ts_id == row["ts_backup_peer_id"])
                                if row.get("ts_same_machine") != same_v:
                                    extra_ts["ts_same_machine"] = same_v
                            if extra_ts:
                                self.update(unit, **extra_ts)
                    await easytier_engine.write_handshake_reply_async(writer, allowed, reject_msg)
                    if warn_msg:
                        self.events.put(("warn", warn_msg))
                    if not allowed:
                        return
                    if et_tunnel is not None:
                        et_tunnel.invalidate_stats()
                    relay_peer_label = "127.0.0.1"
                elif via == "tailscale":
                    if not ts_cfg["peer"] or not ts_cfg["peer_id"] or not ts_cfg["bind"]:
                        return
                    if info.get("profile_id"):
                        node, current_bind = await asyncio.to_thread(tailnet_endpoint, ts_cfg["peer"])
                        if node["ID"] != ts_cfg["peer_id"] or current_bind != ts_cfg["bind"]:
                            return
                    relay_peer_label = ts_cfg["peer"]
                if not (session.stop.is_set() or self.stop_event.is_set()):
                    await gateway.relay(reader, writer, info, relay_peer_label)
            except (OSError, ValueError, sp.SubprocessError):
                return
            finally:
                session.unregister_writer(writer)
                writer.close()

        def make_accept(via_mode, expected_peer, expected_bind):
            def _accept(reader, writer):
                addr = writer.get_extra_info("peername")
                if not accepting or not addr or (session.stop.is_set() or self.stop_event.is_set()) or len(running) >= 24:
                    writer.close()
                    return
                client_ip = _norm_ip(addr[0])
                if via_mode == "easytier":
                    if client_ip != "127.0.0.1":
                        writer.close()
                        return
                elif expected_peer == "*":
                    if not _lan_wildcard_allowed(client_ip, expected_bind):
                        writer.close()
                        return
                elif client_ip != _norm_ip(expected_peer):
                    writer.close()
                    return
                activity.set()
                task = asyncio.create_task(verified_relay(reader, writer, via=via_mode))
                running.add(task)
                task.add_done_callback(lambda t: (running.discard(t), activity.set()))
            return _accept

        async def _attach_channel(ch_bind, ch_port, ch_route_key, accept_fn):
            ep = (ch_bind, ch_port or unit)
            async with self.listener_lock:
                lst = self.listeners.get(ep)
                created_new = False
                if lst is None:
                    lst = Listener(ch_bind)
                    lst.server = await asyncio.start_server(lst.dispatch, ch_bind, ch_port)
                    self.listeners[ep] = lst
                    created_new = True
                if ch_route_key in lst.routes:
                    if created_new:
                        self.listeners.pop(ep, None)
                        lst.server.close()
                    raise ValueError("此来源通道在目标上已有活跃授权，请指定具体 IP 或先结束原授权。")
                lst.routes[ch_route_key] = accept_fn
            channels.append((ep, lst, ch_route_key))
            return ep, lst

        async def _detach_channel(ep, lst, ch_route_key):
            srv_to_wait = None
            async with self.listener_lock:
                lst.routes.pop(ch_route_key, None)
                if not lst.routes:
                    self.listeners.pop(ep, None)
                    lst.server.close()
                    if hasattr(lst.server, "abort_clients"):
                        lst.server.abort_clients()
                    srv_to_wait = lst.server
            if (ep, lst, ch_route_key) in channels:
                channels.remove((ep, lst, ch_route_key))
            if srv_to_wait is not None:
                await srv_to_wait.wait_closed()

        async def apply_backup_ts(payload):
            reply = session.change
            added = None
            try:
                ts_peer_ip = payload["peer_ip"]
                ts_peer_id = payload["peer_id"]
                ts_bind = payload["ts_bind"]
                ts_port = int(self.config["port"])
                ts_rkey = _norm_ip(ts_peer_ip)
                ep_ts, lst_ts = await _attach_channel(
                    ts_bind, ts_port, ts_rkey, make_accept("tailscale", ts_peer_ip, ts_bind),
                )
                added = (ep_ts, lst_ts, ts_rkey)
                actual_ts_port = lst_ts.server.sockets[0].getsockname()[1]
                ts_cfg.update(peer=ts_peer_ip, peer_id=ts_peer_id, bind=ts_bind)
                sealed, short4, tag, _ = await asyncio.to_thread(
                    self._rebuild_dual_code, unit, et_room, ts_bind, actual_ts_port,
                )
                with self.guard:
                    row = self.rows.get(unit) or {}
                    if (session.stop.is_set() or self.stop_event.is_set()) or row.get("state") != "使用中":
                        raise ValueError("授权已结束，无法加绑备用通道。")
                    who_val = row.get("who", "")
                    maybe_remember_device_alias(
                        ts_peer_id, who_val,
                        (not payload.get("is_self")) and is_generic_peer_host((payload.get("node") or {}).get("HostName")),
                    )
                    ts_dev = resolve_peer_label(payload["node"], payload.get("ts_status"), fallback_who=who_val)
                    obs_ts_id = str(row.get("et_peer_ts_id") or "").strip()
                    same_m = (obs_ts_id == ts_peer_id) if obs_ts_id else None
                    self.update(
                        unit,
                        backup_mode="tailscale",
                        ts_backup_peer=ts_peer_ip,
                        ts_backup_peer_id=ts_peer_id,
                        ts_backup_bind=ts_bind,
                        ts_backup_port=actual_ts_port,
                        ts_backup_device=ts_dev,
                        ts_same_machine=same_m,
                        sealed_code=sealed,
                        code_short=short4,
                        code_tag=tag,
                        has_code=True,
                    )
                attached = {
                    "unit": unit, "backup_mode": "tailscale", "short4": short4, "same_machine": same_m,
                }
                reply.set_result(attached)
                self.events.put(("backup_attached", json.dumps(attached)))
            except Exception as exc:
                if added is not None:
                    ts_cfg.update(peer="", peer_id="", bind="")
                    await _detach_channel(*added)
                message = "加绑 Tailscale 备用通道失败（原 EasyTier 通道不受影响）：" + describe(exc)
                reply.set_exception(RuntimeError(message))
                if not (session.stop.is_set() or self.stop_event.is_set()):
                    self.events.put(("error", message))
            finally:
                self.events.put(("row", unit))

        async def apply_backup_et(payload, ts_actual_port):
            nonlocal et_room, backup_et_room, et_tunnel, et_fatal_stopped
            reply = session.change
            added = None
            new_room = None
            new_tunnel = None
            try:
                await asyncio.to_thread(easytier_engine.ensure_easytier_installed, allow_download=True)
                relays = await asyncio.to_thread(easytier_engine.pick_relays_for_grant, payload.get("et_relay", ""))
                new_room = easytier_engine.make_room_config(f"{self.target}:{unit}", relays, lock_device=True)
                ep_et, lst_et = await _attach_channel(
                    "127.0.0.1", int(new_room["hp"]), "127.0.0.1", make_accept("easytier", "127.0.0.1", "127.0.0.1"),
                )
                added = (ep_et, lst_et, "127.0.0.1")
                new_room["hp"] = lst_et.server.sockets[0].getsockname()[1]
                new_tunnel = easytier_engine.HostTunnel(new_room, unit)
                await asyncio.to_thread(new_tunnel.start)
                sealed, short4, tag, _ = await asyncio.to_thread(
                    self._rebuild_dual_code, unit, new_room, bind, ts_actual_port,
                )
                with self.guard:
                    row = self.rows.get(unit) or {}
                    if (session.stop.is_set() or self.stop_event.is_set()) or row.get("state") != "使用中":
                        raise ValueError("授权已结束，无法加绑备用通道。")
                    sealed_et = self._seal_et_room(row["profile_id"], row.get("peer_id") or "", new_room)
                    et_room = new_room
                    backup_et_room = new_room
                    et_tunnel = new_tunnel
                    et_fatal_stopped = False
                    self.et_tunnels[unit] = new_tunnel
                    self.update(
                        unit,
                        backup_mode="easytier",
                        sealed_et_room=sealed_et,
                        et_lock_device=True,
                        et_relays=list(new_room["peers"]),
                        et_host_vip=new_room["hip"],
                        et_bound_id="",
                        et_bound_name="",
                        et_blocked_count=0,
                        et_last_blocked="",
                        ts_same_machine=None,
                        sealed_code=sealed,
                        code_short=short4,
                        code_tag=tag,
                        has_code=True,
                    )
                new_room = None
                new_tunnel = None
                attached = {
                    "unit": unit, "backup_mode": "easytier", "short4": short4, "same_machine": None,
                }
                reply.set_result(attached)
                self.events.put(("backup_attached", json.dumps(attached)))
            except Exception as exc:
                if new_tunnel is not None:
                    await asyncio.to_thread(new_tunnel.stop)
                if added is not None:
                    await _detach_channel(*added)
                if new_room is not None:
                    easytier_engine.release_room_reservation(new_room)
                message = "加绑 EasyTier 高速通道失败（原 Tailscale 通道不受影响）：" + describe(exc)
                reply.set_exception(RuntimeError(message))
                if not (session.stop.is_set() or self.stop_event.is_set()):
                    self.events.put(("error", message))
            finally:
                self.events.put(("row", unit))

        async def watch():
            while True:
                try:
                    await asyncio.wait_for(activity.wait(), timeout=12 if running else 90)
                except asyncio.TimeoutError:
                    pass
                await asyncio.sleep(1.5)
                activity.clear()
                result = await asyncio.to_thread(self.read_activity, unit)
                if result and result["closed"]:
                    session.stop.set()
                    return

        route_key = "127.0.0.1" if primary_mode == "easytier" else ("*" if peer == "*" else _norm_ip(peer))
        _, listener = await _attach_channel(bind, port, route_key, make_accept(primary_mode, peer, bind))
        watcher = asyncio.create_task(watch())
        keeper = asyncio.create_task(keep_alive())
        try:
            actual = listener.server.sockets[0].getsockname()[1]
            ident = info.get("identity") or {}
            if ident.get("backup_mode") == "tailscale":
                from request_info import check_tailscale_peer
                ts_peer = ident.get("ts_backup_peer", "")
                node, ts_bind, _, _ = await asyncio.to_thread(check_tailscale_peer, ts_peer)
                if (node["ID"] != ident.get("ts_backup_peer_id") or ts_bind != ident.get("ts_backup_bind")
                        or self.config["port"] != ident.get("ts_backup_port")):
                    raise ValueError("原 Tailscale 备用设备或地址已变化，请检查原设备或换码。")
                ts_cfg.update(peer=ts_peer, peer_id=node["ID"], bind=ts_bind)
                await _attach_channel(ts_bind, self.config["port"], _norm_ip(ts_peer),
                                      make_accept("tailscale", ts_peer, ts_bind))
            if ident.get("backup_mode") == "easytier":
                await _attach_channel("127.0.0.1", int(et_room["hp"]), "127.0.0.1",
                                      make_accept("easytier", "127.0.0.1", "127.0.0.1"))
            if primary_mode == "easytier":
                et_room["hp"] = actual
            if et_room:
                et_tunnel = easytier_engine.HostTunnel(et_room, unit)
                await asyncio.to_thread(et_tunnel.start)
                with self.guard:
                    self.et_tunnels[unit] = et_tunnel
            if (session.stop.is_set() or self.stop_event.is_set()):
                return
            self.build_code(
                info, bind, actual,
                client_private=info.pop("client_private", None),
            )
            self.activate(info, actual)
            accepting = True
            if info.get("on_live"):
                info["on_live"](unit)
            et_check_at = time.monotonic() + 2.0
            et_restarts = 0
            while not (session.stop.is_set() or self.stop_event.is_set()):
                now = time.monotonic()
                if info["deadline"] is not None and now >= info["deadline"]:
                    break
                if now - info["keep_at"] >= 900:
                    self.events.put(("error", "连续 15 分钟无法确认组机状态，已停止中转。"))
                    break
                if et_tunnel is not None and not et_fatal_stopped and now >= et_check_at:
                    et_check_at = now + 2.0
                    if not et_tunnel.alive():
                        if et_restarts < 5:
                            et_restarts += 1
                            try:
                                await asyncio.to_thread(et_tunnel.restart)
                                self.events.put(("row", unit))
                            except Exception as exc:
                                self.events.put(("error", f"EasyTier 通道意外退出，第 {et_restarts} 次自恢复失败：{describe(exc)}"))
                                et_check_at = time.monotonic() + min(15.0, 2.0 * et_restarts)
                        else:
                            has_ts_alive = bool(ts_cfg["peer"])
                            if has_ts_alive:
                                et_fatal_stopped = True
                                self.events.put(("error", "EasyTier 通道多次异常退出，Tailscale 备用通道继续保持在线。"))
                            else:
                                self.events.put(("error", "EasyTier 通道多次异常退出且无法恢复，已停止该授权中转。"))
                                break
                if changing is None or changing.done():
                    try:
                        kind, key, rev, payload = session.changes.get_nowait()
                        if key == unit:
                            if kind == "time":
                                changing = asyncio.create_task(self.apply_change(info, session, rev, payload))
                            elif kind == "gpus":
                                changing = asyncio.create_task(self.apply_gpu_change(info, session, rev, payload))
                            elif kind == "backup_ts":
                                changing = asyncio.create_task(apply_backup_ts(payload))
                            elif kind == "backup_et":
                                changing = asyncio.create_task(apply_backup_et(payload, actual))
                    except queue.Empty:
                        pass
                await asyncio.sleep(0.15)
            if self.preserve_on_stop and not session.stop.is_set():
                info["skip_exit_cleanup"] = True
                extra = {"resume_after_upgrade": True} if self.preserve_for_upgrade else {}
                self.update(unit, state="待核实", resume_on_start=True, **extra)
            else:
                self.update(unit, state="收回中", resume_on_start=False, resume_after_upgrade=False)
        finally:
            accepting = False
            if et_tunnel is not None:
                with self.guard:
                    self.et_tunnels.pop(unit, None)
                await asyncio.to_thread(et_tunnel.stop)
            if backup_et_room is not None:
                easytier_engine.release_room_reservation(backup_et_room)
            closed_servers = []
            async with self.listener_lock:
                for ep, lst, rkey in list(channels):
                    lst.routes.pop(rkey, None)
                    if not lst.routes:
                        self.listeners.pop(ep, None)
                        lst.server.close()
                        if hasattr(lst.server, "abort_clients"):
                            lst.server.abort_clients()
                        closed_servers.append(lst.server)
                channels.clear()
            watcher.cancel()
            keeper.cancel()
            if changing:
                changing.cancel()
            for t in list(running):
                t.cancel()
            await asyncio.gather(watcher, keeper, *([changing] if changing else []), *running, return_exceptions=True)
            if session.changing:
                session.change.set_exception(RuntimeError("授权已结束，操作未确认。"))
            for srv in closed_servers:
                await srv.wait_closed()
