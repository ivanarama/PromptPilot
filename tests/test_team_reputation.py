import sqlite3

import pytest

from promptpilot import pool_team as team
from tools import team_accept as qa


def test_stage_reputation_only_final_decisions(tmp_path):
    broker = team.Team(tmp_path/"test.sqlite")
    repo = "example/repo"
    offer = broker.call("invite", dict(repo=repo,login="helper",stages=["plan","review"],capacity=40))
    token = broker.call("join",dict(login="helper"),bearer=offer["invitation"])["token"]
    with sqlite3.connect(broker.path) as db:
        for i,state in enumerate(["accepted"]*9+["cancelled","quarantine","submitted","rejected"]):
            db.execute("INSERT INTO jobs(repo,stage,number,state,member) VALUES(?,?,?,?,1)",
                       (repo,"review",i+1,state))
        db.execute("INSERT INTO jobs(repo,stage,number,state,member) VALUES(?,?,?,?,1)",(repo,"plan",40,"accepted"))
        db.execute("INSERT INTO assessments VALUES (1,'double',10)")
    ratings = broker.call("history",{},bearer=token)["reputation"]
    assert ratings == broker.call("status",{})["members"][0]["reputation"]
    assert ratings == [dict(stage="plan",accepted=1,rejected=0,percent=None,double_checked=0),
                       dict(stage="review",accepted=9,rejected=1,percent=90,double_checked=1)]
    with sqlite3.connect(broker.path) as db:
        job = qa.queue(db,repo)
        assert qa.needs_second(job)
        with pytest.raises(ValueError):
            qa.queue(db,repo,dict(job=job,reason="checked"))


def test_double_check_policy():
    for n in range(10):
        assert qa.needs_second(dict(accepted=n,rejected=0))
    assert not qa.needs_second(dict(accepted=10,rejected=1))
    assert qa.needs_second(dict(accepted=9,rejected=2))
    assert qa.needs_second(dict(accepted=12,rejected=0))


def test_disagreement_requires_owner(monkeypatch):
    quote = "function validateInput(value) { return value >= 0; }"
    job = dict(stage="review",number=33,revision="a"*40,report="report "*50,accepted=1,rejected=0)
    monkeypatch.setattr(qa,"context",lambda j:quote)
    monkeypatch.setattr(qa,"evidence",lambda j:{"revision":"a"})
    calls = []
    def judge(payload, model, challenge=False, deep=False):
        calls.append(challenge)
        assert "accepted" not in payload and "result" not in payload
        return dict(result="manual" if challenge else "checked",quote=quote)
    monkeypatch.setattr(qa,"judge",judge)
    assert qa.evaluate(job) == "disagree"
    assert calls == [False,True]
    monkeypatch.setattr(qa,"judge",lambda *a,**kw:dict(result="checked",quote=quote))
    assert qa.evaluate(job) == "double"
