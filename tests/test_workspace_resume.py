"""Verify workspace ownership and reuse on a real private Linux filesystem."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform == "linux", "Requires Linux O_PATH and flock")
class WorkspaceResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.unit = "gpu-lease-aaaaaaaaaaaaaaaa"
        self.workspace = root / "workspace"
        self.extra = root / "storage"
        self.base = root / self.unit
        for p in (self.base, self.workspace, self.extra):
            p.mkdir(mode=0o700)
        self.work = self.workspace / self.unit
        self.volume = self.extra / self.unit
        self.receipt = self.workspace / ".gpu-lease-ids" / self.unit
        cfg = dict(user="tester", home=str(self.workspace), gpu_count=1)
        (self.base / "host_cfg.json").write_text(json.dumps(cfg))
        (self.base / "workpath").write_text(str(self.work))
        (self.base / "receipt").write_text(str(self.receipt))
        script = Path(__file__).resolve().parents[1] / "app/gateway/restricted_session.py"
        # Run the actual pre-mount initialization, without executing bubblewrap.
        self.init = compile(script.read_text().split('\nargs = ["/usr/bin/bwrap"')[0], str(script), 'exec')

    def start(self, reuse=True, extra=True):
        for marker in ("home-id", "extra-ids.json", "reuse-workspace"):
            (self.base / marker).unlink(missing_ok=True)
        if reuse:
            (self.base / "reuse-workspace").touch()
        dirs = [dict(id="Share", path=str(self.extra))] if extra else []
        (self.base / "extra_dirs.json").write_text(json.dumps(dirs))
        old = os.umask(0o077)
        try:
            exec(self.init, {"__file__": str(self.base / "session.py")})
        finally:
            os.umask(old)

    def test_reattach_keeps_files_and_detached_volume_receipt(self):
        self.start(reuse=False)
        (self.work / "run").write_text("checkpoint")
        (self.volume / "log").write_text("training")
        roots = json.loads(self.receipt.read_text())["roots"]
        self.start(extra=False)
        self.assertFalse((self.base / "extra-ids.json").exists())
        self.assertEqual(json.loads(self.receipt.read_text())["roots"], roots)
        self.start()
        self.assertEqual((self.work / "run").read_text(), "checkpoint")
        self.assertEqual((self.volume / "log").read_text(), "training")
        self.assertEqual(json.loads(self.receipt.read_text())["roots"], roots)

    def test_reject_replaced_directory_and_missing_receipt(self):
        self.start(reuse=False, extra=False)
        self.work.rename(self.workspace / "previous")
        self.work.mkdir(mode=0o700)
        with self.assertRaises(SystemExit):
            self.start()
        self.receipt.unlink()
        with self.assertRaises(FileExistsError):
            self.start()
        self.assertFalse(self.volume.exists())
