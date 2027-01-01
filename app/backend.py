"""Private child of the desktop app. All UI communication goes over process pipes."""
import json
from functools import partial
import os
import queue
import sys
import threading
import time

out = sys.stdout
sys.stdout = open(os.devnull, "w")
_send_lock = threading.Lock()


def send(kind, **fields):
    line = json.dumps(dict(kind=kind, **fields), ensure_ascii=True, separators=(",", ":")) + "\n"
    with _send_lock:
        out.write(line)
        out.flush()


def commands(q):
    try:
        for line in sys.stdin:
            q.put(json.loads(line.lstrip("\ufeff")))
    finally:
        q.put({"op": "quit", "reason": "interrupted"})


def _publish_updates(managers, refresh):
    """Coalesce queued row changes. The desktop needs fresh state before each group of replies."""
    replies = []

    def publish():
        refresh()
        for kind, fields in replies:
            send(kind, **fields)
        replies.clear()

    changed = False
    for manager in managers:
        # This loop is the only consumer. Defer new arrivals to the next pass
        # so a busy manager cannot starve commands or the other hosts.
        for _ in range(manager.events.qsize()):
            kind, msg = manager.events.get_nowait()
            if kind in ("error", "warn"):
                if changed:
                    publish()
                send(kind, text=manager.target + " · " + msg)
            elif kind in ("live", "adjusted", "resumed"):
                replies.append((kind, {"unit": msg}))
            elif kind in ("gpus_adjusted", "backup_attached"):
                replies.append((kind, json.loads(msg)))
            changed = True
    if changed:
        publish()


def main():
    import easytier_config
    import hosts_store
    from lease_state import CLOSED, attach_managers, describe, load_device_aliases, state_lists
    from version import APP_VERSION, GITHUB_REPO

    managers = {}
    locks = {}
    attach_errors = {}
    q = queue.Queue()
    threading.Thread(target=commands, args=(q,), daemon=True).start()

    def configured_hosts():
        try:
            return hosts_store.load_hosts()
        except Exception as exc:
            send("error", text="读取主机配置 data/hosts.json 失败：" + describe(exc))
            return {}

    def attach():
        return attach_managers(managers, locks, attach_errors, lambda msg: send("error", text=msg))

    @hosts_store.snapshot_directory()
    def refresh(hosts=None):
        if hosts is None:
            hosts = configured_hosts()
        aliases = load_device_aliases() if managers else {}
        rows, host_list = state_lists(hosts, managers, aliases, include_transport=False)
        send(
            "state",
            rows=rows,
            hosts=host_list,
            available=list(managers),
            busy=any(m.pending for m in managers.values()),
            data_dir=str(hosts_store.data_dir()),
            app_version=APP_VERSION,
            github_repo=GITHUB_REPO,
            easytier=easytier_config.easytier_status(),
            settings=hosts_store.load_settings(),
        )

    def find(unit):
        matches = [m for m in managers.values() if m.has_unit(unit)]
        if len(matches) != 1:
            raise ValueError("找不到唯一的授权记录，请重新选择。")
        return matches[0]

    def run_bg(fn):
        threading.Thread(target=fn, daemon=True).start()

    approval = None
    quit_reason = "interrupted"
    et_stats_cache = {}
    et_poll_busy = False
    monitor = None
    try:
        refresh(attach())
        from monitor_console import BackgroundMonitor
        monitor = BackgroundMonitor()
        monitor.start()
        retry_at = time.monotonic() + 3
        et_poll_at = time.monotonic() + 6
        while True:
            now_t = time.monotonic()
            if now_t >= retry_at:
                hosts = configured_hosts()
                if any(h not in managers for h in hosts):
                    before = len(managers)
                    attach()
                    if before != len(managers):
                        refresh()
                retry_at = now_t + 3
            if now_t >= et_poll_at and not et_poll_busy:
                et_poll_at = now_t + 6
                active_et = []
                for m in list(managers.values()):
                    with m.guard:
                        for u, t in m.et_tunnels.items():
                            active_et.append((u, t))
                if active_et:
                    et_poll_busy = True
                    def _poll_et(pairs=active_et):
                        nonlocal et_poll_busy
                        try:
                            changed = False
                            cur_labels = {}
                            for u, t in pairs:
                                st = t.query_stats(max_age=4.0)
                                lbl = (st or {}).get("label", "")
                                cur_labels[u] = lbl
                                if et_stats_cache.get(u) != lbl:
                                    changed = True
                            et_stats_cache.clear()
                            et_stats_cache.update(cur_labels)
                            if changed:
                                q.put({"op": "_refresh_ui"})
                        except Exception:
                            pass
                        finally:
                            et_poll_busy = False
                    run_bg(_poll_et)
                elif et_stats_cache:
                    et_stats_cache.clear()
            _publish_updates(list(managers.values()), refresh)
            try:
                data = q.get(timeout=.16)
            except queue.Empty:
                continue
            try:
                op = data["op"]
                if op == "quit":
                    quit_reason = str(data.get("reason") or "exit")
                    if quit_reason == "upgrade" and any(m.has_active() for m in managers.values()):
                        try:
                            hosts_store.write_upgrade_resume_marker()
                        except OSError:
                            pass  # Per-record markers are written during shutdown too.
                    break
                if op == "set_settings":
                    saved = hosts_store.save_settings({"auto_resume": data.get("auto_resume")})
                    send("settings", settings=saved)
                    refresh()
                    continue
                if op == "_refresh_ui":
                    refresh()
                    continue
                if op == "easytier_info":
                    ref = bool(data.get("refresh", False))
                    def _load_et(ref=ref):
                        import easytier_engine

                        try:
                            send("easytier_info",
                                 status=easytier_config.easytier_status(),
                                 relays=easytier_engine.probe_relays(refresh=ref))
                        except Exception as exc:
                            send("easytier_info", status=easytier_config.easytier_status(), relays=[], error=describe(exc))
                    run_bg(_load_et)
                    continue
                if op == "easytier_set_config":
                    custom_r = data.get("custom_relay")
                    pref_r = data.get("preferred_relay")
                    def_lock = data.get("default_lock_device")
                    cfg_saved = easytier_config.save_config(
                        custom_relay=custom_r,
                        preferred_relay=pref_r,
                        default_lock_device=def_lock,
                    )
                    sel_relay = cfg_saved.get("preferred_relay") or "auto"
                    def _reload_et(sel_relay=sel_relay):
                        import easytier_engine

                        send("easytier_info",
                             status=easytier_config.easytier_status(),
                             relays=easytier_engine.probe_relays(refresh=True),
                             select_relay=sel_relay)
                    run_bg(_reload_et)
                    continue
                if op == "easytier_unbind":
                    unit = data["unit"]
                    find(unit).reset_et_binding(unit)
                    refresh()
                    send("et_unbound", unit=unit)
                    continue
                if op == "easytier_set_lock":
                    unit = data["unit"]
                    find(unit).set_et_lock(unit, bool(data.get("lock_device", True)))
                    refresh()
                    continue
                if op == "list_peers":
                    selected_pid = str(data.get("selected_peer_id") or "")
                    def _load_peers(selected_pid=selected_pid):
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
                        send("peers", devices=ts_devs, ts_error=ts_err, lans=lans, selected_peer_id=selected_pid)
                    run_bg(_load_peers)
                    continue
                if op == "set_device_alias":
                    from request_info import save_device_alias
                    pid = str(data.get("peer_id") or "").strip()
                    if not pid and data.get("unit"):
                        unit_key = str(data.get("unit") or "").strip()
                        mgr = find(unit_key)
                        r_snap = mgr.snapshot_row(unit_key) or {}
                        pid = str(r_snap.get("peer_id") or r_snap.get("ts_backup_peer_id") or "").strip()
                    if not pid:
                        raise ValueError("该授权未绑定可设置别名的 Tailscale 设备。")
                    alias = str(data.get("alias") or "").strip()
                    old_alias = load_device_aliases().get(pid, "").strip()
                    save_device_alias(pid, alias)
                    for m in list(managers.values()):
                        m.sync_device_alias(pid, old_alias, alias)
                    refresh()
                    def _reload_after_alias(pid=pid):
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
                        send("peers", devices=ts_devs, ts_error=ts_err, lans=lans, selected_peer_id=pid)
                    run_bg(_reload_after_alias)
                    continue
                if op == "rename_lease":
                    unit_key = str(data.get("unit") or "").strip()
                    who = str(data.get("who") or "").strip()
                    purpose = str(data.get("purpose") or "").strip()
                    mgr = find(unit_key)
                    res = mgr.rename_lease(unit_key, who, purpose)
                    refresh()
                    send("lease_renamed", **res)
                    continue
                if op == "list_remote_dirs":
                    seq = int(data.get("seq", 0))
                    ssh_host = str(data.get("ssh_host") or "").strip()
                    ssh_cfg = str(data.get("ssh_config") or "").strip()
                    prefix = str(data.get("prefix") or "/")
                    transport = str(data.get("transport") or "ssh").strip()
                    def _list_dirs(seq=seq, ssh_host=ssh_host, ssh_cfg=ssh_cfg, prefix=prefix, transport=transport):
                        try:
                            import ssh_scanner
                            res = ssh_scanner.complete_remote_dirs(ssh_host, prefix, ssh_cfg, transport=transport)
                            send("remote_dirs", seq=seq, ssh_host=ssh_host, prefix=prefix, **res)
                        except Exception as exc:
                            send("remote_dirs", seq=seq, ssh_host=ssh_host, prefix=prefix, parent="", dirs=[], complete=False, error=describe(exc))
                    run_bg(_list_dirs)
                    continue
                if op == "scan_ssh":
                    seq = int(data.get("seq", 0))
                    extra = data.get("extra_files") or []
                    def _scan(seq=seq, extra=extra):
                        try:
                            import ssh_scanner
                            res = ssh_scanner.scan_ssh_configs(extra_files=extra)
                            send("ssh_scan", seq=seq, sources=res["sources"], entries=res["entries"])
                        except Exception as exc:
                            send("ssh_scan", seq=seq, sources=[], entries=[], error=describe(exc))
                    run_bg(_scan)
                    continue
                if op == "probe_host":
                    seq = int(data.get("seq", 0))
                    ssh_host = str(data.get("ssh_host") or "").strip()
                    ssh_cfg = str(data.get("ssh_config") or "").strip()
                    def _probe(seq=seq, ssh_host=ssh_host, ssh_cfg=ssh_cfg):
                        try:
                            import ssh_scanner
                            res = ssh_scanner.probe_ssh_host(ssh_host, ssh_cfg)
                            send("host_probe", seq=seq, host=res)
                        except Exception as exc:
                            send("host_probe", seq=seq, ssh_host=ssh_host, error=describe(exc))
                    run_bg(_probe)
                    continue
                if op == "import_ssh_entry":
                    seq = int(data.get("seq", 0))
                    alias = str(data.get("alias") or "").strip()
                    hostname = str(data.get("hostname") or "").strip()
                    port_num = int(data.get("port") or 22)
                    user = str(data.get("user") or "").strip()
                    identity_file = str(data.get("identity_file") or "").strip()
                    cfg_ref = hosts_store.upsert_portable_ssh_entry(alias, hostname, port_num, user, identity_file)
                    send("ssh_imported", seq=seq, ssh_host=alias, ssh_config=cfg_ref)
                    continue
                if op == "probe_local_host":
                    seq = int(data.get("seq", 0))
                    hid = str(data.get("id") or "").strip()
                    def _probe_local(seq=seq, hid=hid):
                        try:
                            import ssh_scanner
                            res = ssh_scanner.probe_local_host(hid)
                            send("host_probe", seq=seq, host=res)
                        except Exception as exc:
                            send("host_probe", seq=seq, ssh_host="local", error=describe(exc))
                    run_bg(_probe_local)
                    continue
                if op == "refresh_host_gpus":
                    seq = int(data.get("seq", 0))
                    hid = str(data.get("id") or "").strip()
                    cfg = hosts_store.get_host(hid)
                    def _refresh_gpu(seq=seq, hid=hid, cfg=cfg):
                        try:
                            import ssh_scanner
                            if hosts_store.is_local_host(cfg):
                                probed = ssh_scanner.probe_local_host(hid)
                            else:
                                probed = ssh_scanner.probe_ssh_host(cfg["ssh_host"], cfg.get("ssh_config", ""))
                            q.put({"op": "_host_reloaded", "id": hid, "seq": seq, "cfg": cfg, "probed": probed})
                        except Exception as exc:
                            send("host_refreshed", seq=seq, id=hid, error=describe(exc))
                    run_bg(_refresh_gpu)
                    continue
                if op == "_host_reloaded":
                    from leases import refresh_inventory
                    hid = data["id"]
                    probed = data["probed"]
                    try:
                        refresh_inventory(data["cfg"], probed, managers.get(hid))
                    except Exception as exc:
                        send("host_refreshed", seq=data["seq"], id=hid, error=describe(exc))
                        continue
                    refresh()
                    send("host_refreshed", seq=data.get("seq", 0), id=hid,
                         gpu_count=probed["gpu_count"], gpu_model=probed["gpu_model"],
                         warnings=probed.get("warnings") or [])
                    continue
                if op == "save_host":
                    from leases import edit_host
                    raw_host = data["host"]
                    normalized = hosts_store.normalize_host(raw_host)
                    hid = normalized["id"]
                    edit_host(hid, normalized, managers.get(hid))
                    if hid not in managers:
                        attach()
                    refresh()
                    send("host_saved", id=hid)
                    continue
                if op == "delete_host":
                    from leases import edit_host
                    hid = hosts_store.validate_host_id(str(data.get("id") or ""))
                    edit_host(hid, None, managers.get(hid))
                    if hid in managers:
                        m = managers.pop(hid)
                        m.shutdown()
                        lk = locks.pop(hid, None)
                        if lk:
                            lk.close()
                    refresh()
                    send("host_deleted", id=hid)
                    continue
                if op == "grant_direct":
                    from request_info import check_tailscale_peer, validate_lan_pair
                    target = data["target"]
                    if target not in managers:
                        raise ValueError("该主机当前不可用或正在由另一个管理器负责，请检查「主机管理」。")
                    manager = managers[target]
                    data = manager.restore_request(data)
                    net_mode = str(data.get("net_mode") or "tailscale").lower()
                    default_who = "EasyTier 借用人" if net_mode == "easytier" else ("局域网设备" if net_mode == "lan" else "")
                    who = str(data.get("who") or "").strip() or default_who
                    purpose = str(data.get("purpose") or "").strip() or ("自用" if data.get("role") == "自用" else "共享使用")
                    if len(who) > 32 or len(purpose) > 100 or data["role"] not in ("自用", "外借"):
                        raise ValueError("请检查使用人和用途。")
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
                            easytier_config.validate_relay_url(et_relay)
                    elif net_mode == "lan":
                        lan_bind, peer_ip = validate_lan_pair(lan_bind, peer_ip)
                    else:
                        peer_node, _, _, _ = check_tailscale_peer(peer_ip)
                        expected_peer_id = peer_node["ID"]
                    try:
                        minutes_v = 0 if bool(data.get("unlimited")) else int(data.get("minutes", 120))
                        memory_v = int(data.get("memory", 24))
                        cpu_v = int(data.get("cpu", 8))
                    except (TypeError, ValueError) as exc:
                        raise ValueError("请填写有效的时长（1-525600 分钟）与资源配额。") from exc
                    manager.run_task(
                        partial(
                            manager.grant,
                            unlimited=bool(data["unlimited"]),
                            expected_peer_id=expected_peer_id,
                            source=source,
                            replace_source=data.get("replace_source") or None,
                            retry_resume=data.get("retry_resume") is True,
                            workspace_unit=data.get("workspace_unit") or None,
                            reconfigure=data.get("reconfigure") is True,
                            expected_created=data.get("expected_created"),
                            expected_revision=data.get("expected_revision"),
                            extra_dir_ids=data.get("extra_dir_ids"),
                            net_mode=net_mode,
                            lan_bind=lan_bind,
                            et_lock_device=et_lock_device,
                            et_relay=et_relay,
                        ),
                        peer_ip, who, purpose, minutes_v, data["role"],
                        data["gpus"], memory_v, cpu_v,
                    )
                elif op == "get_code":
                    unit = data["unit"]
                    action = str(data.get("action") or "copy")
                    code_data = find(unit).get_connect_code(unit)
                    send("code_ready", unit=unit, action=action, **code_data)
                    continue
                elif op == "check_update":
                    manual = bool(data.get("manual", False))
                    def _check_upd(manual=manual):
                        try:
                            import updater
                            info = updater.check_for_update()
                            send("update_status", manual=manual, **info)
                        except Exception as exc:
                            send("update_status", manual=manual, current=APP_VERSION, has_update=False,
                                 force=False, error=describe(exc))
                    run_bg(_check_upd)
                    continue
                elif op == "download_update":
                    url = str(data.get("url") or "").strip()
                    filename = str(data.get("filename") or "").strip()
                    sha = str(data.get("sha256") or "").strip()
                    def _dl_upd(url=url, filename=filename, sha=sha):
                        try:
                            import updater
                            path = updater.download_installer(url, filename, sha)
                            send("update_downloaded", path=path)
                        except Exception as exc:
                            send("update_downloaded", error=describe(exc))
                    run_bg(_dl_upd)
                    continue
                elif op == "borrower_status":
                    seq = int(data.get("seq", 0))
                    def _b_stat(seq=seq):
                        try:
                            import borrower_tools
                            send("borrower_status", seq=seq, **borrower_tools.borrower_status())
                        except Exception as exc:
                            send("borrower_status", seq=seq, error=describe(exc))
                    run_bg(_b_stat)
                    continue
                elif op == "borrower_peek_code":
                    seq = int(data.get("seq", 0))
                    raw_code = str(data.get("code") or "")
                    def _b_peek(seq=seq, raw_code=raw_code):
                        try:
                            import borrower_tools
                            send("borrower_code_info", seq=seq, **borrower_tools.peek_connect_code(raw_code))
                        except Exception as exc:
                            send("borrower_code_info", seq=seq, error=describe(exc))
                    run_bg(_b_peek)
                    continue
                elif op == "borrower_import_code":
                    seq = int(data.get("seq", 0))
                    raw_code = str(data.get("code") or "")
                    alias = str(data.get("alias") or "").strip()
                    def _b_imp(seq=seq, raw_code=raw_code, alias=alias):
                        try:
                            import borrower_tools
                            send("borrower_imported", seq=seq, **borrower_tools.import_connect_code(raw_code, alias))
                        except Exception as exc:
                            send("borrower_imported", seq=seq, error=describe(exc))
                    run_bg(_b_imp)
                    continue
                elif op == "borrower_remove_link":
                    seq = int(data.get("seq", 0))
                    alias = str(data.get("alias") or "").strip()
                    def _b_rem(seq=seq, alias=alias):
                        try:
                            import borrower_tools
                            send("borrower_removed", seq=seq, **borrower_tools.remove_client_link(alias))
                        except Exception as exc:
                            send("borrower_removed", seq=seq, error=describe(exc))
                    run_bg(_b_rem)
                    continue
                elif op == "borrower_test_link":
                    seq = int(data.get("seq", 0))
                    alias = str(data.get("alias") or "").strip()
                    def _b_test(seq=seq, alias=alias):
                        try:
                            import borrower_tools
                            send("borrower_test", seq=seq, **borrower_tools.test_client_link(alias))
                        except Exception as exc:
                            send("borrower_test", seq=seq, alias=alias, error=describe(exc))
                    run_bg(_b_test)
                    continue
                elif op == "borrower_stop_tunnel":
                    seq = int(data.get("seq", 0))
                    alias = str(data.get("alias") or "").strip()
                    def _b_stop(seq=seq, alias=alias):
                        try:
                            import borrower_tools
                            send("borrower_tunnel_stopped", seq=seq, **borrower_tools.stop_client_tunnel(alias))
                        except Exception as exc:
                            send("borrower_tunnel_stopped", seq=seq, alias=alias, error=describe(exc))
                    run_bg(_b_stop)
                    continue
                elif op == "adjust":
                    find(data["unit"]).adjust(data["unit"], data["revision"], data["minutes"], data["unlimited"])
                elif op == "adjust_gpus":
                    find(data["unit"]).adjust_gpus(data["unit"], data["revision"], data["gpus"])
                elif op == "attach_backup":
                    find(data["unit"]).attach_backup(
                        data["unit"],
                        backup_kind=str(data.get("backup_kind") or ""),
                        peer_ip=str(data.get("peer_ip") or ""),
                        et_relay=str(data.get("et_relay") or ""),
                    )
                elif op == "cancel":
                    approval = None
                elif op == "revoke_all":
                    approval = None
                    for manager in managers.values():
                        for unit, row in manager.snapshot().items():
                            if row["state"] == "使用中":
                                manager.revoke(unit)
                elif op in ("revoke", "delete"):
                    unit = data["unit"]
                    manager = find(unit)
                    if op == "delete" and manager.snapshot_row(unit, required=True)["state"] in CLOSED:
                        manager.delete_record(unit)
                    else:
                        manager.revoke(unit, op == "delete")
                refresh()
            except Exception as e:
                send("error", text=describe(e))
                refresh()
    finally:
        if monitor is not None:
            monitor.stop()
        is_upgrade = (quit_reason == "upgrade")
        preserve = is_upgrade or (
            quit_reason in ("system_shutdown", "interrupted")
            and bool(hosts_store.load_settings().get("auto_resume", False))
        )
        for manager in managers.values():
            manager.prepare_shutdown(preserve, upgrade=is_upgrade)
        for manager in managers.values():
            manager.shutdown(preserve_for_resume=preserve, upgrade=is_upgrade)
        for lock in locks.values():
            lock.close()


if __name__ == "__main__":
    try:
        main()
    except (BrokenPipeError, EOFError):
        pass
    except Exception as exc:
        send("fatal", text="无法启动授权服务。请检查程序脚本与本地 data 目录。\n" + str(exc)[:240])
