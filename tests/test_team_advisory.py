import sqlite3
import time

from promptpilot.pool_team import SCHEMA
from tools.team_advisory import REPO, allowed, transaction


def test_advisory_gates():
    plan=dict(state='open',assignees=[],labels=[dict(name='approved'),dict(name='plan-needed')])
    assert allowed(plan,'plan')
    assert not allowed(dict(plan,labels=plan['labels']+[dict(name='hold')]),'plan')
    repo=dict(full_name=REPO)
    item=dict(plan,labels=[],draft=False,base=dict(ref='main',repo=repo),head=dict(repo=repo),
              changed_files=1,additions=12,deletions=2)
    assert allowed(item,'review')
    assert not allowed(dict(item,mergeable=False),'review')
    assert not allowed(dict(item,mergeable_state='dirty'),'review')
    assert not allowed(dict(item,draft=True),'review')
    assert not allowed(dict(item,labels=[dict(name='pilot:c195')]),'review')
    assert not allowed(dict(item,head=dict(repo=None)),'review')


def test_preserve_history_and_respect_demand():
    db=sqlite3.connect(':memory:')
    db.executescript(SCHEMA)
    now=int(time.time())
    db.execute("""INSERT INTO jobs(id,repo,stage,number,revision,state,created,report)
        VALUES(1,?,'triage',9,?,'submitted',?,'original')""",(REPO,'a'*40,now))
    db.execute("INSERT INTO assessments VALUES(1,'manual',?)",(now,))
    db.execute("""INSERT INTO members(id,login,repo,stages,expires,credential,capacity)
        VALUES(2,'tester',?,'review',?,'test',3)""",(REPO,now+600))
    db.execute("INSERT INTO team_demand VALUES(2,'review',?,'empty',?,1,NULL)",(now,now))
    db.execute("INSERT INTO feeds VALUES(?,'review')",(REPO,))
    db.execute("INSERT INTO team_exclusions VALUES(?,'review',12,'busy')",(REPO,))
    db.commit()
    state=transaction(db,REPO)
    row=state['pending'][0]
    assert state['requested']==['review']
    changes=dict(obsolete=[(row,'b'*40)],offers=[('review',11,now),('review',12,now),
                 ('review',13,now-300),('plan',14,now)])
    assert transaction(db,REPO,changes)==dict(superseded=[1],added=[['review',11]])
    assert transaction(db,REPO,changes)==dict(superseded=[],added=[])
    assert db.execute("SELECT report,state FROM jobs WHERE id=1").fetchone()==('original','submitted')
    assert db.execute("SELECT previous FROM team_superseded").fetchone()==('manual',)
    assert db.execute("SELECT reason FROM assessments").fetchone()==('stale',)

