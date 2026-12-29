"""Read-only checks for the portable multi-host GPU relay. No key generation or new listener."""
from pathlib import Path
import json
import os
import shutil
import subprocess as sp
import sys


def require(value, message):
    if not value:
        raise RuntimeError(message)


REMOTE_CHECK = r"""
import json, os, pwd, shutil, subprocess as sp, sys
import xml.etree.ElementTree as ET
from pathlib import Path

def run_check(cfg):
    username = cfg["user"]
    expected_home = cfg["home"]
    workspace_path = cfg.get("workspace_root") or expected_home
    expected_count = int(cfg["gpu_count"])
    model = str(cfg.get("gpu_model") or "").strip()
    extra_dirs = list(cfg.get("extra_dirs") or [])
    if not extra_dirs and cfg.get("share_path"):
        extra_dirs = [{"id": "Share", "name": "Share", "path": str(cfg["share_path"]).strip(),
                       "require_mount": bool(cfg.get("share_require_mount", False))}]
    ro_binds = cfg.get("readonly_binds") or []

    home = Path.home()
    assert os.getuid() != 0 and pwd.getpwuid(os.getuid()).pw_name == username, "SSH 账号不符"
    assert str(home) == expected_home and str(home.resolve()) == expected_home, "HOME 目录不符"
    runtime_str = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    assert Path(runtime_str) == Path("/run/user") / str(os.getuid()) and Path(runtime_str).is_dir(), "缺少用户运行目录"
    workspace = Path(workspace_path)
    assert workspace.exists() and workspace.is_dir() and workspace.resolve(strict=True) == workspace, "工作父目录不可用或被重定向: " + workspace_path
    assert os.access(workspace, os.W_OK), "工作父目录不可写: " + workspace_path
    required_paths = ["/usr/sbin/sshd", "/usr/bin/bwrap"]
    for b in ro_binds:
        required_paths.append(b["src"])
    for p in required_paths:
        assert Path(p).exists(), "缺少 " + p
    assert any(Path(p).is_file() for p in ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", "/usr/lib/ssh/sftp-server")), "缺少 OpenSSH sftp-server"
    for exe in ("systemd-run", "systemctl", "journalctl", "ssh-keygen", "nvidia-smi"):
        assert shutil.which(exe), "缺少 " + exe
    assert sys.version_info >= (3, 10), "需要 Python 3.10 及以上"
    assert not sp.run(["systemctl", "--user", "show", "--property=Version", "--value"],
                      stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5).returncode, "用户级 systemd 服务不可用"
    is_wsl_dxg = (not Path("/dev/nvidiactl").is_char_device()) and Path("/dev/dxg").is_char_device()
    assert is_wsl_dxg or all(Path("/dev/nvidia" + x).is_char_device() for x in ("ctl", "-uvm")), "GPU 控制设备不可用"
    inventory = ET.fromstring(sp.check_output(["nvidia-smi", "-q", "-x"], timeout=7)).findall("gpu")
    by_minor = {}
    for i, dev in enumerate(inventory):
        minor = (dev.findtext("minor_number") or "").strip()
        by_minor[minor if minor.isdigit() else str(i)] = dev
    check_model = bool(model) and (" / " not in model)
    cards = []
    devices = cfg.get("gpu_inventory") or []
    indices = [d["index"] for d in devices] if len(devices) == expected_count else range(expected_count)
    for idx in indices:
        card = str(idx)
        device = by_minor.get(card)
        if (device is not None
                and (not check_model or model in device.findtext("product_name", ""))
                and (is_wsl_dxg or Path("/dev/nvidia" + card).is_char_device())):
            cards.append(card)
    assert cards, f"未检测到可用的显卡设备或编号不匹配"
    def _find_mount_root(p):
        cur = p
        while cur != cur.parent and not cur.is_mount():
            cur = cur.parent
        return cur

    extra_results = []
    root_dev = Path("/").stat().st_dev
    home_dev = home.stat().st_dev
    for ed in extra_dirs:
        p = Path(ed["path"])
        ok = p.is_dir() and p.resolve() == p and os.access(p, os.W_OK)
        if ok and ed.get("require_mount"):
            mp = _find_mount_root(p)
            st_dev = p.stat().st_dev
            ok = (mp != Path("/") and st_dev == mp.stat().st_dev and st_dev != home_dev and st_dev != root_dev)
        extra_results.append(dict(id=ed["id"], name=ed.get("name") or ed["id"], path=ed["path"], ok=ok))
    return dict(cards=cards, extra_dirs=extra_results, workspace=str(workspace))
"""


def check_target(gateway, target):
    import hosts_store
    import platform_compat
    cfg = hosts_store.get_host(target)
    if not hosts_store.is_local_host(cfg):
        ssh_cmd = [platform_compat.find_exe("ssh", "ssh"), "-T", "-G"]
        resolved_cfg = hosts_store.resolve_ssh_config_path(cfg.get("ssh_config") or "")
        if resolved_cfg:
            require(Path(resolved_cfg).is_file(), f"找不到自定义 SSH 配置文件：{resolved_cfg}")
            ssh_cmd.extend(["-F", resolved_cfg])
        ssh_cmd.append(cfg["ssh_host"])
        spec = sp.check_output(ssh_cmd, stdin=sp.DEVNULL, stderr=sp.DEVNULL, timeout=6, **platform_compat.sp_kwargs()).decode(errors="replace")
        lines = spec.splitlines()
        require(f"user {cfg['user']}" in lines and f"hostname {cfg['ssh_host']}" not in lines,
                f"请先配置 SSH 别名 {cfg['ssh_host']} 和 {cfg['user']} 账号。")
    script = REMOTE_CHECK + f"\ntry:\n    print(json.dumps(run_check({cfg!r}), ensure_ascii=True))\nexcept Exception as err:\n    print(json.dumps(dict(error=str(err)), ensure_ascii=True))\n"
    cmd, env = gateway.owner_python_cmd(target)
    res = sp.run(cmd, input=script.encode("utf-8"), env=env, stdout=sp.PIPE, stderr=sp.PIPE, timeout=16, **platform_compat.sp_kwargs())
    require(res.returncode == 0, f"{target} 检查失败：{(res.stderr or res.stdout).decode(errors='replace').strip()[:200]}")
    data = json.loads(res.stdout.decode(errors="replace").splitlines()[-1])
    require("error" not in data, f"{target} 检查失败，{data.get('error', '')}")
    model_str = cfg.get("gpu_model") or "GPU"
    mode_tag = "本机宿主" if hosts_store.is_local_host(cfg) else f"SSH:{cfg['ssh_host']}"
    print(f"通过  {target}（{cfg['label']}，{mode_tag}，{model_str}，TCP {cfg['port']}）登录与服务依赖，检测到 GPU {', '.join(data['cards'])}")
    if len(data["cards"]) < cfg["gpu_count"]:
        print(f"提醒  {target} 仅检测到 {len(data['cards'])}/{cfg['gpu_count']} 张显卡，建议在「主机管理」刷新显卡列表。")
    extras_checked = data.get("extra_dirs") or []
    if extras_checked:
        for item in extras_checked:
            print(f"通过  {target} 附加目录「{item['name']}」({item['path']}) 检查" if item["ok"]
                  else f"提醒  {target} 附加目录「{item['name']}」({item['path']}) 当前不可用，新建授权时请取消勾选该目录。")
    else:
        print(f"通过  {target} 主工作根目录 {data['workspace']} 检查（未配置附加目录）")


def check(selected=None):
    require(sys.version_info >= (3, 10), "请使用 Python 3.10 及以上版本。")
    app = Path(__file__).resolve().parent
    if str(app) not in sys.path:
        sys.path.insert(0, str(app))
    import platform_compat
    req_files = [
        "hosts_store.py", "platform_compat.py", "ssh_scanner.py", "backend.py", "leases.py",
        "file_console.py", "file_probe.py", "monitor_console.py", "request_info.py", "client_profile.py",
        "gateway/access.py", "gateway/start_lease.py", "gateway/lease_timer.py", "gateway/restricted_session.py",
    ]
    if platform_compat.IS_WINDOWS:
        req_files.insert(0, "../GPU 共享管理器.exe")
    for path in req_files:
        require((app / path).is_file(), "缺少 " + path + "，请完整解压程序包。")
    for item in ("ssh", "ssh-keygen"):
        exe = platform_compat.find_exe(item, "")
        require(exe and shutil.which(exe), "系统找不到 " + item + "，请先安装 OpenSSH 客户端。")
    print("通过  程序文件与依赖")

    import hosts_store
    from leases import gateway
    hosts = hosts_store.load_hosts()
    print("数据目录 ", hosts_store.data_dir())
    if not hosts:
        print("提醒  尚未在 data/hosts.json 配置任何主机。可通过界面「主机管理」或运行 `gpu-share host add-local` / `gpu-share host scan` 添加。")
        return

    targets = selected or list(hosts)
    for target in targets:
        require(target in hosts, f"未知目标 {target}，当前已配置：{', '.join(hosts)}。")
    ts_bin = shutil.which("tailscale.exe") or shutil.which("tailscale")
    if ts_bin:
        try:
            status = json.loads(sp.check_output([ts_bin, "status", "--json"], stdin=sp.DEVNULL, timeout=10, **platform_compat.sp_kwargs()))
            if status.get("BackendState") == "Running" and status.get("Self", {}).get("Online"):
                ip = next((v for v in status.get("TailscaleIPs", []) if ":" not in v), None)
                if ip:
                    print("通过  Tailscale 已在线，地址", ip)
                else:
                    print("提醒  Tailscale 尚未取得 IPv4（仍可使用局域网直连模式）。")
            else:
                print("提醒  Tailscale 未在线（跨网共享需登录 Tailscale；同局域网可使用局域网直连）。")
        except Exception:
            print("提醒  无法查询 Tailscale 状态（同局域网仍可使用局域网直连）。")
    else:
        print("提醒  未检测到 Tailscale（同局域网仍可使用局域网直连）。")
    failures = []
    for target in targets:
        try:
            check_target(gateway, target)
        except sp.SubprocessError:
            msg = f"{target} 连接检查未通过。请核实组机网络、主机指纹、SSH 密钥与代理。"
            print("未通过 ", msg)
            failures.append(msg)
        except Exception as exc:
            msg = str(exc)[:250]
            print("未通过 ", msg)
            failures.append(msg)
    if failures:
        raise RuntimeError(f"共有 {len(failures)} 台目标主机未通过检查。")
    ports = " / ".join(str(hosts[t]["port"]) for t in targets)
    print(f"基础检查完成。没有开通授权。请按 00 指南再验证实际连接、端口权限（{ports}）与可用空间。")


if __name__ == "__main__":
    try:
        check(sys.argv[1:])
    except sp.SubprocessError:
        print("连接检查未通过。请核实 Tailscale、组机网络、主机指纹、SSH 密钥与代理。")
        sys.exit(1)
    except Exception as exc:
        print("未通过  " + str(exc)[:250])
        sys.exit(1)
