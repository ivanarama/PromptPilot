"""Preview a CHANGELOG conflict in private files with the owner's pinned verifier."""
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile


def preview(tool, digest, base, source, main, conflict):
    """Return canonical bytes or None. The caller supplies the actual merge-tree conflict."""
    if not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('invalid mergecheck pin')
    tool = Path(tool).resolve(strict=True)
    if hashlib.sha256(tool.read_bytes()).hexdigest() != digest:
        raise ValueError('unexpected mergecheck binary')
    if not all(isinstance(item, bytes) and item and b'\0' not in item
               for item in (base, source, main, conflict)):
        return None
    with tempfile.TemporaryDirectory(prefix='pp-mergecheck-') as d:
        cmd = [str(tool), '-kind', 'changelog-placeholder']
        for flag, raw in zip(('base', 'ours', 'theirs', 'result'), (base, source, main, conflict)):
            path = Path(d) / (flag + '.md')
            path.write_bytes(raw)
            cmd.extend(['-' + flag, str(path)])
        target = Path(d) / 'result.md'
        def run(args):
            return subprocess.run(args, cwd=d, capture_output=True, timeout=20,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).returncode
        if run(cmd + ['-resolve']):
            return None
        resolved = target.read_bytes()
        if resolved in (conflict, source, main, base) or run(cmd):
            return None
        if target.read_bytes() != resolved:
            raise ValueError('mergecheck changed the preview on verification')
        return resolved
