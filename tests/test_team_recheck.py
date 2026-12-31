import hashlib
import sqlite3
from pathlib import Path

import pytest

from promptpilot.pool_team import SCHEMA
from tools import team_recheck as r


def sample(db):
    db.executescript(SCHEMA)
    db.executescript("""
        CREATE TABLE team_superseded(job INTEGER PRIMARY KEY,previous TEXT,assessed INTEGER,replacement TEXT,checked INTEGER);
        INSERT INTO members(id,repo,login,stages,capacity) VALUES(1,'ivanarama/onebase','contributor','triage',5);
        INSERT INTO jobs(id,member,number,stage,state,revision,report,repo)
        VALUES(2,1,22,'triage','submitted','orig','report','ivanarama/onebase'),
              (3,1,24,'review','submitted','old','report','ivanarama/onebase'),
              (4,1,22,'fix','submitted','head','draft','ivanarama/onebase');
        INSERT INTO assessments VALUES(2,'stale',22),(3,'stale',22),(4,'draft',22);
        INSERT INTO team_superseded VALUES (2,'manual',1,'other',22),(3,'disagree',1,'new',22);
    """)
    return r.transact(db,None)


def test_exact_job_twice_checked_never_changes_fix():
    db=sqlite3.connect(':memory:')
    job=sample(db)
    assert job['stage']=='triage' and job['id']==2
    req=dict(job=job,token='token',action='claim',base='base')
    assert r.transact(db,req)
    assert r.transact(db,None) is None
    assert not r.transact(db,req)
    done=dict(req,action='finish',result='double',proof={})
    with pytest.raises(ValueError):
        r.transact(db,done)
    done['proof']=dict(input='evidence',opinions=[dict(result='checked',quote_digest='verified')]*2)
    assert not r.transact(db,dict(done,token='other'))
    assert r.transact(db,done)
    assert not r.transact(db,done)
    assert [tuple(x) for x in db.execute("SELECT state,revision FROM jobs ORDER BY id")]==[
        ('accepted','orig'),('submitted','old'),('submitted','head')]
    assert db.execute('SELECT previous FROM team_superseded WHERE job=2').fetchone()[0]=='manual'


@pytest.mark.parametrize('change',[
    "UPDATE jobs SET report='different' WHERE id=2",
    "UPDATE jobs SET revision='other' WHERE id=2",
    "UPDATE assessments SET reason='owner' WHERE job=2",
    "UPDATE members SET revoked=1",
    "INSERT INTO team_exclusions VALUES('ivanarama/onebase','triage',22,'paused')",
    "UPDATE jobs SET state='cancelled' WHERE id=2"])
def test_races_fail_closed(change):
    db=sqlite3.connect(':memory:')
    job=sample(db)
    req=dict(job=job,token='token',action='claim',base='base')
    assert r.transact(db,req)
    db.execute(change)
    db.commit()
    assert not r.transact(db,dict(req,action='finish',result='manual',proof={}))


def test_verify_both_quotes_and_payload():
    raw=b'payload'
    evidence='func parseEntry(input string) error {'
    blocks=[['internal/api.go',1,evidence]]
    yes=dict(quote=evidence,result='checked',reason='matches concrete source')
    response=dict(answers=[yes,yes],digest=hashlib.sha256(raw).hexdigest())
    assert r.decide(raw,blocks,response)[0]=='double'
    assert r.decide(raw,blocks,dict(response,answers=[yes,dict(yes,quote='x'*26)]))[0]=='disagree'
    assert r.decide(raw,blocks,dict(response,answers=[dict(yes,result='manual')]))[0]=='manual'
    with pytest.raises(ValueError):
        r.decide(raw,blocks,dict(response,answers=[yes]))
    with pytest.raises(ValueError):
        r.decide(b'changed',blocks,response)


def test_changed_file_never_enters_model(monkeypatch):
    def fake(repo,cmd,*args):
        if cmd=='diff':
            return b'internal/other.go'
        assert cmd in ('merge-base','cat-file')
        return b''
    monkeypatch.setattr(r,'git',fake)
    job=dict(revision='b'*40,report='See internal/api.go:31 and internal/other.go')
    assert r.excerpts(Path('.'),job,'c'*40)==('changed',[])
    assert r.excerpts(Path('.'),dict(job,revision='--inject'),'c'*40)==('insufficient',[])


def test_unrelated_hold_not_allowed(monkeypatch):
    row=dict(number=1,pr=2,hold_event=15,held_stamp='same',started=1800000000)
    issue=dict(number=1,title='a',body='b',labels=[dict(name=k) for k in ('bug','ready-fix','hold')],
               state='open',locked=False,assignees=[],updated_at='same',comments=1)
    comment=dict(user=dict(login='ivanarama'),author_association='OWNER',
                 created_at='2026-01-01T00:00:00Z',updated_at='2026-01-01T00:00:00Z',
                 body='**Триаж.**\n<!-- pp:triage -->')
    monkeypatch.setattr(r.t,'github',lambda url: [comment] if '/comments?' in url else issue)
    assert not r.snapshot(dict(row,started=1))
    assert r.snapshot(row)
    assert r.snapshot(dict(row,pr=None)) is None
    assert r.snapshot(dict(row,held_stamp='old')) is None
    issue['labels'].append(dict(name='needs-decision'))
    assert not r.snapshot(row)


def test_progress_has_no_reports_or_unsupported_credits():
    from promptpilot.pool_team import evidence_progress
    db = sqlite3.connect(':memory:')
    assert evidence_progress(db,0) == {}
    job = sample(db)
    req = dict(job=job,token="token",action="claim",base="base")
    assert r.transact(db,req)
    assert evidence_progress(db,0) == {r.REPO:{"running":1}}
    assert r.transact(db,dict(req,action="finish",result="manual",proof={"reason":"private"}))
    assert evidence_progress(db,0) == {r.REPO:{"manual":1}}


def test_error_recovery_only_once_same_snapshot():
    db=sqlite3.connect(':memory:')
    job=sample(db)
    req=dict(job=job,token="lease",action="claim",base="base")
    assert r.transact(db,req)
    retry=dict(req,action="retry",token="other")
    assert not r.transact(db,retry)
    assert r.transact(db,dict(req,action="finish",result="error",proof={}))
    assert not r.transact(db,dict(action="inspect_error",id=job["id"],base="new"))
    assert r.transact(db,dict(action="inspect_error",id=job["id"],base="base"))==job
    assert not r.transact(db,dict(retry,base="new"))
    assert r.transact(db,retry)
    assert not r.transact(db,dict(req,action="finish",result="manual",proof={}))
    assert r.transact(db,dict(retry,action="finish",result="error",proof={}))
    assert not r.transact(db,retry)


def test_no_model_when_code_changed_and_do_not_stall_next_job():
    db=sqlite3.connect(':memory:')
    job=sample(db)
    req=dict(job=job,token="lease",action="claim",base="base")
    db.execute("UPDATE jobs SET stage='triage' WHERE id=3")
    db.commit()
    assert r.transact(db,req)
    assert r.transact(db,None) is None
    assert r.transact(db,dict(req,action="finish",result="changed",proof={}))
    assert r.transact(db,None)['id']==3
    assert db.execute('SELECT state FROM jobs WHERE id=2').fetchone()[0]=='submitted'


def test_no_model_needed_saves_atomic_skip_without_lease_or_credit():
    db=sqlite3.connect(':memory:')
    job=sample(db)
    req=dict(job=job,token="lease",action="skip",base="base")
    assert not r.transact(db,dict(req,result="double"))
    assert r.transact(db,dict(req,result="changed"))
    assert not r.transact(db,dict(req,result="changed"))
    assert db.execute("SELECT finished FROM team_evidence").fetchone()[0] is not None
    assert db.execute('SELECT state FROM jobs WHERE id=2').fetchone()[0]=='submitted'
