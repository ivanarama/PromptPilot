"""Repeat only owner-authorized, byte-preserving updates on a quiet base."""
import subprocess

import pytest
from tools import team_sync as sync, team_ci as ci, team_delivery as delivery

O,F,G,H,J = [c*40 for c in 'abcde']
BASE,TREE,DIGEST='1'*40,'2'*40,'3'*64
PIN=dict(source=O,main=BASE,tree=TREE,digest=DIGEST,resync_limit=2)
ROW=dict(job=300,pr=12,revision=F,hold_event=8,sync_previous=O,sync_base=BASE)


def fixture(monkeypatch):
    status={}
    objects={}
    for i,(old,new) in enumerate(zip([O,F,G,H],[F,G,H,J])):
        base=str(i+1)*40
        tree=str(i+2)*40
        plan=dict(previous=old,base=base,origin=O,tree=tree,digest=DIGEST,hold_event=8)
        entry=dict(job=300,previous=old,base=base,sync_requested=100+i)
        if i:
            entry['document_plan']=plan
        status['12-'+old]=entry
        objects['commits/'+new]=dict(sha=new,parents=[{'sha':old},{'sha':base}],commit=dict(tree=dict(sha=tree)))
    monkeypatch.setattr(sync,'history',lambda:status)
    return status,objects


@pytest.mark.parametrize('n',[0,1,2,3,4])
def test_exact_lineage_and_bound(monkeypatch,n):
    _,objects=fixture(monkeypatch)
    heads=[O,F,G,H,J]
    row=dict(ROW,revision=heads[n],sync_previous=heads[n-1] if n else None,sync_base=str(n)*40 if n else None)
    if n>3:
        with pytest.raises(ValueError,match='limit'):
            sync.lineage(row,PIN,J,objects.__getitem__)
        return
    assert sync.lineage(row,PIN,heads[n],objects.__getitem__)==n
    if n<3:
        assert sync.lineage(row,PIN,heads[n+1],objects.__getitem__,binding=True)==n+1
    if n>=2:
        with pytest.raises(ValueError,match='limit'):
            sync.lineage(row,dict(PIN,resync_limit=0),heads[n],objects.__getitem__)


@pytest.mark.parametrize('case',['job','prior','tree','base','origin','digest','hold','receipt','parents','current','previous'])
def test_broken_links_never_authorize_a_write(monkeypatch,case):
    status,objects=fixture(monkeypatch)
    saved=status['12-'+F]
    row=dict(ROW,revision=H,sync_previous=G,sync_base='3'*40)
    if case=='job': saved['job']+=1
    if case=='prior': del status['12-'+O]
    if case in ('origin','digest','base','tree'): saved['document_plan'][case]='f'*40
    if case=='hold': saved['document_plan']['hold_event']+=1
    if case=='receipt': del saved['document_plan']
    if case=='parents': objects['commits/'+G]['parents'].reverse()
    if case=='current': row['revision']=F
    if case=='previous': row['sync_previous']=F
    with pytest.raises(ValueError):
        sync.lineage(row,PIN,H,objects.__getitem__)


@pytest.mark.parametrize('bad',[True,'2',3,0.5,None,-1])
def test_bad_budget(bad):
    with pytest.raises(ValueError):
        sync.budget(dict(resync_limit=bad))


def test_quiet_window_and_single_flight():
    state={}
    assert not sync.stable(state,F,1,500,800)
    assert not sync.stable(state,G,1,500,7600)
    assert not sync.stable(state,G,1,500,9399)
    assert sync.stable(state,G,1,500,9400)
    assert not sync.stable(state,G,1,3000,9400)
    with pytest.raises(ValueError):
        sync.stable(state,G,1,0,9400)
    saved={'12-'+O:dict(job=300,sync_requested=2000)}
    assert delivery.sync_capacity(saved,{12:ROW},lambda _:'ci',3100)
    assert not delivery.sync_capacity(saved,{12:ROW},lambda _:'ci',3100,single=True)
    assert delivery.sync_capacity(saved,{12:ROW},lambda _:'review',3100,single=True)


@pytest.mark.parametrize('state,label,blocked',[
    ('CLEAN','ship',True),('BEHIND','ship',True),('UNKNOWN','ship',True),
    ('DIRTY','ship',False),('CLEAN','hold',False),('BLOCKED','needs-decision',False)])
def test_merge_waits_for_executable_ships(state,label,blocked):
    item=dict(isDraft=False,mergeStateStatus=state,labels=dict(totalCount=1,nodes=[dict(name=label)]))
    data=dict(data=dict(repository=dict(pullRequests=dict(totalCount=1,nodes=[item]))))
    assert sync.merge_pending(lambda *args:data) is blocked
    item['labels']['totalCount']=2
    with pytest.raises(ValueError):
        sync.merge_pending(lambda *args:data)


@pytest.mark.parametrize('case',[
    'merged','changed','missing','active','closed','wrong_repo','wrong_base','partial',
    'changed_number','error','timeout','ci','approval','cooldown',
])
def test_single_slot_confirms_merged_jobs_without_releasing_active_or_unknown_work(monkeypatch,case):
    saved={f'{n}-'+O:dict(job=n,sync_requested=1000) for n in (11,12,13)}
    jobs={n:dict(job=n,revision=F,sync_previous=O) for n in (11,12,13)}
    phases={11:'verify',12:'changed',13:'verify'}
    if case in ('ci','approval'):
        phases[13]=case
    if case=='missing':
        phases.pop(13)
    if case=='cooldown':
        saved['13-'+O]['sync_requested']=9900
    queries=[]
    def gh(command,flag,query):
        assert (command,flag)==('graphql','-f')
        assert all(f'p{n}:pullRequest(number:{n})' in query for n in jobs)
        queries.append(query)
        repo={f'p{n}':dict(number=n,state='MERGED',merged=True,baseRefName='main') for n in jobs}
        repo['databaseId']=1219160058
        if case=='changed': repo['p12']['state']='OPEN'
        if case=='active': repo['p13'].update(state='OPEN',merged=False)
        if case=='closed': repo['p13'].update(state='CLOSED',merged=False)
        if case=='wrong_repo': repo['databaseId']=1
        if case=='wrong_base': repo['p13']['baseRefName']='other'
        if case=='partial': repo.pop('p13')
        if case=='changed_number': repo['p13']['number']=12
        if case=='timeout': raise subprocess.TimeoutExpired('gh',10)
        return dict(data=dict(repository=repo),errors=['partial'] if case=='error' else [])
    monkeypatch.setattr(delivery.b,'gh',gh)
    assert delivery.sync_capacity(saved,jobs,phases.get,10000,single=True)==(case in ('merged','missing'))
    assert len(queries)==(0 if case in ('ci','approval','cooldown') else 1)


def test_predicted_tree_includes_only_unchanged_diff(tmp_path):
    repo=tmp_path/'bare.git'
    repo.mkdir()
    def git(*args,data=None):
        return subprocess.check_output(['git','-c','user.name=owner','-c','user.email=test@localhost',
                                        *args],cwd=repo,input=data).strip().decode()
    git('init','--bare','-q')
    def commit(first,last,parent=None):
        content=(first+'\n'+('line\n'*12)+last+'\n').encode()
        blob=git('hash-object','-w','--stdin',data=content)
        tree=git('mktree',data=f'100644 blob {blob}\tfile.md\n'.encode())
        args=['-p',parent] if parent else []
        return git('commit-tree',tree,*args,'-m','docs')
    common=commit('first','old')
    head=commit('first','new',common)
    main=commit('new first\nextra','old',common)
    row=dict(ROW,revision=head,sync_previous=None,sync_base=None)
    pin=dict(PIN,source=head)
    plan=sync.predict(row,pin,main,repo,fetch=False)
    assert plan['tree']==git('merge-tree','--write-tree',head,main)
    with pytest.raises(ValueError):
        sync.predict(row,pin,commit('first','conflict',common),repo,fetch=False)
    with pytest.raises(ValueError):
        sync.predict(row,pin,commit('first','new',common),repo,fetch=False)


def test_live_ci_requires_a_valid_plan_even_with_same_digest(monkeypatch):
    status,objects=fixture(monkeypatch)
    files=[dict(filename=name,patch='@@ -1 +1 @@\n-old\n+new',status='modified',sha=H,
                additions=1,deletions=1) for name in ['docs/features.md','internal/query/a_test.go']]
    pin=dict(PIN,digest=ci.document_digest(files))
    status['12-'+F]['document_plan']['digest']=pin['digest']
    monkeypatch.setattr(ci,'document_pin',lambda *a:pin)
    monkeypatch.setattr(ci.board,'api',objects.__getitem__)
    pr=dict(head=dict(sha=G),changed_files=2,additions=2,deletions=2)
    row=dict(ROW,revision=G,sync_previous=F,sync_base='2'*40)
    assert ci.checked_changes(row,{},pr,files)==pin
    status['12-'+F]['document_plan']['tree']=O
    with pytest.raises(ValueError,match='tree'):
        ci.checked_changes(row,{},pr,files)
