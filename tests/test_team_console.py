import sys

import pytest
from promptpilot import team_worker as worker, team_dashboard as dash, pool_team as team


class BrokenStream:
    def write(self, text):
        raise OSError(22, "Invalid argument")

    def flush(self):
        raise BrokenPipeError()


@pytest.mark.parametrize("dashboard", [True, False])
def test_broken_stdout_does_not_strand_lease(tmp_path, monkeypatch, dashboard):
    broker = team.Team(tmp_path/"team.db")
    repo = "example/demo"
    invite = broker.call("invite", dict(login="helper", repo=repo, stages=["plan"], capacity=1))
    token = broker.call("join", dict(login="helper"), bearer=invite["invitation"])["token"]
    config = dict(repo=repo, login="helper", stages="plan", token=token)
    broker.call("offer", dict(repo=repo, stage="plan", number=2655))
    monkeypatch.setattr(worker,"call",lambda cfg,action,**data: broker.call(action,data,bearer=token))
    monkeypatch.setattr(worker,"execute",lambda *args:dict(revision="b"*40,report="example"))
    monkeypatch.setattr(worker,"login",lambda:"helper")
    monkeypatch.setattr(dash.limits,"guarded",lambda root,poll,*args:poll(lambda:None))
    panel = dash.Panel(tmp_path,config)
    with monkeypatch.context() as m:
        m.setattr(sys,"stdout",BrokenStream())
        if dashboard:
            panel.run(1)
        else:
            assert worker.once(config,["plan"],None,False) == "submitted"
        assert worker.once(config,["plan"],None,False) == "limit"
    assert broker.call("status",{})["jobs"][0]["state"] == "submitted"


def test_start_failure_notifies_coordinator(monkeypatch):
    events = []
    def call(cfg, action, **kwargs):
        events.append(action)
        return dict(lease="a"*43,stage="review",number=12)
    monkeypatch.setattr(worker,"call",call)
    def fail(self):
        raise RuntimeError("no threads")
    monkeypatch.setattr(worker.threading.Thread,"start",fail)
    with pytest.raises(RuntimeError,match="no threads"):
        worker.once({},["review"],None,False)
    assert events == ["claim","fail"]


def test_os_error_has_context_not_path(tmp_path, monkeypatch):
    panel=dash.Panel(tmp_path,dict(login="helper",repo="example/demo",stages="review"))
    monkeypatch.setattr(dash.limits,"guarded",lambda root,poll,*args:poll(lambda:None))
    def broken_login():
        worker.progress("gh api")
        raise FileNotFoundError(2,"sensitive","secret/path")
    monkeypatch.setattr(worker,"login",broken_login)
    panel.run(1)
    assert "gh api" in panel.message and "код ОС 2" in panel.message
    assert "secret" not in panel.message and "sensitive" not in panel.message
