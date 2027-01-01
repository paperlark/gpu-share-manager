"""Run via the trusted host SSH connection. No modification of system sshd or ~/.ssh."""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess as sp
import time

MARK_STOP = """import os, stat, sys, time
path = sys.argv[1]
try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
except FileNotFoundError:
    raise SystemExit(0)
try:
    st = os.fstat(fd)
    if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
        now = max(time.time_ns(), st.st_mtime_ns + 1)
        os.utime(fd, ns=(now, now))
finally:
    os.close(fd)
"""


def _check_posix_abs(val, label):
    if not isinstance(val, str) or not val.startswith("/") or val == "/":
        raise ValueError("Invalid " + label)
    if any(ch in val for ch in ("\x00", "\r", "\n", "\\")) or any(seg in (".", "..") for seg in val.split("/")):
        raise ValueError("Invalid " + label)
    return val


def _find_mount_root(path_obj):
    p = path_obj
    while p != p.parent and not p.is_mount():
        p = p.parent
    return p


def _check_independent_mount(extra_base, home_path):
    mp = _find_mount_root(extra_base)
    root_dev = Path("/").stat().st_dev
    home_dev = home_path.stat().st_dev
    st_dev = extra_base.stat().st_dev
    if mp == Path("/") or st_dev != mp.stat().st_dev or st_dev == home_dev or st_dev == root_dev:
        raise RuntimeError(f"附加目录独立挂载盘不可用，已拒绝回退到系统盘：{extra_base}")
    return mp


def _is_same_or_child(child, parent):
    c = str(child).rstrip("/")
    p = str(parent).rstrip("/")
    return c == p or c.startswith(p + "/")


def _sandbox_mount_dst(ed, home, ro_binds):
    p = ed["path"]
    eid = ed["id"]
    if _is_same_or_child(p, home) or _is_same_or_child(home, p):
        return f"/extra/{eid}"
    for sys_dir in ("/bin", "/usr", "/lib", "/lib64", "/etc", "/dev", "/proc", "/sys", "/tmp", "/run"):
        if _is_same_or_child(p, sys_dir):
            return f"/extra/{eid}"
    for b in ro_binds:
        rd = str(b.get("dst") or "")
        if rd and (_is_same_or_child(p, rd) or _is_same_or_child(rd, p)):
            return f"/extra/{eid}"
    return p


def gpu_inventory(timeout=7):
    """Return (device minor, model, memory) rows. Also sent alone by the two probes."""
    import csv
    from pathlib import Path
    import re
    import subprocess as sp
    import time
    import xml.etree.ElementTree as ET

    deadline = time.monotonic() + timeout
    # A full -q can stall on unrelated telemetry. The query index is NOT
    # necessarily the /dev/nvidiaN minor, so match by PCI address instead.
    proc = Path("/proc/driver/nvidia/gpus")
    if proc.is_dir():
        try:
            output = sp.check_output(
                ["nvidia-smi", "--query-gpu=pci.bus_id,name,memory.total",
                 "--format=csv,noheader,nounits"], timeout=timeout, text=True, stderr=sp.PIPE)
            rows = []
            for bus_id, name, memory in csv.reader(output.splitlines(), skipinitialspace=True):
                match = re.fullmatch(r"([0-9a-f]{4,8}):([0-9a-f]{2}:[0-9a-f]{2}\.[0-7])", bus_id.strip().lower())
                if not match or not name.strip():
                    break
                pci = f"{int(match[1], 16):04x}:{match[2]}"
                info = (proc / pci / "information").read_text(errors="replace")
                minor = re.search(r"(?m)^Device Minor:[ \t]*(\d+)[ \t]*$", info)
                if not minor:
                    break
                rows.append((int(minor[1]), name.strip(), memory.strip()))
            else:
                if rows and len({r[0] for r in rows}) == len(rows):
                    return rows
        except (OSError, ValueError, csv.Error, sp.CalledProcessError):
            pass  # Older drivers or inaccessible procfs. Discard any partial mapping.

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise sp.TimeoutExpired("nvidia-smi", timeout)
    xml = sp.check_output(["nvidia-smi", "-q", "-x"], timeout=remaining, stderr=sp.PIPE)
    rows = []
    try:
        inventory = ET.fromstring(xml).findall("gpu")
    except ET.ParseError as exc:
        raise ValueError("Invalid nvidia-smi XML") from exc
    for i, dev in enumerate(inventory):
        minor = (dev.findtext("minor_number") or "").strip()
        rows.append((int(minor) if minor.isdigit() else i,
                     dev.findtext("product_name", "").strip(), dev.findtext("fb_memory_usage/total", "0")))
    if len({r[0] for r in rows}) != len(rows):
        raise ValueError("Duplicate GPU device minors")
    return rows


class GPUCheckError(RuntimeError):
    pass


def launch(spec):
    # Older running controllers call begin() directly and require a nonzero
    # exit on failure. Only callers of launch() understand structured errors.
    try:
        begin(spec)
    except GPUCheckError as exc:
        print(json.dumps({"gpu_error": str(exc)}))


def begin(spec):
    import pwd

    unit = spec["unit"]
    ttl = spec["seconds"]
    key = spec["key"]
    gpus = spec["gpus"]
    memory, cpu = spec["memory"], spec["cpu"]
    if type(memory) is not int or memory not in (0, 8, 16, 24, 32, 64, 128):
        raise ValueError("Invalid memory quota")
    if type(cpu) is not int or cpu not in (0, 2, 4, 8, 12, 16, 24, 32):
        raise ValueError("Invalid CPU quota")
    limits = []
    if memory:
        limits.extend(["-p", f"MemoryMax={memory}G"])
    if cpu:
        limits.extend(["-p", f"CPUQuota={cpu * 100}%"])

    cfg = spec["host_cfg"]
    username = cfg["user"]
    home = _check_posix_abs(cfg["home"], "home")
    workspace_str = _check_posix_abs(cfg.get("workspace_root") or home, "workspace_root")
    count = int(cfg["gpu_count"])
    if not 1 <= count <= 16:
        raise ValueError("Invalid gpu_count")
    devices = cfg.get("gpu_inventory") or []
    available = {int(d["index"]) for d in devices} if len(devices) == count else set(range(count))
    enabled = set(int(i) for i in cfg.get("enabled_gpus", available))
    model = str(cfg.get("gpu_model") or "").strip()
    ro_binds = cfg.get("readonly_binds") or []

    cfg_extras = list(cfg.get("extra_dirs") or [])
    if not cfg_extras and cfg.get("share_path"):
        cfg_extras = [{
            "id": "Share",
            "name": "Share",
            "path": str(cfg["share_path"]).strip(),
            "require_mount": bool(cfg.get("share_require_mount", False)),
        }]
    cfg_extra_by_id = {str(e["id"]): e for e in cfg_extras if isinstance(e, dict) and e.get("id") and e.get("path")}

    req_extra_ids = spec.get("extra_dir_ids")
    if req_extra_ids is None:
        if spec.get("share"):
            req_extra_ids = ["Share"] if "Share" in cfg_extra_by_id else (list(cfg_extra_by_id)[:1])
        else:
            req_extra_ids = []
    if not isinstance(req_extra_ids, list) or len(req_extra_ids) > 8:
        raise ValueError("Invalid extra directory selection")

    if (os.getuid() == 0 or pwd.getpwuid(os.getuid()).pw_name != username
            or str(Path.home().resolve()) != home or str(Path.home()) != home):
        raise RuntimeError("Unexpected SSH target account")
    workspace = Path(workspace_str)
    if workspace.resolve(strict=True) != workspace or not workspace.is_dir() or not os.access(workspace, os.W_OK):
        raise RuntimeError("Workspace parent unavailable or redirected")
    if not isinstance(gpus, str) or not re.fullmatch(r"\d+(,\d+)*", gpus):
        raise ValueError("Invalid GPU selection")
    cards = [int(c) for c in gpus.split(",")]
    if cards != sorted(set(cards)) or cards[0] < 0 or not set(cards).issubset(available & enabled):
        raise ValueError("Invalid GPU selection")

    try:
        by_minor = {minor: name for minor, name, _ in gpu_inventory()}
    except sp.TimeoutExpired as exc:
        raise GPUCheckError("timeout") from exc
    except (sp.CalledProcessError, OSError, ValueError) as exc:
        raise GPUCheckError("query") from exc
    check_model = bool(model) and (" / " not in model)
    is_wsl_dxg = (not Path("/dev/nvidiactl").is_char_device()) and Path("/dev/dxg").is_char_device()
    for card in cards:
        cs = str(card)
        device = by_minor.get(card)
        if (device is None or (check_model and model not in device)
                or (not is_wsl_dxg and not Path("/dev/nvidia" + cs).is_char_device())):
            raise GPUCheckError("mismatch")

    sftp_server = next(
        (p for p in ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", "/usr/lib/ssh/sftp-server")
         if Path(p).is_file()),
        "",
    )
    if not sftp_server:
        raise RuntimeError("OpenSSH sftp-server not found")

    assert re.fullmatch("gpu-lease-[a-f0-9]{16}", unit)
    managed = bool(spec.get("timer"))
    if type(ttl) is not int or not ((managed and ttl == 0) or 15 <= ttl <= (31536000 if managed else 86400)):
        raise ValueError("Invalid lifetime")
    assert re.fullmatch("ssh-ed25519 [A-Za-z0-9+/]{68}", key)

    for b in ro_binds:
        src = _check_posix_abs(b["src"], "readonly bind src")
        _check_posix_abs(b["dst"], "readonly bind dst")
        if not Path(src).exists():
            raise RuntimeError("Configured read-only path missing: " + src)

    runtime_str = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    runtime = Path(runtime_str)
    assert runtime == Path("/run/user") / str(os.getuid()) and runtime.is_dir()
    root = runtime / unit
    os.umask(0o077)

    resolved_extras = []
    seen_eids = set()
    if req_extra_ids and not spec["demo"]:
        for raw_eid in req_extra_ids:
            eid = str(raw_eid or "").strip()
            if not eid or eid in seen_eids:
                continue
            if eid not in cfg_extra_by_id:
                raise ValueError("请求的附加目录未在主机配置中启用：" + eid)
            seen_eids.add(eid)
            ed = cfg_extra_by_id[eid]
            extra_base = Path(_check_posix_abs(ed["path"], "extra_dir"))
            if (not extra_base.is_dir() or extra_base.resolve(strict=True) != extra_base
                    or not os.access(extra_base, os.W_OK)):
                raise RuntimeError(f"附加目录不可用或无写入权限：{extra_base}")
            if ed.get("require_mount"):
                _check_independent_mount(extra_base, Path.home())
            mount_dst = _sandbox_mount_dst(ed, home, ro_binds)
            resolved_extras.append({
                "id": eid,
                "name": str(ed.get("name") or eid),
                "path": str(extra_base),
                "mount": mount_dst,
                "lease_path": str(extra_base / unit),
                "require_mount": bool(ed.get("require_mount", False)),
            })

    ledger = workspace / ".gpu-lease-ids"
    if not spec["demo"] and ledger.exists():
        if (ledger.resolve(strict=True) != ledger or ledger.stat().st_uid != os.getuid()
                or ledger.stat().st_mode & 0o077):
            raise RuntimeError("Workspace ledger must be private")

    root.mkdir(mode=0o700)
    work = root / "work" if spec["demo"] else workspace / unit
    started = False
    try:
        # Defer workspace directory and receipt creation until the first real SSH/SFTP access.
        if not spec["demo"]:
            if spec.get("reuse_workspace") and managed and spec.get("profile_id"):
                (root / "reuse-workspace").touch(mode=0o600)
            receipt = ledger / unit
            (root / "receipt").write_text(str(receipt))
            stop_script = root / "mark_stop.py"
            stop_script.write_text(MARK_STOP, encoding="ascii")
            limits.extend(["-p", f"ExecStopPost=/usr/bin/python3 -IB {stop_script} {receipt}"])
        if resolved_extras:
            (root / "extra_dirs.json").write_text(json.dumps(resolved_extras, ensure_ascii=True), encoding="ascii")
        (root / "host_cfg.json").write_text(json.dumps(cfg, ensure_ascii=True), encoding="ascii")
        (root / "limits").write_text(f"{memory},{cpu}")
        (root / "session.py").write_bytes(base64.b64decode(spec["session"], validate=True))
        (root / "workpath").write_text(str(work))
        (root / "target").write_text(str(spec["target"]))
        (root / "gpus").write_text(gpus)
        (root / "passwd").write_text(f"{username}:x:{os.getuid()}:{os.getgid()}:Guest:{home}:/bin/bash\n")
        (root / "group").write_text(f"{username}:x:{os.getgid()}:\n")
        host = root / "host"
        loopback_fwd = 'port-forwarding,permitopen="127.0.0.1:*",permitopen="localhost:*",permitopen="[::1]:*"'
        if "profile_id" in spec:
            alias, issuer = spec["profile_id"], spec["issuer"]
            if (not managed or not re.fullmatch(r"gpu-link-[0-9a-f]{24}", alias)
                    or not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", issuer)):
                raise ValueError("Invalid client certificate authority")
            allowed = f'cert-authority,principals="{alias}",restrict,pty,{loopback_fwd} {issuer}'
            host.write_text(spec["host_private"], encoding="ascii")
            published = sp.check_output(["ssh-keygen", "-y", "-P", "", "-f", host], text=True)
            host_key = " ".join(published.split()[:2])
            if host_key != spec["host_public"]:
                raise ValueError("Invalid profile host identity")
        else:
            allowed = f"restrict,pty,{loopback_fwd} {key}"
            sp.run(["ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", host], check=True)
            host_key = " ".join((root / "host.pub").read_text().split()[:2])
        (root / "allowed").write_text(allowed + "\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        config = root / "sshd_config"
        config.write_text(f"""ListenAddress 127.0.0.1
Port {port}
HostKey {host}
PidFile {root}/pid
AllowUsers {username}
AuthorizedKeysFile {root}/allowed
AuthenticationMethods publickey
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
UsePAM no
PermitUserEnvironment no
PermitUserRC no
AllowTcpForwarding local
AllowStreamLocalForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
GatewayPorts no
PermitOpen 127.0.0.1:* localhost:* [::1]:*
MaxAuthTries 2
LoginGraceTime 15
Subsystem sftp {sftp_server}
ForceCommand /usr/bin/python3 -I -B {root}/session.py
""")
        sp.run(["/usr/sbin/sshd", "-t", "-f", config], check=True)
        if managed:
            timer = root / "lease_timer.py"
            timer.write_bytes(base64.b64decode(spec["timer"], validate=True))
            limits.extend(["-p", "WatchdogSec=30s", "-p", "NotifyAccess=main"])
            service = ["/usr/bin/python3", "-IB", timer, str(ttl)]
        else:
            limits.extend(["-p", f"RuntimeMaxSec={ttl}s"])
            service = ["/usr/sbin/sshd", "-D", "-e", "-f", config]
        sp.run(["systemd-run", "--user", "--quiet", "--collect", "--unit", unit,
                "-p", f"RuntimeDirectory={unit}", "-p", "RuntimeDirectoryMode=0700",
                "-p", "TimeoutStopSec=1s",
                "-p", "KillMode=control-group", "-p", "NoNewPrivileges=yes",
                "-p", "UMask=0077", "-p", "TasksMax=512", *limits,
                *service],
               check=True)
        started = True
        for _ in range(60):
            if (root / "pid").exists():
                print(json.dumps(dict(
                    port=port, host=host_key, work=str(work), root_ids={},
                    extra_dirs=resolved_extras,
                    share_path=resolved_extras[0]["lease_path"] if resolved_extras else None,
                )))
                return
            time.sleep(0.05)
        raise RuntimeError("Temporary sshd did not start")
    except BaseException:
        if started:
            sp.run(["systemctl", "--user", "stop", unit])
        elif root.exists():
            shutil.rmtree(root)
        raise
