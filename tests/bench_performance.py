"""Manual, offline benchmark. Run the same script against each checkout.

    python -IB -X utf8 tests/bench_performance.py
    python -IB -X utf8 tests/bench_performance.py ../baseline/app

Times are medians in milliseconds after one warm-up. No wall-clock limits in CI.
"""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch


def measure(label, operation, prepare=None):
    times = []
    for _ in range(8):
        if prepare:
            prepare()
        start = time.perf_counter()
        result = operation()
        times.append((time.perf_counter() - start) * 1000)
    print(f"{label:32} {statistics.median(times[1:]):9.3f} ms", flush=True)
    return result


def benchmark(app):
    sys.path.insert(0, str(app))
    import hosts_store
    import monitor_console as monitor
    import service_core

    hosts = {}
    for i in range(8):
        name = f"lab{i}"
        hosts[name] = dict(id=name, ssh_host=name, user="tester", home="/home/tester",
                           workspace_root="/work", gpu_count=4, port=24100+i)
        rows = {f"gpu-lease-{i*100+j:016x}": dict(
            state="已停止", created=1700000000+j, who="甲", purpose="训练", target=name, gpus="0,1",
            memory=24, cpu=8, role="外借", device="lab", net_mode="lan", peer="*", extra_dirs=[])
            for j in range(100)}
        directory = hosts_store.host_data_dir(name)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "history.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    hosts_store.save_hosts(hosts)

    for args in (["version"], ["host", "list"], ["list"]):
        cmd = [sys.executable, "-IB", "-X", "utf8", str(app / "cli.py"), *args, "--json"]
        output = measure("cli " + " ".join(args), lambda: subprocess.check_output(cmd))
        assert json.loads(output)

    # Attach closed histories only. Never launch a sampler, daemon or SSH process.
    core = service_core.ServiceCore()
    try:
        core.attach_hosts()
        state = measure("state, 800 leases", core.get_state)
        assert len(state["rows"]) == 800 and len(state["available"]) == 8
        measure("state with JSON", lambda: json.dumps(core.get_state(), ensure_ascii=False))
        measure("look up one lease", lambda: core._find_manager("gpu-lease-0000000000000003"))
    finally:
        core.shutdown()

    def sample(t):
        k = (t - start) // 30
        return dict(t=float(t), gpus=[dict(i=g, u=(k*13+g*7) % 101, m=(k*59+g*23) % 24000,
                                           mt=24576, tp=44+g, pw=217+g) for g in range(4)])

    now = 1798671600
    start = now - 30*86400 + 30
    with patch.object(time, "time", lambda: now):
        path = monitor._history_path("host", "lab0")
        with monitor._database(path) as db:
            rows = (monitor._encode(sample(t)) for t in range(start, now+1, 30))
            db.executemany("INSERT INTO samples VALUES (?,?)", rows)
            monitor._update_blocks(db, start-30, now+300)
            db.commit()

        def append():
            nonlocal now
            now += 30
            return monitor.history_view("host", "lab0", window, sample(now))

        # Cold means an empty application cache. The OS file cache stays enabled.
        clear = getattr(getattr(monitor, "_section", None), "cache_clear", None)
        for window in (900, 3600, 86400, 604800, 2592000):
            def read():
                return monitor.history_view("host", "lab0", window)

            cold = measure(f"history {window}s cold", read, clear)
            warm = measure(f"history {window}s repeat", read)
            assert cold == warm and warm["hours"] and warm["history"]
            latest = measure(f"history {window}s append", append)
            assert latest["history"][-1]["t"] == now


if __name__ == "__main__":
    app = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "app"
    with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, HOME=root, USERPROFILE=root, GPU_MANAGER_DATA_DIR=root):
        benchmark(app)
