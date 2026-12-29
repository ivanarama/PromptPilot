import pytest
from tools import team_ci as ci


def test_allow_only_bound_run(monkeypatch):
    sha='a'*40
    trusted=dict(login='alice',member=6,user=123,fork=456)
    row=dict(login='alice',member=6,phase='taken',job_state='submitted',job=5,pr=33,number=22,
             revision=sha,started=100,hold_event=7)
    user=dict(login='alice',id=123)
    fork=dict(id=456,owner=user,full_name='alice/onebase',fork=True)
    repo=dict(id=ci.BASE_ID,full_name=ci.board.REPO)
    head=dict(ref='pp-team/22-5',repo=fork,sha=sha)
    base=dict(ref='main',repo=repo,sha='b'*40)
    created='2026-12-27T12:00:00Z'
    pr=dict(number=33,user=user,state='open',draft=True,head=head,base=base,body='Fixes #22\n',
            created_at=created,labels=[],changed_files=1,additions=1,deletions=0)
    run=dict(id=4,path=ci.WORKFLOW,event='pull_request',workflow_id=ci.WORKFLOW_ID,
             run_attempt=1,status='completed',conclusion='action_required',repository=repo,actor=user,
             head_repository=fork,head_sha=sha,head_branch=head['ref'],pull_requests=[],created_at=created)
    files=[dict(filename='internal/query/query.go',status='modified',patch='+ok',additions=1)]
    failed=dict(run,run_attempt=2,conclusion='failure')
    ci.check_run(row,pr,failed,trusted,failed=True,approval=run)
    for previous in (None,dict(run,conclusion='failure'),dict(run,id=55),dict(run,head_sha='c'*40),
                     dict(run,run_attempt=2),dict(run,actor=dict(id=999))):
        with pytest.raises(ValueError):
            ci.check_run(row,pr,failed,trusted,failed=True,approval=previous)
    with pytest.raises(ValueError):
        ci.check_run(row,pr,dict(failed,run_attempt=3),trusted,failed=True,approval=run)
    with pytest.raises(ValueError):
        ci.check_run(row,pr,dict(failed,conclusion='action_required'),trusted,approval=run)
    called=[]
    def api(path,*args):
        if args:
            called.append((path,args))
            return {}
        if path.startswith('actions/workflows/'): return dict(total_count=1,workflow_runs=[run])
        if path.startswith('issues/'): return dict(state='open',labels=[dict(name=n) for n in ('hold','bug','ready-fix')])
        if path.startswith('actions/runs/'): return run
        return files if '/files' in path else pr
    monkeypatch.setattr(ci.board,'api',api)
    monkeypatch.setattr(ci.board,'event',lambda n:dict(id=7,event='labeled',actor=dict(login='ivanarama')))
    monkeypatch.setattr(ci.board,'gh',lambda url:dict(type='file',sha=ci.WORKFLOW_BLOB))
    assert ci.inspect(row,trusted,lambda:row)=='eligible'
    for where in ('/alice/','ref=main','ref='+base['sha']):
        monkeypatch.setattr(ci.board,'gh',lambda url:dict(type='file',
            sha=ci.PREVIOUS_FORK_BLOB if where in url else ci.WORKFLOW_BLOB))
        if where=='/alice/':
            assert ci.inspect(row,trusted,lambda:row)=='eligible'
        else:
            with pytest.raises(ValueError,match='workflow changed'):
                ci.inspect(row,trusted,lambda:row,True)
    monkeypatch.setattr(ci.board,'gh',lambda url:dict(type='file',
        sha='c'*40 if '/alice/' in url else ci.WORKFLOW_BLOB))
    with pytest.raises(ValueError,match='workflow changed'):
        ci.inspect(row,trusted,lambda:row,True)
    monkeypatch.setattr(ci.board,'gh',lambda url:dict(type='file',sha=ci.WORKFLOW_BLOB))
    for obj,key,val in [(run,'event','pull_request_target'),(run,'actor',dict(id=3)),(run,'head_sha','d'*40),
                        (pr,'draft',False),(pr,'labels',[{}]),(files[0],'filename','.github/workflows/ci.yml'),
                        (files[0],'patch','+import "os/exec"'),(run,'pull_requests',[dict(number=2)])]:
        old=obj[key]
        obj[key]=val
        with pytest.raises(ValueError):
            ci.inspect(row,trusted,lambda:row,True)
        obj[key]=old
    with pytest.raises(ValueError):
        ci.inspect(row,trusted,lambda:None,True)
    assert not called
    run['actor']=dict(login='ivanarama',id=83814559)
    with pytest.raises(ValueError,match='run changed'):
        ci.inspect(row,trusted,lambda:row,True)
    row.update(sync_previous='e'*40,sync_base=base['sha'])
    monkeypatch.setattr(ci.board,'api',lambda path,*args:
        dict(sha=sha,parents=[dict(sha=row['sync_previous']),dict(sha=row['sync_base'])])
        if path.startswith('commits/') else api(path,*args))
    assert ci.inspect(row,trusted,lambda:row)=='eligible'
    monkeypatch.setattr(ci.board,'api',lambda path,*args:
        dict(sha=sha,parents=[]) if path.startswith('commits/') else api(path,*args))
    with pytest.raises(ValueError,match='sync parents'):
        ci.inspect(row,trusted,lambda:row,True)
    assert not called
    run['actor']=user
    monkeypatch.setattr(ci.board,'api',api)
    assert ci.inspect(row,trusted,lambda:row,True)=='approved'
    assert called==[('actions/runs/4/approve',('-X','POST'))]
