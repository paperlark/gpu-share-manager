"""仅使用临时主机配置，测试不需要 SSH / Tailscale / GPU。"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import hosts_store
import service_core


class LocalCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, GPU_MANAGER_DATA_DIR=str(self.root / "data"),
                         USERPROFILE=tmp.name, HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(Path.home(), self.root)
        self.assertEqual(hosts_store.data_dir(), self.root / "data")
        self.host = dict(id="lab", ssh_host="lab", user="tester", home="/home/tester",
                         workspace_root="/work", gpu_count=4, port=24090)
        self.core = service_core.ServiceCore()
        self.addCleanup(self.core.shutdown)

    def add_manager(self):
        self.core.save_host(self.host)
        self.mgr = self.core.managers["lab"]
