from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import shutil
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from support import LocalCase
import borrower_tools
import easytier_proxy
import hosts_store
import monitor_console as mon


GPU = dict(index=3, util=57, mem_used=1024, mem_total=4096, temp=42, power=90)


def reading(target, timestamp=None):
    return dict(source_kind="host", target=target, live_time=timestamp or time.time(), live=[GPU])


class MonitorTests(LocalCase):
    def test_trailing_underscore_keeps_separate_monitor_history(self):
        now = time.time()
        for kind in ("host", "link"):
            with self.subTest(kind=kind):
                mon._append_and_load_history(kind, "lab", now - 30, [GPU])
                mon._append_and_load_history(kind, "lab_", now, [dict(GPU, util=90)])
                for target, expected in (("lab", GPU["util"]), ("lab_", 90)):
                    rows = mon._load_history_only(kind, target)
                    self.assertEqual([r["gpus"][0]["u"] for r in rows], [expected])

    def test_space_queries_keep_the_full_mount_path(self):
        gpu = b"3, GPU-3, A100, 57, 1024, 4096, 42, 90, 300\n"
        space = ("Filesystem 1-blocks Used Available Capacity Mounted on\n"
                 "/dev/sda 4294967296 1073741824 3221225472 25% /data/实验  A 组\n").encode()
        live = gpu + b"___PROCS___\n___PTIMES___\n___SPACE___\n" + space
        replies = [subprocess.CompletedProcess([], 0, data, b"") for data in (gpu, space, live)]
        with patch.object(borrower_tools, "list_imported_links", return_value=[{"alias": "card"}]), \
                patch.object(subprocess, "run", side_effect=replies):
            status = borrower_tools.test_client_link("card")
            sample = mon._read_link("card", metrics_only=False)
        self.assertEqual(status["spaces"], ["/data/实验  A 组：可用 3.0 GiB / 总计 4.0 GiB"])
        self.assertEqual(sample["spaces"][0]["mount"], "/data/实验  A 组")

    def test_failed_host_gpu_query_reports_driver_error(self):
        remote = {}
        with patch.dict(mon.sys.modules, pwd=object()):
            exec(mon.REMOTE_HOST_LIVE, remote)
        failure = subprocess.CompletedProcess([], 9, "", "driver unavailable")
        with patch.object(subprocess, "run", return_value=failure), \
                self.assertRaisesRegex(RuntimeError, "driver unavailable"):
            remote["run_live"](metrics_only=True)

    @unittest.skipUnless(shutil.which("sh"), "需要 POSIX shell")
    def test_failed_link_gpu_query_is_not_hidden_by_later_commands(self):
        # 用空 PATH 模拟远端缺少 nvidia-smi，避免调用本机显卡或 SSH。
        run = subprocess.run
        def fake_ssh(cmd, **kwargs):
            return run(["sh", "-c", "PATH=/nonexistent; " + cmd[-1]], capture_output=True, timeout=5)

        with patch.object(borrower_tools, "list_imported_links", return_value=[{"alias": "card"}]), \
                patch.object(subprocess, "run", side_effect=fake_ssh), \
                self.assertRaisesRegex(ValueError, "nvidia-smi"):
            mon._read_link("card", metrics_only=False)

    def test_time_gap_resets_rolling_mean_without_inventing_points(self):
        now = time.time()
        def sample(age, u, cards=(0,)):
            return dict(t=now-age, gpus=[dict(i=i, u=u, m=1024, mt=4096) for i in cards])
        rows = [sample(1000, 0), sample(940, 97), sample(40, 0), sample(10, 78)]
        chart = mon._window(rows, 3600)
        self.assertEqual([p["gap"] for p in chart], [False, False, True, False])
        self.assertEqual([p["gpus"][0]["avg"] for p in chart], [0, 48.5, 0, 39])
        self.assertEqual(chart[1]["gpus"][0]["u"], 97)
        self.assertEqual(mon._window(rows, 15)[0]["gpus"][0]["avg"], 39)
        self.assertNotIn("avg", rows[0]["gpus"][0])
        changed = [sample(70, 50, (0, 3)), sample(40, 0), sample(10, 100, (0, 3))]
        last = mon._window(changed, 3600)[-1]["gpus"]
        self.assertEqual([g["avg"] for g in last], [50, 100])

    def test_dense_chart_keeps_short_independent_peaks_and_actual_timestamps(self):
        base = int(time.time() // 60) * 60 - 3000
        rows = [dict(t=base+i, gpus=[dict(i=3, u=98 if i==1 else 0,
                                         m=4000 if i==2 else 200, mt=4096)]) for i in range(600)]
        points = mon._window(rows, 3600)
        self.assertLess(len(points), len(rows))
        self.assertEqual(sum(p.get("n", 1) for p in points), 600)
        first = points[0]["gpus"][0]
        self.assertEqual((first["u"], first["peak_t"]), (98, base+1))
        self.assertEqual((first["m"], first["mem_t"]), (4000, base+2))
        self.assertEqual(first["avg"], 19.6)
        self.assertEqual(points[-1]["gpus"][0]["avg"], 0.2)
        compacted = mon._window(list(mon._buckets(rows)), 3600)
        self.assertEqual(compacted[-1]["gpus"][0]["avg"], 0.2)
        self.assertFalse(any(p["gap"] for p in compacted))

    def test_mean_expires_samples_after_thirty_minutes(self):
        now = time.time()
        rows = [dict(t=now-1800+i*30, gpus=[dict(i=1, u=100 if i==0 else 0, m=64, mt=1024)])
                for i in range(61)]
        chart = mon._window(rows, 900)
        self.assertGreater(chart[-2]["gpus"][0]["avg"], 0)
        self.assertEqual(chart[-1]["gpus"][0]["avg"], 0)

    def test_month_history_migrates_once_and_expires_by_age_not_count(self):
        path = mon._history_path("host", "lab")
        now = int(time.time() // 300) * 300
        start = now - 10 * 86400
        legacy = [mon._sample_record(start+i*30, [dict(GPU, util=99 if i==2 else 0,
                                                       mem_used=3200 if i==3 else 200)])
                  for i in range(2100)]
        legacy.insert(0, mon._sample_record(now-31*86400, [GPU]))
        path.write_text("\n".join(map(json.dumps, legacy)), encoding="utf-8")
        original = path.read_bytes()
        with patch.object(mon.time, "time", return_value=now):
            view = mon.history_view("host", "lab", 30*86400, mon._sample_record(now, [GPU]))
            self.assertEqual(mon.history_view("host", "lab", 30*86400), view)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(len(mon._load_history_only("host", "lab", 7*86400)), 1)
            self.assertEqual(sum(r.get("n", 1) for r in view["history"]), 2101)
            self.assertTrue(view["history"][-1]["gap"])
            peak = view["history"][0]["gpus"][0]
            self.assertEqual((peak["peak_t"], peak["mem_t"]), (start+60, start+90))
            stats = [h["gpus"][0] for h in view["hours"]]
            self.assertEqual(sum(h["idle"] for h in stats), 2099)
            self.assertEqual(sum(h["total"] for h in stats), 156)
            self.assertEqual(max(h["mem"] for h in stats), 3200)
        with patch.object(mon.time, "time", return_value=now+22*86400):
            with mon._database(path) as db:
                for table in ("samples", "blocks"):
                    self.assertEqual(db.execute("SELECT t FROM " + table).fetchall(), [(now,)])

    def test_service_collects_without_a_page_and_stops(self):
        hosts_store.upsert_host(self.host)
        collected = threading.Event()
        points = []
        offline = []

        def read(target, metrics_only):
            if target == "offline":
                offline.append(time.monotonic())
                raise OSError("offline")
            points.append((target, metrics_only))
            if len(points) >= 2:
                collected.set()
            return reading(target, time.time() - 30 + len(points) * 2)

        hosts_store.upsert_host(dict(self.host, id="offline", ssh_host="offline", port=24091))
        with patch.object(mon, "_read_host", side_effect=read), \
                patch.object(mon, "BACKGROUND_INTERVAL", 0.1), \
                patch.object(mon, "TARGET_REFRESH_INTERVAL", 0.02):
            self.core.start()
            try:
                self.assertTrue(collected.wait(3))
                for _ in range(100):
                    history = self.core.monitor_history("host", "lab")["history"]
                    if len(history) >= 2:
                        break
                    time.sleep(0.01)
                self.assertGreaterEqual(len(history), 2)
                self.assertEqual(history[-1]["gpus"][0]["i"], 3)
                self.assertTrue(all(p == ("lab", True) for p in points))
                self.assertTrue(offline)
                self.assertTrue(all(b-a >= 0.19 for a,b in zip(offline, offline[1:])))
            finally:
                self.core.shutdown()
            self.assertFalse(self.core._monitor._thread.is_alive())
            self.assertEqual(self.core.monitor_history("host", "offline")["history"], [])

    def test_new_hosts_are_picked_up_and_removed_hosts_stop_recording(self):
        started, finish, ended = threading.Event(), threading.Event(), threading.Event()

        def read(target, metrics_only):
            started.set()
            finish.wait(2)
            return reading(target)

        monitor = self.core._monitor
        sample = monitor._sample

        def track(key):
            sample(key)
            ended.set()

        with patch.object(mon, "_read_host", side_effect=read), \
                patch.object(monitor, "_sample", side_effect=track), \
                patch.object(mon, "TARGET_REFRESH_INTERVAL", 0.02):
            monitor.start()
            try:
                hosts_store.upsert_host(self.host)
                self.assertTrue(started.wait(3))
                hosts_store.remove_host("lab")
                finish.set()
                self.assertTrue(ended.wait(3))
                self.assertEqual(mon._load_history_only("host", "lab"), [])
            finally:
                finish.set()
                monitor.stop()

    def test_background_does_not_make_the_first_connection_or_restart_a_tunnel(self):
        hosts_store.upsert_host(self.host)
        link_dir = self.root / ".ssh" / "gpu-links" / "card"
        link_dir.mkdir(parents=True)
        key = link_dir / "id_ed25519"
        key.touch()
        link = dict(alias="card", net_mode="lan")
        with patch.object(borrower_tools, "list_imported_links", return_value=[link]):
            self.assertEqual(mon._background_targets(), {("host", "lab")})
            reply = subprocess.CompletedProcess([], 0, b"3, GPU, 1024, 4096\n", b"")
            with patch.object(borrower_tools.sp, "run", return_value=reply):
                borrower_tools.test_client_link("card")
            self.assertIn(("link", "card"), mon._background_targets())
            link["net_mode"] = "easytier"
            self.assertNotIn(("link", "card"), mon._background_targets())
            (link_dir / "tunnel.json").touch()
            self.assertIn(("link", "card"), mon._background_targets())
            os.utime(key, (time.time() + 5,) * 2)
            self.assertNotIn(("link", "card"), mon._background_targets())
            (hosts_store.data_dir() / "monitor" / "paused.txt").write_text("LAB\n", encoding="utf-8")
            self.assertEqual(mon._background_targets(), set())

    def test_passive_proxy_does_not_reopen_stopped_tunnel(self):
        engine = easytier_proxy.easytier_engine
        with patch.dict(os.environ, GPU_MANAGER_MONITOR_PASSIVE="1"), \
                patch.object(easytier_proxy, "_set_binary_stdio"), \
                patch.object(engine, "load_client_et_config", return_value={"room_name": "lab"}), \
                patch.object(engine, "client_tunnel_status", return_value={"running": False}), \
                patch.object(engine, "ensure_client_tunnel") as start:
            self.assertEqual(easytier_proxy.main(["card"]), 2)
            start.assert_not_called()

    def test_history_precedes_failed_live_read(self):
        for age in (40, 10):
            mon._record(reading("lab", time.time() - age), 3600)
        cmd = dict(op="fetch_live", source_kind="host", target="lab", seq=7, preview=True)
        output = io.StringIO()
        with patch.object(mon.sys, "stdin", io.StringIO(json.dumps(cmd) + "\n")), \
                patch.object(mon.sys, "stdout", output), \
                patch.object(mon, "_read_host", side_effect=OSError("offline")):
            mon.main()
        preview, error = map(json.loads, output.getvalue().splitlines())
        self.assertEqual((preview["kind"], preview["seq"]), ("history_preview", 7))
        self.assertEqual(len(preview["history"]), 2)
        self.assertEqual((error["kind"], error["seq"]), ("error", 7))

    def test_concurrent_history_writers_keep_recent_points_and_skip_empty_readings(self):
        now = time.time() - 100
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(lambda i: mon._record(reading("lab", now + 2 * i), 3600), range(16)))
        points = mon._append_and_load_history("host", "lab", time.time(), [])
        self.assertEqual([r["t"] for r in points], [round(now + 2 * i, 1) for i in range(16)])
        self.assertEqual(mon._load_history_only("link", "lab"), [])
        mon._record(reading("lab"), 3600)
        stored = mon._load_history_only("host", "lab")
        self.assertEqual(len(stored), 17)
        self.assertEqual(stored[:-1], points)

    def test_parse_proc_etimes_and_remote_live_syntax(self):
        parsed = mon._parse_proc_etimes("  101  3665\n202 42\nbad line\n303 -1\n")
        self.assertEqual(parsed, {"101": 3665, "202": 42})
        compile(mon.REMOTE_HOST_LIVE, "<remote_host_live>", "exec")
