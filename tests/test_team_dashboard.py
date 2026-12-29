import json
import subprocess
import threading
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest
from promptpilot import team_dashboard as dash, team_worker as w


@pytest.fixture
def panel(tmp_path):
    return dash.Panel(tmp_path, dict(repo="example/demo", login="alex", stages="review,fix",
                                     token="test-secret-not-for-ui"))


def test_local_access_and_no_automatic_runs(panel):
    with dash.ThreadingHTTPServer(("127.0.0.1", 0), dash.Handler) as srv:
        srv.host = "127.0.0.1:" + str(srv.server_port)
        srv.key = b"test-key"
        srv.panel = panel
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = "http://" + srv.host
            with urlopen(base) as r:
                assert b"PromptPilot" in r.read()
            for key, origin in [("bad",base),("test-key","https://bad.example")]:
                with pytest.raises(HTTPError) as exc:
                    urlopen(Request(base+"/start", b'{"count":1}', {"Origin":origin,"X-Panel":key}))
                with exc.value as response:
                    assert response.code == 403
            with urlopen(Request(base+"/status", b"{}", {"Origin":base,"X-Panel":"test-key"})) as r:
                body = r.read()
                assert b"test-secret" not in body
                assert not json.loads(body)["busy"]
        finally:
            srv.shutdown()


def test_local_stop_and_limits(panel, monkeypatch):
    monkeypatch.setattr(w, "login", lambda: "alex")
    monkeypatch.setattr(dash.limits, "settings", lambda root: dict(dash.limits.DEFAULTS, hours="00:00-24:00"))
    monkeypatch.setattr(dash.limits, "read_quota", lambda: {
        key: dict(windowDurationMins=minutes, usedPercent=1, resetsAt=int(time.time())+100)
        for key, minutes in [("primary",300), ("secondary",10080)]})
    entered, release = threading.Event(), threading.Event()
    calls = []
    def once(cfg, stages, model, drafts, charge):
        assert stages == ["review"] and not drafts
        charge()
        calls.append(1)
        w.progress("REVIEW #27")
        entered.set()
        release.wait(3)
        return "submitted"
    monkeypatch.setattr(w, "once", once)
    for n in [0, 101, True]:
        with pytest.raises(ValueError):
            panel.action("start", {"count":n})
    panel.action("start", {"count":100})
    assert entered.wait(3)
    assert "REVIEW #27" in panel.snapshot()["message"]
    with pytest.raises(ValueError):
        panel.action("start", {"count":1})
    assert panel.action("stop", {})["stopping"]
    release.set()
    for _ in range(100):
        if not panel.active:
            break
        time.sleep(.02)
    assert not panel.active and calls == [1] and panel.snapshot()["today"] == 1
    monkeypatch.setattr(dash.limits,"read_quota",lambda: {})
    panel.stop.clear()
    panel.run(1)
    assert calls == [1] and panel.message == w.REASONS["quota unknown"]


def test_telegram_session(panel, monkeypatch):
    seen = []
    monkeypatch.setattr(dash,"telegram",lambda bot, msg: seen.append(msg))
    assert "private-token" not in str(panel.action("telegram", dict(token="private-token",chat="123")))
    panel.notify("REVIEW #1")
    panel.action("disconnect", {})
    panel.notify("REVIEW #2")
    assert len(seen) == 2 and seen[-1] == "REVIEW #1"


def test_timeout_report_is_sanitized(monkeypatch):
    monkeypatch.setenv("PP_TEAM_NO_CACHE", "1")
    events = []
    def call(cfg, route, **params):
        if route == "claim":
            return dict(stage="review",number=27,lease="a"*43)
        events.append(params["report"])
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(["git","clone","private"], kwargs["timeout"])
    monkeypatch.setattr(w, "call", call)
    monkeypatch.setattr(w.subprocess,"run",timeout)
    monkeypatch.setattr(w,"execute",lambda *_: w.read_context(None,"example/demo",{},"review","base"))
    with pytest.raises(subprocess.TimeoutExpired):
        w.once({}, ["review"], None, False)
    assert events == ["Execution stopped: TimeoutExpired (git clone, 600s)"]


@pytest.mark.parametrize("window", ["primary", "secondary"])
def test_weekly_only_needs_explicit_save(panel, monkeypatch, window):
    limits = dash.limits
    original = limits.settings(panel.root)
    week = dict(windowDurationMins=10080, resetsAt=int(time.time())+600, usedPercent=21)
    slots = {window:week}
    monkeypatch.setattr(limits, "read_quota", lambda: slots)
    panel.run(1, outside=True)
    assert panel.message == w.REASONS["weekly only"]
    info = panel.action("quota", {})
    assert info["weeklyOnly"] and info["windows"] == [[10080,79]]
    assert limits.settings(panel.root) == original
    panel.action("settings", dict(previous=original, policy=dict(original,reserve_5h=None)))
    assert not panel.action("quota", {})["weeklyOnly"]
    assert limits.guarded(panel.root, lambda charge:"ready", outside_once=True) == "ready"
    week["usedPercent"] = 30
    assert limits.guarded(panel.root, lambda charge:pytest.fail(), outside_once=True) == "reserve_week"


def test_no_weekly_suggestion_for_bad_data(panel, monkeypatch):
    week = dict(windowDurationMins=10080, resetsAt=int(time.time())+600, usedPercent=21)
    for slots in ({}, dict(primary=dict(week,resetsAt=1)), dict(primary=dict(week,usedPercent=-1)),
                  dict(primary=week,limitId="other"), dict(primary=week,secondary={}),
                  dict(primary=week,secondary=dict(week,windowDurationMins=300))):
        monkeypatch.setattr(dash.limits, "read_quota", lambda: slots)
        assert not panel.action("quota", {})["weeklyOnly"]


def test_draft_publication_is_single_explicit_and_never_in_batch(panel,monkeypatch):
    started=[]
    monkeypatch.setattr(dash.threading.Thread,'start',lambda self:started.append(self._args))
    for data in (dict(stage="fix",count=1),dict(stage="fix",count=2,publishDraft=True),
                 dict(stage="",count=1,publishDraft=True),dict(stage="review",count=1,publishDraft=True),
                 dict(stage="fix",count=1,publishDraft=True,provider="claude")):
        with pytest.raises(ValueError):
            panel.action("start",data)
    assert not started and panel.stages==["review"] and panel.snapshot()["canFix"]
    panel.action("start",dict(stage="fix",count=1,publishDraft=True))
    assert len(started)==1 and started[0][:3]==(1,["fix"],"codex")


def test_fix_disabled_for_advisory_profile(tmp_path):
    panel=dash.Panel(tmp_path,dict(repo="example/demo",login="helper",stages="review,triage"))
    assert not panel.snapshot()["canFix"]
    with pytest.raises(ValueError):
        panel.action("start",dict(stage="fix",count=1,publishDraft=True))
