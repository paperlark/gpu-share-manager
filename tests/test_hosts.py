from contextlib import redirect_stdout
import io
import json
import os
from unittest.mock import patch

from support import LocalCase
import cli
import easytier_config
import file_console
import hosts_store
import lease_state
import leases
import platform_compat
import ssh_scanner


UNIT = "gpu-lease-aaaaaaaaaaaaaaaa"


class HostTests(LocalCase):
    def record(self, state="已停止"):
        self.mgr.update(UNIT, who="示例", purpose="test", state=state, created=1, target="lab",
                        port=24090, net_mode="lan", peer="*", public_key="test", profile_id="test")

    def test_transient_windows_file_lock_does_not_drop_history(self):
        self.add_manager()
        replace = platform_compat.os.replace
        attempts = []

        def briefly_busy(src, dst):
            attempts.append(dst)
            if len(attempts) == 1:
                raise PermissionError("busy")
            replace(src, dst)

        with patch.object(platform_compat, "IS_WINDOWS", True), \
                patch.object(platform_compat.os, "replace", side_effect=briefly_busy):
            self.record()
        self.assertEqual(len(attempts), 2)
        self.assertIn(UNIT, json.loads(self.mgr.path.read_text(encoding="utf-8")))

    def test_shared_state_uses_one_snapshot_and_keeps_private_fields_off_both_lists(self):
        self.add_manager()
        self.record("使用中")
        self.mgr.update(UNIT, net_mode="easytier", peer_id="p", device="device-of-shared-to-user",
                        ts_backup_peer_id="backup", ts_backup_device="other", sealed_code="private",
                        workspace_origin=dict(home="/old", workspace_root="/old/work"))
        aliases = {"p": "甲", "backup": "乙"}
        hosts = hosts_store.load_hosts()
        hosts["other"] = dict(self.host, id="other")
        with patch.object(self.mgr, "snapshot", side_effect=AssertionError("duplicate snapshot")), \
                patch.object(self.mgr, "get_et_live_stats", return_value={"label": "up"}) as stats:
            for web in (True, False):
                rows, items = lease_state.state_lists(hosts, self.core.managers, aliases, include_transport=web)
                self.assertEqual([(h["available"], h["active_count"]) for h in items], [(True, 1), (False, 0)])
                row, = rows
                self.assertTrue(set(row).isdisjoint(lease_state._PRIVATE_FIELDS))
                self.assertEqual((row["device"], row["ts_backup_device"]), ("甲", "乙 (other)"))
                self.assertEqual(row["workspace_root"], "/old/work")
                self.assertEqual(row["et_tunnel"], {"label": "up"})
                self.assertEqual("transport" in row, web)
            self.assertEqual(stats.call_count, 2)
        self.assertEqual(self.mgr.rows[UNIT]["sealed_code"], "private")
        self.assertEqual(self.mgr.rows[UNIT]["peer_id"], "p")
        self.mgr.update(UNIT, state="已停止")
        self.assertEqual(self.core.get_state()["hosts"][0]["active_count"], 0)

    def test_status_path_cache_tracks_install_and_never_controls_launch(self):
        folder = self.root / "bin"
        folder.mkdir()
        with patch.dict(os.environ, PATH=str(folder)), \
                patch.object(hosts_store, "APP_DIR", self.root), \
                patch.object(easytier_config, "_system_binaries", wraps=easytier_config._system_binaries) as lookup:
            self.assertFalse(easytier_config.easytier_status()["ready"])
            self.assertFalse(easytier_config.easytier_status()["ready"])
            if os.name == "nt":
                self.assertEqual(lookup.call_count, 1)
            calls = lookup.call_count
            easytier_config.find_easytier_binaries()
            self.assertEqual(lookup.call_count, calls + 1)
            core = folder / easytier_config._binary_names()[0]
            core.touch(mode=0o755)
            os.utime(folder, (1_700_000_000, 1_700_000_000))
            self.assertEqual(easytier_config.easytier_status()["source"], "system")
            core.unlink()
            os.utime(folder, (1_700_000_000, 1_700_000_000))
            self.assertFalse(easytier_config.easytier_status()["ready"])
            (hosts_store.data_dir() / "easytier").mkdir(parents=True)
            (hosts_store.data_dir() / "easytier" / core.name).touch()
            self.assertEqual(easytier_config.easytier_status()["source"], "data")

    def test_fast_platform_hint_is_only_used_for_display(self):
        with patch.object(os, "name", "nt"), \
                patch.dict(os.environ, PROCESSOR_ARCHITEW6432="AMD64", PROCESSOR_ARCHITECTURE="x86"), \
                patch("platform.machine", return_value="ARM64") as probe:
            self.assertEqual(easytier_config.current_platform_key(for_display=True), ("windows", "x86_64"))
            probe.assert_not_called()
            self.assertEqual(easytier_config.current_platform_key(), ("windows", "aarch64"))
            probe.assert_called_once_with()
            os.environ.pop("PROCESSOR_ARCHITEW6432")
            os.environ.pop("PROCESSOR_ARCHITECTURE")
            self.assertEqual(easytier_config.current_platform_key(for_display=True), ("windows", "aarch64"))

    def test_snapshot_directory_is_scoped_to_each_request(self):
        with patch.dict(os.environ, GPU_MANAGER_DATA_DIR=str(self.root / "new")):
            self.assertEqual(self.core.get_state()["data_dir"], str(self.root / "new"))
        self.assertEqual(self.core.get_state()["data_dir"], str(self.root / "data"))

    def test_lookup_does_not_copy_the_entire_lease_history(self):
        self.add_manager()
        self.record()
        with patch.object(self.mgr, "snapshot", side_effect=AssertionError("full history copy")):
            self.assertIs(self.core._find_manager(UNIT), self.mgr)
            detached = self.mgr.snapshot_row(UNIT)
            detached["state"] = "使用中"
            self.assertEqual(self.mgr.snapshot_row(UNIT, required=True)["state"], "已停止")
            self.assertIsNone(self.mgr.snapshot_row("gpu-lease-bbbbbbbbbbbbbbbb"))
            with self.assertRaises(KeyError):
                self.mgr.snapshot_row("gpu-lease-bbbbbbbbbbbbbbbb", required=True)
            with self.assertRaises(ValueError):
                self.core._find_manager("gpu-lease-bbbbbbbbbbbbbbbb")

    def test_persistent_write_failure_keeps_last_good_state(self):
        self.add_manager()
        self.record()
        with patch.object(platform_compat.os, "replace", side_effect=PermissionError("busy")):
            with self.assertRaises(PermissionError):
                self.mgr.update(UNIT, state="已撤销")
        self.assertEqual(self.mgr.rows[UNIT]["state"], "已停止")
        self.assertEqual(json.loads(self.mgr.path.read_text(encoding="utf-8"))[UNIT]["state"], "已停止")

    def test_cli_does_not_write_before_daemon_accepts(self):
        self.add_manager()
        self.record("使用中")
        def request(method, path, payload, *, info):
            self.assertEqual(path, "/api/hosts/save")
            self.assertEqual(info["port"], 24088)
            return self.core.save_host(payload["host"])
        with patch.object(cli.daemon_mod, "probe_daemon", return_value={"port": 24088}), \
                patch.object(cli.daemon_mod, "daemon_request", side_effect=request), \
                patch.object(ssh_scanner, "probe_ssh_host", return_value=dict(self.host, ssh_host="other")):
            args = cli.build_parser().parse_args(["host", "add", "other", "--id", "lab", "--port", "24222"])
            with self.assertRaisesRegex(ValueError, "生效中"):
                cli.cmd_host(args)
        self.assertEqual(hosts_store.get_host("lab"), self.mgr.config)
        self.assertEqual(self.mgr.config["ssh_host"], "lab")

    def test_cli_cannot_remove_host_held_by_desktop(self):
        self.add_manager()
        args = cli.build_parser().parse_args(["host", "remove", "lab"])
        with self.assertRaisesRegex(RuntimeError, "管理器"):
            cli.cmd_host(args)
        self.assertIn("lab", hosts_store.load_hosts())

    def test_change_workspace_preserves_old_directory_for_scan_and_delete(self):
        self.add_manager()
        self.record()
        self.core.save_host(dict(self.host, workspace_root="/new"))
        self.assertEqual(self.core.get_state()["rows"][0]["workspace_root"], "/work")
        row = file_console.history()[UNIT]
        with patch.object(leases.gateway, "owner_python_cmd", return_value=([], None)), \
                patch("file_console.sp.run") as run:
            run.return_value.returncode = 1
            with self.assertRaises(ValueError):
                file_console.Inventory().query(row)
            self.assertIn(b"'workspace_root': '/work'", run.call_args.kwargs["input"].splitlines()[-1])
            with self.assertRaises(RuntimeError):
                self.mgr.purge_and_delete(UNIT)
            self.assertIn(b"'workspace_root': '/work'", run.call_args.kwargs["input"].splitlines()[-1])
        self.assertIn(UNIT, self.mgr.snapshot())

    def test_reusing_host_id_does_not_clean_up_on_another_machine(self):
        self.add_manager()
        self.record()
        self.core.delete_host("lab")
        self.core.save_host(dict(self.host, ssh_host="replacement"))
        with patch.object(leases.gateway, "owner_python_cmd") as remote:
            with self.assertRaisesRegex(ValueError, "原主机"):
                self.core.managers["lab"].purge_and_delete(UNIT)
            remote.assert_not_called()

    def test_reopen_checks_saved_endpoint(self):
        self.add_manager()
        self.record()
        self.assertEqual(self.mgr.reopen_check(UNIT)["port"], 24090)
        self.core.save_host(dict(self.host, port=24100))
        with self.assertRaisesRegex(ValueError, "端口"):
            self.mgr.reopen_check(UNIT)
        # EasyTier 的连接码使用独立隧道端口，不受主机监听端口变化影响。
        self.mgr.update(UNIT, net_mode="easytier")
        self.assertEqual(self.mgr.reopen_check(UNIT)["net_mode"], "easytier")

    def test_cli_history_when_another_manager_owns_the_host(self):
        self.add_manager()
        self.record()
        state = {"rows": [], "hosts": [{"id": "lab", "available": False}]}
        with patch.object(cli.daemon_mod, "probe_daemon", return_value={"port": 24088}), \
                patch.object(cli.daemon_mod, "daemon_request", return_value=state), \
                redirect_stdout(io.StringIO()) as buf:
            cli.main(["list", "--json"])
        rows = json.loads(buf.getvalue())
        self.assertEqual([r["unit"] for r in rows], [UNIT])
        self.assertNotIn("public_key", rows[0])
