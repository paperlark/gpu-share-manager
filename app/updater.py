"""Background version check and SHA256-verified installer download driven by manifest.json."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request

import hosts_store
import platform_compat
from version import APP_VERSION, GITHUB_REPO, MANIFEST_URLS, RELEASE_PAGE_URL

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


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
        # Optional grace window after release before enforcement kicks in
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
    if installer_sha256 and not re.fullmatch(r"[0-9a-f]{64}", installer_sha256):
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


def fetch_manifest(urls=MANIFEST_URLS, timeout: float = 6.0) -> dict:
    last_err = None
    headers = {"User-Agent": f"GPUShareManager/{APP_VERSION}", "Accept": "application/json"}
    for url in urls:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(256 * 1024)
            data = json.loads(raw.decode("utf-8-sig"))
            if isinstance(data, dict):
                return data
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"无法获取更新清单（{last_err}）")


def check_for_update(current_version: str = APP_VERSION, urls=MANIFEST_URLS, timeout: float = 6.0) -> dict:
    manifest = fetch_manifest(urls=urls, timeout=timeout)
    return evaluate_manifest(manifest, current_version=current_version)


def download_installer(url: str, filename: str, expected_sha256: str = "", timeout: float = 60.0) -> str:
    if not url or not url.startswith("https://"):
        raise ValueError("更新下载地址无效（必须为 HTTPS）。")
    safe_name = Path(filename or ("GPUShareManager-Setup.exe" if platform_compat.IS_WINDOWS else "gpu-share-manager-linux.tar.gz")).name
    if not (safe_name.lower().endswith(".exe") or safe_name.lower().endswith(".tar.gz")):
        raise ValueError("安装包文件名不合法。")
    upd_dir = hosts_store.data_dir() / "updates"
    upd_dir.mkdir(parents=True, exist_ok=True)
    target = upd_dir / safe_name
    tmp = upd_dir / (safe_name + ".part")
    headers = {"User-Agent": f"GPUShareManager/{APP_VERSION}"}
    req = urllib.request.Request(url, headers=headers)
    h = hashlib.sha256()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > 100 * 1024 * 1024:
                    raise ValueError("安装包体积超出限制，已中止下载。")
                h.update(chunk)
                out.write(chunk)
        actual = h.hexdigest().lower()
        if expected_sha256 and actual != expected_sha256.lower():
            raise ValueError("安装包 SHA256 校验未通过，已中止安装。")
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return str(target)
