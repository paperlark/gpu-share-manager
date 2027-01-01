"""Built-in real-time GPU monitor + local rolling history for both Provider hosts and Borrower SSH links."""
from bisect import bisect_left
from collections import deque
from contextlib import contextmanager
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

import hosts_store

SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_HISTORY_AGE_SEC = 30 * 86400
BLOCK_SECONDS = 300
BACKGROUND_INTERVAL = 30
GAP_SECONDS = BACKGROUND_INTERVAL * 2.5
ROLLING_SECONDS = 30 * 60
CHART_COLUMNS = 480
TARGET_REFRESH_INTERVAL = 5
MAX_BACKGROUND_WORKERS = 3
# Serialize writes to the same history within this process. A fixed set of
# locks avoids retaining host names and lets unrelated GPUs progress in parallel.
_HISTORY_LOCKS = tuple(threading.Lock() for _ in range(32))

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

def boot_time():
    try:
        with open("/proc/stat", "r", errors="replace") as f:
            for line in f:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0

def proc_times(pid, btime, clk, now):
    if btime > 0 and clk > 0:
        try:
            with open(f"/proc/{pid}/stat", "r", errors="replace") as f:
                s = f.read()
            rp = s.rfind(")")
            if rp > 0:
                fields = s[rp + 1:].split()
                if len(fields) > 19:
                    start_ts = int(btime + int(fields[19]) / clk)
                    if 946684800 < start_ts <= int(now) + 60:
                        return start_ts, max(0, int(now) - start_ts)
        except (OSError, ValueError):
            pass
    return 0, 0

def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0

def run_live(metrics_only=False):
    result = run([
        "nvidia-smi",
        "--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit",
        "--format=csv,noheader,nounits"
    ], timeout=10)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"nvidia-smi 查询失败（退出码 {result.returncode}）：{detail}")
    gpus = []
    uuid_map = {}
    for line in result.stdout.splitlines():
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
    if metrics_only:
        print(json.dumps({"live": gpus, "live_time": time.time()}, ensure_ascii=True))
        return
    pout = run([
        "nvidia-smi",
        "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
        "--format=csv,noheader,nounits"
    ], timeout=10).stdout
    now = time.time()
    btime = boot_time()
    try:
        clk = os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        clk = 100
    for line in pout.splitlines():
        parts = [c.strip() for c in line.split(",")]
        if len(parts) < 4 or parts[0] not in uuid_map:
            continue
        pid = parts[1]
        pname = os.path.basename(parts[2]) if parts[2] else "process"
        mem = int(round(num(parts[3])))
        user = owner_of(pid)
        start_ts, elapsed = proc_times(pid, btime, clk, now)
        g = uuid_map[parts[0]]
        g["users"][user] = g["users"].get(user, 0) + mem
        procs.append({
            "gpu": g["index"],
            "pid": pid,
            "user": user,
            "name": pname[:48],
            "mem": mem,
            "start_time": start_ts,
            "elapsed": elapsed,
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
    print(json.dumps(dict(kind=kind, **kw), ensure_ascii=True, separators=(",", ":")), flush=True)


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _history_path(source_kind: str, target: str) -> Path:
    # 主机 ID 和 SSH 别名允许以下划线结尾，lab 与 lab_ 必须分开存储。
    safe = SAFE_KEY_RE.sub("_", f"{source_kind}_{target}")
    mon_dir = hosts_store.data_dir() / "monitor"
    mon_dir.mkdir(parents=True, exist_ok=True)
    return mon_dir / f"{safe}.jsonl"


@contextmanager
def _history_lock(path):
    # Desktop, daemon and standalone CLI can append to the same rolling file.
    with path.with_suffix(".lock").open("a+b") as fp:
        deadline = time.monotonic() + 2
        while True:
            try:
                hosts_store.lock_file_nonblocking(fp)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        yield


def _valid_card(card):
    return (isinstance(card, dict) and isinstance(card.get("i"), int) and isinstance(card.get("u"), int)
            and isinstance(card.get("m"), int) and isinstance(card.get("mt"), int))


def _import_legacy(db, path, cutoff, dirty):
    # Keep the file lock only while taking a snapshot of the legacy file.
    try:
        with _history_lock(path):
            text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return
    empty = not db.execute("SELECT 1 FROM samples UNION ALL SELECT 1 FROM blocks LIMIT 1").fetchone()

    def inserted():
        last = None
        decode = json.JSONDecoder().decode
        cursor = db.cursor()
        for line in text.splitlines():
            try:
                obj = decode(line)
            except ValueError:
                continue
            if not (isinstance(obj, dict) and isinstance(obj.get("t"), (int, float))
                    and obj["t"] >= cutoff and isinstance(obj.get("gpus"), list) and obj["gpus"]
                    and all(map(_valid_card, obj["gpus"]))):
                continue
            t = obj["t"]
            if not cursor.execute("INSERT OR IGNORE INTO samples VALUES (?,?)", (t, line)).rowcount:
                continue
            # First import is normally ordered. Feed validated readings straight
            # into the block builder. Backfills need the complete block from SQL.
            if empty and (last is None or t > last):
                last = t
                yield obj
            else:
                dirty.add(int(t // BLOCK_SECONDS))

    db.executemany("INSERT INTO blocks VALUES (?,?)", map(_encode, _buckets(inserted())))


def _gap(left, right):
    return right.get("start", right["t"]) - left["t"] > GAP_SECONDS


def _combine(group):
    """Retain independent peaks and their real timestamps, plus the sum for the mean."""
    if len(group) == 1:
        return group[0]
    first, last = group[0], group[-1]
    gpus = []
    for cards in zip(*(r["gpus"] for r in group)):
        # One pass, retaining the first sample on ties for both timestamps.
        u = m = total = idle = 0
        max_tp = max_pw = None
        for i, g in enumerate(cards):
            if g["u"] > cards[u]["u"]:
                u = i
            if g["m"] > cards[m]["m"]:
                m = i
            total += g.get("sum_u", g["u"])
            idle += g.get("idle", g["u"] < 5)
            tp = g.get("max_tp", g.get("tp", 0))
            pw = g.get("max_pw", g.get("pw", 0))
            if max_tp is None or tp > max_tp:
                max_tp = tp
            if max_pw is None or pw > max_pw:
                max_pw = pw
        gpus.append(dict(cards[u], m=cards[m]["m"], mt=cards[m]["mt"],
                         peak_t=cards[u].get("peak_t", group[u]["t"]),
                         mem_t=cards[m].get("mem_t", group[m]["t"]),
                         sum_u=total, idle=idle, max_tp=max_tp, max_pw=max_pw))
    return dict(t=last["t"], start=first.get("start", first["t"]),
                n=sum(r.get("n", 1) for r in group), gpus=gpus)


def _buckets(records, width=BLOCK_SECONDS):
    # Never join a missing interval, or different sets of assigned devices.
    group = []
    for r in records:
        bucket = int(r["t"] // width)
        devices = [g["i"] for g in r["gpus"]]
        if group and (bucket != last_bucket or _gap(group[-1], r) or devices != last_devices):
            yield _combine(group)
            group = []
        last_bucket, last_devices = bucket, devices
        group.append(r)
    if group:
        yield _combine(group)


def _chart_width(count, span):
    if count <= CHART_COLUMNS:
        return 0
    return next((w for w in (5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
                 if w * CHART_COLUMNS >= span), 7200)


def _window(records, window_sec):
    cutoff = time.time() - (min(window_sec, MAX_HISTORY_AGE_SEC) if window_sec > 0 else MAX_HISTORY_AGE_SEC)
    visible = [r for r in records if r["t"] >= cutoff]
    if not visible:
        return []
    return _chart(records, visible, _chart_width(len(visible), visible[-1]["t"] - visible[0]["t"]))


def _chart(records, visible, width):
    if width:
        visible = _buckets(visible, width)

    # Calculate before chart bucketing, including the part of the rolling window
    # before the left edge. A break in sampling starts a new series.
    result, queues, totals = [], {}, {}
    pos = 0
    for point in visible:
        while pos < len(records) and records[pos]["t"] <= point["t"]:
            r = records[pos]
            pos += 1
            if r["t"] < point["t"] - ROLLING_SECONDS:
                continue
            for g in r["gpus"]:
                idx = g["i"]
                q = queues.get(idx)
                if q is None:
                    q = queues[idx] = deque()
                if q and (q[-1][3] != pos - 1 or r.get("start", r["t"]) - q[-1][0] > GAP_SECONDS):
                    q.clear()
                total, count = totals[idx] if q else (0, 0)
                while q and q[0][0] <= r["t"] - ROLLING_SECONDS:
                    _, value, n, _ = q.popleft()
                    total -= value
                    count -= n
                value, n = g.get("sum_u", g["u"]), r.get("n", 1)
                q.append((r["t"], value, n, pos))
                totals[idx] = total + value, count + n
        cards = []
        for g in point["gpus"]:
            total, count = totals[g["i"]]
            cards.append(dict(g, avg=round(total / count, 1)))
        result.append(dict(point, gpus=cards, gap=bool(result and _gap(result[-1], point))))
    return result


def _encode(r):
    return r["t"], json.dumps(r, separators=(",", ":"))


def _update_blocks(db, start, end):
    """Rebuild affected five-minute blocks from the original readings only."""
    db.execute("DELETE FROM blocks WHERE t>=? AND t<?", (start, end))
    rows = db.execute("SELECT payload FROM samples WHERE t>=? AND t<? ORDER BY t", (start, end))
    points = (json.loads(row[0]) for row in rows)
    db.executemany("INSERT INTO blocks VALUES (?,?)", map(_encode, _buckets(points)))


@contextmanager
def _database(path, sample=None):
    with _HISTORY_LOCKS[hash(path) % len(_HISTORY_LOCKS)]:
        with _open_history(path, sample) as db:
            yield db


@contextmanager
def _open_history(path, sample):
    import sqlite3

    # The original JSONL stays in place. If an older process is still sampling,
    # import its new lines without counting the same timestamp twice.
    db = sqlite3.connect(path.with_suffix(".sqlite3"), timeout=12)
    try:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS samples (t REAL PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS blocks (t REAL PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS legacy (mtime INTEGER)")
        cutoff = time.time() - MAX_HISTORY_AGE_SEC
        dirty = set()
        if path.is_file():
            stamp = path.stat().st_mtime_ns
            if db.execute("SELECT mtime FROM legacy").fetchone() != (stamp,):
                _import_legacy(db, path, cutoff, dirty)
                db.execute("DELETE FROM legacy")
                db.execute("INSERT INTO legacy VALUES (?)", (stamp,))
        if sample and sample["t"] >= cutoff:
            t = sample["t"]
            near = db.execute("SELECT 1 FROM samples WHERE t>? AND t<? LIMIT 1", (t-1, t+1)).fetchone()
            if not near:
                db.execute("INSERT INTO samples VALUES (?,?)", _encode(sample))
                dirty.add(int(t // BLOCK_SECONDS))
        if db.execute("DELETE FROM samples WHERE t<?", (cutoff,)).rowcount:
            db.execute("DELETE FROM blocks WHERE t<?", (cutoff,))
            dirty.add(int(cutoff // BLOCK_SECONDS))
        for k in dirty:
            _update_blocks(db, k * BLOCK_SECONDS, (k+1) * BLOCK_SECONDS)
        db.commit()
        yield db
    finally:
        db.close()


def _hourly(records, stamps):
    """Aggregate by local calendar hour, including repeated hours at DST transitions."""
    hours = {}
    for row, stamp in zip(records, stamps):
        hour = hours.setdefault(stamp, {})
        n = row.get("n", 1)
        for g in row["gpus"]:
            idx = g["i"]
            item = hour.get(idx)
            if item is None:
                item = hour[idx] = dict(i=idx, n=0, total=0, peak=0, idle=0, mem=0)
            item["n"] += n
            item["total"] += g.get("sum_u", g["u"])
            if g["u"] > item["peak"]:
                item["peak"] = g["u"]
            item["idle"] += g.get("idle", g["u"] < 5)
            if g["m"] > item["mem"]:
                item["mem"] = g["m"]
    return hours


def _local_hours(rows):
    from datetime import datetime
    from math import floor

    # Use the local calendar (including DST) without building a struct_time
    # for every block. Drop fractions before datetime rounds to microseconds.
    dates = (datetime.fromtimestamp(floor(t)) for t, _ in rows)
    return tuple((d.year, d.month, d.day, d.hour) for d in dates)


# Two hours is a multiple of every chart width. Group five-minute blocks by
# day and raw readings by two hours, so new samples only invalidate the edges.
@lru_cache(maxsize=64)
def _section(payloads, prefix, first, width, stamps):
    # Decode each section in one pass, sharing repeated JSON field names.
    records = json.loads("[" + ",".join(prefix + payloads) + "]")
    hours = _hourly(records[len(prefix):], stamps) if stamps else {}
    points = []
    if first < len(payloads):
        points = _chart(records, records[len(prefix) + first:], width)
    return points, hours


def _copy_point(row, *, card=False):
    # Ordinary readings are flat except for the GPU list. Legacy metadata can
    # contain arbitrary JSON containers and must also be detached from the cache.
    result = row.copy()
    for key, value in row.items():
        if not card and key == "gpus":
            result[key] = [_copy_point(g, card=True) for g in value]
        elif isinstance(value, (list, dict)):
            from copy import deepcopy
            result[key] = deepcopy(value)
    return result


def _merge_hours(hours, part):
    # Local hours can straddle UTC section boundaries, e.g. in half-hour zones.
    for stamp, cards in part.items():
        hour = hours.setdefault(stamp, {})
        for idx, card in cards.items():
            if idx not in hour:
                hour[idx] = card.copy()
            else:
                item = hour[idx]
                for key in ("n", "total", "idle"):
                    item[key] += card[key]
                for key in ("peak", "mem"):
                    item[key] = max(item[key], card[key])


def _series(rows, cutoff, *, blocks, include_hours):
    """Reuse only exact SQLite payloads. Other processes may write or backfill at any time."""
    size = 86400 if blocks else 7200
    start = bisect_left(rows, (cutoff,)) if cutoff is not None else len(rows)
    width = _chart_width(len(rows) - start, rows[-1][0] - rows[start][0]) if start < len(rows) else 0
    chart, hours = [], {}
    left = 0
    while left < len(rows):
        boundary = (int(rows[left][0] // size) + 1) * size
        right = bisect_left(rows, (boundary,), left + 1)
        first = min(right, max(start, left))
        # Include the entire rolling window before each section, not just its last chart point.
        before = bisect_left(rows, (rows[first][0] - ROLLING_SECONDS,), 0, left) if first < right else left
        prefix = tuple(p for _, p in rows[before:left])
        section = rows[left:right]
        payloads = tuple(p for _, p in section)
        stamps = _local_hours(section) if include_hours else ()
        # Avoid retaining unusually dense imports or very large GPU arrays.
        cacheable = sum(map(len, payloads)) + sum(map(len, prefix)) <= 1024 * 1024
        summarize = _section if cacheable else _section.__wrapped__
        points, local_hours = summarize(payloads, prefix, first - left, width, stamps)
        if points:
            if cacheable:
                points = [_copy_point(point) for point in points]
            points[0]["gap"] = bool(chart and _gap(chart[-1], points[0]))
            chart.extend(points)
        _merge_hours(hours, local_hours)
        left = right
    return chart, [dict(stamp=f"{y:04}-{m:02}-{d:02} {h:02}", gpus=list(cards.values()))
                   for (y, m, d, h), cards in hours.items()]


def history_view(source_kind, target, window_sec=3600, sample=None, *, include_hours=True):
    import sqlite3

    window = min(window_sec, MAX_HISTORY_AGE_SEC) if window_sec > 0 else MAX_HISTORY_AGE_SEC
    result = {"history": [], "hours": []}
    try:
        path = _history_path(source_kind, target)
        if not sample and not path.exists() and not path.with_suffix(".sqlite3").exists():
            return result
        with _database(path, sample) as db:
            # Map the existing SQLite pages for this read only, after the write transaction.
            db.execute("PRAGMA mmap_size=134217728").fetchone()
            now = time.time()
            since = now - window - ROLLING_SECONDS
            blocks = []
            if include_hours or window > 86400:
                start = min(since, now - 7*86400) if include_hours else since
                blocks = db.execute("SELECT t,payload FROM blocks WHERE t>=? ORDER BY t", (start,)).fetchall()
            if window <= 86400:
                samples = db.execute("SELECT t,payload FROM samples WHERE t>=? ORDER BY t", (since,)).fetchall()
        cutoff = now - window
        if blocks:
            result["history"], result["hours"] = _series(
                blocks, cutoff if window > 86400 else None, blocks=True, include_hours=include_hours)
        if window <= 86400:
            result["history"], _ = _series(samples, cutoff, blocks=False, include_hours=False)
    except (OSError, sqlite3.Error):
        result["storage_error"] = "本地监控记录暂时不可用，请检查数据目录和磁盘空间。"
        if sample:
            result["history"] = _window([sample], window)
    return result


def _sample_record(ts, gpus):
    if not gpus:
        return None
    return dict(t=round(float(ts), 1), gpus=[
        dict(i=int(g["index"]), u=int(g["util"]), m=int(g["mem_used"]), mt=int(g["mem_total"]),
             tp=int(g["temp"]), pw=int(g.get("power", 0))) for g in gpus])


def _append_and_load_history(source_kind, target, ts, gpus, window_sec=3600):
    return history_view(source_kind, target, window_sec, _sample_record(ts, gpus), include_hours=False)["history"]


def _load_history_only(source_kind, target, window_sec=3600):
    return history_view(source_kind, target, window_sec, include_hours=False)["history"]


def _read_host(target: str, metrics_only: bool) -> dict:
    import subprocess as sp
    from leases import gateway
    import platform_compat

    cfg = hosts_store.get_host(target)
    report_dir = cfg.get("monitor_dir") or ""
    script = REMOTE_HOST_LIVE + (
        f"\ntry:\n    run_live({metrics_only!r})\n"
        "except Exception as exc:\n    print(json.dumps({'error': str(exc)[:240]}, ensure_ascii=True))\n"
    )
    cmd, env = gateway.owner_python_cmd(target, host_cfg=cfg)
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
    return {
        "source_kind": "host",
        "target": target,
        "live": gpus,
        "procs": procs,
        "spaces": [],
        "live_time": ts,
        "report_configured": bool(report_dir),
    }


def _record(data, window_sec):
    data.update(history_view(data["source_kind"], data["target"], window_sec,
                             _sample_record(data["live_time"], data["live"])))
    if data["source_kind"] == "link" and data["live"]:
        try:
            (hosts_store.data_dir() / "monitor" / ("link_" + data["target"] + ".ready")).touch()
        except OSError:
            pass
    return data


def sample_host_live(target: str, window_sec: int = 3600) -> dict:
    return _record(_read_host(target, metrics_only=False), window_sec)


def _parse_proc_etimes(text: str) -> dict:
    out = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            try:
                sec = int(float(parts[1]))
                if sec >= 0:
                    out[parts[0]] = sec
            except ValueError:
                pass
    return out


def _read_link(alias: str, metrics_only: bool) -> dict:
    import subprocess as sp
    import borrower_tools
    import platform_compat

    alias = str(alias or "").strip()
    if not borrower_tools.ALIAS_RE.fullmatch(alias):
        raise ValueError("SSH 别名无效。")
    links = {x["alias"]: x for x in borrower_tools.list_imported_links()}
    if alias not in links:
        raise ValueError(f"未找到已导入的连接：{alias}")

    remote_cmd = (
        "nvidia-smi --query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,"
        "temperature.gpu,power.draw,power.limit --format=csv,noheader,nounits"
    )
    if not metrics_only:
        # 显卡查询失败时立即返回，避免后面的进程或空间查询覆盖退出码。
        remote_cmd += (
            " || exit $?; echo '___PROCS___'; "
            "nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory "
            "--format=csv,noheader,nounits 2>/dev/null || true; "
            "echo '___PTIMES___'; "
            "ps -eo pid=,etimes= 2>/dev/null || true; "
            "echo '___SPACE___'; "
            "(set -f; if [ -n \"$GPU_EXTRA_DIRS\" ]; then IFS=:; df -B1 -P \"$HOME\" $GPU_EXTRA_DIRS; else df -B1 -P \"$HOME\"; fi) 2>/dev/null || true"
        )
    cfg_path = borrower_tools._ssh_dir() / "config"
    ssh_bin = platform_compat.find_exe("ssh", "ssh")
    is_et = links[alias].get("net_mode") == "easytier"
    if metrics_only and not _link_ready(alias, is_et):
        raise ValueError("尚未连接或隧道已停止。")
    ct = "18" if is_et else "8"
    to = 32 if is_et else 18
    res = sp.run(
        [ssh_bin, "-F", str(cfg_path), "-T", "-oBatchMode=yes", "-oClearAllForwardings=yes",
         f"-oConnectTimeout={ct}", alias, remote_cmd],
        env=dict(os.environ, GPU_MANAGER_MONITOR_PASSIVE="1") if metrics_only and is_et else None,
        stdin=sp.DEVNULL,
        capture_output=True,
        timeout=to,
        **platform_compat.sp_kwargs(),
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).decode(errors="replace").strip()
        if res.returncode != 255:
            raise ValueError(f"{alias} 显卡查询失败（退出码 {res.returncode}）：{err[:180]}")
        raise ValueError(f"无法连接到 {alias}（请确认网络连通且机主授权正在生效）：{err[:180]}")

    text = res.stdout.decode(errors="replace")
    part_gpu, rest = text.split("___PROCS___", 1) if "___PROCS___" in text else (text, "")
    part_proc, part_space = rest.split("___SPACE___", 1) if "___SPACE___" in rest else (rest, "")
    part_proc, part_ptimes = part_proc.split("___PTIMES___", 1) if "___PTIMES___" in part_proc else (part_proc, "")
    ptimes = _parse_proc_etimes(part_ptimes)
    ts = time.time()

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
        pid_str = parts[1]
        elapsed = ptimes.get(pid_str, 0)
        start_ts = int(ts - elapsed) if pid_str in ptimes else 0
        procs.append({
            "gpu": g["index"],
            "pid": pid_str,
            "user": "我的任务",
            "name": pname[:48],
            "mem": mem,
            "start_time": start_ts,
            "elapsed": elapsed,
        })
    for g in gpus:
        mine = sum(p["mem"] for p in procs if p["gpu"] == g["index"])
        if mine > 0:
            g["users"] = [{"user": "我的任务", "mem": mine}]

    spaces = []
    for line in part_space.strip().splitlines()[1:]:
        parts = line.split(None, 5)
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

    return {
        "source_kind": "link",
        "target": alias,
        "live": gpus,
        "procs": procs,
        "spaces": spaces,
        "live_time": ts,
        "report_configured": False,
    }


def sample_link_live(alias: str, window_sec: int = 3600) -> dict:
    return _record(_read_link(alias, metrics_only=False), window_sec)


def _link_ready(alias, is_et):
    import borrower_tools

    # Import alone must not claim a device lock or create a borrower's workspace.
    link_dir = borrower_tools._ssh_dir() / "gpu-links" / alias
    try:
        if is_et and not (link_dir / "tunnel.json").is_file():
            return False
        imported = (link_dir / "id_ed25519").stat().st_mtime_ns
        path = _history_path("link", alias)
        return any(p.is_file() and p.stat().st_mtime_ns >= imported
                   for p in (path, path.parent / f"link_{alias}.ready"))
    except OSError:
        return False


def _background_targets():
    import borrower_tools

    paused_file = hosts_store.data_dir() / "monitor" / "paused.txt"
    try:
        paused = {s.strip().casefold() for s in paused_file.read_text(encoding="utf-8-sig").splitlines()}
    except FileNotFoundError:
        paused = set()
    except (OSError, UnicodeError):
        return set()
    targets = set()
    try:
        for target, cfg in hosts_store.load_hosts().items():
            if target.casefold() not in paused and cfg["ssh_host"].casefold() not in paused:
                targets.add(("host", target))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    for link in borrower_tools.list_imported_links():
        alias = link["alias"]
        if alias.casefold() not in paused and _link_ready(alias, link["net_mode"] == "easytier"):
            targets.add(("link", alias))
    return targets


class BackgroundMonitor:
    """One collector per data directory, independent of desktop tabs and Web clients."""

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="gpu-monitor", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def _run(self):
        directory = hosts_store.data_dir() / "monitor"
        while not self._stop.is_set():
            try:
                directory.mkdir(parents=True, exist_ok=True)
                with (directory / "sampler.lock").open("a+b") as lock:
                    hosts_store.lock_file_nonblocking(lock)
                    self._collect()
            except OSError:
                self._stop.wait(5)

    def _sample(self, key):
        kind, target = key
        if self._stop.is_set():
            return
        read = _read_link if kind == "link" else _read_host
        data = read(target, metrics_only=True)
        if not data["live"]:
            raise ValueError("未检测到显卡")
        if not self._stop.is_set() and key in _background_targets():
            with _database(path=_history_path(kind, target),
                           sample=_sample_record(data["live_time"], data["live"])):
                pass

    def _collect(self):
        from concurrent.futures import ThreadPoolExecutor

        due, failures, running = {}, {}, {}
        pool = ThreadPoolExecutor(max_workers=MAX_BACKGROUND_WORKERS, thread_name_prefix="gpu-sample")
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                targets = _background_targets()
                for key in set(due) - targets:
                    due.pop(key)
                    failures.pop(key, None)
                for key, job in list(running.items()):
                    if not job.done():
                        continue
                    del running[key]
                    if job.exception() is not None and key in targets:
                        failures[key] = min(4, failures.get(key, 0) + 1)
                        due[key] = now + min(300, BACKGROUND_INTERVAL * 2 ** failures[key])
                    else:
                        failures.pop(key, None)
                for key in sorted(targets, key=lambda k: (due.get(k, 0), k)):
                    if len(running) >= MAX_BACKGROUND_WORKERS or self._stop.is_set():
                        break
                    if key in running or due.get(key, 0) > now:
                        continue
                    # Count recent foreground/CLI readings towards the interval too.
                    try:
                        age = time.time() - _history_path(*key).with_suffix(".sqlite3").stat().st_mtime
                        if 0 <= age < BACKGROUND_INTERVAL - 1:
                            due[key] = now + BACKGROUND_INTERVAL - age
                            continue
                    except FileNotFoundError:
                        pass
                    except OSError:
                        due[key] = now + BACKGROUND_INTERVAL
                        continue
                    due[key] = now + BACKGROUND_INTERVAL
                    running[key] = pool.submit(self._sample, key)
                delay = min(2, TARGET_REFRESH_INTERVAL) if running else TARGET_REFRESH_INTERVAL
                upcoming = [t - now for t in due.values() if t > now]
                self._stop.wait(min([delay] + upcoming))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


def fetch_external_report(target: str, regen: bool = False, days: int = 7, seq: int = 0):
    import base64
    import subprocess as sp
    import zlib
    from leases import gateway
    import platform_compat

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
                if data.get("preview"):
                    emit("history_preview", seq=seq, source_kind=source_kind, target=target,
                         **history_view(source_kind, target, window_sec))
                sample = sample_link_live if source_kind == "link" else sample_host_live
                emit("sample", seq=seq, **sample(target, window_sec=window_sec))
            elif op == "load_history":
                emit(
                    "history",
                    seq=seq,
                    source_kind=source_kind,
                    target=target,
                    **history_view(source_kind, target, window_sec),
                )
            elif op == "fetch_report":
                fetch_external_report(target, bool(data.get("regen", False)), int(data.get("days", 7)), seq)
            else:
                raise ValueError("不支持的监控操作。")
        except Exception as exc:
            import subprocess as sp
            if isinstance(exc, sp.TimeoutExpired):
                msg = "读取显卡监控超时，请检查网络或确认授权在线后重试。"
            elif isinstance(exc, (KeyError, ValueError, OSError, sp.SubprocessError)):
                msg = str(exc)[:220] if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else "无法获取显卡状态，请检查 SSH 连接。"
            else:
                raise
            emit("error", seq=seq, target=target, text=msg)


if __name__ == "__main__":
    main()
