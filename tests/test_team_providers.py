import json
import subprocess
import time

import pytest
from promptpilot import team_dashboard as dash, team_providers as p, team_limits as limits, team_worker as w


def test_claude_reserves_do_not_use_codex(tmp_path, monkeypatch):
    monkeypatch.setattr(limits,"read_quota",lambda: pytest.fail("Codex consulted"))
    future = int(time.time()) + 1000
    def write(percent):
        p.record_claude(tmp_path,{"secret":"private","rate_limits":{
            "five_hour":dict(used_percentage=1,resets_at=future),
            "seven_day":dict(used_percentage=percent,resets_at=future)}})
    def guard(confirmed=False):
        return limits.guarded(tmp_path,lambda charge:charge() or "ok","claude",confirmed,True)
    write(30)
    assert "private" not in (tmp_path/"claude-limits.json").read_text()
    assert guard(True) == "reserve_week"
    write(10)
    assert guard() == "ok"
    assert guard() == "quota unknown"
    write(1)
    monkeypatch.setattr(p.time,"time",lambda:future-500)
    assert guard() == "quota unknown"


def test_outside_once_keeps_daily_limit_and_policy(tmp_path,monkeypatch):
    original = limits.settings(tmp_path)
    limits.save_settings(tmp_path,dict(original,daily=1),original)
    monkeypatch.setattr(limits,"in_hours",lambda *a:False)
    monkeypatch.setattr(limits,"read_quota",lambda:pytest.fail("Codex consulted"))
    poll = lambda charge: charge() or "done"
    assert limits.guarded(tmp_path,poll,"opencode",True)=="outside local hours"
    assert limits.guarded(tmp_path,poll,"opencode",False,True)=="quota unknown"
    assert limits.guarded(tmp_path,poll,"opencode",True,True)=="done"
    assert limits.guarded(tmp_path,poll,"opencode",True)=="outside local hours"
    assert limits.guarded(tmp_path,poll,"opencode",True,True)=="daily limit"
    assert limits.settings(tmp_path)["hours"]==original["hours"]


def test_dashboard_settings_and_restrictions(tmp_path,monkeypatch):
    panel=dash.Panel(tmp_path,dict(login="demo",repo="example/demo",stages="review,fix"))
    old=panel.snapshot()["policy"]
    new=dict(old,hours="00:00-24:00")
    assert panel.action("settings",dict(policy=new,previous=old))["outside"] is False
    with pytest.raises(ValueError):
        panel.action("settings",dict(policy=old,previous=old))
    with pytest.raises(ValueError):
        panel.action("settings",dict(policy=dict(new,hours="25:00-26:00"),previous=new))
    monkeypatch.setattr(p.shutil,"which",lambda name:name)
    for data in [dict(count=2,outside=True),dict(count=2,provider="claude"),
                 dict(count=1,provider="opencode"),dict(count=1,provider="claude",stage="fix"),
                 dict(count=1,provider="codex",confirmed=True)]:
        with pytest.raises(ValueError):
            panel.action("start",data)


def test_adapters(tmp_path,monkeypatch):
    monkeypatch.setenv("GH_TOKEN","secret")
    monkeypatch.setenv("PP_TEST","secret")
    monkeypatch.setattr(p.shutil,"which",lambda name:name)
    folder=tmp_path/"checkout"
    folder.mkdir()
    (folder/".opencode").mkdir()
    (folder/"opencode.json").write_text("{}")
    (folder/"sample.go").write_text("package main")
    def run(cmd,**opts):
        assert "GH_TOKEN" not in opts["env"] and "PP_TEST" not in opts["env"]
        if cmd[0]=="claude":
            assert "--restricted" in cmd and "--safe-mode" in cmd and "--strict-mcp-config" in cmd
            text=json.dumps(dict(result="report",subtype="success"))
        else:
            assert cmd[0]=="opencode" and "vendor/model" in cmd
            assert (opts["cwd"]/"sample.go").exists() and not (opts["cwd"]/"opencode.json").exists()
            assert json.loads(opts["env"]["OPENCODE_CONFIG_CONTENT"])["permission"]["*"]=="deny"
            text='{"type":"text","part":{"text":"report"}}\n{"type":"step_finish","part":{"reason":"stop"}}'
        return subprocess.CompletedProcess(cmd,0,text.encode())
    monkeypatch.setattr(subprocess,"run",run)
    assert p.generate("claude",None,folder,"test")=="report"
    assert p.generate("opencode","vendor/model",folder,"test")=="report"
    with pytest.raises(RuntimeError):
        p.answer("opencode",'{"type":"text","part":{"text":"partial"}}')
    with pytest.raises(ValueError):
        p.validate("opencode","provider/model&command")


@pytest.mark.parametrize("flags",[["--auto"],["--batch","2"],["--once","--stages","fix","--publish-drafts"]])
def test_alternate_cli_never_auto(monkeypatch,flags):
    monkeypatch.setattr(w.sys,"argv",["pp-team","--provider","claude"]+flags)
    with pytest.raises(SystemExit) as exc:
        w.main()
    assert exc.value.code==2


def test_heartbeat_retries_only_transient_errors(monkeypatch):
    from threading import Event
    delays = []
    stop = Event()
    monkeypatch.setattr(stop,"wait",lambda n:delays.append(n))
    def beat(*args,**kwargs):
        if len(delays)==1:
            raise TimeoutError()
        return {"ok":True}
    monkeypatch.setattr(w,"call",beat)
    lost = Event()
    w.renew({}, "lease",stop,lost)
    assert delays == [0,3] and not lost.is_set()
    def revoked(*args,**kwargs):
        raise w.HTTPError("test",403,"revoked",None,None)
    monkeypatch.setattr(w,"call",revoked)
    with pytest.raises(w.HTTPError):
        w.renew({}, "lease",stop,lost)
    assert delays == [0,3,0]
    monkeypatch.setattr(w,"call",lambda *a,**kw: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(RuntimeError):
        w.renew({}, "lease",stop,lost)
    assert lost.is_set() and delays[-3:] == [0,3,8]
