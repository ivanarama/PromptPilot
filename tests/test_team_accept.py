import sqlite3
import pytest
from promptpilot import pool_team as team, team_worker as worker, team_dashboard as dashboard
from tools import team_accept as qa


def test_accept_is_scoped_and_compare_and_set(tmp_path):
    repo = "example/demo"
    path = tmp_path/"team.sqlite"
    b = team.Team(path)
    invite = b.call("invite",dict(login="alex",repo=repo,stages=["review","plan"],capacity=2))
    t = b.call("join",dict(login="alex"),bearer=invite["invitation"])["token"]
    b.call("offer",dict(repo=repo,stage="review",number=33))
    lease = b.call("claim",dict(stages=["review"]),bearer=t)["lease"]
    b.call("submit",dict(lease=lease,revision="a"*40,report="private report"),bearer=t)
    with sqlite3.connect(path) as db:
        assert qa.queue(db,"another/project") is None
        job = qa.queue(db,repo)
        assert not qa.queue(db,repo,dict(job=dict(job,revision="b"*40),reason="double"))
        assert qa.queue(db,repo,dict(job=job,reason="double"))
        assert not qa.queue(db,repo,dict(job=job,reason="double"))
    result = b.call("history",dict(details=True),bearer=t)
    assert "plan" in result["stages"]
    assert result["jobs"][0]["state"] == "accepted"
    assert result["jobs"][0]["reason"] == "double"
    assert "private report" not in str(result)


def test_unverified_quote_or_changed_head_is_not_accepted(monkeypatch):
    item = dict(accepted=9,rejected=1,stage="review",number=33,revision="a"*40,report="report "*50)
    source = "return value >= 0 && value < 100"
    monkeypatch.setattr(qa,"context",lambda j:source)
    monkeypatch.setattr(qa,"evidence",lambda j:{"revision":"a"})
    monkeypatch.setattr(qa,"judge",lambda *a:dict(result="checked",quote="invented quote about value"))
    assert qa.evaluate(item) == "manual"
    monkeypatch.setattr(qa,"judge",lambda *a:dict(result="checked",quote=source))
    item.update(accepted=10)
    assert qa.evaluate(item) == "checked"
    iterator = iter([{"revision":"a"},{"revision":"b"}])
    monkeypatch.setattr(qa,"evidence",lambda j:next(iterator))
    assert qa.evaluate(item) == "stale"
    assert qa.evaluate(dict(item,stage="fix")) == "draft"


def test_fix_permission_is_not_consent(tmp_path, monkeypatch):
    cfg = dict(repo="example/demo",stages="fix,plan,review",login="helper")
    panel = dashboard.Panel(tmp_path,cfg)
    assert panel.stages == ["plan","review"]
    with pytest.raises(ValueError):
        panel.action("start",dict(count=1,stage="fix"))
    monkeypatch.setattr(worker,"call",lambda *a,**kw:pytest.fail("unexpected claim"))
    with pytest.raises(ValueError):
        worker.once(cfg,["fix"],None,False)
    monkeypatch.setattr(worker,"fork_name",lambda *a: (_ for _ in ()).throw(ValueError()))
    with pytest.raises(ValueError):
        worker.once(cfg,["fix"],None,True)


def test_reviewed_is_skipped_before_generation(monkeypatch):
    monkeypatch.setattr(worker,"api",lambda path:dict(number=3011,state="open",draft=False,
                                                         labels=[dict(name="reviewed")]))
    with pytest.raises(worker.Outdated):
        worker.target("ivanarama/onebase",3011,"review")


def test_advisory_is_opt_in_and_skips_duplicates(tmp_path):
    b = team.Team(tmp_path/"pilot.sqlite",public_repo="example/demo",advisory=True)
    token = team.secrets.token_urlsafe(32)
    req = dict(repo="example/demo",code=None,login="helper")
    assert b.call("pair",req,bearer=token)["stages"] == "review,plan,triage"
    m = b.call("status",{})["members"][0]
    b.call("approve",dict(id=m["id"],fingerprint=m["fingerprint"]))
    for n in [1,2]:
        b.call("offer",dict(repo=req["repo"],stage="plan",number=n))
    with sqlite3.connect(b.path) as db:
        db.execute("insert into team_exclusions values('example/demo','plan',1,'existing PR')")
    assert b.call("claim",dict(stages=["plan"]),bearer=token)["number"] == 2
