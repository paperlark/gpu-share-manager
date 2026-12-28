"""Run on the selected GPU host over the owner's existing SSH connection. No client-supplied paths."""
import os
import stat
import json
import hashlib
import tempfile
import subprocess as sp
import re
from pathlib import Path
from contextlib import ExitStack

FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def ensure(ok, message):
    if not ok:
        raise ValueError(message)


def mount(fd):
    with open('/proc/self/fdinfo/' + str(fd), encoding='ascii') as src:
        return next(s for s in src if s.startswith('mnt_id:')).strip()


def signature(st):
    return [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink]


def session_closed(unit):
    state = sp.run(['systemctl', '--user', 'is-active', unit + '.service'],
                   capture_output=True, text=True, timeout=8).stdout.strip()
    runtime_dir = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return state in ('inactive', 'failed') and not (Path(runtime_dir) / unit).exists()


def _find_mount_root(path_obj):
    p = path_obj
    while p != p.parent and not p.is_mount():
        p = p.parent
    return p


def _check_parent_mount(parent, require_mount, home_path):
    ensure(parent.is_dir() and parent.resolve(strict=True) == parent, f'父目录不可用或被重定向：{parent}')
    if require_mount:
        mp = _find_mount_root(parent)
        st_dev = parent.stat().st_dev
        ensure(mp != Path('/') and st_dev == mp.stat().st_dev and st_dev != home_path.stat().st_dev
               and st_dev != Path('/').stat().st_dev,
               f'独立挂载盘未挂载或异常：{parent}')


def _check_posix_abs(val):
    ensure(isinstance(val, str) and val.startswith('/') and val != '/'
           and not any(ch in val for ch in ('\x00', '\r', '\n', '\\'))
           and not any(seg in ('.', '..') for seg in val.split('/')),
           '目录路径不合法。')
    return val


def _build_disks(host_cfg, extra_dirs):
    home = Path(_check_posix_abs(host_cfg["home"]))
    workspace = Path(_check_posix_abs(host_cfg.get("workspace_root") or host_cfg["home"]))
    ensure(Path.home() == home and os.getuid() != 0, '当前连接不是指定机主。')
    disks = [{
        "id": "Home",
        "name": "主工作目录",
        "parent": workspace,
        "path": str(workspace),
        "require_mount": False,
    }]
    seen = {"Home"}
    for item in (extra_dirs or []):
        ensure(isinstance(item, dict), '附加目录参数无效。')
        did = str(item.get("id") or "").strip()
        ensure(bool(did) and did not in seen and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,23}', did),
               '附加目录标识不合法。')
        seen.add(did)
        p = Path(_check_posix_abs(str(item.get("path") or "").strip()))
        name = str(item.get("name") or did).strip()[:32] or did
        disks.append({
            "id": did,
            "name": name,
            "parent": p,
            "path": str(p),
            "require_mount": bool(item.get("require_mount", False)),
        })
    return home, workspace, disks


def _probe_presence(unit, disks, home):
    present = {}
    for d in disks:
        _check_parent_mount(d["parent"], d["require_mount"], home)
        pfd = os.open(d["parent"], FLAGS)
        try:
            try:
                os.stat(unit, dir_fd=pfd, follow_symlinks=False)
                present[d["id"]] = True
            except FileNotFoundError:
                present[d["id"]] = False
        finally:
            os.close(pfd)
    return present


def _update_receipt(index, proof, cutoff):
    if not proof["roots"]:
        index.unlink()
        return
    tmp = index.with_name(index.name + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_WRONLY | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            json.dump(proof, stream)
        os.utime(tmp, ns=(cutoff, cutoff))
        os.replace(tmp, index)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def run(unit, extra_dirs, expected, host_cfg, quiet=False, target_disk=None):
    ensure(re.fullmatch(r'gpu-lease-[a-f0-9]{16}', unit), '授权编号不合法。')
    home, workspace, disks = _build_disks(host_cfg, extra_dirs)
    disk_order = [d["id"] for d in disks]
    disk_map = {d["id"]: d for d in disks}
    if target_disk is not None:
        ensure(target_disk in disk_map, '指定的目录不存在于本次授权。')
    purge = expected is not None
    index = workspace / '.gpu-lease-ids' / unit
    closed = session_closed(unit)
    present = _probe_presence(unit, disks, home)

    if not purge and not index.exists() and not any(present.values()):
        msg = '该授权尚未被访问，组机未创建工作目录。' if not closed else '该授权未被访问或目录已全部清理，组机不存在对应目录。'
        empty = {
            d["id"]: dict(
                name=d["name"], path=d["path"], status="absent",
                entries=0, files=0, dirs=0, other=0, bytes=0,
                stamp="", reason=msg,
            )
            for d in disks
        }
        return dict(disks=empty, disk_order=disk_order, stamp='', reason=msg, cleaned=False)

    proof = None
    cutoff = 0
    if index.exists():
        ensure(index.resolve(strict=True) == index and index.is_file() and
               index.stat().st_uid == os.getuid() and not (index.stat().st_mode & 0o077),
               '目录凭据不可用，操作已停止。')
        proof = json.loads(index.read_text(encoding='ascii'))
        proof_roots = proof.get('roots') or {}
        ensure(set(proof_roots).issubset(set(disk_order)), '授权与目录凭据不一致。')
        for did in disk_order:
            if did not in proof_roots:
                ensure(not present[did], f'{disk_map[did]["name"]} 缺少有效目录凭据，已拒绝操作。')
        cutoff = index.stat().st_mtime_ns
    if purge:
        ensure(closed and proof and cutoff > proof["created"], '必须先结束授权并核对原始目录。')

    result = {}
    overall_digest = hashlib.sha256()
    disk_latest = {}
    disk_stamps = {}
    handles = {}
    changed = '文件或目录有变动，已停止。请重新检查文件清单。'

    with ExitStack() as stack:
        todo_files = {}

        def keep(fd):
            stack.callback(os.close, fd)
            return fd

        def inspect_entry(fd, prefix, volume, did, d_digest, todo_fp, depth=0):
            ensure(depth < 180, '子目录过深，已停止自动清理。')
            for name in sorted(os.listdir(fd), key=os.fsencode):
                path = prefix + name
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                ensure(st.st_dev == volume, '检测到跨磁盘路径，已停止。')
                disk_latest[did] = max(disk_latest[did], st.st_ctime_ns)
                kind = '目录' if stat.S_ISDIR(st.st_mode) else '文件' if stat.S_ISREG(st.st_mode) else '链接' if stat.S_ISLNK(st.st_mode) else '特殊'
                summary = result[did]
                summary['entries'] += 1
                if kind == '文件':
                    summary['files'] += 1
                    summary['bytes'] += st.st_size
                elif kind == '目录':
                    summary['dirs'] += 1
                else:
                    summary['other'] += 1
                if kind == '目录':
                    child = os.open(name, FLAGS, dir_fd=fd)
                    try:
                        ensure(os.path.samestat(st, os.fstat(child)) and mount(child) == handles[did][2],
                               '检测到挂载点或目录替换，已停止。')
                        inspect_entry(child, path + '/', volume, did, d_digest, todo_fp, depth + 1)
                    finally:
                        os.close(child)
                entry = [did, path, signature(st)]
                line = json.dumps(entry, ensure_ascii=True, separators=(',', ':')) + '\n'
                raw_line = line.encode('ascii')
                overall_digest.update(raw_line)
                d_digest.update(raw_line)
                if todo_fp is not None:
                    todo_fp.write(line)
                elif not purge and not quiet:
                    print(json.dumps([did, path, kind, st.st_size if kind == '文件' else 0, st.st_mtime_ns // 1000000000], ensure_ascii=True))

        active_disks = []
        for d in disks:
            did = d["id"]
            if proof is not None and did not in proof["roots"]:
                result[did] = dict(
                    name=d["name"], path=d["path"], status="cleaned",
                    entries=0, files=0, dirs=0, other=0, bytes=0,
                    stamp="", reason="该目录已清理。",
                )
                continue
            if not present[did]:
                if proof is None:
                    result[did] = dict(
                        name=d["name"], path=d["path"], status="absent",
                        entries=0, files=0, dirs=0, other=0, bytes=0,
                        stamp="", reason="该目录不存在。",
                    )
                    continue
                raise FileNotFoundError(d["name"])
            parent = d["parent"]
            _check_parent_mount(parent, d["require_mount"], home)
            parent_fd = keep(os.open(parent, FLAGS))
            folder = keep(os.open(unit, FLAGS, dir_fd=parent_fd))
            root = os.fstat(folder)
            ident = f"{root.st_dev}:{root.st_ino}"
            ensure(mount(folder) == mount(parent_fd), '授权目录不能是挂载点。')
            if proof:
                ensure(ident == proof["roots"][did], d["name"] + ' 目录身份已变化，已拒绝访问。')
            handles[did] = (parent_fd, folder, mount(folder), root)
            disk_latest[did] = root.st_ctime_ns
            d_digest = hashlib.sha256()
            hdr = json.dumps([did, signature(root)]).encode('ascii')
            overall_digest.update(hdr)
            d_digest.update(hdr)
            result[did] = dict(
                name=d["name"], path=d["path"], status="present",
                entries=0, files=0, dirs=0, other=0, bytes=0,
                stamp="", reason="",
            )
            todo_fp = None
            if purge and (target_disk is None or target_disk == did):
                todo_fp = stack.enter_context(tempfile.TemporaryFile(mode='w+t', encoding='ascii'))
                todo_files[did] = todo_fp
            inspect_entry(folder, '', root.st_dev, did, d_digest, todo_fp)
            d_stamp = d_digest.hexdigest()
            disk_stamps[did] = d_stamp
            result[did]["stamp"] = d_stamp
            if not closed:
                result[did]["reason"] = '授权仍在使用或尚未确认停止。请先在「授权详情」中撤销，随后重新统计。'
            elif not proof or cutoff <= proof['created']:
                result[did]["reason"] = '缺少开通时的目录凭据或服务结束标记，只能查看。'
            elif disk_latest[did] > cutoff:
                result[did]["reason"] = '结束后有新增或改动，已禁止自动清理。请机主检查。'
            active_disks.append(did)

        stamp = overall_digest.hexdigest()
        if not active_disks:
            overall_reason = '本次授权的目录已全部清理。'
        else:
            blocked = [did for did in active_disks if result[did]["reason"]]
            if not blocked:
                overall_reason = ''
            elif len(blocked) == len(active_disks):
                overall_reason = result[blocked[0]]["reason"]
            else:
                names = '、'.join(disk_map[b]["name"] for b in blocked)
                overall_reason = f'部分目录（{names}）暂不可自动清理，其余目录仍可单独清理。'

        if not purge:
            return dict(disks=result, disk_order=disk_order, stamp=stamp, reason=overall_reason, cleaned=False)

        targets = [target_disk] if target_disk is not None else list(active_disks)
        ensure(bool(targets), '没有可清理的目录。')
        if target_disk is not None:
            ensure(result[target_disk]["status"] == "present", '该目录已清理或不存在。')
            ensure(not result[target_disk]["reason"], result[target_disk]["reason"])
            ensure(disk_stamps[target_disk] == expected and session_closed(unit) and cutoff == index.stat().st_mtime_ns, changed)
        else:
            ensure(not overall_reason, overall_reason)
            ensure(stamp == expected and session_closed(unit) and cutoff == index.stat().st_mtime_ns, changed)

        # Work only from the exact metadata set that was confirmed. Do not dereference links.
        for did in targets:
            todo = todo_files[did]
            todo.seek(0)
            parent, root_fd, mid, initial = handles[did]
            for text in todo:
                _, path, before = json.loads(text)
                ensure(os.path.samestat(initial, os.stat(unit, dir_fd=parent, follow_symlinks=False)), changed)
                parts = path.split('/')
                ensure(all(part not in ('', '.', '..') for part in parts), changed)
                fd = os.dup(root_fd)
                try:
                    for part in parts[:-1]:
                        next_fd = os.open(part, FLAGS, dir_fd=fd)
                        os.close(fd)
                        fd = next_fd
                        ensure(mount(fd) == mid, changed)
                    name = parts[-1]
                    actual = signature(os.stat(name, dir_fd=fd, follow_symlinks=False))
                    if stat.S_ISDIR(before[2]):
                        ensure(actual[:3] == before[:3], changed)
                        os.rmdir(name, dir_fd=fd)
                    else:
                        ensure(actual == before or (before[6] > 1 and actual[:5] == before[:5] and actual[6] < before[6]), changed)
                        os.unlink(name, dir_fd=fd)
                finally:
                    os.close(fd)
        for did in targets:
            parent, folder, mid, initial = handles[did]
            ensure(not os.listdir(folder) and os.path.samestat(initial, os.stat(unit, dir_fd=parent, follow_symlinks=False)), changed)
        for did in targets:
            parent, folder, mid, initial = handles[did]
            ensure(os.stat(unit, dir_fd=parent, follow_symlinks=False).st_ino == initial.st_ino
                   and os.path.samestat(initial, os.stat(unit, dir_fd=parent, follow_symlinks=False)), changed)
            os.rmdir(unit, dir_fd=parent)
            proof["roots"].pop(did, None)
        _update_receipt(index, proof, cutoff)
        return dict(disks=result, cleaned=True, existed=True, target_disk=target_disk,
                    remaining=list(proof["roots"].keys()))


def auto_purge(unit, extra_dirs, host_cfg):
    """Safely delete all remaining remote directories when the owner deletes a record."""
    ensure(re.fullmatch(r'gpu-lease-[a-f0-9]{16}', unit), '授权编号不合法。')
    home, workspace, disks = _build_disks(host_cfg, extra_dirs)
    ensure(session_closed(unit), '组机服务尚未确认停止，已取消删除。')
    index = workspace / '.gpu-lease-ids' / unit
    present = _probe_presence(unit, disks, home)
    if not index.exists():
        if not any(present.values()):
            return dict(cleaned=True, existed=False)
        raise ValueError('缺少开通时的目录凭据，为防误删已停止自动删除。请机主先在组机核对并手工清理。')
    if not any(present.values()):
        ensure(index.resolve(strict=True) == index and index.is_file() and
               index.stat().st_uid == os.getuid() and not (index.stat().st_mode & 0o077),
               '目录凭据不可用，操作已停止。')
        index.unlink()
        return dict(cleaned=True, existed=False)
    scanned = run(unit, extra_dirs, None, host_cfg, quiet=True)
    ensure(not scanned['reason'], scanned['reason'])
    return run(unit, extra_dirs, scanned['stamp'], host_cfg, quiet=True)


def dispatch(unit, extra_dirs, expected, host_cfg, target_disk=None):
    try:
        value = run(unit, extra_dirs, expected, host_cfg, target_disk=target_disk)
    except (OSError, ValueError, RuntimeError, StopIteration, KeyError, sp.SubprocessError) as e:
        if isinstance(e, FileNotFoundError):
            value = dict(error='目录不存在或文件已变化。请刷新并核对原始目录。')
        elif isinstance(e, ValueError):
            value = dict(error=str(e)[:180])
        else:
            value = dict(error='无法安全读取或清理。请检查目录权限、链接及磁盘状态。')
    print(json.dumps(value, ensure_ascii=True))


def dispatch_auto_purge(unit, extra_dirs, host_cfg):
    try:
        value = auto_purge(unit, extra_dirs, host_cfg)
    except (OSError, ValueError, RuntimeError, StopIteration, KeyError, sp.SubprocessError) as e:
        if isinstance(e, FileNotFoundError):
            value = dict(error='目录状态已变化，请刷新后核对原始目录。')
        elif isinstance(e, ValueError):
            value = dict(error=str(e)[:180])
        else:
            value = dict(error='无法安全清理组机目录，记录已保留。请检查目录权限、链接及磁盘状态。')
    print(json.dumps(value, ensure_ascii=True))
