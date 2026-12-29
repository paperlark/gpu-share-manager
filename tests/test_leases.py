import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import time
from unittest.mock import AsyncMock, MagicMock, patch

from support import LocalCase
import cli
import leases


A = "gpu-lease-aaaaaaaaaaaaaaaa"
B = "gpu-lease-bbbbbbbbbbbbbbbb"


class LeaseTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.add_manager()
        self.core.start()

    def record(self, unit, state="使用中"):
        self.mgr.update(unit, state=state, target="lab", created=time.time(), expires=None,
                        revision=0, gpus="0", who="测试", purpose="test", extra_dirs=[])
        if state == "使用中":
            self.mgr.sessions[unit] = leases.Session()

    def test_concurrent_gpu_adjustments_have_separate_replies(self):
        self.record(A)
        self.record(B)
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(self.core.adjust_gpus, u, 0, gpu) for u, gpu in [(A, "1"), (B, "2")]]
            for u in (A, B):
                self.mgr.sessions[u].changes.get(timeout=3)
            # 同一主机只收到 A 的回执，此时 B 的请求必须保持待完成。
            with patch.object(leases.gateway, "timer_request", return_value=(1, True, 900, "1")):
                asyncio.run(self.mgr.apply_gpu_change({"unit": A, "gpus": "0"}, self.mgr.sessions[A], 1, "1"))
            self.assertEqual(calls[0].result(timeout=3)["adjusted"]["unit"], A)
            with patch.object(leases.gateway, "timer_request", side_effect=ValueError("B 调卡失败")):
                asyncio.run(self.mgr.apply_gpu_change({"unit": B, "gpus": "0"}, self.mgr.sessions[B], 1, "2"))
            with self.assertRaisesRegex(RuntimeError, "B 调卡失败"):
                calls[1].result(timeout=3)
        self.assertEqual(self.mgr.rows[B]["gpus"], "0")
        self.assertFalse(self.mgr.sessions[B].changing)

    def test_unrelated_error_does_not_fail_extension(self):
        self.record(A)
        with ThreadPoolExecutor() as pool:
            reply = pool.submit(self.core.adjust, A, 0, 10, False)
            self.mgr.sessions[A].changes.get(timeout=3)
            self.mgr.events.put(("error", "其他授权的错误"))
            with patch.object(leases.gateway, "timer_request", return_value=(1, False, 600, "0")):
                asyncio.run(self.mgr.apply_change({"unit": A, "deadline": None}, self.mgr.sessions[A], 1, 600))
            self.assertEqual(reply.result(timeout=3)["unit"], A)
        self.assertEqual(self.mgr.rows[A]["revision"], 1)

    def test_concurrent_backups_keep_success_and_error_separate(self):
        # 使用真实的双通道调度循环，替换外部网络、进程和连接码生成。
        for u in (A, B):
            self.record(u)
            self.mgr.update(u, net_mode="tailscale", sealed_code="test", profile_id="test")

        async def listen(callback, bind, port):
            srv = MagicMock()
            srv.sockets[0].getsockname.return_value = (bind, port)
            srv.wait_closed = AsyncMock()
            return srv

        def rebuild(unit, *_):
            if unit == B:
                raise ValueError("B 通道失败")
            return "test", "1234", "lab", {}

        async def exercise():
            self.mgr.listener_lock = asyncio.Lock()
            bridges = []
            for i, u in enumerate((A, B)):
                info = dict(unit=u, net_mode="tailscale", deadline=None, revision=0)
                bridges.append(asyncio.create_task(
                    self.mgr.bridge(info, "100.64.0.1", f"100.64.0.{i+2}", 24090)))
            try:
                results = await asyncio.gather(
                    *(asyncio.to_thread(self.core.attach_backup, u, "easytier") for u in (A, B)),
                    return_exceptions=True)
                self.assertEqual(results[0]["backup"]["unit"], A)
                self.assertIsInstance(results[1], RuntimeError)
                self.assertIn("B 通道失败", str(results[1]))
                self.assertFalse(self.mgr.sessions[B].changing)
            finally:
                for session in self.mgr.sessions.values():
                    session.stop.set()
                await asyncio.gather(*bridges)
            self.assertFalse(self.mgr.listeners)

        with ExitStack() as stack:
            def mock(obj, name, **kw):
                return stack.enter_context(patch.object(obj, name, **kw))
            mock(asyncio, "start_server", new=listen)
            engine = leases.easytier_engine
            mock(engine, "ensure_easytier_installed")
            mock(engine, "pick_relays_for_grant")
            mock(engine, "make_room_config", side_effect=[
                dict(hp=port, hip="10.144.20.1", peers=[]) for port in (24101, 24102)])
            mock(engine, "release_room_reservation")
            mock(engine, "HostTunnel").return_value.query_stats.return_value = {}
            mock(self.mgr, "_rebuild_dual_code", side_effect=rebuild)
            mock(self.mgr, "_seal_et_room", return_value="test")
            mock(self.mgr, "get_connect_code", return_value={"token": "test"})
            asyncio.run(asyncio.wait_for(exercise(), timeout=5))

    def test_failed_remote_purge_keeps_history(self):
        self.record(A, "已停止")
        with patch.object(leases, "purge_remote", side_effect=RuntimeError("目录清理失败")):
            with self.assertRaisesRegex(RuntimeError, "目录清理失败"):
                self.core.revoke(A, delete=True)
        self.assertIn(A, self.mgr.snapshot())

    def test_purge_confirmed_only_after_record_removed(self):
        self.record(A, "已停止")
        with patch.object(leases, "purge_remote", return_value={"cleaned": True}):
            res = self.core.revoke(A, delete=True)
        self.assertTrue(res["deleted"])
        self.assertNotIn(A, self.mgr.snapshot())

    def test_unconfirmed_stop_is_not_success(self):
        self.record(A, "待核实")
        with patch.object(leases, "audit", return_value={"closed": False}):
            with self.assertRaisesRegex(RuntimeError, "未确认"):
                self.core.revoke(A)
        self.assertEqual(self.mgr.rows[A]["state"], "待核实")

    def test_batch_reports_incomplete_unit(self):
        self.record(A)
        self.record(B)
        # 一条已完成，另一条在本批请求截止时仍未完成。
        self.mgr.sessions[A].stopped.set_result(A)
        with patch.object(self.mgr.sessions[B].stopped, "result", side_effect=TimeoutError):
            with self.assertRaisesRegex((RuntimeError, TimeoutError), B):
                self.core.revoke_all()
        self.assertEqual(self.mgr.rows[B]["state"], "收回中")

    def test_grant_error_belongs_to_its_own_request(self):
        self.mgr.events.put(("live", B))
        with patch.object(self.mgr, "grant", side_effect=RuntimeError("开通失败")):
            with self.assertRaisesRegex(RuntimeError, "开通失败"):
                self.core.grant_direct({"target": "lab", "net_mode": "lan", "lan_bind": "192.168.1.20"})

    def test_recovery_continues_after_failed_audit(self):
        self.record(A, "待核实")
        self.record(B, "待核实")
        with patch.object(leases, "audit", side_effect=[OSError("断开"), {"closed": True}]):
            self.mgr.recover()
        self.assertEqual(self.mgr.rows[A]["state"], "待核实")
        self.assertEqual(self.mgr.rows[B]["state"], "已撤销")

    def test_stop_timeout_does_not_report_success(self):
        args = cli.build_parser().parse_args(["daemon", "stop"])
        with patch.object(cli.daemon_mod, "probe_daemon", return_value={"pid": 1}), \
                patch.object(cli.daemon_mod, "daemon_request"), patch.object(cli, "time") as clock:
            clock.monotonic.side_effect = [0, 26]
            with self.assertRaisesRegex(TimeoutError, "尚未确认"):
                cli.cmd_daemon(args)
