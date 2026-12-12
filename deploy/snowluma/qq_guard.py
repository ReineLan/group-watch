#!/usr/bin/python3
"""Supervisor's single-account QQ child. No Docker access or QQ API calls."""
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import re
import select
import struct
import sys
import time

PROC = Path('/proc')
QQ = Path('/opt/QQ/qq')
CGROUP = Path('/sys/fs/cgroup')
LIBC = ctypes.CDLL(None) if sys.platform == 'linux' else None


def event(name, **values):
    print('qq_guard ' + json.dumps(dict(at=datetime.now().isoformat(timespec='milliseconds'),
                                       event=name, **values), separators=(',', ':')), flush=True)


def update_context(home):
    """Only fixed updater milestones and timestamps, never raw log text or URLs."""
    milestones = {}
    try:
        for folder, _, names in os.walk(Path(home)/'.config'/'QQ'):
            if 'updater.log' not in names:
                continue
            path = Path(folder)/'updater.log'
            if path.is_symlink() or not path.is_file():
                continue
            with path.open('rb') as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
                stamp = None
                for line in stream.read(65536).splitlines():
                    match = re.search(rb'20\d\d-\d\d-\d\d[ T]\d\d:\d\d:\d\d', line)
                    if match:
                        stamp = match[0].decode().replace(' ', 'T')
                    if stamp:
                        for mark in ('startAutoUpdate', 'onUpdateError', 'ECONNREFUSED',
                                     'FETCH_URL_FAILED', 'onUpdateReady', 'relaunchWinWhenError'):
                            if mark.encode() in line:
                                milestones[mark] = stamp
            break
    except OSError:
        pass
    return milestones


def instances(executable, home, proc=PROC):
    """Match the real executable and HOME; never log arguments or environment."""
    found = {}
    for folder in proc.glob('[0-9]*'):
        try:
            if (folder/'exe').readlink() != executable:
                continue
            args = (folder/'cmdline').read_bytes().split(b'\0')
            if not args[0] or any(arg.startswith(b'--type=') for arg in args):
                continue
            if b'HOME=' + os.fsencode(home) not in (folder/'environ').read_bytes().split(b'\0'):
                continue
            found[int(folder.name)] = [flag[2:].decode() for flag in args
                                       if flag in (b'--relaunch', b'--from-hotupdate', b'--from-fullupdate')]
        except OSError:
            continue  # transient process or other UID
    return found


def memory(proc=PROC, cgroup=CGROUP):
    rows = []
    for folder in proc.glob('[0-9]*'):
        try:
            if (folder/'comm').read_bytes().strip() != b'qq':
                continue
            fields = {}
            for line in (folder/'smaps_rollup').read_text().splitlines():
                key, _, value = line.partition(':')
                if key in ('Pss', 'Pss_Anon', 'SwapPss'):
                    fields[key] = int(value.split()[0])
            rows.append(dict(pid=int(folder.name), **fields))
        except (OSError, ValueError):
            continue
    sample = dict(qq_kib=rows)
    for name in ('memory.current', 'memory.swap.current', 'memory.peak'):
        try:
            sample[name] = int((cgroup/name).read_text())
        except (OSError, ValueError):
            pass
    try:
        for line in (cgroup/'memory.events').read_text().splitlines():
            key, count = line.split()
            if key in ('oom', 'oom_kill', 'high', 'max'):
                sample[key] = int(count)
    except (OSError, ValueError):
        pass
    return sample


def storage(root):
    result = dict(config=0, qqxlog=0, nt_db=0, gateway=0, local_share=0)
    for path, group in ((root/'.config', 'config'), (root/'data', 'gateway'), (root/'.local/share', 'local_share')):
        for directory, _, names in os.walk(path):
            for name in names:
                file = Path(directory)/name
                try:
                    if file.is_symlink():
                        continue
                    size = file.stat().st_size
                except OSError:
                    continue
                result[group] += size
                if name.endswith('.qqxlog'):
                    result['qqxlog'] += size
                if 'nt_db' in file.parts:
                    result['nt_db'] += size
    return result


class FlashWatch:
    """Watch only closes of QQ's flash-transfer MMKV, without reading its contents."""
    def __init__(self):
        self.fd = LIBC.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        self.watched = {}

    def attach(self, mains):
        if self.fd < 0:
            return
        for pid in mains:
            if pid in self.watched.values():
                continue
            for link in (PROC/str(pid)/'fd').glob('*'):
                try:
                    if link.readlink().name != 'nt_mmkv_flash_transfer':
                        continue
                except OSError:
                    continue
                wd = LIBC.inotify_add_watch(self.fd, os.fsencode(link), 0x18)  # CLOSE_WRITE | CLOSE_NOWRITE
                if wd >= 0:
                    self.watched[wd] = pid
                    event('mmkv_watch', pid=pid)
                break

    def wait(self, delay, home):
        if self.fd < 0:
            time.sleep(delay)
        elif select.select([self.fd], [], [], delay)[0]:
            # File watches have no name payload. A close is not proof of a crash.
            for wd, mask, _, _ in struct.iter_unpack('iIII', os.read(self.fd, 4096)):
                if mask & 0x18:
                    event('mmkv_close', watched_pid=self.watched.get(wd), **memory(), updater=update_context(home))
                if mask & 0x8000:
                    self.watched.pop(wd, None)


def run(executable, args, home):
    # Orphaned Electron relaunches become our children, so we can collect
    # their real exit status too. Supervisor still owns retries and group stop.
    if LIBC.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        event('subreaper_unavailable')
    previous = instances(executable, home)
    child = None
    if previous:
        event('existing', mains=previous)
    else:
        child = os.posix_spawn(str(executable), [str(executable), *args], os.environ)
        event('spawn', pid=child)
        previous = {child: []}
    watch = FlashWatch()
    next_sample = next_disk = next_watch = 0
    started = time.monotonic()
    missing_since = None
    while True:
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if not pid:
                break
            code = os.waitstatus_to_exitcode(status)
            if pid == child:
                child = None
            if pid in previous or code < 0:
                event('exit', pid=pid, code=code, **memory(), updater=update_context(home))
        current = instances(executable, home)
        if child is not None:
            # Never restart a known living child because /proc became unreadable.
            current.setdefault(child, [])
        now = time.monotonic()
        if current != previous:
            event('transition', before=previous, mains=current, **memory())
            previous = current
            started, next_watch = now, 0
        if current:
            missing_since = None
        elif missing_since is None:
            missing_since = now
        elif now - missing_since >= 3:
            event('no_main')
            return  # autorestart=true, only after QQ had time to relaunch
        if now >= next_sample:
            event('sample', mains=current, **memory())
            next_sample = now + 300
        if now >= next_disk:
            event('bytes', **storage(Path(home)))
            next_disk = now + 3600
        if now >= next_watch:
            watch.attach(current)
            next_watch = now + (1 if now - started < 5 else 30)
        watch.wait(0.25 if missing_since is not None else 1, home)


if __name__ == '__main__':
    run(QQ, sys.argv[1:], os.environ['HOME'])
