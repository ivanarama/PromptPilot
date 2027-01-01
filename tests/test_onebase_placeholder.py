"""No GitHub calls or execution of contributor code."""
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import onebase_placeholder as mod


@pytest.mark.parametrize('case', ['valid','pin','bad_input','reject','unchanged','recheck','mutated'])
def test_private_mergecheck(tmp_path, monkeypatch, case):
    exe = tmp_path / 'mergecheck'
    exe.write_bytes(b'local')
    digest = hashlib.sha256(b'other' if case=='pin' else b'local').hexdigest()
    calls = []
    def check(cmd, **kwargs):
        assert cmd[:3]==[str(exe.resolve()), '-kind', 'changelog-placeholder']
        target = Path(cmd[cmd.index('-result')+1])
        assert str(target.parent)==kwargs['cwd']
        calls.append(target)
        if '-resolve' in cmd:
            assert len(calls)==1 and target.read_bytes()==b'conflict'
            if case != 'unchanged':
                target.write_bytes(b'union')
            return SimpleNamespace(returncode=int(case=='reject'))
        assert len(calls)==2 and target.read_bytes()==b'union'
        if case=='mutated':
            target.write_bytes(b'other')
        return SimpleNamespace(returncode=int(case=='recheck'))
    monkeypatch.setattr(mod.subprocess, 'run', check)
    def render():
        return mod.preview(exe, digest, b'base', b'source', b'main',
                           b'x\0' if case=='bad_input' else b'conflict')
    if case in ('pin','mutated'):
        with pytest.raises(ValueError):
            render()
    else:
        assert render()==(b'union' if case=='valid' else None)
    if case in ('bad_input','pin'):
        assert not calls
    assert not any(p.exists() for p in calls)
