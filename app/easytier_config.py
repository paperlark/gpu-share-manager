"""EasyTier status and preferences, independent of the tunnel and downloader."""
from functools import lru_cache
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import sys
import urllib.parse

import hosts_store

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

RELAY_URL_RE = re.compile(r"^(tcp|udp|ws|wss|quic|wg)://([A-Za-z0-9.\-\[\]:]+)(?:/[^\s\"'`<>|;&$]*)?$")


# ---------------- Platform & Binary Discovery ----------------

def current_platform_key(*, for_display=False):
    os_key = "windows" if os.name == "nt" else ("linux" if sys.platform.startswith("linux") else "")
    # On Windows platform.machine() can start WMI on the first UI poll. Use
    # Python's WOW64-aware fallback for display only. Recheck before installing.
    mach = ""
    if for_display and os.name == "nt":
        mach = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE")
    if not mach:
        import platform
        mach = platform.machine()
    mach = (mach or "").lower()
    if mach in ("amd64", "x86_64", "x64"):
        arch = "x86_64"
    elif mach in ("aarch64", "arm64"):
        arch = "aarch64"
    else:
        arch = mach
    return (os_key, arch)


def _binary_names():
    if os.name == "nt":
        return "easytier-core.exe", "easytier-cli.exe"
    return "easytier-core", "easytier-cli"


def _system_binaries(core_name, cli_name):
    def find(name, base):
        return shutil.which(name) or (shutil.which(base) if name != base else "")

    core = find(core_name, "easytier-core")
    if core:
        return core, find(cli_name, "easytier-cli") or "", "system"
    return "", "", ""


def _search_path_state():
    # Windows which() checks every PATHEXT suffix for every PATH directory.
    # A single directory stat detects installs/removals between UI polls.
    path = os.get_exec_path()
    stamps = []
    for folder in dict.fromkeys([".", *path]):
        try:
            stamps.append(os.stat(folder.strip('"')).st_mtime_ns)
        except OSError:
            stamps.append(None)
    return (os.getcwd(), tuple(path), os.environ.get("PATHEXT"),
            os.environ.get("NoDefaultCurrentDirectoryInExePath"), tuple(stamps))


@lru_cache(maxsize=1)
def _status_binaries(core_name, cli_name, path_state):
    return _system_binaries(core_name, cli_name)


def find_easytier_binaries(*, for_display=False) -> tuple:
    """Return (core_path, cli_path, source_tag) or ('', '', '') if not installed."""
    core_name, cli_name = _binary_names()
    candidates = [
        (hosts_store.APP_DIR / "easytier", "bundled"),
        (hosts_store.data_dir() / "easytier", "data"),
    ]
    for folder, tag in candidates:
        core = folder / core_name
        if core.is_file():
            cli = folder / cli_name
            return str(core), (str(cli) if cli.is_file() else ""), tag
    if for_display and os.name == "nt":
        status = _status_binaries(core_name, cli_name, _search_path_state())
        if all(not path or os.path.isfile(path) for path in status[:2]):
            return status
        _status_binaries.cache_clear()
    return _system_binaries(core_name, cli_name)


def easytier_status() -> dict:
    core, cli, src = find_easytier_binaries(for_display=True)
    cfg = load_config()
    pkey = current_platform_key(for_display=True)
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
    import secrets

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
