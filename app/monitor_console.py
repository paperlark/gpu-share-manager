"""Built-in real-time GPU monitor + local rolling history for both Provider hosts and Borrower SSH links."""
import base64
import json
import os
from pathlib import Path
import re
import secrets
import subprocess as sp
import sys
import time
import zlib

import borrower_tools
import hosts_store
from leases import gateway
import platform_compat

HIDDEN = platform_compat.HIDDEN
SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_HISTORY_AGE_SEC = 7 * 86400
MAX_HISTORY_POINTS = 2000

REMOTE_HOST_LIVE = r"""
import json, os, pwd, subprocess as sp, time

def run(cmd, timeout=12):
    return sp.run(cmd, capture_output=True, text=True, timeout=timeout)

def owner_of(pid):
    try:
        with open(f"/proc/{pid}/status", "r", errors="replace") as f:
            for line in f:
                if line.startswith("Uid:"):
                    uid = int(line.split()[1])
                    try:
                        return pwd.getpwuid(uid).pw_name
                    except KeyError:
                        return f"uid:{uid}"
    except OSError:
        pass
    return "?"

def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0

def run_live():
    gout = run([
        "nvidia-smi",
        "--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit",
        "--format=csv,noheader,nounits"
    ], timeout=10).stdout
    gpus = []
    uuid_map = {}
    for line in gout.splitlines():
        parts = [c.strip() for c in line.split(",")]
        if len(parts) < 8:
            continue
        idx = int(parts[0])
        entry = {
            "index": idx,
            "name": parts[2],
            "util": int(round(num(parts[3]))),
            "mem_used": int(round(num(parts[4]))),
            "mem_total": int(round(num(parts[5]))),
            "temp": int(round(num(parts[6]))),
            "power": int(round(num(parts[7]))),
            "power_limit": int(round(num(parts[8]))) if len(parts) > 8 else 0,
            "users": {},
        }
        gpus.append(entry)
        uuid_map[parts[1]] = entry

    procs = []
    pout = run([
        "nvidia-smi",
        "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
        "--format=csv,noheader,nounits"
    ], timeout=10).stdout
    for line in pout.splitlines():
        parts = [c.strip() for c in line.split(",")]
        if len(parts) < 4 or parts[0] not in uuid_map:
            continue
        pid = parts[1]
        pname = os.path.basename(parts[2]) if parts[2] else "process"
        mem = int(round(num(parts[3])))
        user = owner_of(pid)
        g = uuid_map[parts[0]]
        g["users"][user] = g["users"].get(user, 0) + mem
        procs.append({
            "gpu": g["index"],
            "pid": pid,
            "user": user,
            "name": pname[:48],
            "mem": mem,
        })

    for entry in gpus:
        entry["users"] = sorted(
            [{"user": u, "mem": m} for u, m in entry["users"].items()],
            key=lambda x: (-x["mem"], x["user"])
        )
    procs.sort(key=lambda x: (x["gpu"], -x["mem"], x["pid"]))
    print(json.dumps({
        "live": gpus,
        "procs": procs,
        "live_time": time.time(),
    }, ensure_ascii=True))
"""

REMOTE_REPORT_FETCH = r"""
import base64, json, os, subprocess as sp, zlib
from pathlib import Path

def run_report(params):
    report_dir_str = params.get("report_dir", "")
    tz_name = params.get("tz_name", "")
    regen = bool(params.get("regen", False))
    days = int(params.get("days", 7))
    regen_error = ""
    report_b64 = ""
    report_mtime = 0.0
    missing = True
    if report_dir_str:
        report_dir = Path(report_dir_str)
        if regen:
            script = report_dir / "report_html.py"
            if script.is_file():
                env = dict(os.environ, GPU_MONITOR_HOME=str(report_dir))
                if tz_name:
                    env["GPU_MONITOR_TZ"] = tz_name
                res = sp.run(["/usr/bin/python3", str(script), str(days)], capture_output=True, text=True, timeout=75, env=env)
                if res.returncode != 0:
                    regen_error = (res.stderr or res.stdout or "报告生成失败").strip()[:220]
            else:
                regen_error = "未找到 report_html.py，无法重新生成报告。"
        report_path = report_dir / "report.html"
        if report_path.is_file() and report_path.resolve(strict=True).parent == report_dir.resolve(strict=True):
            raw = report_path.read_bytes()
            report_b64 = base64.b64encode(zlib.compress(raw, 6)).decode("ascii")
            report_mtime = report_path.stat().st_mtime
            missing = False
    print(json.dumps({
        "report_z": report_b64,
        "report_mtime": report_mtime,
        "report_missing": missing,
        "regen_error": regen_error,
    }, ensure_ascii=True))
"""


def emit(kind, **kw):
    print(json.dumps(dict(kind=kind, **kw), ensure_ascii=True), flush=True)


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _history_path(source_kind: str, target: str) -> Path:
    safe = SAFE_KEY_RE.sub("_", f"{source_kind}_{target}").strip("_") or "default"
    mon_dir = hosts_store.data_dir() / "monitor"
    mon_dir.mkdir(parents=True, exist_ok=True)
    return mon_dir / f"{safe}.jsonl"


def _append_and_load_history(source_kind: str, target: str, ts: float, gpus: list, window_sec: int = 3600) -> list:
    path = _history_path(source_kind, target)
    sample = {
        "t": round(float(ts), 1),
        "gpus": [
            {
                "i": int(g["index"]),
                "u": int(g["util"]),
                "m": int(g["mem_used"]),
                "mt": int(g["mem_total"]),
                "tp": int(g["temp"]),
                "pw": int(g.get("power", 0)),
            }
            for g in gpus
        ],
    }
    records = []
    if path.is_file():
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and "t" in obj and isinstance(obj.get("gpus"), list):
                        records.append(obj)
                except ValueError:
                    continue
        except OSError:
            records = []
    records.append(sample)
    cutoff_store = time.time() - MAX_HISTORY_AGE_SEC
    if len(records) > MAX_HISTORY_POINTS or (records and records[0]["t"] < cutoff_store):
        records = [r for r in records if r["t"] >= cutoff_store][-MAX_HISTORY_POINTS:]
        tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_text("\n".join(json.dumps(r, separators=(",", ":"), ensure_ascii=True) for r in records) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    else:
        try:
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(sample, separators=(",", ":"), ensure_ascii=True) + "\n")
        except OSError:
            pass

    if window_sec > 0:
        cutoff = float(ts) - window_sec
        filtered = [r for r in records if r["t"] >= cutoff]
    else:
        filtered = records
    # Downsample gracefully if more than 120 points for fast crisp WPF polyline rendering
    if len(filtered) > 120:
        step = (len(filtered) - 1) / 119.0
        filtered = [filtered[int(round(i * step))] for i in range(120)]
    return filtered


def _load_history_only(source_kind: str, target: str, window_sec: int = 3600) -> list:
    path = _history_path(source_kind, target)
    if not path.is_file():
        return []
    records = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and "t" in obj and isinstance(obj.get("gpus"), list):
                    records.append(obj)
            except ValueError:
                continue
    except OSError:
        return []
    if not records:
        return []
    if window_sec > 0:
        cutoff = time.time() - window_sec
        records = [r for r in records if r["t"] >= cutoff]
    if len(records) > 120:
        step = (len(records) - 1) / 119.0
        records = [records[int(round(i * step))] for i in range(120)]
    return records


def sample_host_live(target: str, window_sec: int = 3600) -> dict:
    cfg = hosts_store.get_host(target)
    report_dir = cfg.get("monitor_dir") or ""
    script = REMOTE_HOST_LIVE + "\ntry:\n    run_live()\nexcept Exception as exc:\n    print(json.dumps({'error': str(exc)[:240]}, ensure_ascii=True))\n"
    cmd, env = gateway.owner_python_cmd(target)
    result = sp.run(
        cmd,
        input=script.encode("utf-8"),
        env=env,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        timeout=20,
        **platform_compat.sp_kwargs(),
    )
    if result.returncode:
        raise ValueError(f"无法连接 {target} 获取显卡状态，请检查中转网络与 SSH 登录。")
    lines = result.stdout.decode(errors="replace").splitlines()
    data = json.loads(lines[-1]) if lines else {}
    if "error" in data:
        raise ValueError(data["error"])

    gpus = data.get("live", [])
    procs = data.get("procs", [])
    ts = float(data.get("live_time", time.time()))
    history = _append_and_load_history("host", target, ts, gpus, window_sec=window_sec)
    return {
        "source_kind": "host",
        "target": target,
        "live": gpus,
        "procs": procs,
        "spaces": [],
        "live_time": ts,
        "history": history,
        "report_configured": bool(report_dir),
    }


def fetch_host_live(target: str, window_sec: int = 3600, seq: int = 0):
    emit("sample", seq=seq, **sample_host_live(target, window_sec=window_sec))


def sample_link_live(alias: str, window_sec: int = 3600) -> dict:
    alias = str(alias or "").strip()
    if not borrower_tools.ALIAS_RE.fullmatch(alias):
        raise ValueError("SSH 别名无效。")
    links = {x["alias"]: x for x in borrower_tools.list_imported_links()}
    if alias not in links:
        raise ValueError(f"未找到已导入的连接：{alias}")

    remote_cmd = (
        "nvidia-smi --query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,"
        "temperature.gpu,power.draw,power.limit --format=csv,noheader,nounits; "
        "echo '___PROCS___'; "
        "nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory "
        "--format=csv,noheader,nounits 2>/dev/null || true; "
        "echo '___SPACE___'; "
        "(set -f; if [ -n \"$GPU_EXTRA_DIRS\" ]; then IFS=:; df -B1 -P \"$HOME\" $GPU_EXTRA_DIRS; else df -B1 -P \"$HOME\"; fi) 2>/dev/null || true"
    )
    cfg_path = borrower_tools._ssh_dir() / "config"
    ssh_bin = platform_compat.find_exe("ssh", "ssh")
    is_et = links[alias].get("net_mode") == "easytier"
    ct = "18" if is_et else "8"
    to = 32 if is_et else 18
    res = sp.run(
        [ssh_bin, "-F", str(cfg_path), "-T", "-oBatchMode=yes", f"-oConnectTimeout={ct}", alias, remote_cmd],
        stdin=sp.DEVNULL,
        capture_output=True,
        timeout=to,
        **platform_compat.sp_kwargs(),
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).decode(errors="replace").strip()
        raise ValueError(f"无法连接到 {alias}（请确认网络连通且机主授权正在生效）：{err[:180]}")

    text = res.stdout.decode(errors="replace")
    part_gpu, rest = text.split("___PROCS___", 1) if "___PROCS___" in text else (text, "")
    part_proc, part_space = rest.split("___SPACE___", 1) if "___SPACE___" in rest else (rest, "")

    gpus = []
    uuid_map = {}
    for line in part_gpu.splitlines():
        parts = [c.strip() for c in line.split(",")]
        if len(parts) < 8:
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        entry = {
            "index": idx,
            "name": parts[2],
            "util": int(round(_num(parts[3]))),
            "mem_used": int(round(_num(parts[4]))),
            "mem_total": int(round(_num(parts[5]))),
            "temp": int(round(_num(parts[6]))),
            "power": int(round(_num(parts[7]))),
            "power_limit": int(round(_num(parts[8]))) if len(parts) > 8 else 0,
            "users": [],
        }
        gpus.append(entry)
        uuid_map[parts[1]] = entry

    procs = []
    for line in part_proc.splitlines():
        parts = [c.strip() for c in line.split(",")]
        if len(parts) < 4 or parts[0] not in uuid_map:
            continue
        g = uuid_map[parts[0]]
        pname = os.path.basename(parts[2]) if parts[2] else "process"
        mem = int(round(_num(parts[3])))
        procs.append({
            "gpu": g["index"],
            "pid": parts[1],
            "user": "我的任务",
            "name": pname[:48],
            "mem": mem,
        })
    for g in gpus:
        mine = sum(p["mem"] for p in procs if p["gpu"] == g["index"])
        if mine > 0:
            g["users"] = [{"user": "我的任务", "mem": mine}]

    spaces = []
    for line in part_space.strip().splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 6:
            try:
                total_b = int(parts[1])
                used_b = int(parts[2])
                avail_b = int(parts[3])
                pct = int(round((used_b / total_b) * 100)) if total_b > 0 else 0
                spaces.append({
                    "mount": parts[5],
                    "avail_gib": round(avail_b / (1024 ** 3), 1),
                    "total_gib": round(total_b / (1024 ** 3), 1),
                    "used_pct": max(0, min(100, pct)),
                })
            except ValueError:
                pass

    ts = time.time()
    history = _append_and_load_history("link", alias, ts, gpus, window_sec=window_sec)
    return {
        "source_kind": "link",
        "target": alias,
        "live": gpus,
        "procs": procs,
        "spaces": spaces,
        "live_time": ts,
        "history": history,
        "report_configured": False,
    }


def fetch_link_live(alias: str, window_sec: int = 3600, seq: int = 0):
    emit("sample", seq=seq, **sample_link_live(alias, window_sec=window_sec))


def fetch_external_report(target: str, regen: bool = False, days: int = 7, seq: int = 0):
    cfg = hosts_store.get_host(target)
    if type(regen) is not bool or type(days) is not int or days not in (0, 7, 30):
        raise ValueError("报告参数无效。")
    report_dir = cfg.get("monitor_dir") or ""
    tz_name = cfg.get("monitor_tz") or ""
    if not report_dir:
        raise ValueError("该主机未配置外部 report.html 目录。")
    params = dict(report_dir=report_dir, tz_name=tz_name, regen=regen, days=days)
    script = REMOTE_REPORT_FETCH + f"\ntry:\n    run_report({params!r})\nexcept Exception as exc:\n    print(json.dumps({{'error': str(exc)[:240]}}, ensure_ascii=True))\n"
    cmd, env = gateway.owner_python_cmd(target)
    result = sp.run(
        cmd,
        input=script.encode("utf-8"),
        env=env,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        timeout=95 if regen else 24,
        **platform_compat.sp_kwargs(),
    )
    if result.returncode:
        raise ValueError(f"无法连接 {target} 拉取 report.html。")
    lines = result.stdout.decode(errors="replace").splitlines()
    data = json.loads(lines[-1]) if lines else {}
    if "error" in data:
        raise ValueError(data["error"])

    out_file = ""
    if not data.get("report_missing") and data.get("report_z"):
        html = zlib.decompress(base64.b64decode(data["report_z"]))
        cache_dir = hosts_store.data_dir() / "reports"
        cache_dir.mkdir(parents=True, exist_ok=True)
        final_path = cache_dir / f"{target}-report.html"
        tmp_path = cache_dir / f"{target}-report.tmp"
        try:
            tmp_path.write_bytes(html)
            os.replace(tmp_path, final_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        out_file = str(final_path)

    emit(
        "external_report",
        seq=seq,
        target=target,
        report_file=out_file,
        report_mtime=data.get("report_mtime", 0.0),
        report_missing=bool(data.get("report_missing")),
        report_expected=report_dir + "/report.html",
        regen_error=data.get("regen_error", ""),
    )


def main():
    for line in sys.stdin:
        seq = 0
        target = ""
        try:
            data = json.loads(line.lstrip("\ufeff"))
            op = data.get("op")
            seq = int(data.get("seq", 0))
            target = str(data.get("target", ""))
            source_kind = str(data.get("source_kind", "host"))
            window_sec = int(data.get("window_sec", 3600))
            if op == "quit":
                break
            if op == "fetch_live":
                if source_kind == "link":
                    fetch_link_live(target, window_sec=window_sec, seq=seq)
                else:
                    fetch_host_live(target, window_sec=window_sec, seq=seq)
            elif op == "load_history":
                emit(
                    "history",
                    seq=seq,
                    source_kind=source_kind,
                    target=target,
                    history=_load_history_only(source_kind, target, window_sec=window_sec),
                )
            elif op == "fetch_report":
                fetch_external_report(target, bool(data.get("regen", False)), int(data.get("days", 7)), seq)
            else:
                raise ValueError("不支持的监控操作。")
        except sp.TimeoutExpired:
            emit("error", seq=seq, target=target, text="读取显卡监控超时，请检查网络或确认授权在线后重试。")
        except (KeyError, ValueError, OSError, sp.SubprocessError) as exc:
            msg = str(exc)[:220] if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else "无法获取显卡状态，请检查 SSH 连接。"
            emit("error", seq=seq, target=target, text=msg)


if __name__ == "__main__":
    main()
