"""Exercise real profile creation, sealing and the bridge with no external services."""
import asyncio
from contextlib import contextmanager, ExitStack
import time
from unittest.mock import AsyncMock, MagicMock, patch

from support import LocalCase
import easytier_engine as et
import leases
import request_info


class ReopenTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.add_manager()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.units = []
        self.durations = []
        self.endpoints = []
        self.relays = ["tcp://relay.example.org:11010"]
        self.peer = "100.64.0.9"
        self.bind = "100.64.0.1"

        def mock(obj, name, **kwargs):
            return self.stack.enter_context(patch.object(obj, name, **kwargs))

        @contextmanager
        def lease(key, seconds, *_args, profile, profile_id, **_kwargs):
            unit = _kwargs.get("workspace_unit") or "gpu-lease-%016x" % (len(self.units) + 1)
            self.units.append(unit)
            self.durations.append(seconds)
            yield dict(unit=unit, profile_id=profile_id, host=profile["host_public"],
                       certificate=profile["certificate"], revision=0,
                       deadline=time.monotonic() + seconds if seconds else None)

        async def listen(callback, bind, port):
            srv = MagicMock()
            srv.sockets[0].getsockname.return_value = (bind, port)
            srv.wait_closed = AsyncMock()
            return srv

        mock(leases.gateway, "lease", new=lease)
        mock(leases, "audit", return_value={"closed": True})
        mock(asyncio, "start_server", new=listen)
        mock(et, "ensure_easytier_installed")
        mock(et, "pick_relays_for_grant", return_value=self.relays)
        self.tunnel = mock(et, "HostTunnel")
        self.ts = mock(request_info, "check_tailscale_peer",
                       return_value=({"ID": "original", "HostName": "client"}, self.bind, True, {}))
        mock(request_info, "resolve_peer_label", return_value="client")
        mock(request_info, "validate_lan_pair", return_value=("192.168.1.2", "192.168.1.3"))

    def grant(self, mode="easytier", **kwargs):
        def live(unit):
            self.endpoints.append(set(self.mgr.listeners))
            self.mgr.revoke(unit)
        self.mgr.grant(self.peer, "甲", "测试", 60, "外借", net_mode=mode, on_live=live, **kwargs)
        self.assertFalse(self.mgr.listeners)
        return self.units[-1]

    def test_reuse_after_revoke_and_expiry_then_rotate(self):
        for mode in ("easytier", "tailscale", "lan"):
            with self.subTest(mode=mode):
                a = self.grant(mode)
                code = self.mgr.get_connect_code(a)
                if mode == "easytier":
                    self.mgr.update(a, et_bound_id="original-device", et_bound_name="laptop")
                original = self.mgr.snapshot_row(a)
                self.assertEqual(original["state"], "已撤销")
                b = self.grant(source=a)
                self.assertEqual(a, b)
                self.assertTrue(self.mgr.get_connect_code(b) == code)
                self.assertEqual(self.endpoints[-1], self.endpoints[-2])
                self.mgr.update(b, state="已到期", expires=time.time() - 1)
                c = self.grant(source=b)
                for key in ("profile_id", "fingerprint", "sealed_profile", "et_bound_id", "peer_id"):
                    self.assertTrue(self.mgr.rows[c].get(key) == original.get(key), key)
                self.assertTrue(self.mgr.get_connect_code(c) == code)
                d = self.grant(replace_source=c)
                self.assertNotEqual(self.mgr.rows[d]["profile_id"], original["profile_id"])
                self.assertNotEqual(self.mgr.rows[d]["fingerprint"], original["fingerprint"])
                self.assertTrue(self.mgr.get_connect_code(d) != code)
                self.assertFalse(self.mgr.rows[d].get("et_bound_id"))
                self.assertEqual(b, c)
                for old in {a, b, c}:
                    self.assertTrue(self.mgr.rows[old]["archived"])
                    self.assertNotIn("sealed_code", self.mgr.rows[old])
                    with self.assertRaises(ValueError):
                        self.mgr.reopen_check(old)

    def test_live_reconfigure_checks_revision_and_preserves_deadline(self):
        from concurrent.futures import Future
        first = Future()
        done = self.mgr.run_task(lambda: self.mgr.grant(
            self.peer, "甲", "测试", 12, "外借", net_mode="easytier", on_live=first.set_result))
        unit = first.result(timeout=12)
        row = self.mgr.snapshot_row(unit)
        code = self.mgr.get_connect_code(unit)
        try:
            with self.assertRaisesRegex(ValueError, "授权已变化"):
                self.grant(source=unit, reconfigure=True, expected_created=row["created"], expected_revision=1)
            self.assertEqual(self.mgr.rows[unit]["state"], "使用中")
            second = self.grant(source=unit, reconfigure=True, expected_created=row["created"], expected_revision=0,
                                memory=32, cpu=4)
            self.assertEqual(unit, second)
            self.assertEqual(self.mgr.rows[unit]["memory"], 32)
            self.assertEqual(self.mgr.rows[unit]["cpu"], 4)
            self.assertLessEqual(self.mgr.rows[unit]["expires"], row["expires"])
            self.assertTrue(self.mgr.get_connect_code(unit) == code)
        finally:
            if self.mgr.rows[unit]["state"] == "使用中":
                self.mgr.revoke(unit)
            done.result(timeout=5)

    def test_workspace_switch_and_cross_identity_rejection(self):
        a = self.grant()
        other = self.grant()
        b = self.grant(source=a, workspace_unit="new")
        self.assertNotEqual(a, b)
        self.assertTrue(self.mgr.rows[a]["archived"])
        with self.assertRaisesRegex(ValueError, "历史目录"):
            self.grant(source=other, workspace_unit=a)
        with self.assertRaisesRegex(ValueError, "新工作目录"):
            self.grant(replace_source=b, workspace_unit=a)
        self.assertEqual(self.grant(source=b, workspace_unit=a), a)
        self.assertTrue(self.mgr.rows[b]["archived"])
        self.assertFalse(self.mgr.rows[a]["archived"])

    def test_saved_request_ignores_stale_client_settings(self):
        a = self.grant()
        saved = self.mgr.restore_request(dict(source=a, restore_saved=True, minutes=999, gpus="3"))
        self.assertEqual(saved["minutes"], 60)
        self.assertEqual(saved["gpus"], "0")
        self.assertEqual(saved["who"], "甲")

    def test_failed_rotation_leaves_original_intact(self):
        a = self.grant()
        original = self.mgr.get_connect_code(a)
        self.tunnel.return_value.start.side_effect = RuntimeError("startup failed")
        with self.assertRaisesRegex(RuntimeError, "startup failed"):
            self.grant(replace_source=a)
        self.assertFalse(self.mgr.reopen_check(a)["archived"])
        self.assertTrue(self.mgr.get_connect_code(a) == original)
        self.assertFalse(self.mgr.listeners)

    def test_dual_channels_reuse_both_endpoints_and_device_lock(self):
        for primary in ("tailscale", "easytier"):
            with self.subTest(primary=primary):
                a = self.grant(primary)
                row = self.mgr.snapshot_row(a)
                if primary == "tailscale":
                    room = et.make_room_config("lab", self.relays)
                    et.release_room_reservation(room)
                    self.mgr.update(a, backup_mode="easytier", et_lock_device=True,
                                    sealed_et_room=self.mgr._seal_et_room(row["profile_id"], row["peer_id"], room))
                else:
                    room = self.mgr._unseal_et_room(row)
                    self.mgr.update(a, backup_mode="tailscale", ts_backup_peer=self.peer,
                                    ts_backup_peer_id="original", ts_backup_bind=self.bind, ts_backup_port=24090)
                sealed, short, tag, token = self.mgr._rebuild_dual_code(a, room, self.bind, 24090)
                self.mgr.update(a, sealed_code=sealed, code_short=short, code_tag=tag, et_bound_id="original-device")
                b = self.grant(source=a)
                self.assertEqual(self.endpoints[-1], {(self.bind, 24090), ("127.0.0.1", room["hp"])})
                self.assertTrue(self.mgr.get_connect_code(b)["token"] == token)
                self.assertEqual(self.mgr.rows[b]["et_bound_id"], "original-device")
                self.assertTrue(self.mgr._unseal_et_room(self.mgr.rows[b]) == room)
                if primary == "easytier":
                    self.ts.return_value = ({"ID": "different"}, self.bind, True, {})
                    with self.assertRaisesRegex(ValueError, "备用设备"):
                        self.grant(source=b)
                    self.assertFalse(self.mgr.rows[b]["archived"])

    def test_resume_retry_does_not_reset_or_round_up_ttl(self):
        a = self.grant()
        self.mgr.update(a, state="待恢复", expires=time.time() + 111)
        b = self.grant(source=a, retry_resume=True)
        self.assertTrue(15 <= self.durations[-1] <= 111)
        self.mgr.update(b, state="待恢复", expires=time.time() - 1)
        with self.assertRaisesRegex(ValueError, "已到期"):
            self.grant(source=b, retry_resume=True)
        self.assertFalse(self.mgr.rows[b]["archived"])
