import io
import json
import sqlite3
from pathlib import Path
import runpy
import subprocess
import time
from types import SimpleNamespace
import urllib.request

import pytest


@pytest.mark.parametrize("state,enabled,restarts", [
    ("active", "enabled", 0), ("inactive", "enabled", 0), ("failed", "disabled", 0), ("failed", "enabled", 1),
])
def test_monitor_dispatch_and_workers(tmp_path, monkeypatch, state, enabled, restarts):
    now = int(time.time())
    repo = "ivanarama/onebase"
    (tmp_path/"admin.key").write_text("test")
    (tmp_path/"delivery-policy.json").write_text("{}")
    (tmp_path/"dispatch.json").write_text(json.dumps(dict(
        repo=repo, at=now, open=[12], errors=[], review_error="HTTPError")))
    monkeypatch.setenv("PP_MONITOR_DIR", str(tmp_path))
    monkeypatch.setenv("PP_MONITOR_REPO", repo)
    starts = []
    def run(cmd, **kwargs):
        action, unit = cmd[-2:]
        if action == "start":
            starts.append(unit)
        if unit == "promptpilot-dispatch.timer":
            return SimpleNamespace(stdout=enabled if action == "is-enabled" else state)
        return SimpleNamespace(stdout="active")
    monkeypatch.setattr(subprocess, "run", run)
    v = dict(github={"mode":"app"}, stale=120, queue=[dict(repo=repo,stage="fix",enabled=True)],
             nodes=[dict(repo=repo,central_paused=False,name="pc-notebook",seen=now-400,state="online"),
                    dict(repo=repo,central_paused=False,name="pc-mac",seen=now-400,state="paused")],
             runs=[dict(repo=repo,stage="fix",finished=now-10,started=now-40,status="failed")]*3,
             throughput=[dict(repo=repo,merged=1,counts=dict(total=4),idle={"6":30},ready=[],external=dict(slots=1))])
    monkeypatch.setattr(urllib.request,"urlopen",lambda *a,**k: io.BytesIO(json.dumps(v).encode()))
    for _ in range(2):
        runpy.run_path(str(Path(__file__).parents[1]/"tools"/"pool_monitor.py"))
    out=json.loads((tmp_path/"monitor.json").read_bytes())
    assert "pc-notebook offline" in out["alerts"] and "pc-mac offline" not in out["alerts"]
    assert "external FIX reserve below 3" in out["alerts"]
    assert "dispatch error review_error" in out["alerts"]
    assert "FIX failed or blocked 3 times within 1h" in out["alerts"]
    assert starts == ["promptpilot-dispatch.timer"]*restarts


def test_monitor_distinguishes_idle_from_lost_wake(tmp_path, monkeypatch):
    repo = "ivanarama/onebase"
    now = int(time.time())
    monkeypatch.setenv("PP_MONITOR_DIR", str(tmp_path))
    monkeypatch.setenv("PP_MONITOR_REPO", repo)
    (tmp_path/"admin.key").write_text("test")
    monkeypatch.setattr(subprocess, "run", lambda *a,**k: SimpleNamespace(stdout="active"))
    flow = dict(repo=repo, merged=5, counts={}, idle={"6":30}, ready=[],
                delivery=dict(at=now, prs_in=19, prs_out=5))
    node = dict(repo=repo, name="pc-mac", central_paused=False, state="online", seen=now,
                stages="review", available="review", fleet={})
    run = dict(repo=repo,node="pc-notebook",stage="review",phase="running",id=1,number=42,status="",
               started=now-1900,seen=now,finished=None)
    data = dict(github={"mode":"app"}, stale=120, throughput=[flow], nodes=[node], runs=[run],
                queue=[dict(repo=repo,stage="review",enabled=True)])
    monkeypatch.setattr(urllib.request,"urlopen",lambda *a,**k:io.BytesIO(json.dumps(data).encode()))
    with sqlite3.connect(tmp_path/"pool.sqlite") as db:
        db.executescript("""CREATE TABLE integration_offers(run,notified,expires);
            CREATE TABLE runs(id,repo,number,stage,started,seen,finished);
            CREATE TABLE queue(repo,stage,enabled);""")
        db.execute("INSERT INTO queue VALUES(?,'review',1)",(repo,))
        db.execute("INSERT INTO runs VALUES(1,?,42,'review',?,?,NULL)",(repo,now-1900,now))
        db.execute("INSERT INTO integration_offers VALUES(1,0,?)",(now+3600,))
        for alerted in (False,True,False):
            db.commit()
            runpy.run_path(str(Path(__file__).parents[1]/"tools"/"pool_monitor.py"))
            out=json.loads((tmp_path/"monitor.json").read_bytes())
            assert out["efficiency"]["net_open_24h"] == 14 and out["efficiency"]["idle"] == ["pc-mac"]
            assert any("unclaimed" in a for a in out["alerts"]) is alerted
            if alerted:
                db.execute("INSERT INTO runs VALUES(2,?,17,'review',?,?,?)",(repo,now-650,now,now))
            db.execute("UPDATE integration_offers SET notified=?", (now-700,))
