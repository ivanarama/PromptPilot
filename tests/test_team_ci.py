import json
import subprocess
import sys

import pytest
from tools import team_ci as ci


@pytest.mark.parametrize('documented',[False,True])
def test_allow_only_bound_run(monkeypatch,documented):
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
    if documented:
        files[0].update(filename='internal/query/query_test.go',deletions=0,sha='a'*40)
        files.append(dict(filename='docs/features.md',status='modified',patch='@@ -1 +1 @@\n-a\n+b',
                          sha='b'*40,additions=1,deletions=1))
        pr.update(changed_files=2,additions=2,deletions=1)
        trusted.update(documented_sync={'33':dict(job=5,member=6,number=22,hold_event=7,user=123,fork=456,
                                                    source=row['sync_previous'],digest=ci.document_digest(files))})
        original=ci.board.api
        assert ci.inspect(row,trusted,lambda:row)=='eligible'
        reads=[]
        def race(path,*args):
            if path.startswith('actions/workflows/'):
                reads.append(path)
                if len(reads)>1:
                    return dict(total_count=2,workflow_runs=[run,dict(run,id=99)])
            return original(path,*args)
        monkeypatch.setattr(ci.board,'api',race)
        with pytest.raises(ValueError,match='documented run changed'):
            ci.inspect(row,trusted,lambda:row,True)
        assert not called
        monkeypatch.setattr(ci.board,'api',original)
        assert ci.inspect(row,trusted,lambda:row,True)=='approved'
        assert called==[('actions/runs/4/approve',('-X','POST'))]
        return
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


@pytest.mark.parametrize('change',[
    'ok','missing','invalid','other_job','hold','user','fork','source','digest','parents',
    'unrelated_doc','extra_doc','lost_doc','patch','blob','binary','unsafe','wrong_target','no_test',
])
def test_documented_sync_is_bound_to_one_reviewed_diff(monkeypatch,change):
    first,base,second=['%040x'%i for i in (1,2,3)]
    files=[dict(filename=name,status='modified',patch='@@ -1 +1 @@\n-x\n+y',sha='a'*40,
                additions=1,deletions=1) for name in ('internal/query/name_test.go','docs/features.md')]
    row=dict(member=6,login='alice',number=101,pr=11,job=22,revision=first,hold_event=23)
    pin=dict(job=22,hold_event=23,number=101,member=6,user=44,fork=55,source=first,
             digest=ci.document_digest(files))
    trusted=dict(member=6,login='alice',user=44,fork=55,documented_sync={'11':pin})
    pr=dict(head=dict(sha=first),changed_files=2,additions=2,deletions=2)
    with pytest.raises(ValueError):
        ci.check_files(pr,files)
    with pytest.raises(ValueError,match='no original approval'):
        ci.checked_changes(row,trusted,pr,files)
    assert ci.checked_changes(row,trusted,pr,files,source=True)==pin
    pr.update(head=dict(sha=second))
    assert ci.checked_changes(row,trusted,pr,files,binding=True)==pin
    row.update(sync_previous=first,sync_base=base,revision=second)
    parents=[dict(sha=first),dict(sha=base)]
    def api(path):
        assert path=='commits/'+second
        return dict(sha=second,parents=parents)
    monkeypatch.setattr(ci.board,'api',api)
    if change=='ok':
        assert ci.checked_changes(row,trusted,pr,list(reversed(files)))==pin
        return
    if change=='missing': trusted.pop('documented_sync')
    if change=='invalid': pin['source']=None
    if change=='other_job': row['job']+=1
    if change=='hold': row['hold_event']+=1
    if change in ('user','fork'): trusted[change]+=1
    if change in ('source','digest'): pin[change]='f'*len(pin[change])
    if change=='parents': parents.reverse()
    if change=='wrong_target': row['revision']='c'*40
    if change=='unrelated_doc': files[-1]['filename']='docs/forms.md'
    if change=='extra_doc': files.append(dict(files[-1]))
    if change=='lost_doc': files.pop()
    if change=='patch': files[-1]['patch']+='changed'
    if change=='blob': files[0]['sha']='b'*40
    if change=='binary': files[-1].pop('patch')
    if change=='unsafe': files[0]['patch']+=' os/exec'
    if change=='no_test': files[0]['filename']='internal/query/name.go'
    if change in ('unsafe','no_test','extra_doc','unrelated_doc'):
        pin['digest']=ci.document_digest(files)
    pr['changed_files']=len(files)
    with pytest.raises(ValueError):
        ci.checked_changes(row,trusted,pr,files)


@pytest.mark.parametrize('case',['ok','tree','parents','base','source','context','length','hunk','addition'])
def test_shifted_hunks_require_predicted_tree_and_exact_patch(monkeypatch,case):
    base,old,tree,head=[c*40 for c in 'abcd']
    file=dict(filename='docs/features.md',status='modified',sha='1'*40,additions=1,deletions=1,
              patch='@@ -10,2 +10,2 @@ foo\n context\n-old\n+new')
    pin=dict(main=base,source=old,tree=tree,digest=ci.document_digest([file]))
    commit=dict(sha=head,parents=[dict(sha=old),dict(sha=base)],commit=dict(tree=dict(sha=tree)))
    new=dict(file,sha='2'*40,patch=file['patch'].replace('10,2','11,2'))
    if case=='tree': commit['commit']['tree']['sha']='0'*40
    if case=='parents': commit['parents'].reverse()
    if case=='base': commit['parents'][1]['sha']='e'*40
    if case=='source': file['sha']='3'*40
    for k,x in [('context','context'),('length',',2'),('hunk','foo'),('addition','+new')]:
        if case==k:
            new['patch']=new['patch'].replace(x,x+'1')
    monkeypatch.setattr(ci.board,'api',lambda p:{'commits/'+head:commit,
                                                f'compare/{base}...{old}':dict(files=[file])}[p])
    if case=='ok':
        ci.exact_merge(pin,head,[new])
    else:
        with pytest.raises(ValueError):
            ci.exact_merge(pin,head,[new])


def test_missing_run_is_not_a_duplicate(monkeypatch):
    row=dict(job=10,pr=42,member=7,login='alice',revision='a'*40,phase='taken',job_state='submitted')
    def query(path,*args):
        assert not args and path.startswith('actions/workflows/')
        return dict(total_count=0,workflow_runs=[])
    monkeypatch.setattr(ci.board,'api',query)
    assert ci.inspect(row,dict(member=7,login='alice'),None,True)=='awaiting run'
    monkeypatch.setattr(ci.board,'api',lambda path:dict(total_count=2,workflow_runs=[{},{}]))
    with pytest.raises(ValueError,match='ambiguous run'):
        ci.inspect(row,dict(member=7,login='alice'),None,True)


def test_skip_only_redundant_reads_for_current_projection(monkeypatch,tmp_path):
    path=tmp_path/'team_ci.py'
    monkeypatch.setattr(ci,'__file__',str(path))
    monkeypatch.setattr(sys,'argv',['team_ci','--host','pi','--apply'])
    path.with_suffix('.policy.json').write_text(json.dumps({'7':{'member':7}}))
    rows=[dict(number=n,job=n,pr=n,member=7,login='alice',revision='a'*40,job_state='submitted')
          for n in range(1,11)]
    results={str(n)+'-'+'a'*40:dict(result='ambiguous run',next=0) for n in range(1,10)}
    path.with_suffix('.status.json').write_text(json.dumps(dict(results=results)))
    phases=[dict(row,phase='owner') for row in rows]
    phases[1]['job']=100
    phases[2]['pr']=100
    phases[3]['revision']='b'*40
    phases[4]['phase']='approval'
    phases[5]['phase']='verify'
    phases[6]['phase']='sync'
    phases[7]['phase']='review'
    phases.pop(8)
    phases.append(dict(phases[7],phase='approval'))
    calls=[]
    monkeypatch.setattr(ci.board,'remote',lambda host,action,data:rows if action=='read' else phases)
    monkeypatch.setattr(ci,'inspect',lambda row,*args:calls.append(row['pr']) or 'awaiting run')
    ci.main()
    assert calls==[2,3,4,5,6,8,9,10]
    status=json.loads(path.with_suffix('.status.json').read_text())
    assert status['results']['10-'+'a'*40]['next']<=status['at']+90
    def offline(*args):
        raise subprocess.CalledProcessError(1,'ssh')
    monkeypatch.setattr(ci.board,'remote',offline)
    assert not ci.past_approval('pi')
