import base64
import contextlib
import io
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

from support import LocalCase
import cli
import hosts_store
import leases
import ssh_scanner
from gateway import lease_timer, start_lease


def inventory(ids):
    return dict(gpu_count=len(ids), gpu_model="A100",
                gpu_inventory=[{"index": i, "name": "A100"} for i in ids])


def probe(ids):
    data = dict(inventory(ids), user="tester", home="/home/tester")
    return ssh_scanner._build_probed_host(data, host_id="lab", transport="ssh", ssh_host="lab", ssh_config="")


class InventoryTests(LocalCase):
    def test_selective_query_uses_device_minors_instead_of_row_indices(self):
        csv = "00000000:9B:00.0, A800, 81920\n0000:34:00.0, A800, 81920\n"
        with patch.object(Path, "is_dir", return_value=True), \
                patch.object(Path, "read_text", autospec=True, side_effect=[
                    "Device Minor:\t7\n", "Device Minor:\t2\n",
                ]) as read_info, \
                patch.object(subprocess, "check_output", return_value=csv) as query:
            self.assertEqual(start_lease.gpu_inventory(), [(7, "A800", "81920"), (2, "A800", "81920")])
        self.assertEqual([c.args[0].parent.name for c in read_info.call_args_list], ["0000:9b:00.0", "0000:34:00.0"])
        query.assert_called_once()
        self.assertIn("--query-gpu=pci.bus_id,name,memory.total", query.call_args.args[0])

    def test_incomplete_pci_mapping_falls_back_to_xml(self):
        csv = "00000000:9B:00.0, A800, 81920\n00000000:34:00.0, A800, 81920\n"
        xml = b"<nvidia_smi_log><gpu><minor_number>3</minor_number><product_name>A800</product_name></gpu></nvidia_smi_log>"
        with patch.object(Path, "is_dir", return_value=True), \
                patch.object(Path, "read_text", side_effect=["Device Minor: 7\n", FileNotFoundError]), \
                patch.object(subprocess, "check_output", side_effect=[csv, xml]) as query:
            self.assertEqual(start_lease.gpu_inventory(), [(3, "A800", "0")])
        self.assertEqual(query.call_args.args[0], ["nvidia-smi", "-q", "-x"])
        self.assertLessEqual(query.call_args.kwargs["timeout"], 7)

    def test_gpu_timeout_surfaces_as_gpu_error_without_attempting_cleanup(self):
        self.add_manager()
        wire_key = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(32)
        public_key = "ssh-ed25519 " + base64.b64encode(wire_key).decode("ascii")
        with patch.object(leases.gateway, "owner", return_value='{"gpu_error": "timeout"}') as owner:
            with self.assertRaisesRegex(RuntimeError, "nvidia-smi.*超时"):
                with leases.gateway.lease(public_key, 32, True, target="lab"):
                    self.fail("A timed-out GPU check cannot start a lease")
        owner.assert_called_once()

    def test_empty_or_duplicate_probe_does_not_invent_a_gpu(self):
        for ids in ([], [1, 1]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                probe(ids)

    def test_probe_preserves_noncontiguous_minor_numbers(self):
        saved = hosts_store.upsert_host(probe([1, 3]))
        self.assertEqual(saved["gpu_count"], 2)
        self.assertEqual(saved["enabled_gpus"], [1, 3])
        self.assertEqual(leases.gateway.validate_cards("lab", "1,3"), [1, 3])
        with self.assertRaises(ValueError):
            leases.gateway.validate_cards("lab", "0")
        (self.root / "host_cfg.json").write_text(json.dumps(saved), encoding="ascii")
        with patch.object(Path, "is_char_device", return_value=True):
            self.assertTrue(lease_timer._validate_gpus(self.root, "3"))
            self.assertFalse(lease_timer._validate_gpus(self.root, "0"))

    def test_stale_probe_cannot_replace_edited_host(self):
        self.add_manager()
        before = self.mgr.config
        self.core.save_host(dict(before, label="改过的名称", enabled_gpus=[2]))
        with self.assertRaisesRegex(ValueError, "配置已变化"):
            leases.refresh_inventory(before, inventory([0, 1]), self.mgr)
        self.assertEqual(hosts_store.get_host("lab")["enabled_gpus"], [2])

    def test_loss_of_only_shared_gpu_must_not_enable_reserved_cards(self):
        self.host["enabled_gpus"] = [3]
        self.add_manager()
        with patch.object(ssh_scanner, "probe_ssh_host", return_value=inventory([0, 1])):
            with self.assertRaisesRegex(ValueError, "卡池"):
                self.core.refresh_host_gpus("lab")
        self.assertEqual(hosts_store.get_host("lab")["enabled_gpus"], [3])

    def test_refresh_preserves_intersection_and_non_gpu_settings(self):
        self.host["enabled_gpus"] = [1, 3]
        self.add_manager()
        with patch.object(ssh_scanner, "probe_ssh_host", return_value=inventory([0, 1])):
            self.core.refresh_host_gpus("lab")
        self.assertEqual(self.mgr.config["enabled_gpus"], [1])
        self.assertEqual(self.mgr.config["workspace_root"], "/work")
        self.assertEqual(hosts_store.get_host("lab"), self.mgr.config)

    def test_offline_cli_refresh_drops_removed_indices(self):
        hosts_store.upsert_host(dict(self.host, enabled_gpus=[1, 3]))
        with patch.object(ssh_scanner, "probe_ssh_host", return_value=inventory([0, 1])), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_host(cli.build_parser().parse_args(["host", "refresh", "lab"]))
        self.assertEqual(hosts_store.get_host("lab")["enabled_gpus"], [1])

    def test_full_pool_still_tracks_the_whole_inventory(self):
        self.add_manager()
        with patch.object(ssh_scanner, "probe_ssh_host", return_value=inventory([0, 1, 2, 3, 4])):
            self.core.refresh_host_gpus("lab")
        self.assertEqual(self.mgr.config["enabled_gpus"], [0, 1, 2, 3, 4])
