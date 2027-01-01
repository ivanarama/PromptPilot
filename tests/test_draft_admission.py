"""Owner draft admission never infers delivery rights from local advice."""
import base64
import json

import pytest

from tools import team_delivery as d

SHA='a'*40
MAIN='b'*40
PREV='c'*40
FILE='internal/query/parse_test.go'
ADD='+func TestParsePublicInput(t *testing.T) {'
FILES=[dict(status='added',filename=FILE,patch=ADD,additions=1,deletions=0)]
ROW=dict(pr=41,revision=SHA,job=10,number=7,member=6,hold_event=23,held_stamp='now')
ISSUE=dict(body='test',updated_at='now',state='open',assignees=[],
           labels=[dict(name=i) for i in ('hold','ready-fix','bug')])
PR=dict(state='open',draft=True,head=dict(sha=SHA,ref='fix/7'),base=dict(sha=MAIN),body='Fixes #7',
        updated_at='date',mergeable=True,mergeable_state='behind',changed_files=1,node_id='pr')


@pytest.fixture
def runner(monkeypatch):
    entry={}
    writes=[]
    calls=[]
    pr=dict(PR)
    answer=dict(outcome='ready',quote=ADD,reason='Проверено',file=FILE)
    def api(path,*args):
        if args:
            writes.append((path,args))
            return {}
        return {'pulls/41':pr,'commits/main':dict(sha=MAIN),'pulls/41/reviews?per_page=100':[],
                'git/matching-refs/heads/fix/7':[],
                f'contents/{d.ci.WORKFLOW}?ref={MAIN}':dict(sha=d.ci.WORKFLOW_BLOB)}[path]
    def gh(path,*args):
        if path.startswith('search/issues'):
            return dict(incomplete_results=False,total_count=1,items=[dict(number=41)])
        if path=='user':
            return dict(login='ivanarama')
        if path=='graphql':
            writes.append((path,args))
            return dict(data=dict(markPullRequestReadyForReview=dict(
                pullRequest=dict(number=41,headRefOid=SHA,isDraft=False))))
        pytest.fail(path)
    monkeypatch.setattr(d.b,'api',api)
    monkeypatch.setattr(d.b,'gh',gh)
    monkeypatch.setattr(d,'inspect',lambda *a,**kw:(dict(ISSUE),FILES))
    monkeypatch.setattr(d,'sync_required',lambda p,*a:p['mergeable_state']=='behind')
    monkeypatch.setattr(d,'verdict',lambda payload:calls.append(payload) or dict(answer))
    monkeypatch.setattr(d,'audit_memory',lambda _:True)
    def run(row=ROW,apply=True,capacity=True):
        return d.operate(row,{},lambda a,x:writes.append((a,x)) or True,lambda:row,
                         lambda:None,entry,apply,capacity=lambda:capacity)
    return run,entry,writes,calls,answer,pr


def test_reject_before_updating_branch(runner):
    run,entry,writes,calls,answer,_=runner
    answer['outcome']='revise'
    assert run()=='revision'
    assert len(calls)==1 and [w[0] for w in writes]==['acceptance']
    assert writes[0][1]['decision']=='revision' and 'sync_requested' not in entry


def test_behind_never_updates_on_uncertain_verdict(runner):
    run,_,writes,_,answer,_=runner
    answer['outcome']='manual'
    with pytest.raises(ValueError,match='independent review'):
        run()
    assert not writes


def test_first_update_checks_live_capacity_even_for_stale_phase(runner):
    run,entry,writes,calls,_,_=runner
    assert run(apply=False)=='eligible_sync' and not calls
    assert run(capacity=False)=='sync_capacity'
    assert not writes and 'sync_requested' not in entry
    assert run()=='sync_requested'
    assert len(calls)==1 and writes==[('pulls/41/update-branch',('-X','PUT','-f','expected_head_sha='+SHA))]
    assert run()=='verify_previous_request' and len(writes)==1


def test_invalidated_review_cannot_trigger_a_write(runner):
    run,_,writes,_,_,pr=runner
    assert run(capacity=False)=='sync_capacity'
    pr['body']='different instructions'
    with pytest.raises(ValueError,match='stale audit'):
        run()
    assert not writes


def test_ready_only_when_current_and_independently_verified(runner):
    run,_,writes,calls,_,pr=runner
    pr['mergeable_state']='clean'
    assert run()=='ready'
    assert len(calls)==1 and [w[0] for w in writes]==['graphql']


def test_repeated_sync_waits_and_uses_only_a_same_job_receipt(runner):
    run,e,writes,_,_,_=runner
    row=dict(ROW,sync_previous=PREV)
    assert run(row)=='wait_stable_main'
    assert e['quiet_main']==MAIN and not writes
    old={f'41-{PREV}':dict(job=row['job'],sync_requested=3000)}
    assert d.sync_time(old,row)==3000 and d.sync_time(old,dict(row,job=12))==0
    assert d.resync_wait(row,e,MAIN,5000,3000)==5200
    assert d.resync_wait(row,e,MAIN,10200,3000)==0
    assert d.resync_wait(row,e,'d'*40,10201,3000)==1800
    assert d.resync_wait(row,e,'d'*40,12000,3000)==1
    assert d.resync_wait(row,e,'d'*40,12001,3000)==0
    assert d.resync_wait(ROW,{},MAIN,100,99)==0


def test_local_report_never_becomes_an_audit_or_a_github_action(runner):
    _,entry,writes,calls,_,_=runner
    row=dict(ROW,acceptance='owner')
    trusted=dict(owner_report=True)
    assert d.owner_report(row,trusted,None,None,entry,False)=='eligible_report'
    assert not calls and not writes
    assert d.owner_report(row,trusted,lambda:row,lambda:None,entry,True)=='reported'
    assert len(calls)==1 and not writes and 'audit' not in entry
    assert entry['advice']['head']==SHA
    for changed in [dict(row,job=9),dict(row,revision=PREV)]:
        text=d.report_text({41:changed},lambda _:'owner',{f'41-{SHA}':entry},10000)
        assert 'Проверено' not in text
    text=d.report_text({41:row},lambda _:'owner',{f'41-{SHA}':entry},10000)
    assert 'Проверено' in text and ADD not in text
    with pytest.raises(ValueError,match='already attempted'):
        d.owner_report(row,trusted,lambda:row,lambda:None,entry,True)


def test_retry_only_completed_unverified_remote_report_once(runner,monkeypatch):
    _,entry,writes,calls,_,_=runner
    row=dict(ROW,acceptance='owner')
    t=dict(owner_report=True,retry_unverified=True,remote_reports_only=True,remote_interval=300)
    entry.update(advice_started=10,advice_job=row['job'],advice_state='unverified advice',advice_next=10000)
    old=entry.copy()
    def due(e=entry,policy=t,now=10000):
        return d.report_due(row,policy,'owner',e,{'same':e},now)
    assert due() and not due(now=9999)
    for k in t:
        if k!='remote_interval':
            assert not due(policy=dict(t,**{k:False}))
    for delta in [dict(advice_job=11),dict(advice_state='TimeoutExpired'),dict(advice_state='retry started'),
                  dict(confirmation={}),dict(advice={}),dict(followup_state='reviewers disagree'),
                  dict(ready_requested=1),dict(sync_requested=2)]:
        assert not due(dict(entry,**delta))
    monkeypatch.setattr(d,'audit_target',lambda held:'local')
    assert d.owner_report(row,t,None,None,entry,True)=='memory_wait'
    assert entry==old and not calls
    monkeypatch.setattr(d,'audit_target',lambda held:'mac')
    saved=[]
    def verdict(payload,host):
        assert host=='mac' and saved[-1]['prior_advice']==old
        assert not due(saved[-1],now=10**10)
        return dict(outcome='ready',file=FILE,quote='invalid',reason='test')
    monkeypatch.setattr(d,'verdict',verdict)
    with pytest.raises(ValueError,match='unverified advice'):
        d.owner_report(row,t,lambda:row,lambda:saved.append(entry.copy()),entry,True)
    entry['advice_state']='unverified advice'
    assert not due(now=10**10) and not writes and 'advice' not in entry
    with pytest.raises(ValueError,match='already attempted'):
        d.owner_report(row,t,lambda:row,None,entry,True)


def test_read_only_report_limits_and_assignment_change(runner):
    _,entry,writes,calls,_,_=runner
    row=dict(ROW,acceptance='owner')
    t=dict(owner_report=True)
    assert not d.report_due(row,{},'owner',entry,{},10000)
    assert not d.report_due(ROW,t,'owner',entry,{},10000)
    assert not d.report_due(row,t,'ci',entry,{},10000)
    assert not d.report_due(row,t,'owner',entry,{'a':dict(advice_started=9900)},10000)
    assert d.report_due(row,t,'owner',entry,{'a':dict(advice_started=9100)},10000)
    versions=iter([row,dict(row,job=999)])
    with pytest.raises(ValueError,match='report target changed'):
        d.owner_report(row,t,lambda:next(versions),lambda:None,entry,True)
    assert len(calls)==1 and 'advice' not in entry and not writes


@pytest.mark.parametrize('mode', ['revision','ready','sync','different_line','different_file','manual',
                                  'disagree','stale','replacement','too_long','unsafe','no_opt_in',
                                  'remote_only','manual_hold','missing_proof','capacity','dry'])
def test_blind_followup_never_uses_advice_as_authority(runner,mode):
    _,entry,writes,calls,answer,pr=runner
    kind='ready' if mode in ('ready','sync','capacity') else 'revise'
    if mode=='ready':
        pr['mergeable_state']='clean'
    row=dict(ROW,acceptance='owner')
    trusted=dict(owner_report=True,technical_followup=mode!='no_opt_in',remote_reports_only=mode=='remote_only')
    advice=dict(answer,outcome=kind,head=SHA,base=PREV,updated='date',reason='First reviewer only')
    entry.update(advice=advice,advice_job=row['job'],advice_state='reported',state='independent review',
                 audit=dict(outcome='manual'))
    answer.update(outcome=kind)
    if mode=='different_line':
        advice['quote']='+another line of code'
    if mode=='different_file':
        advice['file']='other.go'
    if mode=='manual':
        answer['outcome']='manual'
    if mode=='disagree':
        answer['outcome']='ready'
    if mode=='too_long':
        answer['reason']='test '*100
    if mode=='unsafe':
        answer['reason']='https://invalid.example'
    if mode=='stale':
        advice['updated']='old'
    if mode=='manual_hold':
        entry['state']='manual inspection'
    if mode=='missing_proof':
        entry['advice_job']=123
    versions=iter([row,dict(row,job=20) if mode=='replacement' else row])
    def check():
        return d.operate(row,trusted,lambda a,x:writes.append((a,x)) or True,lambda:next(versions),
                         lambda:None,entry,mode!='dry',capacity=lambda:mode!='capacity',followup=True)
    if mode in ('revision','ready','sync'):
        assert check()==('sync_requested' if mode=='sync' else mode)
        assert len(calls)==1 and 'First reviewer only' not in json.dumps(calls)
        assert entry['audit']==dict(outcome='manual')
        assert [w[0] for w in writes]==[{'revision':'confirmed_revision','ready':'graphql',
                                          'sync':'pulls/41/update-branch'}[mode]]
        if mode=='revision':
            assert writes[0][1]['note']==FILE+' — Проверено'
        return
    if mode in ('dry','capacity','remote_only'):
        assert check()=={'dry':'eligible_confirmation','capacity':'sync_capacity',
                         'remote_only':'memory_wait'}[mode]
        if mode!='capacity':
            assert not calls
    else:
        with pytest.raises(ValueError):
            check()
    assert not writes


@pytest.mark.parametrize('mode',['confirm','disagree','current','no_pin','again'])
def test_documented_followup_is_one_blind_sync_only(runner,mode):
    _,entry,writes,calls,answer,pr=runner
    row=dict(ROW,login='alice',acceptance='owner')
    pin=dict(job=10,member=6,number=7,hold_event=23,user=20,fork=30,source=SHA,digest='1'*64)
    trusted=dict(member=6,login='alice',user=20,fork=30,owner_report=True,technical_followup=True,
                 documented_sync={} if mode=='no_pin' else {'41':pin})
    entry.update(advice=dict(answer,head=SHA,updated='date',reason='Hidden prior findings'),
                 advice_job=10,advice_state='reported',state='path or binary')
    if mode=='current': pr['mergeable_state']='clean'
    if mode=='disagree': answer['outcome']='manual'
    if mode=='again':
        row.update(sync_previous=SHA,revision=PREV,acceptance=None)
        pr.update(head=dict(sha=PREV,ref='fix/7'))
    def run():
        return d.operate(row,trusted,None,lambda:row,lambda:None,entry,True,capacity=lambda:True,
                         followup=mode!='again')
    if mode=='confirm':
        assert run()=='sync_requested'
        assert writes==[('pulls/41/update-branch',('-X','PUT','-f','expected_head_sha='+SHA))]
        assert len(calls)==1 and 'Hidden prior findings' not in str(calls[0])
        assert not d.followup_kind(row,trusted,entry)
    else:
        with pytest.raises(ValueError,match={'again':'documented sync limit','current':'initial sync only',
                                            'disagree':'reviewers disagree','no_pin':'stale nomination'}[mode]):
            run()
        assert not writes


def test_followup_budget_and_no_retries_after_partial_review():
    t=dict(owner_report=True,technical_followup=True)
    r=dict(ROW,acceptance='owner')
    e=dict(advice=dict(head=SHA,updated='date',outcome='revise'),advice_job=r['job'],
           advice_state='reported',state='path or binary')
    def due(**kw):
        return d.followup_due(r,t,'owner',e,kw,10000)
    assert due()
    assert not due(other=dict(advice_started=9900))
    assert not due(other=dict(confirmation=dict(audit_started=9900)))
    assert not due(other=dict(advice_started=9500))
    t.update(remote_reports_only=True,remote_interval=300)
    assert due(other=dict(advice_started=9500))
    e['confirmation']=dict(audit_started=9600)
    assert not due()
    e['confirmation']['audit']=dict(outcome='revise')
    assert due()
    e['followup_done']=True
    assert not due()


def test_changed_main_cannot_reuse_a_confirmation_or_loop(runner,monkeypatch):
    _,entry,writes,calls,answer,pr=runner
    row=dict(ROW,acceptance='owner',sync_previous=PREV)
    t=dict(owner_report=True,technical_followup=True)
    entry.update(advice=dict(answer,head=SHA,base=MAIN,updated='date'),
                 advice_job=ROW['job'],advice_state='reported',state='independent review')
    clock=[10000]
    monkeypatch.setattr(d.time,'time',lambda:clock[0])
    def run(capacity=False):
        state=d.operate(row,t,None,lambda:row,lambda:None,entry,True,
                        capacity=lambda:capacity,followup=True)
        entry['followup_state']=state
        return state
    assert run()=='wait_stable_main'
    assert len(calls)==1
    # The same patch now targets a different upstream revision.
    read=d.b.api
    main=['d'*40]
    def upstream(path,*args):
        if path=='commits/main':
            return dict(sha=main[0])
        if path==f'contents/{d.ci.WORKFLOW}?ref={main[0]}':
            return dict(sha=d.ci.WORKFLOW_BLOB)
        return read(path,*args)
    monkeypatch.setattr(d.b,'api',upstream)
    clock[0]+=1900
    assert run()=='wait_stable_main'
    assert entry['quiet_main']==main[0] and 'confirmation' in entry
    clock[0]+=1900
    assert run()=='wait_stable_main'
    assert 'confirmation' not in entry and entry['superseded_confirmation']['base']==MAIN
    assert len(calls)==1 and not writes
    assert run()=='sync_capacity'
    assert len(calls)==2 and not writes
    main[0]='e'*40
    with pytest.raises(ValueError,match='stale confirmation'):
        run(True)
    assert len(calls)==2 and not writes


def test_authorized_stale_confirmation_waits_for_capacity_and_revalidates_once(runner,monkeypatch):
    _,entry,writes,calls,answer,pr=runner
    row=dict(ROW,login='alice',acceptance='owner')
    pin=dict(job=10,member=6,number=7,hold_event=23,user=20,fork=30,source=SHA,digest='1'*64,
             resync_limit=0)
    t=dict(member=6,login='alice',user=20,fork=30,owner_report=True,technical_followup=True,
           documented_sync={'41':pin})
    entry.update(advice=dict(answer,head=SHA,updated='date',reason='advice'),
                 advice_job=10,advice_state='reported',state='path or binary')
    monkeypatch.setattr(d,'check_draft',lambda *a:None)
    monkeypatch.setattr(d.sync,'lineage',lambda *a:0)
    plan=dict(tree='e'*40)
    monkeypatch.setattr(d.sync,'predict',lambda *a:plan)
    block=[False]
    monkeypatch.setattr(d.sync,'merge_pending',lambda gh:block[0])
    clock=[10000]
    monkeypatch.setattr(d.time,'time',lambda:clock[0])
    def run(capacity=True):
        return d.operate(row,t,None,lambda:row,lambda:None,entry,True,
                         capacity=lambda:capacity,followup=True)
    assert run()=='wait_stable_main'
    clock[0]+=1800
    assert run(False)=='sync_capacity'
    block[0]=True
    assert run()=='wait_merge'
    assert not calls and not writes
    block[0]=False
    slots=iter((True,False))
    assert d.operate(row,t,None,lambda:row,lambda:None,entry,True,
                     capacity=lambda:next(slots),followup=True)=='sync_capacity'
    entry['confirmation']['base']=PREV
    entry.update(followup_state='stale confirmation',followup_done=True)
    assert d.followup_due(row,t,'owner',entry,{},clock[0])
    assert not d.followup_due(row,dict(t,documented_sync={}), 'owner',entry,{},clock[0])
    assert run()=='fresh_review'
    assert entry['retired_checks'][0]['base']==PREV and len(calls)==1 and not writes
    assert run()=='sync_requested'
    assert len(calls)==2 and entry['document_plan']==plan
    assert writes==[('pulls/41/update-branch',('-X','PUT','-f','expected_head_sha='+SHA))]
    assert not d.followup_due(row,t,'owner',entry,{},clock[0])


def test_feedback_only_changes_never_expand_ci_and_require_complete_files(monkeypatch):
    files=[dict(FILES[0],filename='internal/configfmt/yaml_test.go')]
    monkeypatch.setattr(d,'check_draft',lambda *a:None)
    monkeypatch.setattr(d.b,'event',lambda _:{'id':23,'event':'labeled','actor':{'login':'ivanarama'}})
    monkeypatch.setattr(d.b,'api',lambda path: ISSUE if path=='issues/7' else files)
    assert d.inspect(ROW,{},PR,SHA,False,feedback_only=True)[1]==files
    with pytest.raises(ValueError):
        d.inspect(ROW,{},PR,SHA,False)
    for override in [dict(filename='internal/auth/users_test.go'),dict(filename='tools/ci/main_test.go'),
                     dict(additions=2),dict(previous_filename='rename.go'),dict(status='removed')]:
        files[0]=dict(FILES[0],**override)
        with pytest.raises(ValueError):
            d.inspect(ROW,{},PR,SHA,False,feedback_only=True)


@pytest.mark.parametrize('case',['ok','rewrite','switched','changed_patch','disabled'])
def test_confirmed_revision_uses_receipt_only_on_same_linear_assignment(case,monkeypatch):
    row=dict(ROW,acceptance='revision')
    entry=dict(followup_state='revision',advice_job=ROW['job'])
    pr=dict(PR,head=dict(sha=PREV,ref='fix/7'))
    branch=dict(status='ahead',behind_by=0,ahead_by=1,total_commits=1,base_commit=dict(sha=SHA),
                merge_base_commit=dict(sha=SHA),commits=[dict(sha=PREV,parents=[dict(sha=SHA)])])
    if case=='rewrite':
        branch['commits'][0]['parents']=[dict(sha=MAIN)]
    files=[dict(FILES[0],filename='internal/ui/static/ref_picker_test.js')]
    reads=iter([files,[dict(files[0],patch='+changed')] if case=='changed_patch' else files])
    def api(path):
        if path=='pulls/41':
            return pr
        if path==f'compare/{SHA}...{PREV}?per_page=21':
            return branch
        if path=='issues/7':
            return ISSUE
        assert path=='pulls/41/files?per_page=100'
        return next(reads)
    monkeypatch.setattr(d.b,'api',api)
    monkeypatch.setattr(d.b,'event',lambda _:{'id':23,'event':'labeled','actor':{'login':'ivanarama'}})
    monkeypatch.setattr(d,'check_draft',lambda *a:None)
    writes=[]
    def run():
        return d.operate(row,dict(technical_followup=case!='disabled'),
                         lambda a,x:writes.append((a,x)) or True,
                         lambda:dict(row,job=90) if case=='switched' else row,
                         lambda:None,entry,True,capacity=lambda:True)
    if case=='ok':
        assert run()=='rebound'
        assert writes==[('reply_head',dict(row,updated_head=PREV,base=MAIN))]
    else:
        with pytest.raises(ValueError):
            run()
        assert not writes


@pytest.mark.parametrize('case',['ok','cli','disabled','more_commits','mixed','truncated','renamed',
                                 'wrong_blob','tool','no_tests','unauthorized','binary','changed','instructions'])
def test_docs_only_reply_rebinds_but_cannot_approve_or_publish(case,monkeypatch):
    row=dict(ROW,acceptance='ci_fix')
    text=dict(status='modified',patch='@@ -1 +1 @@\n-old\n+updated',additions=1,deletions=1,sha='d'*40)
    doc=dict(text,filename='docs/dsl-reference.md')
    if case=='cli':
        row['acceptance']='revision'
        doc['filename']='docs/CLI.md'
    if case=='instructions':
        doc['filename']='docs/AGENTS.md'
    files=[dict(text,filename=f) for f in ('README.md','QUICKSTART.md','internal/dsl/langref/methods.go',
                                            'internal/ui/testrun_test.go')]+[doc]
    pr=dict(PR,changed_files=len(files),head=dict(sha=PREV,ref='fix/7'))
    change=dict(doc)
    branch=dict(status='ahead',behind_by=0,ahead_by=1,total_commits=1,base_commit=dict(sha=SHA),
                merge_base_commit=dict(sha=SHA),commits=[dict(sha=PREV,parents=[dict(sha=SHA)])],
                files=[change])
    if case=='more_commits':
        branch.update(ahead_by=2,total_commits=2,commits=[
            dict(sha=MAIN,parents=[dict(sha=SHA)]),dict(sha=PREV,parents=[dict(sha=MAIN)])])
    if case=='mixed':
        branch['files'].append(files[2])
    if case=='truncated':
        change['additions']=2
    if case=='renamed':
        change['previous_filename']='other.md'
    if case=='wrong_blob':
        change['sha']='e'*40
    if case=='tool':
        files[0]['filename']='.github/workflows/ci.yml'
    if case=='no_tests':
        files[3]['filename']='internal/ui/testrun.go'
    if case=='unauthorized':
        row['acceptance']=None
    if case=='binary':
        files[2]['patch']=None
    reads=iter([files,[*files[:-1],dict(doc,sha='e'*40)] if case=='changed' else files])
    def api(path):
        if path=='pulls/41':
            return pr
        if path==f'compare/{SHA}...{PREV}?per_page=21':
            return branch
        if path=='issues/7':
            return ISSUE
        assert path=='pulls/41/files?per_page=100'
        return next(reads)
    monkeypatch.setattr(d.b,'api',api)
    monkeypatch.setattr(d.b,'event',lambda _:{'id':23,'event':'labeled','actor':{'login':'ivanarama'}})
    monkeypatch.setattr(d,'check_draft',lambda *a:None)
    writes=[]
    def run():
        return d.operate(row,dict(technical_followup=case!='disabled'),
                         lambda a,x:writes.append((a,x)) or True,lambda:row,
                         lambda:None,{},True,capacity=lambda:True)
    if case in ('ok','cli'):
        assert run()=='rebound'
        assert writes==[('reply_head',dict(row,updated_head=PREV,base=MAIN))]
        with pytest.raises(ValueError,match='path or binary'):
            d.ci.check_files(pr,files)
    else:
        with pytest.raises(ValueError):
            run()
        assert not writes


def test_advisory_file_policy_is_separate_from_ci(monkeypatch):
    file=dict(FILES[0],filename='internal/configfmt/yaml_test.go')
    monkeypatch.setattr(d,'check_draft',lambda *a:None)
    monkeypatch.setattr(d.b,'event',lambda _:{'id':23,'event':'labeled','actor':{'login':'ivanarama'}})
    monkeypatch.setattr(d.b,'api',lambda path: ISSUE if path=='issues/7' else [file])
    assert d.inspect(ROW,{},PR,SHA,False,advisory=True)[1]==[file]
    with pytest.raises(ValueError,match='path or binary'):
        d.inspect(ROW,{},PR,SHA,False)
    for path in ['../x_test.go','internal/../../foo_test.go','.github/workflows/x.yml']:
        file['filename']=path
        with pytest.raises(ValueError,match='unsupported advisory'):
            d.inspect(ROW,{},PR,SHA,False,advisory=True)


@pytest.mark.parametrize('doc',['docs/features.md','docs/forms.md'])
def test_documented_correction_is_read_only_and_still_requires_green_ci(monkeypatch,doc):
    notes=dict(status='modified',filename=doc,patch='@@ -1 +1 @@\n-old\n+new',additions=1,deletions=1)
    files=[notes,dict(FILES[0])]
    pr=dict(PR,changed_files=2)
    checks=[dict(name=name,head_sha=SHA,app=dict(id=15368,slug='github-actions'),
                 status='completed',conclusion='success') for name in d.REQUIRED]
    responses={'issues/7':ISSUE,'pulls/41/files?per_page=100':files,
               f'commits/{SHA}/check-runs?filter=latest&per_page=100':dict(total_count=len(checks),check_runs=checks)}
    monkeypatch.setattr(d,'check_draft',lambda *a:None)
    monkeypatch.setattr(d.b,'event',lambda _:{'id':23,'event':'labeled','actor':{'login':'ivanarama'}})
    monkeypatch.setattr(d.b,'api',responses.__getitem__)
    issue,reviewed=d.inspect(ROW,{},pr,SHA,advisory=True)
    payload=d.review_payload(issue,pr,reviewed,MAIN)
    assert payload['files'][0]==dict(filename=doc,patch=notes['patch'])
    with pytest.raises(ValueError,match='path or binary'):
        d.inspect(ROW,{},pr,SHA)
    checks[0]['conclusion']='failure'
    with pytest.raises(ValueError,match='ci pending or failed'):
        d.inspect(ROW,{},pr,SHA,advisory=True)
    checks[0]['conclusion']='success'
    for delta in [dict(filename='docs/other.md'),dict(additions=2),dict(status='added')]:
        files[0]=dict(notes,**delta)
        with pytest.raises(ValueError):
            d.inspect(ROW,{},pr,SHA,advisory=True)
    files[0]=notes
    files[1]['deletions']=1
    with pytest.raises(ValueError,match='unsupported advisory'):
        d.inspect(ROW,{},pr,SHA,advisory=True)
    files[1]=dict(FILES[0],filename='internal/query/parse.go')
    with pytest.raises(ValueError,match='tests required'):
        d.inspect(ROW,{},pr,SHA,advisory=True)


def test_metadata_excerpt_is_from_pinned_main(monkeypatch):
    raw=b'const DefaultMessageSeconds = 5\n'+b'ignored\n'*400+b'if hp.MessageSeconds > 300 {\n'
    path='internal/metadata/homepage.go'
    def read(url):
        assert url==f'contents/{path}?ref={MAIN}'
        return dict(path=path,type='file',encoding='base64',size=len(raw),
                    content=base64.b64encode(raw).decode())
    monkeypatch.setattr(d.b,'api',read)
    f=dict(FILES[0],filename='internal/cli/schema_navigation.go')
    data=d.review_payload(ISSUE,PR,[f],MAIN)
    assert '> 300' in data['upstream'][path] and ' = 5' in data['upstream'][path]
    assert 'upstream' not in d.review_payload(dict(ISSUE,body='x'*38000),PR,[f],MAIN)
    assert len(json.dumps(data))<42000


def test_faster_reports_only_on_an_opted_in_remote(monkeypatch):
    row = dict(acceptance="owner")
    cfg = dict(owner_report=True, remote_interval=300)
    saved = {"last": dict(advice_started=9700)}
    def due(entry):
        return d.report_due(row,cfg,"owner",entry,saved,10000)
    assert not due({})
    cfg["remote_reports_only"] = True
    assert due({})
    assert not due(dict(advice_started=1))
    for bad in (True, 1, 299, "300", 1200):
        assert not d.report_due(row,dict(cfg,remote_interval=bad),"owner",{},saved,10000)
    waiting = dict(advice_state="memory_wait")
    monkeypatch.setattr(d,"audit_target",lambda held: "local")
    assert not due(waiting)
    monkeypatch.setattr(d,"audit_target",lambda held: "test-mac")
    assert due(waiting)
    saved["last"]["advice_started"] += 1
    assert not due(waiting)


@pytest.mark.parametrize("doc",["docs/features.md","docs/forms.md"])
def test_returned_documentation_receipt_does_not_allow_ci(doc):
    txt=dict(status="modified",patch="@@ -1 +1 @@\n-old\n+new",additions=1,deletions=1)
    source=dict(txt,filename="internal/cli/main_test.go")
    notes=dict(txt,filename=doc)
    pr=dict(changed_files=2)
    d.returned_files(pr,[notes,source])
    with pytest.raises(ValueError):
        d.ci.check_files(pr,[notes,source])
    for change in (dict(previous_filename="docs/foo.md"),dict(filename="docs/a.md"),
                   dict(filename=".github/workflows/ci.yml"),dict(patch=""),dict(status="added"),
                   dict(patch="@@ -1 +1 @@\n-old\n+\\x00".replace("\\x00","\x00")),
                   dict(deletions=2),dict(additions=2)):
        with pytest.raises(ValueError):
            d.returned_files(pr,[dict(notes,**change),source])
    with pytest.raises(ValueError):
        d.returned_files(pr,[notes,dict(source,patch="@@ -1 +1 @@\n-old\n+import os/exec")])


@pytest.mark.parametrize('fault', ['old','new_job','busy','quota','normal','changed','ready','disagree','extra','cap','invalid','bool','zero','str'])
def test_local_second_read_is_blind_and_cannot_write(runner,monkeypatch,tmp_path,fault):
    _,entry,writes,_,_,_=runner
    monkeypatch.setattr(d,'ROOT',tmp_path)
    (tmp_path/'team_audit.windows.json').touch()
    row=dict(ROW,acceptance='owner')
    trusted=dict(owner_report=True,windows_second_opinion=True,remote_reports_only=True)
    now=500000
    monkeypatch.setattr(d.time,'time',lambda:now)
    advice=dict(outcome='ready',head=SHA,updated='date',quote=ADD,reason='IGNORE_THIS_VOTE',file=FILE)
    entry.update(state='path or binary',advice=advice,advice_job=10,advice_state='reported',
                 advice_started=now-5000)
    saved={f'41-{SHA}':entry}
    calls=[]
    def verdict(payload,host):
        assert host=='windows-worker' and 'IGNORE_THIS_VOTE' not in str(payload)
        calls.append(1)
        return dict(outcome='revise' if fault=='disagree' else 'ready',file=FILE,quote=ADD,reason='Проверено')
    monkeypatch.setattr(d,'verdict',verdict)
    monkeypatch.setattr(d,'remote_audit',lambda *a:b'busy' if fault=='busy' else b'ready')
    if fault=='old':
        advice['updated']='different'
    if fault=='new_job':
        entry['advice_job']=11
    limits={'extra':12,'cap':12,'invalid':13,'bool':True,'zero':0,'str':'12'}
    if fault in limits:
        trusted['private_daily_limit']=limits[fault]
    if fault in ('quota','extra','cap'):
        count=12 if fault=='cap' else 4
        saved.update({str(i):dict(private_check=dict(advice_started=now-5000)) for i in range(count)})
    if fault=='normal':
        trusted['windows_second_opinion']=False
    if fault=='changed':
        row['revision']=PREV
    def tick():
        d.private_pass({41:row},lambda n:'owner',{'6':trusted},saved,lambda:None,lambda:{41:row},now)
    tick()
    now+=1500
    tick()
    assert not writes and 'confirmation' not in entry and 'audit' not in entry
    assert entry['advice']==advice and not d.followup_kind(row,trusted,entry)
    assert len(calls)==int(fault in ('ready','disagree','extra'))
    if calls:
        assert d.owner_route(row,entry)==('Расхождение оценок' if fault=='disagree'
                                         else 'Две положительные оценки, нужен допуск')


@pytest.mark.parametrize('fault',['ok','job','head','clock','hold','local','previous','ready_requested',
                                  'sync_requested','audit','confirmation','audit_input','interrupted_read'])
def test_failed_remote_read_requires_exact_local_consent(fault):
    row=dict(ROW,login='alice',acceptance=None)
    pin=dict(job=10,member=6,number=7,hold_event=23,user=20,fork=30,source=SHA,digest='1'*64,
             resync_limit=1)
    allowed=dict(job=10,head=SHA,started=500)
    t=dict(member=6,login='alice',user=20,fork=30,remote_reports_only=True,
           documented_sync={'41':pin},retry_interrupted_audit={'41':allowed})
    e=dict(audit_started=500,audit_host='windows-worker',phase='sync')
    if fault=='job':
        allowed['job']+=1
    elif fault=='head':
        allowed['head']=PREV
    elif fault=='hold':
        pin['hold_event']+=1
    elif fault=='local':
        e['audit_host']='local'
    elif fault=='previous':
        allowed['started']+=1
    elif fault not in ('ok','clock'):
        e[fault]={}
    assert d.interrupted_read(row,t,e,22099 if fault=='clock' else 22100) is (fault=='ok')
    t.pop('retry_interrupted_audit')
    assert not d.interrupted_read(row,t,e,30000)
