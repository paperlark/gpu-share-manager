"""Validate Tailscale & LAN endpoints and discover available devices."""
import base64
from datetime import datetime
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess

import hosts_store
import platform_compat

CONTROLLER = Path(__file__).resolve().parent / "gateway" / "access.py"
PREFIXES = ("GPULINK", "GPU4090")
TAILNET = ipaddress.IPv4Network("100.64.0.0/10")
TAILNET6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
LINK_LOCAL = ipaddress.IPv4Network("169.254.0.0/16")
HIDDEN = platform_compat.HIDDEN
GENERIC_PEER_HOSTS = {"device-of-shared-to-user", "shared-to-user", "localhost"}
GENERIC_WHO_LABELS = {"", "device-of-shared-to-user", "shared-to-user", "局域网设备", "未命名共享设备"}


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


def save_device_alias(peer_id: str, alias: str) -> dict:
    pid = str(peer_id or "").strip()
    if not pid:
        raise ValueError("无效的设备标识。")
    val = re.sub(r"[\r\n\t]+", " ", str(alias or "")).strip()[:32]
    data = load_device_aliases()
    if val:
        data[pid] = val
    else:
        data.pop(pid, None)
    p = _aliases_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)
    return data


def maybe_remember_device_alias(peer_id: str, who: str, is_generic_shared: bool) -> None:
    """Auto-remember a meaningful label for anonymized Tailscale sharee nodes if no alias exists yet."""
    if not is_generic_shared:
        return
    pid = str(peer_id or "").strip()
    val = re.sub(r"[\r\n\t]+", " ", str(who or "")).strip()[:32]
    if not pid or not val or val.lower() in GENERIC_WHO_LABELS:
        return
    cur = load_device_aliases()
    if pid not in cur:
        try:
            save_device_alias(pid, val)
        except Exception:
            pass


def history_peer_hints() -> dict:
    """Collect the most recent meaningful `who` per peer_id from local history files."""
    hints = {}
    hosts_dir = hosts_store.data_dir() / "hosts"
    if not hosts_dir.is_dir():
        return hints
    for hf in hosts_dir.glob("*/history.json"):
        try:
            raw = json.loads(hf.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        for row in raw.values():
            if not isinstance(row, dict):
                continue
            pid = str(row.get("peer_id") or "").strip()
            who = str(row.get("who") or "").strip()
            created = float(row.get("created") or 0)
            if not pid or not who or who.lower() in GENERIC_WHO_LABELS:
                continue
            prev = hints.get(pid)
            if prev is None or created >= prev[0]:
                hints[pid] = (created, who)
    return {k: v[1] for k, v in hints.items()}


def _format_last_seen(iso_str: str) -> str:
    s = str(iso_str or "").strip()
    if not s or s.startswith("0001-"):
        return ""
    try:
        s_norm = re.sub(r"\.(\d{6})\d+", r".\1", s)
        if s_norm.endswith("Z"):
            s_norm = s_norm[:-1] + "+00:00"
        dt = datetime.fromisoformat(s_norm).astimezone()
        now = datetime.now().astimezone()
        if dt.year == now.year:
            return dt.strftime("%m-%d %H:%M")
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def _owner_info(status: dict, peer: dict):
    users = status.get("User") or {}
    uid = peer.get("UserID")
    u = users.get(str(uid)) if uid is not None else None
    if not isinstance(u, dict):
        return "", "", ""
    login = str(u.get("LoginName") or "").strip()
    display = str(u.get("DisplayName") or "").strip()
    if display and login and display.lower() != login.lower():
        label = f"{display} ({login})"
    else:
        label = login or display
    return display, login, label


def resolve_peer_label(peer: dict, status: dict = None, fallback_who: str = "") -> str:
    """Build a human-friendly device label for history records instead of raw device-of-shared-to-user."""
    pid = str(peer.get("ID") or "").strip()
    alias = load_device_aliases().get(pid, "").strip()
    raw_host = str(peer.get("HostName") or "").strip()
    dns_short = (peer.get("DNSName") or "").split(".")[0].strip()
    real_host = "" if is_generic_peer_host(raw_host) else (raw_host or dns_short)
    _, _, owner_label = _owner_info(status or {}, peer)
    if alias:
        if owner_label and owner_label.lower() not in alias.lower():
            return f"{alias} ({owner_label})"
        if real_host and real_host.lower() != alias.lower():
            return f"{alias} ({real_host})"
        return alias
    if real_host and owner_label:
        return f"{real_host} · {owner_label}"
    if real_host:
        return real_host
    if owner_label:
        return owner_label
    fb = str(fallback_who or "").strip()
    if fb and fb.lower() not in GENERIC_WHO_LABELS:
        return fb
    return "已共享设备"


def parse_request(text):
    parts = text.strip().split()
    if len(parts) == 5 and parts[0] in PREFIXES and parts[2] == "ssh-ed25519":
        _, address, algorithm, encoded, fingerprint = parts
        duration = 0
    elif len(parts) == 6 and parts[0] in PREFIXES and parts[3] == "ssh-ed25519":
        _, address, dur_raw, algorithm, encoded, fingerprint = parts
        if not re.fullmatch(r"0|[1-9][0-9]{0,5}", dur_raw) or int(dur_raw) > 525600:
            raise ValueError("旧版申请行中的时长无效（应为 0 到 525600 分钟）。")
        duration = int(dur_raw)
    else:
        raise ValueError("申请格式不对。只粘贴以 GPULINK（或兼容旧版 GPU4090）开头的一整行，不能有姓名、注释或代码围栏。")
    if not re.fullmatch(r"[0-9.]{7,15}", address):
        raise ValueError("需要有效的 Tailscale IPv4 地址。")
    if ipaddress.IPv4Address(address) not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise ValueError("请使用连接端运行 tailscale ip -4 得到的地址。")
    if not re.fullmatch(r"[A-Za-z0-9+/]{68}", encoded):
        raise ValueError("需要完整的 Ed25519 公钥，请让对方从 .pub 文件重新生成申请。")
    blob = base64.b64decode(encoded, validate=True)
    if not blob.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20") or len(blob) != 51:
        raise ValueError("公钥格式错误。")
    expected = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    if fingerprint != expected:
        raise ValueError("公钥指纹不一致。不要继续，向对方重新核对。")
    return address, duration, algorithm + " " + encoded, expected


def tailnet_status():
    ts_bin = platform_compat.find_exe("tailscale", "tailscale")
    raw = subprocess.check_output([ts_bin, "status", "--json"], stdin=subprocess.DEVNULL, timeout=10, **platform_compat.sp_kwargs())
    status = json.loads(raw)
    if status.get("BackendState") != "Running" or not status.get("Self", {}).get("Online"):
        raise ValueError("本机的 Tailscale 未上线。")
    return status


def tailnet_endpoint(address):
    status = tailnet_status()
    peer = next((p for p in (status.get("Peer") or {}).values()
                 if address in (p.get("TailscaleIPs") or [])), None)
    if peer is None:
        raise ValueError("中转机还看不到该设备。先完成设备分享并核对双方看到的地址，再重新运行。")
    if not peer.get("ID"):
        raise ValueError("无法核实 Tailscale 设备标识，请检查设备状态。")
    bind = next((ip for ip in status.get("TailscaleIPs", []) if ":" not in ip), None)
    if not bind:
        raise ValueError("中转机没有可用的 Tailscale IPv4 地址。")
    return peer, bind


def tailscale_devices():
    """List ALL Tailscale IPv4 peers enriched with account/email, custom alias, OS, and history hints."""
    status = tailnet_status()
    self_uid = status.get("Self", {}).get("UserID")
    aliases = load_device_aliases()
    hints = history_peer_hints()
    devices = []
    for peer in (status.get("Peer") or {}).values():
        if not peer.get("ID"):
            continue
        ip4 = next((ip for ip in (peer.get("TailscaleIPs") or [])
                    if ":" not in ip and ipaddress.IPv4Address(ip) in TAILNET), None)
        if not ip4:
            continue
        pid = str(peer["ID"])
        is_self = self_uid is not None and peer.get("UserID") == self_uid
        shared = bool(peer.get("ShareeNode")) or not is_self
        online = bool(peer.get("Online"))
        os_name = str(peer.get("OS") or "").strip()
        raw_host = str(peer.get("HostName") or "").strip()
        dns_short = (peer.get("DNSName") or "").split(".")[0].strip()
        generic_host = is_generic_peer_host(raw_host)
        real_host = "" if generic_host else (raw_host or dns_short)
        user_name, user_login, owner_label = _owner_info(status, peer)
        alias = aliases.get(pid, "").strip()
        last_who = hints.get(pid, "").strip()
        last_seen = "" if online else _format_last_seen(peer.get("LastSeen") or "")
        cur_addr = str(peer.get("CurAddr") or "").strip()
        relay_code = str(peer.get("Relay") or "").strip()
        conn_hint = ""
        if online:
            if cur_addr:
                conn_hint = "直连"
            elif relay_code:
                conn_hint = f"中转({relay_code})"

        if alias:
            display_name = alias
        elif is_self:
            display_name = real_host or ip4
        elif real_host and owner_label:
            display_name = f"{real_host} · {owner_label}"
        elif owner_label:
            display_name = owner_label
        elif real_host:
            display_name = real_host
        elif last_who:
            display_name = f"{last_who}（曾用备注）"
        else:
            uid_s = str(peer.get("UserID") or "")
            uid_tag = f" (#{uid_s[-4:]})" if len(uid_s) >= 4 else ""
            display_name = "未命名共享设备" + uid_tag

        login_short = user_login.split("@")[0].strip() if user_login else ""
        suggested_who = alias or (real_host if is_self else "") or user_name or login_short or real_host or last_who

        tag = "[本人]" if is_self else "[已共享]"
        parts = [f"{tag}  {display_name}"]
        if alias:
            if shared and owner_label and owner_label.lower() not in alias.lower():
                parts.append(owner_label)
            elif real_host and real_host.lower() != alias.lower():
                parts.append(real_host)
        elif is_self and os_name:
            parts[0] = f"{tag}  {display_name} ({os_name})"
        parts.append(ip4)
        if online:
            parts.append(f"在线·{conn_hint}" if conn_hint else "在线")
        elif last_seen:
            parts.append(f"离线（{last_seen}）")
        else:
            parts.append("离线")
        dropdown_label = "   ·   ".join(parts)

        detail_parts = ["[本人同账号设备]" if is_self else "[已共享外部设备]"]
        if alias:
            detail_parts.append(f"别名：{alias}")
        if owner_label:
            detail_parts.append(f"账号：{owner_label}")
        elif shared and not alias:
            detail_parts.append("Tailscale 隐藏了对方账号/设备名，可点右侧「设别名」永久备注")
        if real_host and (not alias or real_host.lower() != alias.lower()):
            detail_parts.append(f"主机名：{real_host}" + (f" ({os_name})" if os_name else ""))
        elif os_name:
            detail_parts.append(f"系统：{os_name}")
        detail_parts.append(ip4)
        if online:
            if cur_addr:
                detail_parts.append("在线 · P2P直连")
            elif relay_code:
                detail_parts.append(f"在线 · DERP中转({relay_code})（如传大文件偏慢可换 EasyTier）")
            else:
                detail_parts.append("在线")
        else:
            detail_parts.append(f"离线（最近 {last_seen}，开通仍可提前发码）" if last_seen else "离线（开通仍可提前发码）")
        detail_line = "  ·  ".join(detail_parts)

        devices.append({
            "id": pid,
            "name": display_name,
            "display_name": display_name,
            "alias": alias,
            "host_name": real_host,
            "raw_host": raw_host,
            "generic_host": generic_host,
            "user_name": user_name,
            "user_login": user_login,
            "owner_label": owner_label,
            "last_who": last_who,
            "suggested_who": suggested_who,
            "os": os_name,
            "ip": ip4,
            "online": online,
            "conn_hint": conn_hint,
            "last_seen": last_seen,
            "is_self": is_self,
            "shared": shared,
            "dropdown_label": dropdown_label,
            "detail_line": detail_line,
        })
    devices.sort(key=lambda d: (not d["online"], not d["is_self"], not bool(d["alias"]), not bool(d["owner_label"]), d["display_name"].lower(), d["ip"]))
    return devices


def own_devices():
    return [d for d in tailscale_devices() if d["is_self"]]


def check_tailscale_peer(address):
    if not re.fullmatch(r"[0-9.]{7,15}", str(address or "").strip()):
        raise ValueError("无效的 Tailscale IPv4 地址。")
    addr = str(address).strip()
    if ipaddress.IPv4Address(addr) not in TAILNET:
        raise ValueError("该地址不是有效的 Tailscale IPv4（100.64.0.0/10）。")
    status = tailnet_status()
    self_uid = status.get("Self", {}).get("UserID")
    peer = next((p for p in (status.get("Peer") or {}).values()
                 if addr in (p.get("TailscaleIPs") or [])), None)
    if peer is None or not peer.get("ID"):
        raise ValueError("中转机尚未看到该 Tailscale 设备。如为外借，请先分享本机并等对方点 Accept invite，再点「刷新设备」。")
    bind = next((ip for ip in status.get("TailscaleIPs", []) if ":" not in ip), None)
    if not bind:
        raise ValueError("中转机没有可用的 Tailscale IPv4 地址。")
    is_self = self_uid is not None and peer.get("UserID") == self_uid
    return peer, bind, is_self, status


def lan_interfaces():
    """List local non-Tailscale private IPv4 interfaces on this host for LAN direct mode."""
    return platform_compat.discover_lan_interfaces()


def validate_lan_pair(bind_ip, peer_ip=""):
    b = str(bind_ip or "").split("%", 1)[0].strip()
    if b.startswith("[") and b.endswith("]"):
        b = b[1:-1]
    try:
        b_addr = ipaddress.ip_address(b)
    except ValueError as exc:
        raise ValueError("请选择有效的本机局域网 IPv4 或 IPv6 地址。") from exc
    p = str(peer_ip or "").split("%", 1)[0].strip()
    if p.startswith("[") and p.endswith("]"):
        p = p[1:-1]

    if isinstance(b_addr, ipaddress.IPv4Address):
        if not b_addr.is_private or b_addr.is_loopback or b_addr in TAILNET or b_addr in LINK_LOCAL:
            raise ValueError("局域网 IPv4 绑定地址必须是本机的私有局域网 IPv4（如 192.168.x.x 或 10.x.x.x）。")
        if not p or p == "*":
            return str(b_addr), "*"
        try:
            p_addr = ipaddress.ip_address(p)
        except ValueError as exc:
            raise ValueError("对方局域网 IP 格式无效（留空可允许同局域网设备凭连接码接入）。") from exc
        if not isinstance(p_addr, ipaddress.IPv4Address):
            raise ValueError("监听地址为 IPv4 时，对方限定地址也必须为 IPv4（如双方用 IPv6 请选择本机 IPv6 监听地址，或改用 EasyTier）。")
        if not p_addr.is_private:
            raise ValueError("局域网 IPv4 模式仅允许私有内网地址，不支持开放到公网 IPv4。")
        return str(b_addr), str(p_addr)

    # IPv6 direct mode (supports ULA fc00::/7 and campus/broadband global unicast IPv6)
    if (b_addr.is_loopback or b_addr.is_link_local or b_addr.is_multicast
            or b_addr.is_unspecified or b_addr.ipv4_mapped is not None or b_addr in TAILNET6):
        raise ValueError("本机 IPv6 监听地址无效（不能使用回环 ::1、链路本地 fe80:: 或 Tailscale IPv6）。")
    if not p or p == "*":
        return str(b_addr), "*"
    try:
        p_addr = ipaddress.ip_address(p)
    except ValueError as exc:
        raise ValueError("对方 IPv6 地址格式无效（留空可允许同 /48 网段或私有 IPv6 凭码接入）。") from exc
    if not isinstance(p_addr, ipaddress.IPv6Address):
        raise ValueError("监听地址为 IPv6 时，对方限定地址也必须为 IPv6（如一端仅 IPv4 另一端双栈，请选择 IPv4 监听或改用 EasyTier）。")
    if p_addr.is_loopback or p_addr.is_link_local or p_addr.is_multicast or p_addr.is_unspecified or p_addr.ipv4_mapped is not None:
        raise ValueError("对方 IPv6 地址无效。")
    return str(b_addr), str(p_addr)


def check_own_peer(address):
    peer, _, is_self, _ = check_tailscale_peer(address)
    if not is_self:
        raise ValueError("该设备不属于本机同一 Tailscale 账号。")
    return peer


def check_peer(address):
    return tailnet_endpoint(address)[0]
