from contextlib import redirect_stdout
import io
import json
import unittest
import shutil
import subprocess
import sys
import threading
from unittest.mock import patch

from support import LocalCase
import borrower_tools
import cli
import daemon
import link_codec
import platform_compat
import relay_check


class CliTests(LocalCase):
    def test_help_can_be_redirected_on_gbk_windows(self):
        output = io.BytesIO()
        with io.TextIOWrapper(output, encoding="gbk") as stream, redirect_stdout(stream):
            cli.build_parser().print_help()
            stream.flush()
            self.assertIn("backup", output.getvalue().decode("gbk"))

    def test_upgrade_skips_case_insensitive_name_collision(self):
        # 原连接码升级为双通道时，同样需要避开用户后来增加的自定义 Host。
        cfg = self.root / ".ssh" / "config"
        cfg.parent.mkdir()
        cfg.write_text("Host GPU-LAB\n    HostName old.invalid\n", encoding="utf-8")
        with patch.object(borrower_tools, "list_imported_links",
                          return_value=[{"alias": "Gpu-Lab", "host_key_alias": "test"}]):
            alias = borrower_tools._choose_alias("Gpu-Lab", "192.168.1.20", 24090, "tester", "test")
        self.assertEqual(alias, "Gpu-Lab-2")

    def test_read_only_commands_do_not_load_server_or_gateway(self):
        # 进程隔离，避免测试框架预先加载的模块影响断言。耗时由基准单独测量。
        script = """
import sys
sys.path.insert(0, sys.argv[1])
import cli
for args in (['version'], ['host', 'list'], ['list'], ['daemon', 'status'], ['easytier', 'status']):
    cli.main(args + ['--json'])
heavy = {'daemon', 'service_core', 'leases', 'monitor_console', 'easytier_engine', 'updater'}
assert not heavy.intersection(sys.modules), heavy.intersection(sys.modules)
"""
        subprocess.run([sys.executable, "-IB", "-X", "utf8", "-c", script, str(cli.APP_DIR)],
                       stdout=subprocess.PIPE, check=True, timeout=20)

    def start_local_server(self):
        server = daemon.LocalDaemonServer()
        with patch("socket.getfqdn", side_effect=AssertionError("unexpected DNS lookup")):
            server.httpd = daemon._bind_loopback(0, server._make_handler())
        server.port = server.httpd.server_port
        threading.Thread(target=server.httpd.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.stop)
        return server

    def test_busy_daemon_port_falls_back_to_an_os_assigned_loopback_port(self):
        with patch.object(daemon, "LoopbackHTTPServer", side_effect=[OSError(), "bound"]) as bind:
            self.assertEqual(daemon._bind_loopback(24088, None), "bound")
        self.assertEqual([call.args[0] for call in bind.call_args_list],
                         [("127.0.0.1", 24088), ("127.0.0.1", 0)])

    def test_online_list_uses_one_authenticated_probe(self):
        server = self.start_local_server()
        info = dict(port=server.port, token=server.token)
        with patch.object(cli.daemon_mod, "read_daemon_info", return_value=info) as read, \
                redirect_stdout(io.StringIO()) as output:
            cli.main(["list", "--json"])
        self.assertEqual(json.loads(output.getvalue()), [])
        read.assert_called_once_with()
        result = cli.daemon_mod.daemon_request("POST", "/api/settings", {"auto_resume": True}, info=info)
        self.assertTrue(result["settings"]["auto_resume"])
        with self.assertRaisesRegex(RuntimeError, "未授权"):
            cli.daemon_mod.daemon_request("GET", "/api/state", info=dict(info, token="invalid"))

    def test_conditional_state_checks_auth_and_observes_settings_changes(self):
        from http.client import HTTPConnection

        server = self.start_local_server()
        conn = HTTPConnection("127.0.0.1", server.port, timeout=5)
        self.addCleanup(conn.close)

        def state(headers):
            conn.request("GET", "/api/state", headers=headers)
            with conn.getresponse() as resp:
                return resp.status, resp.getheader("ETag"), resp.read()

        headers = {"X-GPU-Token": server.token}
        code, tag, body = state(headers)
        self.assertEqual(code, 200)
        self.assertTrue(tag)
        self.assertTrue(json.loads(body)["settings"]["auto_resume"])
        headers["If-None-Match"] = tag
        self.assertEqual(state(headers), (304, tag, b""))
        self.assertEqual(state({"If-None-Match": tag})[0], 401)
        server.core.update_settings({"auto_resume": False})
        code, new_tag, body = state(headers)
        self.assertEqual(code, 200)
        self.assertNotEqual(tag, new_tag)
        self.assertFalse(json.loads(body)["settings"]["auto_resume"])

    def test_immediate_operations_reuse_the_confirmed_daemon(self):
        info = {"port": 24088}
        commands = [
            (["host", "remove", "lab"], "/api/hosts/delete"),
            (["code", "gpu-lease-aaaaaaaaaaaaaaaa"], "/api/leases/code"),
            (["files", "list"], "/api/files/list"),
        ]
        for args, endpoint in commands:
            with self.subTest(args=args), patch.object(cli.daemon_mod, "probe_daemon", return_value=info) as probe, \
                    patch.object(cli.daemon_mod, "_request", return_value={}) as request, redirect_stdout(io.StringIO()):
                cli.main(args + ["--json"])
                probe.assert_called_once()
                request.assert_called_once()
                self.assertIs(request.call_args.args[0], info)
                self.assertEqual(request.call_args.args[2], endpoint)

    def test_loopback_keeps_explicit_default_port_for_host_validation(self):
        with patch("http.client.HTTPConnection") as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"{}"
            cli.daemon_mod.daemon_request("GET", "/api/state", info={"port": 80, "token": "test"})
        self.assertEqual(connection.return_value.request.call_args.args[3]["Host"], "127.0.0.1:80")

    def test_status_does_not_probe_individual_tunnels_or_editors(self):
        with patch.object(borrower_tools, "_tailscale_self", return_value=(False, "", "", "")), \
                patch.object(borrower_tools, "easytier_status", return_value={"ready": True}), \
                patch.object(borrower_tools, "list_imported_links", return_value=[{}]) as links, \
                patch.object(shutil, "which") as which, redirect_stdout(io.StringIO()) as output:
            cli.main(["status", "--json"])
        links.assert_called_once_with(include_et_status=False)
        which.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["imported_links"], 1)

    def test_check_json_success(self):
        with patch.object(relay_check, "check", side_effect=lambda targets: print("检查通过")), \
                redirect_stdout(io.StringIO()) as output:
            cli.main(["check", "--json"])
        self.assertEqual(json.loads(output.getvalue()), {"ok": True, "messages": ["检查通过"]})

    def test_check_json_failure_does_not_mix_plain_text(self):
        def failed(targets):
            print("检查中")
            raise ValueError("主机出错")
        with patch.object(relay_check, "check", side_effect=failed), \
                redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exc:
            cli.main(["--json", "check"])
        self.assertEqual(exc.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue())["error"], "主机出错")

    @unittest.skipUnless(shutil.which("ssh"), "需要 OpenSSH 客户端")
    def test_import_precedes_defaults_but_preserves_ordinary_hosts(self):
        # ssh -G 只展开临时配置，无网络连接。凭据字段只是占位文本。
        cfg = self.root / ".ssh" / "config"
        cfg.parent.mkdir()
        original = "ServerAliveCountMax 7\nHost gpu-lab\n    HostName old.invalid\nHost *\n    User guest\n    Port 22\n"
        cfg.write_text(original, encoding="utf-8")
        info = dict(suggested_alias="gpu-lab", hostname="192.168.1.20", port=24090, user="tester",
                    host_key_alias="test", known_hosts="fake", cert_text="", private_key="fake",
                    net_mode="lan", short4="ABCD", tag="lab")

        def resolve(alias):
            result = subprocess.run(["ssh", "-G", "-F", str(cfg), alias], capture_output=True,
                                    check=True, timeout=5)
            return result.stdout.decode(errors="replace").splitlines()

        with patch.object(link_codec, "decode_link", return_value=info), \
                patch.object(platform_compat, "restrict_private_key_file"), \
                patch.object(platform_compat, "unrestrict_private_key_file"):
            alias = borrower_tools.import_connect_code("test")["alias"]
            self.assertEqual(alias, "gpu-lab-2")
            self.assertEqual(borrower_tools.import_connect_code("test")["alias"], alias)
            self.assertEqual(len(borrower_tools.list_imported_links()), 1)
            imported = resolve(alias)
            for entry in ("user tester", "hostname 192.168.1.20", "port 24090"):
                self.assertIn(entry, imported)
            existing = resolve("gpu-lab")
            for entry in ("user guest", "hostname old.invalid", "port 22", "serveralivecountmax 7"):
                self.assertIn(entry, existing)
            borrower_tools.remove_client_link(alias)
            self.assertEqual(cfg.read_text(encoding="utf-8"), original)
