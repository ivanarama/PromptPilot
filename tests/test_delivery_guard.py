from copy import deepcopy
import sqlite3
import pytest
from tools import pool_dispatch as dispatch, team_delivery as delivery, release_guard as release
from promptpilot import team_worker


def test_accept_feedback_bound_to_exact_head():
    db=sqlite3.connect(':memory:')
    db.execute("CREATE TABLE jobs(id,pr,revision,stage,state,repo)")
    db.execute("INSERT INTO jobs VALUES(1,42,'a','fix','submitted',?)",(dispatch.REPO,))
    p=dict(pr=True,head='a',ci='SUCCESS',draft=True,merge_state='BEHIND',labels=[])
    data=dict(mode='app',repo=dispatch.REPO,captured=10000,rows={'42':p})
    assert dispatch.project(db,data,10000)=={42:'sync'}
    db.execute("INSERT INTO team_acceptance VALUES (1,42,'a','revision','check edge case',100)")
    assert dispatch.project(db,data,10000)=={42:'revision'}
    job=dict(stage='fix',pr=42,delivery='revision',state='submitted',acceptance='check edge case')
    assert 'check edge case' in team_worker.feedback(job)
    assert 'check edge case' not in team_worker.feedback(dict(job,delivery='changed'))
    p.update(labels=['hold'])
    assert dispatch.project(db,data,10000)=={42:'hold'}
    p.update(head='b',labels=[])
    assert dispatch.project(db,data,10000)=={42:'changed'}
    db.execute("UPDATE jobs SET revision='b'")
    assert dispatch.project(db,data,10000)=={42:'sync'}


def test_correction_is_linear_and_review_is_evidenced():
    files=[dict(filename='a.go',patch='+return nil, err')]
    a=dict(outcome='revise',file='a.go',quote='+return nil, err',reason='missing error check')
    assert delivery.revision_note(a,files)
    assert not delivery.revision_note(dict(a,reason='https://example.org'),files)
    assert not delivery.revision_note(dict(a,quote='+return old, err'),files)
    before=dict(sha='a')
    rel=dict(commits=[dict(sha='b',parents=[before])],base_commit=before,merge_base_commit=before,
             total_commits=1,ahead_by=1,behind_by=0,status='ahead')
    assert delivery.correction('a','b',rel)
    for k,v in [('status','diverged'),('total_commits',2),('ahead_by',0)]:
        assert not delivery.correction('a','b',dict(rel,**{k:v}))
    rel['commits'][0]['parents'].append(dict(sha='c'))
    assert not delivery.correction('a','b',rel)


def test_retry_only_unassigned_single_job_once_even_on_timeout(monkeypatch,tmp_path):
    r=dict(id=10,head_sha='a')
    j=dict(id=11,run_id=10,run_attempt=1,name='test-windows',status='completed',conclusion='failure',
           runner_id=0,runner_name='',steps=[],labels=['windows-latest'],head_sha='a')
    def leaf(*jobs):
        return delivery.failed_leaf(dict(jobs=jobs,total_count=len(jobs)),r)
    note=dict(message='The job was not acquired by Runner of type hosted even after multiple attempts')
    assert delivery.classify_failure(leaf(j),[note],[])=='runner'
    assert not delivery.classify_failure(dict(j,runner_id=1),[note],[])
    assert not delivery.classify_failure(j,[],[])
    for jobs in [[dict(j,name='bench')],[dict(j,run_attempt=2)],[j,j],[dict(j,head_sha='b')]]:
        with pytest.raises(ValueError):
            leaf(*jobs)
    annotation=dict(annotation_level='failure',path='a.go',start_line=10)
    assert not delivery.classify_failure(j,[annotation],[])
    assert 'a.go:10' in delivery.classify_failure(j,[annotation],[dict(filename='a.go')])
    sent=[]
    def timeout(cmd,**kw):
        sent.append(cmd)
        raise TimeoutError
    monkeypatch.setattr(delivery,'ROOT',tmp_path)
    monkeypatch.setattr(delivery.subprocess,'run',timeout)
    with pytest.raises(TimeoutError):
        delivery.retry_once(j,'a')
    assert delivery.retry_once(j,'a')=='retry already requested'
    assert len(sent)==1 and sent[0][-1].endswith('/jobs/11/rerun')


def test_post_approval_feedback_never_retries_or_combines_attempts(monkeypatch):
    sha='a'*40
    row=dict(revision=sha,pr=42)
    run=dict(id=5,run_attempt=2,head_sha=sha)
    job=dict(id=11,head_sha=sha,run_id=5,run_attempt=2,status='completed',conclusion='failure',
             name='lint',runner_id=0,runner_name='',steps=[],labels=['ubuntu-latest'])
    first=dict(id=5,run_attempt=1,conclusion='action_required')
    files=[dict(filename='internal/query/query.go')]
    pr=dict(updated_at='now',head=dict(ref='branch'),base=dict(sha='b'*40))
    notes=[dict(message='The job was not acquired by Runner of type hosted even after multiple attempts')]
    def api(path):
        if path.startswith('actions/workflows/'):
            return dict(total_count=1,workflow_runs=[run])
        return {'pulls/42':pr,'actions/runs/5':run,'actions/runs/5/attempts/1':first,
                'actions/runs/5/attempts/2/jobs?per_page=100':dict(total_count=1,jobs=[job]),
                'check-runs/11/annotations?per_page=100':notes}[path]
    def validate(*args,failed,approval):
        assert failed and approval==first
    monkeypatch.setattr(delivery.b,'api',api)
    monkeypatch.setattr(delivery.b,'gh',lambda path:dict(login='ivanarama'))
    monkeypatch.setattr(delivery,'inspect',lambda *args:({},files))
    monkeypatch.setattr(delivery.ci,'check_run',validate)
    monkeypatch.setattr(delivery.ci,'check_workflows',lambda *args:None)
    monkeypatch.setattr(delivery,'retry_once',lambda *_:pytest.fail("unexpected rerun"))
    changes=[]
    def diagnose():
        return delivery.diagnose(row,{},lambda action,data:changes.append((action,data)) or True,
                                 lambda:row,True)
    assert diagnose()=='CI needs inspection' and not changes
    notes[:]=[dict(annotation_level='failure',path=files[0]['filename'],start_line=99)]
    job['run_attempt']=1
    with pytest.raises(ValueError):
        diagnose()
    job['run_attempt']=2
    assert diagnose()=='revision'
    assert len(changes)==1 and changes[0][1]['decision']=='ci_fix'
    assert 'query.go:99' in changes[0][1]['note']


def test_external_disposition_is_per_head_and_never_accepts():
    db=sqlite3.connect(':memory:')
    db.execute("CREATE TABLE jobs(id,pr,revision,stage,state,repo)")
    db.execute("INSERT INTO jobs VALUES(1,42,'a','fix','submitted',?)",(dispatch.REPO,))
    p=dict(pr=True,head='a',ci='SUCCESS',draft=True,merge_state='BEHIND',labels=[])
    data=dict(mode='app',repo=dispatch.REPO,captured=100,rows={'42':p})
    for fields,phase in [({},'sync'),({'ci':'FAILURE'},'failure'),({'ci':'PENDING'},'ci'),
                         ({'review':'CHANGES_REQUESTED'},'revision'),({'ci':None},'approval'),
                         ({'merge_state':'DIRTY'},'conflict'),({'head':'b'},'changed'),
                         ({'labels':['hold']},'hold'),({'draft':False},'review')]:
        data['rows']['42']=dict(p,**fields)
        assert dispatch.project(db,data,101)=={42:phase}
    assert dispatch.project(db,data,1600)=={}
    assert db.execute('SELECT state FROM jobs').fetchone()==('submitted',)
    assert 'Checks' in team_worker.feedback(dict(pr=42,stage='fix',state='submitted',delivery='failure'))


def test_live_dashboard_groups_only_matching_current_assignment(tmp_path):
    from promptpilot import pool_flow, pool_team
    path=tmp_path/'team.sqlite'
    pool_team.Team(path)
    with sqlite3.connect(path) as db:
        db.execute("""INSERT INTO jobs(id,repo,stage,number,state,pr,revision,finished)
                      VALUES(2,?,'fix',1,'submitted',42,'head',9950)""",(dispatch.REPO,))
        db.execute("INSERT INTO team_delivery VALUES (2,42,'head','failure',9990)")
    grouped=pool_flow.external(path,dispatch.REPO,10000)
    assert grouped==dict(outcomes={'fix':1},slots=0,groups={'failure':[42]})
    assert not pool_flow.external(path,'example/other',10000)['groups']
    assert pool_flow.external(path,dispatch.REPO,12000)['groups']=={'unknown':[42]}
    with sqlite3.connect(path) as db:
        db.execute("UPDATE jobs SET revision='other'")
    assert pool_flow.external(path,dispatch.REPO,10000)['groups']=={'unknown':[42]}


def test_attention_is_time_limited_and_cannot_hide_new_ci_or_revision(monkeypatch):
    db=sqlite3.connect(':memory:')
    db.execute("CREATE TABLE jobs(id,pr,revision,stage,state,repo)")
    db.execute("INSERT INTO jobs VALUES(1,42,'a','fix','submitted',?)",(dispatch.REPO,))
    p=dict(pr=True,head='a',ci='SUCCESS',draft=True,merge_state='BEHIND',labels=[])
    data=dict(mode='app',repo=dispatch.REPO,captured=100,rows={'42':p})
    monkeypatch.setattr(dispatch.board.time,'time',lambda:101)
    assert dispatch.project(db,data,101)=={42:'sync'}
    def attention(rev):
        return dispatch.board.transact(db,dispatch.REPO,'attention',dict(job=1,pr=42,revision=rev,phase='sync'))
    assert not attention('b')
    assert attention('a')
    assert dispatch.project(db,data,102)=={42:'owner'}
    p['ci']='FAILURE'
    assert dispatch.project(db,data,103)=={42:'failure'}
    p['ci']='SUCCESS'
    assert dispatch.project(db,dict(data,captured=4000),4001)=={42:'sync'}


def test_required_checks_are_exact():
    checks=[dict(name=n,head_sha='a',app=dict(id=15368,slug='github-actions'),status='completed',
                 conclusion='success') for n in delivery.REQUIRED]
    run=dict(check_runs=checks,total_count=len(checks))
    assert delivery.green(run,'a')
    assert not delivery.green(run,'b')
    for field,value in [('app',{'id':1}),('status','queued'),('conclusion','failure')]:
        changed=deepcopy(run)
        changed['check_runs'][0][field]=value
        assert not delivery.green(changed,'a')
    assert not delivery.green(dict(run,total_count=len(checks)+1),'a')
    assert not delivery.green(dict(run,check_runs=checks+[checks[0]],total_count=len(checks)+1),'a')


def test_sync_requires_divergence_against_live_main(monkeypatch):
    relation=dict(base_commit={'sha':'main'},ahead_by=1,behind_by=14,status='diverged')
    pr=dict(base={'sha':'old'},mergeable_state='behind')
    monkeypatch.setattr(delivery.b,'api',lambda path:relation if path=='compare/main...head?per_page=1' else {})
    assert delivery.sync_required(pr,'main','head')
    relation.update(behind_by=0,status='ahead')
    with pytest.raises(ValueError):
        delivery.sync_required(pr,'main','head')
    pr.update(mergeable_state='clean')
    with pytest.raises(ValueError):
        delivery.sync_required(pr,'main','head')
    pr['base']['sha']='main'
    assert not delivery.sync_required(pr,'main','head')


@pytest.mark.skipif(delivery.os.name!='nt',reason='Windows owner timer')
def test_windows_audit_waits_for_pool_resume_threshold(monkeypatch):
    import ctypes
    def probe(ptr):
        status=ptr._obj
        assert status.length==64
        status.total=16*1024**3
        status.free=2500*1024**2
        return 1
    monkeypatch.setattr(ctypes.windll.kernel32,'GlobalMemoryStatusEx',probe)
    assert delivery.audit_memory(False)
    assert not delivery.audit_memory(True)
    monkeypatch.setattr(ctypes.windll.kernel32,'GlobalMemoryStatusEx',lambda _:0)
    assert not delivery.audit_memory(False)


def test_delayed_ci_bounds_new_syncs_but_not_permanently():
    jobs={1:dict(job=10),2:dict(job=20)}
    saved={'1-old':dict(job=10,sync_requested=1000),'2-old':dict(job=20,sync_requested=2000)}
    phase={1:'ci',2:'approval'}
    assert not delivery.sync_capacity(saved,jobs,phase.get,3500)
    phase[2]='audit'
    assert delivery.sync_capacity(saved,jobs,phase.get,3500)
    assert not delivery.sync_capacity(saved,jobs,phase.get,2500)
    phase.pop(2)
    assert not delivery.sync_capacity(saved,jobs,phase.get,3500)
    assert delivery.sync_capacity(saved,jobs,phase.get,9000)


def test_independent_decision_requires_verifiable_added_line():
    files=[dict(filename='main.go',patch='+func TestExportFile(t *testing.T) {')]
    answer=dict(file='main.go',outcome='ready',reason='tested',quote=files[0]['patch'])
    assert delivery.supported(answer,files)
    assert not delivery.supported(dict(answer,quote='+invented'),files)
    assert not delivery.supported(dict(answer,outcome='manual'),files)
    c=dict(sha='c',parents=[dict(sha='a'),dict(sha='b')])
    assert delivery.verify_parents(c,'c','a','b')
    assert not delivery.verify_parents(c,'c','b','a')


def test_detects_unassigned_macos_only_with_github_evidence(monkeypatch):
    jobs=[dict(name=n,conclusion='success') for n in release.BUILDS|{release.GATE}]
    jobs.extend(dict(name=n,conclusion='skipped') for n in ('Dev Pre-Release','Create GitHub Release'))
    job=next(j for j in jobs if j['name']=='Build darwin/amd64')
    job.update(id=42,run_id=7,run_attempt=1,conclusion='cancelled',labels=['macos-latest'],
               runner_name='',runner_id=0,steps=[])
    notes=[dict(message='The job was not acquired by Runner of type hosted even after multiple attempts')]
    def api(path):
        assert path=='check-runs/42/annotations'
        return notes
    monkeypatch.setattr(release,'api',api)
    assert not release.macos_capacity(jobs,7)
    notes.append(dict(message='Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times.'))
    assert release.macos_capacity(jobs,7)
    assert not release.macos_capacity(jobs,8)
    for change in (dict(steps=[{}]),dict(runner_id=1),dict(run_attempt=2),dict(conclusion='failure')):
        assert not release.macos_capacity([dict(j,**change) if j is job else j for j in jobs],7)
    assert not release.macos_capacity(jobs+[job],7)
    jobs[-1]['conclusion']='success'
    assert not release.macos_capacity(jobs,7)


def test_capacity_retry_checks_pin_tag_attempt_and_commit_again(tmp_path,monkeypatch):
    sha='a'*40
    run=dict(id=7,status='completed',conclusion='failure',run_attempt=1,run_number=1782)
    ci=dict(status='completed',conclusion='success')
    monkeypatch.setattr(release,'current',lambda s,w: run if w==release.RELEASE else ci)
    monkeypatch.setattr(release,'gh',lambda path:{'login':'ivanarama'})
    jobs=[dict(name=n,conclusion='success') for n in release.BUILDS|{release.GATE}]
    jobs.extend(dict(name=n,conclusion='skipped') for n in ('Dev Pre-Release','Create GitHub Release'))
    for i,job in enumerate(jobs):
        if job['name'].startswith('Build darwin/'):
            job.update(id=40+i,run_id=7,run_attempt=1,conclusion='cancelled',
                       labels=['macos-latest'],runner_name='',runner_id=0,steps=[])
    replies={'commits/main':dict(sha=sha),'actions/runs/7/jobs?per_page=100':dict(total_count=len(jobs),jobs=jobs),
             'contents/.github/workflows/release.yml?ref='+sha:dict(sha=release.WORKFLOW),
             'git/matching-refs/tags/build-1782':[]}
    writes=[]
    heads=[]
    def api(path,*args):
        if args:
            writes.append((path,args))
            return {}
        if path=='commits/main' and heads:
            return {'sha':heads.pop(0)}
        if path.startswith('check-runs/'):
            return [dict(message='The job was not acquired by Runner of type hosted even after multiple attempts'),
                    dict(message='Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times.')]
        return replies[path]
    monkeypatch.setattr(release,'api',api)
    assert release.check(tmp_path)['state']=='retry'
    workflow=replies['contents/.github/workflows/release.yml?ref='+sha]
    workflow['sha']='78d96e2e94fdeb7ba478ad981e88a791ede984a7'
    assert release.check(tmp_path,True)['state']=='inspect'
    gate=next(j for j in jobs if j['name']==release.GATE)
    gate['conclusion']='failure'
    assert release.check(tmp_path)['state']=='retry'
    workflow['sha']='0'*40
    assert release.check(tmp_path,True)['state']=='workflow_changed'
    assert not writes and not list(tmp_path.glob('*.intent'))
    workflow['sha']=release.WORKFLOW
    gate['conclusion']='success'
    ci['conclusion']='failure'
    assert release.check(tmp_path,True)['state']=='ci_failed'
    ci['conclusion']='success'
    replies['git/matching-refs/tags/build-1782']=['existing']
    assert release.check(tmp_path,True)['state']=='tag_exists'
    replies['git/matching-refs/tags/build-1782']=[]
    monkeypatch.setattr(release,'WORKFLOW','other')
    assert release.check(tmp_path,True)['state']=='workflow_changed'
    monkeypatch.setattr(release,'WORKFLOW',replies['contents/.github/workflows/release.yml?ref='+sha]['sha'])
    heads.extend([sha,'b'*40])
    with pytest.raises(ValueError,match='changed'):
        release.check(tmp_path,True)
    assert not list(tmp_path.glob('*.intent'))
    assert not writes
    assert release.check(tmp_path,True)['state']=='requested'
    assert release.check(tmp_path,True)['state']=='verify_previous_request'
    run['run_attempt']=2
    assert release.check(tmp_path,True)['state']=='inspect'
    assert writes==[('actions/runs/7/rerun',('-X','POST'))]


def test_publishing_never_repeats_partial_build_or_wrong_run(tmp_path,monkeypatch):
    names={**{n:'success' for n in release.BUILDS},release.GATE:'failure',
           'Dev Pre-Release':'skipped','Create GitHub Release':'skipped'}
    def ok(**changes):
        return release.recoverable([dict(name=n,conclusion=v) for n,v in dict(names,**changes).items()])
    assert ok() and ok(**{'Build darwin/arm64':'cancelled'})
    assert not ok(**{'Build linux/amd64':'failure'})
    assert not ok(**{'Dev Pre-Release':'failure'})
    assert not ok(**{'Create GitHub Release':'success'})
    writes=[]
    monkeypatch.setattr(release,'decide',lambda sha:('retry',{'id':7}))
    monkeypatch.setattr(release,'gh',lambda path:{'login':'ivanarama'})
    def api(path,*args):
        if args:
            writes.append((path,args))
        return dict(sha='a'*40)
    monkeypatch.setattr(release,'api',api)
    assert release.check(tmp_path)['state']=='retry' and not writes
    assert release.check(tmp_path,True)['state']=='requested'
    assert release.check(tmp_path,True)['state']=='verify_previous_request'
    assert writes==[('actions/runs/7/rerun',('-X','POST'))]
