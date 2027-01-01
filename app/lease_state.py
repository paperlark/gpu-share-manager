"""Shared lease state and public fields for online and offline readers."""
import json
from pathlib import Path
import re

import hosts_store

CONTROLLER = Path(__file__).resolve().parent / "gateway" / "access.py"
GENERIC_PEER_HOSTS = {"device-of-shared-to-user", "shared-to-user", "localhost"}
UNIT = re.compile(r"gpu-lease-[a-f0-9]{16}")
CLOSED = {"已撤销", "已到期", "已停止", "待恢复"}
_PRIVATE_FIELDS = (
    "storage_dirs", "public_key", "peer_id", "sealed_profile", "sealed_code", "sealed_et_room",
    "relay_ip", "ts_backup_peer_id", "ts_backup_bind", "workspace_origin",
)


def validate_unit(unit):
    if not UNIT.fullmatch(unit):
        raise ValueError("授权编号不合法，已停止操作。")
    return unit


def data_root(target):
    return hosts_store.host_data_dir(target)


def _strip_private(row):
    for key in _PRIVATE_FIELDS:
        row.pop(key, None)
    return row


def public_row(row):
    """列表只展示公开状态，离线读取历史也不返回封存的连接配置。"""
    return _strip_private(dict(row))


def describe(error):
    import subprocess as sp

    if isinstance(error, sp.CalledProcessError):
        return "无法完成组机 SSH 或 Tailscale 操作。请检查网络、所选主机和 SSH 登录。"
    if isinstance(error, sp.TimeoutExpired):
        return "连接超时。请检查中转电脑到组机的网络。"
    return str(error)[:300] or "操作失败，请检查连接。"


def is_generic_peer_host(name):
    s = str(name or "").strip()
    return (not s) or s.lower() in GENERIC_PEER_HOSTS


def _aliases_file() -> Path:
    return hosts_store.data_dir() / "device_aliases.json"


def load_device_aliases() -> dict:
    p = _aliases_file()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return {str(k).strip(): str(v).strip()[:32] for k, v in raw.items() if str(k).strip() and str(v).strip()}
    except Exception:
        pass
    return {}


def _apply_alias(row, key, alias):
    base = str(row.get(key + "_base") or "").strip()
    current = base or str(row.get(key) or "")
    if is_generic_peer_host(current) or alias.lower() == current.lower():
        row[key] = alias
    elif base or alias.lower() not in current.lower():
        row[key] = f"{alias} ({current})"


def state_lists(hosts, managers, aliases, *, include_transport):
    """Build both lists from one snapshot per manager. Do not hold its guard over tunnel I/O."""
    rows, counts = [], {}
    for target, manager in managers.items():
        cfg = hosts.get(target, manager.config)
        with manager.guard:
            snapshot = [(u, dict(r), bool(manager.sessions.get(u) and manager.sessions[u].changing))
                        for u, r in manager.rows.items()]
        active = 0
        for unit, row, changing in snapshot:
            if row["state"] not in CLOSED:
                active += 1
            tunnel = None
            if row["state"] == "使用中" and (row.get("net_mode") == "easytier" or row.get("backup_mode") == "easytier"):
                tunnel = manager.get_et_live_stats(unit)
            workspace = row.get("workspace_origin") or cfg
            pid = str(row.get("peer_id") or "")
            backup = str(row.get("ts_backup_peer_id") or "")
            if pid and aliases.get(pid, "").strip():
                _apply_alias(row, "device", aliases[pid].strip())
            if backup and aliases.get(backup, "").strip():
                _apply_alias(row, "ts_backup_device", aliases[backup].strip())
            extras = hosts_store.resolve_row_extra_dirs(row, cfg)
            for extra in extras:
                if "mount" not in extra:
                    extra["mount"] = hosts_store.extra_dir_sandbox_mount(
                        extra, cfg.get("home", ""), cfg.get("readonly_binds")
                    )
            _strip_private(row)
            row.update(
                can_rename_device=bool(pid or backup),
                device_alias=aliases.get(pid or backup, "").strip(),
                unit=unit,
                target=target,
                host_label=cfg.get("label", target),
                host_home=workspace["home"],
                workspace_root=workspace["workspace_root"],
                extra_dirs=extras,
                host_port=cfg.get("port", 24090),
                gpu_model=cfg.get("gpu_model", ""),
            )
            if include_transport:
                row["transport"] = cfg.get("transport", "ssh")
            row["changing"] = changing
            row["et_tunnel"] = tunnel
            rows.append(row)
        counts[target] = active
    rows.sort(key=lambda r: r["created"], reverse=True)
    host_list = [dict(cfg, available=hid in managers, active_count=counts.get(hid, 0))
                 for hid, cfg in hosts.items()]
    return rows, host_list


@hosts_store.snapshot_directory()
def attach_managers(managers, locks, attach_errors, on_error):
    """Lock each new target, then validate the registry once for the whole batch."""
    def read_hosts():
        try:
            return hosts_store.load_hosts()
        except Exception as exc:
            on_error("读取主机配置 data/hosts.json 失败：" + describe(exc))
            return {}

    pending = {}
    try:
        hosts = read_hosts()
        upgrade_resume = hosts_store.has_recent_upgrade_resume_marker()
        for target in hosts:
            if target in managers:
                continue
            root = data_root(target)
            root.mkdir(parents=True, exist_ok=True)
            lock = (root / "manager.lock").open("a+b")
            try:
                hosts_store.lock_file_nonblocking(lock)
            except OSError:
                lock.close()
                continue
            pending[target] = (root, lock)
        if not pending:
            if upgrade_resume and (not hosts or all(h in managers for h in hosts)):
                hosts_store.clear_upgrade_resume_marker()
            return hosts

        # Other managers may have edited or deleted a target before its lock
        # became ours. Only use configurations read after all locks are held.
        hosts = read_hosts()
        from functools import partial
        from leases import Manager
        for target, (root, lock) in list(pending.items()):
            if target not in hosts:
                continue
            try:
                manager = Manager(root, target, config=hosts[target])
            except Exception as exc:
                msg = f"{target} 接管失败，其他主机不受影响：{describe(exc)}"
                if attach_errors.get(target) != msg:
                    attach_errors[target] = msg
                    on_error(msg)
                continue
            attach_errors.pop(target, None)
            locks[target] = lock
            del pending[target]
            managers[target] = manager
            if manager.has_active():
                if upgrade_resume:
                    manager.run_task(partial(manager.recover, force_resume_upgrade=True))
                else:
                    manager.run_task(manager.recover)
        if upgrade_resume and all(h in managers for h in hosts):
            hosts_store.clear_upgrade_resume_marker()
        return hosts
    finally:
        for _, lock in pending.values():
            lock.close()
