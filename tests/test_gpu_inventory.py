import contextlib
import io
import json
from pathlib import Path
from unittest.mock import patch

from support import LocalCase
import cli
import hosts_store
import leases
import ssh_scanner
from gateway import lease_timer


def inventory(ids):
    return dict(gpu_count=len(ids), gpu_model="A100",
                gpu_inventory=[{"index": i, "name": "A100"} for i in ids])


def probe(ids):
    data = dict(inventory(ids), user="tester", home="/home/tester")
    return ssh_scanner._build_probed_host(data, host_id="lab", transport="ssh", ssh_host="lab", ssh_config="")


class InventoryTests(LocalCase):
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
