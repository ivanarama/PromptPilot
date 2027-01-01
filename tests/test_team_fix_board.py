import sqlite3
import subprocess
from copy import deepcopy
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest

from promptpilot.pool_team import Team
from tools import team_fix_board as board


@pytest.mark.parametrize('path,args,reason,retry',[
    ('repos/o/r/pulls/1',(),b'TLS handshake timeout',True),
    ('search/issues?q=org',(),b'HTTP 503',True),
    ('repos/o/r/actions/runs/1',(),None,True),
    ('repos/o/r/actions/runs/1',(),b'HTTP 403',False),
    ('repos/o/r/pulls/1',(),b'HTTP 429',False),
    ('repos/o/r/actions/runs/1/approve',('-X','POST'),None,False),
    ('repos/o/r/issues/1/labels',('-f','labels[]=ship'),b'HTTP 502',False),
    ('repos/o/r/issues/1/comments',('-F','body=text'),b'TLS handshake timeout',False),
    ('graphql',('-f','query=mutation {x}'),b'HTTP 504',False),
])
def test_only_retry_a_transient_rest_read_once(monkeypatch,path,args,reason,retry):
    calls=[]
    def fail(cmd):
        calls.append(cmd)
        if reason is None:
            raise subprocess.TimeoutExpired(cmd,50)
        raise subprocess.CalledProcessError(1,cmd,stderr=reason)
    monkeypatch.setattr(board,'output',fail)
    monkeypatch.setattr(board.time,'sleep',lambda seconds:None)
    with pytest.raises(subprocess.SubprocessError):
        board.gh(path,*args)
    assert calls==[['gh','api','--hostname','github.com',path,*args]]*(2 if retry else 1)


@pytest.fixture
def setup(tmp_path,monkeypatch):
    team=Team(tmp_path/'team.sqlite')
    def join(login,stage='fix'):
        invite=team.call('invite',dict(repo=board.REPO,login=login,stages=[stage],capacity=2))
        return team.call('join',dict(login=login),bearer=invite['invitation'])['token']
    def call(action,data=None):
        with sqlite3.connect(team.path) as db:
            return board.transact(db,board.REPO,action,data or {})
    def claim(token):
        return team.call('claim',dict(stages=['fix'],fix_number=12),bearer=token)
    call('list',dict(number=12,title='Bug',stamp='before'))
    reader=join('reader','plan')
    assert not team.call('history',{},bearer=reader)['fixes']
    with pytest.raises(ValueError):
        claim(reader)
    tokens=[join('one'),join('two')]
    assert team.call('history',{},bearer=tokens[0])['fixes'][0]['number']==12
    with ThreadPoolExecutor(2) as pool:
        results=[r['wait'] for r in pool.map(claim,tokens)]
    assert sorted(results)==['preparing','unavailable']
    winner=tokens[results.index('preparing')]
    operations=[]
    monkeypatch.setattr(board,'gh',lambda url:dict(login='ivanarama',fork=True,
        parent=dict(full_name=board.REPO),owner=dict(login=url.split('/')[-2] if '/' in url else 'ivanarama')))
    monkeypatch.setattr(board,'api',lambda *args:operations.append(args))
    monkeypatch.setattr(board,'eligible',lambda n,held=False:dict(stamp='after' if held else 'before'))
    monkeypatch.setattr(board,'event',lambda n:dict(event='labeled',id=len(operations),
        actor=dict(login='ivanarama'),created_at='after'))
    board.handle(call,call('read')[0],True)
    assert call('read')[0]['phase']=='ready'
    assert len(operations)==1
    return team,call,lambda:claim(winner),operations


def test_delivery(setup):
    team,call,claim,ops=setup
    old=call('read')[0]
    assert claim()['number']==12
    assert not call('release',old)
    assert call('read')[0]['phase']=='taken'
    assert claim()['wait']=='unresolved'


@pytest.mark.parametrize('case', ['one_second','two_seconds','other_event','edited','partial',
                                  'changed_stamp','changed_event','different_title','old_hold'])
def test_hold_confirmation_across_second_boundary(case,monkeypatch):
    now=int(board.time.time())
    def iso(delta):
        return datetime.fromtimestamp(now+delta,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    row=dict(number=12,phase='requested',requested=now-30,claim_by=now+180,title='Bug',stamp=iso(-300))
    stamp=iso(-1 if case=='two_seconds' else -2)
    held=dict(number=12,stamp=stamp,title='Changed' if case=='different_title' else 'Bug')
    ev=dict(id=20,event='labeled',label=dict(name='hold'),actor=dict(login='ivanarama'),created_at=iso(-3))
    prior=dict(id=19,event='commented',created_at=iso(-300))
    timeline=[prior,ev]
    if case=='partial': timeline=[prior]*99+[ev]
    if case=='other_event': timeline.insert(1,dict(id=18,created_at=iso(-4)))
    if case=='old_hold': row['requested']=now-2
    issue=dict(number=12,updatedAt=stamp,lastEditedAt=iso(-2) if case=='edited' else None)
    if case=='changed_stamp': issue['updatedAt']=iso(-1)
    def github(url,*args):
        if url=='graphql': return dict(data=dict(repository=dict(issue=issue)))
        if url=='user': return dict(login='ivanarama')
        return dict(fork=True,parent=dict(full_name=board.REPO),owner=dict(login='one'))
    events=iter([{},ev,dict(ev,id=21) if case=='changed_event' else ev])
    monkeypatch.setattr(board,'event',lambda n:next(events))
    monkeypatch.setattr(board,'eligible',lambda n,held_flag=False: held if held_flag else row)
    monkeypatch.setattr(board,'gh',github)
    monkeypatch.setattr(board,'api',lambda path,*args:timeline if 'timeline' in path else None)
    ready=[]
    def call(action,data):
        if action=='prepare': return 'one'
        assert action=='ready'
        ready.append((data['event'],data['stamp_after']))
        return True
    if case=='one_second':
        board.handle(call,row,True)
        assert ready==[(20,stamp)]
    else:
        with pytest.raises(RuntimeError,match='verify hold'):
            board.handle(call,row,True)
        assert not ready


@pytest.fixture
def stopped(setup, monkeypatch):
    team,call,claim,_=setup
    claim()
    with sqlite3.connect(team.path) as db:
        db.execute("UPDATE jobs SET state='quarantine',report='fix:stop' WHERE stage='fix'")
    row=call('read')[0]
    login=row['login']
    fork=dict(id=42,full_name=login+'/onebase',fork=True,owner=dict(login=login),
              parent=dict(full_name=board.REPO))
    pr=dict(number=90,user=dict(login=login),state='open',draft=True,body='Fixes #12\n\nTests',
            created_at=datetime.fromtimestamp(row['started']+30,timezone.utc).isoformat(),
            base=dict(ref='main',repo=dict(full_name=board.REPO)),
            head=dict(ref='fix/12-widget',repo=fork,sha='a'*40))
    replies=dict(pulls=[pr],fresh=deepcopy(pr),sha='a'*40)
    def api(path):
        if path.startswith('pulls?'):
            return replies['pulls']
        if path=='pulls/90':
            return replies['fresh']
        assert path=='issues/12'
        return dict(state='open',number=12,assignees=[],updated_at='after',
                    labels=[dict(name=x) for x in ('ready-fix','bug','hold')])
    monkeypatch.setattr(board,'api',api)
    monkeypatch.setattr(board,'gh',lambda path: fork if path.endswith('/onebase')
                        else dict(object=dict(sha=replies['sha'])))
    return team,call,row,replies


def test_acceptance_cannot_replace_a_job_or_confer_owner_identity(stopped):
    team,call,row,_=stopped
    with sqlite3.connect(team.path) as db:
        db.execute("UPDATE jobs SET state='submitted',revision=?,pr=90 WHERE id=?",('a'*40,row['job']))
    data=dict(call('read')[0],updated_head='b'*40,base='c'*40,decision='revision',note='Please fix')
    assert not call('reply_head',data)
    for k,v in [('member',None),('pr',99),('revision','d'*40),('note','test\ncmd'),('decision','ready')]:
        assert not call('acceptance',dict(data,**{k:v}))
    assert call('acceptance',dict(data,decision='ci_fix'))
    assert call('acceptance',data)
    assert not call('acceptance',dict(data,decision='owner'))
    assert call('read')[0]['acceptance']=='revision'
    assert call('reply_head',data)
    assert not call('reply_head',data)
    fresh=call('read')[0]
    assert fresh['job_state']=='submitted' and fresh['revision']=='b'*40
    assert fresh['acceptance'] is fresh['sync_previous'] is fresh['sync_base'] is None


def test_only_current_technical_deferral_can_be_returned_once(stopped):
    team,call,row,_=stopped
    now=int(board.time.time())
    sha='a'*40
    with sqlite3.connect(team.path) as db:
        db.execute("UPDATE jobs SET state='submitted',revision=?,pr=90 WHERE id=?",(sha,row['job']))
        db.execute("""CREATE TABLE IF NOT EXISTS team_delivery(
                    job INTEGER PRIMARY KEY,pr INTEGER,revision TEXT,phase TEXT,checked INTEGER)""")
        db.execute("INSERT INTO team_delivery VALUES(?,90,?,'owner',?)",(row['job'],sha,now-1801))
    assert call('acceptance',dict(call('read')[0],decision='owner',note='path or binary'))
    data=dict(call('read')[0],decision='revision',note='internal/ui/x.go — Обработка неполна')
    assert not call('confirmed_revision',data)
    with sqlite3.connect(team.path) as db:
        db.execute('UPDATE team_delivery SET checked=?',(now,))
        db.execute("UPDATE team_acceptance SET note='manual inspection'")
    assert not call('confirmed_revision',data)
    with sqlite3.connect(team.path) as db:
        db.execute("UPDATE team_acceptance SET note='path or binary'")
    for k,v in [('decision','ready'),('acceptance',None),('job',999),('pr',91),('revision','b'*40),
                ('hold_event',0),('held_stamp','changed'),('login','other'),('note','line\nbreak')]:
        assert not call('confirmed_revision',dict(data,**{k:v}))
    assert not call('acceptance',data)
    assert call('confirmed_revision',data)
    assert not call('confirmed_revision',data)
    assert call('read')[0]['acceptance']=='revision'
    assert call('reply_head',dict(data,updated_head='b'*40,base='c'*40))
    assert call('read')[0]['acceptance'] is None


def test_sync_only_rebinds_the_verified_submission_once(stopped):
    team,call,row,_=stopped
    with sqlite3.connect(team.path) as db:
        db.execute("UPDATE jobs SET state='submitted',revision=?,pr=90 WHERE id=?",('a'*40,row['job']))
    data=dict(call('read')[0],updated_head='b'*40,base='c'*40)
    for key,value in [('member',None),('hold_event',0),('job',None),('held_stamp','other'),
                      ('revision','f'*40),('pr',91),('updated_head','a'*40),('base','?')]:
        assert not call('sync_head',dict(data,**{key:value}))
    assert call('sync_head',data)
    assert not call('sync_head',data)
    fresh=call('read')[0]
    assert fresh['revision']=='b'*40 and fresh['job_state']=='submitted'
    assert (fresh['sync_previous'],fresh['sync_base'])==('a'*40,'c'*40)
    assert fresh['hold_event']==row['hold_event']


STOP_TIMING = '\nphase=validate prepare=1.11s codex=3.22s validate=0.00s total=4.33s'


@pytest.mark.parametrize('report', [
    'Execution stopped: fix:stop',
    'Execution stopped: STOP TEST_BLOCKED'+STOP_TIMING,
    'Execution stopped: STOP INSUFFICIENT_CONTEXT'+STOP_TIMING,
])
@pytest.mark.parametrize('case', ['clear','recent','changed','branch','ambiguous','partial','hold','race'])
def test_unpublished_stop_releases_only_member(stopped,monkeypatch,case,report):
    team,call,row,replies=stopped
    now=int(board.time.time())
    with sqlite3.connect(team.path) as db:
        db.execute("""UPDATE jobs SET started=?,finished=?,report=?
                       WHERE id=?""",(now-400,now-(2 if case=='recent' else 200),report,row['job']))
    row=call('read')[0]
    fork=replies['pulls'][0]['head']['repo']
    fork['pushed_at']=datetime.fromtimestamp(now-(20 if case=='changed' else 900),timezone.utc).isoformat()
    if case=='ambiguous':
        replies['pulls']*=2
    else:
        replies['pulls'].clear()
    def github(path):
        if path.startswith('search/'):
            return dict(incomplete_results=case=='partial',total_count=0)
        if 'matching-refs' in path:
            return [{}] if case=='branch' else []
        return fork
    monkeypatch.setattr(board,'gh',github)
    if case=='hold':
        row['hold_event']=555
    if case=='race':
        with sqlite3.connect(team.path) as db:
            db.execute("UPDATE jobs SET report='new report' WHERE id=?",(row['job'],))
    board.recover(call,row)
    after=call('read')[0]
    assert after['phase']=='taken'
    assert after['job_state']==('cancelled' if case=='clear' else 'quarantine')


@pytest.mark.parametrize('case',['late','owner_cancelled','other_job','expired','changed','no_pr','race','held'])
def test_late_draft_requires_exact_released_stop(stopped,case):
    team,call,row,replies=stopped
    now=int(board.time.time())
    with sqlite3.connect(team.path) as db:
        db.execute("""UPDATE jobs SET state='cancelled',started=?,finished=?,report='Execution stopped: fix:stop'
                      WHERE id=?""",(now-90000,now-(86500 if case=='expired' else 300),row['job']))
    row=call('read')[0]
    released={'owner_cancelled':None,'other_job':row['job']+1}.get(case,row['job'])
    if case=='changed': replies['fresh']['head']['sha']='b'*40
    if case=='held': row['hold_event']=555
    if case=='no_pr': replies['pulls'].clear()
    if case=='race':
        with sqlite3.connect(team.path) as db:
            db.execute("UPDATE jobs SET report='cancelled manually' WHERE id=?",(row['job'],))
    result=board.recover(call,row,released_job=released)
    after=call('read')[0]
    assert after['phase']=='taken'
    if case=='late':
        assert result=='submitted'
        assert (after['job_state'],after['pr'])==('submitted',90)
        assert board.recover(call,row,released_job=released)=='assignment_changed'
    else:
        assert result!='submitted'
        assert (after['job_state'],after['pr'])==('cancelled',None)


def test_scheduler_rechecks_legacy_stop_at_end_of_grace(stopped,tmp_path,monkeypatch):
    import sys
    team,call,row,replies=stopped
    now=int(board.time.time())
    with sqlite3.connect(team.path) as db:
        db.execute("""UPDATE jobs SET started=?,finished=?,report='Execution stopped: fix:stop'
                      WHERE id=?""",(now-46,now,row['job']))
    monkeypatch.setattr(board,'__file__',str(tmp_path/'board.py'))
    monkeypatch.setattr(sys,'argv',['board','--host','local','--issues','12'])
    monkeypatch.setattr(board,'remote',lambda host,action,data:call(action,data))
    pr=replies['pulls'].pop()
    for tick in (74,179,180):
        monkeypatch.setattr(board.time,'time',lambda:now+tick)
        if tick==179:
            replies['pulls'].append(pr)
        assert not board.main()
        after=call('read')[0]
        assert after['job_state']==('submitted' if tick==180 else 'quarantine')
        assert after['hold_event']==row['hold_event'] and after['job']==row['job']
    assert after['pr']==90


def test_scheduler_tracks_only_its_own_releases(stopped,tmp_path,monkeypatch):
    import json
    import sys
    team,call,row,replies=stopped
    now=int(board.time.time())
    with sqlite3.connect(team.path) as db:
        db.execute("""UPDATE jobs SET started=?,finished=?,report='Execution stopped: fix:stop'
                      WHERE id=?""",(now-450,now-300,row['job']))
    clock=[now]
    monkeypatch.setattr(board.time,'time',lambda:clock[0])
    monkeypatch.setattr(board,'__file__',str(tmp_path/'board.py'))
    monkeypatch.setattr(sys,'argv',['board','--host','local','--issues','12'])
    monkeypatch.setattr(board,'remote',lambda host,action,data:call(action,data))
    monkeypatch.setattr(board,'cancel_unpublished',lambda fn,r:
                        'cancelled_unpublished' if fn('cancel_unpublished',r) else 'assignment_changed')
    saved=replies['pulls'].pop()
    for tick,expected in [(0,'cancelled_unpublished'),(301,'awaiting_draft'),(602,'submitted')]:
        clock[0]=now+tick
        if tick==602: replies['pulls'].append(saved)
        assert not board.main()
        entry=json.loads((tmp_path/'board.status.json').read_text())['recovery']['12']
        assert entry['released_job']==row['job'] and entry['result']==expected
    assert call('read')[0]['pr']==90


def test_verified_recovery_is_single_and_does_not_accept(stopped):
    team,call,row,replies=stopped
    assert board.recover(call,row)=='submitted'
    assert board.recover(call,row)=='assignment_changed'
    assert call('read')[0]['phase']=='taken'
    with sqlite3.connect(team.path) as db:
        state,pr,sha,report=db.execute('SELECT state,pr,revision,report FROM jobs WHERE id=?',
                                      (row['job'],)).fetchone()
    assert (state,pr,sha)==('submitted',90,'a'*40)
    assert report.startswith('fix:stop') and report.count('Owner recovery')==1


@pytest.mark.parametrize('case',['author','base','fork','ready','sha','ambiguous','missing',
                                 'number','branch','old','hold','reassigned','excluded','revoked'])
def test_unsafe_recovery_stays_quarantined(stopped,case):
    team,call,row,r=stopped
    p=r['pulls'][0]
    if case=='author': p['user']['login']='other'
    if case=='base': p['base']['ref']='dev'
    if case=='fork': p['head']['repo']['owner']['login']='other'
    if case=='ready': p['draft']=False
    if case=='sha': r['fresh']['head']['sha']='b'*40
    if case=='branch': r['sha']='c'*40
    if case=='ambiguous': r['pulls'].append(deepcopy(p))
    if case=='missing': r['pulls'].clear()
    if case=='number': p['body']='Fixes #120'
    if case=='old': p['created_at']='2000-01-01T00:00:00Z'
    if case=='hold': row['hold_event']=123
    with sqlite3.connect(team.path) as db:
        if case=='reassigned': db.execute('UPDATE fix_board SET job=99')
        if case=='excluded': db.execute("INSERT INTO team_exclusions VALUES(?,'fix',12,'owner')",(board.REPO,))
        if case=='revoked': db.execute('UPDATE members SET revoked=1')
    assert board.recover(call,row)!='submitted'
    with sqlite3.connect(team.path) as db:
        assert db.execute('SELECT state,pr,revision FROM jobs WHERE id=?',
                          (row['job'],)).fetchone()==('quarantine',None,None)


@pytest.mark.parametrize('changed',[True,False])
def test_release(setup,monkeypatch,changed):
    team,call,claim,ops=setup
    with sqlite3.connect(team.path) as db:
        db.execute('UPDATE fix_board SET claim_by=1')
    assert claim()['wait']=='unavailable'
    if changed:
        monkeypatch.setattr(board,'event',lambda n:dict(id=99))
        with pytest.raises(RuntimeError):
            board.handle(call,call('read')[0],True)
        assert len(ops)==1
    else:
        board.handle(call,call('read')[0],True)
        assert ops[-1][-1]=='DELETE'
        assert not call('read')



@pytest.mark.parametrize('report', [
    'Execution stopped: STOP '+reason+STOP_TIMING
    for reason in ('NEEDS_OWNER','UNSAFE','ALREADY_FIXED','UNKNOWN','OUT_OF_SCOPE','CONFLICTING_REQUIREMENTS')
]+['Execution stopped: STOP TEST_BLOCKED'+suffix for suffix in (
    '',STOP_TIMING+' extra',STOP_TIMING.replace('validate','publish'),STOP_TIMING+'\n')])
def test_new_stop_rejects_decisions_and_unrecognized_reports(stopped,report):
    team,call,row,_=stopped
    with sqlite3.connect(team.path) as db:
        db.execute('UPDATE jobs SET report=?,finished=? WHERE id=?',(report,int(board.time.time())-500,row['job']))
    row=call('read')[0]
    assert not row['legacy_stop']
    assert not call('cancel_unpublished',dict(row,legacy_stop=True))
    assert call('read')[0]['job_state']=='quarantine'


@pytest.mark.parametrize("ready, expected", [(0,[1,3,4]), (1,[1,3,4]), (2,[1]), (5,[])])
def test_refill_reserve_preserves_verified_issues(monkeypatch,ready,expected):
    policy = dict(discover_ui=True,target=5)
    rows = {10+i:dict(phase="open",valid=500) for i in range(ready)}
    items = [dict(number=i,state="open",assignees=[],labels=[dict(name="bug"),dict(name="ready-fix")],
                  updated_at="now") for i in range(1,9)]
    monkeypatch.setattr(board,"api",lambda path:items)
    monkeypatch.setattr(board,"gh",lambda path:dict(private=False,full_name=board.REPO))
    monkeypatch.setattr(board,"triaged_ui",lambda issue:issue["number"]!=2)
    monkeypatch.setattr(board,"eligible",lambda n:dict(number=n,stamp="now"))
    sent = []
    def call(action,data):
        assert action=="list" and data["auto_target"]==5
        sent.append(data["number"])
        return True
    assert board.discover_ui(call,rows,policy,set(),{},100)=={str(i):"now" for i in expected}
    assert sent==expected
    assert not board.discover_ui(call,rows,{},set(),{},100)
