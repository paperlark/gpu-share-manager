"""Per-authorization filesystem and device namespace for the forced SSH command."""
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

base = Path(__file__).resolve().parent
cfg = json.loads((base / "host_cfg.json").read_text(encoding="ascii"))
user = cfg["user"]
home = cfg["home"]
count = int(cfg["gpu_count"])
enabled_gpus = {str(int(i)) for i in cfg.get("enabled_gpus", list(range(count)))}
workspace = Path(cfg.get("workspace_root") or home)
ro_binds = cfg.get("readonly_binds") or []
extra_env = cfg.get("extra_env") or {}
extra_path = str(cfg.get("extra_path") or "").strip()

command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
work = Path((base / "workpath").read_text())
if work not in (workspace / base.name, base / "work"):
    raise SystemExit("Unknown workspace")


def _find_mount_root(path_obj):
    p = path_obj
    while p != p.parent and not p.is_mount():
        p = p.parent
    return p


def _verify_independent_mount(extra_base):
    mp = _find_mount_root(extra_base)
    root_dev = Path("/").stat().st_dev
    home_dev = Path(home).stat().st_dev
    st_dev = extra_base.stat().st_dev
    if mp == Path("/") or st_dev != mp.stat().st_dev or st_dev == home_dev or st_dev == root_dev:
        raise SystemExit("Extra directory mount unavailable")
    return mp.stat().st_dev


def _load_extra_dirs():
    f = base / "extra_dirs.json"
    if f.exists():
        data = json.loads(f.read_text(encoding="ascii"))
        if isinstance(data, list):
            return data
    return []


def prior_roots():
    if not (base / "reuse-workspace").exists():
        return {}
    ledger = workspace / ".gpu-lease-ids"
    record = ledger / base.name
    if not ledger.exists():
        return {}
    if ledger.resolve(strict=True) != ledger or ledger.stat().st_uid != os.getuid() or ledger.stat().st_mode & 0o077:
        raise SystemExit("Workspace ledger must be private")
    try:
        fd = os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, encoding="ascii") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SystemExit("Invalid workspace receipt")
        roots = json.load(stream)["roots"]
        if not isinstance(roots, dict) or not roots:
            raise SystemExit("Empty workspace receipt")
        return roots


def open_or_create(parent, folder, expected, created):
    if expected is None:
        # Never adopt an existing path without a valid receipt.
        os.mkdir(folder.name, 0o700, dir_fd=parent)
        created.append(folder)
    st = os.stat(folder.name, dir_fd=parent, follow_symlinks=False)
    ident = f"{st.st_dev}:{st.st_ino}"
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077
            or (expected is not None and ident != expected)):
        raise SystemExit("Workspace changed, refusing to reuse it")
    return ident


def ensure_workspace():
    """Create the lease workspace directory, extra directories, and receipt lazily on first real SSH/SFTP access."""
    home_id_file = base / "home-id"
    if home_id_file.exists():
        return
    os.umask(0o077)
    lock_fd = os.open(base / "init.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if home_id_file.exists():
            return
        created = []
        roots = prior_roots()
        root_ids = dict(roots)  # Keep receipts for detached volumes; mount only the selected ones.
        try:
            if work.parent.resolve(strict=True) != work.parent:
                raise SystemExit("Workspace parent changed")
            parent = os.open(work.parent, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                root_ids["Home"] = open_or_create(parent, work, roots.get("Home"), created)
            finally:
                os.close(parent)
            extra_ids = {}
            for ed in _load_extra_dirs():
                eid = str(ed["id"])
                extra_base = Path(ed["path"])
                if not extra_base.is_dir() or extra_base.resolve(strict=True) != extra_base:
                    raise SystemExit("Extra directory unavailable")
                mp_dev = _verify_independent_mount(extra_base) if ed.get("require_mount") else None
                parent_fd = os.open(extra_base, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    if mp_dev is not None and os.fstat(parent_fd).st_dev != mp_dev:
                        raise SystemExit("Extra directory mount changed before creation")
                    ident_str = open_or_create(parent_fd, extra_base / base.name, roots.get(eid), created)
                    root_ids[eid] = ident_str
                    extra_ids[eid] = ident_str
                finally:
                    os.close(parent_fd)
            receipt_file = base / "receipt"
            if receipt_file.exists():
                ledger = workspace / ".gpu-lease-ids"
                ledger.mkdir(mode=0o700, exist_ok=True)
                if (ledger.resolve(strict=True) != ledger or ledger.stat().st_uid != os.getuid()
                        or ledger.stat().st_mode & 0o077):
                    raise SystemExit("Workspace ledger must be private")
                record = ledger / base.name
                if str(record) != receipt_file.read_text():
                    raise SystemExit("Receipt path mismatch")
            if extra_ids:
                (base / "extra-ids.json").write_text(json.dumps(extra_ids, ensure_ascii=True), encoding="ascii")
            if receipt_file.exists():
                fd, tmp = tempfile.mkstemp(dir=ledger)
                try:
                    with os.fdopen(fd, "w", encoding="ascii") as stream:
                        created_ns = min(time.time_ns(), os.fstat(fd).st_mtime_ns)
                        json.dump({"roots": root_ids, "created": created_ns}, stream)
                    if roots:
                        os.replace(tmp, record)
                    else:
                        os.link(tmp, record)
                finally:
                    Path(tmp).unlink(missing_ok=True)
                created.clear()  # The receipt is now committed.
            home_id_file.write_text(root_ids["Home"])
        except BaseException:
            for folder in created:
                try:
                    folder.rmdir()
                except OSError:
                    pass
            raise
    finally:
        os.close(lock_fd)


ensure_workspace()

args = ["/usr/bin/bwrap", "--unshare-all", "--share-net", "--die-with-parent",
        "--cap-drop", "ALL", "--clearenv", "--hostname", "gpu-sandbox"]
if not os.isatty(0):
    args.append("--new-session")
for path in ("/usr/bin", "/usr/sbin", "/usr/lib", "/usr/lib64", "/usr/libexec",
             "/usr/share/terminfo", "/usr/share/locale", "/usr/share/zoneinfo",
             "/usr/share/ca-certificates", "/etc/ld.so.cache", "/etc/ld.so.conf",
             "/etc/ld.so.conf.d", "/etc/os-release", "/etc/alternatives",
             "/etc/localtime", "/etc/nsswitch.conf", "/etc/hosts",
             "/etc/resolv.conf", "/etc/ssl/certs", "/etc/ssl/openssl.cnf",
             "/etc/ca-certificates.conf", "/etc/pki/tls/certs",
             "/etc/pki/tls/cert.pem", "/etc/pki/ca-trust"):
    if Path(path).exists():
        args.extend(["--ro-bind", path, path])
for name in ("bin", "sbin", "lib", "lib64"):
    root_p = Path("/" + name)
    if root_p.is_symlink():
        target = os.readlink(root_p)
        if target in ("usr/" + name, "/usr/" + name) and Path("/usr/" + name).exists():
            args.extend(["--symlink", "usr/" + name, "/" + name])
        elif root_p.exists():
            args.extend(["--ro-bind", "/" + name, "/" + name])
    elif root_p.exists():
        args.extend(["--ro-bind", "/" + name, "/" + name])
for name in ("passwd", "group"):
    args.extend(["--ro-bind", str(base / name), "/etc/" + name])
for bind in ro_binds:
    args.extend(["--ro-bind", bind["src"], bind["dst"]])
args.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm", "--tmpfs", "/tmp",
             "--chdir", home])


# Resolve each mount separately. Replaced paths and links must fail closed.
def grant_directory(source, dest, expected_ident):
    if source.parent.resolve(strict=True) != source.parent:
        raise SystemExit("Workspace parent changed")
    fd = os.open(source, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
    ident = os.fstat(fd)
    if f"{ident.st_dev}:{ident.st_ino}" != expected_ident:
        raise SystemExit("Workspace changed, refusing session")
    os.set_inheritable(fd, True)
    args.extend(["--bind", f"/proc/self/fd/{fd}", dest])


grant_directory(work, home, (base / "home-id").read_text())

active_extras = []
extra_ids_file = base / "extra-ids.json"
if extra_ids_file.exists():
    extra_ids = json.loads(extra_ids_file.read_text(encoding="ascii"))
    for ed in _load_extra_dirs():
        eid = str(ed["id"])
        if eid not in extra_ids:
            raise SystemExit("Missing extra directory identity")
        extra_parent = Path(ed["path"])
        if ed.get("require_mount"):
            _verify_independent_mount(extra_parent)
        mount_dst = str(ed["mount"])
        grant_directory(extra_parent / base.name, mount_dst, extra_ids[eid])
        active_extras.append((eid, mount_dst))

# Only the work mounts persist writes. System and environment mounts are read-only.
args.extend(["--remount-ro", "/"])
memory, cpu = (base / "limits").read_text().split(",")
gpus = (base / "gpus").read_text().strip()
if not gpus or any(i not in enabled_gpus for i in gpus.split(",")):
    raise SystemExit("Unknown GPU selection")
if Path("/dev/nvidiactl").is_char_device():
    for name in ["nvidia" + i for i in gpus.split(",")] + ["nvidiactl", "nvidia-uvm"]:
        args.extend(["--dev-bind", "/dev/" + name, "/dev/" + name])
    use_wsl_dxg = False
elif Path("/dev/dxg").is_char_device():
    args.extend(["--dev-bind", "/dev/dxg", "/dev/dxg"])
    if Path("/usr/lib/wsl").exists():
        args.extend(["--ro-bind", "/usr/lib/wsl", "/usr/lib/wsl"])
    use_wsl_dxg = True
else:
    raise SystemExit("No NVIDIA device nodes available")

env_vars = dict(extra_env)
env_vars.update({
    "LEASE_RAM_GIB": memory, "LEASE_CPU_CORES": cpu, "GPU_HOME": home,
    "CUDA_DEVICE_ORDER": "PCI_BUS_ID", "GPU_LEASE_DEVICES": gpus,
    "PATH": (extra_path + ":/usr/bin:/bin:/usr/sbin:/sbin") if extra_path else "/usr/bin:/bin:/usr/sbin:/sbin",
    "LANG": "C.UTF-8", "HOME": home, "USER": user, "LOGNAME": user,
    "SHELL": "/bin/bash", "TERM": "xterm-256color",
    "PS1": "[gpu] \\w $ ", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
})
if use_wsl_dxg:
    env_vars["CUDA_VISIBLE_DEVICES"] = gpus
    if Path("/usr/lib/wsl/lib").exists():
        env_vars["PATH"] = "/usr/lib/wsl/lib:" + env_vars["PATH"]
if active_extras:
    env_vars["GPU_EXTRA_DIRS"] = ":".join(dst for _, dst in active_extras)
    for eid, dst in active_extras:
        safe_key = re.sub(r"[^A-Za-z0-9]+", "_", eid).upper().strip("_")
        if safe_key:
            env_vars["GPU_DIR_" + safe_key] = dst
        if eid.lower() == "share":
            env_vars["GPU_SHARE"] = dst

for name, value in env_vars.items():
    args.extend(["--setenv", name, value])

if command == "gpu-space":
    args.extend(["/usr/bin/df", "-B1", "-P", home])
    for _, dst in active_extras:
        args.append(dst)
elif command in ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", "/usr/lib/ssh/sftp-server"):
    args.append(command)
else:
    args.extend(["/bin/bash", "--noprofile", "--norc"])
    if command:
        args.extend(["-c", command])
    elif os.isatty(0):
        args.append("-i")
os.execv(args[0], args)
