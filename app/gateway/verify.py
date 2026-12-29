"""Live checks using disposable credentials and a private tmpfs workspace."""
import socket
import subprocess as sp
import time


def verify(folder, info, port, owner, write_profile):
    cfg = info["host_cfg"]
    user = cfg["user"]
    home = cfg["home"]
    count = int(cfg["gpu_count"])

    (folder / "hosts").write_text(f"[127.0.0.1]:{port} {info['host']}\n", encoding="ascii")
    (folder / "empty").write_text("", encoding="ascii")
    opts = ["-F", "empty", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
            "-oIdentityAgent=none", "-oStrictHostKeyChecking=yes", "-oUserKnownHostsFile=hosts",
            "-oConnectTimeout=5", "-oPort=" + str(port)]
    target = f"{user}@127.0.0.1"

    def login(cmd, *, key="borrower", data=None, tty=False, ok=True, timeout=12):
        args = ["ssh", "-tt" if tty else "-T", *opts, "-i", key, target]
        if cmd:
            args.append(cmd)
        run = sp.run(args, input=data or b"", cwd=folder, capture_output=True, timeout=timeout)
        if ok and run.returncode:
            print(owner(f"journalctl --user -u {info['unit']} --no-pager -n 8"))
            raise RuntimeError((run.stderr + run.stdout).decode(errors="replace")[:1000])
        return run

    def require(condition, explanation):
        if not condition:
            raise RuntimeError(explanation)
        print("PASS", explanation, flush=True)

    with socket.create_connection(("127.0.0.1", port), timeout=3,
                                  source_address=("127.0.0.2", 0)) as other:
        try:
            rejected = not other.recv(8)
        except ConnectionResetError:
            rejected = True
        require(rejected, "other source address rejected before SSH")
    bad = login("true", key="other", ok=False)
    require(bad.returncode == 255 and b"Permission denied" in bad.stderr, "unlisted public key refused")
    cards = info["gpus"].split(",")
    inventory = cfg.get("gpu_inventory") or []
    indices = [int(d["index"]) for d in inventory] if len(inventory) == count else range(count)
    device_checks = "".join(("test -c " if str(i) in cards else "test ! -e ") + f"/dev/nvidia{i}; " for i in indices)
    check = login(f'set -e; test "$HOME" = "{home}"; test "$PWD" = "$HOME"; '
                  'test ! -e "$HOME/.ssh"; ' + device_checks +
                  'test ! -e /run/user; test "$(ls -A | wc -l)" = 0; printf verified > state; whoami')
    require(check.stdout.strip() == user.encode(), "fresh home, no owner SSH files, only GPUs " + info["gpus"])
    inter = login(None, tty=True, data=b"cat state; echo '%done'; exit\n")
    require(b"verified%done" in inter.stdout, "interactive terminal and reconnect with the same key")
    (folder / "payload.txt").write_bytes(b"portable-check\n")

    def transfer(line):
        run = sp.run(["sftp", "-b", "-", *opts, "-i", "borrower", target], input=line.encode(),
                     capture_output=True, cwd=folder, timeout=7)
        if run.returncode:
            raise RuntimeError(run.stderr.decode(errors="replace"))

    transfer("put payload.txt\n")
    transfer("get payload.txt downloaded.txt\n")
    require((folder / "downloaded.txt").read_bytes() == b"portable-check\n", "SFTP upload and download")
    left = info["deadline"] - time.monotonic()
    require(left > 2, "still inside the access window")
    print(f"Waiting {left:.1f}s with a session open...", flush=True)
    held = login("echo connected; sleep 90; echo unexpected", ok=False, timeout=left + 7)
    require(b"connected" in held.stdout and b"unexpected" not in held.stdout
            and held.returncode != 0 and time.monotonic() >= info["deadline"] - 0.5,
            "active connection cut at the deadline")
    late = login("true", ok=False)
    require(late.returncode == 255, "same key cannot reconnect after expiry")
    unit = info["unit"]
    for _ in range(12):
        status = owner(f'if ! systemctl --user is-active --quiet {unit} && '
                       f'test ! -e "$XDG_RUNTIME_DIR/{unit}" && '
                       f'! ss -Hlt sport = :{info["port"]} | grep -q .; then echo gone; fi')
        if status == "gone":
            break
        time.sleep(0.5)
    require(status == "gone", "server independently removed service, temporary key, work data and port")
