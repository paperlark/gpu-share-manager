"""Windows controller. With no arguments, run a disposable loopback self-test only."""
import base64
from contextlib import contextmanager
import ipaddress
import json
from pathlib import Path
import re
import sys
import time

HERE = Path(__file__).resolve().parent
APP_ROOT = HERE.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

import hosts_store


def targets():
    return hosts_store.load_hosts()


def target_config(target):
    return hosts_store.get_host(target)


def validate_cards(target, gpus):
    cfg = target_config(target)
    count = int(cfg["gpu_count"])
    available = hosts_store.gpu_indices(count, cfg.get("gpu_inventory"))
    enabled = set(int(i) for i in cfg.get("enabled_gpus", available))
    if not isinstance(gpus, str) or not re.fullmatch(r"\d+(,\d+)*", gpus):
        raise ValueError("请至少选择一张有效显卡。")
    nums = [int(c) for c in gpus.split(",")]
    if nums != sorted(set(nums)) or not set(nums).issubset(available):
        raise ValueError("显卡编号重复或超出目标范围。")
    if any(n not in enabled for n in nums):
        raise ValueError("所选显卡包含未开放共享的卡，请检查「主机管理」中的卡池设置。")
    return nums


def owner_args(target):
    cfg = target_config(target)
    if hosts_store.is_local_host(cfg):
        return []
    return hosts_store.ssh_owner_args(cfg)


def owner_python_cmd(target, extra_args=None, *, host_cfg=None):
    """Return (argv, env) to run Python -IB - either locally (Linux local host) or via SSH."""
    import platform_compat

    cfg = host_cfg if host_cfg is not None else target_config(target)
    extra = [str(a) for a in (extra_args or [])]
    if hosts_store.is_local_host(cfg):
        if platform_compat.IS_WINDOWS:
            raise RuntimeError("本机 GPU 宿主直跑模式仅支持 Linux 主机。")
        return [platform_compat.local_python_exe(), "-IB", "-", *extra], platform_compat.local_host_env()
    remote_cmd = "/usr/bin/python3 -IB -" + ((" " + " ".join(extra)) if extra else "")
    return hosts_store.ssh_owner_args(cfg) + [remote_cmd], None


def owner(command, data=None, *, target):
    import subprocess as sp
    import platform_compat

    # The desktop backend owns stdin for JSON commands. Never let a cleanup
    # SSH process inherit or consume that pipe while waiting for user input.
    cfg = target_config(target)
    if hosts_store.is_local_host(cfg):
        if platform_compat.IS_WINDOWS:
            raise RuntimeError("本机 GPU 宿主直跑模式仅支持 Linux 主机。")
        return sp.run(
            ["/bin/bash", "-lc", command],
            input=data, stdin=sp.DEVNULL if data is None else None,
            stdout=sp.PIPE, check=True, timeout=16,
            env=platform_compat.local_host_env(),
        ).stdout.decode().strip()
    return sp.run(hosts_store.ssh_owner_args(cfg) + [command], input=data, stdin=sp.DEVNULL if data is None else None,
                  stdout=sp.PIPE, check=True,
                  timeout=16, **platform_compat.sp_kwargs()).stdout.decode().strip()


def ed25519(line):
    parts = line.strip().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValueError("Expected an Ed25519 .pub file, never a private key")
    raw = base64.b64decode(parts[1], validate=True)
    if len(raw) != 51 or raw[:19] != b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20":
        raise ValueError("Malformed public key")
    return " ".join(parts[:2])


@contextmanager
def lease(key, seconds, demo, gpus="0", memory=24, cpu=8, share=False, *, managed=False,
          profile=None, profile_id=None, target, extra_dir_ids=None, workspace_unit=None, workspace_origin=None):
    cfg = hosts_store.workspace_config(target_config(target), workspace_origin)
    if type(memory) is not int or memory not in (0, 8, 16, 24, 32, 64, 128):
        raise ValueError("Invalid memory quota")
    if type(cpu) is not int or cpu not in (0, 2, 4, 8, 12, 16, 24, 32) or type(share) is not bool:
        raise ValueError("Invalid CPU quota or storage option")
    validate_cards(target, gpus)
    cfg_extras = list(cfg.get("extra_dirs") or [])
    by_id = {e["id"]: e for e in cfg_extras}
    if extra_dir_ids is None:
        if share:
            if not cfg_extras:
                raise ValueError(f"{target} 未配置附加目录，仅提供主工作目录。")
            selected_ids = ["Share"] if "Share" in by_id else [cfg_extras[0]["id"]]
        else:
            selected_ids = []
    else:
        if not isinstance(extra_dir_ids, (list, tuple)):
            raise ValueError("附加目录选择格式无效。")
        selected_ids = []
        for eid in extra_dir_ids:
            es = str(eid or "").strip()
            if not es:
                continue
            if es not in by_id:
                raise ValueError(f"{target} 未配置附加目录：{es}")
            if es not in selected_ids:
                selected_ids.append(es)
    import secrets
    if workspace_unit and (demo or not managed or not profile or not re.fullmatch(r"gpu-lease-[0-9a-f]{16}", workspace_unit)):
        raise ValueError("无法使用指定的历史工作目录。")
    unit = workspace_unit or "gpu-lease-" + secrets.token_hex(8)
    req = dict(target=target, host_cfg=cfg, unit=unit, key=ed25519(key), seconds=seconds, demo=demo, gpus=gpus,
               memory=memory, cpu=cpu, extra_dir_ids=[] if demo else selected_ids,
               session=base64.b64encode((HERE / "restricted_session.py").read_bytes()).decode())
    if workspace_unit:
        req["reuse_workspace"] = True
    if managed:
        req["timer"] = base64.b64encode((HERE / "lease_timer.py").read_bytes()).decode()
    if profile is not None:
        if not managed or not re.fullmatch(r"gpu-link-[0-9a-f]{24}", profile_id):
            raise ValueError("连接配置错误。")
        req.update(profile_id=profile_id, issuer=ed25519(profile["issuer"]),
                   host_private=profile["host_private"], host_public=ed25519(profile["host_public"]))
    # The per-record host key travels only inside the authenticated owner SSH input stream.
    script = (HERE / "start_lease.py").read_bytes() + b"\nlaunch(" + repr(req).encode() + b")\n"
    start = time.monotonic()
    info = json.loads(owner("/usr/bin/python3 -IB -", script, target=target).splitlines()[-1])
    if "gpu_error" in info:
        # Inventory checks run before any service, key or workspace is created.
        messages = {
            "timeout": "组机 nvidia-smi 读取显卡信息超时，请检查显卡驱动和负载。",
            "mismatch": "所选显卡的型号或设备编号与组机不符，请在主机管理中刷新显卡列表。",
        }
        raise RuntimeError(messages.get(info["gpu_error"], "组机显卡查询失败，请检查 nvidia-smi 和驱动。"))
    info.update(target=target, host_cfg=cfg, unit=unit, deadline=start + seconds if seconds else None,
                managed=managed, revision=0, gpus=gpus, memory=memory, cpu=cpu)
    try:
        if profile is not None:
            if info["host"] != req["host_public"]:
                raise ValueError("组机返回的主机身份不匹配，已中止开通。")
            info.update(profile_id=profile_id, certificate=profile["certificate"])
        yield info
    finally:
        if not info.get("skip_exit_cleanup"):
            end = owner(f'RD="${{XDG_RUNTIME_DIR:-/run/user/$(id -u)}}"; '
                        f'if systemctl --user is-active --quiet {unit}; then '
                        f'systemctl --user stop {unit}; fi; '
                        f'for i in 1 2 3 4 5 6 7 8 9 10; do '
                        f'if [ ! -e "$RD/{unit}" ]; then echo clean; break; fi; sleep 0.15; done', target=target)
            if end != "clean":
                raise RuntimeError("Verify lease cleanup: " + unit)
            print("Temporary service and key directory removed.", flush=True)


def timer_request(unit, revision=None, seconds=None, *, gpus=None, target):
    """Only the owner's authenticated SSH session can reach the per-unit control path."""
    if not re.fullmatch(r"gpu-lease-[a-f0-9]{16}", unit):
        raise ValueError("Invalid unit")
    if gpus is not None:
        if type(revision) is not int or revision < 1:
            raise ValueError("Invalid revision")
        validate_cards(target, gpus)
        request = ["gpus", revision, gpus]
    elif revision is not None:
        if type(revision) is not int or revision < 1 or type(seconds) is not int or not 0 <= seconds <= 31536000:
            raise ValueError("Invalid duration")
        request = ["change", revision, seconds]
    else:
        request = ["keep"]
    script = b"""
import os, sys, socket
runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
path = os.path.join(runtime_dir, sys.argv[1], "timer.sock")
with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
    client.settimeout(6)
    client.connect(path)
    client.send(PAYLOAD)
    print(client.recv(512).decode())
""".replace(b"PAYLOAD", repr(json.dumps(request).encode()).encode())
    result = json.loads(owner("/usr/bin/python3 -IB - " + unit, script, target=target).splitlines()[-1])
    rev, unlimited, left = result[0], result[1], result[2]
    remote_gpus = result[3] if len(result) > 3 else None
    if gpus is not None:
        if revision != rev or remote_gpus != gpus or left <= 0:
            raise RuntimeError("未确认新的显卡权限，请核实授权状态。")
    elif revision is not None:
        if revision != rev or unlimited != (seconds == 0) or left <= 0:
            raise RuntimeError("未确认新时限，请核实授权状态。")
    elif left <= 0:
        raise RuntimeError("授权已到期。")
    return rev, unlimited, left, remote_gpus


async def pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


def _norm_ip(raw_ip: str) -> str:
    s = str(raw_ip or "").split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(s)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return str(addr)
    except ValueError:
        return s


def _lan_wildcard_allowed(client_ip: str, bind_ip: str = "") -> bool:
    try:
        c = ipaddress.ip_address(_norm_ip(client_ip))
    except ValueError:
        return False
    b = None
    if bind_ip:
        try:
            b = ipaddress.ip_address(_norm_ip(bind_ip))
        except ValueError:
            b = None
    if c.is_loopback:
        return b is not None and b.is_loopback
    if isinstance(c, ipaddress.IPv4Address):
        return c.is_private and not c.is_link_local
    if c.is_link_local or c.is_multicast or c.is_unspecified:
        return False
    if c.is_private:
        return True
    if isinstance(b, ipaddress.IPv6Address):
        return c in ipaddress.IPv6Network((b, 48), strict=False)
    return False


async def relay(reader, writer, info, peer):
    import asyncio
    import subprocess as sp
    import platform_compat

    proc = None
    up_writer = None
    tasks = []
    try:
        addr = writer.get_extra_info("peername")
        if not addr or (info["deadline"] is not None and time.monotonic() >= info["deadline"]):
            return
        client_ip = _norm_ip(addr[0])
        sockname = writer.get_extra_info("sockname")
        bind_ip = _norm_ip(sockname[0]) if sockname else ""
        if peer == "*":
            if not _lan_wildcard_allowed(client_ip, bind_ip):
                return
        elif client_ip != _norm_ip(peer):
            return
        cfg = info.get("host_cfg") or target_config(info["target"])
        if hosts_store.is_local_host(cfg):
            # Direct loopback forward on Linux GPU host: zero SSH hop!
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", int(info["port"]))
            tasks = [asyncio.create_task(pipe(reader, up_writer)),
                     asyncio.create_task(pipe(up_reader, writer))]
        else:
            ssh_cmd = hosts_store.ssh_base_args(cfg)
            proc = await asyncio.create_subprocess_exec(
                *ssh_cmd, "-W", f"127.0.0.1:{info['port']}", cfg["ssh_host"],
                stdin=sp.PIPE, stdout=sp.PIPE, **platform_compat.sp_kwargs())
            tasks = [asyncio.create_task(pipe(reader, proc.stdin)),
                     asyncio.create_task(pipe(proc.stdout, writer))]
        timeout = None if info.get("managed") else max(0, info["deadline"] - time.monotonic())
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED, timeout=timeout)
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()
        if up_writer is not None:
            try:
                up_writer.close()
            except Exception:
                pass
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            await proc.wait()


def test_key(path):
    import subprocess as sp

    sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path], check=True)
    return path.with_suffix(".pub").read_text(encoding="utf-8")


def write_profile(folder, info, bind, port, client_private=None):
    # For external grants client_private is None (no private keys).
    # For same-account self-use grants, client_private may be bundled once into the ZIP only.
    alias = info.get("profile_id", info["unit"])
    cfg = info.get("host_cfg") or target_config(info["target"])
    user = cfg["user"]
    default_ssh_alias = cfg.get("default_ssh_alias") or hosts_store.sanitize_alias(cfg["id"])
    certificate = "    CertificateFile ./client-cert.pub\n" if "profile_id" in info else ""
    key_line = "    IdentityFile ./id_ed25519_self\n" if client_private else "    IdentityFile ~/.ssh/gpu_once\n"
    address = ipaddress.ip_address(bind)
    config = f"""Host gpu
    HostName {address}
    User {user}
    Port {port}
    HostKeyAlias {alias}
{key_line}{certificate}    IdentitiesOnly yes
    StrictHostKeyChecking yes
    UserKnownHostsFile ./known_hosts
    UpdateHostKeys no
    PasswordAuthentication no
    ForwardAgent no
    ForwardX11 no
    ServerAliveInterval 15
    ServerAliveCountMax 2
"""
    folder.mkdir(mode=0o700)
    (folder / "config").write_text(config, encoding="ascii")
    (folder / "known_hosts").write_text(f"{alias} {ed25519(info['host'])}\n", encoding="ascii")
    if "profile_id" in info:
        (folder / "client-cert.pub").write_text(info["certificate"] + "\n", encoding="ascii")
    if client_private:
        (folder / "id_ed25519_self").write_text(client_private, encoding="ascii")
        fix_acl = b'icacls id_ed25519_self /inheritance:r /grant:r "%USERNAME%:(R)" >nul 2>nul\r\n'
    else:
        fix_acl = b""
    (folder / "login.cmd").write_bytes(
        b'@echo off\r\ncd /d "%~dp0"\r\n' + fix_acl + b'ssh -F config gpu\r\nif errorlevel 1 pause\r\n')
    (folder / "submit.cmd").write_bytes(
        b'@echo off\r\nif "%~1"=="" (echo Drop a .py file here. & pause & exit /b 1)\r\n'
        b'set "job=%~f1"\r\ncd /d "%~dp0"\r\n' + fix_acl + b'ssh -F config -T gpu python - < "%job%"\r\npause\r\n')
    has_cert = "true" if "profile_id" in info else "false"
    has_self_key = "true" if client_private else "false"
    installer = f"""@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "DEF_ALIAS={default_ssh_alias}"
set "ALIAS=%~1"
if not "%ALIAS%"=="" goto :got_alias
echo ==============================================================
echo  Register this GPU link into native SSH (~/.ssh/config)
echo  After setup, run "ssh <alias>" from any terminal or VS Code.
echo ==============================================================
set /p "ALIAS=Enter SSH alias [default: %DEF_ALIAS%]: "
if "%ALIAS%"=="" set "ALIAS=%DEF_ALIAS%"
:got_alias
set "GPU_SCRIPT=%~f0"
set "GPU_ALIAS=%ALIAS%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$c=[IO.File]::ReadAllText($env:GPU_SCRIPT,[Text.Encoding]::UTF8); $m='#PS_'+'BEGIN#'; & ([scriptblock]::Create($c.Substring($c.LastIndexOf($m)+$m.Length)))"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo Failed to install SSH config.
if "%~1"=="" pause
exit /b %RC%
#PS_BEGIN#
$ErrorActionPreference = 'Stop'
$alias = $env:GPU_ALIAS.Trim()
if ($alias -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{{0,31}}$') {{
    throw ('Invalid SSH alias (letters/digits/._- only): ' + $alias)
}}
$ssh = Join-Path $env:USERPROFILE '.ssh'
$dir = Join-Path $ssh ('gpu-links\\' + $alias)
New-Item -ItemType Directory -Force -Path $dir | Out-Null
Copy-Item -LiteralPath '.\\known_hosts' -Destination (Join-Path $dir 'known_hosts') -Force
$certLine = ''
if (${has_cert} -and (Test-Path -LiteralPath '.\\client-cert.pub')) {{
    $cp = Join-Path $dir 'client-cert.pub'
    Copy-Item -LiteralPath '.\\client-cert.pub' -Destination $cp -Force
    $certLine = '    CertificateFile "' + ($cp -replace '\\\\', '/') + '"' + "`n"
}}
if (${has_self_key} -and (Test-Path -LiteralPath '.\\id_ed25519_self')) {{
    $kp = Join-Path $dir 'id_ed25519_self'
    if (Test-Path -LiteralPath $kp) {{ & icacls $kp /grant:r ($env:USERNAME + ':(F)') | Out-Null; Remove-Item -LiteralPath $kp -Force }}
    Copy-Item -LiteralPath '.\\id_ed25519_self' -Destination $kp -Force
    & icacls $kp /inheritance:r /grant:r ($env:USERNAME + ':(R)') | Out-Null
    $idLine = '    IdentityFile "' + ($kp -replace '\\\\', '/') + '"'
}} else {{
    $idLine = '    IdentityFile ~/.ssh/gpu_once'
}}
$kh = (Join-Path $dir 'known_hosts') -replace '\\\\', '/'
$start = '# >>> GPU-LINK ' + $alias + ' >>>'
$end = '# <<< GPU-LINK ' + $alias + ' <<<'
$lines = New-Object System.Collections.Generic.List[string]
$lines.Add($start)
$lines.Add("Host $alias")
$lines.Add("    HostName {address}")
$lines.Add("    User {user}")
$lines.Add("    Port {port}")
$lines.Add("    HostKeyAlias {alias}")
$lines.Add($idLine)
if ($certLine) {{ $lines.Add($certLine.TrimEnd("`r", "`n")) }}
$lines.Add("    IdentitiesOnly yes")
$lines.Add("    StrictHostKeyChecking yes")
$lines.Add("    UserKnownHostsFile `"$kh`"")
$lines.Add("    UpdateHostKeys no")
$lines.Add("    PasswordAuthentication no")
$lines.Add("    ForwardAgent no")
$lines.Add("    ForwardX11 no")
$lines.Add("    ServerAliveInterval 15")
$lines.Add("    ServerAliveCountMax 2")
$lines.Add($end)
$block = $lines -join "`n"
$cfg = Join-Path $ssh 'config'
$cur = if (Test-Path -LiteralPath $cfg) {{ [IO.File]::ReadAllText($cfg, [Text.Encoding]::UTF8) }} else {{ '' }}
$pat = '(?ms)^' + [regex]::Escape($start) + '.*?^' + [regex]::Escape($end) + '\\r?\\n?'
$clean = [regex]::Replace($cur, $pat, '').TrimEnd()
$next = if ($clean) {{ $clean + "`n`n" + $block + "`n" }} else {{ $block + "`n" }}
[IO.File]::WriteAllText($cfg, $next, (New-Object Text.UTF8Encoding($false)))
Write-Host ("Installed native SSH alias: " + $alias)
Write-Host ("Config updated: " + $cfg)
Write-Host ("Now run anywhere or in VS Code Remote-SSH: ssh " + $alias)
"""
    (folder / "install-ssh.cmd").write_bytes(installer.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))


async def serve(info, bind, peer, port, demo=None):
    import asyncio

    pending = set()

    def accepted(reader, writer):
        task = asyncio.create_task(relay(reader, writer, info, peer))
        pending.add(task)
        task.add_done_callback(pending.discard)

    server = await asyncio.start_server(accepted, bind, port, limit=65536)
    try:
        actual = server.sockets[0].getsockname()[1]
        if demo:
            await asyncio.to_thread(demo, info, actual)
        else:
            folder = hosts_store.tmp_dir() / info["unit"]
            write_profile(folder, info, bind, actual)
            print(f"Only {peer} may connect. Stop early with Ctrl+C.")
            print(f"Work directory on the host: {info['work']}")
            for ed in info.get("extra_dirs") or []:
                print(f"Extra directory ({ed.get('name', ed['id'])}): {ed['lease_path']} -> {ed['mount']}")
            print(f"Memory GiB: {info['memory'] or 'unlimited'}, CPU quota: {info['cpu'] or 'unlimited'}")
            print(f"Client folder (no private key): {folder}")
            print("In that folder run: ssh -F config gpu", flush=True)
            while (left := info["deadline"] - time.monotonic()) > 0:
                await asyncio.sleep(min(left, 0.5))
    finally:
        server.close()
        if hasattr(server, "abort_clients"):
            server.abort_clients()
        for task in list(pending):
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()


def tailnet_addresses(peer):
    import subprocess as sp
    import platform_compat

    if ipaddress.IPv4Address(peer) not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise ValueError("Expected a Tailscale IPv4 address")
    status = json.loads(sp.check_output([platform_compat.find_exe("tailscale", "tailscale"), "status", "--json"], timeout=10,
                                        **platform_compat.sp_kwargs()))
    if status["BackendState"] != "Running" or not status["Self"]["Online"]:
        raise RuntimeError("Tailscale offline")
    device = next((p for p in (status.get("Peer") or {}).values()
                   if peer in (p.get("TailscaleIPs") or [])), None)
    if device is None:
        raise RuntimeError("The specified Tailscale peer is absent from the current network map.")
    if not device.get("Online"):
        print("The selected peer is currently offline. The timer starts now, not at first login.")
    return next(ip for ip in status["TailscaleIPs"] if ":" not in ip), peer


def main():
    import argparse
    import asyncio
    import tempfile

    configured = targets()
    default_target = next(iter(configured), "")
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode")
    test = modes.add_parser("demo")
    test.add_argument("--target", default=default_target)
    test.add_argument("--gpus", default="0")
    live = modes.add_parser("open", help="Opt in to one known Tailscale peer. No public listener.")
    live.add_argument("--target", default=default_target)
    live.add_argument("--gpus", default="0")
    live.add_argument("--memory-gib", type=int, choices=(0, 8, 16, 24, 32, 64, 128), default=24, help="0 = no additional RAM cap")
    live.add_argument("--cpu-cores", type=int, choices=(0, 2, 4, 8, 12, 16, 24, 32), default=8, help="0 = no additional CPU cap")
    live.add_argument("--extra-dir", action="append", default=[], help="Include configured extra directory ID (repeatable)")
    live.add_argument("--share", action="store_true", help="Legacy alias to include the first configured extra directory")
    live.add_argument("--peer", required=True)
    live.add_argument("--pub", type=Path, required=True)
    live.add_argument("--minutes", required=True, type=int)
    args = cli.parse_args()
    target = getattr(args, "target", "") or default_target
    if not target:
        cli.error("请先在 data/hosts.json 配置至少一台主机。")
    cfg = target_config(target)
    if args.mode == "open":
        if not 1 <= args.minutes <= 1440 or args.pub.suffix.lower() != ".pub":
            cli.error("Provide a .pub and 1 to 1440 minutes.")
        bind, peer = tailnet_addresses(args.peer)
        key = args.pub.read_text(encoding="utf-8-sig")
        extra_ids = list(args.extra_dir) if args.extra_dir else None
        with lease(key, args.minutes * 60, False, args.gpus, args.memory_gib, args.cpu_cores,
                   args.share, extra_dir_ids=extra_ids, target=target) as info:
            asyncio.run(serve(info, bind, peer, cfg["port"]))
    else:
        from gateway.verify import verify
        with tempfile.TemporaryDirectory(prefix="gpu-lease-", dir=hosts_store.tmp_dir()) as tmp:
            folder = Path(tmp)
            key = test_key(folder / "borrower")
            test_key(folder / "other")
            with lease(key, 32, True, getattr(args, "gpus", "0"), target=target) as info:
                asyncio.run(serve(info, "127.0.0.1", "127.0.0.1", 0,
                                  lambda i, p: verify(folder, i, p, lambda cmd: owner(cmd, target=target), write_profile)))
        print("Demo passed. No external listener or borrower key retained.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
