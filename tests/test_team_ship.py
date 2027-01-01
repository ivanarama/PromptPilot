"""Trust is local. No fixture can write a label, launch a model or call GitHub."""
import hashlib
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from tools import team_ship as ship

H='a'*40
WHEN='2026-01-01T00:00:00Z'
READY='2026-01-02T00:00:00Z'
AT=int(datetime.fromisoformat(READY.replace('Z','+00:00')).timestamp())


@pytest.fixture
def example(monkeypatch,tmp_path):
    d=ship.delivery
    monkeypatch.setattr(d,'ROOT',tmp_path)
    trusted=dict(member=6,user=19,login='alice',fork=21,technical_followup=True,technical_ship=True)
    policy={'6':trusted}
    row=dict(pr=5,job=4,number=12,repo=ship.b.REPO,revision=H,member=6,login='alice',
             hold_event=123,held_stamp=WHEN,started=1,phase='taken',job_state='submitted',acceptance=None)
    phase=dict(pr=5,job=4,revision=H,phase='review')
    files=[dict(filename='internal/cli/example_test.go',patch='+func TestExample(t *testing.T) {',status='added',additions=1)]
    owner=dict(login='ivanarama')
    comments=[dict(author=owner,lastEditedAt=None,databaseId=i,createdAt=f'2026-01-02T00:00:0{i}Z') for i in (1,2,4)]
    events=[dict(__typename='PullRequestCommit',commit=dict(oid=H)),
            dict(__typename='ReadyForReviewEvent',actor=owner,createdAt=READY),
            dict(__typename='IssueComment',databaseId=1),dict(__typename='IssueComment',databaseId=2),
            dict(__typename='LabeledEvent',label=dict(name='reviewed'),actor=owner,createdAt='2026-01-02T00:00:03Z'),
            dict(__typename='IssueComment',databaseId=4)]
    def group(nodes):
        return dict(nodes=nodes,totalCount=len(nodes))
    p=dict(number=5,id='pr',title='Test',body='Fixes #12',author=dict(login='Alice'),
           isCrossRepository=True,isDraft=False,state='OPEN',baseRefName='main',main='b'*40,
           headRefName='fix/12-test',headRepository=dict(nameWithOwner='Alice/onebase'),headRefOid=H,
           reviews=group([]),reviewThreads=group([]),comments=group(comments),timelineItems=group(events),
           labels=group([dict(name='reviewed')]),mergeStateStatus='BEHIND',lastEditedAt=WHEN,updatedAt=READY)
    pr=dict(number=5,node_id='pr',state='open',draft=False,maintainer_can_modify=True,locked=False,mergeable=True,
            mergeable_state='behind',title=p['title'],body=p['body'],updated_at=READY,created_at=WHEN,
            user=dict(id=19,login='Alice'),labels=[dict(name='reviewed')],changed_files=1,additions=1,deletions=0,
            base=dict(ref='main',sha=p['main'],repo=dict(id=ship.ci.BASE_ID,full_name=ship.b.REPO)),
            head=dict(ref=p['headRefName'],sha=H,repo=dict(id=21,fork=True,owner=dict(id=19,login='alice'),
                                                         full_name='alice/onebase')))
    entry=dict(state='ready',job=4,base=p['main'],ready_requested=AT-1,audit_started=AT-8,description=WHEN,
               audit=dict(file=files[0]['filename'],quote=files[0]['patch'],reason='checked',outcome='ready'),
               audit_input=hashlib.sha256(json.dumps([4,H,WHEN,p['body'],files],sort_keys=True).encode()).hexdigest())
    issue=dict(state='open',updated_at=READY,assignees=[],labels=[dict(name=n)for n in ['bug','hold','ready-fix']])
    hold=dict(id=123,event='labeled',actor=dict(id=ship.OWNER),label=dict(name='hold'))
    run=dict(id=100,check_suite_id=8,repository=dict(id=ship.ci.BASE_ID),head_repository=dict(id=21),
             head_branch=p['headRefName'],head_sha=H,workflow_id=ship.ci.WORKFLOW_ID,path=ship.ci.WORKFLOW,
             status='completed',conclusion='success',event='pull_request',actor=dict(id=19),
             triggering_actor=dict(id=ship.OWNER),pull_requests=[],run_attempt=2)
    jobs=[dict(id=i,name=name,check_suite=dict(id=8),head_sha=H,app=dict(id=15368,slug='github-actions'),
               status='completed',conclusion='success') for i,name in enumerate(d.REQUIRED)]
    def load(name):
        if name=='team_delivery.status.json':
            return {'5-'+H:entry}
        return policy
    (tmp_path/'team_delivery.policy.json').touch()
    monkeypatch.setattr(ship,'load',load)
    monkeypatch.setattr(ship.b,'remote',lambda host,action,data:{'read':[row],'phases':[phase]}[action])
    monkeypatch.setattr(ship.b,'event',lambda n:hold)
    monkeypatch.setattr(ship.ci,'check_workflows',lambda r,pr:None)
    def api(path):
        if path.startswith('actions/workflows/'):
            return dict(total_count=1,workflow_runs=[run])
        if path.startswith('commits/'):
            return dict(total_count=len(jobs),check_runs=jobs)
        return {'pulls/5':pr,'issues/12':issue}[path]
    monkeypatch.setattr(ship.b,'api',api)
    def proof(comments,sha,label,cycle):
        assert (sha,label,cycle)==(H,'reviewed',1)
        return '\nБлокирующее: нет.\nВердикт: годится к мержу.\n','epoch'
    def check():
        return ship.evidence(p,files,'coordinator',proof)
    return SimpleNamespace(**locals())


def test_exact_draft_receipt_allows_a_fork_to_seek_an_independent_decision(example):
    e=example
    assert ship.candidate(e.p)
    assert e.check()[:5]==(6,4,123,19,21)
    e.issue['updated_at']=WHEN
    assert e.check()[-1][:2]==(100,2)
    e.trusted.pop('technical_ship')
    assert not ship.candidate(e.p)
    with pytest.raises(ValueError):
        e.check()


@pytest.mark.parametrize('field,change',[
    ('trusted',dict(technical_followup=False)),('trusted',dict(technical_ship=1)),
    ('row',dict(job=8)),('row',dict(acceptance='revision')),('row',dict(revision='d'*40)),
    ('row',dict(member=9)),('row',dict(job_state='cancelled')),('phase',dict(phase='changed')),
    ('p',dict(isDraft=True)),('p',dict(lastEditedAt=READY)),('p',dict(reviews=dict(totalCount=1))),
    ('p',dict(mergeStateStatus='DIRTY')),('pr',dict(maintainer_can_modify=False)),
    ('pr',dict(user=dict(id=20,login='alice'))),('pr',dict(locked=True)),
    ('entry',dict(audit_input='wrong')),('entry',dict(ready_requested=AT-600)),
    ('entry',dict(state='sync_requested')),('entry',dict(job=999)),('hold',dict(id=98)),
    ('issue',dict(updated_at='2026-01-02T00:00:01Z')),('issue',dict(state='closed')),
    ('run',dict(event='pull_request_target')),('run',dict(workflow_id=1)),
    ('run',dict(conclusion='failure')),('run',dict(check_suite_id=55)),('run',dict(head_sha='d'*40)),
])
def test_changed_inputs_block_preflight(example,field,change):
    getattr(example,field).update(change)
    with pytest.raises(ValueError):
        example.check()


def test_old_or_changed_review_never_grants_ship(example):
    e=example
    e.events.insert(1,dict(__typename='UnlabeledEvent',label=dict(name='ship')))
    e.p['timelineItems']['totalCount']+=1
    with pytest.raises(ValueError):
        e.check()
    e.events.pop(1)
    e.p['timelineItems']['totalCount']-=1
    e.events[1]['actor']=dict(login='alice')
    with pytest.raises(ValueError):
        e.check()


def test_behind_fork_needs_ancestry_from_audited_base(example,monkeypatch):
    e=example
    old=e.entry['base']
    e.p['main']='c'*40
    relation=dict(status='ahead',behind_by=0,ahead_by=1,base_commit=dict(sha=old),merge_base_commit=dict(sha=old))
    def api(path):
        if path==f"compare/{old}...{e.p['main']}?per_page=1":
            return relation
        return e.api(path)
    monkeypatch.setattr(ship.b,'api',api)
    assert e.check()
    relation['merge_base_commit']['sha']='d'*40
    with pytest.raises(ValueError,match='diverged main'):
        e.check()
    e.pr['base']['sha']='e'*40
    with pytest.raises(ValueError,match='unexpected base'):
        e.check()


def test_missing_job_or_changed_fork_denied(example):
    e=example
    e.pr['head']['repo']['id']=51
    with pytest.raises(ValueError):
        e.check()
    e.pr['head']['repo']['id']=21
    e.jobs.pop()
    with pytest.raises(ValueError):
        e.check()


def test_ship_worker_is_separate_and_exact(example,monkeypatch):
    d=ship.delivery
    (d.ROOT/'team_audit.host').write_text('mac')
    answer=dict(head=H,decision='SHIP',reason='Restores documented behavior')
    def remote(host,mode,raw):
        assert (host,mode)==('mac','ship') and json.loads(raw)==dict(pr=example.p,diff='diff')
        return json.dumps(dict(result=answer,digest=hashlib.sha256(raw).hexdigest()))
    monkeypatch.setattr(d,'remote_audit',remote)
    assert ship.judge(example.p,'diff').startswith('SHIP '+H+' ')
    answer.update(head='f'*40)
    with pytest.raises(ValueError):
        ship.judge(example.p,'diff')
    monkeypatch.setattr(d,'remote_audit',lambda *a:b'{"digest":"wrong"}')
    with pytest.raises(ValueError,match='remote input changed'):
        ship.judge(example.p,'diff')


@pytest.mark.parametrize('fault',['ok','no_grant','revision','other_policy','no_limit','hold','changed',
                                  'no_doc','lineage','dangerous'])
def test_exact_doc_ship_proof(example,monkeypatch,fault):
    e=example
    doc=dict(filename='docs/features.md',patch='@@ -1 +1 @@\n-old\n+new',status='modified',
             additions=1,deletions=1,sha='a'*40)
    files=[dict(e.files[0],sha='b'*40,deletions=0),doc]
    e.pr.update(changed_files=2,additions=2,deletions=1)
    pin=dict(job=4,member=6,number=12,hold_event=123,user=19,fork=21,source='e'*40,
             digest=ship.ci.document_digest(files),resync_limit=2)
    e.trusted.update(documented_sync={'5':pin},documented_ship={'5':H})
    valid=dict(e.trusted,documented_sync={'5':dict(pin)})
    monkeypatch.setattr(ship,'load',lambda name:{'6':valid})
    calls=[]
    def lineage(row,bound,sha,api,**kwargs):
        calls.append((row,bound,sha))
        if fault=='lineage':
            raise ValueError('unexpected merge tree')
    monkeypatch.setattr(ship.ci.sync,'lineage',lineage)
    if fault=='no_grant':
        e.trusted.pop('documented_ship')
    if fault=='revision':
        e.trusted['documented_ship']['5']='b'*40
    if fault=='other_policy':
        valid['documented_sync']['5']['source']='b'*40
    if fault=='no_limit':
        pin.pop('resync_limit')
        valid['documented_sync']['5'].pop('resync_limit')
    if fault=='hold':
        e.row['hold_event']+=1
    if fault=='changed':
        doc['patch']+='\n+extra'
    if fault=='no_doc':
        files.pop()
        e.pr['changed_files']=1
    if fault=='dangerous':
        files[0]['patch']='+import "os/exec"'
    if fault!='ok':
        with pytest.raises(ValueError):
            ship.file_proof(e.row,e.trusted,e.pr,files)
        return
    assert ship.file_proof(e.row,e.trusted,e.pr,files)==(H,json.dumps(pin,sort_keys=True))
    assert calls==[(e.row,pin,H)]


@pytest.mark.parametrize('fault',['ok','late','edit','comment','truncated','wrong_pr','other_event','no_grant'])
def test_delayed_ready_touch_needs_an_unchanged_issue(example,monkeypatch,fault):
    e=example
    updated='2026-01-02T00:00:01Z' if fault!='late' else '2026-01-02T00:00:02Z'
    issue=dict(node_id='x',updated_at=updated,comments=0)
    view=dict(id='x',updatedAt=updated,lastEditedAt=updated if fault=='edit' else None,
              comments=dict(totalCount=int(fault=='comment'),nodes=[]))
    events=[dict(id=123,event='labeled',created_at=WHEN),
            dict(event='cross-referenced',created_at=WHEN,
                 source=dict(issue=dict(html_url='https://github.com/ivanarama/onebase/pull/5')))]
    if fault=='truncated':
        events=[{}]*98+events
    if fault=='wrong_pr':
        events[-1]['source']['issue']['html_url']+='0'
    if fault=='other_event':
        events.append(dict(event='labeled'))
    monkeypatch.setattr(ship.b,'api',lambda path:events)
    monkeypatch.setattr(ship.b,'gh',lambda *a:dict(data=dict(repository=dict(issue=view))))
    if fault in ('late','no_grant','wrong_pr','ok'):
        assert ship.ready_touch(issue,e.row,READY,fault!='no_grant') is (fault=='ok')
    else:
        with pytest.raises(ValueError):
            ship.ready_touch(issue,e.row,READY,True)


def test_git_object_abbreviation_in_header_only():
    first='diff --git a/x b/x\nindex fea4dbcfc..04ac53cff 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n'
    second=first.replace('dbcfc..04ac53cff','dbcfcd..04ac53cff7')
    assert ship.same_diff(first,second) and ship.same_diff(second,first)
    for old,new in [('fea4','fea5'),('04ac','04ab'),('100644','100755'),('+b','+B'),
                    ('--- a/x','--- a/y'),('@@','@@ '),('dbcfcd','dbcf')]:
        assert not ship.same_diff(first,second.replace(old,new))
    assert not ship.same_diff(first,second.rstrip())
    assert not ship.same_diff(first.replace('index','+index'),second.replace('index','+index'))
    assert not ship.same_diff(first.replace('index',' x\nindex'),second.replace('index',' x\nindex'))
