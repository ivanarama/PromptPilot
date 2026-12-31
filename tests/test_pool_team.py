import json
from pathlib import Path
import subprocess
import threading
from urllib.error import HTTPError

import pytest

from promptpilot import pool, pool_team as team, team_worker as worker


REPO = "example/project"


@pytest.fixture
def broker(tmp_path):
    return team.Team(tmp_path / "team.sqlite")


def invite(b, stages=None, capacity=2):
    return b.call("invite", dict(repo=REPO, login="helper", stages=stages or ["review"],
                                 capacity=capacity))["invitation"]


def join(b, **params):
    return b.call("join", {"login": "helper"}, bearer=invite(b, **params))["token"]


def offer(b, n=2, stage="review"):
    b.call("offer", dict(repo=REPO, stage=stage, number=n))


def test_team_separation_and_invites(broker, tmp_path):
    b = broker
    code = invite(b)
    with pytest.raises(PermissionError):
        b.call("join", {"login": "other"}, bearer=code)
    token = b.call("join", {"login": "helper"}, bearer=code)["token"]
    with pytest.raises(PermissionError):
        b.call("join", {"login": "helper"}, bearer=code)
    with pytest.raises(ValueError):
        invite(b, ["merge"])
    with pytest.raises(ValueError):
        b.call("claim", {"stages": ["fix"]}, bearer=token)
    with pytest.raises(PermissionError):
        b.call("status", {}, bearer=token)
    with pytest.raises(PermissionError):
        pool.Coordinator(tmp_path/"pool").call("status", token, {})
    for secret in (token, code):
        assert secret not in json.dumps(b.call("status", {}))
        assert secret.encode() not in b.path.read_bytes()


def test_expiry_revoke_and_limits(broker, monkeypatch):
    b = broker
    now = int(team.time.time())
    monkeypatch.setattr(team.time, "time", lambda: now)
    old = invite(b)
    now += 1801
    with pytest.raises(PermissionError):
        b.call("join", {"login": "helper"}, bearer=old)
    offer(b)
    key = join(b, capacity=1)
    job = b.call("claim", dict(stages=["review"]), bearer=key)
    assert b.call("claim", dict(stages=["review"]), bearer=key)["wait"] == "unresolved"
    now += 190
    with pytest.raises(PermissionError):
        b.call("beat", job, bearer=key)
    assert b.call("status", {})["jobs"][0]["state"] == "cancelled"
    assert b.call("claim", dict(stages=["review"]), bearer=key)["wait"] == "limit"
    b.call("revoke", dict(id=2))
    with pytest.raises(PermissionError):
        b.call("claim", dict(stages=["review"]), bearer=key)


def test_team_fencing(broker):
    b = broker
    offer(b)
    keys = [join(b), join(b)]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as executor:
        rows = list(executor.map(lambda k: b.call("claim", {"stages": ["review"]}, bearer=k), keys))
    assert sum("lease" in r for r in rows) == 1
    index = next(i for i, r in enumerate(rows) if "lease" in r)
    job = rows[index]
    data = dict(lease=job["lease"], report="ok", revision="a"*40)
    with pytest.raises(PermissionError):
        b.call("submit", data, bearer=keys[1-index])
    for _ in range(2):
        assert b.call("submit", data, bearer=keys[index])["ok"]
    with pytest.raises(PermissionError):
        b.call("submit", dict(data, report="different"), bearer=keys[index])
    b.call("decision", dict(id=job["id"],state="accepted"))
    assert sum(r["accepted"] for r in b.call("status", {})["members"]) == 1


def test_external_catalog_omits_conflicts_without_changing_internal_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("PP_TEAM_DB", str(tmp_path/"team.sqlite"))
    p = pool.Coordinator(tmp_path/"private")
    node = p.add("trusted", REPO, ["review"])
    admin = p.key.read_text()
    p.call("team-feed", admin, dict(repo=REPO,stage="review",enabled=True))
    now = int(team.time.time())
    mirror = dict(repo=REPO,mode="app",captured=now,scanned=2,generation=3,rows={
        "7":dict(pr=True,number=7,head="a"*40,merge_state="DIRTY",draft=False,labels=[])})
    monkeypatch.setattr(pool.pool_meter,"cache",lambda *_:mirror)
    entries={"review":[7,8]}
    result=p.call("catalog",node["token"],dict(node,captured=now,entries=entries))
    assert result["catalog"]["entries"]==entries
    assert [r["number"] for r in p.call("team-status",admin,{})["jobs"]]==[8]
    mirror["rows"]["7"]["merge_state"]="BEHIND"
    p.call("catalog",node["token"],dict(node,captured=now+1,entries=entries))
    assert {r["number"] for r in p.call("team-status",admin,{})["jobs"]}=={7,8}


def test_catalog_only_opt_in(tmp_path, monkeypatch):
    monkeypatch.setenv("PP_TEAM_DB", str(tmp_path/"team.sqlite"))
    p = pool.Coordinator(tmp_path/"private")
    node = p.add("trusted", REPO, ["review"])
    admin = p.key.read_text()
    now = int(team.time.time())
    def sync(offset):
        p.call("catalog", node["token"], dict(node, captured=now+offset,
                                              entries={"review": [1,-2], "fix": [-3]}))
    sync(0)
    assert not p.call("team-status", admin, {})["jobs"]
    with pytest.raises(PermissionError):
        p.call("team-invite", node["token"], node)
    with pytest.raises(ValueError):
        p.call("team-feed", admin, dict(repo=REPO,stage="fix",enabled=True))
    p.call("team-feed", admin, dict(repo=REPO,stage="review",enabled=True))
    sync(1)
    assert [r["number"] for r in p.call("team-status", admin, {})["jobs"]] == [1]
    key = join(p.team)
    p.team.call("claim", {"stages":["review"]}, bearer=key)
    sync(2)
    assert len(p.call("team-status", admin, {})["jobs"]) == 1


def test_http_external_worker(broker, monkeypatch, tmp_path):
    from http.server import ThreadingHTTPServer
    with ThreadingHTTPServer(("127.0.0.1", 0), team.Gateway) as server:
        server.team = broker
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            monkeypatch.setattr(worker, "login", lambda: "helper")
            monkeypatch.setattr(worker.getpass, "getpass", lambda _: invite(broker))
            path = tmp_path / "worker.json"
            worker.join(path, f"http://127.0.0.1:{server.server_port}", REPO)
            cfg = json.loads(path.read_text())
            with pytest.raises(HTTPError):
                worker.call(cfg, "status")
            with pytest.raises(ValueError):
                worker.call(dict(cfg,url="http://example.com"),"claim")
            offer(broker)
            monkeypatch.setattr(worker, "public_main", lambda _: "a"*40)
            monkeypatch.setattr(worker, "target", lambda *_: dict(updated_at=1, head=dict(sha="b"*40)))
            monkeypatch.setattr(worker, "read_context", lambda *_: "diff")
            monkeypatch.setattr(worker, "generate", lambda *_: "test report")
            assert worker.once(cfg, ["review"], None, False) == "submitted"
            row = broker.call("status", {})["jobs"][0]
            assert row["revision"] == "b"*40 and row["state"] == "submitted"
            assert broker.call("report", dict(id=row["id"]))["text"] == "test report"
            worker.history(cfg)
            assert worker.once(cfg, ["review"], None, False) == "empty"
        finally:
            server.shutdown()


def test_fix_refuses_unassigned_and_sensitive_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "api", lambda *_: dict(state="open",number=4,labels=[]))
    with pytest.raises(ValueError):
        worker.target(REPO, 4, "fix")
    job = dict(id=2,repo=REPO,stage="fix",number=4)
    cfg = dict(repo=REPO,login="helper",stages="fix")
    with pytest.raises(ValueError):
        worker.execute(cfg, job, None, False, lambda: None)
    subprocess.run(["git","init","-q"],cwd=tmp_path,check=True)
    bad = "diff --git a/.github/x.yml b/.github/x.yml\nnew file mode 100644\n--- /dev/null\n+++ b/.github/x.yml\n@@ -0,0 +1 @@\n+bad"
    with pytest.raises(ValueError):
        worker.publish(Path(tmp_path), cfg, job, bad, "a"*40, {}, lambda: None)


def test_fork_only_draft(monkeypatch,tmp_path):
    original = worker.run
    folder = tmp_path/"check"
    folder.mkdir()
    for cmd in (["init","-q"],["config","user.name","helper"],["config","user.email","helper@example.com"],
                ["config","commit.gpgsign","false"],["commit","-q","--allow-empty","-m","base"]):
        original(["git",*cmd],folder)
    base = original(["git","rev-parse","HEAD"],folder).strip()
    monkeypatch.setattr(worker,"login",lambda: "helper")
    monkeypatch.setattr(worker,"public_main",lambda _:base)
    monkeypatch.setattr(worker,"target",lambda *_:{"updated_at":123})
    sends = []

    def capture(cmd,*args,**kw):
        if cmd[:2] == ["git","push"]:
            assert cmd[2] == "https://github.com/helper/project.git"
            assert cmd[3] == "HEAD:refs/heads/pp-team/2-5"
            sends.append("push")
            return ""
        return original(cmd,*args,**kw)

    def fake(path,*args):
        if path == "repos/helper/project":
            return dict(full_name="helper/project", fork=True, parent=dict(full_name=REPO), owner=dict(login="helper"))
        head = dict(sha=original(["git","rev-parse","HEAD"],folder).strip(),repo=dict(full_name="helper/project"))
        if path.endswith("/pulls"):
            assert "draft=true" in args and "head=helper:pp-team/2-5" in args
            sends.append("draft")
            return dict(number=7,head=head,draft=True,user=dict(login="helper"))
        assert path.endswith("/pulls/7")
        return dict(state="open",head=head,draft=True,base=dict(repo=dict(full_name=REPO),ref="main"))

    monkeypatch.setattr(worker,"run",capture)
    monkeypatch.setattr(worker,"api",fake)
    patch = "diff --git a/docs/test.md b/docs/test.md\nnew file mode 100644\n--- /dev/null\n+++ b/docs/test.md\n@@ -0,0 +1 @@\n+Hello"
    result = worker.publish(folder,dict(repo=REPO,login="helper"),dict(number=2,id=5),patch,
                            base,dict(updated_at=123),lambda:sends.append("fence"))
    assert result["pr"] == 7
    assert sends == ["fence","push","fence","draft"]

def test_invitation_link_and_bundle(broker, tmp_path, monkeypatch):
    import sys
    from urllib.request import urlopen
    from http.server import ThreadingHTTPServer
    monkeypatch.setattr(worker,"login",lambda:"helper")
    code = broker.call("link",dict(repo=REPO,stages=["review"],capacity=2))["path"]
    with ThreadingHTTPServer(("127.0.0.1",0),team.Gateway) as server:
        server.team = broker
        server.public_url = "https://worker.example.com"
        server.bundle = team.client_bundle()
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(base+code) as r:
                assert (server.public_url+code).encode() in r.read()
            bundle = tmp_path/"pp-team.pyz"
            with urlopen(base+"/download/pp-team.pyz") as r:
                bundle.write_bytes(r.read())
            subprocess.run([sys.executable,str(bundle),"--help"],capture_output=True,check=True)
            def approve(_):
                m = broker.call("status",{})["members"][0]
                assert m["login"]=="helper" and not m["joined"]
                with pytest.raises(ValueError):
                    broker.call("approve",dict(id=m["id"],fingerprint="?"*12))
                broker.call("approve",dict(id=m["id"],fingerprint=m["fingerprint"]))
            monkeypatch.setattr(worker.time,"sleep",approve)
            path = tmp_path/"worker.json"
            worker.connect(path,base+code)
            cfg = json.loads(path.read_text())
            assert cfg["stages"]=="review"
            assert cfg["token"] not in code and cfg["token"] not in json.dumps(broker.call("status",{}))
            assert worker.connect(path,base+code) == path
            with pytest.raises(HTTPError):
                worker.connect(tmp_path/"second.json",base+code)
            offer(broker)
            assert worker.call(cfg,"claim",stages=["review"])["number"] == 2
        finally:
            server.shutdown()

def test_history_is_per_device_and_never_claims(broker):
    a, b = join(broker, capacity=1), join(broker)
    offer(broker)
    assert broker.call("history", {}, bearer=a)["used"] == 0
    job = broker.call("claim", {"stages": ["review"]}, bearer=a)
    broker.call("submit", dict(lease=job["lease"], report="private", revision="b"*40), bearer=a)
    assert broker.call("claim", {"stages": ["review"]}, bearer=a) == dict(wait="limit", used=1, capacity=1)
    h = broker.call("history", {}, bearer=a)
    assert h["used"] == h["capacity"] == 1
    assert h["jobs"][0]["state"] == "submitted"
    assert not ({"report", "lease", "member"} & h["jobs"][0].keys())
    assert broker.call("history", {"member": 1}, bearer=b)["jobs"] == []
    broker.call("revoke", {"id": 1})
    with pytest.raises(PermissionError):
        broker.call("history", {}, bearer=a)


def test_history_cli_without_model_or_claim(tmp_path, monkeypatch, capsys):
    import sys
    cfg = tmp_path / "profile.json"
    cfg.write_text(json.dumps({"repo": REPO}))
    monkeypatch.setattr(sys, "argv", ["pp-team", "--config", str(cfg), "--history"])
    def view(config, action, **kwargs):
        assert action == "history"
        return dict(repo=REPO, capacity=10, used=1, jobs=[dict(number=3002, stage="review",
                    state="submitted", started=100, finished=145, revision="a"*40, pr=None)])
    monkeypatch.setattr(worker, "call", view)
    monkeypatch.setattr(worker.shutil, "which", lambda _: None)
    worker.main()
    out = capsys.readouterr().out
    assert "Осталось 9" in out and "REVIEW #3002" in out and "45 с" in out

def test_unlimited_only_for_authorized_device_and_reversible(broker, capsys):
    token = join(broker, capacity=1)
    other = join(broker, capacity=1)
    action = dict(id=1, repo=REPO, enabled=True)
    claim = dict(stages=["review"])
    for number in (1, 2, 3):
        offer(broker, number)
    def complete():
        job = broker.call("claim", claim, bearer=token)
        broker.call("submit", dict(lease=job["lease"], revision="a"*40, report="ok"), bearer=token)
    complete()
    assert broker.call("claim", claim, bearer=token)["wait"] == "limit"
    with pytest.raises(ValueError):
        broker.call("toggle-limit", action)
    for bad in [dict(enabled="true"), dict(id=True), dict(repo="example/other")]:
        with pytest.raises(ValueError):
            broker.call("unlimited", {**action, **bad})
    with pytest.raises(PermissionError):
        broker.call("unlimited", action, bearer=token)
    broker.call("unlimited", action)
    assert broker.call("history", {}, bearer=other)["capacity"] == 1
    complete()
    assert broker.call("history", {}, bearer=token)["capacity"] is None
    worker.print_budget(broker.call("history", {}, bearer=token))
    assert "Общего лимита заданий нет" in capsys.readouterr().out
    broker.call("toggle-limit", dict(action, enabled=False))
    assert broker.call("claim", claim, bearer=token) == dict(wait="limit", capacity=1, used=2)
    broker.call("toggle-limit", action)
    with pytest.raises(ValueError):
        broker.call("claim", dict(stages=["fix"]), bearer=token)
    complete()
    broker.call("unlimited", dict(action, enabled=False))
    with pytest.raises(ValueError):
        broker.call("toggle-limit", action)
    broker.call("revoke", dict(id=1))
    with pytest.raises(ValueError):
        broker.call("unlimited", action)


def test_history_counts_beyond_display_window(broker):
    token = join(broker)
    broker.call("unlimited", dict(id=1, repo=REPO, enabled=True))
    for n in range(1, 103):
        offer(broker, n)
        job = broker.call("claim", dict(stages=["review"]), bearer=token)
        broker.call("submit", dict(lease=job["lease"], revision="a"*40, report="ok"), bearer=token)
    view = broker.call("history", {}, bearer=token)
    assert view["used"] == 102 and len(view["jobs"]) == 100
    assert view["jobs"][0]["number"] == 102

@pytest.mark.parametrize("states, expected", [
    (["submitted", "submitted", "submitted"], 2),
    (["submitted", "empty"], 2), (["empty"], 1),
    (["reserve_week"], 1), (["limit"], 1), (["offline"], 1),
])
def test_manual_batch_stops(tmp_path, monkeypatch, states, expected):
    import sys
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(dict(login="helper", stages="review")))
    monkeypatch.setattr(sys, "argv", ["pp-team", "--batch", "2", "--config", str(path)])
    monkeypatch.setattr(worker.shutil, "which", lambda _: "ok")
    monkeypatch.setattr(worker, "login", lambda: "helper")
    monkeypatch.setattr(worker.team_limits, "settings", lambda _: {})
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)
    calls = []
    def guarded(root, poll, provider, confirmed):
        calls.append(1)
        return states[len(calls)-1]
    monkeypatch.setattr(worker.team_limits, "guarded", guarded)
    worker.main()
    assert len(calls) == expected


@pytest.mark.parametrize("args", [["--batch", "0"], ["--batch", "101"], ["--batch", "2", "--auto"]])
def test_invalid_batch_rejected(args, monkeypatch):
    import sys
    monkeypatch.setattr(sys, "argv", ["pp-team", *args])
    with pytest.raises(SystemExit) as error:
        worker.main()
    assert error.value.code == 2


def test_public_requests_are_scoped_and_independent(tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer
    from urllib.request import urlopen
    b = team.Team(tmp_path / "requests.db", public_repo=REPO)
    monkeypatch.setattr(worker, "login", lambda: "helper")
    with ThreadingHTTPServer(("127.0.0.1", 0), team.Gateway) as server:
        server.team = b
        server.public_url = "https://worker.example.com"
        server.bundle = team.client_bundle()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urlopen(base + "/join/project") as page:
                assert b"--connect https://worker.example.com/join/example/project" in page.read()
            assert not b.call("status", {})["members"]
            with pytest.raises(HTTPError) as denied:
                urlopen(base + "/join/other")
            denied.value.close()

            def approve(_):
                m = b.call("status", {})["members"][0]
                assert not m["joined"] and m["capacity"] == 1
                cfg = json.loads(path.read_text())
                with pytest.raises(HTTPError) as exc:
                    worker.call(cfg, "claim", stages=["review"])
                assert exc.value.code == 403
                assert exc.value.closed
                b.call("approve", dict(id=m["id"], fingerprint=m["fingerprint"]))

            monkeypatch.setattr(worker.time, "sleep", approve)
            configs = []
            for i in range(2):
                path = tmp_path / f"device{i}.json"
                worker.connect(path, base + "/join/" + REPO)
                configs.append(json.loads(path.read_text()))
            members = b.call("status", {})["members"]
            assert len(members) == 2 and all(m["stages"] == "review" for m in members)
            b.call("revoke", {"id": members[0]["id"]})
            with pytest.raises(HTTPError):
                worker.call(configs[1], "history")
            offer(b)
            assert worker.call(configs[0], "claim", stages=["review"])["number"] == 2
        finally:
            server.shutdown()


def test_public_applications_opt_in_expiry_and_cap(broker, monkeypatch):
    request = dict(code=None, repo=REPO, login="helper", stages=["fix"], capacity=100)
    token = team.secrets.token_urlsafe(32)
    with pytest.raises(PermissionError):
        broker.call("pair", request, bearer=token)
    broker.public_repo = REPO
    with pytest.raises(PermissionError):
        broker.call("pair", dict(request, repo="other/repo"), bearer=token)
    for _ in range(2):
        assert broker.call("pair", request, bearer=token) == dict(approved=False, stages="review")
    assert len(broker.call("status", {})["members"]) == 1
    for _ in range(31):
        broker.call("pair", request, bearer=team.secrets.token_urlsafe(32))
    with pytest.raises(PermissionError):
        broker.call("pair", request, bearer=team.secrets.token_urlsafe(32))
    now = team.time.time()
    monkeypatch.setattr(team.time, "time", lambda: now+86401)
    with pytest.raises(PermissionError):
        broker.call("pair", request, bearer=token)
    broker.call("pair", request, bearer=team.secrets.token_urlsafe(32))
    assert len(broker.call("status", {})["members"]) == 1


def test_public_unlimited_is_operator_opt_in_and_requires_approval(tmp_path):
    b = team.Team(tmp_path/"pilot.sqlite", public_repo=REPO, public_unlimited=True)
    token = team.secrets.token_urlsafe(32)
    req = dict(repo=REPO, code=None, login="helper")
    assert not b.call("pair", req, bearer=token)["approved"]
    with pytest.raises(PermissionError):
        b.call("claim", {"stages":["review"]}, bearer=token)
    member = b.call("status", {})["members"][0]
    b.call("approve", dict(id=member["id"], fingerprint=member["fingerprint"]))
    assert b.call("history", {}, bearer=token)["capacity"] is None
    with pytest.raises(ValueError):
        b.call("claim", {"stages":["fix"]}, bearer=token)
    assert b.call("history", {}, bearer=join(b, capacity=1))["capacity"] == 1
    b.call("toggle-limit", dict(repo=REPO, id=member["id"], enabled=False))
    assert b.call("history", {}, bearer=token)["capacity"] == 1


@pytest.mark.parametrize("stage,state", [("plan", "cancelled"), ("fix", "quarantine")])
def test_sanitized_command_failure(broker, monkeypatch, stage, state):
    key = join(broker, stages=[stage])
    offer(broker, stage=stage)
    job = broker.call("claim", dict(stages=[stage]), bearer=key)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw:
                        subprocess.CompletedProcess([], 128, stderr=b"connection reset SECRET"))
    with pytest.raises(worker.CommandFailed) as failure:
        worker.run(["git", "clone", "SECRET"])
    assert failure.value.reason == "command:git clone:128:network"
    broker.call("fail", dict(job, report="Execution stopped: " + failure.value.reason), bearer=key)
    item = broker.call("history", dict(details=True), bearer=key)["jobs"][0]
    assert item["state"] == state and item["reason"] == failure.value.reason
    assert "сетевого" in worker.feedback(item)
    assert "SECRET" not in str(item)


def test_demand_tracks_requests_not_history_and_skips_excluded(broker, monkeypatch):
    import sqlite3
    now = int(team.time.time())
    monkeypatch.setattr(team.time, "time", lambda: now)
    token = join(broker)
    payload = dict(stages=["review"])
    with sqlite3.connect(broker.path) as db:
        db.execute("INSERT INTO team_exclusions VALUES(?,?,?,?)", (REPO, "review", 77, "covered"))
        db.commit()
        broker.call("feed", dict(repo=REPO, stage="review", enabled=True))
        broker.call("sync", dict(repo=REPO, stage="review", items=[77], captured=now))
        assert not db.execute("SELECT * FROM jobs").fetchall()
        for _ in range(2):
            assert broker.call("claim", payload, bearer=token) == {"wait":"empty"}
        broker.call("history", {}, bearer=token)
        q = "SELECT result,attempts,waiting_since,issued FROM team_demand"
        assert db.execute(q).fetchall() == [("empty", 2, now, None)]
        now += 310
        assert broker.call("claim", payload, bearer=token) == {"wait":"empty"}
        assert db.execute(q).fetchall() == [("empty", 1, now, None)]
        offer(broker)
        assert broker.call("claim", payload, bearer=token)["number"] == 2
        assert db.execute(q).fetchall() == [("issued", 1, None, now)]
        assert broker.call("claim", payload, bearer=token) == {"wait":"unresolved"}
        assert db.execute(q).fetchall() == [("unresolved", 1, now, now)]


@pytest.mark.parametrize("msg,tries", [(b"HTTP 503",3),(b"unexpected EOF",3),(b"",3),
    (b"HTTP 403",1),(b"HTTP 404",1),(b"rate limit",1),(b"bad credentials",1)])
def test_bounded_github_get(monkeypatch,msg,tries):
    calls=[]
    def fail(*args):
        calls.append(1)
        raise worker.CommandFailed("gh api",1,msg)
    monkeypatch.setattr(worker,"run",fail)
    monkeypatch.setattr(worker.time,"sleep",lambda _:None)
    with pytest.raises(worker.CommandFailed):
        worker.api("repos/a/b/issues/3")
    assert len(calls)==tries
    calls.clear()
    with pytest.raises(worker.CommandFailed):
        worker.api("repos/a/b/pulls","-X","POST","-f","title=example")
    assert len(calls)==1


def test_gh_recovers_before_repeating_job(monkeypatch):
    pending=[worker.CommandFailed("gh api",1,b"connection reset"),'{"number":2688}']
    def get(*args):
        value=pending.pop(0)
        if isinstance(value,Exception):
            raise value
        return value
    monkeypatch.setattr(worker,"run",get)
    monkeypatch.setattr(worker.time,"sleep",lambda _:None)
    assert worker.api("repos/a/b/issues/2688")=={"number":2688}


@pytest.mark.parametrize("answer,reason", [("", "empty"), ("STOP private", "stop"), ("private", "format")])
def test_fix_error_is_safe_in_history(broker, tmp_path, answer, reason):
    token = join(broker, stages=["fix"])
    offer(broker, stage="fix")
    job = broker.call("claim", {"stages": ["fix"]}, bearer=token)
    with pytest.raises(worker.FixError) as error:
        worker.publish(tmp_path, dict(repo=REPO,login="helper"), job, answer, "", {}, None)
    assert error.value.reason == "fix:" + reason
    broker.call("fail", dict(lease=job["lease"],report="Execution stopped: " + error.value.reason), bearer=token)
    row = broker.call("history", {"details": True}, bearer=token)["jobs"][0]
    assert row["state"] == "quarantine"
    assert row["reason"] == error.value.reason
    assert worker.feedback(row) == worker.FIX_REASONS[reason]
    assert "private" not in str(row)


def test_auto_waits_for_manual_fix_without_claiming(tmp_path, monkeypatch):
    profile = tmp_path / "test.json"
    profile.write_text(json.dumps(dict(repo=REPO,login="helper",stages="review,fix")))
    monkeypatch.setattr(worker.Path,"home",lambda: tmp_path)
    monkeypatch.setattr(worker.sys,"argv",["team","--config",str(profile),"--auto"])
    monkeypatch.setattr(worker,"login",lambda: "helper")
    monkeypatch.setattr(worker.team_providers,"preflight",lambda *a: None)
    waits = []
    monkeypatch.setattr(worker.time,"sleep",waits.append)
    def poll(*args):
        if not waits:
            raise worker.team_limits.WorkerBusy()
        return "limit"
    monkeypatch.setattr(worker.team_limits,"guarded",poll)
    worker.main()
    assert waits == [30]
