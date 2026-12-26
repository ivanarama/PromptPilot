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
        assert mod.manage(db,[3,4,4,5,6])==dict(added=[4,5])
        assert not mod.manage(db,[6])
        assert b.call("claim",dict(stages=["triage"]),bearer=token)["number"]==4
        b.call("feed",dict(repo=repo,stage="triage",enabled=False))
        assert not mod.manage(db,[6])
        assert list(db.execute("select number,state from jobs order by id"))==[(4,"running"),(5,"cancelled")]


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
