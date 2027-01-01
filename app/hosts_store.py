"""Portable host registry and local data directory paths (self-contained under <app_root>/data)."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re

APP_DIR = Path(__file__).resolve().parent.parent
_snapshot_dir = ContextVar("snapshot_dir", default=None)
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
EXTRA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,23}$")
SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,40}$")
TZ_RE = re.compile(r"^[A-Za-z0-9/_+-]{0,40}$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")

WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

FORBIDDEN_ENV_KEYS = {
    "HOME", "USER", "LOGNAME", "PATH", "SHELL",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "CUDA_DEVICE_ORDER", "GPU_HOME", "GPU_SHARE", "GPU_EXTRA_DIRS",
    "GPU_LEASE_DEVICES", "LEASE_RAM_GIB", "LEASE_CPU_CORES",
}

FORBIDDEN_RO_DSTS = {
    "/", "/bin", "/usr", "/usr/bin", "/lib", "/lib64",
    "/etc", "/dev", "/proc", "/sys", "/tmp", "/run",
}

SSH_OPTS = [
    "ssh", "-T", "-oBatchMode=yes", "-oForwardAgent=no",
    "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no",
    "-oConnectTimeout=6", "-oServerAliveInterval=10",
    "-oServerAliveCountMax=2",
]


def data_dir() -> Path:
    root = _snapshot_dir.get()
    if root is not None:
        return root
    override = os.environ.get("GPU_MANAGER_DATA_DIR", "").strip()
    return Path(override).resolve() if override else (APP_DIR / "data")


@contextmanager
def snapshot_directory():
    """Resolve the data root once per state response, without caching across requests."""
    token = _snapshot_dir.set(data_dir())
    try:
        yield
    finally:
        _snapshot_dir.reset(token)


def lock_file_nonblocking(fp) -> None:
    """Acquire an exclusive non-blocking lock on an open file object."""
    if os.name == "nt":
        import msvcrt
        fp.seek(0)
        msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def tmp_dir() -> Path:
    p = data_dir() / "tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def hosts_file() -> Path:
    return data_dir() / "hosts.json"


DEFAULT_SETTINGS = {
    "auto_resume": True,
}


def settings_file() -> Path:
    return data_dir() / "settings.json"


def upgrade_resume_file() -> Path:
    return data_dir() / ".upgrade_resume"


def write_upgrade_resume_marker() -> Path:
    import secrets
    import time
    import platform_compat

    path = upgrade_resume_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".upgrade_resume.{secrets.token_hex(4)}.tmp")
    payload = {"ts": int(time.time()), "from_upgrade": True}
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        platform_compat.replace_file(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def has_recent_upgrade_resume_marker(max_age_sec: float = 600.0) -> bool:
    import time

    path = upgrade_resume_file()
    if not path.is_file():
        return False
    now = time.time()
    ts = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and raw.get("ts") is not None:
            ts = float(raw["ts"])
    except Exception:
        ts = None
    if ts is None:
        try:
            ts = float(path.stat().st_mtime)
        except OSError:
            return False
    age = now - ts
    if -60.0 <= age <= max_age_sec:
        return True
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return False


def clear_upgrade_resume_marker() -> None:
    try:
        upgrade_resume_file().unlink(missing_ok=True)
    except OSError:
        pass


def load_settings() -> dict:
    path = settings_file()
    out = dict(DEFAULT_SETTINGS)
    if not path.is_file():
        return out
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        # A damaged settings file is not consent to resume access.
        return dict(out, auto_resume=False)
    if not isinstance(raw, dict):
        return dict(out, auto_resume=False)
    if "auto_resume" in raw:
        out["auto_resume"] = raw["auto_resume"] is True
    return out


def save_settings(patch: dict) -> dict:
    import secrets
    import platform_compat

    cur = load_settings()
    if isinstance(patch, dict):
        if "auto_resume" in patch and patch["auto_resume"] is not None:
            cur["auto_resume"] = bool(patch["auto_resume"])
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"settings.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platform_compat.replace_file(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return cur


def portable_ssh_config() -> Path:
    return data_dir() / "ssh_config"


def host_data_dir(host_id: str) -> Path:
    validate_host_id(host_id)
    return data_dir() / "hosts" / host_id


def resolve_ssh_config_path(cfg_path: str) -> str:
    raw = (cfg_path or "").strip()
    if not raw:
        return ""
    if raw == "@data/ssh_config":
        return str(portable_ssh_config())
    p = Path(raw)
    if not p.is_absolute():
        cand = (data_dir() / p).resolve()
        if cand.exists():
            return str(cand)
        return str((APP_DIR / p).resolve())
    return str(p)


def store_ssh_config_path(cfg_path: str) -> str:
    raw = (cfg_path or "").strip()
    if not raw:
        return ""
    if raw == "@data/ssh_config":
        return raw
    try:
        resolved = Path(raw).resolve()
        if resolved == portable_ssh_config().resolve():
            return "@data/ssh_config"
        d = data_dir().resolve()
        try:
            rel = resolved.relative_to(d)
            return str(rel).replace("\\", "/")
        except ValueError:
            pass
    except OSError:
        pass
    return raw


def validate_host_id(host_id: str) -> str:
    if not isinstance(host_id, str) or not HOST_ID_RE.fullmatch(host_id):
        raise ValueError("主机标识只能包含字母、数字、点、下划线和连字符（1-32 位）。")
    if host_id.split(".")[0].upper() in WINDOWS_RESERVED:
        raise ValueError(f"主机标识不能使用 Windows 保留名：{host_id}")
    return host_id


def normalize_posix(path_str: str, label: str, *, allow_empty: bool = False) -> str:
    val = (path_str or "").strip() if isinstance(path_str, str) else ""
    if not val:
        if allow_empty:
            return ""
        raise ValueError(f"{label}不能为空。")
    if any(ch in val for ch in ("\x00", "\r", "\n", "'", '"', "\\")):
        raise ValueError(f"{label}包含非法字符。")
    if not val.startswith("/"):
        raise ValueError(f"{label}必须是绝对路径（以 / 开头）。")
    parts = [seg for seg in val.split("/") if seg]
    if not parts or any(seg in (".", "..") for seg in parts):
        raise ValueError(f"{label}不能为根目录或包含 . / ..。")
    return "/" + "/".join(parts)


def sanitize_alias(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (text or "").strip()).strip(".-_")
    if not cleaned:
        cleaned = "host"
    if not cleaned[0].isalnum():
        cleaned = "h-" + cleaned
    return ("gpu-" + cleaned)[:32]


def normalize_gpu_inventory(raw_inv, gpu_count: int) -> list:
    inv = []
    seen = set()
    if isinstance(raw_inv, list):
        for item in raw_inv:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            if idx < 0 or idx in seen or (len(raw_inv) != gpu_count and idx >= gpu_count):
                continue
            seen.add(idx)
            name = str(item.get("name") or "").strip()[:80]
            try:
                mem_mib = max(0, int(round(float(item.get("mem_mib") or 0))))
            except (TypeError, ValueError):
                mem_mib = 0
            inv.append({"index": idx, "name": name, "mem_mib": mem_mib})
    inv.sort(key=lambda x: x["index"])
    return inv


def gpu_indices(gpu_count, inventory):
    # 完整探测结果使用设备次编号；手工配置和不完整的旧清单沿用连续编号。
    if inventory and len(inventory) == gpu_count:
        return sorted(int(g["index"]) for g in inventory)
    return list(range(gpu_count))


def refreshed_gpu_pool(previous, gpu_count, inventory):
    if not gpu_count:
        raise ValueError("未探测到显卡，请检查 nvidia-smi 和驱动。")
    ids = gpu_indices(gpu_count, inventory)
    if (not 1 <= gpu_count <= 16 or len(inventory) != gpu_count or
            len(set(ids)) != gpu_count or min(ids) < 0):
        raise ValueError("显卡清单无效，请核实显卡编号及数量（1-16 张）。")
    if not previous:
        return ids
    old = gpu_indices(previous["gpu_count"], previous.get("gpu_inventory"))
    enabled = previous["enabled_gpus"]
    if enabled == old:
        return ids
    # 机主设置了专用卡池时，只保留仍然存在的已开放设备。
    kept = [i for i in enabled if i in ids]
    if not kept:
        raise ValueError("原共享卡池中的显卡均未探测到，已保留原配置。请在主机管理中重新选择卡池。")
    return kept


def normalize_enabled_gpus(raw_enabled, gpu_count: int, inventory=None) -> list:
    available = gpu_indices(gpu_count, inventory)
    if raw_enabled is None or raw_enabled == "":
        return available
    if isinstance(raw_enabled, str):
        parts = [p.strip() for p in raw_enabled.split(",") if p.strip()]
    elif isinstance(raw_enabled, (list, tuple)):
        parts = list(raw_enabled)
    else:
        raise ValueError("可共享卡池格式无效。")
    out = []
    for p in parts:
        try:
            idx = int(p)
        except (TypeError, ValueError) as exc:
            raise ValueError("可共享卡池必须为显卡数字索引。") from exc
        if idx not in available:
            raise ValueError(f"显卡编号 {idx} 不在该主机的显卡清单中（{available}）。")
        out.append(idx)
    out = sorted(set(out))
    if not out:
        raise ValueError("每台主机至少保留一张可共享显卡。")
    return out


def _is_same_or_child(child: str, parent: str) -> bool:
    c = child.rstrip("/")
    p = parent.rstrip("/")
    return c == p or c.startswith(p + "/")


def _make_extra_id(raw_id: str, name: str, path: str, used_ids: set) -> str:
    cand = str(raw_id or "").strip()
    if cand and EXTRA_ID_RE.fullmatch(cand) and cand.lower() != "home" and cand.lower() not in used_ids:
        return cand
    seed_src = cand or str(name or "").strip() or (path.rstrip("/").rsplit("/", 1)[-1] if path else "extra")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", seed_src).strip(".-_")[:20]
    if not slug or not slug[0].isalnum() or slug.lower() == "home":
        slug = "extra"
    base = slug
    n = 1
    while base.lower() in used_ids or base.lower() == "home" or not EXTRA_ID_RE.fullmatch(base):
        n += 1
        suffix = f"-{n}"
        base = slug[: max(1, 24 - len(suffix))] + suffix
    return base


def extra_dir_sandbox_mount(extra_dir: dict, home: str, ro_binds=None) -> str:
    """Compute a collision-free mount destination inside the bubblewrap sandbox."""
    p = str(extra_dir["path"])
    eid = str(extra_dir["id"])
    # If the host directory lives inside $HOME, overlaps system dirs, or collides with ro_binds,
    # mount it under /extra/<id> so bubblewrap never creates stub folders inside the guest's $HOME.
    ro_dsts = [str(b.get("dst") or "") for b in (ro_binds or []) if isinstance(b, dict)]
    if _is_same_or_child(p, home) or _is_same_or_child(home, p):
        return f"/extra/{eid}"
    for sys_dir in FORBIDDEN_RO_DSTS:
        if sys_dir != "/" and _is_same_or_child(p, sys_dir):
            return f"/extra/{eid}"
    for rd in ro_dsts:
        if rd and (_is_same_or_child(p, rd) or _is_same_or_child(rd, p)):
            return f"/extra/{eid}"
    return p


def normalize_extra_dirs(raw_extra, home: str, workspace_root: str,
                         legacy_share_path: str = "", legacy_share_require_mount: bool = False) -> list:
    items = []
    if isinstance(raw_extra, list):
        items = list(raw_extra)
    elif legacy_share_path:
        items = [{
            "id": "Share",
            "name": "Share",
            "path": legacy_share_path,
            "require_mount": bool(legacy_share_require_mount),
        }]
    if len(items) > 8:
        raise ValueError("每台主机最多配置 8 个附加目录。")
    out = []
    used_ids = set()
    used_paths = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError("附加目录配置格式无效。")
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            continue
        norm_path = normalize_posix(raw_path, f"附加目录 #{idx + 1} 路径")
        segs = [s for s in norm_path.split("/") if s]
        if any(s == ".gpu-lease-ids" or s.startswith("gpu-lease-") for s in segs):
            raise ValueError(f"附加目录路径不能包含系统保留子目录名：{norm_path}")
        if norm_path in FORBIDDEN_RO_DSTS:
            raise ValueError(f"附加目录不能指向系统目录：{norm_path}")
        if norm_path in (home, workspace_root) or _is_same_or_child(home, norm_path) or _is_same_or_child(workspace_root, norm_path):
            raise ValueError(f"附加目录不能与主目录或主工作根目录相同，也不能是其上级目录：{norm_path}")
        for prev in used_paths:
            if _is_same_or_child(norm_path, prev) or _is_same_or_child(prev, norm_path):
                raise ValueError(f"附加目录之间不能重复或互相包含：{norm_path} 与 {prev}")
        name = str(item.get("name") or "").strip()[:32]
        if any(ch in name for ch in ("\x00", "\r", "\n", "\t")):
            raise ValueError("附加目录名称包含非法字符。")
        if not name:
            name = segs[-1][:32] if segs else f"附加目录{len(out) + 1}"
        eid = _make_extra_id(item.get("id", ""), name, norm_path, used_ids)
        used_ids.add(eid.lower())
        used_paths.append(norm_path)
        out.append({
            "id": eid,
            "name": name,
            "path": norm_path,
            "require_mount": bool(item.get("require_mount", False)),
        })
    return out


def resolve_row_extra_dirs(row: dict, host_cfg: dict) -> list:
    """Resolve the exact list of extra directories attached to a history row (with legacy share compatibility)."""
    if not isinstance(row, dict):
        return []
    raw = row.get("extra_dirs")
    if not raw and (isinstance(raw, list) or not row.get("share")):
        return []
    host_extras = list(host_cfg.get("extra_dirs") or []) if isinstance(host_cfg, dict) else []
    by_id = {str(e["id"]): dict(e) for e in host_extras if isinstance(e, dict) and e.get("id")}
    if isinstance(raw, list):
        resolved = []
        seen = set()
        for item in raw:
            if isinstance(item, str):
                if item in by_id and item not in seen:
                    seen.add(item)
                    resolved.append(dict(by_id[item]))
            elif isinstance(item, dict):
                eid = str(item.get("id") or "").strip()
                path = str(item.get("path") or "").strip()
                if not path and eid in by_id:
                    path = by_id[eid]["path"]
                if not eid or not path or eid in seen:
                    continue
                seen.add(eid)
                name = str(item.get("name") or (by_id[eid]["name"] if eid in by_id else eid)).strip() or eid
                req_m = bool(item.get("require_mount", by_id[eid]["require_mount"] if eid in by_id else False))
                resolved.append({"id": eid, "name": name, "path": path, "require_mount": req_m})
        return resolved
    # Legacy history record compatibility: {"share": true}
    if row.get("share"):
        if "Share" in by_id:
            return [dict(by_id["Share"])]
        if host_extras:
            return [dict(host_extras[0])]
        legacy_p = str(row.get("share_path") or "").strip()
        if legacy_p:
            return [{"id": "Share", "name": "Share", "path": legacy_p, "require_mount": False}]
    return []


def workspace_extra_dirs(row, cfg):
    """Include detached volumes when inspecting/deleting a saved workspace."""
    if "storage_dirs" in row:
        return row["storage_dirs"]
    return resolve_row_extra_dirs(row, cfg)


def is_local_host(host_cfg: dict) -> bool:
    return isinstance(host_cfg, dict) and str(host_cfg.get("transport") or "ssh").strip().lower() == "local"


def workspace_origin(cfg: dict) -> dict:
    """记录授权创建时的主机与目录，保留相对 SSH 配置路径，支持便携迁移。"""
    return {k: cfg[k] for k in ("transport", "ssh_host", "ssh_config", "user", "home", "workspace_root")}


def workspace_config(cfg: dict, origin: dict) -> dict:
    if not origin:
        return cfg
    # 同一主机上可以更换新授权的工作根目录，旧授权仍按原路径核对。
    original = dict(cfg, workspace_root=origin["workspace_root"])
    if workspace_origin(original) != origin:
        raise ValueError("当前连接配置与授权原主机不符，请恢复原主机配置后再操作。")
    return original


def normalize_host(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("主机配置格式无效。")
    transport = str(raw.get("transport") or "ssh").strip().lower()
    if transport not in ("ssh", "local"):
        raise ValueError("主机连接模式无效（仅支持 ssh 或 local）。")
    if transport == "local":
        ssh_host = str(raw.get("ssh_host") or "local").strip() or "local"
        if not SSH_HOST_RE.fullmatch(ssh_host):
            ssh_host = "local"
        host_id = validate_host_id(str(raw.get("id") or "local-gpu").strip())
        ssh_config = ""
    else:
        ssh_host = str(raw.get("ssh_host") or raw.get("id") or "").strip()
        if not SSH_HOST_RE.fullmatch(ssh_host):
            raise ValueError("SSH 别名只能包含字母、数字、点、下划线和连字符，且不能以连字符开头。")
        host_id = validate_host_id(str(raw.get("id") or ssh_host).strip())
        ssh_config = store_ssh_config_path(str(raw.get("ssh_config") or "").strip())
        if ssh_config:
            if ssh_config.startswith("-") or any(ch in ssh_config for ch in ("\x00", "\r", "\n")):
                raise ValueError("自定义 SSH 配置文件路径无效。")

    user = str(raw.get("user") or "").strip()
    if not USER_RE.fullmatch(user) or user == "root":
        raise ValueError("远端用户名格式无效（不能使用 root）。")

    home = normalize_posix(raw.get("home", ""), "远端主目录 ($HOME)")
    ws_raw = str(raw.get("workspace_root") or "").strip()
    workspace_root = normalize_posix(ws_raw, "授权工作根目录") if ws_raw else home

    try:
        port = int(raw.get("port", 24090))
    except (TypeError, ValueError) as exc:
        raise ValueError("监听端口必须是 1024-65535 之间的整数。") from exc
    if not 1024 <= port <= 65535:
        raise ValueError("监听端口必须是 1024-65535 之间的整数。")

    try:
        gpu_count = int(raw.get("gpu_count", 1))
    except (TypeError, ValueError) as exc:
        raise ValueError("显卡数量必须是 1-16 之间的整数。") from exc
    if not 1 <= gpu_count <= 16:
        raise ValueError("显卡数量必须是 1-16 之间的整数。")

    gpu_model = str(raw.get("gpu_model") or "").strip()[:64]
    if any(ch in gpu_model for ch in ("\x00", "\r", "\n")):
        raise ValueError("显卡型号包含非法字符。")

    gpu_inventory = normalize_gpu_inventory(raw.get("gpu_inventory"), gpu_count)
    enabled_gpus = normalize_enabled_gpus(raw.get("enabled_gpus"), gpu_count, gpu_inventory)

    label = str(raw.get("label") or "").strip()[:64]
    if not label:
        label = f"{gpu_model} · {host_id}" if gpu_model else host_id

    legacy_share_path = normalize_posix(raw.get("share_path", ""), "附加目录", allow_empty=True)
    legacy_share_mount = bool(raw.get("share_require_mount", False)) if legacy_share_path else False
    extra_dirs = normalize_extra_dirs(
        raw.get("extra_dirs"), home, workspace_root,
        legacy_share_path=legacy_share_path,
        legacy_share_require_mount=legacy_share_mount,
    )

    monitor_dir = normalize_posix(raw.get("monitor_dir", ""), "显卡监控目录", allow_empty=True)
    monitor_tz = str(raw.get("monitor_tz") or "").strip()
    if monitor_tz and not TZ_RE.fullmatch(monitor_tz):
        raise ValueError("监控时区格式无效（例如 Asia/Shanghai）。")

    extra_paths = {e["path"] for e in extra_dirs}
    readonly_binds = []
    seen_dst = set()
    for item in raw.get("readonly_binds") or []:
        if not isinstance(item, dict):
            raise ValueError("只读挂载格式错误。")
        src = normalize_posix(item.get("src", ""), "只读挂载源路径")
        dst = normalize_posix(item.get("dst", ""), "只读挂载目标路径")
        if dst in FORBIDDEN_RO_DSTS or dst == home or dst in extra_paths:
            raise ValueError(f"只读挂载目标路径不允许覆盖系统或工作目录：{dst}")
        if dst in seen_dst:
            raise ValueError(f"只读挂载目标路径重复：{dst}")
        seen_dst.add(dst)
        readonly_binds.append({"src": src, "dst": dst})

    extra_env = {}
    for k, v in (raw.get("extra_env") or {}).items():
        ks, vs = str(k).strip(), str(v).strip()
        if not ENV_KEY_RE.fullmatch(ks) or ks in FORBIDDEN_ENV_KEYS or ks.startswith("GPU_DIR_"):
            raise ValueError(f"环境变量名不允许：{ks}")
        if any(ch in vs for ch in ("\x00", "\r", "\n")):
            raise ValueError(f"环境变量值包含非法字符：{ks}")
        extra_env[ks] = vs

    extra_path_items = []
    raw_ep = str(raw.get("extra_path") or "").strip()
    if raw_ep:
        for seg in raw_ep.split(":"):
            seg = seg.strip()
            if seg:
                extra_path_items.append(normalize_posix(seg, "附加 PATH"))
    extra_path = ":".join(extra_path_items)

    def_alias = str(raw.get("default_ssh_alias") or "").strip() or sanitize_alias(host_id)
    if not ALIAS_RE.fullmatch(def_alias):
        raise ValueError("客户端默认 SSH 别名只能包含字母、数字、点、下划线和连字符（1-32 位）。")

    return {
        "id": host_id,
        "transport": transport,
        "ssh_host": ssh_host,
        "ssh_config": ssh_config,
        "label": label,
        "user": user,
        "home": home,
        "workspace_root": workspace_root,
        "port": port,
        "gpu_count": gpu_count,
        "gpu_model": gpu_model,
        "gpu_inventory": gpu_inventory,
        "enabled_gpus": enabled_gpus,
        "extra_dirs": extra_dirs,
        "monitor_dir": monitor_dir,
        "monitor_tz": monitor_tz,
        "readonly_binds": readonly_binds,
        "extra_env": extra_env,
        "extra_path": extra_path,
        "default_ssh_alias": def_alias,
    }


def load_hosts() -> dict:
    path = hosts_file()
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    items = raw.get("hosts", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    result = {}
    ports = {}
    for entry in items:
        cfg = normalize_host(entry)
        hid = cfg["id"]
        if hid in result:
            raise ValueError(f"主机标识重复：{hid}")
        if cfg["port"] in ports:
            raise ValueError(f"监听端口 {cfg['port']} 在 {ports[cfg['port']]} 与 {hid} 之间冲突。")
        ports[cfg["port"]] = hid
        result[hid] = cfg
    return result


def save_hosts(hosts_map: dict) -> dict:
    import secrets
    import platform_compat

    normalized = {}
    ports = {}
    for entry in hosts_map.values():
        cfg = normalize_host(entry)
        hid = cfg["id"]
        if hid in normalized:
            raise ValueError(f"主机标识重复：{hid}")
        if cfg["port"] in ports:
            raise ValueError(f"监听端口 {cfg['port']} 已被主机 {ports[cfg['port']]} 占用。")
        ports[cfg["port"]] = hid
        normalized[hid] = cfg
    path = hosts_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    payload = {"version": 1, "hosts": list(normalized.values())}
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platform_compat.replace_file(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return normalized


def upsert_host(raw: dict) -> dict:
    cfg = normalize_host(raw)
    current = load_hosts()
    current[cfg["id"]] = cfg
    save_hosts(current)
    return cfg


def remove_host(host_id: str) -> None:
    validate_host_id(host_id)
    current = load_hosts()
    if host_id in current:
        del current[host_id]
        save_hosts(current)


def get_host(host_id: str) -> dict:
    hosts = load_hosts()
    if host_id not in hosts:
        raise ValueError(f"找不到主机配置 {host_id}，请先在「主机管理」添加。")
    return hosts[host_id]


def next_free_port(hosts_map: dict = None, start: int = 24090) -> int:
    used = {int(h["port"]) for h in (hosts_map or {}).values()}
    port = start
    while port in used and port < 65535:
        port += 1
    return port


def upsert_portable_ssh_entry(alias: str, hostname: str, port: int = 22, user: str = "", identity_file: str = "") -> str:
    """Write or update a Host block in <app>/data/ssh_config so imported non-OpenSSH entries stay portable."""
    import secrets
    import platform_compat

    if not SSH_HOST_RE.fullmatch(alias):
        raise ValueError("SSH 别名只能包含字母、数字、点、下划线和连字符。")
    hostname = (hostname or "").strip()
    if not hostname or any(ch in hostname for ch in ("\r", "\n", " ", "\t", "\x00")):
        raise ValueError("主机地址 (HostName) 无效。")
    port = int(port or 22)
    if not 1 <= port <= 65535:
        raise ValueError("SSH 端口必须在 1-65535 之间。")
    user = (user or "").strip()
    if user and (not USER_RE.fullmatch(user) or user == "root"):
        raise ValueError("SSH 用户名格式无效（不能使用 root）。")
    identity_file = (identity_file or "").strip()
    if any(ch in identity_file for ch in ("\r", "\n", "\x00")):
        raise ValueError("私钥路径包含非法字符。")

    cfg = portable_ssh_config()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    start_mark = f"# >>> GPU-HOST {alias} >>>"
    end_mark = f"# <<< GPU-HOST {alias} <<<"
    lines = [start_mark, f"Host {alias}", f"    HostName {hostname}", f"    Port {port}"]
    if user:
        lines.append(f"    User {user}")
    if identity_file:
        norm_id = identity_file.replace("\\", "/")
        lines.append(f'    IdentityFile "{norm_id}"')
        lines.append("    IdentitiesOnly yes")
    lines.append(end_mark)
    block = "\n".join(lines)

    cur = cfg.read_text(encoding="utf-8-sig") if cfg.exists() else ""
    pat = re.compile(r"(?ms)^" + re.escape(start_mark) + r".*?^" + re.escape(end_mark) + r"\r?\n?")
    cleaned = pat.sub("", cur).strip()
    nxt = (cleaned + "\n\n" + block + "\n") if cleaned else (block + "\n")
    tmp = cfg.with_name(cfg.name + f".{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(nxt, encoding="utf-8")
        platform_compat.replace_file(tmp, cfg)
    finally:
        tmp.unlink(missing_ok=True)
    return "@data/ssh_config"


def ssh_base_args(host_cfg: dict) -> list:
    import platform_compat

    args = [platform_compat.find_exe("ssh", "ssh")] + list(SSH_OPTS[1:])
    cfg_path = resolve_ssh_config_path(host_cfg.get("ssh_config") or "")
    if cfg_path:
        if not Path(cfg_path).is_file():
            raise ValueError(f"找不到自定义 SSH 配置文件：{cfg_path}")
        args.extend(["-F", cfg_path])
    return args


def ssh_owner_args(host_cfg: dict) -> list:
    return ssh_base_args(host_cfg) + ["-oClearAllForwardings=yes", host_cfg["ssh_host"]]
