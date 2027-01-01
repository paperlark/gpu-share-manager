"""Borrower-side one-click encrypted connection code importer & native SSH launcher."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import threading

from easytier_config import easytier_status
import hosts_store

ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
BLOCK_RE = re.compile(r"(?ms)^# >>> GPU-LINK ([A-Za-z0-9][A-Za-z0-9._-]{0,31}) >>>\r?\n(.*?)^# <<< GPU-LINK \1 <<<\r?\n?")


def _ssh_dir() -> Path:
    return Path.home() / ".ssh"


def _tailscale_self():
    exe = shutil.which("tailscale.exe") or shutil.which("tailscale")
    if not exe:
        return False, "", "", "未检测到 Tailscale（跨网连接需要；同局域网直连无需安装）"
    try:
        import platform_compat
        out = sp.check_output([exe, "status", "--json"], stdin=sp.DEVNULL, stderr=sp.PIPE, timeout=8, **platform_compat.sp_kwargs())
        st = json.loads(out.decode("utf-8-sig"))
    except Exception as exc:
        return False, "", "", f"无法读取 Tailscale 状态：{str(exc)[:120]}"
    if st.get("BackendState") != "Running" or not (st.get("Self") or {}).get("Online"):
        return False, "", "", "Tailscale 未在线（跨网连接需登录；局域网直连可忽略）"
    ips = st.get("TailscaleIPs") or (st.get("Self") or {}).get("TailscaleIPs") or []
    ipv4 = next((ip for ip in ips if ":" not in ip), "")
    if not ipv4:
        return False, "", "", "Tailscale 尚未分配 IPv4"
    host = str((st.get("Self") or {}).get("HostName") or "")
    return True, ipv4, host, ""


def list_imported_links(include_et_status: bool = False) -> list:
    cfg = _ssh_dir() / "config"
    if not cfg.is_file():
        return []
    try:
        text = cfg.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    out = []
    for m in BLOCK_RE.finditer(text):
        alias = m.group(1)
        body = m.group(2)
        info = {
            "alias": alias,
            "hostname": "",
            "port": "22",
            "user": "",
            "host_key_alias": "",
            "net_mode": "tailscale",
            "code_short": "",
            "has_cert": False,
            "et_lock": True,
            "ts_fallback": "",
            "has_ts_fallback": False,
        }
        for line in body.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("# net:"):
                info["net_mode"] = s.split(":", 1)[1].strip().lower() or "tailscale"
                continue
            if s.startswith("# code:"):
                info["code_short"] = s.split(":", 1)[1].strip()
                continue
            if s.startswith("# et_lock:"):
                info["et_lock"] = s.split(":", 1)[1].strip() != "0"
                continue
            if s.startswith("# ts_fallback:"):
                fb_s = s.split(":", 1)[1].strip()
                info["ts_fallback"] = fb_s
                info["has_ts_fallback"] = bool(fb_s)
                continue
            if s.startswith("#"):
                continue
            parts = s.split(None, 1)
            if len(parts) < 2:
                continue
            k, v = parts[0].lower(), parts[1].strip().strip('"')
            if k == "hostname":
                info["hostname"] = v
            elif k == "port":
                info["port"] = v
            elif k == "user":
                info["user"] = v
            elif k == "hostkeyalias":
                info["host_key_alias"] = v
            elif k == "certificatefile":
                info["has_cert"] = True
        out.append(info)
    if include_et_status:
        et_items = [x for x in out if x["net_mode"] == "easytier"]
        if et_items:
            import easytier_engine
        if len(et_items) == 1:
            et_items[0]["et_status"] = easytier_engine.client_tunnel_status(et_items[0]["alias"])
        elif len(et_items) > 1:
            from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
            pool = ThreadPoolExecutor(max_workers=min(6, len(et_items)))
            try:
                fmap = {pool.submit(easytier_engine.client_tunnel_status, it["alias"]): it for it in et_items}
                done_f, _ = cf_wait(fmap.keys(), timeout=4.0)
                for f, it in fmap.items():
                    if f in done_f:
                        try:
                            it["et_status"] = f.result()
                            continue
                        except Exception:
                            pass
                    it["et_status"] = {"running": False, "label": "待连接（SSH 自动拉起）", "mode": "idle", "relays_up": 0}
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
    return out


def _unmanaged_ssh_hosts() -> set:
    """Return Host aliases defined outside managed GPU-LINK blocks so imports never get shadowed."""
    cfg = _ssh_dir() / "config"
    if not cfg.is_file():
        return set()
    try:
        text = cfg.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return set()
    outside = BLOCK_RE.sub("", text)
    found = set()
    for line in outside.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) >= 2 and parts[0].lower() == "host":
            for pat in parts[1:]:
                if "*" not in pat and "?" not in pat and not pat.startswith("!"):
                    found.add(pat.lower())
    return found


def _upgrade_managed_forwarding() -> None:
    """Replace legacy ClearAllForwardings yes inside managed GPU-LINK blocks so VS Code Remote-SSH can tunnel."""
    cfg = _ssh_dir() / "config"
    if not cfg.is_file():
        return
    try:
        text = cfg.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return
    changed = False

    def _fix_block(m):
        nonlocal changed
        full = m.group(0)
        fixed = re.sub(r"(?im)^([ \t]*)ClearAllForwardings[ \t]+yes[ \t]*$", r"\1ForwardX11 no", full)
        if fixed != full:
            changed = True
        return fixed

    nxt = BLOCK_RE.sub(_fix_block, text)
    if not changed:
        return
    try:
        import platform_compat
        platform_compat.write_private_file(cfg, nxt.encode("utf-8"))
    except OSError:
        pass


def borrower_status(*, summary=False) -> dict:
    _upgrade_managed_forwarding()
    ts_ok, ts_ip, ts_host, ts_err = _tailscale_self()
    status = {
        "tailscale_ok": ts_ok,
        "tailscale_ip": ts_ip,
        "tailscale_host": ts_host,
        "tailscale_error": ts_err,
        "easytier": easytier_status(),
        "links": list_imported_links(include_et_status=not summary),
    }
    # CLI status only reports the link count. Avoid probing each tunnel and editor.
    if not summary:
        status.update(
            has_vscode=bool(shutil.which("code.cmd") or shutil.which("code")),
            has_cursor=bool(shutil.which("cursor.cmd") or shutil.which("cursor")),
            has_wt=bool(shutil.which("wt.exe")),
        )
    return status


def _choose_alias(suggested: str, hostname: str, port: int, user: str, host_key_alias: str = "") -> str:
    """Pick existing alias matching same HostKeyAlias or target (enabling in-place dual-channel upgrade), never shadowing unmanaged SSH hosts."""
    links = list_imported_links(include_et_status=False)
    existing = {x["alias"]: x for x in links}
    unmanaged = _unmanaged_ssh_hosts()
    if host_key_alias:
        for item in links:
            if item.get("host_key_alias") == host_key_alias and item["alias"].lower() not in unmanaged:
                return item["alias"]
    base = suggested if ALIAS_RE.fullmatch(suggested) else f"gpu-{port}"
    cur = existing.get(base)
    if base.lower() not in unmanaged and (cur is None or (cur.get("hostname") == hostname and str(cur.get("port")) == str(port) and cur.get("user") == user)):
        return base
    for n in range(2, 100):
        cand = f"{base[:28]}-{n}"
        c = existing.get(cand)
        if cand.lower() not in unmanaged and (c is None or (c.get("hostname") == hostname and str(c.get("port")) == str(port) and c.get("user") == user)):
            return cand
    return f"gpu-{port}"


def peek_connect_code(raw_text: str) -> dict:
    import link_codec

    info = link_codec.decode_link(raw_text)
    sug = _choose_alias(info["suggested_alias"], info["hostname"], info["port"], info["user"], info.get("host_key_alias", ""))
    et = info.get("et") or {}
    fb = info.get("ts_fallback")
    return {
        "tag": info["tag"],
        "short4": info["short4"],
        "token": info["token"],
        "suggested_alias": sug,
        "hostname": info["hostname"],
        "user": info["user"],
        "port": info["port"],
        "host_key_alias": info["host_key_alias"],
        "net_mode": info["net_mode"],
        "has_cert": info["has_cert"],
        "et_lock": bool(et.get("lock", True)) if info["net_mode"] == "easytier" else False,
        "et_relays": list(et.get("peers") or []) if info["net_mode"] == "easytier" else [],
        "has_ts_fallback": bool(fb),
        "ts_fallback": fb,
    }


def _proxy_command_line(alias: str) -> str:
    py_exe = str(Path(sys.executable).resolve()).replace("\\", "/")
    proxy_py = str((Path(__file__).resolve().parent / "easytier_proxy.py").resolve()).replace("\\", "/")
    return f'"{py_exe}" "{proxy_py}" "{alias}"'


def import_connect_code(raw_text: str, alias: str = "") -> dict:
    import easytier_engine
    import link_codec
    import platform_compat

    info = link_codec.decode_link(raw_text)
    alias = str(alias or "").strip()
    if not alias:
        alias = _choose_alias(info["suggested_alias"], info["hostname"], info["port"], info["user"], info.get("host_key_alias", ""))
    if not ALIAS_RE.fullmatch(alias):
        raise ValueError("SSH 别名只能包含字母、数字、点、下划线和连字符（1-32 位）。")
    if alias.lower() in _unmanaged_ssh_hosts():
        raise ValueError(f"~/.ssh/config 中已存在同名自定义主机「{alias}」，为避免冲突请换一个 SSH 别名。")

    ssh_dir = _ssh_dir()
    platform_compat.ensure_private_dir(ssh_dir)
    platform_compat.ensure_private_dir(ssh_dir / "gpu-links")
    link_dir = ssh_dir / "gpu-links" / alias
    platform_compat.ensure_private_dir(link_dir)

    # Stop any previous EasyTier tunnel for this alias before overwriting credentials
    easytier_engine.stop_client_tunnel(alias)

    proxy_line = ""
    et_lock_comment = ""
    ts_fb_comment = ""
    if info["net_mode"] == "easytier":
        et = info.get("et") or {}
        fb = info.get("ts_fallback")
        core_bin, cli_bin = easytier_engine.ensure_easytier_installed(allow_download=True)
        et_local_port = easytier_engine.free_local_port()
        et_meta = {
            "room_name": et["n"],
            "room_secret": et["s"],
            "host_vip": et["hip"],
            "host_port": int(et["hp"]),
            "peers": list(et["peers"]),
            "lock": bool(et.get("lock", True)),
            "local_port": et_local_port,
            "core_bin": core_bin,
            "cli_bin": cli_bin,
            "data_dir": str(hosts_store.data_dir()),
        }
        if isinstance(fb, dict) and fb.get("h") and fb.get("p"):
            et_meta["ts_fallback"] = {"host": str(fb["h"]), "port": int(fb["p"])}
            ts_fb_comment = f"# ts_fallback: {fb['h']}:{int(fb['p'])}"
        platform_compat.write_private_file(
            link_dir / "easytier.json",
            (json.dumps(et_meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        proxy_line = f"    ProxyCommand {_proxy_command_line(alias)}"
        et_lock_comment = f"# et_lock: {'1' if et_meta['lock'] else '0'}"
    else:
        (link_dir / "easytier.json").unlink(missing_ok=True)

    kh_path = link_dir / "known_hosts"
    platform_compat.write_private_file(kh_path, info["known_hosts"].encode("ascii"))

    cert_line = ""
    if info["cert_text"]:
        cp = link_dir / "client-cert.pub"
        platform_compat.write_private_file(cp, info["cert_text"].encode("ascii"))
        cert_line = f'    CertificateFile "{str(cp).replace(chr(92), "/")}"'

    kp = link_dir / "id_ed25519"
    if kp.exists():
        platform_compat.unrestrict_private_key_file(kp)
        kp.unlink(missing_ok=True)
    platform_compat.write_private_file(kp, info["private_key"].encode("ascii"))
    platform_compat.restrict_private_key_file(kp)

    id_posix = str(kp).replace("\\", "/")
    kh_posix = str(kh_path).replace("\\", "/")
    start = f"# >>> GPU-LINK {alias} >>>"
    end = f"# <<< GPU-LINK {alias} <<<"
    lines = [
        start,
        f"# net: {info['net_mode']}",
        f"# code: {info['short4']}",
    ]
    if et_lock_comment:
        lines.append(et_lock_comment)
    if ts_fb_comment:
        lines.append(ts_fb_comment)
    lines.extend([
        f"Host {alias}",
        f"    HostName {info['hostname']}",
        f"    User {info['user']}",
        f"    Port {info['port']}",
    ])
    if proxy_line:
        lines.append(proxy_line)
    lines.extend([
        f"    HostKeyAlias {info['host_key_alias']}",
        f'    IdentityFile "{id_posix}"',
    ])
    if cert_line:
        lines.append(cert_line)
    lines.extend([
        "    IdentitiesOnly yes",
        "    StrictHostKeyChecking yes",
        f'    UserKnownHostsFile "{kh_posix}"',
        "    UpdateHostKeys no",
        "    PasswordAuthentication no",
        "    ForwardAgent no",
        "    ForwardX11 no",
        "    ServerAliveInterval 15",
        "    ServerAliveCountMax 2",
        # 结束本别名的作用域，保留原配置顶部全局选项对其他主机的作用。
        "Host *",
        end,
    ])
    block = "\n".join(lines)

    cfg = ssh_dir / "config"
    cur = cfg.read_text(encoding="utf-8-sig") if cfg.exists() else ""
    pat = re.compile(r"(?ms)^" + re.escape(start) + r".*?^" + re.escape(end) + r"\r?\n?")
    clean = pat.sub("", cur).strip()
    # OpenSSH 的 User 和 Port 取首次匹配值，专用配置必须排在通配默认值之前。
    nxt = block + "\n" + (("\n" + clean + "\n") if clean else "")
    platform_compat.write_private_file(cfg, nxt.encode("utf-8"))

    if info["net_mode"] == "easytier":
        def _prewarm(a=alias):
            try:
                easytier_engine.ensure_client_tunnel(a, wait_ready=10.0)
            except Exception:
                pass
        threading.Thread(target=_prewarm, daemon=True).start()

    return {
        "alias": alias,
        "net_mode": info["net_mode"],
        "has_ts_fallback": bool(info.get("ts_fallback")),
        "tag": info["tag"],
        "short4": info["short4"],
        "config_path": str(cfg),
        "links": list_imported_links(include_et_status=True),
    }


def stop_client_tunnel(alias: str) -> dict:
    import easytier_engine

    alias = str(alias or "").strip()
    if not ALIAS_RE.fullmatch(alias):
        raise ValueError("SSH 别名无效。")
    stopped = easytier_engine.stop_client_tunnel(alias)
    return {"alias": alias, "stopped": stopped, "links": list_imported_links(include_et_status=True)}


def remove_client_link(alias: str) -> dict:
    import easytier_engine
    import platform_compat

    alias = str(alias or "").strip()
    if not ALIAS_RE.fullmatch(alias):
        raise ValueError("SSH 别名无效。")
    easytier_engine.stop_client_tunnel(alias)
    ssh_dir = _ssh_dir()
    cfg = ssh_dir / "config"
    if cfg.is_file():
        cur = cfg.read_text(encoding="utf-8-sig")
        start = f"# >>> GPU-LINK {alias} >>>"
        end = f"# <<< GPU-LINK {alias} <<<"
        pat = re.compile(r"(?ms)^" + re.escape(start) + r".*?^" + re.escape(end) + r"\r?\n?")
        nxt = pat.sub("", cur).strip()
        platform_compat.write_private_file(cfg, ((nxt + "\n") if nxt else "").encode("utf-8"))
    link_dir = ssh_dir / "gpu-links" / alias
    if link_dir.is_dir():
        for kf in ("id_ed25519", "id_ed25519_self"):
            kp = link_dir / kf
            if kp.exists():
                platform_compat.unrestrict_private_key_file(kp)
        shutil.rmtree(link_dir, ignore_errors=True)
    return {"alias": alias, "links": list_imported_links(include_et_status=True)}


def test_client_link(alias: str) -> dict:
    import platform_compat

    alias = str(alias or "").strip()
    if not ALIAS_RE.fullmatch(alias):
        raise ValueError("SSH 别名无效。")
    links_map = {x["alias"]: x for x in list_imported_links()}
    if alias not in links_map:
        raise ValueError(f"未找到已导入的 GPU 连接：{alias}")
    is_et = links_map[alias].get("net_mode") == "easytier"
    ssh_bin = platform_compat.find_exe("ssh", "ssh")
    cfg_path = _ssh_dir() / "config"
    ct = "20" if is_et else "8"
    to = 35 if is_et else 15
    ssh_base = [ssh_bin, "-F", str(cfg_path), "-T", "-oBatchMode=yes", f"-oConnectTimeout={ct}", alias]
    cmd = ssh_base + ["nvidia-smi --query-gpu=index,name,memory.used,memory.total --format=csv,noheader"]
    r_gpu = sp.run(cmd, stdin=sp.DEVNULL, capture_output=True, timeout=to, **platform_compat.sp_kwargs())
    if r_gpu.returncode != 0:
        err = (r_gpu.stderr or r_gpu.stdout).decode(errors="replace").strip()
        raise RuntimeError("连接失败（请确认网络连通且机主授权正在生效）：\n" + err[:400])
    gpus = [ln.strip() for ln in r_gpu.stdout.decode(errors="replace").splitlines() if ln.strip()]
    if gpus:
        try:
            monitor_dir = hosts_store.data_dir() / "monitor"
            monitor_dir.mkdir(parents=True, exist_ok=True)
            (monitor_dir / f"link_{alias}.ready").touch()
        except OSError:
            pass

    r_sp = sp.run(
        ssh_base + ["gpu-space"],
        stdin=sp.DEVNULL, capture_output=True, timeout=to, **platform_compat.sp_kwargs(),
    )
    space_lines = []
    if r_sp.returncode == 0:
        for ln in r_sp.stdout.decode(errors="replace").splitlines()[1:]:
            parts = ln.split(None, 5)
            if len(parts) >= 6:
                try:
                    avail_gb = int(parts[3]) / (1024 ** 3)
                    total_gb = int(parts[1]) / (1024 ** 3)
                    space_lines.append(f"{parts[5]}：可用 {avail_gb:.1f} GiB / 总计 {total_gb:.1f} GiB")
                except ValueError:
                    space_lines.append(ln)
    res = {
        "alias": alias,
        "gpus": gpus,
        "spaces": space_lines,
    }
    if is_et:
        import easytier_engine
        res["et_status"] = easytier_engine.client_tunnel_status(alias)
        res["links"] = list_imported_links(include_et_status=True)
    return res
