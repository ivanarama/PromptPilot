"""Read-only SSH audit runner for an idle Windows worker. No GitHub operations."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

HERE = Path(__file__).resolve().parent


def fingerprint():
    return hashlib.sha256(Path(__file__).read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def idle(path):
    import ctypes
    import struct
    buf = ctypes.create_string_buffer(64)
    struct.pack_into('<I', buf, 0, 64)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(buf)):
        return False
    free = struct.unpack_from('<Q', buf, 16)[0]
    if free < 3 * 1024**3 or shutil.disk_usage(path.parent).free < 5 * 1024**3:
        return False
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2) as db:
        return not db.execute("SELECT 1 FROM tasks WHERE status='running' LIMIT 1").fetchone()


def main():
    import msvcrt
    if (not sys.flags.isolated or len(sys.argv) != 4 or sys.argv[1] != fingerprint()
            or sys.argv[3] not in ('probe', 'run')):
        raise SystemExit(1)
    source = (HERE/'team_audit.py').read_bytes()
    if hashlib.sha256(source.replace(b'\r\n', b'\n')).hexdigest() != sys.argv[2]:
        raise SystemExit(1)
    # Only load the verified copy alongside this helper, never a project module.
    import types
    audit = types.ModuleType('team_audit')
    exec(compile(source, 'team_audit.py', 'exec'), audit.__dict__)
    config = json.loads((HERE/'worker.json').read_bytes())
    cli = Path(config['cli'])
    if not cli.is_absolute() or cli.name != 'codex.exe' or not cli.is_file():
        raise SystemExit(1)
    os.environ['PATH'] = str(cli.parent) + os.pathsep + os.environ['PATH']
    os.environ['NoDefaultCurrentDirectoryInExePath'] = '1'
    with (HERE/'audit.lock').open('a+b') as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        if (Path(shutil.which('codex') or '') != cli or not idle(Path(config['db']))
                or not audit.available()):
            raise SystemExit(1)
        if sys.argv[3] == 'probe':
            audit.restricted_exec()
            print('ready')
            return
        raw = sys.stdin.buffer.read(200001)
        if len(raw) > 200000:
            raise SystemExit(1)
        result = audit.verdict(json.loads(raw))
        print(json.dumps(dict(digest=hashlib.sha256(raw).hexdigest(), result=result)))


if __name__ == '__main__':
    main()
