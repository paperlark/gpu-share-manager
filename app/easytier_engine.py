"""Built-in rootless EasyTier (--no-tun) transport, relay catalog, and TOFU single-device lock."""
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import struct
import subprocess as sp
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile

import hosts_store
import platform_compat

EASYTIER_VERSION = "2.7.2"
EASYTIER_ASSETS = {
    ("windows", "x86_64"): {
        "url": f"https://github.com/EasyTier/EasyTier/releases/download/v{EASYTIER_VERSION}/easytier-windows-x86_64-v{EASYTIER_VERSION}.zip",
        "sha256": "db80fa6721df18cd2a11df9a9ee5061fc39d6ce2ffca005f213eb2b5d9c8bc95",
        "files": ("easytier-core.exe", "easytier-cli.exe", "Packet.dll", "wintun.dll"),
        "core": "easytier-core.exe",
        "cli": "easytier-cli.exe",
    },
    ("linux", "x86_64"): {
        "url": f"https://github.com/EasyTier/EasyTier/releases/download/v{EASYTIER_VERSION}/easytier-linux-x86_64-v{EASYTIER_VERSION}.zip",
        "sha256": "5778924eea15fc83f5019cbc26f578bb7d20e9e597c9306244d3561304b1329f",
        "files": ("easytier-core", "easytier-cli"),
        "core": "easytier-core",
        "cli": "easytier-cli",
    },
    ("linux", "aarch64"): {
        "url": f"https://github.com/EasyTier/EasyTier/releases/download/v{EASYTIER_VERSION}/easytier-linux-aarch64-v{EASYTIER_VERSION}.zip",
        "sha256": "61e122eb92a778f8128629ebf4e606ba9f16adf1ca734e0b8a120cef0cd22234",
        "files": ("easytier-core", "easytier-cli"),
        "core": "easytier-core",
        "cli": "easytier-cli",
    },
}

# Curated fallback relays (all verified relay-capable; live catalog from community uptime API augments these)
FALLBACK_RELAYS = [
    {"url": "tcp://183.230.36.171:11010", "label": "重庆移动跨网专线 · 国内公益节点", "source": "builtin"},
    {"url": "tcp://easytier.weiai.org.cn:11010", "label": "厦门电信 · 国内公益节点", "source": "builtin"},
    {"url": "tcp://225284.xyz:11010", "label": "上海电信 · 国内公益节点", "source": "builtin"},
    {"url": "tcp://et-cn-02.kivotos.online:11010", "label": "杭州阿里云 · 限速中转", "source": "builtin", "throttled": True},
    {"url": "tcp://et.sumnight.top:11010", "label": "上海 BGP · 限速中转", "source": "builtin", "throttled": True},
    {"url": "udp://et.basd1.de:11010", "label": "枣庄 BGP · UDP 公益节点", "source": "builtin"},
    {"url": "tcp://38.76.179.190:11010", "label": "EasyTier 官方社区节点（兜底）", "source": "official"},
]

COMMUNITY_UPTIME_BASE = "https://info.qtet.cn/uptime/api/status-page"
RELAY_URL_RE = re.compile(r"^(tcp|udp|ws|wss|quic|wg)://([A-Za-z0-9.\-\[\]:]+)(?:/[^\s\"'`<>|;&$]*)?$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
ROOM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,47}$")
ROOM_SECRET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
TS_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HANDSHAKE_MAGIC = b"GPE1"

_probe_cache_lock = threading.Lock()
_probe_cache_ts = 0.0
_probe_cache_items = []
_download_lock = threading.Lock()
_alloc_lock = threading.Lock()
_reserved_ports = set()
_reserved_octets = set()


# ---------------- Platform & Binary Discovery ----------------

def current_platform_key():
    os_key = "windows" if platform_compat.IS_WINDOWS else ("linux" if platform_compat.IS_LINUX else "")
    mach = (platform.machine() or "").lower()
    if mach in ("amd64", "x86_64", "x64"):
        arch = "x86_64"
    elif mach in ("aarch64", "arm64"):
        arch = "aarch64"
    else:
        arch = mach
    return (os_key, arch)


def _app_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _binary_names():
    if platform_compat.IS_WINDOWS:
        return "easytier-core.exe", "easytier-cli.exe"
    return "easytier-core", "easytier-cli"


def find_easytier_binaries() -> tuple:
    """Return (core_path, cli_path, source_tag) or ('', '', '') if not installed."""
    core_name, cli_name = _binary_names()
    candidates = [
        (_app_root() / "easytier", "bundled"),
        (hosts_store.data_dir() / "easytier", "data"),
    ]
    for folder, tag in candidates:
        core = folder / core_name
        if core.is_file():
            cli = folder / cli_name
            return str(core), (str(cli) if cli.is_file() else ""), tag
    sys_core = shutil.which(core_name) or shutil.which("easytier-core")
    if sys_core:
        sys_cli = shutil.which(cli_name) or shutil.which("easytier-cli") or ""
        return sys_core, sys_cli, "system"
    return "", "", ""


def easytier_status() -> dict:
    core, cli, src = find_easytier_binaries()
    cfg = load_config()
    pkey = current_platform_key()
    return {
        "ready": bool(core),
        "core_path": core,
        "cli_path": cli,
        "source": src,
        "version": EASYTIER_VERSION,
        "can_download": pkey in EASYTIER_ASSETS,
        "custom_relay": cfg.get("custom_relay", ""),
        "preferred_relay": cfg.get("preferred_relay", "auto"),
        "default_lock_device": bool(cfg.get("default_lock_device", True)),
    }


def ensure_easytier_installed(allow_download: bool = True, *, timeout: float = 20.0) -> tuple:
    """Return (core_path, cli_path), downloading SHA256-verified EasyTier if needed."""
    core, cli, _ = find_easytier_binaries()
    if core:
        return core, cli
    if not allow_download:
        raise RuntimeError("未检测到 EasyTier 组件（easytier-core），请先启用自动下载或重新安装完整版。")
    pkey = current_platform_key()
    spec = EASYTIER_ASSETS.get(pkey)
    if not spec:
        raise RuntimeError(f"当前平台 {pkey[0]}/{pkey[1]} 暂不支持自动下载 EasyTier，请手动安装 easytier-core 到 PATH。")

    with _download_lock:
        core, cli, _ = find_easytier_binaries()
        if core:
            return core, cli
        # Prefer <AppDir>/easytier if writable, else portable <DataDir>/easytier
        target_dir = hosts_store.data_dir() / "easytier"
        target_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = hosts_store.tmp_dir()
        tmp_zip = tmp_dir / f"easytier-{secrets.token_hex(4)}.zip"
        try:
            req = urllib.request.Request(spec["url"], headers={"User-Agent": "gpu-share-manager/1.0"})
            h = hashlib.sha256()
            with urllib.request.urlopen(req, timeout=float(timeout)) as resp, tmp_zip.open("wb") as fp:
                while True:
                    chunk = resp.read(131072)
                    if not chunk:
                        break
                    h.update(chunk)
                    fp.write(chunk)
            digest = h.hexdigest().lower()
            if digest != spec["sha256"].lower():
                raise RuntimeError("EasyTier 组件 SHA256 校验失败，已中止安装。")
            wanted = set(spec["files"])
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    fname = Path(info.filename).name
                    if fname not in wanted:
                        continue
                    dst = target_dir / fname
                    tmp_out = target_dir / (fname + f".{secrets.token_hex(4)}.tmp")
                    tmp_out.write_bytes(zf.read(info))
                    if not platform_compat.IS_WINDOWS:
                        os.chmod(tmp_out, 0o755)
                    os.replace(tmp_out, dst)
        except Exception as exc:
            raise RuntimeError(f"自动下载 EasyTier 组件失败：{exc}") from exc
        finally:
            tmp_zip.unlink(missing_ok=True)
        core_p = target_dir / spec["core"]
        cli_p = target_dir / spec["cli"]
        if not core_p.is_file():
            raise RuntimeError("EasyTier 压缩包中缺少 easytier-core。")
        return str(core_p), (str(cli_p) if cli_p.is_file() else "")


# ---------------- Persistent Relay & Preference Config ----------------

def _config_file() -> Path:
    return hosts_store.data_dir() / "easytier_config.json"


def validate_relay_url(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    if len(s) > 160 or not RELAY_URL_RE.fullmatch(s):
        raise ValueError("中转节点地址格式无效，应类似 tcp://host:11010、udp://host:11010 或 wss://host。")
    parsed = urllib.parse.urlparse(s)
    host = (parsed.hostname or "").strip()
    is_v6_lit = False
    try:
        ipaddress.IPv6Address(host)
        is_v6_lit = True
    except ValueError:
        pass
    if not host or (not is_v6_lit and (host.startswith(".") or host.endswith(".") or ".." in host or "." not in host)):
        raise ValueError("中转节点地址的主机名或 IP 无效。")
    if parsed.scheme in ("tcp", "udp", "quic", "wg") and not parsed.port:
        raise ValueError("TCP/UDP/QUIC 中转地址需包含端口号（例如 tcp://你的IP:11010 或 tcp://[IPv6]:11010）。")
    return s


def load_config() -> dict:
    p = _config_file()
    base = {
        "custom_relay": "",
        "preferred_relay": "auto",
        "default_lock_device": True,
    }
    if not p.is_file():
        return base
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            cr = str(raw.get("custom_relay") or "").strip()
            if cr:
                try:
                    base["custom_relay"] = validate_relay_url(cr)
                except ValueError:
                    pass
            pr = str(raw.get("preferred_relay") or "auto").strip()
            base["preferred_relay"] = pr or "auto"
            if "default_lock_device" in raw:
                base["default_lock_device"] = bool(raw["default_lock_device"])
    except Exception:
        pass
    return base


def save_config(*, custom_relay=None, preferred_relay=None, default_lock_device=None) -> dict:
    cfg = load_config()
    if custom_relay is not None:
        cfg["custom_relay"] = validate_relay_url(custom_relay)
    if preferred_relay is not None:
        pr = str(preferred_relay or "auto").strip()
        if pr and pr != "auto":
            pr = validate_relay_url(pr)
        cfg["preferred_relay"] = pr or "auto"
    if default_lock_device is not None:
        cfg["default_lock_device"] = bool(default_lock_device)
    p = _config_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)
    return cfg


# ---------------- Community Public Relay Discovery & Probing ----------------

def _fetch_community_relays(timeout: float = 4.5) -> list:
    """Fetch currently-online relay-capable public EasyTier nodes from community uptime monitor."""
    results = []
    # Try direct first (domestic China API often fails under overseas system proxies), then default opener
    openers = [
        urllib.request.build_opener(urllib.request.ProxyHandler({})),
        urllib.request.build_opener(),
    ]
    meta = hb = None
    for op in openers:
        try:
            r1 = op.open(urllib.request.Request(f"{COMMUNITY_UPTIME_BASE}/easytier", headers={"User-Agent": "gpu-share-manager/1.0"}), timeout=timeout)
            meta = json.loads(r1.read().decode("utf-8", errors="replace"))
            r2 = op.open(urllib.request.Request(f"{COMMUNITY_UPTIME_BASE}/heartbeat/easytier", headers={"User-Agent": "gpu-share-manager/1.0"}), timeout=timeout)
            hb = json.loads(r2.read().decode("utf-8", errors="replace"))
            break
        except Exception:
            continue
    if not isinstance(meta, dict):
        return results
    hb_map = (hb or {}).get("heartbeatList") or {}
    url_pat = re.compile(r"((?:tcp|udp|wss|ws|quic)://(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.\-]+)(?::\d+)?(?:/[^\s（）()]+)?)(?=[\s（）()\[\]]|$)")
    for grp in meta.get("publicGroupList") or []:
        gname = str(grp.get("name") or "")
        if any(skip in gname.lower() for skip in ("网站", "web", "控制台")):
            continue
        for mon in grp.get("monitorList") or []:
            name = str(mon.get("name") or "")
            if any(bad in name for bad in ("禁中转", "[web]", "[后端]", "控制台")):
                continue
            mid = str(mon.get("id") or "")
            beats = hb_map.get(mid) or []
            if not beats or beats[-1].get("status") != 1:
                continue
            m = url_pat.search(name)
            if not m:
                continue
            raw_url = m.group(1).rstrip("/")
            try:
                clean_url = validate_relay_url(raw_url)
            except ValueError:
                continue
            # Prefer TCP/WSS/UDP nodes (skip non-ASCII domains)
            try:
                clean_url.encode("ascii")
            except UnicodeEncodeError:
                continue
            # Extract human-readable location note inside parentheses if present
            note_m = re.search(r"[（(]([^）)]+)[）)]", name)
            note = note_m.group(1).strip() if note_m else "社区公益节点"
            # Strip author prefix like "为爱，唯爱：" for compact display
            if "：" in note:
                note = note.split("：", 1)[1].strip() or note
            elif ":" in note:
                note = note.split(":", 1)[1].strip() or note
            throttled = "限速" in name or "限速" in note
            results.append({"url": clean_url, "label": note[:28], "source": "community", "throttled": throttled})
    return results


def _probe_one_relay(item: dict, timeout: float = 2.2) -> dict:
    url = item["url"]
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "wss" else 80 if scheme == "ws" else 11010)
    ok = False
    lat_ms = None
    has_v4 = False
    has_v6 = False
    try:
        for ai in socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM if scheme in ("tcp", "ws", "wss") else socket.SOCK_DGRAM):
            if ai[0] == socket.AF_INET:
                has_v4 = True
            elif ai[0] == socket.AF_INET6:
                has_v6 = True
    except OSError:
        pass
    t0 = time.monotonic()
    if scheme in ("tcp", "ws", "wss"):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                lat_ms = round((time.monotonic() - t0) * 1000)
                ok = True
        except OSError:
            ok = False
    elif scheme in ("udp", "quic", "wg"):
        # Resolve DNS (IPv4 or IPv6) to verify hostname exists; UDP RTT cannot be measured without EasyTier handshake
        if has_v4 or has_v6:
            lat_ms = None
            ok = True
    out = dict(item)
    out["ok"] = ok
    out["latency_ms"] = lat_ms
    out["has_v4"] = has_v4
    out["has_v6"] = has_v6
    out["dual_stack"] = bool(has_v4 and has_v6)
    return out


def probe_relays(refresh: bool = False) -> list:
    """Return probed list of public + custom EasyTier relay servers sorted by reachability & latency."""
    global _probe_cache_ts, _probe_cache_items
    cfg = load_config()
    custom_url = cfg.get("custom_relay", "")
    now = time.monotonic()
    with _probe_cache_lock:
        if not refresh and _probe_cache_items and (now - _probe_cache_ts) < 45.0:
            items = [dict(x) for x in _probe_cache_items]
            if custom_url and not any(x["url"] == custom_url for x in items):
                items.insert(0, _probe_one_relay({"url": custom_url, "label": "自定义私有中转", "source": "custom"}))
            return items

    merged = {}
    if custom_url:
        merged[custom_url] = {"url": custom_url, "label": "自定义私有中转", "source": "custom"}
    for it in FALLBACK_RELAYS:
        merged.setdefault(it["url"], dict(it))
    for it in _fetch_community_relays():
        if it["url"] not in merged:
            merged[it["url"]] = it
        elif merged[it["url"]]["source"] == "builtin":
            merged[it["url"]]["label"] = it["label"]
            merged[it["url"]]["throttled"] = bool(it.get("throttled", merged[it["url"]].get("throttled", False)))

    candidates = list(merged.values())[:20]
    probed = []
    pool = ThreadPoolExecutor(max_workers=min(12, max(1, len(candidates))))
    try:
        fut_map = {pool.submit(_probe_one_relay, c): c for c in candidates}
        done_futs, pending_futs = cf_wait(fut_map.keys(), timeout=3.5)
        for f in done_futs:
            try:
                probed.append(f.result())
            except Exception:
                pass
        for f in pending_futs:
            item = dict(fut_map[f])
            item["ok"] = False
            item["latency_ms"] = None
            probed.append(item)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    def _sort_key(x):
        is_custom = 0 if x.get("source") == "custom" else 1
        is_ok = 0 if x.get("ok") else 1
        is_tcp_wss = 0 if x["url"].startswith(("tcp://", "wss://", "ws://")) else 1
        throttled = bool(x.get("throttled")) or ("限速" in str(x.get("label") or ""))
        raw_lat = x["latency_ms"] if x["latency_ms"] is not None else 99999
        eff_lat = raw_lat + (250 if throttled else 0)
        return (is_custom, is_ok, is_tcp_wss, eff_lat, raw_lat, x["url"])

    probed.sort(key=_sort_key)
    with _probe_cache_lock:
        _probe_cache_ts = time.monotonic()
        _probe_cache_items = [dict(x) for x in probed]
    return probed


def _relay_host(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or url).lower()
    except Exception:
        return url.lower()


def pick_relays_for_grant(relay_choice: str = "") -> list:
    """Pick up to 4 diverse relay URLs (primary + multi-node failover backups) for a new EasyTier grant."""
    choice = str(relay_choice or "").strip()
    cfg = load_config()
    if not choice or choice == "auto":
        pref = cfg.get("preferred_relay", "auto")
        if pref and pref != "auto":
            choice = pref
    probed = probe_relays(refresh=False)
    healthy_items = [x for x in probed if x.get("ok") and x["url"].startswith(("tcp://", "wss://", "ws://", "udp://"))]
    if not healthy_items:
        healthy_items = list(FALLBACK_RELAYS)

    def _pick_diverse(seed_urls: list, max_count: int = 4) -> list:
        out = []
        seen_hosts = set()
        for u in seed_urls:
            if u not in out:
                out.append(u)
                seen_hosts.add(_relay_host(u))
        # 1) Add top healthy TCP relays with distinct hostnames
        for x in healthy_items:
            if len(out) >= max_count - 1:
                break
            u = x["url"]
            h = _relay_host(u)
            if u.startswith("tcp://") and u not in out and h not in seen_hosts:
                out.append(u)
                seen_hosts.add(h)
        # 2) Prefer adding 1 dual-stack (IPv4+IPv6) relay if available so v4-only <-> v6-only peers can bridge
        if len(out) < max_count and not any(
            any(x["url"] == u and x.get("dual_stack") for x in healthy_items) for u in out
        ):
            for x in healthy_items:
                u = x["url"]
                h = _relay_host(u)
                if x.get("dual_stack") and u not in out and h not in seen_hosts:
                    out.append(u)
                    seen_hosts.add(h)
                    break
        # 3) Prefer adding 1 alternate transport (wss/ws/udp) for strict firewalls / NAT diversity
        if len(out) < max_count:
            for x in healthy_items:
                u = x["url"]
                h = _relay_host(u)
                if u.startswith(("wss://", "ws://", "udp://")) and u not in out and h not in seen_hosts:
                    out.append(u)
                    seen_hosts.add(h)
                    break
        # 4) Always include official fallback node (or next healthy TCP) as final anchor
        official_url = FALLBACK_RELAYS[-1]["url"]
        if len(out) < max_count and official_url not in out and any(x["url"] == official_url and x.get("ok", True) for x in healthy_items):
            out.append(official_url)
            seen_hosts.add(_relay_host(official_url))
        # 4) Fill any remaining slot up to max_count from healthy nodes
        for x in healthy_items:
            if len(out) >= max_count:
                break
            u = x["url"]
            if u not in out:
                out.append(u)
        return out or [official_url]

    if choice and choice != "auto":
        primary = validate_relay_url(choice)
        # Keep sole private node if user explicitly picked their own custom private VPS relay
        if primary == cfg.get("custom_relay", ""):
            return [primary]
        return _pick_diverse([primary], max_count=4)

    return _pick_diverse([], max_count=4)


# ---------------- 0-RTT Authenticated Device-Lock Handshake (GPE1) ----------------

def _ssh_links_dir() -> Path:
    return Path.home() / ".ssh" / "gpu-links"


def get_or_create_device_id() -> str:
    """Return a persistent 32-hex device identifier unique to this borrower computer."""
    d = _ssh_links_dir()
    platform_compat.ensure_private_dir(d)
    f = d / ".device_id"
    if f.is_file():
        try:
            val = f.read_text(encoding="ascii").strip().lower()
            if re.fullmatch(r"[0-9a-f]{32}", val):
                return val
        except OSError:
            pass
    val = secrets.token_hex(16)
    platform_compat.write_private_file(f, (val + "\n").encode("ascii"))
    return val


def local_device_name() -> str:
    raw = str(socket.gethostname() or "client").strip()
    cleaned = re.sub(r"[\r\n\t\x00-\x1f]+", "", raw).lstrip("-")[:32]
    return cleaned or "client"


def local_tailscale_self_id(timeout: float = 1.5) -> str:
    """Opportunistically read local Tailscale StableNodeID when Tailscale is installed & running."""
    exe = shutil.which("tailscale.exe") or shutil.which("tailscale")
    if not exe:
        return ""
    try:
        out = sp.check_output(
            [exe, "status", "--json"],
            stdin=sp.DEVNULL,
            stderr=sp.DEVNULL,
            timeout=timeout,
            **platform_compat.sp_kwargs(),
        )
        st = json.loads(out.decode("utf-8-sig"))
        if st.get("BackendState") != "Running":
            return ""
        self_node = st.get("Self") or {}
        if not self_node.get("Online"):
            return ""
        tid = str(self_node.get("ID") or "").strip()
        return tid if TS_ID_RE.fullmatch(tid) else ""
    except Exception:
        return ""


def _compute_mac(room_secret: str, device_id: str, device_name: str, nonce: str, ts_id: str = "") -> str:
    base = f"GPE1:{device_id}:{device_name}:{nonce}"
    if ts_id:
        base += f":{ts_id}"
    return hmac.new(room_secret.encode("ascii"), base.encode("utf-8"), hashlib.sha256).hexdigest()


def pack_handshake(room_secret: str, device_id: str, device_name: str, ts_id: str = "") -> bytes:
    nonce = secrets.token_hex(8)
    clean_ts = str(ts_id or "").strip()
    if clean_ts and not TS_ID_RE.fullmatch(clean_ts):
        clean_ts = ""
    mac = _compute_mac(room_secret, device_id, device_name, nonce, clean_ts)
    payload = {"d": device_id, "n": device_name[:32], "r": nonce, "m": mac}
    if clean_ts:
        payload["t"] = clean_ts
    body = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    if len(body) > 512:
        raise ValueError("Handshake payload too large")
    return HANDSHAKE_MAGIC + struct.pack(">H", len(body)) + body


def verify_handshake(room_secret: str, body: bytes) -> tuple:
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise ValueError("无效的 EasyTier 设备握手格式") from exc
    if not isinstance(obj, dict):
        raise ValueError("无效的握手数据")
    did = str(obj.get("d") or "").strip().lower()
    dname = re.sub(r"[\r\n\t\x00-\x1f]+", "", str(obj.get("n") or "")).strip()[:32] or "未知设备"
    nonce = str(obj.get("r") or "").strip().lower()
    mac = str(obj.get("m") or "").strip().lower()
    ts_id = str(obj.get("t") or "").strip()
    if ts_id and not TS_ID_RE.fullmatch(ts_id):
        raise ValueError("设备握手 Tailscale 标识无效")
    if not re.fullmatch(r"[0-9a-f]{32}", did) or not re.fullmatch(r"[0-9a-f]{16}", nonce) or not re.fullmatch(r"[0-9a-f]{64}", mac):
        raise ValueError("设备握手字段无效")
    expected = _compute_mac(room_secret, did, dname, nonce, ts_id)
    if not hmac.compare_digest(mac, expected):
        raise ValueError("设备握手校验失败")
    return did, dname, ts_id


async def read_handshake_async(reader, room_secret: str, timeout: float = 8.0) -> tuple:
    import asyncio
    hdr = await asyncio.wait_for(reader.readexactly(6), timeout=timeout)
    if hdr[:4] != HANDSHAKE_MAGIC:
        raise ValueError("非法连接：请通过 GPU 共享管理器导入连接码后连接。")
    length = struct.unpack(">H", hdr[4:6])[0]
    if length < 20 or length > 512:
        raise ValueError("握手长度越界")
    body = await asyncio.wait_for(reader.readexactly(length), timeout=timeout)
    return verify_handshake(room_secret, body)


async def write_handshake_reply_async(writer, ok: bool, message: str = "") -> None:
    if ok:
        writer.write(b"\x00")
    else:
        raw = str(message or "设备未授权").encode("utf-8")[:400]
        writer.write(b"\x01" + struct.pack(">H", len(raw)) + raw)
    await writer.drain()


# ---------------- Room Allocation & Process Helpers ----------------

def validate_alias(alias: str) -> str:
    a = str(alias or "").strip()
    if not ALIAS_RE.fullmatch(a):
        raise ValueError("SSH 别名无效。")
    return a


def _is_port_free(port: int, *, check_udp: bool = False) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", int(port)))
        if check_udp:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as su:
                su.bind(("0.0.0.0", int(port)))
        return True
    except OSError:
        return False


def free_local_port(preferred: int = 0, *, exclude=None, check_udp: bool = False) -> int:
    excl = set(exclude or ())
    if preferred and 1024 <= preferred <= 65000 and preferred not in excl:
        if _is_port_free(preferred, check_udp=check_udp):
            return int(preferred)
    for _ in range(32):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in excl and (not check_udp or _is_port_free(port, check_udp=True)):
            return int(port)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def release_room_reservation(room_cfg: dict) -> None:
    if not isinstance(room_cfg, dict):
        return
    with _alloc_lock:
        try:
            _reserved_ports.discard(int(room_cfg.get("hp") or 0))
        except (TypeError, ValueError):
            pass
        hip = str(room_cfg.get("hip") or "")
        parts = hip.split(".")
        if len(parts) == 4 and parts[2].isdigit():
            _reserved_octets.discard(int(parts[2]))


def make_room_config(profile_id: str, relays: list, *, lock_device: bool = True, existing: dict = None) -> dict:
    """Create (or preserve on reopen) isolated per-lease EasyTier room parameters."""
    if existing and existing.get("n") and existing.get("s") and existing.get("hip"):
        old_hp = int(existing.get("hp") or 0)
        if not (1024 <= old_hp <= 65535):
            raise ValueError("原 EasyTier 隧道端口记录无效，请直接新建授权。")
        with _alloc_lock:
            if old_hp in _reserved_ports or not _is_port_free(old_hp):
                raise RuntimeError(f"原 EasyTier 本地隧道端口 {old_hp} 已被占用，无法沿用原连接码，请直接新建授权。")
            _reserved_ports.add(old_hp)
            parts = str(existing["hip"]).split(".")
            if len(parts) == 4 and parts[2].isdigit():
                _reserved_octets.add(int(parts[2]))
        peers = list(relays) if relays else list(existing.get("peers") or [])
        if not peers:
            peers = pick_relays_for_grant("auto")
        return {
            "n": str(existing["n"]),
            "s": str(existing["s"]),
            "hip": str(existing["hip"]),
            "hp": old_hp,
            "peers": peers[:4],
            "lock": bool(lock_device),
        }
    seed = hashlib.sha256(f"{profile_id}:{secrets.token_hex(8)}".encode("utf-8")).digest()
    with _alloc_lock:
        base_octet = 20 + (seed[0] % 210)
        octet = base_octet
        for step in range(210):
            cand = 20 + ((base_octet - 20 + step) % 210)
            if cand not in _reserved_octets:
                octet = cand
                break
        _reserved_octets.add(octet)
        pref_port = 24120 + (int.from_bytes(seed[1:3], "big") % 750)
        hp = free_local_port(pref_port, exclude=_reserved_ports)
        _reserved_ports.add(hp)
    peers = list(relays) if relays else pick_relays_for_grant("auto")
    return {
        "n": "gs-" + secrets.token_hex(10),
        "s": secrets.token_hex(12),
        "hip": f"10.144.{octet}.1",
        "hp": hp,
        "peers": peers[:4],
        "lock": bool(lock_device),
    }


def _query_rpc_peers(cli_bin: str, rpc_port: int) -> list:
    if not cli_bin or not rpc_port:
        return []
    try:
        r = sp.run(
            [cli_bin, "-p", f"127.0.0.1:{rpc_port}", "-o", "json", "peer"],
            stdin=sp.DEVNULL, capture_output=True, text=True, timeout=2.5, **platform_compat.sp_kwargs(),
        )
        if r.returncode != 0 or not r.stdout.strip():
            return []
        data = json.loads(r.stdout)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def summarize_peers(peers: list) -> dict:
    """Summarize EasyTier peer list into concise human status (P2P / relay + latency + relay count)."""
    if not peers:
        return {"connected": False, "mode": "connecting", "label": "连接中继中…", "latency_ms": None, "clients": 0, "relays_up": 0}
    relays_up = 0
    relay_lat = None
    client_nodes = []
    for p in peers:
        cost = str(p.get("cost") or "").strip().lower()
        if cost == "local":
            continue
        ipv4 = str(p.get("ipv4") or "").split("/", 1)[0].strip()
        hostname = str(p.get("hostname") or "").strip()
        proto = str(p.get("tunnel_proto") or "").strip()
        lat_raw = str(p.get("lat_ms") or "").strip()
        try:
            lat = round(float(lat_raw))
        except ValueError:
            lat = None
        is_public_relay = (not ipv4) and (
            hostname.startswith("PublicServer_")
            or (cost == "p2p" and bool(proto) and not hostname.startswith("gpu-host-"))
        )
        if is_public_relay:
            relays_up += 1
            if lat is not None and lat < 999 and (relay_lat is None or lat < relay_lat):
                relay_lat = lat
        else:
            client_nodes.append({
                "hostname": hostname,
                "ipv4": ipv4,
                "cost": cost,
                "p2p": cost == "p2p",
                "lat_ms": lat,
                "proto": proto,
            })
    if client_nodes:
        best = sorted(client_nodes, key=lambda c: (0 if c["p2p"] else 1, c["lat_ms"] if (c["lat_ms"] is not None and c["lat_ms"] < 999) else 99999))[0]
        eff_lat = best["lat_ms"] if (best["lat_ms"] is not None and best["lat_ms"] < 999) else relay_lat
        lat_s = f" {eff_lat}ms" if eff_lat is not None else ""
        if best["p2p"]:
            lbl = f"P2P直连{lat_s}"
            mode = "p2p"
        else:
            lbl = f"节点中转{lat_s}"
            mode = "relay"
        return {"connected": True, "mode": mode, "label": lbl, "latency_ms": eff_lat, "clients": len(client_nodes), "relays_up": relays_up}
    if relays_up > 0:
        lat_s = f" {relay_lat}ms" if relay_lat is not None else ""
        node_s = f" · {relays_up}节点热备" if relays_up >= 2 else ""
        return {"connected": True, "mode": "standby", "label": f"通道就绪{lat_s}{node_s}（等待接入）", "latency_ms": relay_lat, "clients": 0, "relays_up": relays_up}
    return {"connected": False, "mode": "connecting", "label": "正在接入中转节点…", "latency_ms": None, "clients": 0, "relays_up": 0}


class HostTunnel:
    """Manages one isolated rootless EasyTier --no-tun instance for a single active lease."""

    def __init__(self, room_cfg: dict, unit: str):
        self.room = dict(room_cfg)
        self.unit = unit
        self.core_bin, self.cli_bin = ensure_easytier_installed(allow_download=True)
        self.listen_port = free_local_port(check_udp=True)
        self.rpc_port = free_local_port(exclude={self.listen_port})
        self.proc = None
        self._lock = threading.Lock()
        self._last_stats = {"connected": False, "mode": "starting", "label": "启动 EasyTier 通道…", "latency_ms": None, "clients": 0, "relays_up": 0}
        self._last_stats_ts = 0.0

    def start(self):
        rn = str(self.room.get("n") or "").strip()
        rs = str(self.room.get("s") or "").strip()
        if not ROOM_NAME_RE.fullmatch(rn) or not ROOM_SECRET_RE.fullmatch(rs):
            raise ValueError("EasyTier 房间凭据无效。")
        mid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"gpushare:host:{rn}"))
        cmd = [
            self.core_bin,
            "--no-tun",
            "--use-smoltcp",
            f"--machine-id={mid}",
            f"--network-name={rn}",
            f"--network-secret={rs}",
            "--ipv4", f"{self.room['hip']}/24",
            "--tcp-whitelist", str(int(self.room["hp"])),
            "--udp-whitelist", "0",
            "--disable-relay-data", "true",
            "--latency-first", "true",
            "--listeners", f"tcp://0.0.0.0:{self.listen_port}", f"udp://0.0.0.0:{self.listen_port}",
            "--rpc-portal", f"127.0.0.1:{self.rpc_port}",
            "--rpc-portal-whitelist", "127.0.0.1/32",
            f"--hostname=gpu-host-{self.unit[-6:]}",
        ]
        for peer_url in self.room.get("peers") or []:
            cmd.extend(["-p", validate_relay_url(str(peer_url))])
        self.proc = sp.Popen(
            cmd,
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            **platform_compat.sp_kwargs(),
        )
        # Verify process didn't crash immediately on startup
        time.sleep(0.35)
        if self.proc.poll() is not None:
            raise RuntimeError(f"EasyTier 通道启动失败（退出码 {self.proc.returncode}），请检查组件完整性。")

    def restart(self):
        self.stop()
        self.listen_port = free_local_port(check_udp=True)
        self.rpc_port = free_local_port(exclude={self.listen_port})
        with self._lock:
            self._last_stats_ts = 0.0
        self.start()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def invalidate_stats(self) -> None:
        with self._lock:
            self._last_stats_ts = 0.0

    def query_stats(self, max_age: float = 4.0) -> dict:
        with self._lock:
            now = time.monotonic()
            if (now - self._last_stats_ts) < max_age:
                return dict(self._last_stats)
        if not self.alive():
            return {"connected": False, "mode": "stopped", "label": "通道已停止", "latency_ms": None, "clients": 0, "relays_up": 0}
        peers = _query_rpc_peers(self.cli_bin, self.rpc_port)
        st = summarize_peers(peers)
        with self._lock:
            self._last_stats = st
            self._last_stats_ts = time.monotonic()
            return dict(st)

    def stop(self):
        p = self.proc
        self.proc = None
        if p is None:
            return
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2.5)
                except sp.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=1.5)
        except Exception:
            pass


# ---------------- Borrower-Side Persistent Client Tunnel ----------------

def _is_easytier_pid(pid: int) -> bool:
    """Return True only if pid is alive AND its process image is easytier-core (guards against OS PID reuse)."""
    if not pid or pid <= 0:
        return False
    if platform_compat.IS_WINDOWS:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
                return False
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(len(buf))
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return "easytier-core" in Path(buf.value).name.lower()
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    try:
        cmd_raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
        return b"easytier-core" in cmd_raw.lower()
    except OSError:
        return False


def _pid_alive(pid: int) -> bool:
    return _is_easytier_pid(pid)


def _kill_pid(pid: int) -> None:
    if not pid or pid <= 0 or not _is_easytier_pid(pid):
        return
    if platform_compat.IS_WINDOWS:
        sp.run(["taskkill.exe", "/PID", str(int(pid)), "/F"], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, **platform_compat.sp_kwargs())
    else:
        try:
            os.kill(int(pid), 15)
        except OSError:
            return
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            if not _is_easytier_pid(pid):
                return
            time.sleep(0.08)
        if _is_easytier_pid(pid):
            try:
                os.kill(int(pid), 9)
            except OSError:
                pass


def _port_in_use(port: int) -> bool:
    """Zero-SYN check whether 127.0.0.1:<port> is bound, avoiding bogus TCP probes through EasyTier."""
    try:
        p = int(port)
        if not (1 <= p <= 65535):
            return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", p))
            return False
    except OSError:
        return True


def _client_link_dir(alias: str) -> Path:
    return _ssh_links_dir() / validate_alias(alias)


def load_client_et_config(alias: str) -> dict:
    p = _client_link_dir(alias) / "easytier.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def _derive_client_vip(host_vip: str, dev_id: str, room_name: str) -> str:
    parts = str(host_vip or "").strip().split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        h = hashlib.sha256(f"{dev_id}:{room_name}".encode("utf-8")).digest()
        last = 2 + (int.from_bytes(h[:2], "big") % 252)  # .2 .. .253
        if str(last) == parts[3]:
            last = 2 if last != 2 else 3
        return f"{parts[0]}.{parts[1]}.{parts[2]}.{last}/24"
    return ""


def ensure_client_tunnel(alias: str, *, wait_ready: float = 12.0, force_restart: bool = False) -> dict:
    """Start (or reuse) the detached rootless EasyTier client tunnel for an imported alias."""
    alias = validate_alias(alias)
    link_dir = _client_link_dir(alias)
    cfg = load_client_et_config(alias)
    if not cfg or not cfg.get("room_name"):
        raise RuntimeError(f"找不到 {alias} 的 EasyTier 配置，请重新导入连接码。")
    rn = str(cfg.get("room_name") or "").strip()
    rs = str(cfg.get("room_secret") or "").strip()
    hip = str(cfg.get("host_vip") or "").strip()
    hp = int(cfg.get("host_port") or 0)
    peers = [validate_relay_url(str(u)) for u in (cfg.get("peers") or []) if str(u).strip()][:4]
    if not ROOM_NAME_RE.fullmatch(rn) or not ROOM_SECRET_RE.fullmatch(rs) or not (1 <= hp <= 65535) or not peers:
        raise RuntimeError(f"{alias} 的 EasyTier 通道参数无效，请重新导入连接码。")

    state_file = link_dir / "tunnel.json"
    lock_file = link_dir / "tunnel.lock"
    platform_compat.ensure_private_dir(link_dir)

    # Acquire per-alias lock so concurrent VS Code Remote-SSH opens don't race
    lf = lock_file.open("a+b")
    locked = False
    deadline = time.monotonic() + 20.0
    try:
        while time.monotonic() < deadline:
            try:
                platform_compat.lock_file_nonblocking(lf)
                locked = True
                break
            except OSError:
                time.sleep(0.12)
        if not locked:
            if state_file.is_file():
                try:
                    st = json.loads(state_file.read_text(encoding="utf-8-sig"))
                    if _pid_alive(int(st.get("pid") or 0)) and _port_in_use(int(st.get("local_port") or 0)):
                        return st
                except Exception:
                    pass
            raise RuntimeError("另一个 SSH 连接正在初始化 EasyTier 隧道，请稍后重试。")

        if state_file.is_file():
            try:
                st = json.loads(state_file.read_text(encoding="utf-8-sig"))
                if not force_restart and _pid_alive(int(st.get("pid") or 0)) and _port_in_use(int(st.get("local_port") or 0)):
                    return st
            except Exception:
                pass
            # Stale or forced-restart process cleanup
            try:
                st = json.loads(state_file.read_text(encoding="utf-8-sig"))
                if _pid_alive(int(st.get("pid") or 0)):
                    _kill_pid(int(st.get("pid")))
            except Exception:
                pass
            state_file.unlink(missing_ok=True)

        core_bin = str(cfg.get("core_bin") or "")
        cli_bin = str(cfg.get("cli_bin") or "")
        if not core_bin or not Path(core_bin).is_file():
            core_bin, cli_bin = ensure_easytier_installed(allow_download=True)

        local_port = free_local_port(int(cfg.get("local_port") or 0))
        rpc_port = free_local_port(exclude={local_port})
        lport = free_local_port(exclude={local_port, rpc_port}, check_udp=True)
        dev_id = get_or_create_device_id()
        mid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"gpushare:client:{dev_id}:{rn}"))
        client_vip = _derive_client_vip(hip, dev_id, rn)
        cmd = [
            core_bin,
            "--no-tun",
            "--use-smoltcp",
            f"--machine-id={mid}",
            f"--network-name={rn}",
            f"--network-secret={rs}",
        ]
        if client_vip:
            cmd.extend(["--ipv4", client_vip])
        else:
            cmd.extend(["--dhcp", "true"])
        cmd.extend([
            "--disable-relay-data", "true",
            "--latency-first", "true",
            "--listeners", f"tcp://0.0.0.0:{lport}", f"udp://0.0.0.0:{lport}",
            "--rpc-portal", f"127.0.0.1:{rpc_port}",
            "--rpc-portal-whitelist", "127.0.0.1/32",
            "--port-forward", f"tcp://127.0.0.1:{local_port}/{hip}:{hp}",
            f"--hostname={local_device_name()}",
        ])
        for peer_url in peers:
            cmd.extend(["-p", peer_url])

        kw = {}
        if platform_compat.IS_WINDOWS:
            DETACHED = 0x00000008
            NEW_GROUP = 0x00000200
            kw["creationflags"] = platform_compat.HIDDEN | DETACHED | NEW_GROUP
            kw["close_fds"] = True
        else:
            kw["start_new_session"] = True
            kw["close_fds"] = True

        proc = sp.Popen(cmd, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, **kw)
        st = {
            "pid": proc.pid,
            "local_port": local_port,
            "rpc_port": rpc_port,
            "core_bin": core_bin,
            "cli_bin": cli_bin,
            "started": time.time(),
        }
        platform_compat.write_private_file(state_file, json.dumps(st, indent=2).encode("utf-8"))

        # Wait for local port-forward listener + peer discovery (host virtual IP visible in peer table if cli available)
        t_end = time.monotonic() + max(2.0, wait_ready)
        port_up = False
        while time.monotonic() < t_end:
            if not _pid_alive(proc.pid):
                state_file.unlink(missing_ok=True)
                raise RuntimeError("EasyTier 客户端隧道意外退出，请检查网络或重新导入连接码。")
            if not port_up:
                port_up = _port_in_use(local_port)
            if port_up:
                if cli_bin and Path(cli_bin).is_file():
                    peers_live = _query_rpc_peers(cli_bin, rpc_port)
                    if any(str(p.get("ipv4") or "").split("/", 1)[0].strip() == hip for p in peers_live):
                        break
                else:
                    time.sleep(1.5)
                    break
            time.sleep(0.35)
        return st
    finally:
        if locked:
            try:
                if platform_compat.IS_WINDOWS:
                    import msvcrt
                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lf.close()


def stop_client_tunnel(alias: str) -> bool:
    state_file = _client_link_dir(alias) / "tunnel.json"
    if not state_file.is_file():
        return False
    stopped = False
    try:
        st = json.loads(state_file.read_text(encoding="utf-8-sig"))
        pid = int(st.get("pid") or 0)
        if _pid_alive(pid):
            _kill_pid(pid)
            stopped = True
    except Exception:
        pass
    state_file.unlink(missing_ok=True)
    return stopped


def client_tunnel_status(alias: str) -> dict:
    cfg = load_client_et_config(alias)
    if not cfg:
        return {"running": False, "label": "未配置", "mode": "none", "relays_up": 0}
    state_file = _client_link_dir(alias) / "tunnel.json"
    if not state_file.is_file():
        return {"running": False, "label": "待连接（SSH 自动拉起）", "mode": "idle", "relays_up": 0}
    try:
        st = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except Exception:
        return {"running": False, "label": "待连接", "mode": "idle", "relays_up": 0}
    pid = int(st.get("pid") or 0)
    if not _pid_alive(pid):
        state_file.unlink(missing_ok=True)
        return {"running": False, "label": "待连接（SSH 自动拉起）", "mode": "idle", "relays_up": 0}
    cli_bin = str(st.get("cli_bin") or "")
    rpc_port = int(st.get("rpc_port") or 0)
    peers = _query_rpc_peers(cli_bin, rpc_port)
    info = summarize_peers(peers)
    return {
        "running": True,
        "pid": pid,
        "local_port": st.get("local_port"),
        "mode": info["mode"],
        "label": info["label"] if info["clients"] > 0 else "隧道在线（等待主机响应）",
        "latency_ms": info["latency_ms"],
        "relays_up": info.get("relays_up", 0),
    }
