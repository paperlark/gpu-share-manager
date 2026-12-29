"""用虚拟时钟和控制消息验证原计时循环，无需 systemd 或真实 sshd。"""
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from support import LocalCase
from gateway import lease_timer


class TimerTests(LocalCase):
    def simulate(self, ttl, messages=()):
        pending = list(messages)
        replies = []
        (self.root / "gpus").write_text("0", encoding="ascii")
        server, watchdog, child = MagicMock(), MagicMock(), MagicMock()
        server.__enter__.return_value = server
        child.poll.return_value = None
        clock = 0

        def accept():
            nonlocal clock
            # 没有控制消息时推进到下一次轮询，收到消息时仅执行对应原始分支。
            later = clock + server.settimeout.call_args.args[0]
            if not pending or pending[0][0] > later:
                clock = later
                raise TimeoutError
            clock, message = pending.pop(0)
            conn = MagicMock()
            conn.recv.return_value = json.dumps(message).encode()
            conn.send.side_effect = lambda data: replies.append(json.loads(data))
            return conn, None

        server.accept.side_effect = accept
        sockets = iter([server, watchdog])
        fake_socket = SimpleNamespace(AF_UNIX=1, SOCK_SEQPACKET=2, SOCK_DGRAM=3,
                                      socket=lambda *_: next(sockets), timeout=TimeoutError)
        with patch.dict(os.environ, NOTIFY_SOCKET="test"), \
                patch.object(lease_timer, "__file__", str(self.root / "lease_timer.py")), \
                patch.object(lease_timer, "socket", fake_socket), \
                patch.object(lease_timer, "now", side_effect=lambda: clock), \
                patch.object(lease_timer.subprocess, "Popen", return_value=child):
            lease_timer.supervise(ttl)
        child.terminate.assert_called_once()
        return clock, replies

    def test_short_lease_still_ends_on_time(self):
        self.assertEqual(self.simulate(60, [(30, ["keep"])])[0], 60)

    def test_missing_manager_bounds_long_and_unlimited_leases(self):
        for ttl in (7200, 0):
            with self.subTest(ttl=ttl):
                self.assertEqual(self.simulate(ttl)[0], lease_timer.GRACE)

    def test_keep_refreshes_contact_without_changing_expiry(self):
        end, replies = self.simulate(1800, [(600, ["keep"]), (1200, ["keep"])])
        self.assertEqual(end, 1800)
        self.assertEqual(replies, [[0, False, 1200, "0"], [0, False, 600, "0"]])

    def test_extension_and_retry_do_not_replace_contact_deadline(self):
        end, replies = self.simulate(300, [(200, ["change", 1, 3600]), (210, ["change", 1, 3600])])
        self.assertEqual(replies[-1], [1, False, 3690, "0"])
        self.assertEqual(end, 210 + lease_timer.GRACE)

    def test_switch_between_unlimited_and_timed(self):
        end, replies = self.simulate(300, [(200, ["change", 1, 0]), (300, ["change", 2, 120])])
        self.assertEqual(replies, [[1, True, lease_timer.GRACE, "0"], [2, False, 120, "0"]])
        self.assertEqual(end, 420)
