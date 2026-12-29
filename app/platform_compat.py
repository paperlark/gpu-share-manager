"""Cross-platform OS helpers for Windows and Linux (zero third-party dependencies)."""
import ctypes
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess as sp
import sys
import time

IS_WINDOWS = os.name == "nt"
IS_LINUX = sys.platform.startswith("linux")
IS_MACOS = sys.platform == "darwin"

HIDDEN = getattr(sp, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0
TAILNET = ipaddress.IPv4Network("100.64.0.0/10")
TAILNET6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
LINK_LOCAL = ipaddress.IPv4Network("169.254.0.0/16")
LOCAL_SEAL_MAGIC = b"GPM1"

SFTP_SERVER_CANDIDATES = (
    "/usr/lib/openssh/sftp-server",
    "/usr/libexec/openssh/sftp-server",
    "/usr/lib/ssh/sftp-server",
)


def sp_kwargs() -> dict:
    """Subprocess kwargs that hide console windows on Windows without failing on POSIX."""
    return {"creationflags": HIDDEN} if (IS_WINDOWS and HIDDEN) else {}


def find_exe(name: str, fallback: str = "") -> str:
    """Resolve an executable name across Windows (.exe/.cmd) and POSIX."""
    base = str(name or "").strip()
    if not base:
        return fallback
    candidates = []
    if IS_WINDOWS:
        low = base.lower()
        if not low.endswith((".exe", ".cmd", ".bat")):
            candidates.extend([base + ".exe", base + ".cmd", base])
        else:
            candidates.append(base)
    else:
        stem = base[:-4] if base.lower().endswith((".exe", ".cmd", ".bat")) else base
        candidates.append(stem)
        if stem != base:
            candidates.append(base)
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return found
    return fallback or candidates[0]


def local_python_exe() -> str:
    if not IS_WINDOWS and Path("/usr/bin/python3").is_file():
        return "/usr/bin/python3"
    return sys.executable or "python3"


def local_host_env() -> dict:
    env = dict(os.environ)
    if not IS_WINDOWS and not env.get("XDG_RUNTIME_DIR"):
        uid = os.getuid()
        cand = f"/run/user/{uid}"
        if os.path.isdir(cand):
            env["XDG_RUNTIME_DIR"] = cand
    return env


def find_local_sftp_server() -> str:
    for p in SFTP_SERVER_CANDIDATES:
        if Path(p).is_file():
            return p
    return SFTP_SERVER_CANDIDATES[0]


def lock_file_nonblocking(fp) -> None:
    """Acquire an exclusive non-blocking lock on an open file object."""
    if IS_WINDOWS:
        import msvcrt
        fp.seek(0)
        msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def restrict_private_key_file(path: Path) -> None:
    if IS_WINDOWS:
        user_env = os.environ.get("USERNAME", "")
        if user_env:
            sp.run(
                ["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"{user_env}:(R)"],
                stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, **sp_kwargs(),
            )
    else:
        os.chmod(path, 0o600)


def unrestrict_private_key_file(path: Path) -> None:
    if not path.exists():
        return
    if IS_WINDOWS:
        user_env = os.environ.get("USERNAME", "")
        if user_env:
            sp.run(
                ["icacls.exe", str(path), "/grant:r", f"{user_env}:(F)"],
                stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, **sp_kwargs(),
            )
    else:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def replace_file(tmp: Path, path: Path) -> None:
    """沿用私有文件的重试策略，避免 Windows 短暂占用文件导致原子替换失败。"""
    for attempt in range(4):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if not IS_WINDOWS or attempt >= 3:
                raise
            time.sleep(0.05 * (attempt + 1))


def write_private_file(path: Path, data: bytes) -> None:
    """Atomically write sensitive file with 0600 permissions on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    try:
        if IS_WINDOWS:
            tmp.write_bytes(data)
        else:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            os.chmod(tmp, 0o600)
        replace_file(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------- Secret Sealing (DPAPI on Windows, 0600 Master Key + AEAD on POSIX) ----------------

class _DpapiBlob(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    @classmethod
    def from_bytes(cls, data: bytes):
        return cls(len(data), ctypes.cast(ctypes.create_string_buffer(data), ctypes.c_void_p))


def _dpapi_protect(data: bytes, binding: bytes, *, decrypt: bool = False) -> bytes:
    source = _DpapiBlob.from_bytes(data)
    entropy = _DpapiBlob.from_bytes(binding)
    result = _DpapiBlob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    transform = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    # CRYPTPROTECT_UI_FORBIDDEN (1); never CRYPTPROTECT_LOCAL_MACHINE
    if not transform(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.length)
    finally:
        ctypes.memset(result.data, 0, result.length)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def _posix_master_key(key_dir: Path, *, create: bool = True) -> bytes:
    key_dir.mkdir(parents=True, exist_ok=True)
    key_file = key_dir / ".master.key"
    if key_file.is_file():
        if not IS_WINDOWS:
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass
        raw = key_file.read_bytes()
        if len(raw) != 32:
            raise OSError("Local master key corrupted")
        return raw
    if not create:
        raise OSError("Local master key missing")
    key = secrets.token_bytes(32)
    if IS_WINDOWS:
        write_private_file(key_file, key)
    else:
        try:
            fd = os.open(key_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key)
        except FileExistsError:
            raw = key_file.read_bytes()
            if len(raw) != 32:
                raise OSError("Local master key corrupted")
            return raw
    return key


def protect_secret(data: bytes, binding: bytes, *, decrypt: bool = False, key_dir: Path = None) -> bytes:
    """Seal/unseal local secrets: DPAPI on Windows; portable 0600 master-key ChaCha20-Poly1305 on Linux/macOS."""
    if IS_WINDOWS:
        if decrypt and data.startswith(LOCAL_SEAL_MAGIC):
            # Allow reading a POSIX-sealed record if someone explicitly migrated data/ with .master.key
            import link_codec
            import hosts_store
            kdir = key_dir or hosts_store.data_dir()
            master = _posix_master_key(kdir, create=False)
            body = data[len(LOCAL_SEAL_MAGIC):]
            if len(body) < 28:
                raise ValueError("Sealed payload truncated")
            return link_codec.aead_decrypt(master, body[:12], body[12:], binding)
        return _dpapi_protect(data, binding, decrypt=decrypt)

    import link_codec
    import hosts_store
    kdir = key_dir or hosts_store.data_dir()
    if decrypt:
        if not data.startswith(LOCAL_SEAL_MAGIC):
            raise OSError("无法解锁非本平台加密的历史凭据（Windows DPAPI 记录不能直接在 Linux 解密）。")
        master = _posix_master_key(kdir, create=False)
        body = data[len(LOCAL_SEAL_MAGIC):]
        if len(body) < 28:
            raise ValueError("本地加密数据不完整。")
        return link_codec.aead_decrypt(master, body[:12], body[12:], binding)

    master = _posix_master_key(kdir, create=True)
    nonce = secrets.token_bytes(12)
    ct_tag = link_codec.aead_encrypt(master, nonce, data, binding)
    return LOCAL_SEAL_MAGIC + nonce + ct_tag


# ---------------- Cross-Platform LAN Interface Discovery ----------------

def discover_lan_interfaces() -> list:
    """List local non-Tailscale private IPv4 and usable IPv6 interfaces on Windows or Linux."""
    found = {}
    found6 = {}
    if IS_WINDOWS:
        try:
            ps = (
                "Get-NetIPAddress -ErrorAction SilentlyContinue "
                "| Where-Object { ($_.AddressFamily -eq 'IPv4' -and $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*') "
                "-or ($_.AddressFamily -eq 'IPv6' -and $_.IPAddress -ne '::1' -and $_.IPAddress -notlike 'fe80*' -and $_.SuffixOrigin -ne 'Random') } "
                "| Select-Object IPAddress,InterfaceAlias,AddressFamily | ConvertTo-Json -Compress"
            )
            raw = sp.check_output(
                ["powershell.exe", "-NoProfile", "-Command", ps],
                stdin=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5, **sp_kwargs(),
            ).decode("utf-8", errors="ignore").strip()
            if raw:
                items = json.loads(raw)
                if isinstance(items, dict):
                    items = [items]
                for it in items:
                    ip = str(it.get("IPAddress") or "").split("%", 1)[0].strip()
                    alias = str(it.get("InterfaceAlias") or "局域网").strip()
                    try:
                        addr = ipaddress.ip_address(ip)
                    except ValueError:
                        continue
                    if isinstance(addr, ipaddress.IPv4Address):
                        if addr.is_private and not addr.is_loopback and addr not in LINK_LOCAL and addr not in TAILNET:
                            found[str(addr)] = alias
                    elif isinstance(addr, ipaddress.IPv6Address):
                        if (not addr.is_loopback and not addr.is_link_local and not addr.is_multicast
                                and not addr.is_unspecified and addr.ipv4_mapped is None and addr not in TAILNET6):
                            found6[str(addr)] = alias
        except Exception:
            pass
    else:
        # Prefer `ip -j addr show up scope global` on Linux (discovers both IPv4 & IPv6)
        ip_bin = shutil.which("ip")
        if ip_bin:
            try:
                raw = sp.check_output(
                    [ip_bin, "-j", "addr", "show", "up", "scope", "global"],
                    stdin=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5,
                ).decode("utf-8", errors="ignore").strip()
                if raw:
                    for iface in json.loads(raw):
                        ifname = str(iface.get("ifname") or "eth").strip()
                        if ifname.startswith(("lo", "tailscale", "docker", "br-", "veth")):
                            continue
                        for ainfo in iface.get("addr_info") or []:
                            if ainfo.get("temporary") or ainfo.get("deprecated"):
                                continue
                            ip = str(ainfo.get("local") or "").split("%", 1)[0].strip()
                            try:
                                addr = ipaddress.ip_address(ip)
                            except ValueError:
                                continue
                            if isinstance(addr, ipaddress.IPv4Address):
                                if addr.is_private and not addr.is_loopback and addr not in LINK_LOCAL and addr not in TAILNET:
                                    found[str(addr)] = ifname
                            elif isinstance(addr, ipaddress.IPv6Address):
                                if (not addr.is_loopback and not addr.is_link_local and not addr.is_multicast
                                        and not addr.is_unspecified and addr.ipv4_mapped is None and addr not in TAILNET6):
                                    found6[str(addr)] = ifname
            except Exception:
                pass
            if not found and not found6:
                try:
                    raw = sp.check_output(
                        [ip_bin, "-o", "addr", "show", "up", "scope", "global"],
                        stdin=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5,
                    ).decode("utf-8", errors="ignore")
                    for line in raw.splitlines():
                        parts = line.split()
                        if len(parts) >= 4 and parts[2] in ("inet", "inet6"):
                            ifname = parts[1]
                            if ifname.startswith(("lo", "tailscale", "docker", "br-", "veth")):
                                continue
                            ip = parts[3].split("/", 1)[0].split("%", 1)[0]
                            try:
                                addr = ipaddress.ip_address(ip)
                            except ValueError:
                                continue
                            if isinstance(addr, ipaddress.IPv4Address):
                                if addr.is_private and not addr.is_loopback and addr not in LINK_LOCAL and addr not in TAILNET:
                                    found[str(addr)] = ifname
                            elif isinstance(addr, ipaddress.IPv6Address):
                                if (not addr.is_loopback and not addr.is_link_local and not addr.is_multicast
                                        and not addr.is_unspecified and addr.ipv4_mapped is None and addr not in TAILNET6):
                                    found6[str(addr)] = ifname
                except Exception:
                    pass

    if not found:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                v4 = ipaddress.IPv4Address(ip)
                if v4.is_private and not v4.is_loopback and v4 not in LINK_LOCAL and v4 not in TAILNET:
                    found.setdefault(ip, "本机网卡")
        except Exception:
            pass
    if not found:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))
                ip = s.getsockname()[0]
                v4 = ipaddress.IPv4Address(ip)
                if v4.is_private and not v4.is_loopback and v4 not in LINK_LOCAL and v4 not in TAILNET:
                    found[ip] = "默认网卡"
        except Exception:
            pass

    out4 = [{"ip": ip, "name": name, "family": 4} for ip, name in found.items()]
    out4.sort(key=lambda x: (
        0 if any(k in x["name"].lower() for k in ("wi-fi", "wlan", "wlp", "eth", "enp", "eno", "ens", "ethernet", "以太网")) else 1,
        x["name"].lower(), x["ip"],
    ))
    out6 = [{"ip": ip, "name": f"{name} (IPv6)", "family": 6} for ip, name in found6.items()]
    out6.sort(key=lambda x: (
        0 if ipaddress.IPv6Address(x["ip"]).is_private else 1,
        0 if any(k in x["name"].lower() for k in ("wi-fi", "wlan", "wlp", "eth", "enp", "eno", "ens", "ethernet", "以太网")) else 1,
        x["name"].lower(), x["ip"],
    ))
    return out4 + out6
