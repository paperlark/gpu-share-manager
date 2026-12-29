"""Main process of a managed transient unit. Control socket is outside guest mounts."""
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time

# A manager needs to remain reachable for an open-ended grant. There is no
# scheduled end, but losing the owner for this long must not orphan the service.
GRACE = 900
MAX_STEP = 365 * 86400


def now():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _guest_pids(sshd_pid):
    """Find all guest session/job PIDs inside this transient unit excluding timer and sshd."""
    keep = {os.getpid(), sshd_pid}
    pids = set()
    # Primary: cgroup v2 cgroup.procs catches detached/setsid GPU jobs too.
    try:
        for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines():
            if line.startswith("0::/"):
                cg_procs = Path("/sys/fs/cgroup") / line[4:].lstrip("/") / "cgroup.procs"
                if cg_procs.is_file():
                    for tok in cg_procs.read_text(encoding="ascii").split():
                        if tok.isdigit():
                            p = int(tok)
                            if p not in keep:
                                pids.add(p)
                    return pids
    except OSError:
        pass
    # Fallback: walk PPID tree under sshd_pid.
    children = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
            rparen = stat_txt.rfind(")")
            ppid = int(stat_txt[rparen + 2:].split()[1])
            children.setdefault(ppid, []).append(pid)
        except (OSError, ValueError, IndexError):
            continue
    stack = list(children.get(sshd_pid, []))
    while stack:
        p = stack.pop()
        if p not in keep and p not in pids:
            pids.add(p)
            stack.extend(children.get(p, []))
    return pids


def _terminate_guests(sshd_pid):
    pids = _guest_pids(sshd_pid)
    if not pids:
        return
    for p in pids:
        try:
            os.kill(p, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        alive = _guest_pids(sshd_pid)
        if not alive:
            return
        time.sleep(0.05)
    for p in _guest_pids(sshd_pid):
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass


def _validate_gpus(base, gpus_str):
    if not isinstance(gpus_str, str) or not re.fullmatch(r"\d+(,\d+)*", gpus_str):
        return False
    cfg = json.loads((base / "host_cfg.json").read_text(encoding="ascii"))
    count = int(cfg["gpu_count"])
    devices = cfg.get("gpu_inventory") or []
    available = {int(d["index"]) for d in devices} if len(devices) == count else set(range(count))
    enabled = set(int(i) for i in cfg.get("enabled_gpus", available))
    nums = [int(c) for c in gpus_str.split(",")]
    if nums != sorted(set(nums)) or nums[0] < 0 or not set(nums).issubset(available):
        return False
    if any(n not in enabled for n in nums):
        return False
    return all(Path("/dev/nvidia" + str(n)).is_char_device() for n in nums)


def supervise(ttl):
    if not (ttl == 0 or 15 <= ttl <= MAX_STEP):
        raise ValueError("Invalid lifetime")
    base = Path(__file__).resolve().parent
    notify = os.environ.pop("NOTIFY_SOCKET")
    if notify.startswith("@"):
        notify = "\0" + notify[1:]
    os.environ.pop("WATCHDOG_USEC", None)
    os.environ.pop("WATCHDOG_PID", None)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server, \
         socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as watchdog:
        server.bind(str(base / "timer.sock"))
        server.listen(4)
        watchdog.connect(notify)
        child = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", base / "sshd_config"])
        unlimited = ttl == 0
        limit = now() + (GRACE if unlimited else ttl)
        revision = 0
        previous = None
        next_ping = 0
        while child.poll() is None:
            current = now()
            if current >= limit:
                break
            if current >= next_ping:
                watchdog.send(b"WATCHDOG=1")
                next_ping = current + 5
            server.settimeout(min(1.0, limit - current))
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            with conn:
                try:
                    conn.settimeout(0.5)
                    request = json.loads(conn.recv(512))
                    current = now()
                    if current >= limit or child.poll() is not None:
                        break
                    if request == ["keep"]:
                        if unlimited:
                            limit = current + GRACE
                    elif previous is None or request != previous:
                        op = request[0] if isinstance(request, list) and len(request) == 3 else None
                        if op == "change":
                            _, rev, seconds = request
                            if (type(rev) is not int or rev != revision + 1
                                    or type(seconds) is not int or not 0 <= seconds <= MAX_STEP):
                                continue
                            if seconds == 0:
                                limit = current + GRACE
                            else:
                                limit = (current if unlimited else limit) + seconds
                            unlimited = seconds == 0
                            previous, revision = request, rev
                        elif op == "gpus":
                            _, rev, new_gpus = request
                            if type(rev) is not int or rev != revision + 1 or not _validate_gpus(base, new_gpus):
                                continue
                            old_set = set((base / "gpus").read_text(encoding="ascii").strip().split(","))
                            new_set = set(new_gpus.split(","))
                            tmp_gpu = base / "gpus.tmp"
                            tmp_gpu.write_text(new_gpus, encoding="ascii")
                            os.replace(tmp_gpu, base / "gpus")
                            if old_set - new_set:
                                # Removing a GPU terminates active guest sessions so the revoked card is freed immediately.
                                _terminate_guests(child.pid)
                            previous, revision = request, rev
                        else:
                            continue
                    cur_gpus = (base / "gpus").read_text(encoding="ascii").strip()
                    conn.send(json.dumps([revision, unlimited, max(0, limit - now()), cur_gpus]).encode())
                except (ValueError, TypeError, OSError):
                    continue
        # Exiting the main process stops the whole unit (KillMode=control-group).
        if child.poll() is None:
            child.terminate()


if __name__ == "__main__":
    supervise(int(sys.argv[1]))
