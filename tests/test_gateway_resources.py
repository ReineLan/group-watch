"""No live services. Use synthetic procfs and a short-lived Linux stand-in."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest


GUARD = Path(__file__).resolve().parents[1]/'deploy/snowluma/qq_guard.py'
spec = importlib.util.spec_from_file_location('qq_guard', GUARD)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def test_host_resources_are_aggregate_and_filter_arguments(tmp_path):
    from group_watch.monitoring.resources import qq_memory, storage
    proc = tmp_path/'proc'
    for number, cgroup, args in [(1, 'docker', b'--type=renderer'), (2, 'other', b''), (3, 'docker', b'--type=private')]:
        folder = proc/str(number)
        folder.mkdir(parents=True)
        (folder/'comm').write_bytes(b'qq\n')
        (folder/'cgroup').write_text(cgroup)
        (folder/'cmdline').write_bytes(b'qq\0'+args+b'\0private\0')
        (folder/'status').write_text('VmRSS:\t100 kB\nRssAnon:\t60 kB\nVmSwap:\t30 kB\n')
    rows = sorted(qq_memory(proc), key=lambda row: row['pid'])
    assert rows == [dict(pid=1, role='renderer', VmRSS=100, RssAnon=60, VmSwap=30),
                    dict(pid=3, role='other', VmRSS=100, RssAnon=60, VmSwap=30)]
    cfg = SimpleNamespace(db_path=tmp_path/'work.db', evidence_data='')
    cfg.db_path.write_bytes(b'abc')
    (tmp_path/'logs').mkdir()
    (tmp_path/'logs'/'private').write_bytes(b'1234')
    values = storage(cfg, tmp_path/'logs'/'web', tmp_path/'system')
    assert values['db'] == 3 and values['logs'] == 4 and 'private' not in json.dumps(values)


def test_container_memory_and_storage(tmp_path):
    folder = tmp_path/'10'
    folder.mkdir()
    (folder/'comm').write_bytes(b'qq')
    (folder/'smaps_rollup').write_text('Pss: 123 kB\nSwapPss: 15 kB\nPrivate_Dirty: 400 kB\n')
    (tmp_path/'memory.events').write_text('oom 2\noom_kill 1\n')
    (tmp_path/'memory.current').write_text('345')
    assert guard.memory(tmp_path, tmp_path) == {
        'qq_kib':[{'pid':10, 'Pss':123, 'SwapPss':15}], 'memory.current':345, 'oom':2, 'oom_kill':1}
    db = tmp_path/'.config'/'nt_db'
    db.mkdir(parents=True)
    (db/'private').write_bytes(b'123')
    (db.parent/'private.qqxlog').write_bytes(b'12')
    assert guard.storage(tmp_path) == dict(config=5, qqxlog=2, nt_db=3, gateway=0, local_share=0)
    log = tmp_path/'.config'/'QQ'/'updater.log'
    log.parent.mkdir()
    log.write_bytes(b'[2026-12-12 01:23:45] startAutoUpdate private\nsecret ECONNREFUSED')
    assert guard.update_context(tmp_path) == dict(startAutoUpdate='2026-12-12T01:23:45',
                                                 ECONNREFUSED='2026-12-12T01:23:45')


@unittest.skipUnless(sys.platform == 'linux', 'needs Linux /proc, inotify and child adoption')
def test_electron_relaunch(tmp_path):
    # A shell opens the exact MMKV basename, closes it, then forks a successor.
    # Its argument list contains private values that must never reach diagnostics.
    env = dict(os.environ, HOME=str(tmp_path))
    code = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import qq_guard
qq_guard.run(Path('/bin/bash').resolve(), ['-c', sys.argv[2]], sys.argv[3])
"""
    script = """
exec 9>"$HOME/nt_mmkv_flash_transfer"
sleep 2
exec 9>&-
/bin/bash -c 'sleep 2; exit 7' --relaunch private &
exit 0
"""
    proc = subprocess.run([sys.executable, '-c', code, str(GUARD), script, str(tmp_path)],
                          capture_output=True, text=True, env=env, timeout=18, check=True)
    assert 'private' not in proc.stdout
    events = [json.loads(line.split(' ',1)[1]) for line in proc.stdout.splitlines()]
    assert sum(e['event']=='spawn' for e in events)==1
    assert any(e['event']=='mmkv_close' for e in events)
    assert any(e['event']=='transition' and ['relaunch'] in e['mains'].values() for e in events)
    assert [e['code'] for e in events if e['event']=='exit'] == [0, 7]
    assert events[-1]['event']=='no_main'


@unittest.skipUnless(sys.platform == 'linux', 'needs Linux /proc')
def test_existing_main_skips_spawn(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path))
    code = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import qq_guard
qq_guard.run(Path('/bin/bash').resolve(), ['-c', 'exit 99'], sys.argv[2])
"""
    with subprocess.Popen(['/bin/bash', '-c', 'sleep 2; exit 0'], env=env) as existing:
        proc = subprocess.run([sys.executable, '-c', code, str(GUARD), str(tmp_path)],
                              capture_output=True, text=True, env=env, timeout=12, check=True)
        assert existing.wait() == 0
    events = [json.loads(line.split(' ',1)[1]) for line in proc.stdout.splitlines()]
    assert events[0]['event']=='existing' and events[-1]['event']=='no_main'
    assert all(e['event']!='spawn' for e in events)


if __name__ == '__main__':
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        test_electron_relaunch(Path(folder))
        test_existing_main_skips_spawn(Path(folder))
        print('Single launch, MMKV close, adopted relaunch and both exit codes verified')
