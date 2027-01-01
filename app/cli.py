"""Cross-platform full-featured CLI (`gpu-share`) for Linux and Windows.

Works for both Providers (local Linux GPU hosts or remote SSH hosts) and Borrowers.
"""
import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import time

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import daemon_client as daemon_mod
import hosts_store
from lease_state import CLOSED, describe, public_row
from version import APP_NAME, APP_VERSION, DEFAULT_DOWNLOAD_THREADS, GITHUB_REPO


def _out(args, data, human_fn):
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        human_fn(data)


def _fmt_remaining(row: dict) -> str:
    if row.get("state") in CLOSED:
        return row.get("state", "")
    exp = row.get("expires")
    if exp is None:
        return "不过期"
    left = max(0, int(exp - time.time()))
    h, rem = divmod(left, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _parse_extra_dir_specs(specs: list) -> list:
    out = []
    for raw in specs or []:
        s = str(raw or "").strip()
        if not s:
            continue
        req_mount = False
        if s.endswith(":mount"):
            req_mount = True
            s = s[:-6]
        if "=" in s:
            name, path = s.split("=", 1)
        else:
            path = s
            name = Path(path.rstrip("/")).name or "extra"
        out.append({"name": name.strip(), "path": path.strip(), "require_mount": req_mount})
    return out


def _start_daemon_bg(port: int = daemon_mod.DEFAULT_PORT) -> dict:
    existing = daemon_mod.probe_daemon(timeout=2.0)
    if existing:
        return existing

    import subprocess as sp
    import platform_compat

    dd = hosts_store.data_dir()
    dd.mkdir(parents=True, exist_ok=True)
    log_path = dd / "daemon.log"
    py = sys.executable or platform_compat.local_python_exe()
    cmd = [py, "-IB", str(APP_DIR / "daemon.py"), "--port", str(int(port or daemon_mod.DEFAULT_PORT))]
    env = platform_compat.local_host_env()
    env["GPU_MANAGER_DATA_DIR"] = str(dd)
    env["PYTHONUTF8"] = "1"
    with log_path.open("ab") as logf:
        if platform_compat.IS_WINDOWS:
            flags = getattr(sp, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(sp, "DETACHED_PROCESS", 0) | platform_compat.HIDDEN
            sp.Popen(cmd, stdin=sp.DEVNULL, stdout=logf, stderr=logf, env=env, creationflags=flags, close_fds=True)
        else:
            sp.Popen(cmd, stdin=sp.DEVNULL, stdout=logf, stderr=logf, env=env, start_new_session=True, close_fds=True)
    # Load the HTTP client while the server starts, before its first health probe.
    import http.client
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        info = daemon_mod.probe_daemon(timeout=1.5)
        if info:
            return info
        time.sleep(0.05)
    tail = ""
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-300:]
    except Exception:
        pass
    raise RuntimeError("守护进程启动超时。" + (("\n" + tail) if tail else ""))


def _ensure_daemon(args) -> dict:
    info = daemon_mod.probe_daemon(timeout=2.0)
    if info:
        return info
    if getattr(args, "no_auto_start", False):
        raise RuntimeError("后台守护进程未运行，请先执行 `gpu-share daemon start`。")
    return _start_daemon_bg(getattr(args, "port", daemon_mod.DEFAULT_PORT))


# ---------------- Command Handlers ----------------

def cmd_version(args):
    data = {
        "name": APP_NAME,
        "version": APP_VERSION,
        "platform": "windows" if os.name == "nt" else "linux",
        "repo": GITHUB_REPO,
        "data_dir": str(hosts_store.data_dir()),
    }
    _out(args, data, lambda d: print(f"{d['name']} v{d['version']} ({d['platform']})  data={d['data_dir']}"))


def _lease_rows(state, hosts):
    # 守护进程只包含自己接管的主机。桌面端持锁时，补读这些主机的历史。
    rows = list((state or {}).get("rows", []))
    unavailable = hosts if state is None else [
        h["id"] for h in state.get("hosts", []) if not h["available"]
    ]
    for hid in unavailable:
        path = hosts_store.host_data_dir(hid) / "history.json"
        if path.is_file():
            for unit, row in json.loads(path.read_text(encoding="utf-8")).items():
                rows.append(dict(public_row(row), unit=unit, target=hid))
    return sorted(rows, key=lambda r: r.get("created", 0), reverse=True)


def cmd_status(args):
    import borrower_tools

    b_stat = borrower_tools.borrower_status(summary=True)
    hosts = hosts_store.load_hosts()
    d_info = daemon_mod.probe_daemon(timeout=1.5)
    state = daemon_mod.daemon_request("GET", "/api/state", info=d_info) if d_info else None
    active = [r for r in _lease_rows(state, hosts) if r.get("state") not in CLOSED]
    data = {
        "version": APP_VERSION,
        "platform": "windows" if os.name == "nt" else "linux",
        "data_dir": str(hosts_store.data_dir()),
        "daemon_running": bool(d_info),
        "daemon_port": d_info["port"] if d_info else None,
        "daemon_pid": d_info["pid"] if d_info else None,
        "hosts_count": len(hosts),
        "active_leases": len(active),
        "tailscale_ok": b_stat["tailscale_ok"],
        "tailscale_ip": b_stat["tailscale_ip"],
        "easytier": b_stat["easytier"],
        "imported_links": len(b_stat["links"]),
    }

    def show(d):
        print(f"{APP_NAME} v{d['version']} ({d['platform']})")
        print(f"数据目录:   {d['data_dir']}")
        if d["daemon_running"]:
            print(f"后台服务:   运行中 (PID {d['daemon_pid']}, http://127.0.0.1:{d['daemon_port']})")
        else:
            print("后台服务:   未启动（运行 `gpu-share daemon start` 或 `gpu-share web` 启动）")
        etd = d.get("easytier") or {}
        et_s = f"已就绪 ({etd.get('source') or 'ok'} v{etd.get('version')})" if etd.get("ready") else "未安装（首次使用时自动下载）"
        print(f"EasyTier:   {et_s}")
        ts = f"在线 ({d['tailscale_ip']})" if d["tailscale_ok"] else "未在线（EasyTier/局域网仍可用）"
        print(f"Tailscale:  {ts}")
        print(f"已配置主机: {d['hosts_count']} 台  ·  生效中授权: {d['active_leases']} 条  ·  已导入连接: {d['imported_links']} 条")

    _out(args, data, show)


def cmd_daemon(args):
    act = args.action
    if act == "run":
        from daemon import LocalDaemonServer
        srv = LocalDaemonServer(port=args.port)
        srv.serve_forever()
        return
    if act == "start":
        info = _start_daemon_bg(args.port)
        url = f"http://127.0.0.1:{info['port']}/?token={info['token']}"
        _out(args, {"running": True, "pid": info["pid"], "port": info["port"], "url": url}, lambda d: (
            print(f"后台服务已就绪 (PID {d['pid']}, 端口 {d['port']})"),
            print(f"本地管理页: {d['url']}"),
        ))
        return
    if act == "stop":
        info = daemon_mod.probe_daemon(timeout=2.0)
        if not info:
            _out(args, {"stopped": True, "was_running": False}, lambda _: print("后台服务当前未运行。"))
            return
        daemon_mod.daemon_request("POST", "/api/shutdown", {}, info=info)
        import platform_compat
        sf = daemon_mod.daemon_state_file()
        lk = daemon_mod.daemon_lock_file()
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if not sf.exists() and not daemon_mod.probe_daemon(timeout=0.5):
                try:
                    with lk.open("a+b") as fp:
                        platform_compat.lock_file_nonblocking(fp)
                    break
                except OSError:
                    pass
            time.sleep(0.05)
        else:
            raise TimeoutError("后台服务尚未确认退出，请稍后重新检查服务和授权状态。")
        _out(args, {"stopped": True, "was_running": True}, lambda _: print("后台服务已停止。"))
        return
    if act == "status":
        info = daemon_mod.probe_daemon(timeout=2.0)
        if not info:
            _out(args, {"running": False}, lambda _: print("后台服务未运行。"))
            return
        url = f"http://127.0.0.1:{info['port']}/?token={info['token']}"
        _out(args, {"running": True, "pid": info["pid"], "port": info["port"], "url": url}, lambda d: (
            print(f"后台服务运行中 (PID {d['pid']}, 端口 {d['port']})"),
            print(f"本地管理页: {d['url']}"),
        ))


def _open_web_app(url: str, app_mode: bool = False):
    import shutil
    import subprocess as sp
    import webbrowser

    if app_mode:
        for browser in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            b = shutil.which(browser)
            if b:
                sp.Popen([b, f"--app={url}"], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, start_new_session=True)
                return True
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def cmd_web(args):
    info = _start_daemon_bg(args.port)
    url = f"http://127.0.0.1:{info['port']}/?token={info['token']}"
    opened = False
    if not args.no_browser:
        has_display = os.name == "nt" or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        if has_display:
            opened = _open_web_app(url, app_mode=bool(args.app))
    data = {"url": url, "port": info["port"], "pid": info["pid"], "opened": opened}

    def show(d):
        print(f"本地管理页已就绪：{d['url']}")
        if not d["opened"]:
            print(f"提示（无桌面服务器）：在本机终端运行 `ssh -L {d['port']}:127.0.0.1:{d['port']} <服务器>` 后，用本机浏览器打开上方地址即可。")

    _out(args, data, show)


# ---------------- Borrower Commands ----------------

def cmd_import(args):
    import borrower_tools

    raw = ""
    if args.code:
        raw = args.code
    elif args.file:
        raw = Path(args.file).read_text(encoding="utf-8-sig")
    elif args.stdin or not sys.stdin.isatty():
        raw = sys.stdin.read()
    else:
        raw = input("请粘贴加密连接码 (GPU-KEY-V1:...): ").strip()
    res = borrower_tools.import_connect_code(raw, args.alias or "")
    test_res = None
    if args.test:
        test_res = borrower_tools.test_client_link(res["alias"])
        res["test"] = test_res

    def show(d):
        mode = "EasyTier 免装直通" if d["net_mode"] == "easytier" else ("局域网直连" if d["net_mode"] == "lan" else "Tailscale 跨网")
        print(f"已导入连接：{d['alias']}  （{d['tag']} · #{d['short4']} · {mode}）")
        print(f"配置文件：  {d['config_path']}")
        print(f"立即连接：  ssh {d['alias']}    （VS Code Remote-SSH 也直接选择 {d['alias']}）")
        if d["net_mode"] == "easytier":
            print("提示：首次连接将自动拉起内置 EasyTier 隧道（免 root / 免安装）。")
        if test_res:
            print("连通测试通过：")
            for g in test_res["gpus"]:
                print("  GPU: " + g)
            for s in test_res["spaces"]:
                print("  空间: " + s)

    _out(args, res, show)


def cmd_links(args):
    import borrower_tools

    st = borrower_tools.borrower_status()
    def show(d):
        links = d["links"]
        if not links:
            print("当前没有已导入的 GPU 连接。使用 `gpu-share import \"<连接码>\"` 导入。")
            return
        for lk in links:
            nm = lk["net_mode"]
            if nm == "easytier":
                ets = (lk.get("et_status") or {}).get("label") or "待连接"
                lck = "锁单机" if lk.get("et_lock", True) else "不限设备"
                mode = f"EasyTier·{lck}·{ets}"
            elif nm == "lan":
                mode = "局域网"
            else:
                mode = "Tailscale"
            print(f"  {lk['alias']:<22} {lk['user']}@{lk['hostname']}:{lk['port']}  [{mode}]  #{lk.get('code_short') or '----'}")
    _out(args, st, show)


def cmd_test(args):
    import borrower_tools

    res = borrower_tools.test_client_link(args.alias)
    def show(d):
        print(f"连接 {d['alias']} 测试通过：")
        for g in d["gpus"]:
            print("  GPU:  " + g)
        for s in d["spaces"]:
            print("  空间: " + s)
    _out(args, res, show)


def cmd_remove(args):
    import borrower_tools

    res = borrower_tools.remove_client_link(args.alias)
    _out(args, res, lambda d: print(f"已移除 GPU 连接：{d['alias']}"))


# ---------------- Host Commands ----------------

def _save_probed_host(probed):
    info = daemon_mod.probe_daemon(timeout=1.0)
    if info:
        return daemon_mod.daemon_request("POST", "/api/hosts/save", {"host": probed}, info=info)["host"]
    from leases import edit_host
    return edit_host(probed["id"], probed)


def cmd_host(args):
    sub = args.host_cmd
    if sub == "list":
        hosts = hosts_store.load_hosts()
        def show(d):
            if not d:
                print("尚未配置主机。Linux 本机可运行 `gpu-share host add-local`，远程主机运行 `gpu-share host scan`。")
                return
            for hid, h in d.items():
                mode = "本机直跑" if hosts_store.is_local_host(h) else f"SSH:{h['ssh_host']}"
                pool = ",".join(str(x) for x in h.get("enabled_gpus", []))
                print(f"  {hid:<18} {h['label']:<24} [{mode}]  TCP:{h['port']}  GPU:{pool} ({h.get('gpu_model') or 'GPU'})")
        _out(args, hosts, show)
        return

    if sub in ("scan", "add-local", "add"):
        import ssh_scanner
    if sub == "scan":
        res = ssh_scanner.scan_ssh_configs(extra_files=args.extra_file or [])
        def show(d):
            print(f"扫描到 {len(d['sources'])} 个配置来源，{len(d['entries'])} 条 SSH 记录：")
            for e in d["entries"]:
                tag = "[已添加]" if e.get("already_added") else "[可导入]"
                print(f"  {tag} {e['ssh_host']:<20} {e.get('user') or '?'}@{e.get('hostname') or '?'}  ({e.get('source', '')})")
        _out(args, res, show)
        return

    if sub == "add-local":
        probed = ssh_scanner.probe_local_host(args.id or "")
        if args.label:
            probed["label"] = args.label
        if args.workspace:
            probed["workspace_root"] = args.workspace
        if args.port:
            probed["port"] = int(args.port)
        if args.extra_dir:
            probed["extra_dirs"] = _parse_extra_dir_specs(args.extra_dir)
        saved = _save_probed_host(probed)
        res = {"host": saved, "warnings": probed.get("warnings") or []}
        def show(d):
            h = d["host"]
            print(f"已添加本机 Linux GPU 宿主：{h['id']}（{h['label']}，TCP {h['port']}，共 {h['gpu_count']} 张卡）")
            for w in d["warnings"]:
                print("  提醒: " + w)
        _out(args, res, show)
        return

    if sub == "add":
        probed = ssh_scanner.probe_ssh_host(args.ssh_host, args.ssh_config or "")
        if args.id:
            probed["id"] = args.id
            probed["default_ssh_alias"] = hosts_store.sanitize_alias(args.id)
            if not args.label:
                probed["label"] = f"{probed['gpu_model']} · {args.id}" if probed.get("gpu_model") else args.id
        if args.label:
            probed["label"] = args.label
        if args.workspace:
            probed["workspace_root"] = args.workspace
        if args.port:
            probed["port"] = int(args.port)
        if args.extra_dir:
            probed["extra_dirs"] = _parse_extra_dir_specs(args.extra_dir)
        saved = _save_probed_host(probed)
        res = {"host": saved, "warnings": probed.get("warnings") or []}
        def show(d):
            h = d["host"]
            print(f"已添加远程主机：{h['id']}（{h['label']}，SSH {h['ssh_host']}，TCP {h['port']}，共 {h['gpu_count']} 张卡）")
            for w in d["warnings"]:
                print("  提醒: " + w)
        _out(args, res, show)
        return

    if sub == "refresh":
        info = daemon_mod.probe_daemon(timeout=1.5)
        if info:
            res = daemon_mod.daemon_request("POST", "/api/hosts/refresh-gpus", {"id": args.id}, info=info)
        else:
            import ssh_scanner
            cfg = hosts_store.get_host(args.id)
            probed = ssh_scanner.probe_local_host(args.id) if hosts_store.is_local_host(cfg) else ssh_scanner.probe_ssh_host(cfg["ssh_host"], cfg.get("ssh_config", ""))
            from leases import refresh_inventory
            refresh_inventory(cfg, probed)
            res = {"id": args.id, "gpu_count": probed["gpu_count"], "gpu_model": probed["gpu_model"], "warnings": probed.get("warnings") or []}
        _out(args, res, lambda d: print(f"已刷新主机 {d['id']}：{d['gpu_count']} 张 {d.get('gpu_model') or 'GPU'}"))
        return

    if sub == "remove":
        info = daemon_mod.probe_daemon(timeout=1.5)
        if info:
            res = daemon_mod.daemon_request("POST", "/api/hosts/delete", {"id": args.id}, info=info)
        else:
            from leases import edit_host
            edit_host(args.id, None)
            res = {"id": args.id}
        _out(args, res, lambda d: print(f"已移除主机：{d['id']}"))


# ---------------- Peers & Leases ----------------

def cmd_peers(args):
    import request_info

    ts_devs, ts_err = [], ""
    try:
        ts_devs = request_info.tailscale_devices()
    except Exception as exc:
        ts_err = describe(exc)
    lans = request_info.lan_interfaces()
    data = {"devices": ts_devs, "ts_error": ts_err, "lans": lans}
    def show(d):
        if d["ts_error"]:
            print(f"Tailscale: {d['ts_error']}")
        else:
            print(f"Tailscale 设备 ({len(d['devices'])} 台)：")
            for p in d["devices"]:
                st = "在线" if p["online"] else (f"离线 {p['last_seen']}" if p["last_seen"] else "离线")
                tag = "本人" if p["is_self"] else "已共享"
                print(f"  [{tag}] {p['ip']:<16} {p['display_name']:<32} ({st})  id={p['id']}")
        print(f"本机局域网网卡 ({len(d['lans'])} 个)：")
        for l in d["lans"]:
            print(f"  {l['ip']:<16} {l['name']}")
    _out(args, data, show)


def cmd_peer_alias(args):
    import request_info

    target = args.peer.strip()
    peer_id = target
    try:
        devs = request_info.tailscale_devices()
        hit = next((d for d in devs if d["ip"] == target or d["id"] == target), None)
        if hit:
            peer_id = hit["id"]
    except Exception:
        pass
    val = "" if args.clear else (args.alias or "").strip()
    request_info.save_device_alias(peer_id, val)
    _out(args, {"peer_id": peer_id, "alias": val}, lambda d: print(
        f"已清除设备 {d['peer_id']} 的别名。" if not d["alias"] else f"已将设备 {d['peer_id']} 备注为：{d['alias']}"
    ))


def cmd_grant(args):
    _ensure_daemon(args)
    hosts = hosts_store.load_hosts()
    host_id = args.host or (next(iter(hosts)) if len(hosts) == 1 else "")
    if not host_id:
        raise ValueError("请通过 --host 指定目标主机（可用 `gpu-share host list` 查看）。")
    want_et = bool(args.easytier or args.relay or args.no_lock_device)
    if not args.reopen:
        chosen = sum(bool(x) for x in (want_et, bool(args.peer), bool(args.lan)))
        if chosen > 1:
            raise ValueError("请仅选择一种网络模式：--easytier、--peer（Tailscale）或 --lan（局域网直连）。")
    net_mode = "easytier" if want_et else ("lan" if args.lan else "tailscale")
    if not args.reopen:
        if net_mode == "tailscale" and not args.peer:
            raise ValueError("请指定 --easytier（免装跨网推荐）、--peer <Tailscale_IP>（Tailscale 跨网），或 --lan <本机局域网IP>（局域网直连）。")
    payload = {
        "target": host_id,
        "net_mode": net_mode,
        "peer_ip": (args.lan_peer or "") if net_mode == "lan" else (args.peer or ""),
        "lan_bind": args.lan or "",
        "et_lock_device": not bool(args.no_lock_device),
        "et_relay": args.relay or "",
        "who": args.who or "",
        "purpose": args.purpose or "",
        "role": args.role,
        "gpus": args.gpus,
        "minutes": 0 if args.unlimited else int(args.minutes),
        "unlimited": bool(args.unlimited),
        "memory": int(args.memory),
        "cpu": int(args.cpu),
        "extra_dir_ids": args.extra_dir if args.extra_dir else None,
        "source": args.reopen or None,
        "replace_source": args.replace or None,
        "wait_live": True,
    }
    res = daemon_mod.daemon_request("POST", "/api/leases/grant", payload, timeout=90.0)
    def show(d):
        row = d.get("row") or {}
        code = d.get("code") or {}
        print(f"授权已开通：{d['unit']}")
        print(f"  主机 / 显卡: {row.get('target')} · GPU {row.get('gpus')}")
        print(f"  使用人 / 时限: {row.get('who')} · {_fmt_remaining(row)}")
        if row.get("net_mode") == "easytier":
            lck = "开启（首次连上自动锁单机）" if row.get("et_lock_device", True) else "关闭（允许同码多机）"
            print(f"  EasyTier 通道: 单设备锁定={lck} · 中转={', '.join(row.get('et_relays') or [])}")
        print(f"\n防篡改加密连接码（发给对方执行 `gpu-share import` 或在界面一键导入）：")
        print(code.get("token", ""))
    _out(args, res, show)


def cmd_easytier(args):
    act = args.et_cmd
    if act == "status":
        from easytier_config import easytier_status
        st = easytier_status()
        def show(d):
            print(f"EasyTier 组件: {'已就绪 (' + d['source'] + ')' if d['ready'] else '未安装（首次使用时自动下载）'}  v{d['version']}")
            if d["core_path"]:
                print(f"  核心路径: {d['core_path']}")
            print(f"  自定义中转: {d['custom_relay'] or '未设置（默认自动测速选最快国内公益节点）'}")
            print(f"  默认锁单机: {'开启' if d['default_lock_device'] else '关闭'}")
        _out(args, st, show)
        return
    if act == "relays":
        import easytier_engine
        items = easytier_engine.probe_relays(refresh=bool(args.refresh))
        def show(d):
            print(f"EasyTier 公益 / 自定义中转节点（共 {len(d)} 个）：")
            for x in d:
                st = f"{x['latency_ms']} ms" if x.get("ok") and x.get("latency_ms") is not None else ("可用" if x.get("ok") else "不可达")
                print(f"  [{st:>7}]  {x['url']:<38}  {x.get('label', '')}")
        _out(args, items, show)
        return
    if act == "set-relay":
        from easytier_config import save_config
        url = "" if args.clear else args.url
        cfg = save_config(custom_relay=url, preferred_relay=(url or "auto"))
        _out(args, cfg, lambda d: print(
            "已清除自定义中转，恢复自动测速选国内公益节点。" if not d["custom_relay"] else f"已保存自定义 EasyTier 中转节点：{d['custom_relay']}"
        ))
        return
    if act == "unbind":
        info = _ensure_daemon(args)
        res = daemon_mod.daemon_request("POST", "/api/leases/et-unbind", {"unit": args.unit}, info=info)
        _out(args, res, lambda d: print(f"已重置授权 {d['unit']} 的单设备绑定，下台连入的电脑将重新锁定。"))
        return
    if act == "lock":
        info = _ensure_daemon(args)
        res = daemon_mod.daemon_request("POST", "/api/leases/et-lock", {"unit": args.unit, "lock_device": not args.unlock}, info=info)
        _out(args, res, lambda d: print(f"已将授权 {d['unit']} 的单设备锁定设为：{'开启' if d['lock_device'] else '关闭'}"))
        return
    if act == "stop-tunnel":
        import borrower_tools
        res = borrower_tools.stop_client_tunnel(args.alias)
        _out(args, res, lambda d: print(f"已停止 {d['alias']} 的 EasyTier 客户端隧道。" if d["stopped"] else f"{d['alias']} 当前无运行中的隧道。"))


def cmd_list(args):
    info = daemon_mod.probe_daemon(timeout=1.5)
    state = daemon_mod.daemon_request("GET", "/api/state", info=info) if info else None
    rows = _lease_rows(state, hosts_store.load_hosts() if state is None else ())
    if args.active:
        rows = [r for r in rows if r.get("state") not in CLOSED]
    def show(d):
        if not d:
            print("暂无授权记录。")
            return
        for r in d:
            bk = ""
            if r.get("backup_mode") == "tailscale":
                bk = "  [+TS备用" + ("✓同机" if r.get("ts_same_machine") is True else "") + "]"
            elif r.get("backup_mode") == "easytier":
                bk = "  [+ET加速" + ("✓同机" if r.get("ts_same_machine") is True else "") + "]"
            print(f"  {r['unit']}  [{r.get('state')}]  {r.get('target')} GPU:{r.get('gpus')}  "
                  f"{r.get('who')} ({r.get('role')})  剩余:{_fmt_remaining(r)}  设备:{r.get('device')}{bk}")
    _out(args, rows, show)


def cmd_code(args):
    info = _ensure_daemon(args)
    res = daemon_mod.daemon_request("POST", "/api/leases/code", {"unit": args.unit}, info=info)
    _out(args, res, lambda d: print(d.get("token", "")))


def cmd_extend(args):
    info = _ensure_daemon(args)
    st = daemon_mod.daemon_request("GET", "/api/state", info=info)
    row = next((r for r in st["rows"] if r["unit"] == args.unit), None)
    if not row:
        raise ValueError("找不到该授权记录：" + args.unit)
    res = daemon_mod.daemon_request("POST", "/api/leases/adjust", {
        "unit": args.unit,
        "revision": row.get("revision", 0),
        "minutes": 0 if args.unlimited else int(args.minutes),
        "unlimited": bool(args.unlimited),
    })
    _out(args, res, lambda d: print(f"已更新授权 {d['unit']} 有效期。"))


def cmd_gpus(args):
    info = _ensure_daemon(args)
    st = daemon_mod.daemon_request("GET", "/api/state", info=info)
    row = next((r for r in st["rows"] if r["unit"] == args.unit), None)
    if not row:
        raise ValueError("找不到该授权记录：" + args.unit)
    res = daemon_mod.daemon_request("POST", "/api/leases/adjust-gpus", {
        "unit": args.unit,
        "revision": row.get("revision", 0),
        "gpus": args.gpus,
    })
    _out(args, res, lambda d: print(f"已调整授权 {d['unit']} 显卡为：GPU {args.gpus}"))


def cmd_backup(args):
    _ensure_daemon(args)
    if args.peer and args.easytier:
        raise ValueError("请只指定一种备用通道：--peer <Tailscale_IP> 或 --easytier。")
    kind = "tailscale" if args.peer else ("easytier" if args.easytier else "")
    res = daemon_mod.daemon_request("POST", "/api/leases/attach-backup", {
        "unit": args.unit,
        "backup_kind": kind,
        "peer_ip": args.peer or "",
        "et_relay": args.relay or "",
    }, timeout=60.0)
    def show(d):
        bk = d.get("backup") or {}
        code = d.get("code") or {}
        mode_lbl = "Tailscale 自动备用" if bk.get("backup_mode") == "tailscale" else "EasyTier 高速主通道（保留 Tailscale 兜底）"
        same = bk.get("same_machine")
        same_lbl = " · ✓ 已核验同机" if same is True else (" · ⚠ Tailscale 设备与握手不符" if same is False else "")
        print(f"已动态加绑双通道（不中断当前任务）：{d['unit']}  ->  {mode_lbl}{same_lbl}")
        print("\n新版双通道加密连接码（对方一键导入可原地升级原 SSH 别名）：")
        print(code.get("token", ""))
    _out(args, res, show)


def cmd_revoke(args):
    info = _ensure_daemon(args)
    res = daemon_mod.daemon_request("POST", "/api/leases/revoke", {"unit": args.unit, "delete": bool(args.purge)}, timeout=90.0, info=info)
    _out(args, res, lambda d: print(f"已{'撤销并清理' if args.purge else '撤销'}授权：{d['unit']}"))


def cmd_purge(args):
    info = _ensure_daemon(args)
    res = daemon_mod.daemon_request("POST", "/api/leases/revoke", {"unit": args.unit, "delete": True}, timeout=120.0, info=info)
    _out(args, res, lambda d: print(f"已清理远端工作目录并删除记录：{d['unit']}"))


def cmd_revoke_all(args):
    info = _ensure_daemon(args)
    res = daemon_mod.daemon_request("POST", "/api/leases/revoke-all", {}, info=info)
    _out(args, res, lambda d: print(f"已撤销全部生效中授权（共 {len(d.get('revoked', []))} 条）。"))


# ---------------- Monitor, Files, Diagnostics, Update ----------------

def cmd_monitor(args):
    import monitor_console

    source_kind = "link" if args.link else "host"
    target = args.link or args.host
    if not target:
        hosts = hosts_store.load_hosts()
        if len(hosts) == 1:
            target = next(iter(hosts))
        else:
            import borrower_tools
            links = borrower_tools.list_imported_links()
            if len(links) == 1:
                source_kind, target = "link", links[0]["alias"]
            else:
                raise ValueError("请指定 --host <主机ID> 或 --link <SSH别名>。")

    def sample_once():
        if source_kind == "link":
            return monitor_console.sample_link_live(target)
        return monitor_console.sample_host_live(target)

    def show(d):
        print(f"=== 实时显卡监控 [{d['source_kind']}:{d['target']}] ===")
        for g in d["live"]:
            pct = int(round(100 * g["mem_used"] / g["mem_total"])) if g["mem_total"] else 0
            users = ", ".join(f"{u['user']}({u['mem']}M)" for u in g.get("users") or []) or "空闲"
            print(f"  GPU {g['index']} · {g['name']:<26}  算力 {g['util']:>3}%  显存 {g['mem_used']:>5}/{g['mem_total']:<5} MiB ({pct:>2}%)  {g['temp']}°C  {g['power']}W  [{users}]")
        if d.get("procs"):
            print("  计算进程：")
            for p in d["procs"]:
                print(f"    GPU {p['gpu']}  PID {p['pid']:<8}  {p['user']:<12}  {p['mem']:>5} MiB  {p['name']}")
        if d.get("spaces"):
            print("  目录空间：")
            for s in d["spaces"]:
                print(f"    {s['mount']:<24} 可用 {s['avail_gib']} / {s['total_gib']} GiB (已用 {s['used_pct']}%)")

    if args.watch and args.watch > 0:
        try:
            while True:
                data = sample_once()
                if not args.json:
                    print("\033[2J\033[H", end="")
                _out(args, data, show)
                time.sleep(max(1.0, float(args.watch)))
        except KeyboardInterrupt:
            return
    else:
        _out(args, sample_once(), show)


def cmd_files(args):
    info = _ensure_daemon(args)
    if args.files_cmd == "list":
        res = daemon_mod.daemon_request("GET", "/api/files/list", info=info)
        _out(args, res, lambda d: [
            print(f"  {r['unit']}  [{r['state']}]  {r['target']}  {r['who']}  {r['purpose']}")
            for r in d.get("rows", [])
        ] or print("暂无授权目录记录。"))
        return
    if args.files_cmd == "scan":
        res = daemon_mod.daemon_request("POST", "/api/files/scan", {"unit": args.unit}, timeout=120.0, info=info)
        def show(d):
            sm = d.get("summary") or {}
            print(f"授权 {sm.get('unit')} 目录统计（共 {sm.get('total', 0)} 项）：")
            for did in sm.get("disk_order") or []:
                info = (sm.get("disks") or {}).get(did, {})
                mb = round(info.get("bytes", 0) / (1024 * 1024), 2)
                print(f"  [{did}] {info.get('name')} ({info.get('path')})  状态:{info.get('status')}  文件:{info.get('files', 0)}  大小:{mb} MiB")
            if sm.get("reason"):
                print("  说明: " + sm["reason"])
        _out(args, res, show)
        return
    if args.files_cmd == "purge":
        scan_res = daemon_mod.daemon_request("POST", "/api/files/scan", {"unit": args.unit}, timeout=120.0, info=info)
        sm = scan_res.get("summary") or {}
        if args.disk:
            tok = ((sm.get("disks") or {}).get(args.disk) or {}).get("token", "")
            if not tok:
                raise ValueError(((sm.get("disks") or {}).get(args.disk) or {}).get("reason") or f"目录 {args.disk} 当前不可清理。")
        else:
            tok = sm.get("token", "")
            if not tok:
                raise ValueError(sm.get("reason") or "当前授权目录不可清理（请先结束授权）。")
        res = daemon_mod.daemon_request("POST", "/api/files/purge", {"unit": args.unit, "token": tok, "disk": args.disk or ""}, timeout=120.0)
        _out(args, res, lambda d: print(f"已清理 {d.get('unit')}（目标：{d.get('target_disk') or '全部目录'}）。"))


def cmd_check(args):
    import relay_check

    if not args.json:
        return relay_check.check(args.targets or None)
    # 检查过程会逐项打印。失败时也只让 main 输出一份 JSON 错误。
    with redirect_stdout(io.StringIO()) as output:
        relay_check.check(args.targets or None)
    print(json.dumps({"ok": True, "messages": output.getvalue().splitlines()}, ensure_ascii=False))


def _count_active_leases() -> int:
    try:
        st = daemon_mod.daemon_request("GET", "/api/state", timeout=3.0)
    except Exception:
        st = None
    if st is None:
        count = 0
        histories = (hosts_store.data_dir() / "hosts").glob("*/history.json")
    else:
        # 后台只报告自己接管的授权，仅补读其余主机的历史，避免重复计数。
        count = sum(1 for r in st.get("rows") or [] if r.get("state") not in CLOSED)
        histories = (hosts_store.host_data_dir(h["id"]) / "history.json"
                     for h in st.get("hosts", []) if not h["available"])
    for hist in histories:
        try:
            raw = json.loads(hist.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        items = raw.values() if isinstance(raw, dict) else (raw if isinstance(raw, list) else ())
        count += sum(1 for r in items if isinstance(r, dict) and r.get("state") not in CLOSED)
    return count


def cmd_update(args):
    import updater

    mirror = getattr(args, "mirror", None)
    if not getattr(args, "apply", False):
        info = updater.check_for_update(mirror=mirror)
        def show(d):
            if d["has_update"]:
                print(f"发现新版本 v{d['latest']}（当前 v{d['current']}）{' [必须升级]' if d['force'] else ''}")
                if d.get("message"):
                    print("  " + d["message"])
                print("  一键更新: gpu-share update --apply")
                if d.get("installer_url"):
                    print("  下载地址: " + d["installer_url"])
                print("  发布页面: " + d["release_url"])
            else:
                print(f"当前已是最新版本 v{d['current']}（平台：{d.get('platform')}）。")
        _out(args, info, show)
        return

    is_tty = not getattr(args, "json", False) and hasattr(sys.stderr, "isatty") and sys.stderr.isatty()
    last_draw = [0.0]
    drew_bar = [False]

    def on_progress(done_bytes: int, total_bytes: int):
        if not is_tty:
            return
        now = time.monotonic()
        if done_bytes < total_bytes and now - last_draw[0] < 0.15:
            return
        last_draw[0] = now
        drew_bar[0] = True
        done_mb = done_bytes / (1024 * 1024)
        if total_bytes > 0:
            tot_mb = total_bytes / (1024 * 1024)
            pct = min(100, int(done_bytes * 100 / total_bytes))
            sys.stderr.write(f"\r  正在下载更新：{done_mb:.1f} / {tot_mb:.1f} MB ({pct}%)")
        else:
            sys.stderr.write(f"\r  正在下载更新：{done_mb:.1f} MB")
        sys.stderr.flush()

    try:
        res = updater.apply_update(
            install_dir=(args.dir or None),
            force=bool(args.force),
            mirror=mirror,
            threads=args.threads,
            no_gui=bool(args.no_gui or args.json),
            active_leases_count=_count_active_leases(),
            progress_cb=on_progress if is_tty else None,
        )
    finally:
        if drew_bar[0]:
            sys.stderr.write("\n")
            sys.stderr.flush()

    def show_applied(d):
        if d.get("up_to_date"):
            print(f"当前已是最新版本 v{d['current']}，无需升级（如需强制覆盖重装请加 --force）。")
            return
        dl = d.get("download") or {}
        src_desc = f"镜像 {dl['used_mirror']}" if dl.get("used_mirror") else "GitHub 直连"
        th_desc = f"{dl.get('threads', 1)} 线程"
        if d.get("detached"):
            print(
                f"已校验 v{d['latest']}（{src_desc} · {th_desc} · {dl.get('elapsed', 0)}s），"
                f"正在原地替换 {d['install_dir']}（自动保留 data\\）..."
            )
        else:
            print(
                f"已原地升级至 v{d['latest']}（目录：{d['install_dir']}，已完整保留 data/；"
                f"{src_desc} · {th_desc} · {dl.get('elapsed', 0)}s）。"
            )
    _out(args, res, show_applied)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=argparse.SUPPRESS, help="指定数据目录（默认 <安装目录>/data）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出结构化 JSON（便于脚本调用）")

    p = argparse.ArgumentParser(prog="gpu-share", description=f"{APP_NAME} v{APP_VERSION} 跨平台命令行工具")
    p.add_argument("--data-dir", default="", help="指定数据目录（默认 <安装目录>/data）")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON（便于脚本调用）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("version", parents=[common], help="查看版本与数据目录").set_defaults(fn=cmd_version)
    sub.add_parser("status", parents=[common], help="查看服务、主机、授权与连接总览").set_defaults(fn=cmd_status)

    pd = sub.add_parser("daemon", parents=[common], help="管理本机后台守护服务")
    pd.add_argument("action", choices=("start", "stop", "status", "run"))
    pd.add_argument("--port", type=int, default=daemon_mod.DEFAULT_PORT)
    pd.set_defaults(fn=cmd_daemon)

    pw = sub.add_parser("web", parents=[common], help="启动服务并打开本地安全 Web 管理页")
    pw.add_argument("--port", type=int, default=daemon_mod.DEFAULT_PORT)
    pw.add_argument("--no-browser", action="store_true", help="仅打印带令牌 URL，不拉起浏览器")
    pw.add_argument("--app", action="store_true", help="以独立应用窗口模式打开（桌面环境）")
    pw.set_defaults(fn=cmd_web)

    # Borrower
    pi = sub.add_parser("import", parents=[common], help="[借用人] 导入加密连接码 (GPU-KEY-V1:...)")
    pi.add_argument("code", nargs="?", default="", help="连接码文本（省略可从 stdin 读取）")
    pi.add_argument("--alias", default="", help="自定义 SSH 别名")
    pi.add_argument("--file", default="", help="从文本文件读取连接码")
    pi.add_argument("--stdin", action="store_true", help="从标准输入读取连接码")
    pi.add_argument("--test", action="store_true", help="导入后立即测试 GPU 连通性")
    pi.set_defaults(fn=cmd_import)

    sub.add_parser("links", parents=[common], help="[借用人] 列出已导入的 GPU SSH 连接").set_defaults(fn=cmd_links)
    pt = sub.add_parser("test", parents=[common], help="[借用人] 测试已导入连接的显卡与磁盘空间")
    pt.add_argument("alias")
    pt.set_defaults(fn=cmd_test)
    pr = sub.add_parser("remove", parents=[common], help="[借用人] 删除已导入的 GPU 连接与密钥")
    pr.add_argument("alias")
    pr.set_defaults(fn=cmd_remove)

    # Host management
    ph = sub.add_parser("host", parents=[common], help="[机主] 主机管理（本机 Linux 宿主 / 远程 SSH）")
    hsub = ph.add_subparsers(dest="host_cmd", required=True)
    hsub.add_parser("list", parents=[common], help="列出已配置主机")
    hs = hsub.add_parser("scan", parents=[common], help="一键扫描本机 SSH 配置与编辑器配置")
    hs.add_argument("--extra-file", action="append", default=[])
    hl = hsub.add_parser("add-local", parents=[common], help="[Linux] 一键将当前 Linux 机添加为本机 GPU 宿主（免 SSH 中转）")
    hl.add_argument("--id", default="")
    hl.add_argument("--label", default="")
    hl.add_argument("--workspace", default="", help="授权工作根目录（默认 $HOME）")
    hl.add_argument("--port", type=int, default=0)
    hl.add_argument("--extra-dir", action="append", default=[], help="附加目录，格式 名称=/路径 或 名称=/路径:mount")
    ha = hsub.add_parser("add", parents=[common], help="探测并添加一台远程 SSH GPU 主机")
    ha.add_argument("ssh_host", help="~/.ssh/config 中的主机别名")
    ha.add_argument("--ssh-config", default="")
    ha.add_argument("--id", default="")
    ha.add_argument("--label", default="")
    ha.add_argument("--workspace", default="")
    ha.add_argument("--port", type=int, default=0)
    ha.add_argument("--extra-dir", action="append", default=[])
    hrf = hsub.add_parser("refresh", parents=[common], help="重新探测主机显卡列表")
    hrf.add_argument("id")
    hrm = hsub.add_parser("remove", parents=[common], help="移除主机配置")
    hrm.add_argument("id")
    ph.set_defaults(fn=cmd_host)

    # Peers & Leases
    sub.add_parser("peers", parents=[common], help="[机主] 列出 Tailscale 设备与本机局域网网卡").set_defaults(fn=cmd_peers)
    ppa = sub.add_parser("peer-alias", parents=[common], help="[机主] 为 Tailscale 共享设备设置永久备注别名")
    ppa.add_argument("peer", help="设备 Tailscale IP 或 Peer ID")
    ppa.add_argument("alias", nargs="?", default="")
    ppa.add_argument("--clear", action="store_true")
    ppa.set_defaults(fn=cmd_peer_alias)

    pg = sub.add_parser("grant", parents=[common], help="[机主] 开通 GPU 授权并生成加密连接码")
    pg.add_argument("--host", default="", help="目标主机 ID（仅 1 台主机时可省略）")
    pg.add_argument("--gpus", default="0", help="分配的显卡编号，如 0 或 0,1")
    pg.add_argument("--easytier", action="store_true", help="使用内置 EasyTier 跨网通道（免注册/借用人免装组网软件/国内快）")
    pg.add_argument("--relay", default="", help="EasyTier 指定中转节点地址（留空自动测速选最快国内公益节点）")
    pg.add_argument("--no-lock-device", action="store_true", help="EasyTier 模式不锁定单台设备（默认开启首次连上自动锁单机）")
    pg.add_argument("--peer", default="", help="Tailscale 模式的对方 IP (100.x.x.x)")
    pg.add_argument("--lan", default="", help="局域网直连模式的本机监听 IP (如 192.168.x.x)")
    pg.add_argument("--lan-peer", default="", help="局域网模式可选限定对方 IP（留空允许同内网凭码连入）")
    pg.add_argument("--who", default="", help="使用人备注")
    pg.add_argument("--purpose", default="", help="用途说明")
    pg.add_argument("--role", choices=("外借", "自用"), default="外借")
    pg.add_argument("--minutes", type=int, default=120, help="有效分钟数（1-525600）")
    pg.add_argument("--unlimited", action="store_true", help="不过期（需守护进程保持运行）")
    pg.add_argument("--memory", type=int, choices=(0, 8, 16, 24, 32, 64, 128), default=24)
    pg.add_argument("--cpu", type=int, choices=(0, 2, 4, 8, 12, 16, 24, 32), default=8)
    pg.add_argument("--extra-dir", action="append", default=[], help="勾选的附加目录 ID（可重复）")
    reopen_group = pg.add_mutually_exclusive_group()
    reopen_group.add_argument("--replace", default="", help="换码开通（传入已结束的授权编号，成功后旧码永久失效）")
    reopen_group.add_argument("--reopen", default="", help="从已结束记录重新开通（传入原 gpu-lease-...）")
    pg.set_defaults(fn=cmd_grant)

    pet = sub.add_parser("easytier", parents=[common], help="内置 EasyTier 跨网通道与中转节点管理")
    esub = pet.add_subparsers(dest="et_cmd", required=True)
    esub.add_parser("status", parents=[common], help="查看 EasyTier 组件与配置状态")
    er = esub.add_parser("relays", parents=[common], help="拉取并测速国内公益 / 自定义中转节点")
    er.add_argument("--refresh", action="store_true", help="忽略缓存强制重新测速")
    esr = esub.add_parser("set-relay", parents=[common], help="设置或清除自定义私有中转节点")
    esr.add_argument("url", nargs="?", default="", help="中转地址，如 tcp://你的IP:11010")
    esr.add_argument("--clear", action="store_true", help="清除自定义中转，恢复自动测速公益节点")
    eub = esub.add_parser("unbind", parents=[common], help="重置某条 EasyTier 授权的单设备绑定")
    eub.add_argument("unit", help="授权编号 (gpu-lease-...)")
    elck = esub.add_parser("lock", parents=[common], help="切换某条 EasyTier 授权的单设备锁定开关")
    elck.add_argument("unit", help="授权编号 (gpu-lease-...)")
    elck.add_argument("--unlock", action="store_true", help="关闭单设备锁定（允许同码多机）")
    est = esub.add_parser("stop-tunnel", parents=[common], help="[借用人] 停止指定 SSH 别名的 EasyTier 后台隧道")
    est.add_argument("alias")
    pet.set_defaults(fn=cmd_easytier)

    pl = sub.add_parser("list", parents=[common], help="[机主] 查看授权列表")
    pl.add_argument("--active", action="store_true", help="仅显示生效中授权")
    pl.set_defaults(fn=cmd_list)

    pc = sub.add_parser("code", parents=[common], help="[机主] 重新获取某条授权的加密连接码")
    pc.add_argument("unit")
    pc.set_defaults(fn=cmd_code)

    pe = sub.add_parser("extend", parents=[common], help="[机主] 调整生效中授权的有效期")
    pe.add_argument("unit")
    pe.add_argument("--minutes", type=int, default=60)
    pe.add_argument("--unlimited", action="store_true")
    pe.set_defaults(fn=cmd_extend)

    pgu = sub.add_parser("gpus", parents=[common], help="[机主] 动态增减生效中授权的显卡")
    pgu.add_argument("unit")
    pgu.add_argument("gpus", help="新的显卡列表，如 0,1")
    pgu.set_defaults(fn=cmd_gpus)

    pbk = sub.add_parser("backup", parents=[common], help="[机主] 不中断任务为生效中授权动态加绑备用通道（EasyTier 与 Tailscale 互备）")
    pbk.add_argument("unit", help="授权编号 (gpu-lease-...)")
    pbk.add_argument("--peer", default="", help="给 EasyTier 授权加绑 Tailscale 备用通道时的对方 IP (100.x.x.x)")
    pbk.add_argument("--easytier", action="store_true", help="给 Tailscale 授权加绑 EasyTier 高速主通道（保留 Tailscale 兜底）")
    pbk.add_argument("--relay", default="", help="可选指定 EasyTier 中转地址")
    pbk.set_defaults(fn=cmd_backup)

    prv = sub.add_parser("revoke", parents=[common], help="[机主] 提前撤销授权（默认保留工作目录）")
    prv.add_argument("unit")
    prv.add_argument("--purge", action="store_true", help="同时彻底删除工作目录与记录")
    prv.set_defaults(fn=cmd_revoke)

    ppg = sub.add_parser("purge", parents=[common], help="[机主] 删除已结束授权并彻底清理目录")
    ppg.add_argument("unit")
    ppg.set_defaults(fn=cmd_purge)

    sub.add_parser("revoke-all", parents=[common], help="[机主] 一键撤销所有生效中授权").set_defaults(fn=cmd_revoke_all)

    # Monitor / Files / Check / Update
    pm = sub.add_parser("monitor", parents=[common], help="实时显卡监控（机主主机 / 借用连接双支持）")
    pm.add_argument("--host", default="")
    pm.add_argument("--link", default="")
    pm.add_argument("--watch", type=float, default=0, help="按秒持续刷新（如 --watch 3）")
    pm.set_defaults(fn=cmd_monitor)

    pf = sub.add_parser("files", parents=[common], help="[机主] 查看或清理授权工作目录")
    fsub = pf.add_subparsers(dest="files_cmd", required=True)
    fsub.add_parser("list", parents=[common], help="列出可检查的授权目录")
    fsc = fsub.add_parser("scan", parents=[common], help="扫描指定授权目录与文件统计")
    fsc.add_argument("unit")
    fpg = fsub.add_parser("purge", parents=[common], help="安全清理指定授权目录（支持按盘清理）")
    fpg.add_argument("unit")
    fpg.add_argument("--disk", default="", help="仅清理单个目录 ID（如 Home / Share），留空全清")
    pf.set_defaults(fn=cmd_files)

    pchk = sub.add_parser("check", parents=[common], help="运行只读环境与主机健康检查")
    pchk.add_argument("targets", nargs="*")
    pchk.set_defaults(fn=cmd_check)

    pupd = sub.add_parser("update", parents=[common], help="检查 GitHub 最新版本，支持 --apply 一键原地升级")
    pupd.add_argument("--apply", action="store_true", help="自动下载、校验 SHA256 并原地替换升级（完整保留 data/）")
    pupd.add_argument("--force", action="store_true", help="强制覆盖重装当前版本，或在存在活跃授权时强制重启升级")
    pupd.add_argument("--mirror", default=None, help="自定义 HTTPS GitHub 镜像前缀（传 direct 禁用保底镜像）")
    pupd.add_argument("--threads", type=int, default=DEFAULT_DOWNLOAD_THREADS, help="下载并发线程数（1-8，默认 4）")
    pupd.add_argument("--dir", default="", help="可选：指定要原地升级的安装目录")
    pupd.add_argument("--no-gui", action="store_true", help="[Windows] 静默原地升级，不弹出更新进度窗")
    pupd.set_defaults(fn=cmd_update)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.data_dir:
        os.environ["GPU_MANAGER_DATA_DIR"] = str(Path(args.data_dir).resolve())
    try:
        args.fn(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        msg = describe(exc)
        if getattr(args, "json", False):
            print(json.dumps({"error": msg}, ensure_ascii=False))
        else:
            print("错误：" + msg, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
