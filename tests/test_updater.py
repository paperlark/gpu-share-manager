from contextlib import redirect_stdout
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import tarfile
import threading
import unittest
from unittest.mock import patch

from support import LocalCase
import cli
import platform_compat
import updater


def _start_test_server(routes: dict):
    """Spin up a local ThreadingHTTPServer supporting Range, redirects, and fault injection."""
    recorded = []
    rec_lock = threading.Lock()
    range_re = re.compile(r"^bytes=(\d+)-(\d*)$")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            rng = self.headers.get("Range")
            with rec_lock:
                recorded.append((self.path, rng))
            spec = routes.get(self.path)
            if spec is None:
                self.send_response(404)
                self.end_headers()
                return
            if callable(spec):
                spec(self)
                return
            status = spec.get("status", 200)
            body = spec.get("body", b"")
            if isinstance(body, str):
                body = body.encode("utf-8")
            if status != 200:
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)
                return
            support_range = spec.get("range", True)
            etag = spec.get("etag", "")
            if rng and support_range:
                m = range_re.match(rng.strip())
                if m:
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else (len(body) - 1)
                    end = min(end, len(body) - 1)
                    if start > end or start >= len(body):
                        self.send_response(416)
                        self.end_headers()
                        return
                    # Optional injected failure on non-probe range requests
                    if spec.get("fail_range_after_probe") and not (start == 0 and end == 0):
                        self.send_response(500)
                        self.end_headers()
                        return
                    slice_bytes = body[start:end + 1]
                    self.send_response(206)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
                    self.send_header("Content-Length", str(len(slice_bytes)))
                    if etag:
                        self.send_header("ETag", etag)
                    self.end_headers()
                    self.wfile.write(slice_bytes)
                    return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{port}", recorded


class UpdaterTests(LocalCase):
    def test_multithread_range_download_and_sha256_verification(self):
        payload = bytes((i * 37) % 256 for i in range(65536))
        sha = hashlib.sha256(payload).hexdigest()
        srv, base, recorded = _start_test_server({
            "/asset.exe": {"body": payload, "range": True, "etag": '"v1"'},
        })
        try:
            dest = (self.root / "data") / "updates" / "asset.exe"
            progress_events = []
            res = updater.download_verified_file(
                f"{base}/asset.exe",
                dest,
                expected_sha256=sha,
                threads=4,
                min_multithread_bytes=8192,
                fallback_mirrors=(),
                progress_cb=lambda d, t: progress_events.append((d, t)),
                _allow_http=True,
            )
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(res["sha256"], sha)
            self.assertEqual(res["threads"], 4)
            self.assertEqual(res["used_mirror"], "")
            self.assertEqual(res["size"], len(payload))
            self.assertTrue(progress_events and progress_events[-1] == (len(payload), len(payload)))
            range_headers = [r for _, r in recorded if r and r != "bytes=0-0"]
            self.assertEqual(len(range_headers), 4)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_range_unsupported_or_mid_failure_falls_back_to_single_stream(self):
        payload = b"ABCD1234" * 4096
        sha = hashlib.sha256(payload).hexdigest()
        srv, base, _ = _start_test_server({
            "/no-range.exe": {"body": payload, "range": False},
            "/flaky-range.exe": {"body": payload, "range": True, "fail_range_after_probe": True},
        })
        try:
            d1 = (self.root / "data") / "updates" / "no-range.exe"
            r1 = updater.download_verified_file(
                f"{base}/no-range.exe", d1, expected_sha256=sha, threads=4,
                min_multithread_bytes=4096, fallback_mirrors=(), _allow_http=True,
            )
            self.assertEqual(d1.read_bytes(), payload)
            self.assertEqual(r1["threads"], 1)

            d2 = (self.root / "data") / "updates" / "flaky-range.exe"
            r2 = updater.download_verified_file(
                f"{base}/flaky-range.exe", d2, expected_sha256=sha, threads=4,
                min_multithread_bytes=4096, fallback_mirrors=(), _allow_http=True,
            )
            self.assertEqual(d2.read_bytes(), payload)
            self.assertEqual(r2["threads"], 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mirror_fallback_skips_tampered_mirror_and_verifies_sha256(self):
        payload = b"CLEAN-RELEASE-BINARY" * 1024
        sha = hashlib.sha256(payload).hexdigest()
        tampered = b"TAMPERED-BINARY-XXXX" * 1024
        srv_direct, base_direct, _ = _start_test_server({
            "/rel/pkg.tar.gz": {"status": 503, "body": b"down"},
        })
        srv_mirror, base_mirror, _ = _start_test_server({
            f"/bad/{base_direct}/rel/pkg.tar.gz": {"body": tampered, "range": False},
            f"/good/{base_direct}/rel/pkg.tar.gz": {"body": payload, "range": True},
        })
        try:
            dest = (self.root / "data") / "updates" / "pkg.tar.gz"
            res = updater.download_verified_file(
                f"{base_direct}/rel/pkg.tar.gz",
                dest,
                expected_sha256=sha,
                threads=2,
                min_multithread_bytes=4096,
                fallback_mirrors=(f"{base_mirror}/bad/", f"{base_mirror}/good/"),
                _allow_http=True,
            )
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(res["used_mirror"], f"{base_mirror}/good/")
            self.assertEqual(res["threads"], 1)
            self.assertEqual(res["sha256"], sha)

            # If only tampered mirror exists, must reject with SHA256 mismatch error
            dest2 = (self.root / "data") / "updates" / "pkg2.tar.gz"
            with self.assertRaises(ValueError) as ctx:
                updater.download_verified_file(
                    f"{base_direct}/rel/pkg.tar.gz",
                    dest2,
                    expected_sha256=sha,
                    threads=1,
                    fallback_mirrors=(f"{base_mirror}/bad/",),
                    _allow_http=True,
                )
            self.assertIn("SHA256", str(ctx.exception))
            self.assertFalse(dest2.exists())
        finally:
            for s in (srv_direct, srv_mirror):
                s.shutdown()
                s.server_close()

    def test_mirrors_never_used_without_expected_sha256_or_when_direct_only(self):
        srv_direct, base_direct, _ = _start_test_server({
            "/rel/app.exe": {"status": 503},
        })
        srv_mirror, base_mirror, mirror_rec = _start_test_server({
            f"/m/{base_direct}/rel/app.exe": {"body": b"unverified-payload", "range": False},
        })
        try:
            # Empty expected_sha256 -> must NOT fall back to third-party mirrors
            with self.assertRaises(RuntimeError):
                updater.download_verified_file(
                    f"{base_direct}/rel/app.exe",
                    (self.root / "data") / "updates" / "app.exe",
                    expected_sha256="",
                    threads=1,
                    fallback_mirrors=(f"{base_mirror}/m/",),
                    _allow_http=True,
                )
            self.assertEqual(mirror_rec, [])

            # mirror="direct" disables fallback even when SHA256 is provided
            sha = hashlib.sha256(b"unverified-payload").hexdigest()
            with self.assertRaises(RuntimeError):
                updater.download_verified_file(
                    f"{base_direct}/rel/app.exe",
                    (self.root / "data") / "updates" / "app2.exe",
                    expected_sha256=sha,
                    mirror="direct",
                    threads=1,
                    fallback_mirrors=(f"{base_mirror}/m/",),
                    _allow_http=True,
                )
            self.assertEqual(mirror_rec, [])
        finally:
            for s in (srv_direct, srv_mirror):
                s.shutdown()
                s.server_close()

    def test_custom_mirror_respects_allow_mirrors(self):
        url = "https://github.com/example/repo/releases/download/v1/asset.exe"
        mirror = "https://mirror.example/"
        with patch.dict(os.environ, GPU_SHARE_MIRROR=mirror):
            self.assertEqual(updater.build_candidate_urls(url, allow_mirrors=False), [(url, "")])
            self.assertEqual(updater.build_candidate_urls(url)[0], (mirror + url, mirror))

    @patch.object(platform_compat, "IS_WINDOWS", True)
    def test_desktop_installer_requires_checksum_before_download(self):
        info = updater.evaluate_manifest({
            "latest": "1.2.0",
            "platforms": {"windows": {"url": "https://github.com/example/setup.exe"}},
        })
        with patch.object(updater, "download_verified_file") as download:
            with self.assertRaisesRegex(ValueError, "SHA256"):
                updater.download_installer(info["installer_url"], info["installer_name"], info["installer_sha256"])
            download.assert_not_called()

    def test_fetch_manifest_direct_first_then_valid_mirror_skipping_html(self):
        good_manifest = json.dumps({"latest": "1.2.0", "force": False})
        srv_direct, base_direct, _ = _start_test_server({
            "/manifest.json": {"status": 502, "body": "bad gateway"},
        })
        srv_mirror, base_mirror, _ = _start_test_server({
            f"/html/{base_direct}/manifest.json": {"body": "<html>blocked</html>"},
            f"/ok/{base_direct}/manifest.json": {"body": good_manifest},
        })
        try:
            data = updater.fetch_manifest(
                urls=(f"{base_direct}/manifest.json",),
                fallback_mirrors=(f"{base_mirror}/html/", f"{base_mirror}/ok/"),
                _allow_http=True,
            )
            self.assertEqual(data["latest"], "1.2.0")
        finally:
            for s in (srv_direct, srv_mirror):
                s.shutdown()
                s.server_close()

    def test_safe_extract_tar_rejects_traversal_and_symlinks(self):
        bad_trav = self.root / "trav.tar.gz"
        with tarfile.open(bad_trav, "w:gz") as tf:
            ti = tarfile.TarInfo("../evil.txt")
            ti.size = 4
            tf.addfile(ti, io.BytesIO(b"evil"))
        with self.assertRaises(ValueError):
            updater._safe_extract_tar(bad_trav, self.root / "out1")

        bad_sym = self.root / "sym.tar.gz"
        with tarfile.open(bad_sym, "w:gz") as tf:
            ti = tarfile.TarInfo("pkg/link")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tf.addfile(ti)
        with self.assertRaises(ValueError):
            updater._safe_extract_tar(bad_sym, self.root / "out2")

    def test_apply_update_guards_and_linux_tarball_flow(self):
        install_dir = self.root / "installed"
        (install_dir / "app").mkdir(parents=True)
        (install_dir / "app" / "cli.py").write_text("# cli\n", encoding="utf-8")

        # Build a tiny valid Linux release tarball
        tar_path = (self.root / "data") / "updates" / "gpu-share-manager-linux-v1.2.0.tar.gz"
        tar_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "w:gz") as tf:
            content = b"#!/usr/bin/env bash\nexit 0\n"
            ti = tarfile.TarInfo("gpu-share-manager-linux-v1.2.0/install.sh")
            ti.size = len(content)
            ti.mode = 0o755
            tf.addfile(ti, io.BytesIO(content))
        sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()

        fake_info = {
            "current": "1.1.0",
            "latest": "1.2.0",
            "platform": "linux",
            "has_update": True,
            "force": False,
            "force_reason": "",
            "released_at": "",
            "message": "",
            "release_notes": "",
            "release_url": "https://github.com/paperlark/gpu-share-manager/releases/tag/v1.2.0",
            "installer_url": "https://github.com/paperlark/gpu-share-manager/releases/download/v1.2.0/gpu-share-manager-linux-v1.2.0.tar.gz",
            "installer_name": "gpu-share-manager-linux-v1.2.0.tar.gz",
            "installer_sha256": sha,
            "repo": "paperlark/gpu-share-manager",
        }

        # Active leases block upgrade without --force
        with patch.object(updater, "check_for_update", return_value=fake_info):
            with self.assertRaises(RuntimeError) as ctx:
                updater.apply_update(install_dir=install_dir, active_leases_count=2, force=False)
            self.assertIn("2 条生效中", str(ctx.exception))

        # Already up-to-date skips download without --force
        same_info = dict(fake_info, latest="1.1.0", has_update=False)
        with patch.object(updater, "check_for_update", return_value=same_info), \
                patch.object(updater, "download_installer_detailed") as mock_dl:
            res = updater.apply_update(install_dir=install_dir, force=False)
            self.assertTrue(res["up_to_date"])
            self.assertFalse(res["applied"])
            mock_dl.assert_not_called()

        # Linux tarball extraction + install.sh execution
        ran_cmds = []
        class FakeCompleted:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def fake_run(cmd, **kwargs):
            ran_cmds.append(cmd)
            return FakeCompleted()

        dl_res = {
            "path": str(tar_path), "sha256": sha, "size": tar_path.stat().st_size,
            "source_url": fake_info["installer_url"], "used_mirror": "", "threads": 1, "elapsed": 0.1,
        }
        with patch.object(platform_compat, "IS_WINDOWS", False), \
                patch.object(updater, "check_for_update", return_value=fake_info), \
                patch.object(updater, "download_installer_detailed", return_value=dl_res), \
                patch.object(updater.shutil, "which", side_effect=lambda x: "/usr/bin/bash" if x == "bash" else None), \
                patch.object(updater, "_linux_daemon_running", return_value=False), \
                patch.object(updater, "_linux_systemd_active", return_value=False), \
                patch.object(updater.sp, "run", side_effect=fake_run):
            res = updater.apply_update(install_dir=install_dir, force=False)
        self.assertTrue(res["applied"])
        self.assertEqual(res["mode"], "linux_in_place")
        self.assertEqual(len(ran_cmds), 1)
        self.assertEqual(ran_cmds[0][0], "bash")
        self.assertIn("--dir", ran_cmds[0])
        self.assertIn(str(install_dir.resolve()), ran_cmds[0])
        self.assertIn("--no-deps", ran_cmds[0])

    def test_apply_update_windows_launches_detached_and_cli_json(self):
        install_dir = self.root / "win_inst"
        (install_dir / "app").mkdir(parents=True)
        (install_dir / "app" / "cli.py").write_text("# cli\n", encoding="utf-8")
        fake_setup = (self.root / "data") / "updates" / "GPUShareManager-Setup-v1.2.0.exe"
        fake_setup.parent.mkdir(parents=True, exist_ok=True)
        fake_setup.write_bytes(b"MZ-fake-setup")
        sha = hashlib.sha256(fake_setup.read_bytes()).hexdigest()

        fake_info = {
            "current": "1.1.0", "latest": "1.2.0", "platform": "windows", "has_update": True,
            "force": False, "force_reason": "", "released_at": "", "message": "", "release_notes": "",
            "release_url": "https://github.com/paperlark/gpu-share-manager/releases/tag/v1.2.0",
            "installer_url": "https://github.com/paperlark/gpu-share-manager/releases/download/v1.2.0/GPUShareManager-Setup-v1.2.0.exe",
            "installer_name": "GPUShareManager-Setup-v1.2.0.exe", "installer_sha256": sha,
            "repo": "paperlark/gpu-share-manager",
        }
        dl_res = {
            "path": str(fake_setup), "sha256": sha, "size": 13,
            "source_url": fake_info["installer_url"], "used_mirror": "https://cdn.gh-proxy.org/",
            "threads": 4, "elapsed": 0.4,
        }
        spawned = []
        with patch.object(platform_compat, "IS_WINDOWS", True), \
                patch.object(updater, "check_for_update", return_value=fake_info), \
                patch.object(updater, "download_installer_detailed", return_value=dl_res), \
                patch.object(updater, "_is_windows_app_running", return_value=False), \
                patch.object(updater.sp, "Popen", side_effect=lambda cmd, **kw: spawned.append((cmd, kw))), \
                patch.object(cli, "_count_active_leases", return_value=0), \
                redirect_stdout(io.StringIO()) as out:
            cli.main(["update", "--apply", "--dir", str(install_dir), "--threads", "4", "--json"])
        parsed = json.loads(out.getvalue())
        self.assertTrue(parsed["applied"])
        self.assertTrue(parsed["detached"])
        self.assertEqual(parsed["download"]["threads"], 4)
        self.assertEqual(parsed["download"]["used_mirror"], "https://cdn.gh-proxy.org/")
        self.assertEqual(len(spawned), 1)
        self.assertIn("--upgrade", spawned[0][0])
        self.assertIn("--silent", spawned[0][0])

    def test_apply_update_refuses_git_checkout_without_explicit_dir(self):
        repo_dir = self.root / "dev_repo"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / "app").mkdir(parents=True)
        (repo_dir / "app" / "cli.py").write_text("# cli\n", encoding="utf-8")
        with patch.object(updater.hosts_store, "APP_DIR", repo_dir):
            with self.assertRaises(RuntimeError) as ctx:
                updater.apply_update(install_dir=None)
            self.assertIn("Git", str(ctx.exception))

    def test_count_active_leases_reads_offline_history_dict(self):
        hdir = self.root / "data" / "hosts" / "lab"
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / "history.json").write_text(json.dumps({
            "gpu-lease-aaaa1111bbbb2222": {"state": "使用中"},
            "gpu-lease-cccc3333dddd4444": {"state": "已撤销"},
        }, ensure_ascii=False), encoding="utf-8")
        with patch.object(cli.daemon_mod, "daemon_request", side_effect=RuntimeError("offline")):
            self.assertEqual(cli._count_active_leases(), 1)

    def test_count_active_leases_includes_hosts_held_by_desktop(self):
        self.add_manager()
        self.mgr.update("gpu-lease-aaaa1111bbbb2222", state="使用中", created=1)
        self.mgr.update("gpu-lease-cccc3333dddd4444", state="已撤销", created=2)
        state = {"rows": [], "hosts": [{"id": "lab", "available": False}]}
        with patch.object(cli.daemon_mod, "daemon_request", return_value=state):
            self.assertEqual(cli._count_active_leases(), 1)
            # 后台接管后以实时状态为准，不再重复统计该主机的历史。
            state["hosts"][0]["available"] = True
            state["rows"] = [{"target": "lab", "state": "使用中"}]
            self.assertEqual(cli._count_active_leases(), 1)

    def test_unreadable_history_does_not_hide_live_daemon_leases(self):
        hdir = self.root / "data" / "hosts" / "other"
        hdir.mkdir(parents=True)
        (hdir / "history.json").write_text("{", encoding="utf-8")
        state = {"rows": [{"target": "lab", "state": "使用中"}],
                 "hosts": [{"id": "lab", "available": True}, {"id": "other", "available": False}]}
        with patch.object(cli.daemon_mod, "daemon_request", return_value=state):
            self.assertEqual(cli._count_active_leases(), 1)


if __name__ == "__main__":
    unittest.main()
