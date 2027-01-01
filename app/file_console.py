"""Read-only access to the running manager's history. No key material is read."""
import json
import re
import secrets
import subprocess as sp
import sys
import time
from pathlib import Path

import hosts_store
from lease_state import CLOSED, validate_unit, data_root

PAGE = 100
REMOTE = Path(__file__).with_name('file_probe.py')


def emit(kind, **kw):
    print(json.dumps(dict(kind=kind, **kw), ensure_ascii=True, separators=(",", ":")), flush=True)


@hosts_store.snapshot_directory()
def history():
    rows = {}
    hosts = hosts_store.load_hosts()
    for target, cfg in hosts.items():
        file = data_root(target) / "history.json"
        if not file.exists():
            continue
        origin = hosts_store.workspace_origin(cfg)
        for unit, row in json.loads(file.read_text(encoding="utf-8")).items():
            validate_unit(unit)
            row_target = row.get("target") or target
            if unit in rows or row_target != target:
                raise ValueError("授权目标不一致，请重新核对记录。")
            extra_dirs = hosts_store.resolve_row_extra_dirs(row, cfg)
            rows[unit] = dict(
                unit=unit, target=target, who=row["who"], purpose=row["purpose"],
                state=row["state"], start=row["created"], extra_dirs=extra_dirs,
                workspace_origin=row.get("workspace_origin") or origin.copy(),
            )
    return rows


def safe_text(s):
    return ''.join(ch if ch.isprintable() else '\\u%04x' % ord(ch) for ch in s)


class Inventory:
    def __init__(self, on_emit=None):
        self._on_emit = on_emit
        self.reset()

    def _emit(self, kind, **kw):
        if self._on_emit is not None:
            self._on_emit(dict(kind=kind, **kw))
        else:
            emit(kind, **kw)

    def reset(self):
        if getattr(self, 'data', None) is not None:
            self.data.close()
        self.data = None
        self.token = ''
        self.disk_tokens = {}
        self.disk_stamps = {}
        self.disk_names = {'Home': '主工作目录'}
        self.unit = ''
        self.offsets = []
        self.total = 0
        self.disk_counts = {}

    def query(self, row, stamp=None, target_disk=None):
        import tempfile
        from leases import gateway
        import platform_compat

        unit = validate_unit(row['unit'])
        if stamp is not None and not re.fullmatch('[0-9a-f]{64}', stamp):
            raise ValueError('请重新统计文件。')
        cfg = hosts_store.workspace_config(hosts_store.get_host(row['target']), row.get("workspace_origin"))
        extra_dirs = row['extra_dirs']
        payload = (
            REMOTE.read_bytes()
            + f"\ndispatch({unit!r},{extra_dirs!r},{stamp!r},{cfg!r},{target_disk!r})\n".encode('utf-8')
        )
        stream = tempfile.TemporaryFile(mode='w+b', dir=hosts_store.tmp_dir())
        try:
            cmd, env = gateway.owner_python_cmd(row["target"], host_cfg=cfg)
            result = sp.run(cmd, input=payload, env=env,
                            stdout=stream, stderr=sp.DEVNULL, timeout=900,
                            **platform_compat.sp_kwargs())
            if result.returncode:
                raise ValueError('无法通过所选主机核对目录。请检查中转网络与服务器状态。')
            stream.seek(0)
            info = None
            n = 0
            offsets = []
            disk_counts = {}
            while True:
                pos = stream.tell()
                line = stream.readline()
                if not line:
                    break
                if line.startswith(b'{'):
                    info = json.loads(line)
                    break
                if line.startswith(b'['):
                    if n % PAGE == 0:
                        offsets.append(pos)
                    try:
                        did = json.loads(line)[0]
                        disk_counts[did] = disk_counts.get(did, 0) + 1
                    except Exception:
                        pass
                    n += 1
            if not info or 'error' in info:
                raise ValueError((info or {}).get('error', '无法获取完整结果，请重新统计。'))
            if stamp is None:
                if n != sum(r['entries'] for r in info['disks'].values()):
                    raise ValueError('清单不完整，请重新统计。')
                self.data = stream
                self.total = n
                self.offsets = offsets
                self.disk_counts = disk_counts
                stream = None
            return info
        finally:
            if stream is not None:
                stream.close()

    def scan(self, unit):
        self.reset()
        row = history()[unit]
        info = self.query(row)
        self.unit = unit
        self.stamp = info['stamp']
        self.row = row
        self.at = time.monotonic()
        closed_local = row['state'] in CLOSED
        reason = info['reason']
        if not closed_local:
            reason = '请在「授权详情」中结束授权，再重新统计。使用期间只能查看。'

        disks_out = {}
        self.disk_tokens = {}
        self.disk_stamps = {}
        self.disk_names = {}
        for did in info.get('disk_order') or list(info['disks']):
            dinfo = dict(info['disks'][did])
            self.disk_names[did] = dinfo.get('name') or ('主工作目录' if did == 'Home' else did)
            if not closed_local and dinfo.get('status') == 'present':
                dinfo['reason'] = '请在「授权详情」中结束授权，再重新统计。使用期间只能查看。'
            if closed_local and dinfo.get('status') == 'present' and not dinfo.get('reason') and dinfo.get('stamp'):
                dtok = secrets.token_hex(20)
                self.disk_tokens[did] = dtok
                self.disk_stamps[did] = dinfo['stamp']
                dinfo['token'] = dtok
            else:
                dinfo['token'] = ''
            dinfo.pop('stamp', None)
            disks_out[did] = dinfo

        has_present = any(d.get('status') == 'present' for d in disks_out.values())
        self.token = secrets.token_hex(20) if (closed_local and has_present and not reason) else ''
        self._emit(
            'summary',
            unit=unit,
            disks=disks_out,
            disk_order=info.get('disk_order') or list(disks_out),
            reason=reason,
            token=self.token,
            total=self.total,
        )
        self.page(0, '')

    def entries(self, start=0, limit=None, disk_filter=''):
        if self.data is None:
            raise ValueError('请先查看文件。')
        if not disk_filter:
            self.data.seek(self.offsets[start] if self.offsets else 0)
            remaining = self.total - start * PAGE if limit is None else min(limit, self.total - start * PAGE)
            for _ in range(max(0, remaining)):
                drive, path, kind, size, modified = json.loads(self.data.readline())
                try:
                    shown = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(modified))
                except (OverflowError, OSError, ValueError):
                    shown = '—'
                yield [self.disk_names.get(drive, drive), safe_text(path), kind, size, shown, drive]
            return

        # Filtered view for a single disk (Home or one of the extra dirs)
        self.data.seek(0)
        skip = start * PAGE
        yielded = 0
        seen = 0
        for _ in range(self.total):
            line = self.data.readline()
            if not line:
                break
            drive, path, kind, size, modified = json.loads(line)
            if drive != disk_filter:
                continue
            if seen < skip:
                seen += 1
                continue
            try:
                shown = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(modified))
            except (OverflowError, OSError, ValueError):
                shown = '—'
            yield [self.disk_names.get(drive, drive), safe_text(path), kind, size, shown, drive]
            yielded += 1
            seen += 1
            if limit is not None and yielded >= limit:
                break

    def page(self, index, disk_filter=''):
        disk_filter = str(disk_filter or '')
        filtered_total = self.disk_counts.get(disk_filter, 0) if disk_filter else self.total
        page_count = max(1, (filtered_total + PAGE - 1) // PAGE)
        if not 0 <= index < page_count:
            index = 0
        self._emit(
            'page',
            unit=self.unit,
            disk=disk_filter,
            index=index,
            count=page_count,
            total=filtered_total,
            rows=list(self.entries(index, PAGE, disk_filter)),
        )

    def export(self, disk_filter=''):
        disk_filter = str(disk_filter or '')
        exp_dir = hosts_store.data_dir() / "exports"
        exp_dir.mkdir(parents=True, exist_ok=True)
        suffix = ('-' + disk_filter) if disk_filter else ''
        path = exp_dir / (self.unit + suffix + '-' + secrets.token_hex(4) + '.txt')
        with path.open('x', encoding='utf-8-sig') as f:
            f.write('授权编号\t' + self.unit + '\n目录\t相对路径\t类型\t字节\t最后修改时间\n')
            for entry in self.entries(0, None, disk_filter):
                f.write('\t'.join(map(str, entry[:5])) + '\n')
        self._emit('export', file=str(path))

    def purge(self, unit, token, target_disk=None):
        target_disk = str(target_disk or '').strip() or None
        if self.unit != unit or time.monotonic() - self.at > 300:
            raise ValueError('预览已失效，请重新统计再确认。')
        if target_disk is not None:
            expected_tok = self.disk_tokens.get(target_disk, '')
            if not token or token != expected_tok or target_disk not in self.disk_stamps:
                raise ValueError('该目录预览已失效，请重新统计再确认。')
            self.disk_tokens[target_disk] = ''
            self.token = ''
            expected_stamp = self.disk_stamps[target_disk]
        else:
            if not token or token != self.token:
                raise ValueError('预览已失效，请重新统计再确认。')
            self.token = ''
            self.disk_tokens = {}
            expected_stamp = self.stamp
        row = history()[unit]
        if row != self.row or row['state'] not in CLOSED:
            raise ValueError('授权记录已变化，禁止清理。')
        result = self.query(row, expected_stamp, target_disk=target_disk)
        if not result.get('cleaned'):
            raise ValueError('尚未确认清理完成。请重新统计。')
        remaining = result.get('remaining') or []
        self.reset()
        self._emit('success', unit=unit, target_disk=target_disk or '', remaining=remaining)


def main():
    inv = Inventory()
    try:
        for line in sys.stdin:
            try:
                data = json.loads(line.lstrip("\ufeff"))
                op = data['op']
                if op == 'list':
                    inv.reset()
                    emit('list', rows=list(reversed(list(history().values()))))
                elif op == 'scan':
                    inv.scan(validate_unit(data['unit']))
                elif op == 'purge':
                    inv.purge(validate_unit(data['unit']), data['token'], data.get('disk'))
                elif op == 'page' and inv.unit and inv.unit == data['unit']:
                    inv.page(data['index'], data.get('disk', ''))
                elif op == 'export' and inv.unit and inv.unit == data['unit']:
                    inv.export(data.get('disk', ''))
                else:
                    raise ValueError('当前清单已失效，请重新统计。')
            except (KeyError, ValueError, OSError, sp.SubprocessError) as exc:
                inv.reset()
                message = '无法读取记录，请刷新。'
                if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
                    message = str(exc)[:200]
                elif isinstance(exc, sp.TimeoutExpired):
                    message = '操作超时，请重新核实工作目录。'
                emit('error', text=message)
    finally:
        inv.reset()


if __name__ == '__main__':
    main()
