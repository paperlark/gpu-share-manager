"""Background version check, multi-threaded SHA256-verified downloads with mirror fallback, and in-place self-upgrade."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess as sp
import tarfile
import threading
import time
import urllib.error
import urllib.request

import hosts_store
import platform_compat
from version import (
    APP_VERSION, DEFAULT_DOWNLOAD_THREADS, GITHUB_MIRROR_PREFIXES, GITHUB_REPO, MANIFEST_URLS, RELEASE_PAGE_URL,
)

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)

MAX_DOWNLOAD_THREADS = 8
MIN_MULTITHREAD_BYTES = 2 * 1024 * 1024
MAX_INSTALLER_BYTES = 100 * 1024 * 1024
CHUNK_SIZE = 65536

GITHUB_MIRRORABLE_PREFIXES = (
    "https://github.com/",
    "https://raw.githubusercontent.com/",
)
DIRECT_ONLY_TOKENS = {"none", "off", "direct", "0", "false"}


class _Sha256MismatchError(ValueError):
    """Internal marker so mirror fallback can distinguish hash mismatch from transport errors."""


def parse_version(ver: str) -> tuple:
    m = SEMVER_RE.match(str(ver or "").strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _parse_iso_utc(raw: str):
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_allowed_url(url: str, *, _allow_http: bool = False) -> bool:
    u = str(url or "").strip()
    if not u or any(ch.isspace() for ch in u):
        return False
    if u.startswith("https://"):
        return True
    return bool(_allow_http and u.startswith("http://"))


def normalize_mirror_prefix(raw: str, *, _allow_http: bool = False) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if not _is_allowed_url(text, _allow_http=_allow_http):
        raise ValueError("镜像前缀无效（必须为 HTTPS 地址，如 https://cdn.gh-proxy.org/）。")
    return text.rstrip("/") + "/"


def _resolve_mirror_setting(mirror=None, *, _allow_http: bool = False) -> tuple:
    """Return (custom_prefix, allow_fallbacks)."""
    raw = os.environ.get("GPU_SHARE_MIRROR", "") if mirror is None else str(mirror or "")
    text = raw.strip()
    if not text:
        return "", True
    if text.lower() in DIRECT_ONLY_TOKENS:
        return "", False
    return normalize_mirror_prefix(text, _allow_http=_allow_http), True


def _is_mirrorable_url(url: str, *, _allow_http: bool = False) -> bool:
    if url.startswith(GITHUB_MIRRORABLE_PREFIXES):
        return True
    return bool(_allow_http and url.startswith(("http://", "https://")))


def build_candidate_urls(
    url: str,
    *,
    mirror=None,
    fallback_mirrors=GITHUB_MIRROR_PREFIXES,
    allow_mirrors: bool = True,
    _allow_http: bool = False,
) -> list:
    """Return ordered [(candidate_url, mirror_label)] list; mirror_label == '' means direct."""
    if not _is_allowed_url(url, _allow_http=_allow_http):
        raise ValueError("下载地址无效（必须为 HTTPS）。")
    custom, env_allow = _resolve_mirror_setting(mirror, _allow_http=_allow_http)
    mirrorable = _is_mirrorable_url(url, _allow_http=_allow_http)
    out = []
    seen = set()

    def add(cand_url: str, label: str):
        if cand_url not in seen:
            seen.add(cand_url)
            out.append((cand_url, label))

    if allow_mirrors and custom and mirrorable:
        add(custom + url, custom)
    add(url, "")
    if allow_mirrors and env_allow and mirrorable:
        for raw_m in (fallback_mirrors or ()):
            try:
                prefix = normalize_mirror_prefix(raw_m, _allow_http=_allow_http)
            except ValueError:
                continue
            if prefix:
                add(prefix + url, prefix)
    return out


def evaluate_manifest(manifest: dict, current_version: str = APP_VERSION, *, now_utc=None) -> dict:
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json 格式无效。")
    latest = str(manifest.get("latest") or manifest.get("version") or "").strip()
    if not SEMVER_RE.match(latest):
        raise ValueError("manifest.json 缺少合法版本号。")

    cur_t = parse_version(current_version)
    lat_t = parse_version(latest)
    has_update = lat_t > cur_t

    force = False
    force_reason = ""
    if has_update:
        if bool(manifest.get("force")):
            force = True
            force_reason = "该版本包含必须升级的重要更新。"
        force_below = str(manifest.get("force_below") or manifest.get("min_version") or "").strip()
        if force_below and SEMVER_RE.match(force_below) and cur_t < parse_version(force_below):
            force = True
            force_reason = f"当前版本低于最低兼容版本 v{force_below}。"
        force_versions = manifest.get("force_versions") or []
        if isinstance(force_versions, list):
            norm_cur = ".".join(str(x) for x in cur_t)
            for fv in force_versions:
                if ".".join(str(x) for x in parse_version(str(fv))) == norm_cur:
                    force = True
                    force_reason = f"当前版本 v{current_version} 存在需要升级的问题。"
                    break
        if force:
            hours = manifest.get("force_after_hours") or 0
            try:
                hours = float(hours)
            except (TypeError, ValueError):
                hours = 0
            if hours > 0:
                rel_dt = _parse_iso_utc(manifest.get("released_at"))
                ref_now = now_utc or datetime.now(timezone.utc)
                if rel_dt is not None and (ref_now - rel_dt).total_seconds() < hours * 3600:
                    force = False
                    force_reason = ""

    plat_key = "windows" if platform_compat.IS_WINDOWS else "linux"
    platforms = manifest.get("platforms") if isinstance(manifest.get("platforms"), dict) else {}
    plat_obj = platforms.get(plat_key) if isinstance(platforms.get(plat_key), dict) else {}

    if plat_key == "windows":
        installer_url = str(plat_obj.get("url") or manifest.get("installer_url") or "").strip()
        installer_sha256 = str(plat_obj.get("sha256") or manifest.get("installer_sha256") or "").strip().lower()
        installer_name = str(plat_obj.get("name") or manifest.get("installer_name") or f"GPUShareManager-Setup-v{latest}.exe").strip()
        installer_name = Path(installer_name).name
        if not installer_name.lower().endswith(".exe"):
            installer_name = f"GPUShareManager-Setup-v{latest}.exe"
    else:
        installer_url = str(plat_obj.get("url") or "").strip()
        installer_sha256 = str(plat_obj.get("sha256") or "").strip().lower()
        installer_name = str(plat_obj.get("name") or f"gpu-share-manager-linux-v{latest}.tar.gz").strip()
        installer_name = Path(installer_name).name
        if not installer_name.lower().endswith(".tar.gz"):
            installer_name = f"gpu-share-manager-linux-v{latest}.tar.gz"

    if installer_url and not installer_url.startswith("https://"):
        installer_url = ""
    if installer_sha256 and not SHA256_RE.fullmatch(installer_sha256):
        installer_sha256 = ""

    release_url = str(manifest.get("release_url") or RELEASE_PAGE_URL).strip()
    if not release_url.startswith("https://"):
        release_url = RELEASE_PAGE_URL

    return {
        "current": current_version,
        "latest": latest,
        "platform": plat_key,
        "has_update": has_update,
        "force": force,
        "force_reason": force_reason,
        "released_at": str(manifest.get("released_at") or ""),
        "message": str(manifest.get("message") or ""),
        "release_notes": str(manifest.get("release_notes") or ""),
        "release_url": release_url,
        "installer_url": installer_url,
        "installer_name": installer_name,
        "installer_sha256": installer_sha256,
        "repo": GITHUB_REPO,
    }


def fetch_manifest(
    urls=MANIFEST_URLS,
    timeout: float = 6.0,
    *,
    mirror=None,
    fallback_mirrors=GITHUB_MIRROR_PREFIXES,
    _allow_http: bool = False,
) -> dict:
    last_err = None
    headers = {
        "User-Agent": f"GPUShareManager/{APP_VERSION}",
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    custom, allow_fallbacks = _resolve_mirror_setting(mirror, _allow_http=_allow_http)
    url_list = [u for u in (urls or ()) if _is_allowed_url(u, _allow_http=_allow_http)]
    candidates = []
    seen = set()

    def add(u: str):
        if u not in seen:
            seen.add(u)
            candidates.append(u)

    if custom:
        for u in url_list:
            if _is_mirrorable_url(u, _allow_http=_allow_http):
                add(custom + u)
    # Direct GitHub URLs always come before third-party fallback mirrors.
    for u in url_list:
        add(u)
    if allow_fallbacks:
        for u in url_list:
            if not _is_mirrorable_url(u, _allow_http=_allow_http):
                continue
            for raw_m in (fallback_mirrors or ()):
                try:
                    prefix = normalize_mirror_prefix(raw_m, _allow_http=_allow_http)
                except ValueError:
                    continue
                if prefix:
                    add(prefix + u)

    for url in candidates:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(256 * 1024)
            data = json.loads(raw.decode("utf-8-sig"))
            if isinstance(data, dict) and SEMVER_RE.match(str(data.get("latest") or data.get("version") or "").strip()):
                return data
            last_err = ValueError("manifest.json 缺少合法版本号。")
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"无法获取更新清单（{last_err}）")


def check_for_update(
    current_version: str = APP_VERSION,
    urls=MANIFEST_URLS,
    timeout: float = 6.0,
    *,
    mirror=None,
    fallback_mirrors=GITHUB_MIRROR_PREFIXES,
) -> dict:
    manifest = fetch_manifest(urls=urls, timeout=timeout, mirror=mirror, fallback_mirrors=fallback_mirrors)
    return evaluate_manifest(manifest, current_version=current_version)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            buf = fp.read(131072)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def _stream_response_to_file(resp, tmp_path: Path, *, max_bytes: int, progress_cb=None) -> int:
    cl_raw = resp.headers.get("Content-Length", "").strip()
    total_hint = int(cl_raw) if cl_raw.isdigit() else 0
    if total_hint > max_bytes:
        raise ValueError("安装包体积超出限制，已中止下载。")
    written = 0
    with tmp_path.open("wb") as out:
        while True:
            chunk = resp.read(CHUNK_SIZE)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                raise ValueError("安装包体积超出限制，已中止下载。")
            out.write(chunk)
            if progress_cb is not None:
                progress_cb(written, total_hint)
    if total_hint > 0 and written != total_hint:
        raise IOError(f"下载不完整（预期 {total_hint} 字节，实际 {written} 字节）。")
    return written


def _download_single_stream(url: str, tmp_path: Path, *, max_bytes: int, timeout: float, progress_cb=None) -> int:
    headers = {
        "User-Agent": f"GPUShareManager/{APP_VERSION}",
        "Accept-Encoding": "identity",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return _stream_response_to_file(resp, tmp_path, max_bytes=max_bytes, progress_cb=progress_cb)


def _download_ranged_multithread(
    url: str,
    tmp_path: Path,
    total_size: int,
    *,
    threads: int,
    timeout: float,
    etag: str = "",
    progress_cb=None,
) -> int:
    worker_count = max(2, min(int(threads), MAX_DOWNLOAD_THREADS, total_size))
    part_size = (total_size + worker_count - 1) // worker_count
    ranges = []
    pos = 0
    while pos < total_size:
        end = min(total_size - 1, pos + part_size - 1)
        ranges.append((pos, end))
        pos = end + 1

    with tmp_path.open("wb") as pre:
        pre.truncate(total_size)

    lock = threading.Lock()
    done_bytes = [0]
    abort = threading.Event()
    per_req_timeout = max(8.0, min(float(timeout), 30.0))

    def fetch_slice(start: int, end: int):
        expected_len = end - start + 1
        last_exc = None
        for attempt in range(2):
            if abort.is_set():
                return
            written_this = 0
            try:
                headers = {
                    "User-Agent": f"GPUShareManager/{APP_VERSION}",
                    "Accept-Encoding": "identity",
                    "Range": f"bytes={start}-{end}",
                }
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=per_req_timeout) as resp:
                    if getattr(resp, "status", None) != 206:
                        raise IOError(f"分段请求未返回 206（HTTP {getattr(resp, 'status', '?')}）")
                    if etag:
                        resp_etag = (resp.headers.get("ETag") or "").strip()
                        if resp_etag and resp_etag != etag:
                            raise IOError("远端文件 ETag 在分段下载期间发生变化。")
                    cr = (resp.headers.get("Content-Range") or "").strip()
                    if cr:
                        m = CONTENT_RANGE_RE.match(cr)
                        if not m or int(m.group(1)) != start or int(m.group(2)) != end or int(m.group(3)) != total_size:
                            raise IOError(f"分段 Content-Range 不匹配：{cr}")
                    with tmp_path.open("r+b") as out:
                        out.seek(start)
                        while True:
                            if abort.is_set():
                                return
                            chunk = resp.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            if written_this + len(chunk) > expected_len:
                                raise IOError("分段返回字节数超出预期。")
                            out.write(chunk)
                            written_this += len(chunk)
                            with lock:
                                done_bytes[0] += len(chunk)
                                cur_done = done_bytes[0]
                            if progress_cb is not None:
                                progress_cb(cur_done, total_size)
                if written_this != expected_len:
                    raise IOError(f"分段下载不完整（{written_this}/{expected_len}）。")
                return
            except Exception as exc:
                if written_this > 0:
                    with lock:
                        done_bytes[0] = max(0, done_bytes[0] - written_this)
                last_exc = exc
                if attempt == 0 and not abort.is_set():
                    time.sleep(0.2)
                    continue
                abort.set()
                raise last_exc

    with ThreadPoolExecutor(max_workers=len(ranges), thread_name_prefix="gpu-upd") as pool:
        futs = [pool.submit(fetch_slice, s, e) for s, e in ranges]
        for fut in as_completed(futs):
            fut.result()
    return len(ranges)


def _download_one_url(
    url: str,
    tmp_path: Path,
    *,
    max_bytes: int,
    timeout: float,
    threads: int,
    min_multithread_bytes: int,
    progress_cb=None,
    _allow_http: bool = False,
) -> tuple:
    """Download a single URL to tmp_path. Returns (total_bytes, threads_used)."""
    threads = max(1, min(MAX_DOWNLOAD_THREADS, int(threads or 1)))
    if threads <= 1:
        size = _download_single_stream(url, tmp_path, max_bytes=max_bytes, timeout=timeout, progress_cb=progress_cb)
        return size, 1

    probe_headers = {
        "User-Agent": f"GPUShareManager/{APP_VERSION}",
        "Accept-Encoding": "identity",
        "Range": "bytes=0-0",
    }
    probe_timeout = max(4.0, min(float(timeout), 12.0))
    req = urllib.request.Request(url, headers=probe_headers)
    try:
        with urllib.request.urlopen(req, timeout=probe_timeout) as resp:
            status = getattr(resp, "status", 200)
            if status == 200:
                size = _stream_response_to_file(resp, tmp_path, max_bytes=max_bytes, progress_cb=progress_cb)
                return size, 1
            if status == 206:
                cr = (resp.headers.get("Content-Range") or "").strip()
                m = CONTENT_RANGE_RE.match(cr)
                first_byte = resp.read(2)
                final_url = resp.geturl() or url
                if not _is_allowed_url(final_url, _allow_http=_allow_http):
                    final_url = url
                etag = (resp.headers.get("ETag") or "").strip()
                if m and int(m.group(1)) == 0 and int(m.group(2)) == 0:
                    total_size = int(m.group(3))
                    if total_size <= 0:
                        raise IOError("远端文件大小为 0。")
                    if total_size > max_bytes:
                        raise ValueError("安装包体积超出限制，已中止下载。")
                    if total_size == 1 and len(first_byte) == 1:
                        tmp_path.write_bytes(first_byte)
                        if progress_cb is not None:
                            progress_cb(1, 1)
                        return 1, 1
                    if total_size >= min_multithread_bytes:
                        min_part = max(1, min_multithread_bytes // 2)
                        effective_threads = max(2, min(threads, total_size // min_part))
                        try:
                            used = _download_ranged_multithread(
                                final_url,
                                tmp_path,
                                total_size,
                                threads=effective_threads,
                                timeout=timeout,
                                etag=etag,
                                progress_cb=progress_cb,
                            )
                            return total_size, used
                        except Exception:
                            tmp_path.unlink(missing_ok=True)
                    size = _download_single_stream(
                        final_url, tmp_path, max_bytes=max_bytes, timeout=timeout, progress_cb=progress_cb
                    )
                    return size, 1
    except ValueError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code not in (405, 416, 501):
            raise

    size = _download_single_stream(url, tmp_path, max_bytes=max_bytes, timeout=timeout, progress_cb=progress_cb)
    return size, 1


def download_verified_file(
    url: str,
    dest_path,
    expected_sha256: str = "",
    *,
    timeout: float = 60.0,
    max_bytes: int = MAX_INSTALLER_BYTES,
    threads: int = DEFAULT_DOWNLOAD_THREADS,
    mirror=None,
    fallback_mirrors=GITHUB_MIRROR_PREFIXES,
    min_multithread_bytes: int = MIN_MULTITHREAD_BYTES,
    progress_cb=None,
    _allow_http: bool = False,
) -> dict:
    """Download a file with optional multi-threaded Range acceleration and SHA256-guarded mirror fallback."""
    if not _is_allowed_url(url, _allow_http=_allow_http):
        raise ValueError("更新下载地址无效（必须为 HTTPS）。")
    expected = str(expected_sha256 or "").strip().lower()
    if expected and not SHA256_RE.fullmatch(expected):
        raise ValueError("预期 SHA256 格式无效。")

    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Never fall back to third-party mirrors unless strict SHA256 verification is enabled.
    candidates = build_candidate_urls(
        url,
        mirror=mirror,
        fallback_mirrors=fallback_mirrors,
        allow_mirrors=bool(expected),
        _allow_http=_allow_http,
    )

    last_err = None
    saw_sha_mismatch = False
    t0 = time.monotonic()

    for cand_url, mirror_tag in candidates:
        tmp = dest.parent / f"{dest.name}.{secrets.token_hex(4)}.part"
        # Public GitHub reverse proxies commonly throttle concurrent Range streams per IP,
        # so use multi-threaded Range acceleration on direct GitHub and a single clean stream on mirrors.
        cand_threads = 1 if mirror_tag else threads
        try:
            size, used_threads = _download_one_url(
                cand_url,
                tmp,
                max_bytes=max_bytes,
                timeout=timeout,
                threads=cand_threads,
                min_multithread_bytes=min_multithread_bytes,
                progress_cb=progress_cb,
                _allow_http=_allow_http,
            )
            actual = _sha256_file(tmp)
            if expected and actual != expected:
                saw_sha_mismatch = True
                raise _Sha256MismatchError("安装包 SHA256 校验未通过，已中止安装。")
            os.replace(tmp, dest)
            return {
                "path": str(dest),
                "sha256": actual,
                "size": size,
                "source_url": cand_url,
                "used_mirror": mirror_tag,
                "threads": used_threads,
                "elapsed": round(time.monotonic() - t0, 2),
            }
        except ValueError as exc:
            tmp.unlink(missing_ok=True)
            last_err = exc
            if isinstance(exc, _Sha256MismatchError):
                continue
            raise
        except BaseException as exc:
            tmp.unlink(missing_ok=True)
            if not isinstance(exc, Exception):
                raise
            last_err = exc
            continue

    if saw_sha_mismatch:
        raise ValueError("安装包 SHA256 校验未通过，已中止安装。")
    raise RuntimeError(f"下载失败（已尝试 {len(candidates)} 个下载源）：{last_err}")


def download_installer_detailed(
    url: str,
    filename: str,
    expected_sha256: str = "",
    timeout: float = 60.0,
    *,
    threads: int = DEFAULT_DOWNLOAD_THREADS,
    mirror=None,
    fallback_mirrors=GITHUB_MIRROR_PREFIXES,
    min_multithread_bytes: int = MIN_MULTITHREAD_BYTES,
    progress_cb=None,
    _allow_http: bool = False,
) -> dict:
    if not _is_allowed_url(url, _allow_http=_allow_http):
        raise ValueError("更新下载地址无效（必须为 HTTPS）。")
    if not str(expected_sha256 or "").strip():
        raise ValueError("更新清单缺少安装包 SHA256 校验值，已中止自动安装。")
    safe_name = Path(
        filename or ("GPUShareManager-Setup.exe" if platform_compat.IS_WINDOWS else "gpu-share-manager-linux.tar.gz")
    ).name
    if not (safe_name.lower().endswith(".exe") or safe_name.lower().endswith(".tar.gz")):
        raise ValueError("安装包文件名不合法。")
    upd_dir = hosts_store.data_dir() / "updates"
    upd_dir.mkdir(parents=True, exist_ok=True)
    target = upd_dir / safe_name
    return download_verified_file(
        url,
        target,
        expected_sha256=expected_sha256,
        timeout=timeout,
        max_bytes=MAX_INSTALLER_BYTES,
        threads=threads,
        mirror=mirror,
        fallback_mirrors=fallback_mirrors,
        min_multithread_bytes=min_multithread_bytes,
        progress_cb=progress_cb,
        _allow_http=_allow_http,
    )


def download_installer(
    url: str,
    filename: str,
    expected_sha256: str = "",
    timeout: float = 60.0,
    *,
    threads: int = DEFAULT_DOWNLOAD_THREADS,
    mirror=None,
) -> str:
    return download_installer_detailed(
        url,
        filename,
        expected_sha256=expected_sha256,
        timeout=timeout,
        threads=threads,
        mirror=mirror,
    )["path"]


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    root = dest_dir.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError(f"压缩包包含不受支持的特殊条目：{member.name}")
            name = member.name.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts:
                raise ValueError(f"压缩包路径校验失败：{member.name}")
            target = (root / name).resolve()
            if target != root and root not in target.parents:
                raise ValueError(f"压缩包路径越界：{member.name}")
        for member in members:
            if member.isdir():
                (root / member.name).mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                out_path = root / member.name
                out_path.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, out_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                mode = member.mode & 0o755
                if mode:
                    try:
                        os.chmod(out_path, mode)
                    except OSError:
                        pass


def _detect_linux_bin_dir(install_dir: Path) -> str:
    found = shutil.which("gpu-share")
    if not found:
        return ""
    try:
        link_path = Path(found)
        if link_path.resolve() == (install_dir / "bin" / "gpu-share").resolve():
            return str(link_path.parent)
    except OSError:
        pass
    return ""


def _linux_systemd_active() -> bool:
    if platform_compat.IS_WINDOWS or not shutil.which("systemctl"):
        return False
    try:
        r = sp.run(
            ["systemctl", "--user", "is-active", "gpu-share-manager.service"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return r.returncode == 0 and r.stdout.strip() == "active"
    except Exception:
        return False


def _linux_daemon_running() -> bool:
    info_path = hosts_store.data_dir() / "daemon.json"
    if not info_path.is_file():
        return False
    try:
        data = json.loads(info_path.read_text(encoding="utf-8-sig"))
        pid = int(data.get("pid") or 0)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _is_windows_app_running(install_dir: Path) -> bool:
    exe_path = install_dir / "GPU 共享管理器.exe"
    if not exe_path.is_file():
        return False
    try:
        with exe_path.open("r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def _apply_linux_tarball(archive_path: Path, install_dir: Path, *, force: bool = False) -> dict:
    if not shutil.which("bash"):
        raise RuntimeError("未检测到 bash，无法运行 Linux 更新脚本。")
    extract_dir = hosts_store.tmp_dir() / f"update-extract-{secrets.token_hex(4)}"
    extract_dir.mkdir(parents=True, exist_ok=True)
    was_non_systemd = _linux_daemon_running() and not _linux_systemd_active()
    try:
        _safe_extract_tar(archive_path, extract_dir)
        pkg_install = None
        for cand in sorted(extract_dir.glob("*/install.sh")) + [extract_dir / "install.sh"]:
            if cand.is_file():
                pkg_install = cand
                break
        if pkg_install is None:
            raise RuntimeError("Linux 更新包中缺少 install.sh。")

        cmd = ["bash", str(pkg_install), "--dir", str(install_dir), "--no-deps"]
        bin_dir = _detect_linux_bin_dir(install_dir)
        if bin_dir:
            cmd += ["--bin-dir", bin_dir]
        if (install_dir / "easytier" / "easytier-core").is_file() or (hosts_store.data_dir() / "easytier" / "easytier-core").is_file():
            cmd.append("--no-easytier")
        desktop_file = Path.home() / ".local" / "share" / "applications" / "gpu-share-manager.desktop"
        if not desktop_file.is_file() and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            cmd.append("--no-desktop")
        if force:
            cmd.append("--force")

        if force and (was_non_systemd or _linux_systemd_active()):
            try:
                import daemon as daemon_mod
                daemon_mod.daemon_request("POST", "/api/shutdown", {"reason": "upgrade"}, timeout=4.0)
            except Exception:
                pass
            try:
                hosts_store.write_upgrade_resume_marker()
            except Exception:
                pass

        res = sp.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            tail = "\n".join(detail.splitlines()[-8:]) if detail else f"exit code {res.returncode}"
            raise RuntimeError(f"执行 Linux 覆盖安装脚本失败：\n{tail}")

        restarted_daemon = False
        if was_non_systemd and not _linux_systemd_active():
            gpu_bin = install_dir / "bin" / "gpu-share"
            if gpu_bin.is_file():
                try:
                    sp.run(
                        [str(gpu_bin), "--data-dir", str(hosts_store.data_dir()), "daemon", "start"],
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    restarted_daemon = True
                except Exception:
                    pass
        return {
            "mode": "linux_in_place",
            "detached": False,
            "restarted_daemon": restarted_daemon,
        }
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)


def _apply_windows_setup(setup_exe: Path, install_dir: Path, *, force: bool = False, no_gui: bool = False) -> dict:
    if _is_windows_app_running(install_dir) and not force:
        raise RuntimeError(
            "检测到 GPU 共享管理器桌面端正在运行，请先从托盘彻底退出后再运行 gpu-share update --apply，"
            "或直接在桌面端「设置 → 版本更新」一键原地升级。"
        )
    cmd = [str(setup_exe), "--upgrade", str(install_dir)]
    if no_gui:
        cmd += ["--silent", "--no-shortcuts", "--no-path", "--no-reg"]
    creationflags = getattr(sp, "DETACHED_PROCESS", 0) | getattr(sp, "CREATE_NEW_PROCESS_GROUP", 0)
    sp.Popen(cmd, creationflags=creationflags, close_fds=True)
    return {
        "mode": "windows_detached_upgrade",
        "detached": True,
        "silent": bool(no_gui),
    }


def apply_update(
    *,
    current_version: str = APP_VERSION,
    install_dir=None,
    force: bool = False,
    mirror=None,
    threads: int = DEFAULT_DOWNLOAD_THREADS,
    no_gui: bool = False,
    active_leases_count: int = 0,
    progress_cb=None,
    urls=MANIFEST_URLS,
    fallback_mirrors=GITHUB_MIRROR_PREFIXES,
) -> dict:
    """Check, download (multi-threaded + SHA256-guarded mirror fallback), and apply in-place update."""
    target_dir = Path(install_dir).expanduser().resolve() if install_dir else hosts_store.APP_DIR.resolve()
    if install_dir is None and (target_dir / ".git").exists():
        raise RuntimeError(
            "当前正从 Git 源码仓库运行，已中止原地覆盖升级（请用 git pull 更新源码，或加 --dir 指定正式安装目录）。"
        )
    if not (target_dir / "app" / "cli.py").is_file():
        raise RuntimeError(f"目标目录 {target_dir} 不是有效的 GPU 共享管理器安装目录（缺少 app/cli.py）。")

    info = check_for_update(
        current_version=current_version,
        urls=urls,
        mirror=mirror,
        fallback_mirrors=fallback_mirrors,
    )
    if not info["has_update"] and not force:
        return {**info, "applied": False, "up_to_date": True, "install_dir": str(target_dir)}

    if active_leases_count > 0 and not force:
        raise RuntimeError(
            f"检测到当前有 {active_leases_count} 条生效中的 GPU 授权，已中止命令行自动升级以防意外打断。"
            "可直接加 --force 强制原地升级（重启后将自动按原连接码恢复未过期授权），或在桌面端直接点击更新。"
        )

    dl_url = info.get("installer_url") or ""
    dl_sha = info.get("installer_sha256") or ""
    dl_name = info.get("installer_name") or ""
    if not dl_url:
        raise RuntimeError("更新清单中缺少当前平台的安装包下载地址，请前往发布页手动更新。")
    if not dl_sha:
        raise RuntimeError("更新清单缺少安装包 SHA256 校验值，已中止自动安装。")

    dl_info = download_installer_detailed(
        dl_url,
        dl_name,
        expected_sha256=dl_sha,
        threads=threads,
        mirror=mirror,
        fallback_mirrors=fallback_mirrors,
        progress_cb=progress_cb,
    )
    pkg_path = Path(dl_info["path"])
    if platform_compat.IS_WINDOWS:
        apply_res = _apply_windows_setup(pkg_path, target_dir, force=force, no_gui=no_gui)
    else:
        apply_res = _apply_linux_tarball(pkg_path, target_dir, force=force)

    return {
        **info,
        "applied": True,
        "up_to_date": False,
        "install_dir": str(target_dir),
        "installer_path": str(pkg_path),
        "download": dl_info,
        **apply_res,
    }
