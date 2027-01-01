from contextlib import redirect_stdout
import io
import json
import unittest
import shutil
import subprocess
from unittest.mock import patch

from support import LocalCase
import borrower_tools
import cli
import link_codec
import platform_compat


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

    def test_check_json_success(self):
        with patch.object(cli.relay_check, "check", side_effect=lambda targets: print("检查通过")), \
                redirect_stdout(io.StringIO()) as output:
            cli.main(["check", "--json"])
        self.assertEqual(json.loads(output.getvalue()), {"ok": True, "messages": ["检查通过"]})

    def test_check_json_failure_does_not_mix_plain_text(self):
        def failed(targets):
            print("检查中")
            raise ValueError("主机出错")
        with patch.object(cli.relay_check, "check", side_effect=failed), \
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
