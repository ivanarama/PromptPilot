import sqlite3
import subprocess
from promptpilot import pool_team, team_worker
from tools import team_refill as mod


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
