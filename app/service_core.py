"""Shared thread-safe service controller backing the cross-platform daemon, CLI, and Web UI."""
from functools import partial
import os
from pathlib import Path
import subprocess as sp
import threading
import time

from easytier_config import easytier_status, validate_relay_url
import file_console
import hosts_store
from lease_state import CLOSED, attach_managers, describe, load_device_aliases, state_lists, validate_unit
import monitor_console
import platform_compat
from version import APP_VERSION, GITHUB_REPO


def _confirmed(reply, timeout, operation):
    """只有对应操作完成后才能向 CLI / Web 返回成功。超时不取消仍在执行的远端操作。"""
    from concurrent.futures import TimeoutError as FutureTimeout

    try:
        return reply.result(timeout=timeout)
    except FutureTimeout as exc:
        raise TimeoutError(f"{operation}尚未确认，等待超时，请刷新查看状态。") from exc


class ServiceCore:
    """Owns active per-host Managers, file locks, event draining, and unified API operations."""

    def __init__(self):
        self._lock = threading.RLock()
        self.managers = {}
        self.locks = {}
        self.attach_errors = {}
        self.recent_errors = []
        self._stop = threading.Event()
        self._pump_thread = None
        self._monitor = monitor_console.BackgroundMonitor()
        self._file_inv = file_console.Inventory(on_emit=lambda ev: None)
        self._file_lock = threading.Lock()

    def start(self):
        self.attach_hosts()
        self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
        self._pump_thread.start()
        self._monitor.start()

    def shutdown(self, preserve_for_resume: bool = False, *, upgrade: bool = False):
        self._stop.set()
        self._monitor.stop()
        with self._lock:
            mgrs = list(self.managers.values())
            lks = list(self.locks.values())
            self.managers.clear()
            self.locks.clear()
        for m in mgrs:
            m.prepare_shutdown(preserve_for_resume, upgrade=upgrade)
        for m in mgrs:
            try:
                m.shutdown(preserve_for_resume=preserve_for_resume, upgrade=upgrade)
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
        with self._lock:
            self.recent_errors.append({"ts": time.time(), "text": str(text)})
            if len(self.recent_errors) > 30:
                self.recent_errors = self.recent_errors[-30:]

    def attach_hosts(self) -> dict:
        with self._lock:
            return attach_managers(self.managers, self.locks, self.attach_errors, self._record_error)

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
                    if kind == "error":
                        self._record_error(f"{manager.target} · {msg}")
                    elif kind == "warn":
                        self._record_error(f"{manager.target} · [安全拦截] {msg}")
            self._stop.wait(0.12)

    def _find_manager(self, unit: str):
        validate_unit(unit)
        with self._lock:
            matches = [m for m in self.managers.values() if m.has_unit(unit)]
        if len(matches) != 1:
            raise ValueError("找不到唯一的授权记录，请刷新后重试。")
        return matches[0]

    @hosts_store.snapshot_directory()
    def get_state(self) -> dict:
        try:
            hosts = hosts_store.load_hosts()
        except Exception as exc:
            hosts = {}
            self._record_error("读取主机配置失败：" + describe(exc))
        with self._lock:
            managers = self.managers.copy()
            errs = list(self.recent_errors[-10:])
        aliases = load_device_aliases() if managers else {}
        rows, host_list = state_lists(hosts, managers, aliases, include_transport=True)
        return {
            "rows": rows,
            "hosts": host_list,
            "available": list(managers),
            "busy": any(m.pending for m in managers.values()),
            "data_dir": str(hosts_store.data_dir()),
            "app_version": APP_VERSION,
            "github_repo": GITHUB_REPO,
            "platform": "windows" if platform_compat.IS_WINDOWS else "linux",
            "local_host_supported": platform_compat.IS_LINUX,
            "easytier": easytier_status(),
            "settings": self.get_settings(),
            "recent_errors": errs,
        }

    # ---------------- Settings & Autostart ----------------

    @staticmethod
    def _linux_systemd_unit() -> Path:
        xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        return Path(xdg) / "systemd" / "user" / "gpu-share-manager.service"

    def _linux_autostart_status(self) -> tuple:
        if not platform_compat.IS_LINUX:
            return False, False
        unit = self._linux_systemd_unit()
        if not unit.is_file():
            return False, False
        try:
            r = sp.run(
                ["systemctl", "--user", "is-enabled", "gpu-share-manager.service"],
                capture_output=True, text=True, timeout=4, check=False,
            )
            return True, r.returncode == 0 and r.stdout.strip() == "enabled"
        except Exception:
            return False, False

    def get_settings(self) -> dict:
        cfg = hosts_store.load_settings()
        supported, enabled = self._linux_autostart_status()
        cfg["autostart_supported"] = supported
        cfg["autostart"] = enabled
        return cfg

    def update_settings(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("设置格式无效。")
        if "auto_resume" in patch and patch["auto_resume"] is not None:
            hosts_store.save_settings({"auto_resume": bool(patch["auto_resume"])})
        if "autostart" in patch and patch["autostart"] is not None:
            if not platform_compat.IS_LINUX:
                raise ValueError("请在桌面端「设置」中切换开机自启。")
            supported, _ = self._linux_autostart_status()
            if not supported:
                raise ValueError("未检测到 systemd --user 服务（gpu-share-manager.service），无法自动切换开机自启。")
            action = "enable" if bool(patch["autostart"]) else "disable"
            r = sp.run(
                ["systemctl", "--user", action, "gpu-share-manager.service"],
                capture_output=True, text=True, timeout=8, check=False,
            )
            if r.returncode != 0:
                msg = (r.stderr or r.stdout or "").strip()
                raise RuntimeError("切换 systemd 开机自启失败：" + (msg or f"exit {r.returncode}"))
        return {"settings": self.get_settings(), "state": self.get_state()}

    # ---------------- EasyTier ----------------

    def easytier_info(self, refresh: bool = False) -> dict:
        import easytier_engine

        return {
            "status": easytier_status(),
            "relays": easytier_engine.probe_relays(refresh=bool(refresh)),
        }

    def easytier_set_config(self, *, custom_relay=None, preferred_relay=None, default_lock_device=None) -> dict:
        import easytier_engine

        cfg = easytier_engine.save_config(
            custom_relay=custom_relay,
            preferred_relay=preferred_relay,
            default_lock_device=default_lock_device,
        )
        return {
            "config": cfg,
            "status": easytier_status(),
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
        from request_info import lan_interfaces, tailscale_devices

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

    def set_device_alias(self, peer_id: str, alias: str, unit: str = "") -> dict:
        from request_info import save_device_alias

        pid = str(peer_id or "").strip()
        if not pid and unit:
            mgr = self._find_manager(str(unit).strip())
            r_snap = mgr.snapshot_row(str(unit).strip()) or {}
            pid = str(r_snap.get("peer_id") or r_snap.get("ts_backup_peer_id") or "").strip()
        if not pid:
            raise ValueError("该授权未绑定可设置别名的 Tailscale 设备。")
        old_alias = load_device_aliases().get(pid, "").strip()
        save_device_alias(pid, alias)
        with self._lock:
            mgrs = list(self.managers.values())
        for m in mgrs:
            m.sync_device_alias(pid, old_alias, alias)
        res = self.list_peers()
        res["state"] = self.get_state()
        return res

    def rename_lease(self, unit: str, who: str, purpose: str) -> dict:
        mgr = self._find_manager(unit)
        info = mgr.rename_lease(unit, who, purpose)
        info["state"] = self.get_state()
        return info

    def list_remote_dirs(self, ssh_host: str, prefix: str = "/", ssh_config: str = "", transport: str = "ssh") -> dict:
        import ssh_scanner

        return ssh_scanner.complete_remote_dirs(ssh_host, prefix, ssh_config, transport=transport)

    # ---------------- Hosts ----------------

    def scan_ssh(self, extra_files=None) -> dict:
        import ssh_scanner

        return ssh_scanner.scan_ssh_configs(extra_files=extra_files or [])

    def probe_host(self, ssh_host: str, ssh_config: str = "") -> dict:
        import ssh_scanner

        return ssh_scanner.probe_ssh_host(ssh_host, ssh_config)

    def probe_local_host(self, host_id: str = "") -> dict:
        import ssh_scanner

        return ssh_scanner.probe_local_host(host_id)

    def import_ssh_entry(self, alias: str, hostname: str, port: int = 22, user: str = "", identity_file: str = "") -> dict:
        cfg_ref = hosts_store.upsert_portable_ssh_entry(alias, hostname, int(port or 22), user, identity_file)
        return {"ssh_host": alias, "ssh_config": cfg_ref}

    def save_host(self, raw_host: dict) -> dict:
        from leases import edit_host

        normalized = hosts_store.normalize_host(raw_host)
        hid = normalized["id"]
        with self._lock:
            edit_host(hid, normalized, self.managers.get(hid))
            self.attach_hosts()
        return {"id": hid, "host": normalized, "state": self.get_state()}

    def delete_host(self, hid: str) -> dict:
        from leases import edit_host

        hid = hosts_store.validate_host_id(str(hid or ""))
        with self._lock:
            edit_host(hid, None, self.managers.get(hid))
            if hid in self.managers:
                m = self.managers.pop(hid)
                m.shutdown()
                lk = self.locks.pop(hid, None)
                if lk:
                    lk.close()
        return {"id": hid, "state": self.get_state()}

    def refresh_host_gpus(self, hid: str) -> dict:
        import ssh_scanner
        from leases import refresh_inventory

        cfg = hosts_store.get_host(hid)
        if hosts_store.is_local_host(cfg):
            probed = ssh_scanner.probe_local_host(hid)
        else:
            probed = ssh_scanner.probe_ssh_host(cfg["ssh_host"], cfg.get("ssh_config", ""))
        with self._lock:
            refreshed = refresh_inventory(cfg, probed, self.managers.get(hid))
        return {
            "id": hid,
            "gpu_count": refreshed["gpu_count"],
            "gpu_model": probed["gpu_model"],
            "warnings": probed.get("warnings") or [],
            "state": self.get_state(),
        }

    # ---------------- Leases ----------------

    def grant_direct(self, data: dict, *, wait_live: bool = True, timeout: float = 45.0) -> dict:
        from request_info import check_tailscale_peer, validate_lan_pair

        target = str(data.get("target") or "").strip()
        with self._lock:
            if target not in self.managers:
                self.attach_hosts()
            if target not in self.managers:
                raise ValueError("该主机当前不可用或正在由另一个管理器实例负责，请检查「主机管理」。")
            manager = self.managers[target]

        data = manager.restore_request(data)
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
            old_row = manager.reopen_check(source, live=data.get("reconfigure") is True)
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
                validate_relay_url(et_relay)
        elif net_mode == "lan":
            lan_bind, peer_ip = validate_lan_pair(lan_bind, peer_ip)
        else:
            peer_node, _, _, ts_st = check_tailscale_peer(peer_ip)
            expected_peer_id = peer_node["ID"]
            if not who:
                from request_info import resolve_peer_label
                who = resolve_peer_label(peer_node, ts_st, fallback_who=peer_ip)[:32]

        # 开通线程在整个租期内保持运行，连接可用时就应答本次请求。
        from concurrent.futures import Future
        started = Future()
        manager.run_task(
            partial(
                manager.grant,
                on_live=started.set_result,
                unlimited=unlimited,
                expected_peer_id=expected_peer_id,
                source=source,
                replace_source=data.get("replace_source") or None,
                retry_resume=data.get("retry_resume") is True,
                workspace_unit=data.get("workspace_unit") or None,
                reconfigure=data.get("reconfigure") is True,
                expected_created=data.get("expected_created"),
                expected_revision=data.get("expected_revision"),
                extra_dir_ids=extra_dir_ids,
                net_mode=net_mode,
                lan_bind=lan_bind,
                et_lock_device=et_lock_device,
                et_relay=et_relay,
            ),
            peer_ip, who, purpose, minutes, role, gpus, memory, cpu,
            completion=started,
        )
        if not wait_live:
            return {"started": True, "target": target}
        unit = _confirmed(started, timeout, "开通授权")
        if not unit:
            raise RuntimeError("授权在开通完成前已停止。")
        code = manager.get_connect_code(unit)
        st = self.get_state()
        row = next((r for r in st["rows"] if r["unit"] == unit), None)
        return {"unit": unit, "row": row, "code": code, "state": st}

    def get_code(self, unit: str) -> dict:
        return self._find_manager(unit).get_connect_code(unit)

    def adjust(self, unit: str, revision: int, minutes: int, unlimited: bool, *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        reply = mgr.adjust(unit, int(revision), int(minutes), bool(unlimited))
        if wait:
            _confirmed(reply, 20.0, f"{unit} 调整期限")
        return {"unit": unit, "state": self.get_state()}

    def adjust_gpus(self, unit: str, revision: int, gpus: str, *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        reply = mgr.adjust_gpus(unit, int(revision), str(gpus))
        info = _confirmed(reply, 20.0, f"{unit} 调整显卡") if wait else {}
        return {"unit": unit, "adjusted": info, "state": self.get_state()}

    def attach_backup(self, unit: str, backup_kind: str = "", peer_ip: str = "", et_relay: str = "", *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        reply = mgr.attach_backup(unit, backup_kind=backup_kind, peer_ip=peer_ip, et_relay=et_relay)
        info = {}
        code = None
        if wait:
            info = _confirmed(reply, 45.0, f"{unit} 加绑备用通道")
            code = mgr.get_connect_code(unit)
        return {"unit": unit, "backup": info, "code": code, "state": self.get_state()}

    def revoke(self, unit: str, delete: bool = False, *, wait: bool = True) -> dict:
        mgr = self._find_manager(unit)
        snap = mgr.snapshot_row(unit)
        if not snap:
            raise ValueError("找不到该授权记录。")
        if delete and snap["state"] in CLOSED:
            reply = mgr.delete_record(unit)
        else:
            reply = mgr.revoke(unit, delete=delete)
        if wait:
            _confirmed(reply, 45.0 if delete else 25.0, f"{unit} 清理" if delete else f"{unit} 撤销")
        return {"unit": unit, "deleted": delete and wait, "state": self.get_state()}

    def revoke_all(self) -> dict:
        with self._lock:
            mgrs = list(self.managers.values())
        replies = {}
        failed = []
        for mgr in mgrs:
            for unit, row in mgr.snapshot().items():
                if row["state"] == "使用中":
                    try:
                        replies[unit] = mgr.revoke(unit, delete=False)
                    except (ValueError, RuntimeError) as exc:
                        failed.append(f"{unit} · {describe(exc)}")
        deadline = time.monotonic() + 25.0
        for unit, reply in replies.items():
            try:
                _confirmed(reply, max(0, deadline - time.monotonic()), "撤销")
            except (RuntimeError, TimeoutError) as exc:
                failed.append(f"{unit} · {describe(exc)}")
        if failed:
            raise RuntimeError("以下授权未确认收回，请刷新查看状态：\n" + "\n".join(failed))
        return {"revoked": list(replies), "state": self.get_state()}

    # ---------------- Monitor ----------------

    def monitor_live(self, source_kind: str, target: str, window_sec: int = 3600) -> dict:
        if source_kind == "link":
            return monitor_console.sample_link_live(target, window_sec=int(window_sec or 3600))
        return monitor_console.sample_host_live(target, window_sec=int(window_sec or 3600))

    def monitor_history(self, source_kind: str, target: str, window_sec: int = 3600) -> dict:
        return {
            "source_kind": source_kind,
            "target": target,
            **monitor_console.history_view(source_kind, target, window_sec=int(window_sec)),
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
        import borrower_tools
        return borrower_tools.borrower_status()

    def borrower_peek(self, code: str) -> dict:
        import borrower_tools
        return borrower_tools.peek_connect_code(code)

    def borrower_import(self, code: str, alias: str = "") -> dict:
        import borrower_tools
        return borrower_tools.import_connect_code(code, alias)

    def borrower_remove(self, alias: str) -> dict:
        import borrower_tools
        return borrower_tools.remove_client_link(alias)

    def borrower_test(self, alias: str) -> dict:
        import borrower_tools
        return borrower_tools.test_client_link(alias)

    def borrower_stop_tunnel(self, alias: str) -> dict:
        import borrower_tools
        return borrower_tools.stop_client_tunnel(alias)

    # ---------------- Updates ----------------

    def check_update(self) -> dict:
        import updater

        return updater.check_for_update()
