"""Shared thread-safe service controller backing the cross-platform daemon, CLI, and Web UI."""
from functools import partial
import json
import threading
import time

import borrower_tools
import easytier_engine
import file_console
import hosts_store
from leases import CLOSED, Manager, data_root, describe, validate_unit
import monitor_console
import platform_compat
from request_info import (
    check_tailscale_peer,
    is_generic_peer_host,
    lan_interfaces,
    load_device_aliases,
    save_device_alias,
    tailscale_devices,
    validate_lan_pair,
)
import ssh_scanner
import updater
from version import APP_VERSION, GITHUB_REPO


class ServiceCore:
    """Owns active per-host Managers, file locks, event draining, and unified API operations."""

    def __init__(self):
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self.managers = {}
        self.locks = {}
        self.attach_errors = {}
        self.recent_errors = []
        self._event_seq = 0
        self._last_events = []  # list of (seq, target, kind, msg)
        self._stop = threading.Event()
        self._pump_thread = None
        self._file_inv = file_console.Inventory(on_emit=lambda ev: None)
        self._file_lock = threading.Lock()

    def start(self):
        self.attach_hosts()
        self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
        self._pump_thread.start()

    def shutdown(self):
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
            mgrs = list(self.managers.values())
            lks = list(self.locks.values())
            self.managers.clear()
            self.locks.clear()
        for m in mgrs:
            m.stop_event.set()
        for m in mgrs:
            try:
                m.shutdown()
            except Exception:
                pass
        for lk in lks:
            try:
                lk.close()
            except Exception:
                pass
        with self._file_lock:
            self._file_inv.reset()

    def _record_error(self, text: str):
        with self._cv:
            self.recent_errors.append({"ts": time.time(), "text": str(text)})
            if len(self.recent_errors) > 30:
                self.recent_errors = self.recent_errors[-30:]
            self._cv.notify_all()

    def attach_hosts(self) -> dict:
        try:
            hosts = hosts_store.load_hosts()
        except Exception as exc:
            self._record_error("读取主机配置 data/hosts.json 失败：" + describe(exc))
            return {}
        with self._lock:
            for target in list(hosts):
                if target in self.managers:
                    continue
                root = data_root(target)
                root.mkdir(parents=True, exist_ok=True)
                lock = (root / "manager.lock").open("a+b")
                try:
                    platform_compat.lock_file_nonblocking(lock)
                except OSError:
                    lock.close()
                    continue
                try:
                    manager = Manager(root, target)
                except Exception as exc:
                    lock.close()
                    msg = f"{target} 接管失败，其他主机不受影响：{describe(exc)}"
                    if self.attach_errors.get(target) != msg:
                        self.attach_errors[target] = msg
                        self._record_error(msg)
                    continue
                self.attach_errors.pop(target, None)
                self.locks[target] = lock
                self.managers[target] = manager
                if any(r["state"] == "待核实" for r in manager.snapshot().values()):
                    manager.run_task(manager.recover)
        return hosts

    def _pump_loop(self):
        retry_at = time.monotonic() + 3.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= retry_at:
                try:
                    hosts = hosts_store.load_hosts()
                    with self._lock:
                        missing = any(h not in self.managers for h in hosts)
                    if missing:
                        self.attach_hosts()
                except Exception:
                    pass
                retry_at = now + 3.0
            with self._lock:
                mgrs = list(self.managers.values())
            for manager in mgrs:
                while not manager.events.empty():
                    kind, msg = manager.events.get()
                    with self._cv:
                        self._event_seq += 1
                        self._last_events.append((self._event_seq, manager.target, kind, msg))
                        if len(self._last_events) > 200:
                            self._last_events = self._last_events[-200:]
                        if kind == "error":
                            self.recent_errors.append({"ts": time.time(), "text": f"{manager.target} · {msg}"})
                            if len(self.recent_errors) > 30:
                                self.recent_errors = self.recent_errors[-30:]
                        elif kind == "warn":
                            self.recent_errors.append({"ts": time.time(), "text": f"{manager.target} · [安全拦截] {msg}"})
                            if len(self.recent_errors) > 30:
                                self.recent_errors = self.recent_errors[-30:]
                        self._cv.notify_all()
            self._stop.wait(0.12)

    def _find_manager(self, unit: str) -> Manager:
        validate_unit(unit)
        with self._lock:
            matches = [m for m in self.managers.values() if unit in m.snapshot()]
        if len(matches) != 1:
            raise ValueError("找不到唯一的授权记录，请刷新后重试。")
        return matches[0]

    def _wait_event(self, target: str, after_seq: int, wanted_kinds: set, timeout: float = 45.0):
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                for seq, ev_target, kind, msg in self._last_events:
                    if seq <= after_seq or ev_target != target:
                        continue
                    if kind == "error":
                        raise RuntimeError(msg)
                    if kind in wanted_kinds:
                        return kind, msg
                rem = deadline - time.monotonic()
                if rem <= 0 or self._stop.is_set():
                    raise TimeoutError("等待操作确认超时，请稍后刷新查看状态。")
                self._cv.wait(timeout=min(rem, 0.4))

    def get_state(self) -> dict:
        try:
            hosts = hosts_store.load_hosts()
        except Exception as exc:
            hosts = {}
            self._record_error("读取主机配置失败：" + describe(exc))
        aliases = load_device_aliases()
        rows = []
        with self._lock:
            mgr_items = list(self.managers.items())
            errs = list(self.recent_errors[-10:])
        for target, manager in mgr_items:
            cfg = hosts.get(target, manager.config)
            et_live_units = []
            with manager.guard:
                snap_items = [(u, dict(r), bool(manager.sessions.get(u) and manager.sessions[u].changing)) for u, r in manager.rows.items()]
            for unit, row, is_changing in snap_items:
                if (row.get("net_mode") == "easytier" or row.get("backup_mode") == "easytier") and row.get("state") == "使用中":
                    et_live_units.append(unit)
            et_stats_map = {u: manager.get_et_live_stats(u) for u in et_live_units}
            for unit, row, is_changing in snap_items:
                public = {k: v for k, v in row.items() if k not in (
                    "public_key", "peer_id", "sealed_profile", "sealed_code", "sealed_et_room",
                    "relay_ip", "ts_backup_peer_id", "ts_backup_bind")}
                pid = str(row.get("peer_id") or "")
                alias = aliases.get(pid, "").strip()
                if alias:
                    cur_dev = str(public.get("device") or "")
                    if is_generic_peer_host(cur_dev):
                        public["device"] = alias
                    elif alias.lower() not in cur_dev.lower():
                        public["device"] = f"{alias} ({cur_dev})"
                row_extras = hosts_store.resolve_row_extra_dirs(row, cfg)
                for ed in row_extras:
                    if "mount" not in ed:
                        ed["mount"] = hosts_store.extra_dir_sandbox_mount(
                            ed, cfg.get("home", ""), cfg.get("readonly_binds")
                        )
                public.update(
                    unit=unit,
                    target=target,
                    host_label=cfg.get("label", target),
                    host_home=cfg.get("home", ""),
                    workspace_root=cfg.get("workspace_root", cfg.get("home", "")),
                    extra_dirs=row_extras,
                    host_port=cfg.get("port", 24090),
                    gpu_model=cfg.get("gpu_model", ""),
                    transport=cfg.get("transport", "ssh"),
                    changing=is_changing,
                    et_tunnel=et_stats_map.get(unit),
                )
                rows.append(public)
        rows.sort(key=lambda r: r["created"], reverse=True)
        host_list = []
        with self._lock:
            for hid, cfg in hosts.items():
                item = dict(cfg)
                m = self.managers.get(hid)
                item["available"] = hid in self.managers
                item["active_count"] = sum(1 for r in m.snapshot().values() if r["state"] not in CLOSED) if m else 0
                host_list.append(item)
            avail = list(self.managers)
            busy = any(m.pending for m in self.managers.values())
        return {
            "rows": rows,
            "hosts": host_list,
            "available": avail,
            "busy": busy,
            "data_dir": str(hosts_store.data_dir()),
            "app_version": APP_VERSION,
            "github_repo": GITHUB_REPO,
            "platform": "windows" if platform_compat.IS_WINDOWS else "linux",
            "local_host_supported": platform_compat.IS_LINUX,
            "easytier": easytier_engine.easytier_status(),
            "recent_errors": errs,
        }

    # ---------------- EasyTier ----------------

    def easytier_info(self, refresh: bool = False) -> dict:
        return {
            "status": easytier_engine.easytier_status(),
            "relays": easytier_engine.probe_relays(refresh=bool(refresh)),
        }

    def easytier_set_config(self, *, custom_relay=None, preferred_relay=None, default_lock_device=None) -> dict:
        cfg = easytier_engine.save_config(
            custom_relay=custom_relay,
            preferred_relay=preferred_relay,
            default_lock_device=default_lock_device,
        )
        return {
            "config": cfg,
            "status": easytier_engine.easytier_status(),
            "relays": easytier_engine.probe_relays(refresh=True),
        }

    def easytier_unbind(self, unit: str) -> dict:
        mgr = self._find_manager(unit)
        mgr.reset_et_binding(unit)
        return {"unit": unit, "state": self.get_state()}

    def easytier_set_lock(self, unit: str, lock_device: bool) -> dict:
        mgr = self._find_manager(unit)
        mgr.set_et_lock(unit, bool(lock_device))
        return {"unit": unit, "lock_device": bool(lock_device), "state": self.get_state()}

    # ---------------- Peers ----------------

    def list_peers(self) -> dict:
        ts_devs, ts_err = [], ""
        try:
            ts_devs = tailscale_devices()
        except Exception as exc:
            ts_err = describe(exc)
        lans = []
        try:
            lans = lan_interfaces()
        except Exception:
            pass
        return {"devices": ts_devs, "ts_error": ts_err, "lans": lans}

    def set_device_alias(self, peer_id: str, alias: str) -> dict:
        save_device_alias(peer_id, alias)
        res = self.list_peers()
        res["state"] = self.get_state()
        return res

    # ---------------- Hosts ----------------

    def scan_ssh(self, extra_files=None) -> dict:
        return ssh_scanner.scan_ssh_configs(extra_files=extra_files or [])

    def probe_host(self, ssh_host: str, ssh_config: str = "") -> dict:
        return ssh_scanner.probe_ssh_host(ssh_host, ssh_config)

    def probe_local_host(self, host_id: str = "") -> dict:
        return ssh_scanner.probe_local_host(host_id)

    def import_ssh_entry(self, alias: str, hostname: str, port: int = 22, user: str = "", identity_file: str = "") -> dict:
        cfg_ref = hosts_store.upsert_portable_ssh_entry(alias, hostname, int(port or 22), user, identity_file)
        return {"ssh_host": alias, "ssh_config": cfg_ref}

    def save_host(self, raw_host: dict) -> dict:
        normalized = hosts_store.normalize_host(raw_host)
        hid = normalized["id"]
        with self._lock:
            mgr = self.managers.get(hid)
            if mgr and mgr.has_active():
                old_cfg = mgr.config
                for immutable in ("transport", "ssh_host", "ssh_config", "user", "home", "workspace_root", "port"):
                    if old_cfg.get(immutable) != normalized.get(immutable):
                        raise ValueError("该主机当前有生效中的授权，请先撤销后再修改连接模式、SSH 地址、用户名、根目录或端口。")
        hosts_store.upsert_host(normalized)
        with self._lock:
            if hid in self.managers:
                self.managers[hid].reload_config()
        self.attach_hosts()
        return {"id": hid, "host": normalized, "state": self.get_state()}

    def delete_host(self, hid: str) -> dict:
        hid = hosts_store.validate_host_id(str(hid or ""))
        with self._lock:
            if hid in self.managers:
                if self.managers[hid].has_active():
                    raise ValueError("该主机仍有生效中或待核实的授权，请先撤销后再移除主机。")
                m = self.managers.pop(hid)
                m.shutdown()
                lk = self.locks.pop(hid, None)
                if lk:
                    lk.close()
        hosts_store.remove_host(hid)
        return {"id": hid, "state": self.get_state()}

    def refresh_host_gpus(self, hid: str) -> dict:
        cfg = hosts_store.get_host(hid)
        if hosts_store.is_local_host(cfg):
            probed = ssh_scanner.probe_local_host(hid)
        else:
            probed = ssh_scanner.probe_ssh_host(cfg["ssh_host"], cfg.get("ssh_config", ""))
        updated = dict(cfg)
        old_count = int(cfg["gpu_count"])
        old_enabled = list(cfg.get("enabled_gpus", list(range(old_count))))
        new_count = int(probed["gpu_count"])
        updated["gpu_count"] = new_count
        updated["gpu_model"] = probed["gpu_model"]
        updated["gpu_inventory"] = probed["gpu_inventory"]
        if old_enabled == list(range(old_count)):
            updated["enabled_gpus"] = list(range(new_count))
        else:
            kept = [i for i in old_enabled if i < new_count]
            updated["enabled_gpus"] = kept if kept else list(range(new_count))
        hosts_store.upsert_host(updated)
        with self._lock:
            if hid in self.managers:
                self.managers[hid].reload_config()
        return {
            "id": hid,
            "gpu_count": new_count,
            "gpu_model": probed["gpu_model"],
            "warnings": probed.get("warnings") or [],
            "state": self.get_state(),
        }

    # ---------------- Leases ----------------

    def grant_direct(self, data: dict, *, wait_live: bool = True, timeout: float = 45.0) -> dict:
        target = str(data.get("target") or "").strip()
        with self._lock:
            if target not in self.managers:
                self.attach_hosts()
            if target not in self.managers:
                raise ValueError("该主机当前不可用或正在由另一个管理器实例负责，请检查「主机管理」。")
            manager = self.managers[target]
            start_seq = self._event_seq

        net_mode = str(data.get("net_mode") or "tailscale").lower()
        role = str(data.get("role") or "外借").strip()
        default_who = "EasyTier 借用人" if net_mode == "easytier" else ("局域网设备" if net_mode == "lan" else "")
        who = str(data.get("who") or "").strip() or default_who
        purpose = str(data.get("purpose") or "").strip() or ("自用" if role == "自用" else "共享使用")
        if len(who) > 32 or len(purpose) > 100 or role not in ("自用", "外借"):
            raise ValueError("请检查使用人（<=32 字）、用途（<=100 字）和授权类型（自用/外借）。")

        unlimited = bool(data.get("unlimited", False))
        try:
            minutes = 0 if unlimited else int(data.get("minutes", 120))
            memory = int(data.get("memory", 24))
            cpu = int(data.get("cpu", 8))
        except (TypeError, ValueError) as exc:
            raise ValueError("请填写有效的时长（1-525600 分钟）与资源配额。") from exc
        gpus = str(data.get("gpus") or "0").strip()
        extra_dir_ids = data.get("extra_dir_ids")
        source = data.get("source") or None
        peer_ip = str(data.get("peer_ip") or "").strip()
        lan_bind = str(data.get("lan_bind") or "").strip()
        et_lock_device = bool(data.get("et_lock_device", True))
        et_relay = str(data.get("et_relay") or "").strip()
        expected_peer_id = None

        if source:
            old_row = manager.reopen_check(source)
            net_mode = old_row.get("net_mode") or "tailscale"
            peer_ip = old_row.get("peer") or ""
            if net_mode == "tailscale":
                expected_peer_id = old_row.get("peer_id")
                check_tailscale_peer(peer_ip)
            elif net_mode == "easytier":
                et_lock_device = bool(old_row.get("et_lock_device", True))
            else:
                lan_bind = old_row.get("relay_ip") or lan_bind
                validate_lan_pair(lan_bind, peer_ip)
        elif net_mode == "easytier":
            if et_relay and et_relay != "auto":
                easytier_engine.validate_relay_url(et_relay)
        elif net_mode == "lan":
            lan_bind, peer_ip = validate_lan_pair(lan_bind, peer_ip)
        else:
            peer_node, _, _, ts_st = check_tailscale_peer(peer_ip)
            expected_peer_id = peer_node["ID"]
            if not who:
                from request_info import resolve_peer_label
                who = resolve_peer_label(peer_node, ts_st, fallback_who=peer_ip)[:32]

        manager.run_task(
            partial(
                manager.grant,
                unlimited=unlimited,
                expected_peer_id=expected_peer_id,
                source=source,
                extra_dir_ids=extra_dir_ids,
                net_mode=net_mode,
                lan_bind=lan_bind,
                et_lock_device=et_lock_device,
                et_relay=et_relay,
            ),
            peer_ip, who, purpose, minutes, role, gpus, memory, cpu,
        )
        if not wait_live:
            return {"started": True, "target": target}
        _, unit = self._wait_event(target, start_seq, {"live"}, timeout=timeout)
        code = manager.get_connect_code(unit)
        st = self.get_state()
        row = next((r for r in st["rows"] if r["unit"] == unit), None)
        return {"unit": unit, "row": row, "code": code, "state": st}

    def get_code(self, unit: str) -> dict:
        return self._find_manager(unit).get_connect_code(unit)

    def adjust(self, unit: str, revision: int, minutes: int, unlimited: bool, *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        with self._lock:
            start_seq = self._event_seq
        mgr.adjust(unit, int(revision), int(minutes), bool(unlimited))
        if wait:
            self._wait_event(mgr.target, start_seq, {"adjusted"}, timeout=20.0)
        return {"unit": unit, "state": self.get_state()}

    def adjust_gpus(self, unit: str, revision: int, gpus: str, *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        with self._lock:
            start_seq = self._event_seq
        mgr.adjust_gpus(unit, int(revision), str(gpus))
        info = {}
        if wait:
            _, raw = self._wait_event(mgr.target, start_seq, {"gpus_adjusted"}, timeout=20.0)
            info = json.loads(raw)
        return {"unit": unit, "adjusted": info, "state": self.get_state()}

    def attach_backup(self, unit: str, backup_kind: str = "", peer_ip: str = "", et_relay: str = "", *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        with self._lock:
            start_seq = self._event_seq
        mgr.attach_backup(unit, backup_kind=backup_kind, peer_ip=peer_ip, et_relay=et_relay)
        info = {}
        code = None
        if wait:
            _, raw = self._wait_event(mgr.target, start_seq, {"backup_attached"}, timeout=45.0)
            info = json.loads(raw)
            code = mgr.get_connect_code(unit)
        return {"unit": unit, "backup": info, "code": code, "state": self.get_state()}

    def revoke(self, unit: str, delete: bool = False, *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        snap = mgr.snapshot().get(unit)
        if not snap:
            raise ValueError("找不到该授权记录。")
        if delete and snap["state"] in CLOSED:
            mgr.delete_record(unit)
        else:
            mgr.revoke(unit, delete=delete)
        if wait:
            deadline = time.monotonic() + (45.0 if delete else 25.0)
            while time.monotonic() < deadline:
                cur = mgr.snapshot().get(unit)
                if delete and cur is None:
                    break
                if not delete and cur and cur["state"] in CLOSED:
                    break
                time.sleep(0.15)
        return {"unit": unit, "deleted": delete, "state": self.get_state()}

    def revoke_all(self) -> dict:
        with self._lock:
            mgrs = list(self.managers.values())
        units = []
        for mgr in mgrs:
            for unit, row in mgr.snapshot().items():
                if row["state"] == "使用中":
                    mgr.revoke(unit, delete=False)
                    units.append((mgr, unit))
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if all((m.snapshot().get(u) or {}).get("state") in CLOSED for m, u in units):
                break
            time.sleep(0.15)
        return {"revoked": [u for _, u in units], "state": self.get_state()}

    # ---------------- Monitor ----------------

    def monitor_live(self, source_kind: str, target: str, window_sec: int = 3600) -> dict:
        if source_kind == "link":
            return monitor_console.sample_link_live(target, window_sec=int(window_sec or 3600))
        return monitor_console.sample_host_live(target, window_sec=int(window_sec or 3600))

    def monitor_history(self, source_kind: str, target: str, window_sec: int = 3600) -> dict:
        return {
            "source_kind": source_kind,
            "target": target,
            "history": monitor_console._load_history_only(source_kind, target, window_sec=int(window_sec or 3600)),
        }

    # ---------------- Files ----------------

    def files_list(self) -> dict:
        return {"rows": list(reversed(list(file_console.history().values())))}

    def files_scan(self, unit: str) -> dict:
        validate_unit(unit)
        events = []
        with self._file_lock:
            self._file_inv._on_emit = events.append
            self._file_inv.scan(unit)
        summary = next((e for e in events if e.get("kind") == "summary"), {})
        page = next((e for e in events if e.get("kind") == "page"), {})
        return {"summary": summary, "page": page}

    def files_page(self, unit: str, index: int = 0, disk: str = "") -> dict:
        validate_unit(unit)
        events = []
        with self._file_lock:
            if self._file_inv.unit != unit:
                raise ValueError("文件清单已失效，请重新扫描。")
            self._file_inv._on_emit = events.append
            self._file_inv.page(int(index), str(disk or ""))
        return next((e for e in events if e.get("kind") == "page"), {})

    def files_purge(self, unit: str, token: str, disk: str = "") -> dict:
        validate_unit(unit)
        events = []
        with self._file_lock:
            self._file_inv._on_emit = events.append
            self._file_inv.purge(unit, str(token or ""), str(disk or "") or None)
        return next((e for e in events if e.get("kind") == "success"), {})

    # ---------------- Borrower ----------------

    def borrower_status(self) -> dict:
        return borrower_tools.borrower_status()

    def borrower_peek(self, code: str) -> dict:
        return borrower_tools.peek_connect_code(code)

    def borrower_import(self, code: str, alias: str = "") -> dict:
        return borrower_tools.import_connect_code(code, alias)

    def borrower_remove(self, alias: str) -> dict:
        return borrower_tools.remove_client_link(alias)

    def borrower_test(self, alias: str) -> dict:
        return borrower_tools.test_client_link(alias)

    def borrower_stop_tunnel(self, alias: str) -> dict:
        return borrower_tools.stop_client_tunnel(alias)

    # ---------------- Updates ----------------

    def check_update(self) -> dict:
        return updater.check_for_update()
