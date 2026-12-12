"""Low-frequency, read-only Linux measurements for the external QQ gateway."""
import asyncio
import json
from pathlib import Path
import shutil
import stat
import time

import psutil
from loguru import logger

from group_watch.paths import LOGS


def size(path, *, skipped=None):
    """Logical bytes, ignoring symlinks. Flag partial counts for system logs."""
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            total = 0
            for entry in path.iterdir():
                amount = size(entry, skipped=skipped)
                if amount is None:
                    return None
                total += amount
            return total
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    except FileNotFoundError:  # rotation during sampling
        return 0
    except OSError:
        if skipped is not None:
            skipped.append(1)
            return 0
        return None


def qq_memory(proc=Path('/proc')):
    # The Web user has no Docker socket or permission to read another UID's
    # smaps. RSS includes shared pages, so retain individual processes.
    rows = []
    for folder in proc.glob('[0-9]*'):
        try:
            if (folder/'comm').read_bytes().strip() != b'qq':
                continue
            if b'docker' not in (folder/'cgroup').read_bytes():
                continue
            fields = dict(line.split(':', 1) for line in (folder/'status').read_text().splitlines() if ':' in line)
            flags = (folder/'cmdline').read_bytes().split(b'\0')
            kind = next((arg[7:] for arg in flags if arg.startswith(b'--type=')), b'main')
            role = kind.decode() if kind in (b'main', b'renderer', b'gpu-process', b'utility', b'zygote') else 'other'
            rows.append(dict(pid=int(folder.name), role=role,
                             **{key: int(fields[key].split()[0]) for key in ('VmRSS', 'RssAnon', 'VmSwap') if key in fields}))
        except (OSError, ValueError):
            continue  # The process may have just exited.
    return rows


def storage(cfg, logs=LOGS, system=Path('/var/log')):
    database = Path(cfg.db_path)
    data = database.parent
    evidence = Path(cfg.evidence_data) if cfg.evidence_data else data/'group-evidence'
    skipped = []
    system_logs = size(system, skipped=skipped)
    return dict(free=shutil.disk_usage(data).free, logs=size(logs.parent),
                system_logs=system_logs, system_logs_partial=bool(skipped),
                journal=size(system/'journal'), db=size(database), wal=size(Path(str(database)+'-wal')),
                evidence=size(evidence), undo=size(evidence/'backups'), workbench=size(data/'workbench-backups'),
                assets=size(data/'chat-assets'))


async def record_resources(monitor):
    next_disk = 0
    while True:
        try:
            sample = dict(at=time.strftime('%Y-%m-%dT%H:%M:%S'), connected=monitor.connected and not monitor.connection.problem,
                          available_kib=psutil.virtual_memory().available//1024, swap_kib=psutil.swap_memory().used//1024,
                          qq_kib=await asyncio.to_thread(qq_memory))
            if time.monotonic() >= next_disk:
                sample['bytes'] = await asyncio.to_thread(storage, monitor.cfg)
                next_disk = time.monotonic() + 3600
            logger.info('gateway_health {}', json.dumps(sample, separators=(',', ':')))
        except Exception as exc:
            logger.warning('资源采样失败 ({})', type(exc).__name__)
        await asyncio.sleep(300)
