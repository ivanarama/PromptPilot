import sqlite3
import subprocess
from promptpilot import pool_team, team_worker
from tools import team_refill as mod


def test_wake_review_without_blocking_on_triage(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from tools import team_watch
    monkeypatch.setattr(team_watch,'root',tmp_path)
    monkeypatch.setitem(sys.modules,'team_refill',mod)
    monkeypatch.setitem(sys.modules,'team_accept',SimpleNamespace(github=None))
    monkeypatch.setattr(mod,'renew_reviews',lambda host, gh: [123])
    state=dict(review_due=True,requests=[])
    team_watch.wake(state,'host')
    assert 'renewed' not in state
    (tmp_path/'enable-prechecks').touch()
    team_watch.wake(state,'host')
    assert state['renewed']==[123]
    state=dict(review_due=False,requests=[dict(age=5,last='empty',eligible=0,requested=['review'])])
    team_watch.wake(state,'host')
    assert state['renewed']==[123]


def test_review_reserve_and_waits(tmp_path, monkeypatch):
    import json
    b = pool_team.Team(tmp_path/'db')
    repo = mod.REPO
    inv=b.call('invite',dict(repo=repo,login='helper',stages=['review'],capacity=4))
    key=b.call('join',dict(login='helper'),bearer=inv['invitation'])['token']
    b.call('feed',dict(repo=repo,stage='review',enabled=True))
    now=int(mod.time.time())
    with sqlite3.connect(b.path) as db:
        db.execute('CREATE TABLE catalog(repo, captured, entries)')
        db.execute('INSERT INTO catalog VALUES(?,?,?)',(repo,now-500,json.dumps(dict(review=[5,6,-7]))))
        db.execute('INSERT INTO team_exclusions VALUES(?,?,?,?)',(repo,'review',6,'hold'))
        db.commit()
        assert mod.review_buffer(db)==[5]
        assert not mod.review_buffer(db,(now-150,[5]))
        for offset in [0,60]:
            monkeypatch.setattr(mod.time,'time',lambda: now+offset)
            assert b.call('claim',dict(stages=['review']),bearer=key)['wait']=='empty'
        status=lambda: b.call('status',{})['supply'][repo]
        assert status()['longest']==60 and status()['waiting']==1
        assert mod.review_buffer(db,(now,[5,6]))==[5]
        assert status()['waiting']==0 and status()['ready']['review']==1
        assert not mod.review_buffer(db,(now,[5]))
        monkeypatch.setattr(mod.time,'time',lambda: now+170)
        assert mod.review_buffer(db,(now+170,[5]))==[5]
        assert b.call('claim',dict(stages=['review']),bearer=key)['number']==5
        assert not mod.review_buffer(db,(now+170,[5]))
        assert db.execute('select count(*) from jobs').fetchone()[0]==1


def test_coordinator_reviews_paginate_and_avoid_occupied_pr(tmp_path):
    import json
    b=pool_team.Team(tmp_path/"db")
    repo=mod.REPO
    b.call("feed",dict(repo=repo,stage="review",enabled=True))
    src=tmp_path/"catalog.db"
    with sqlite3.connect(src) as db:
        db.execute("create table catalog(repo,captured,entries)")
        db.execute("create table runs(repo,number,finished)")
        db.execute("insert into catalog values(?,?,?)",(repo,int(mod.time.time()),json.dumps({"review":[2,3,4]})))
        db.execute("insert into runs values(?,3,null)",(repo,))
    calls=[]
    def github(path):
        calls.append(path)
        if path.endswith("page=1"):
            return [dict(number=n) for n in range(100,200)]
        row=dict(number=2,state='open',draft=False,labels=[],user=dict(login="ivanarama"),
                 base=dict(ref='main',repo=dict(full_name=repo,private=False)),
                 head=dict(repo=dict(full_name=repo)))
        return [row,dict(row,number=3),dict(row,number=4,draft=True)]
    with sqlite3.connect(b.path,uri=True) as db:
        assert mod.coordinator_reviews(db,github,src)==[2]
        assert len(calls)==2
        assert not mod.review_buffer(db)
        assert db.execute("select number from jobs").fetchall()==[(2,)]


def test_conflict_withdraws_only_unclaimed_automatic_reviews(tmp_path):
    import json
    b=pool_team.Team(tmp_path/"db")
    repo=mod.REPO
    b.call("feed",dict(repo=repo,stage="review",enabled=True))
    now=int(mod.time.time())
    src=tmp_path/"catalog.db"
    with sqlite3.connect(src) as db:
        db.execute("create table catalog(repo,captured,entries)")
        db.execute("create table runs(repo,number,finished)")
        db.execute("insert into catalog values(?,?,?)",(repo,now,json.dumps({"review":[1,2,3]})))
    mirror=dict(repo=repo,mode='app',captured=now,scanned=4,generation=4,rows={
        str(i):dict(number=i,pr=True,head='a'*40,merge_state='DIRTY',draft=False,labels=[])
        for i in (1,2,3)})
    with sqlite3.connect(b.path,uri=True) as db:
        db.executemany("""insert into jobs(repo,stage,number,state,created,automatic)
                          values(?,'review',?,?,?,?)""",
                       [(repo,1,'queued',now,1),(repo,2,'queued',now,0),(repo,3,'running',now,1)])
        db.commit()
        def github(path):
            raise AssertionError("no eligible candidates")
        assert not mod.coordinator_reviews(db,github,src,dict(mirror,captured=now-901))
        assert db.execute("select state from jobs where number=1").fetchone()[0]=='queued'
        assert not mod.coordinator_reviews(db,github,src,dict(mirror,generation=5))
        assert db.execute("select number,state from jobs order by number").fetchall()==[
            (1,'cancelled'),(2,'queued'),(3,'running')]


def test_empty_integrating_catalog_only_offers_current_public_advisories(tmp_path):
    import json
    b=pool_team.Team(tmp_path/"db")
    repo=mod.REPO
    b.call("feed",dict(repo=repo,stage="review",enabled=True))
    now=int(mod.time.time())
    src=tmp_path/"catalog.db"
    stages={k:dict(items=[[i,2,0,0] for i in ids]) for k,ids in
            dict(review=range(1,12),human=[6],ship=[7],merge=[8]).items()}
    mirror=dict(repo=repo,mode='app',captured=now,scanned=4,generation=4,rows={
        str(i):dict(number=i,pr=True,head='a'*40,ci='SUCCESS',draft=False,labels=[],
                    merge_state='CLEAN') for i in range(1,12)})
    mirror['rows']['3']['merge_state']='DIRTY'
    mirror['rows']['4']['ci']='PENDING'
    mirror['rows']['5']['labels']=['hold']
    with sqlite3.connect(src) as db:
        db.execute("create table catalog(repo,captured,producer,entries)")
        db.execute("create table intake(name,captured,report)")
        db.execute("create table runs(repo,number,finished)")
        db.execute("insert into catalog values(?,?,?,?)",(repo,now,'mac',json.dumps({"review":[]})))
        db.execute("insert into intake values(?,?,?)",('mac',now-1,json.dumps(dict(stages=stages))))
        db.execute("insert into runs values(?,9,null)",(repo,))
    calls=[]
    def github(path):
        calls.append(path)
        return [dict(number=i,state='open',draft=False,labels=[],user=dict(login="ivanarama"),
                     locked=i==10,assignees=[],base=dict(ref='main',repo=dict(full_name=repo,private=False)),
                     head=dict(repo=dict(full_name=repo),sha=('b' if i==2 else 'a')*40))
                for i in range(1,12)]
    with sqlite3.connect(b.path,uri=True) as db:
        db.execute("insert into team_exclusions values(?,?,?,?)",(repo,'review',11,'hold'))
        db.commit()
        assert not mod.coordinator_reviews(db,github,src,mirror)
        with sqlite3.connect(src) as p:
            p.execute("update intake set captured=?",(now,))
        for bad in (dict(generation=5),dict(captured=now-901),dict(failure='timeout')):
            assert not mod.coordinator_reviews(db,github,src,dict(mirror,**bad))
        assert not calls
        assert mod.coordinator_reviews(db,github,src,mirror)==[1]
        assert db.execute("select stage,number,state from jobs").fetchall()==[('review',1,'queued')]
        with sqlite3.connect(src) as p:
            p.executemany("insert into runs values(?,?,null)", [(repo,n) for n in (1,12,13)])
        db.execute("""insert into jobs(repo,stage,number,state,created,automatic)
                    values(?,'review',12,'queued',?,0),(?,'review',13,'running',?,1)""",
                   (repo,now,repo,now))
        db.commit()
        assert not mod.coordinator_reviews(db,github,src,mirror)
        assert db.execute("select number,state from jobs order by number").fetchall()==[
            (1,'cancelled'),(12,'queued'),(13,'running')]


def test_managed_triage(tmp_path):
    b=pool_team.Team(tmp_path/"db")
    repo=mod.REPO
    inv=b.call("invite",dict(repo=repo,login="helper",stages=["triage"],capacity=3))
    token=b.call("join",dict(login="helper"),bearer=inv["invitation"])["token"]
    with sqlite3.connect(b.path) as db:
        assert not mod.manage(db,[2])
        b.call("feed",dict(repo=repo,stage="triage",enabled=True))
        db.execute("insert into team_exclusions values(?,?,?,?)",(repo,"plan",3,"PR"))
        db.commit()
        assert mod.manage(db,[3,4,4,5,6,7,8,9])==dict(added=[4,5,6,7,8])
        assert not mod.manage(db,[9])
        assert b.call("claim",dict(stages=["triage"]),bearer=token)["number"]==4
        db.execute("update jobs set state='submitted' where number=4")
        db.commit()
        assert mod.manage(db,[4,9])==dict(added=[9])
        b.call("feed",dict(repo=repo,stage="triage",enabled=False))
        assert not mod.manage(db,[9])
        assert list(db.execute("select number,state from jobs order by id"))==[(4,"submitted")]+[(i,"cancelled") for i in range(5,10)]


def test_buffer_for_returning_volunteers_excludes_fix_board(tmp_path):
    b=pool_team.Team(tmp_path/"db")
    repo=mod.REPO
    inv=b.call("invite",dict(repo=repo,login="helper",stages=["triage"],capacity=3))
    b.call("join",dict(login="helper"),bearer=inv["invitation"])
    b.call("feed",dict(repo=repo,stage="triage",enabled=True))
    with sqlite3.connect(b.path) as db:
        db.execute("update members set seen=seen-7200")
        db.execute("insert into fix_board(repo,number,title,stamp,valid) values(?,1,'a','b',1)",(repo,))
        db.commit()
        assert mod.manage(db)["needed"] == 3
        assert not mod.manage(db)
        assert mod.manage(db,[1,2,3,4,5])==dict(added=[2,3,4])
        assert not mod.manage(db)
        db.execute("update members set seen=seen-86400")
        db.execute("update jobs set state='cancelled'")
        db.commit()
        assert not mod.manage(db)


def test_coordinator_buffer_and_windows_failover(tmp_path):
    b=pool_team.Team(tmp_path/"db")
    repo=mod.REPO
    inv=b.call("invite",dict(repo=repo,login="helper",stages=["triage"],capacity=3))
    b.call("join",dict(login="helper"),bearer=inv["invitation"])
    b.call("feed",dict(repo=repo,stage="triage",enabled=True))
    def github(path):
        if path=="repos/"+repo:
            return {"private": False}
        if path.startswith("search/"):
            assert path.endswith("%2342")
            return {"incomplete_results": False, "total_count": 0}
        if "matching-refs" in path or "/comments" in path:
            return []
        row=dict(labels=[dict(name="bug"),dict(name="ready-fix")],state="open",assignees=[],
                 number=42,title="format",body="internal/format/fmt.go:123")
        return [dict(row,number=43),row] if "issues?" in path else row
    with sqlite3.connect(b.path) as db:
        def send(candidates=None):
            return mod.manage(db,candidates,coordinator=True)
        assert mod.offer_prechecks(send,github,tmp_path/"cursor",[43],budget=1)==[42]
        assert not mod.manage(db)
        db.execute("update team_precheck_service set seen=seen-361")
        db.commit()
        assert mod.manage(db)["needed"]==4


def test_only_unassigned_public_bugs():
    good=dict(title="rounding",state="open",labels=[dict(name="ready-fix"),dict(name="bug")],assignees=[])
    assert mod.eligible(good)
    assert not mod.eligible(dict(good,assignees=[{}]))
    assert not mod.eligible(dict(good,labels=good["labels"]+[dict(name="hold")]))
    assert not mod.eligible(dict(good,title="пароль"))


def test_verified_blob_only(tmp_path):
    def git(*args):
        subprocess.run(["git",*args],cwd=tmp_path,check=True)
    git("init")
    (tmp_path/"internal").mkdir()
    f=tmp_path/"internal/code.go"
    f.write_text("original")
    git("add","internal")
    git("-c","user.name=Test","-c","user.email=test@example.org","commit","-m","example")
    f.write_text("local")
    assert team_worker.source_evidence(tmp_path,"internal/code.go:1 internal/../other.go:1 internal/missing.go:1")==[
        ["internal/code.go",1,["original"]]]


def test_demand_and_second_pass(tmp_path):
    from tools import team_second, team_watch
    b = pool_team.Team(tmp_path / "team.sqlite")
    inv = b.call("invite",dict(repo=mod.REPO, login="helper", stages=["triage"], capacity=3))
    token = b.call("join",dict(login="helper"),bearer=inv["invitation"])["token"]
    with sqlite3.connect(b.path) as db:
        assert b.call("claim",dict(stages=["triage"]),bearer=token)=={"wait":"empty"}
        assert team_watch.sample(db)["requests"][0]["last"]=="empty"
        b.call("offer",dict(repo=mod.REPO,stage="triage",number=5))
        assert team_watch.sample(db)["requests"][0]["eligible"]==1
        b.call("claim",dict(stages=["triage"]),bearer=token)
        assert team_watch.sample(db)["requests"][0]["last"]=="issued"
        db.execute("update jobs set state='submitted',report='first',revision=?",("a"*40,))
        db.execute("insert into assessments select id,'manual',42 from jobs")
        db.commit()
        assert team_second.select_job(db) is None
        assert team_second.select_job(db,triage=True)["stage"]=="triage"
        db.execute("update jobs set stage='plan'")
        db.commit()
        job=team_second.select_job(db)
        db.execute("update jobs set report='changed'")
        db.commit()
        assert not team_second.select_job(db,dict(job=job,result="double"))
        job=team_second.select_job(db)
        assert team_second.select_job(db,dict(job=job,result="disagree"))
        assert team_second.select_job(db) is None
        assert db.execute("select state from jobs").fetchone()[0]=="submitted"


def test_source_in_visible_issue_or_selected_comments():
    assert mod.has_source({"body":"internal/ui/static/managed.js:2581"}, [])
    assert mod.has_source({}, [{"body":"cmd/check/main.go:42"}])
    assert not mod.has_source({"body":"internal/../outside.go:16"}, [])
    assert not mod.has_source({}, [{}]*3 + [{"body":"internal/hidden.go:1"}] + [{}]*3)
    assert not mod.has_source({}, [{"body":"x"*3001+" internal/not_seen.go:3"}])
    assert mod.eligible(dict(title="Export",state="open",assignees=[],
                             labels=[dict(name=i) for i in ("bug","ready-fix","queue:p2")]))


def test_approved_precheck_is_read_only_scoped_and_fenced(tmp_path):
    stamp = "2026-12-26T00:00:00Z"
    obj = dict(number=17, title="DSL", state="open", assignees=[], locked=False, comments=1,
               updated_at=stamp, labels=[dict(name=x) for x in ("approved", "decision:1", "bug")])
    offers = []

    def attempt(delta=None, ref=None, linked=0, skip=False):
        reads = []
        def github(path):
            if path == "repos/" + mod.REPO:
                return {"private": False}
            if path.endswith("/issues/17"):
                reads.append(path)
                return {**obj, **(delta if len(reads) > 1 and delta else {})}
            if "search/issues" in path:
                return dict(incomplete_results=False, total_count=linked)
            if "matching-refs" in path:
                return [1] if ref and ref in path else []
            if "/comments?" in path:
                return [dict(body="internal/ui/form.go:10")]
            assert "labels=bug,ready-fix" in path
            return []

        def send(nums=None):
            if nums is None:
                return dict(skip=[17] if skip else [], needed=1)
            offers.extend(nums)
            return dict(added=nums)
        return mod.offer_prechecks(send, github, tmp_path/"c", [], 3, nominated={"17": stamp})

    for change in (dict(updated_at="new"), dict(locked=True), dict(state="closed"),
                   dict(assignees=[{}]), dict(number=18)):
        assert not attempt(change)
    for label in ("hold", "manual", "needs-decision", "in-work", "plan-needed", "ready-fix", "queue:p0"):
        assert not attempt(dict(labels=obj["labels"] + [dict(name=label)]))
    assert not attempt(ref="plan/")
    assert not attempt(ref="fix/")
    assert not attempt(linked=1)
    assert not attempt(skip=True)
    assert offers == []
    assert attempt() == [17]
    assert offers == [17]


def test_returning_buffer_one_per_account_and_no_spend_when_idle(tmp_path):
    team = pool_team.Team(tmp_path/"returning.db")
    repo = mod.REPO
    team.call("feed",dict(repo=repo,stage="triage",enabled=True))
    for name in ("one","two","three","four","five"):
        inv = team.call("invite",dict(repo=repo,login=name,stages=["triage"],capacity=3))
        team.call("join",dict(login=name),bearer=inv["invitation"])
    with sqlite3.connect(team.path) as db:
        db.execute("UPDATE members SET seen=seen-172800")
        db.execute("UPDATE members SET login='ONE' WHERE login='five'")
        db.commit()
        assert mod.manage(db) == {}
        db.execute("UPDATE members SET seen=seen+165600 WHERE login='two'")
        db.commit()
        assert mod.manage(db)["needed"] == 4
        assert mod.manage(db,[11,12,13,14,15]) == dict(added=[11,12,13,14])
