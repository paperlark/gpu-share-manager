"""Scan OpenSSH, VS Code/Cursor/Windsurf (including portable installs on any drive),
Windows Terminal, PuTTY/KiTTY, Xshell, MobaXterm, Tabby, and read-only probe remote GPUs."""
import configparser
import glob
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import subprocess as sp
import urllib.parse

from hosts_store import (
    SSH_HOST_RE,
    load_hosts,
    next_free_port,
    portable_ssh_config,
    refreshed_gpu_pool,
    resolve_ssh_config_path,
    sanitize_alias,
    store_ssh_config_path,
)
import platform_compat
from gateway.start_lease import gpu_inventory

HIDDEN = platform_compat.HIDDEN

REMOTE_PROBE_SCRIPT = inspect.getsource(gpu_inventory) + r"""
import json, os, pwd, shutil, socket, subprocess as sp, sys
from pathlib import Path

def short_name(name):
    s = (name or "").strip()
    for token in ("RTX 5090", "RTX 5080", "RTX 4090", "RTX 4080", "RTX 3090", "RTX 3080",
                  "H200", "H100", "H800", "H20", "A100", "A800", "A6000", "A5000", "A40",
                  "L40S", "L40", "L4", "V100", "T4", "P100"):
        if token in s:
            return token
    for prefix in ("NVIDIA GeForce ", "NVIDIA Tesla ", "NVIDIA "):
        if s.startswith(prefix):
            s = s[len(prefix):]
    return s.split("-")[0].strip()[:32]

def parse_mib(text):
    if not text:
        return 0
    parts = text.strip().split()
    try:
        return int(round(float(parts[0])))
    except (TypeError, ValueError):
        return 0

def main():
    uid = os.getuid()
    user = pwd.getpwuid(uid).pw_name
    home = str(Path.home().resolve())
    runtime_str = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    runtime_ok = Path(runtime_str) == Path("/run/user") / str(uid) and Path(runtime_str).is_dir()
    warnings = []
    if uid == 0:
        warnings.append("不建议使用 root 账号")
    if sys.version_info < (3, 10):
        warnings.append("目标 Python 低于 3.10")
    if not runtime_ok:
        warnings.append("缺少用户运行目录 XDG_RUNTIME_DIR (/run/user/<uid>)")
    for p in ("/usr/sbin/sshd", "/usr/bin/bwrap"):
        if not Path(p).exists():
            warnings.append("缺少 " + p)
    if not any(Path(p).is_file() for p in ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", "/usr/lib/ssh/sftp-server")):
        warnings.append("缺少 OpenSSH sftp-server")
    for exe in ("systemd-run", "systemctl", "journalctl", "ssh-keygen", "nvidia-smi"):
        if not shutil.which(exe):
            warnings.append("缺少命令 " + exe)
    if sp.run(["systemctl", "--user", "show", "--property=Version", "--value"],
              stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5).returncode != 0:
        warnings.append("用户级 systemd (systemctl --user) 不可用")
    if not all(Path("/dev/nvidia" + x).is_char_device() for x in ("ctl", "-uvm")):
        if Path("/dev/dxg").is_char_device():
            warnings.append("检测到 WSL2 显卡透传 (/dev/dxg)：支持目录与进程隔离，多卡场景仅支持 CUDA_VISIBLE_DEVICES 软隔离")
        else:
            warnings.append("GPU 控制设备 (/dev/nvidiactl / nvidia-uvm) 不可用")

    inventory = []
    if shutil.which("nvidia-smi"):
        try:
            for minor, full_name, memory in gpu_inventory(timeout=8):
                inventory.append({
                    "index": minor,
                    "name": full_name,
                    "short": short_name(full_name),
                    "mem_mib": parse_mib(memory),
                })
        except sp.TimeoutExpired:
            raise RuntimeError("组机 nvidia-smi 读取显卡信息超时，请检查显卡驱动和负载。")
        except Exception as exc:
            warnings.append("nvidia-smi 读取失败: " + str(exc)[:120])

    shorts = list(dict.fromkeys(g["short"] for g in inventory if g.get("short")))
    gpu_model = shorts[0] if len(shorts) == 1 else (" / ".join(shorts[:2]) if shorts else "")

    monitor_dir = ""
    cand = Path(home) / "gpu-monitor" / "report.html"
    try:
        if cand.is_file():
            monitor_dir = str(cand.parent)
    except OSError:
        pass

    print(json.dumps({
        "user": user,
        "home": home,
        "hostname": socket.gethostname(),
        "gpu_count": len(inventory),
        "gpu_model": gpu_model,
        "gpu_inventory": [{"index": g["index"], "name": g["name"], "mem_mib": g["mem_mib"]} for g in inventory],
        "monitor_dir": monitor_dir,
        "warnings": warnings,
    }, ensure_ascii=True))

try:
    main()
except Exception as exc:
    print(json.dumps({"error": str(exc)[:240]}, ensure_ascii=True))
"""


def _strip_jsonc(text: str) -> str:
    out = []
    i, n = 0, len(text)
    in_str = False
    esc = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "/":
                i += 2
                while i < n and text[i] not in ("\r", "\n"):
                    i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
            else:
                out.append(ch)
                i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _expand_path(raw: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw.strip().strip('"').strip("'")))
    return Path(expanded)


def _editor_settings_candidates() -> list:
    """Discover VS Code / Cursor / Windsurf / Trae / Antigravity / VSCodium settings.json
    across %APPDATA%, PATH, Windows Registry, and portable installs on all drives."""
    found = []
    seen = set()

    def add(label: str, path: Path):
        try:
            r = path.resolve()
        except OSError:
            return
        if not r.is_file():
            return
        k = str(r).lower()
        if k not in seen:
            seen.add(k)
            found.append((label, r))

    appdata = os.environ.get("APPDATA", "")
    if appdata:
        for label, sub in [
            ("VS Code", "Code/User/settings.json"),
            ("VS Code Insiders", "Code - Insiders/User/settings.json"),
            ("VSCodium", "VSCodium/User/settings.json"),
            ("Cursor", "Cursor/User/settings.json"),
            ("Windsurf", "Windsurf/User/settings.json"),
            ("Trae", "Trae/User/settings.json"),
            ("Antigravity", "Antigravity/User/settings.json"),
        ]:
            add(label, Path(appdata) / sub)

    if not platform_compat.IS_WINDOWS:
        xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        for label, sub in [
            ("VS Code", "Code/User/settings.json"),
            ("VS Code Insiders", "Code - Insiders/User/settings.json"),
            ("VSCodium", "VSCodium/User/settings.json"),
            ("Cursor", "Cursor/User/settings.json"),
            ("Windsurf", "Windsurf/User/settings.json"),
            ("Antigravity", "Antigravity/User/settings.json"),
        ]:
            add(label, xdg_cfg / sub)

    # Check PATH for portable/custom-drive editor installs (e.g. D:\VSCode\bin\code.cmd)
    editor_bins = {
        "code.cmd": "VS Code 便携版", "code.exe": "VS Code 便携版",
        "code-insiders.cmd": "VS Code Insiders 便携版",
        "cursor.cmd": "Cursor 便携版", "cursor.exe": "Cursor 便携版",
        "windsurf.cmd": "Windsurf 便携版",
        "codium.cmd": "VSCodium 便携版",
    }
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        p = Path(entry)
        for exe, label in editor_bins.items():
            if (p / exe).is_file():
                for base in (p, p.parent):
                    add(label, base / "data" / "user-data" / "User" / "settings.json")

    # Check Windows Registry for editor install locations across any drive
    if os.name == "nt":
        try:
            import winreg
            roots = [
                (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            ]
            for hkey, sub in roots:
                try:
                    with winreg.OpenKey(hkey, sub) as k:
                        count = winreg.QueryInfoKey(k)[0]
                        for i in range(count):
                            try:
                                sname = winreg.EnumKey(k, i)
                                with winreg.OpenKey(k, sname) as sk:
                                    dname, _ = winreg.QueryValueEx(sk, "DisplayName")
                                    low = str(dname).lower()
                                    if not any(tok in low for tok in ("visual studio code", "cursor", "windsurf", "vscodium", "trae")):
                                        continue
                                    loc, _ = winreg.QueryValueEx(sk, "InstallLocation")
                                    if loc:
                                        add(str(dname)[:24], Path(str(loc)) / "data" / "user-data" / "User" / "settings.json")
                            except OSError:
                                continue
                except OSError:
                    continue
        except ImportError:
            pass

    # Shallow check (top-level & 1 subfolder) on fixed drives for portable VS Code/Cursor folders
    if os.name == "nt":
        import ctypes
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for idx in range(26):
            if not (bitmask & (1 << idx)):
                continue
            drive = f"{chr(65 + idx)}:\\"
            if ctypes.windll.kernel32.GetDriveTypeW(drive) != 3:  # DRIVE_FIXED
                continue
            droot = Path(drive)
            for container in (droot, droot / "Program Files", droot / "Program Files (x86)",
                              droot / "Software", droot / "Tools", droot / "Apps", droot / "Dev"):
                if not container.is_dir():
                    continue
                try:
                    for child in container.iterdir():
                        if not child.is_dir():
                            continue
                        low = child.name.lower()
                        if any(tok in low for tok in ("vscode", "vs code", "code", "cursor", "windsurf", "vscodium")):
                            cand = child / "data" / "user-data" / "User" / "settings.json"
                            if cand.is_file():
                                add(f"{child.name} ({drive[0]}:)", cand)
                except OSError:
                    continue

    return found


def _split_directive(line: str):
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None, ""
    m = re.match(r"^([A-Za-z0-9_]+)(?:\s*=\s*|\s+)(.*)$", stripped)
    if not m:
        return None, ""
    return m.group(1).lower(), m.group(2).strip()


def _tokenize(value: str) -> list:
    try:
        return shlex.split(value, posix=True)
    except ValueError:
        return value.split()


def _parse_ssh_file(path: Path, source: str, explicit_config: str, visited: set, records: list):
    try:
        resolved = path.resolve()
    except OSError:
        return
    rkey = str(resolved).lower()
    if rkey in visited or not resolved.is_file():
        return
    visited.add(rkey)

    ssh_dir = Path.home() / ".ssh"
    current = []
    try:
        lines = resolved.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return

    for line in lines:
        key, val = _split_directive(line)
        if not key:
            continue
        if key == "include":
            for pattern in _tokenize(val):
                pat_path = _expand_path(pattern)
                if not pat_path.is_absolute():
                    pat_path = ssh_dir / pat_path
                for match in sorted(glob.glob(str(pat_path))):
                    mp = Path(match)
                    if mp.is_file():
                        _parse_ssh_file(mp, f"{source} -> {mp.name}", explicit_config, visited, records)
            continue
        if key == "match":
            current = []
            continue
        if key == "host":
            current = []
            for tok in _tokenize(val):
                if any(ch in tok for ch in ("*", "?", "!")) or not SSH_HOST_RE.fullmatch(tok):
                    continue
                rec = {
                    "ssh_host": tok,
                    "hostname": "",
                    "ssh_port": "22",
                    "user": "",
                    "identity_file": "",
                    "host_key_alias": "",
                    "proxy_jump": "",
                    "source": source,
                    "ssh_config": explicit_config,
                    "needs_import": False,
                }
                records.append(rec)
                current.append(rec)
            continue
        if not current:
            continue
        for rec in current:
            if key == "hostname" and not rec["hostname"]:
                rec["hostname"] = val.strip('"')
            elif key == "port" and rec["ssh_port"] == "22":
                rec["ssh_port"] = val.strip('"')
            elif key == "user" and not rec["user"]:
                rec["user"] = val.strip('"')
            elif key == "identityfile" and not rec["identity_file"]:
                rec["identity_file"] = val.strip('"')
            elif key == "hostkeyalias" and not rec["host_key_alias"]:
                rec["host_key_alias"] = val.strip('"')
            elif key == "proxyjump" and not rec["proxy_jump"]:
                rec["proxy_jump"] = val.strip('"')


def _scan_putty_like(records: list, sources: list):
    if os.name != "nt":
        return
    try:
        import winreg
    except ImportError:
        return
    for client_name, reg_path in [
        ("PuTTY", r"Software\SimonTatham\PuTTY\Sessions"),
        ("KiTTY", r"Software\9bis.com\KiTTY\Sessions"),
    ]:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as k:
                count = winreg.QueryInfoKey(k)[0]
                added_any = False
                for i in range(count):
                    sname = winreg.EnumKey(k, i)
                    if sname.lower() == "default%20settings":
                        continue
                    try:
                        with winreg.OpenKey(k, sname) as sk:
                            host = ""
                            user = ""
                            port = 22
                            try:
                                host = str(winreg.QueryValueEx(sk, "HostName")[0] or "").strip()
                            except OSError:
                                pass
                            if not host:
                                continue
                            if "@" in host:
                                user, host = host.split("@", 1)
                            try:
                                u2 = str(winreg.QueryValueEx(sk, "UserName")[0] or "").strip()
                                if u2 and not user:
                                    user = u2
                            except OSError:
                                pass
                            try:
                                port = int(winreg.QueryValueEx(sk, "PortNumber")[0] or 22)
                            except (OSError, ValueError):
                                port = 22
                            alias = re.sub(r"[^A-Za-z0-9._-]+", "-", urllib.parse.unquote(sname)).strip(".-_") or "putty-host"
                            if not alias[0].isalnum():
                                alias = "p-" + alias
                            records.append({
                                "ssh_host": alias[:32],
                                "hostname": host,
                                "ssh_port": str(port),
                                "user": user,
                                "identity_file": "",
                                "host_key_alias": "",
                                "proxy_jump": "",
                                "source": f"{client_name} 会话",
                                "ssh_config": "",
                                "needs_import": True,
                            })
                            added_any = True
                    except OSError:
                        continue
                if added_any:
                    sources.append({"path": f"HKCU\\{reg_path}", "label": f"{client_name} 会话"})
        except OSError:
            continue


def _scan_xshell(records: list, sources: list):
    bases = [
        Path.home() / "Documents" / "NetSarang Computer",
        Path(os.environ.get("APPDATA", "")) / "NetSarang Computer",
    ]
    found_files = []
    for base in bases:
        if base.is_dir():
            try:
                found_files.extend(base.rglob("*.xsh"))
            except OSError:
                continue
    if not found_files:
        return
    added = 0
    for f in found_files[:80]:
        try:
            cp = configparser.ConfigParser(interpolation=None)
            cp.read_string(f.read_text(encoding="utf-16" if f.read_bytes().startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig", errors="replace"))
            host = cp.get("CONNECTION", "Host", fallback="").strip()
            if not host:
                continue
            port = cp.get("CONNECTION", "Port", fallback="22").strip() or "22"
            user = cp.get("CONNECTION:AUTHENTICATION", "UserName", fallback="").strip()
            alias = re.sub(r"[^A-Za-z0-9._-]+", "-", f.stem).strip(".-_") or "xshell-host"
            if not alias[0].isalnum():
                alias = "x-" + alias
            records.append({
                "ssh_host": alias[:32],
                "hostname": host,
                "ssh_port": port,
                "user": user,
                "identity_file": "",
                "host_key_alias": "",
                "proxy_jump": "",
                "source": "Xshell 会话",
                "ssh_config": "",
                "needs_import": True,
            })
            added += 1
        except Exception:
            continue
    if added:
        sources.append({"path": str(found_files[0].parent), "label": f"Xshell ({added})"})


def _scan_mobaxterm(records: list, sources: list):
    for p in (
        Path.home() / "Documents" / "MobaXterm" / "MobaXterm.ini",
        Path(os.environ.get("APPDATA", "")) / "MobaXterm" / "MobaXterm.ini",
    ):
        if not p.is_file():
            continue
        added = 0
        try:
            in_bm = False
            for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                s = line.strip()
                if s.startswith("["):
                    in_bm = s.lower().startswith("[bookmarks")
                    continue
                if not in_bm or "=" not in s:
                    continue
                name, val = s.split("=", 1)
                # MobaXterm SSH session format: #109#0%host%port%user%...
                if "#109#0%" not in val:
                    continue
                parts = val.split("#109#0%", 1)[1].split("%")
                if len(parts) < 3 or not parts[0].strip():
                    continue
                host, port, user = parts[0].strip(), (parts[1].strip() or "22"), parts[2].strip()
                alias = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip(".-_") or "moba-host"
                if not alias[0].isalnum():
                    alias = "m-" + alias
                records.append({
                    "ssh_host": alias[:32],
                    "hostname": host,
                    "ssh_port": port,
                    "user": user,
                    "identity_file": "",
                    "host_key_alias": "",
                    "proxy_jump": "",
                    "source": "MobaXterm 书签",
                    "ssh_config": "",
                    "needs_import": True,
                })
                added += 1
        except OSError:
            continue
        if added:
            sources.append({"path": str(p), "label": f"MobaXterm ({added})"})


def _scan_windows_terminal(records: list, sources: list, known_ssh_aliases: set):
    localapp = os.environ.get("LOCALAPPDATA", "")
    if not localapp:
        return
    cands = [Path(localapp) / "Microsoft" / "Windows Terminal" / "settings.json"]
    pkg_dir = Path(localapp) / "Packages"
    if pkg_dir.is_dir():
        try:
            for d in pkg_dir.glob("Microsoft.WindowsTerminal*"):
                cands.append(d / "LocalState" / "settings.json")
        except OSError:
            pass
    for p in cands:
        if not p.is_file():
            continue
        added = 0
        try:
            data = json.loads(_strip_jsonc(p.read_text(encoding="utf-8-sig", errors="replace")))
            plist = data.get("profiles", {})
            items = plist.get("list", []) if isinstance(plist, dict) else (plist if isinstance(plist, list) else [])
            for prof in items:
                if not isinstance(prof, dict):
                    continue
                cmd = str(prof.get("commandline") or "").strip()
                if not cmd or "ssh" not in cmd.lower():
                    continue
                toks = _tokenize(cmd)
                if not toks or Path(toks[0]).stem.lower() != "ssh":
                    continue
                # Extract simple ssh [-p port] [user@]host
                port = "22"
                target = ""
                i = 1
                while i < len(toks):
                    t = toks[i]
                    if t in ("-p", "-i", "-F", "-l", "-J", "-o") and i + 1 < len(toks):
                        if t == "-p":
                            port = toks[i + 1]
                        i += 2
                        continue
                    if t.startswith("-"):
                        i += 1
                        continue
                    target = t
                    break
                if not target:
                    continue
                if "@" in target:
                    user, host = target.split("@", 1)
                    alias = re.sub(r"[^A-Za-z0-9._-]+", "-", str(prof.get("name") or host)).strip(".-_") or "wt-host"
                    if not alias[0].isalnum():
                        alias = "w-" + alias
                    records.append({
                        "ssh_host": alias[:32],
                        "hostname": host,
                        "ssh_port": port,
                        "user": user,
                        "identity_file": "",
                        "host_key_alias": "",
                        "proxy_jump": "",
                        "source": "Windows Terminal",
                        "ssh_config": "",
                        "needs_import": True,
                    })
                    added += 1
                elif SSH_HOST_RE.fullmatch(target) and target not in known_ssh_aliases:
                    records.append({
                        "ssh_host": target,
                        "hostname": "",
                        "ssh_port": port,
                        "user": "",
                        "identity_file": "",
                        "host_key_alias": "",
                        "proxy_jump": "",
                        "source": "Windows Terminal",
                        "ssh_config": "",
                        "needs_import": False,
                    })
                    added += 1
        except Exception:
            continue
        if added:
            sources.append({"path": str(p), "label": f"Windows Terminal ({added})"})


def _scan_tabby(records: list, sources: list):
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return
    p = Path(appdata) / "tabby" / "config.yaml"
    if not p.is_file():
        return
    try:
        text = p.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return
    # Lightweight YAML block scan for type: ssh profiles
    blocks = re.split(r"\n(?=\s*-\s+)", text)
    added = 0
    for blk in blocks:
        if not re.search(r"\btype\s*:\s*ssh\b", blk):
            continue
        hm = re.search(r"\bhost\s*:\s*['\"]?([^\s'\"#]+)", blk)
        if not hm:
            continue
        nm = re.search(r"\bname\s*:\s*['\"]?([^\r\n'\"#]+)", blk)
        um = re.search(r"\buser\s*:\s*['\"]?([^\s'\"#]+)", blk)
        pm = re.search(r"\bport\s*:\s*(\d+)", blk)
        host = hm.group(1).strip()
        raw_name = (nm.group(1).strip() if nm else host)
        alias = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_name).strip(".-_") or "tabby-host"
        if not alias[0].isalnum():
            alias = "t-" + alias
        records.append({
            "ssh_host": alias[:32],
            "hostname": host,
            "ssh_port": pm.group(1) if pm else "22",
            "user": um.group(1).strip() if um else "",
            "identity_file": "",
            "host_key_alias": "",
            "proxy_jump": "",
            "source": "Tabby 配置",
            "ssh_config": "",
            "needs_import": True,
        })
        added += 1
    if added:
        sources.append({"path": str(p), "label": f"Tabby ({added})"})


def scan_ssh_configs(extra_files=None) -> dict:
    sources = []
    seen_cfg = set()
    ssh_files = []
    default_cfg = (Path.home() / ".ssh" / "config").resolve()
    portable_cfg = portable_ssh_config().resolve()

    def add_ssh_file(path: Path, label: str, explicit: bool):
        try:
            r = path.resolve()
        except OSError:
            return
        if not r.is_file():
            return
        k = str(r).lower()
        if k in seen_cfg:
            return
        seen_cfg.add(k)
        is_default = k == str(default_cfg).lower()
        explicit_str = "" if (is_default or not explicit) else store_ssh_config_path(str(r))
        ssh_files.append((r, label, explicit_str))
        sources.append({"path": str(r), "label": label})

    if default_cfg.is_file():
        add_ssh_file(default_cfg, "~/.ssh/config", False)
    if portable_cfg.is_file():
        add_ssh_file(portable_cfg, "便携配置 (data/ssh_config)", True)

    # Extra files in ~/.ssh/config.d or conf.d
    for sub in ("config.d", "conf.d"):
        sub_dir = Path.home() / ".ssh" / sub
        if sub_dir.is_dir():
            for f in sorted(sub_dir.iterdir()):
                if f.is_file():
                    add_ssh_file(f, f"~/.ssh/{sub}/{f.name}", False)

    # VS Code / Cursor / Windsurf / Trae / Portable installs across drives
    vscode_platforms = {}
    for label, spath in _editor_settings_candidates():
        try:
            data = json.loads(_strip_jsonc(spath.read_text(encoding="utf-8-sig", errors="replace")))
        except Exception:
            continue
        custom = data.get("remote.SSH.configFile")
        if isinstance(custom, str) and custom.strip():
            add_ssh_file(_expand_path(custom), f"{label} SSH 配置", True)
        plats = data.get("remote.SSH.remotePlatform")
        if isinstance(plats, dict):
            for host_k, plat_v in plats.items():
                if isinstance(host_k, str) and SSH_HOST_RE.fullmatch(host_k):
                    vscode_platforms[host_k] = (label, str(plat_v or ""))

    for ef in extra_files or []:
        if ef:
            p = _expand_path(str(ef))
            add_ssh_file(p, f"自定义文件 ({p.name})", True)

    raw_records = []
    for path, label, explicit in ssh_files:
        _parse_ssh_file(path, label, explicit, set(), raw_records)

    known_aliases = {r["ssh_host"] for r in raw_records}
    # Surface any Linux host recorded in VS Code remotePlatform that wasn't already parsed
    for hk, (elabel, plat) in vscode_platforms.items():
        if hk not in known_aliases and plat.lower() in ("", "linux"):
            raw_records.append({
                "ssh_host": hk,
                "hostname": "",
                "ssh_port": "22",
                "user": "",
                "identity_file": "",
                "host_key_alias": "",
                "proxy_jump": "",
                "source": f"{elabel} 历史记录",
                "ssh_config": "",
                "needs_import": False,
            })
            known_aliases.add(hk)

    # Other common SSH tools
    if platform_compat.IS_WINDOWS:
        _scan_windows_terminal(raw_records, sources, known_aliases)
        _scan_putty_like(raw_records, sources)
        _scan_xshell(raw_records, sources)
        _scan_mobaxterm(raw_records, sources)
    _scan_tabby(raw_records, sources)

    existing = {}
    try:
        existing = load_hosts()
    except Exception:
        existing = {}
    existing_ssh = {(h["ssh_host"], h.get("ssh_config", "")) for h in existing.values()}

    merged = {}
    order = []
    for rec in raw_records:
        if rec.get("host_key_alias", "").startswith("gpu-link-"):
            continue
        k = (rec["ssh_host"], rec["ssh_config"], rec["hostname"] if rec["needs_import"] else "")
        if k not in merged:
            merged[k] = dict(rec)
            order.append(k)
        else:
            prev = merged[k]
            for fld in ("hostname", "user", "identity_file", "proxy_jump"):
                if not prev[fld] and rec[fld]:
                    prev[fld] = rec[fld]
            if prev["ssh_port"] == "22" and rec["ssh_port"] != "22":
                prev["ssh_port"] = rec["ssh_port"]

    items = []
    for k in order:
        rec = merged[k]
        rec.pop("host_key_alias", None)
        if rec["ssh_host"] in vscode_platforms and "VS Code" not in rec["source"] and "Cursor" not in rec["source"]:
            rec["source"] = rec["source"] + f" · {vscode_platforms[rec['ssh_host']][0]}"
        rec["already_added"] = ((rec["ssh_host"], rec["ssh_config"]) in existing_ssh) or (rec["ssh_host"] in existing)
        items.append(rec)

    return {
        "sources": sources,
        "entries": items,
    }


def _build_probed_host(data: dict, *, host_id: str, ssh_host: str, ssh_config: str, transport: str) -> dict:
    existing = {}
    try:
        existing = load_hosts()
    except Exception:
        existing = {}

    inv = data.get("gpu_inventory") or []
    gpu_count = int(data.get("gpu_count", len(inv)))
    gpu_model = str(data.get("gpu_model") or "")
    label = f"{gpu_model} · {host_id}" if gpu_model else host_id
    port = existing[host_id]["port"] if host_id in existing else next_free_port(existing)
    enabled_gpus = refreshed_gpu_pool(existing.get(host_id), gpu_count, inv)

    return {
        "id": host_id,
        "transport": transport,
        "ssh_host": ssh_host,
        "ssh_config": ssh_config,
        "label": existing[host_id]["label"] if host_id in existing else label,
        "user": str(data.get("user") or ""),
        "home": str(data.get("home") or ""),
        "workspace_root": existing[host_id]["workspace_root"] if host_id in existing else str(data.get("home") or ""),
        "port": port,
        "gpu_count": gpu_count,
        "gpu_model": gpu_model,
        "gpu_inventory": inv,
        "enabled_gpus": enabled_gpus,
        "monitor_dir": existing[host_id]["monitor_dir"] if host_id in existing else str(data.get("monitor_dir") or ""),
        "monitor_tz": existing[host_id]["monitor_tz"] if host_id in existing else "",
        "extra_dirs": existing[host_id].get("extra_dirs", []) if host_id in existing else [],
        "default_ssh_alias": existing[host_id]["default_ssh_alias"] if host_id in existing else sanitize_alias(host_id),
        "hostname": str(data.get("hostname") or ""),
        "warnings": data.get("warnings") or [],
    }


def probe_local_host(host_id: str = "") -> dict:
    """Probe the current Linux machine directly as a local GPU host (no SSH hop required)."""
    if platform_compat.IS_WINDOWS:
        raise ValueError("本机 GPU 宿主直跑模式仅支持 Linux 主机；Windows 请通过 SSH 添加远程 Linux GPU 服务器。")
    result = sp.run(
        [platform_compat.local_python_exe(), "-IB", "-"],
        input=REMOTE_PROBE_SCRIPT.encode("utf-8"),
        stdout=sp.PIPE,
        stderr=sp.PIPE,
        timeout=15,
        env=platform_compat.local_host_env(),
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"本机 GPU 探测失败：{err[:220] or '请检查 Python 3 与显卡驱动。'}")
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    data = json.loads(lines[-1]) if lines else {}
    if "error" in data:
        raise ValueError("本机探测失败：" + str(data["error"]))
    raw_id = str(host_id or "").strip()
    if not raw_id:
        hname = re.sub(r"[^A-Za-z0-9._-]+", "-", str(data.get("hostname") or "local-gpu")).strip(".-_")[:28]
        raw_id = hname if (hname and hname[0].isalnum()) else "local-gpu"
    if not SSH_HOST_RE.fullmatch(raw_id):
        raise ValueError("主机标识无效，只能包含字母、数字、点、下划线和连字符。")
    return _build_probed_host(data, host_id=raw_id[:32], ssh_host="local", ssh_config="", transport="local")


def probe_ssh_host(ssh_host: str, ssh_config: str = "") -> dict:
    ssh_host = (ssh_host or "").strip()
    stored_cfg = store_ssh_config_path((ssh_config or "").strip())
    resolved_cfg = resolve_ssh_config_path(stored_cfg)
    if not SSH_HOST_RE.fullmatch(ssh_host):
        raise ValueError("SSH 别名无效，只能包含字母、数字、点、下划线和连字符。")
    ssh_bin = platform_compat.find_exe("ssh", "ssh")
    cmd_base = [ssh_bin, "-T", "-oBatchMode=yes", "-oForwardAgent=no",
                "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no",
                "-oConnectTimeout=8", "-oClearAllForwardings=yes"]
    if resolved_cfg:
        if resolved_cfg.startswith("-") or not Path(resolved_cfg).is_file():
            raise ValueError(f"找不到指定的 SSH 配置文件：{resolved_cfg}")
        cmd_base.extend(["-F", resolved_cfg])

    result = sp.run(
        cmd_base + [ssh_host, "/usr/bin/python3 -IB -"],
        input=REMOTE_PROBE_SCRIPT.encode("utf-8"),
        stdout=sp.PIPE,
        stderr=sp.PIPE,
        timeout=18,
        **platform_compat.sp_kwargs(),
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        if "Host key verification failed" in err:
            flag = f' -F "{resolved_cfg}"' if resolved_cfg else ""
            raise ValueError(f"首次连接 {ssh_host} 尚未信任主机指纹，请先在终端运行 `ssh{flag} {ssh_host}` 确认指纹后再探测。")
        if "Permission denied" in err:
            raise ValueError(f"SSH 免交互登录 {ssh_host} 被拒绝，请确认私钥已配置免密或已加载到 ssh-agent。")
        raise ValueError(f"无法连接 {ssh_host}：{err[:220] or '请检查网络、SSH 配置和密钥。'}")

    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    data = json.loads(lines[-1]) if lines else {}
    if "error" in data:
        raise ValueError("远端探测失败：" + str(data["error"]))

    return _build_probed_host(data, host_id=ssh_host[:32], ssh_host=ssh_host, ssh_config=stored_cfg, transport="ssh")


REMOTE_LIST_DIRS_TEMPLATE = r'''
import base64, json, os
from pathlib import Path

raw = base64.b64decode(__PREFIX_B64__).decode("utf-8", errors="replace").strip()
home = str(Path.home())
if not raw or raw == "~":
    raw = home.rstrip("/") + "/"
elif raw.startswith("~/"):
    raw = home.rstrip("/") + raw[1:]
if not raw.startswith("/"):
    raw = "/" + raw
if raw.endswith("/"):
    parent = "/" if raw == "/" else raw.rstrip("/")
    needle = ""
else:
    parent = os.path.dirname(raw) or "/"
    needle = os.path.basename(raw)
show_hidden = needle.startswith(".")
dirs = []
complete = True
err = ""
try:
    with os.scandir(parent) as it:
        for ent in it:
            name = ent.name
            if not show_hidden and name.startswith("."):
                continue
            try:
                if not ent.is_dir(follow_symlinks=True):
                    continue
            except OSError:
                continue
            full = ("/" + name) if parent == "/" else (parent + "/" + name)
            dirs.append(full)
            if len(dirs) > 200:
                complete = False
                break
    if not complete and needle:
        dirs = []
        with os.scandir(parent) as it:
            for ent in it:
                name = ent.name
                if not name.startswith(needle):
                    continue
                try:
                    if not ent.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                full = ("/" + name) if parent == "/" else (parent + "/" + name)
                dirs.append(full)
                if len(dirs) >= 80:
                    break
    dirs.sort()
except OSError as exc:
    err = str(exc)
print(json.dumps({"parent": parent, "home": home, "dirs": dirs, "complete": complete, "error": err}, ensure_ascii=True))
'''


def complete_remote_dirs(ssh_host: str, prefix: str = "/", ssh_config: str = "", transport: str = "ssh") -> dict:
    """Read-only directory listing for remote (or local Linux) path autocomplete."""
    import base64
    raw_prefix = str(prefix or "").strip()
    if any(ch in raw_prefix for ch in ("\x00", "\r", "\n")):
        raise ValueError("路径包含非法字符。")
    b64_lit = repr(base64.b64encode(raw_prefix.encode("utf-8")).decode("ascii"))
    script = REMOTE_LIST_DIRS_TEMPLATE.replace("__PREFIX_B64__", b64_lit)

    mode = str(transport or "ssh").strip().lower()
    if mode == "local":
        if platform_compat.IS_WINDOWS:
            raise ValueError("本机模式仅支持 Linux。")
        result = sp.run(
            [platform_compat.local_python_exe(), "-IB", "-"],
            input=script.encode("utf-8"),
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            timeout=6,
            env=platform_compat.local_host_env(),
        )
    else:
        ssh_host = (ssh_host or "").strip()
        if not SSH_HOST_RE.fullmatch(ssh_host):
            raise ValueError("请先填写有效的 SSH 别名后再使用路径补全。")
        stored_cfg = store_ssh_config_path((ssh_config or "").strip())
        resolved_cfg = resolve_ssh_config_path(stored_cfg)
        ssh_bin = platform_compat.find_exe("ssh", "ssh")
        cmd_base = [
            ssh_bin, "-T", "-oBatchMode=yes", "-oForwardAgent=no",
            "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no",
            "-oConnectTimeout=5", "-oClearAllForwardings=yes",
        ]
        if resolved_cfg:
            if resolved_cfg.startswith("-") or not Path(resolved_cfg).is_file():
                raise ValueError(f"找不到指定的 SSH 配置文件：{resolved_cfg}")
            cmd_base.extend(["-F", resolved_cfg])
        result = sp.run(
            cmd_base + [ssh_host, "/usr/bin/python3 -IB -"],
            input=script.encode("utf-8"),
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            timeout=8,
            **platform_compat.sp_kwargs(),
        )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"无法读取远端目录：{err[:160] or '请检查 SSH 连通性。'}")
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    data = json.loads(lines[-1]) if lines else {}
    return {
        "parent": str(data.get("parent") or "/"),
        "home": str(data.get("home") or ""),
        "dirs": list(data.get("dirs") or []),
        "complete": bool(data.get("complete", True)),
        "error": str(data.get("error") or ""),
    }
