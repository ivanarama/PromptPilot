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


@pytest.mark.parametrize('name,quote,valid',[
    ('a.go','E1',True),('b.go','E1',False),('a.go','E2',False),('a.go','E0',False),
    ('a.go','E1 ',False),('a.go','+\treturn originalValue  ',True)])
def test_citations_resolve_only_against_the_named_original_patch(monkeypatch,name,quote,valid):
    audit=d.team_audit
    line='+\treturn originalValue  '
    payload=dict(issue='E1 +forged text',files=[
        dict(filename='a.go',patch='+++ b/a.go\r\n+short\r\n unchanged context\r\n'+line+'\r\n'),
        dict(filename='b.go',patch='+another long line')])
    original=json.dumps(payload)
    def run(cmd,**kw):
        marked=json.loads(kw['input'].decode().split('\n',1)[1])
        assert marked['files'][0]['patch'].endswith('E1 '+line+'\r\n')
        assert marked['files'][1]['patch']=='E2 +another long line'
        (kw['cwd']/'answer.json').write_text(json.dumps(dict(
            file=name,quote=quote,outcome='ready',reason='checked')))
        return SimpleNamespace(stdout=b'')
    monkeypatch.setattr(audit,'restricted_exec',lambda:[])
    monkeypatch.setattr(audit.subprocess,'run',run)
    result=audit.verdict(payload)
    assert d.supported(result,payload['files']) is valid
    assert result['quote']==(line if valid else quote)
    assert json.dumps(payload)==original


def test_citation_overhead_cannot_truncate_a_patch():
    payload=dict(issue='',files=[dict(filename='file',patch='+added line in a large patch\n'*200)])
    payload['issue']='x'*(42000-len(json.dumps(payload)))
    assert d.team_audit.evidence(payload)==(json.dumps(payload),{})
    payload['issue']+='x'
    with pytest.raises(ValueError,match='review too large'):
        d.team_audit.evidence(payload)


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


@pytest.mark.parametrize('state', ['offline','invalid','idle','ship'])
def test_windows_audit_is_idle_only_and_never_ship(target,monkeypatch,state):
    path=target.with_name('team_audit.windows.json')
    path.write_text(json.dumps(dict(node='laptop',host='user@pc' if state!='invalid' else '-oBAD',
                                    coordinator='user@server')))
    calls=[]
    def run(cmd,**kwargs):
        calls.append(cmd)
        return SimpleNamespace(stdout=b'ready')
    monkeypatch.setattr(d.subprocess,'run',run)
    monkeypatch.setattr(d,'idle_worker',lambda cfg:state!='offline')
    if state=='ship':
        with pytest.raises(ValueError):
            d.remote_audit('windows-worker','ship')
        assert not calls
        return
    selected=d.audit_target(True)
    assert len(calls)==1
    if state=='idle':
        assert selected=='windows-worker' and calls[0][-2]=='user@pc'
        assert 'StrictHostKeyChecking=yes' in calls[0] and 'ForwardAgent=no' in calls[0]
        monkeypatch.setattr(d,'idle_worker',lambda cfg:False)
        with pytest.raises(ValueError):
            d.remote_audit(selected,'run')
        assert len(calls)==1
    else:
        assert selected=='promptpilot-mac'
