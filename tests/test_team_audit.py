"""Verify standby routing without issuing any model requests."""
import hashlib
import json
import subprocess
from types import SimpleNamespace

import pytest

from tools import team_delivery as d


@pytest.fixture
def target(tmp_path,monkeypatch):
    monkeypatch.setattr(d,'ROOT',tmp_path)
    monkeypatch.setattr(d,'audit_memory',lambda held: False)
    p=tmp_path/'team_audit.host'
    p.write_text('promptpilot-mac')
    return p


def test_mac_first_with_local_memory_pressure(target,monkeypatch):
    seen=[]
    def run(cmd,**kw):
        seen.append(cmd)
        assert cmd[0]=='ssh' and 'ForwardAgent=no' in cmd
        assert cmd[-2]=='promptpilot-mac' and 'StrictHostKeyChecking=yes' in cmd
        assert 'untrusted' not in ' '.join(cmd)
        if cmd[-1].endswith(' probe'):
            return SimpleNamespace(stdout=b'ready\n')
        raw=kw['input']
        assert json.loads(raw)=={'untrusted':'$echo hello'}
        return SimpleNamespace(stdout=json.dumps(dict(digest=hashlib.sha256(raw).hexdigest(),
              result=dict(outcome='manual',reason='',quote='',file=''))).encode())
    monkeypatch.setattr(d.subprocess,'run',run)
    host=d.audit_target(True)
    assert host=='promptpilot-mac'
    assert d.verdict({'untrusted':'$echo hello'},host)['outcome']=='manual'
    assert len(seen)==2


def test_offline_fallback_is_only_preflight(target,monkeypatch):
    seen=[]
    def offline(*args,**kwargs):
        seen.append(1)
        raise subprocess.TimeoutExpired('ssh',5)
    monkeypatch.setattr(d.subprocess,'run',offline)
    monkeypatch.setattr(d,'audit_memory',lambda held: not held)
    assert d.audit_target(True) is None and d.audit_target(False)=='local'
    with pytest.raises(subprocess.TimeoutExpired):
        d.verdict({},'promptpilot-mac')
    assert len(seen)==3
    target.write_text('-oProxyCommand=unsafe')
    assert d.audit_target(False)=='local' and len(seen)==3
    target.unlink()
    assert d.audit_target(True) is None


def test_other_response_does_not_unlock_delivery(monkeypatch):
    monkeypatch.setattr(d,'remote_audit',lambda *a:b'{"digest":"wrong","result":{"outcome":"ready"}}')
    with pytest.raises(ValueError,match='remote input changed'):
        d.verdict({},'promptpilot-mac')


@pytest.mark.parametrize("newer",[True,False])
def test_restrictions_match_cli_capabilities(newer,monkeypatch):
    from tools import team_audit
    flags="--ignore-user-config --ignore-rules --sandbox --output-schema"
    def run(cmd,**kw):
        return SimpleNamespace(stdout=("multi_agent stable false\nmulti_agent_v2 stable false\nshell_tool stable false"
                               if cmd[-1]=='list' else flags+(' --no-subagents' if newer else '')))
    monkeypatch.setattr(team_audit.subprocess,'run',run)
    cmd=team_audit.restricted_exec()
    assert ('--no-subagents' in cmd)==newer
    assert cmd[1:7]==['--disable','multi_agent','--disable','multi_agent_v2','--disable','shell_tool']
    monkeypatch.setattr(team_audit.subprocess,'run',lambda *a,**kw:SimpleNamespace(stdout='multi_agent stable true'))
    with pytest.raises(ValueError):
        team_audit.restricted_exec()
