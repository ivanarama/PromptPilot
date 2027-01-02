from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import sys
import threading
import time

import pytest

from promptpilot import pool, pool_worker, worker, pipeline_insights as pi, project_pipeline as pp, fix_handoff
from promptpilot.models import TaskCreate

REPO = "sample/test"


def vector(n):
    return {k: n for k in pool.RESOURCES}


@pytest.mark.parametrize("message, label", [
    ("Required pipeline snapshot unavailable: refresh_blocked=checker_failed", "Сбой проверки очереди"),
    ("Pool: waiting for available RAM", "Ожидание свободной ОЗУ"),
    ("Required pipeline snapshot unavailable: missing", "Нет свежего снимка"),
    ("Проверка окружения исполнителя не пройдена (exit 1)", "Проверка окружения"),
    ("GitHub API-бюджет ниже безопасного остатка", "Бюджет GitHub"),
    ("unknown provider", "локальное расписание"),
])
def test_deferred_summary_omits_secrets_and_uses_later_deadline(message, label):
    from datetime import datetime
    from types import SimpleNamespace
    from promptpilot.models import TaskStatus
    task = SimpleNamespace(status=TaskStatus.PENDING, error=message + " secret", verdict="old secret",
                           scheduled_at=datetime.fromisoformat("2026-12-19T03:10:00+03:00"),
                           next_run_at=datetime.fromisoformat("2026-12-19T00:20:00+00:00"))
    summary = pool_worker.result_summary(task)
    assert label in summary and "00:20:00 UTC" in summary
    assert "secret" not in summary
    task.next_run_at = None
    assert "00:10:00 UTC" in pool_worker.result_summary(task)


def test_summary_distinguishes_integration_wait_from_empty():
    from types import SimpleNamespace
    from promptpilot.models import TaskStatus
    task = SimpleNamespace(status=TaskStatus.COMPLETED, verdict="ПУСТО", result="ИТОГ: ПУСТО")
    assert pool_worker.result_summary(task) == "ПУСТО"
    task.result = "Pipeline preflight PromptPilot: single-flight owner is waiting for integration REVIEW\nprivate"
    assert pool_worker.result_summary(task) == "MERGE ждёт интеграционного REVIEW"
    task.status = TaskStatus.FAILED
    task.error = "Execution timed out after 5400s private"
    assert pool_worker.result_summary(task) == "Истекло время выполнения"


def test_slow_ssh_heartbeat_only(monkeypatch):
    from types import SimpleNamespace
    client = pool_worker.Client(dict(url="http://127.0.0.1:8741", token="x", node="pc",
                                     repository=REPO, ssh="test"))
    calls = []
    def run(cmd, **kwargs):
        if sys.platform == 'win32':
            assert kwargs["creationflags"] & pool_worker.subprocess.NORMAL_PRIORITY_CLASS
        calls.append(kwargs["timeout"])
        return SimpleNamespace(stdout=b'{"ok":true}')
    monkeypatch.setattr(pool_worker.subprocess, "run", run)
    for name in ("beat", "hello", "claim", "finish"):
        assert client.call(name)["ok"]
    assert calls == [25, 25, 16, 16]


def test_workflow_wait_requires_live_missing_scope(isolated_db, monkeypatch):
    from types import SimpleNamespace
    task = isolated_db.create_task(TaskCreate(prompt="merge", recurrence="15m"))
    isolated_db.mark_completed(task.id, "ИТОГ: НЕ СМОГ (#2763 — отсутствует OAuth scope workflow)", verdict="НЕ СМОГ")
    next_task = SimpleNamespace(id=task.id+1,series_id=task.series_id)
    pr = dict(number=2763,state="open",draft=False,mergeable_state="behind",
              base=dict(ref="main"),labels=[dict(name="ship"),dict(name="reviewed")])
    for scopes, expected in [('repo', True), ('repo, workflow', False), ('', False)]:
        raw = ("HTTP/2 200\r\nX-OAuth-Scopes: "+scopes+"\r\n\r\n"+json.dumps(pr)).encode()
        monkeypatch.setattr(pool_worker.subprocess,"check_output",lambda *a,**kw: raw)
        assert pool_worker.workflow_wait(next_task, REPO) is expected


def offer(stage="fix", exact=True):
    return dict(attempt="123@now", model="demo", stage=stage, exact=exact,
                cost=vector(10), remaining=vector(30), reserve=vector(5))


@pytest.fixture
def hub(tmp_path):
    hub = pool.Coordinator(tmp_path / "server")
    clients = [hub.add(name, REPO, ["fix", "merge"]) for name in ["first", "second", "third"]]
    admin = hub.key.read_text()

    def request(who, action, **body):
        if who is None:
            return hub.call(action, admin, body)
        node = clients[who]
        return hub.call(action, node["token"], {**node, **body})

    for stage in ("fix", "merge"):
        request(None, "schedule", repo=REPO, stage=stage, cooldown=0, enabled=True)
    return hub, clients, request


@pytest.mark.parametrize("scheduled,expected", [(True, []), (False, ["fix"])])
def test_schedule_only_heartbeat(monkeypatch, scheduled, expected):
    from types import SimpleNamespace
    from promptpilot import db

    calls, wakes = [], []
    stop = threading.Event()
    def hello(action, **data):
        assert action == "hello"
        calls.append(data["available"])
        stop.set()
        return {"wake": ["fix"]}

    client = SimpleNamespace(config={"repository": REPO, "scheduled_only": scheduled}, call=hello)
    monkeypatch.setattr(pool_worker.Client, "local", lambda: client)
    monkeypatch.setattr(db, "list_series", lambda: [dict(id=3, paused=False, ended=False,
                                                        next_status="pending", next_task_id=8)])
    monkeypatch.setattr(db, "get_task", lambda _: object())
    monkeypatch.setattr(db, "is_paused", lambda: False)
    monkeypatch.setattr(db, "request_pipeline_series_wake", wakes.append)
    monkeypatch.setattr(pi, "_matching_queue", lambda _: ("test", {"repository": REPO}, {"id": "fix"}))
    monkeypatch.setattr(threading, "Thread", lambda target, **kw: SimpleNamespace(start=target))
    pool_worker.announce(stop)
    assert calls == [expected]
    assert wakes == ([] if scheduled else [3])


def test_dispatch_idle(hub, monkeypatch):
    _, _, req = hub
    now = int(pool.time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    for name in ("first", "second"):
        req(None, "assign", node=name, stages=["review", "merge"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=30, enabled=True)

    def hello(n=0):
        return req(n, "hello", available=["review", "merge"])["wake"]

    req(0, "catalog", captured=now, entries={"review": [2, 3]})
    assert not hello()
    req(None, "idle-dispatch", repo=REPO, enabled=True)
    assert not req(0, "hello", available=["review"], paused=True)["wake"]
    assert hello() == ["review"]
    assert not hello(1)
    t = req(0, "claim", **offer("review", False))["ticket"]
    now += 200
    req(1, "catalog", captured=now, entries={"review": [3], "merge": [1]})
    assert not hello(1)
    req(0, "finish", ticket=t, status="completed")
    now += 1
    req(1, "catalog", captured=now, entries={"review": [3, 2]})
    assert not hello()
    now += 301
    assert not hello()
    req(1, "catalog", captured=now, entries={"review": [3], "merge": [1]})
    assert hello(1) == ["merge"]
    now += 301
    assert not hello()
    req(1, "catalog", captured=now, entries={"review": [3]})
    assert hello() == ["review"]


def merge_facts():
    return {"number": 2767, "intent": 123, "from": "a"*40, "base": "b"*40, "to": "c"*40, "tree": "d"*40}


def test_pool_merge_cross_node_continuation(hub, tmp_path):
    _, _, req = hub
    facts = merge_facts()
    ticket = req(0, "claim", **offer("merge", False))["ticket"]
    with pytest.raises(PermissionError):
        req(1, "merge-share", ticket=ticket, facts=facts)
    with pytest.raises(ValueError):
        req(0, "merge-share", ticket=ticket, facts=dict(facts, command="ignored"))
    assert req(0, "merge-share", ticket=ticket, facts=facts)["ok"]
    with pytest.raises(ValueError):
        req(0, "merge-share", ticket=ticket, facts=dict(facts, intent=42))
    req(0, "finish", ticket=ticket, status="completed")
    pool.Coordinator(tmp_path / "server")
    with pytest.raises(PermissionError):
        req(0, "merge-share", ticket=ticket, facts=facts)
    hello = dict(available=["merge"], merge_watch=True)
    assert "probe" not in req(1, "hello", paused=True, **hello)
    probe = req(0, "hello", **hello)["probe"]
    assert "probe" not in req(1, "hello", **hello)
    assert not req(1, "merge-ci", **probe, state="green")["ok"]
    assert req(0, "merge-ci", **probe, state="green")["ok"]
    assert not req(0, "merge-ci", **probe, state="green")["ok"]
    assert req(1, "hello", **hello)["wake"] == ["merge"]
    other = req(1, "claim", **offer("merge", False))
    assert other["merge_hint"] == facts
    assert req(1, "merge-send", ticket=other["ticket"], facts=facts)["ok"]
    req(1, "finish", ticket=other["ticket"], status="failed")
    req(None, "assign", node="third", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=900, enabled=True)
    again = req(0, "claim", **offer("merge", False))
    assert not req(0, "merge-send", ticket=again["ticket"], facts=facts)["ok"]
    assert req(0, "merge-confirmed", ticket=again["ticket"], facts=facts)["ok"]
    req(0, "finish", ticket=again["ticket"], status="completed")
    assert req(2, "hello", available=["review"])["wake"] == ["review"]
    assert "merge_hint" not in req(1, "claim", **offer("merge", False))


def test_pool_merge_wrong_stage_and_stale(hub, monkeypatch):
    _, _, req = hub
    ticket = req(0, "claim", **offer("fix", False))["ticket"]
    with pytest.raises(ValueError):
        req(0, "merge-share", ticket=ticket, facts=merge_facts())
    req(0, "finish", ticket=ticket, status="completed")
    t = req(0, "claim", **offer("merge", False))["ticket"]
    now = pool.time.time()
    monkeypatch.setattr(pool.time, "time", lambda: now+500)
    assert not req(0, "merge-send", ticket=t, facts=merge_facts())["ok"]


def test_pool_merge_ci_hints():
    from promptpilot.pool_merge import ci_state
    check = dict(name="build", status="COMPLETED", conclusion="SUCCESS")
    commit = dict(oid="c"*40, statusCheckRollup=dict(contexts=dict(totalCount=1, nodes=[check])))
    pr = dict(state="OPEN", isDraft=False, headRefOid=commit["oid"], baseRefName="main",
              labels=dict(totalCount=1, nodes=[dict(name="ship")]), commits=dict(nodes=[dict(commit=commit)]))
    payload = dict(data=dict(rateLimit=dict(remaining=400), repository=dict(pullRequest=pr)))
    assert ci_state(payload, commit["oid"], ["build"]) == "green"
    assert ci_state(payload, commit["oid"], ["build", "lint"]) == "wait"
    assert ci_state(payload, "e"*40, ["build"]) == "stop"
    check["conclusion"] = "FAILURE"
    assert ci_state(payload, commit["oid"], ["build"]) == "backoff"
    pr["labels"]["nodes"][0]["name"] = "hold"
    assert ci_state(payload, commit["oid"], ["build"]) == "stop"


def test_pool_merge_signed_hint_rebind(monkeypatch):
    from types import SimpleNamespace
    from promptpilot import merge_checkpoint as mc, pool_merge as pm
    facts = merge_facts()
    attempt = SimpleNamespace(sharing=True, merge_hint=facts, client=SimpleNamespace(config={"repository": REPO}))
    token = pool_worker.current.set(attempt)
    lease = dict(repository=REPO, config_sha256="f"*64,
                 target=dict(stage=mc.RECOVERY, number=facts["number"], head=facts["to"]))
    try:
        monkeypatch.setattr(mc, "agrees_with_source", lambda data, *_: data.get("matches"))
        assert not pm.elected_hint("p", lease, {})
        cp = pm.elected_hint("p", lease, {"matches": True})
        assert cp["config_sha256"] == lease["config_sha256"]
        monkeypatch.setattr(mc, "_load", lambda *_: None)
        assert attempt.elected_checkpoint == cp
        assert mc.confirmation_matches(None, "p", lease, lease["target"], cp)
        lease["target"]["head"] = "d"*40
        assert not pm.elected_hint("p", lease, {"matches": True})
        assert not mc.confirmation_matches(None, "p", lease, lease["target"], cp)
    finally:
        pool_worker.current.reset(token)


def interrupted(request, revision="a"*40):
    ticket = request(0, "claim", **offer())["ticket"]
    request(0, "bind", ticket=ticket, number=2804, revision=revision)
    request(0, "finish", ticket=ticket, status="completed", result="НЕ СМОГ")


def test_recovery_excludes_other_nodes_until_owner_completes(hub, tmp_path):
    _, _, request = hub
    interrupted(request)
    with pytest.raises(PermissionError):
        request(1, "pin-fix", id=1)
    request(None, "pin-fix", id=1)
    pool.Coordinator(tmp_path / "server")
    assert request(None, "status")["recovery"] == [
        {"repo": REPO, "node": "first", "number": 2804, "run_id": 1}]
    assert "wait" in request(1, "claim", **offer(exact=False))
    other = request(1, "claim", **offer())
    assert other["excluded"] == [2804]
    with pytest.raises(ValueError):
        request(1, "bind", ticket=other["ticket"], number=2804, revision="b"*40)
    request(1, "bind", ticket=other["ticket"], number=2795, revision="c"*40)
    owner = request(0, "claim", **offer())
    assert owner["excluded"] == [2795]
    request(0, "bind", ticket=owner["ticket"], number=2804, revision="b"*40)
    with pytest.raises(ValueError):
        request(None, "unpin-fix", id=1)
    request(1, "finish", ticket=other["ticket"], status="completed", result="ГОТОВО")
    request(0, "finish", ticket=owner["ticket"], status="completed", result="НЕ СМОГ")
    assert request(None, "status")["recovery"]
    owner = request(0, "claim", **offer())
    request(0, "bind", ticket=owner["ticket"], number=2804, revision="b"*40)
    request(0, "finish", ticket=owner["ticket"], status="completed", result="ГОТОВО")
    assert not request(None, "status")["recovery"]
    with pytest.raises(ValueError):
        request(None, "pin-fix", id=1)


def test_recovery_reversible_only_when_idle(hub):
    _, _, request = hub
    interrupted(request)
    ticket = request(1, "claim", **offer())["ticket"]
    with pytest.raises(ValueError):
        request(None, "pin-fix", id=1)
    request(1, "finish", ticket=ticket, status="pending")
    request(None, "pin-fix", id=1)
    request(None, "unpin-fix", id=1)
    assert request(1, "claim", **offer())["excluded"] == []


@pytest.mark.parametrize("status", ["failed", "pending", "rate_limited", "cancelled"])
def test_interrupted_worker_pin_requires_terminal_failure(hub, status):
    _, _, request = hub
    t = request(0, "claim", **offer())["ticket"]
    request(0, "bind", ticket=t, number=2833, revision="a"*40)
    request(0, "finish", ticket=t, status=status)
    if status == "failed":
        request(None, "pin-fix", id=1)
        assert request(1, "claim", **offer())["excluded"] == [2833]
    else:
        with pytest.raises(ValueError):
            request(None, "pin-fix", id=1)


def test_recovery_rejects_issue(hub):
    _, _, request = hub
    interrupted(request, "a"*64)
    with pytest.raises(ValueError):
        request(None, "pin-fix", id=1)


def enable_dispatch(server, order=None):
    policy = dict(order=order or {}, adaptive=True, max_parallel=3)
    path = server.db.parent / "dispatch-policy.json"
    path.write_text(json.dumps({REPO: policy}))
    server.routing = pool.pool_routing.load(path, pool.STAGES)


def test_handoff_is_bounded_and_primary_gets_wake(hub, monkeypatch):
    server, _, call = hub
    enable_dispatch(server, {"fix": ["second", "first"]})
    now = int(pool.time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    call(1, "hello", available=["fix"])
    assert "preferred" in call(0, "check", **offer())["wait"]
    assert call(1, "hello", available=["fix"])["wake"] == ["fix"]
    assert call(1, "hello", available=["fix"])["wake"] == []
    assert "preferred" in call(0, "claim", **offer())["wait"]
    now += pool.STALE + 1
    call(1, "hello", available=["fix"])
    assert "ticket" in call(0, "claim", **offer())


@pytest.mark.parametrize("integration,status,result,alternate", [
    (True,"completed","НЕ СМОГ",True), (True,"failed","Истекло время выполнения",True),
    (True,"completed","ГОТОВО",False), (True,"completed","НУЖЕН ЧЕЛОВЕК",False),
    (False,"failed","Истекло время выполнения",True), (False,"failed","",False),
    (False,"completed","НЕ СМОГ",False), (False,"cancelled","Истекло время выполнения",False),
    (False,"completed","НУЖЕН ЧЕЛОВЕК",False)])
def test_failed_review_switches_primary_only(hub, monkeypatch, integration, status, result, alternate):
    server, _, call = hub
    enable_dispatch(server, {"review": ["first","second","third"]})
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    for i,name in enumerate(("first","second","third")):
        call(None, "assign", node=name, stages=["review"])
        call(i, "hello", available=["review"])
    call(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    params = dict(offer("review"), signed_review=True)
    ticket=call(0,"claim",**params)["ticket"]
    assert call(0,"bind",ticket=ticket,integration=integration,number=42,revision="a"*40)["ok"]
    call(0,"finish",ticket=ticket,status=status,result=result)
    assert call(2,"check",**params)["wait"]=="preferred worker available"
    assert call(int(alternate),"check",**params)["ok"]
    assert "wait" in call(int(not alternate),"check",**params)
    if alternate:
        call(None,"node-pause",node="second",paused=True)
        assert call(0,"check",**params)["ok"]
        call(None,"node-pause",node="second",paused=False)
        now += 3601
        for i in (0,1):
            call(i,"hello",available=["review"])
        assert call(0,"check",**params)["ok"]


def test_explicit_pause_falls_back_immediately(hub):
    server, _, call = hub
    enable_dispatch(server, {"fix": ["second", "first"]})
    call(1, "hello", available=["fix"])
    call(None, "node-pause", node="second", paused=True)
    assert "ticket" in call(0, "claim", **offer())


def test_third_slot_needs_two_bound_peers_and_full_budget(hub):
    server, _, call = hub
    enable_dispatch(server, {"fix": ["first", "second", "third"]})
    for i in range(2):
        call(i, "hello", available=["fix"])
        t = call(i, "claim", **offer())["ticket"]
        assert "wait" in call(2, "claim", **offer()) and "wait" in call(2, "claim", **offer("merge"))
        call(i, "bind", ticket=t, number=i+1, revision="a"*40)
    assert "budget" in call(2, "claim", **offer())["wait"]
    third = call(2, "claim", **{**offer(), "remaining": vector(35)})
    assert third["excluded"] == [1, 2]
    with pytest.raises(sqlite3.IntegrityError):
        call(2, "bind", ticket=third["ticket"], number=2, revision="c"*40)
    assert call(2, "bind", ticket=third["ticket"], number=3, revision="c"*40)["ok"]


def test_dispatch_narrows_new_intake_preserves_fix_and_detects_change(hub, monkeypatch):
    server, _, call = hub
    enable_dispatch(server)
    now = int(pool.time.time())
    m = dict(repo=REPO, captured=now, last_event=now-1, rows={}, mode="app", scanned=1, generation=1,
             delivery=dict(at=now, merged=3, prs_in=16))
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: m)
    block = dict(items=[[-7, 1, 1, 0]], limit=10, active=8, flags=0, pool=1, local=1, full=1)
    report = dict(stages=dict(fix=block), captured=now, remaining=100, reset=now+60)
    call(0, "intake", report=report)
    assert call(0, "check", **offer())["wait"] == "intake at capacity"
    m["last_event"] = now+1
    assert call(0, "check", **offer())["ok"]
    m["last_event"] = now-1
    block["items"].append([8, 1, 3, 0])
    call(0, "intake", report=report)
    result = call(0, "claim", **offer())
    assert result["excluded"] == [7]
    with pytest.raises(ValueError):
        call(0, "bind", ticket=result["ticket"], number=7, revision="a"*40)
    assert call(0, "bind", ticket=result["ticket"], number=8, revision="a"*40)["ok"]
    m["delivery"].update(merged=16)
    assert pool.pool_routing.limit(block, m, now) == 10
    assert pool.pool_routing.limit(block, m, now+3601) == 10


def test_no_repeated_exclusive_election_until_peer_finishes(hub):
    server, _, call = hub
    enable_dispatch(server)
    with sqlite3.connect(server.db) as db:
        db.execute("UPDATE nodes SET stages='fix,review,merge'")
    call(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    t = call(0, "claim", **offer())["ticket"]
    call(0, "bind", ticket=t, number=1, revision="a"*40)
    params = dict(offer("review"), signed_review=True)
    review = call(1, "claim", **params)["ticket"]
    assert not call(1, "bind", ticket=review, exclusive=True)["ok"]
    call(1, "finish", ticket=review, status="pending", result="Координатор не подтвердил запуск")
    assert call(2, "claim", **params)["wait"] == "review needs sole ownership"
    call(0, "finish", ticket=t, status="completed")
    assert "ticket" in call(2, "claim", **params)


def test_routing_drain_for_ready_merge_and_keep_other_repositories_unchanged(hub, monkeypatch):
    server, _, call = hub
    enable_dispatch(server)
    t = call(0, "claim", **offer())["ticket"]
    call(0, "bind", ticket=t, number=1, revision="a"*40)
    call(2, "hello", available=["merge"])
    with sqlite3.connect(server.db) as db:
        db.execute("""INSERT INTO merge_observations
             (repo,number,head,facts,origin,created,probe_after,ready)
             VALUES(?,2,?,'{}','third',?,0,1)""",(REPO, "b"*40, int(pool.time.time())))
    monkeypatch.setattr(pool.pool_flow, "candidates", lambda *args: [[2, "b"*40]])
    assert call(1, "check", **offer())["wait"] == "queued MERGE has priority"
    assert call(2, "check", **offer("merge"))["wait"] == "repository busy"
    call(0, "finish", ticket=t, status="completed")
    assert call(2, "hello", available=["merge"])["wake"] == ["merge"]


def test_integration_wait_wakes_review_before_another_merge(hub, monkeypatch):
    server, _, call = hub
    enable_dispatch(server)
    with sqlite3.connect(server.db) as db:
        db.execute("UPDATE nodes SET stages='fix,review,merge'")
    call(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    ticket = call(0, "claim", **offer("merge"))["ticket"]
    call(0, "finish", ticket=ticket, status="completed", result="MERGE ждёт интеграционного REVIEW")
    assert call(1,"hello",available=["review"])["wake"]==["review"]
    assert call(0,"claim",**offer("merge"))["wait"]=="integration review due"
    assert call(1,"check",**offer("review"))["ok"]
    call(None, "node-pause", node="second", paused=True)
    assert call(0,"check",**offer("merge"))["ok"]


def test_dirty_review_only_yields_to_measured_alternative(hub):
    server, _, call = hub
    now = int(pool.time.time())
    m = dict(repo=REPO, captured=now, last_event=now, mode="app", scanned=1, generation=1, rows={})
    for n, state in [(1,"DIRTY"),(2,"CLEAN"),(3,"DIRTY")]:
        m["rows"][str(n)] = dict(number=n, labels=["hold"] if n==3 else [], pr=True, draft=False,
                                 head="a"*40, merge_state=state)
    report = dict(stages=dict(review=dict(items=[[1,1,0,0],[2,1,0,0]])),captured=now,remaining=50,reset=now+60)
    call(0, "intake", report=report)
    with sqlite3.connect(server.db) as db:
        node = dict(name="first", repo=REPO)
        def denied(excluded):
            return pool.pool_routing.select(db, node, "review", now, [], excluded, m, True, False)[1]
        assert denied(set()) == {1}
        assert not denied({2})
        m["generation"] += 1
        assert not denied(set())


def test_recent_empty_review_prefers_clean_green_peer_once(hub):
    server, _, call = hub
    now = int(pool.time.time())
    m = dict(repo=REPO, captured=now, last_event=now, mode="app", scanned=1, generation=1, rows={})
    for n in range(1, 8):
        m["rows"][str(n)] = dict(number=n, labels=[], pr=True, draft=False, head="a"*40,
                                 merge_state="CLEAN" if n == 2 else "BEHIND", ci="SUCCESS")
    m["rows"]["4"]["labels"] = ["ship"]
    m["rows"]["5"]["draft"] = True
    m["rows"]["6"]["ci"] = "FAILURE"
    m["rows"]["7"]["review"] = "APPROVED"
    items = [[i, 1 if i == 3 else 2, 0, 0] for i in range(1, 8)]
    call(0, "intake", report=dict(stages=dict(review=dict(items=items)), captured=now,
                                 remaining=50, reset=now+60))
    with sqlite3.connect(server.db) as db:
        db.row_factory = sqlite3.Row
        def denied(excluded=()):
            return pool.pool_routing.select(db, dict(name="first", repo=REPO), "review", now,
                                            [], set(excluded), m, True, True)[1]
        def empty(key):
            db.execute("INSERT INTO runs(token,repo,stage,started,finished,result) VALUES(?,?,?,?,?,?)",
                       (key, REPO, "review", now-60, now-10, "ПУСТО"))
        assert not denied()
        empty("first")
        assert denied() == {1}
        assert not denied({2})
        m["generation"] += 1
        assert not denied()
        m["scanned"] += 1
        m["rows"]["2"]["ci"] = "PENDING"
        assert not denied()
        m["rows"]["2"]["ci"] = "SUCCESS"
        empty("second")
        assert not denied()


def test_competing_claims_and_stale_ticket(hub):
    _, _, request = hub
    with ThreadPoolExecutor(2) as executor:
        replies = list(executor.map(lambda n: request(n, "claim", **offer()), [0, 1]))
    assert sum("ticket" in reply for reply in replies) == 1
    winner = int("ticket" in replies[1])
    ticket = replies[winner]["ticket"]
    request(winner, "bind", ticket=ticket, number=1, revision="a"*40)
    assert "wait" in request(1-winner, "claim", **offer("merge"))
    assert "budget" in request(1-winner, "claim", **{**offer(), "remaining": vector(24)})["wait"]
    second = request(1-winner, "claim", **offer())
    assert second["excluded"] == [1]
    with pytest.raises(sqlite3.IntegrityError):
        request(1-winner, "bind", ticket=second["ticket"], number=1, revision="b"*40)
    request(1-winner, "bind", ticket=second["ticket"], number=2, revision="b"*40)
    assert "wait" in request(2, "claim", **offer())
    with pytest.raises(PermissionError):
        request(2, "finish", ticket=ticket, status="completed")
    request(winner, "finish", ticket=ticket, status="completed")
    with pytest.raises(PermissionError):
        request(winner, "beat", ticket=ticket)
    with pytest.raises(PermissionError):
        request(2, "status")
    assert ticket not in json.dumps(request(None, "status"))


def test_finish_retry_after_lost_reply_does_not_touch_next_run(hub, monkeypatch):
    _, _, request = hub
    first = request(0, "claim", **offer())["ticket"]
    calls = []
    monkeypatch.setattr(pool_worker.time, "sleep", lambda _: None)

    class Transport:
        def call(self, action, **params):
            calls.append(action)
            if len(calls) == 1:
                raise TimeoutError
            response = request(0, action, **params)
            if len(calls) == 2:
                request(0, "claim", **offer())
                raise TimeoutError
            return response

    assert pool_worker.deliver_finish(Transport(), first, "failed", "")["ok"]
    assert calls == ["finish"] * 3
    assert request(None, "status")["runs"][0]["finished"] is None
    with pytest.raises(PermissionError):
        request(0, "finish", ticket=first, status="completed")
    with pytest.raises(PermissionError):
        request(1, "finish", ticket=first, status="failed")


def test_lease_recovers_after_transport_timeout_without_reassigning(hub):
    from types import SimpleNamespace

    server, _, request = hub
    ticket = request(0, "claim", **offer())["ticket"]
    params = dict(ticket=ticket, attempt=offer()["attempt"])
    request(0, "bind", ticket=ticket, number=42, revision="a"*40)
    with sqlite3.connect(server.db) as db:
        db.execute("UPDATE runs SET seen=0")
    db.close()
    with pytest.raises(PermissionError):
        request(1, "beat", **params)
    assert not request(0, "beat", ticket=ticket, attempt="wrong")["ok"]
    assert "wait" in request(1, "claim", **offer())

    delays = []

    def wait(delay):
        delays.append(delay)
        return len(delays) >= 3

    def transport(action, **data):
        if len(delays) == 1:
            raise TimeoutError
        return request(0, action, **data)

    worker = SimpleNamespace(stop=SimpleNamespace(wait=wait), client=SimpleNamespace(call=transport),
                             stage="fix", ticket=ticket, attempt_id=params["attempt"])
    pool_worker.Attempt.beat(worker)
    assert delays == [30, 5, 30]
    status = request(None, "status")
    run, = status["runs"]
    assert run["seen"] >= status["now"] - pool.STALE
    assert run["number"] == 42 and run["phase"] == "running"
    assert request(1, "claim", **offer())["excluded"] == [42]
    request(0, "finish", ticket=ticket, status="completed")
    with pytest.raises(PermissionError):
        request(0, "beat", **params)


def test_lost_heartbeat_holds_after_restart(hub, tmp_path):
    server, nodes, request = hub
    first = request(0, "claim", **offer())
    with sqlite3.connect(server.db) as db:
        db.execute("UPDATE runs SET seen=0")
    db.close()
    reboot = pool.Coordinator(tmp_path / "server")
    assert "wait" in reboot.call("claim", nodes[1]["token"], {**nodes[1], **offer()})
    assert not request(0, "beat", ticket=first["ticket"])["ok"]
    with pytest.raises(ValueError):
        request(None, "resolve", id=1, confirmation="STOPPED 1")
    for stage in ("fix", "merge"):
        request(None, "schedule", repo=REPO, stage=stage, cooldown=0, enabled=False)
    request(None, "resolve", id=1, confirmation="STOPPED 1")
    with pytest.raises(PermissionError):
        request(0, "beat", ticket=first["ticket"], attempt=offer()["attempt"])
    assert "wait" in request(1, "claim", **offer())
    with pytest.raises(PermissionError):
        request(0, "finish", ticket=first["ticket"], status="completed")


def test_serial_mode_and_machines(hub):
    _, _, request = hub
    request(None, "assign", node="first", stages=["merge"])
    assert "wait" in request(0, "claim", **offer())
    assert "ticket" in request(1, "claim", **offer(exact=False))
    assert "wait" in request(0, "claim", **offer("merge"))
    assert "wait" in request(2, "claim", **offer())
    with pytest.raises(ValueError):
        pool_worker.Client({"url": "http://other:8741"})


def test_cross_node_review_wake_is_durable_and_coalesced(hub, tmp_path):
    _, _, request = hub
    request(None, "assign", node="third", stages=["review"])
    request(None, "schedule", repo=REPO, stage="review", cooldown=900, enabled=True)
    request(None, "review-after-fix", repo=REPO, enabled=True)
    tickets = []
    for i in range(2):
        ticket = request(i, "claim", **offer())["ticket"]
        request(i, "bind", ticket=ticket, number=2804+i, revision="a"*40)
        tickets.append(ticket)
    request(0, "finish", ticket=tickets[0], status="completed", result="ГОТОВО")
    assert not request(2, "hello", available=["review"])["wake"]
    request(1, "finish", ticket=tickets[1], status="completed", result="ГОТОВО")
    pool.Coordinator(tmp_path / "server")
    assert not request(0, "hello", available=["review"])["wake"]
    assert not request(2, "hello", available=["review"], paused=True)["wake"]
    assert request(2, "hello", available=["review"])["wake"] == ["review"]
    assert not request(2, "hello", available=["review"])["wake"]
    assert "ticket" in request(2, "claim", **offer("review", False))
    assert not any(q["queued"] for q in request(None, "status")["queue"])


@pytest.mark.parametrize("fault", ["opt-out", "paused", "issue", "unbound", "failed", "already"])
def test_cross_node_wake_requires_successful_exact_fix(hub, fault):
    _, _, request = hub
    request(None, "schedule", repo=REPO, stage="review", cooldown=900, enabled=fault != "paused")
    with pytest.raises(PermissionError):
        request(0, "review-after-fix", repo=REPO, enabled=True)
    if fault != "opt-out":
        request(None, "review-after-fix", repo=REPO, enabled=True)
    ticket = request(0, "claim", **offer())["ticket"]
    if fault != "unbound":
        request(0, "bind", ticket=ticket, number=2804, revision="a"*(64 if fault == "issue" else 40))
    request(0, "finish", ticket=ticket, status="failed" if fault == "failed" else "completed",
            result="УЖЕ СДЕЛАНО" if fault == "already" else "ГОТОВО")
    assert not any(q["queued"] for q in request(None, "status")["queue"])


@pytest.mark.parametrize("outcome", ["ready", "changed", "cancel", "timeout"])
def test_local_scan_wait_before_pool_claim(monkeypatch, outcome):
    from promptpilot import merge_checkpoint, merge_election_source
    from types import SimpleNamespace
    elapsed = []
    monkeypatch.setattr(pool_worker, "time", SimpleNamespace(
        monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(pi, "_github_budget_policy", lambda _: {"lease_scope": "test", "busy_retry_seconds": 120})
    monkeypatch.setattr(merge_election_source, "_scan_owner",
                        lambda _: "busy" if not elapsed or outcome == "timeout" else None)
    monkeypatch.setattr(merge_checkpoint, "_live_claim", lambda _: outcome != "cancel")
    monkeypatch.setattr(pi, "_matching_queue", lambda _: ("test", {"changed": outcome == "changed"}, {}))
    result = pool_worker.wait_for_local_scan(object(), {"changed": False})
    assert (result is None) == (outcome == "ready")
    assert sum(elapsed) == {"ready": 3, "changed": 3, "cancel": 0, "timeout": 60}[outcome]


def test_deferred_selection_allows_one_retry_by_original_node(hub, monkeypatch):
    _, _, request = hub
    clock = 10000
    monkeypatch.setattr(pool.time, "time", lambda: clock)
    request(None, "schedule", repo=REPO, stage="fix", enabled=True, cooldown=900)
    offer1 = offer()
    first = request(0, "claim", **offer1)
    request(0, "finish", ticket=first["ticket"], status="pending")
    clock += 29
    assert request(0, "check", **offer1)["wait"] == "cooldown"
    clock += 1
    assert request(1, "claim", **offer1)["wait"] == "cooldown"
    assert request(0, "claim", **offer(exact=False))["wait"] == "cooldown"
    assert request(0, "check", **offer1)["ok"]
    assert "budget" in request(0, "claim", **dict(offer1, remaining=vector(0)))["wait"]
    retry = request(0, "claim", **offer1)
    request(0, "finish", ticket=retry["ticket"], status="pending")
    clock += 60
    assert request(0, "claim", **offer1)["wait"] == "cooldown"
    clock += 840
    assert "ticket" in request(1, "claim", **offer1)


@pytest.mark.parametrize("stage,bound,status", [
    ("fix", True, "pending"), ("fix", False, "rate_limited"),
    ("fix", False, "failed"), ("merge", False, "pending")])
def test_retry_does_not_bypass_other_cooldowns(hub, monkeypatch, stage, bound, status):
    _, _, request = hub
    clock = 10000
    monkeypatch.setattr(pool.time, "time", lambda: clock)
    request(None, "schedule", repo=REPO, stage=stage, enabled=True, cooldown=900)
    first = request(0, "claim", **offer(stage))
    if bound:
        request(0, "bind", ticket=first["ticket"], number=2804, revision="a"*40)
    request(0, "finish", ticket=first["ticket"], status=status)
    clock += 60
    assert request(0, "claim", **offer(stage))["wait"] == "cooldown"


def test_manual_request_waits_for_ready_node_and_is_consumed_once(hub):
    _, _, request = hub
    request(None, "enqueue", repo=REPO, stage="fix")
    assert not request(0, "hello", available=["fix"], paused=True)["wake"]
    assert not request(0, "hello", available=["merge"])["wake"]
    assert request(1, "hello", available=["fix"])["wake"] == ["fix"]
    assert not request(0, "hello", available=["fix"])["wake"]
    assert "ticket" in request(1, "claim", **offer())
    assert not any(q["queued"] for q in request(None, "status")["queue"])


def test_disconnected_worker_defers_without_fallback(isolated_db, monkeypatch):
    monkeypatch.setenv("PP_POOL_CONFIG", "absent.json")
    monkeypatch.setattr(worker, "_execute_task_body", lambda *a: pytest.fail("fallback"))
    isolated_db.create_task(TaskCreate(prompt="Demo - FIX", recurrence="15m"))
    task = isolated_db.get_next_runnable()
    worker.execute_task(task)
    assert isolated_db.get_task(task.id).status.value == "pending"


def test_second_worker_cannot_recover_active_local_tasks(isolated_db, monkeypatch):
    isolated_db.touch_worker_heartbeat(98765432)
    monkeypatch.setenv("PP_POOL_CONFIG", "not-read.json")
    monkeypatch.setattr(worker, "CONCURRENCY", 1)
    monkeypatch.setattr(worker.signal, "signal", lambda *_: None)
    monkeypatch.setattr(worker, "live_task_ids", lambda: pytest.fail("unexpected recovery"))
    with pytest.raises(RuntimeError, match="existing local worker"):
        worker.run_worker()


@pytest.mark.parametrize("real_worker", [False, True])
def test_signed_exact_fix_via_http(hub, isolated_db, tmp_path, monkeypatch, real_worker):
    server, clients, request = hub
    first = request(0, "claim", **offer())
    request(0, "bind", ticket=first["ticket"], number=10, revision="a"*40)
    cfg = {"repository": REPO, "trusted_account": "sample", "parallel_fix_enabled": True}
    path = tmp_path / "fix.json"
    path.write_text(json.dumps(cfg))
    with pool.ThreadingHTTPServer(("127.0.0.1", 0), pool.Handler) as http:
        http.pool = server
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            node = {**clients[1], "url": f"http://127.0.0.1:{http.server_port}", "fix_config": str(path)}
            node_path = tmp_path / "node.json"
            node_path.write_text(json.dumps(node))
            monkeypatch.setenv("PP_POOL_CONFIG", str(node_path))
            monkeypatch.setenv("PP_DATA_DIR", str(tmp_path))
            checkout = tmp_path / "repo"
            skill = checkout / ".claude/skills/fix-approved/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(fix_handoff.CONSUMER_MARKER + "\n", encoding="utf-8")
            isolated_db.create_task(TaskCreate(prompt="Demo - FIX", recurrence="15m", working_dir=str(checkout),
                                              provider="pool-probe"))
            task = isolated_db.get_next_runnable()
            monkeypatch.setattr(pi, "_matching_queue", lambda _: ("demo", {"repository": REPO}, {"id": "fix"}))
            monkeypatch.setattr(pi, "_tool_available", lambda *_: (True, ""))
            monkeypatch.setattr(pi, "load_providers", lambda: {})
            monkeypatch.setattr(pool_worker, "budget", lambda _: {k: offer()[k] for k in ("cost","remaining","reserve")})
            monkeypatch.setattr(pp, "stable_timeline", lambda *_: {"edges": []})
            monkeypatch.setattr(pp, "run_health", lambda *_a, **_k: {
                "state": "green", "findings": [], "fix_candidates": [
                    {"stage": "review", "number": 10, "head": "a"*40},
                    {"stage": "fix-issue", "number": 11, "eligibility_digest": "b"*40}]})

            def preflight(_, command, working_dir, *, env_extra):
                assert command[-2:] == ["next", "fix"]
                with monkeypatch.context() as child:
                    for key, value in env_extra.items():
                        child.setenv(key, value)
                    child.chdir(working_dir)
                    return pp.next_fix(None, cfg)

            monkeypatch.setattr(pi, "_tool_preflight", preflight)
            if real_worker:
                monkeypatch.setattr(pi, "dispatch_gate", lambda _: None)
                monkeypatch.setattr(worker, "build_cmd", lambda *a, **kw: [
                    sys.executable, "-X", "utf8", "-c",
                    "import os; assert os.environ['PP_PIPELINE_REPLICAS']=='2'; "
                    "assert os.environ['PP_PIPELINE_TARGET_TOKEN']; print('ИТОГ: ПУСТО')"])
                worker.execute_task(task)
                latest = isolated_db.get_task(task.id)
                assert latest.status.value == "completed", latest.error
                assert pool_worker.current.get() is None
                done = request(None, "status")["runs"][1]
                assert done["number"] == 11 and done["status"] == "completed"
                return
            attempt, reason = pool_worker.acquire(task)
            assert not reason
            try:
                route = pi.execution_route(task, "canonical FIX", str(checkout))
                assert route["action"] == "prompt", route.get("reason")
                assert route["target"]["number"] == 11
                assert not attempt.confirm(task, {"queue_id": "fix"})
                assert attempt.confirm(task, route)
                assert request(None, "status")["runs"][0]["number"] == 11
                isolated_db.mark_completed(task.id, "done")
            finally:
                attempt.close(task, True)
            assert request(None, "status")["runs"][1]["status"] == "completed"
        finally:
            http.shutdown()
            thread.join()


def test_fill_free_slot_only_once(hub):
    _, _, request = hub
    ticket = request(0, "claim", **offer())["ticket"]
    request(0, "bind", ticket=ticket, number=23, revision="a"*40)
    assert not request(1, "hello", available=["fix"])["wake"]
    request(None, "refill", repo=REPO, enabled=True)
    assert not request(0, "hello", available=["fix"])["wake"]
    assert not request(1, "hello", available=["fix"], paused=True)["wake"]
    assert request(1, "hello", available=["fix"])["wake"] == ["fix"]
    assert not request(2, "hello", available=["fix"])["wake"]
    assert 23 in request(1, "claim", **offer())["excluded"]


@pytest.mark.parametrize("result,expected", [("ГОТОВО", ["fix"]), ("ПУСТО", []), ("НЕ СМОГ", [])])
def test_refill_after_merge_and_daily_usage(hub, monkeypatch, result, expected):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    request(None, "refill", repo=REPO, enabled=True)
    ticket = request(0, "claim", **offer("merge", False))["ticket"]
    monkeypatch.setattr(pool.time, "time", lambda: 100060)
    request(0, "finish", ticket=ticket, status="completed", result=result)
    assert request(1, "hello", available=["fix"])["wake"] == expected
    assert request(None, "status")["nodes"][0]["busy_seconds"] == 60
    monkeypatch.setattr(pool.time, "time", lambda: 186430)
    assert request(None, "status")["nodes"][0]["busy_seconds"] == 30


def test_one_parallel_wake_does_not_chain_past_waiting_merge(hub, monkeypatch):
    _, _, request = hub
    request(None, "refill", repo=REPO, enabled=True)
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    first = request(0, "claim", **offer())["ticket"]
    request(0, "bind", ticket=first, number=23, revision="a"*40)
    monkeypatch.setattr(pool.time, "time", lambda: 100010)
    request(None, "enqueue", repo=REPO, stage="merge")
    assert request(1, "hello", available=["merge", "fix"])["wake"] == ["fix"]
    second = request(1, "claim", **offer())["ticket"]
    request(1, "bind", ticket=second, number=24, revision="b"*40)
    request(0, "finish", ticket=first, status="completed", result="ГОТОВО")
    assert not request(0, "hello", available=["merge", "fix"])["wake"]
    request(1, "finish", ticket=second, status="completed", result="ГОТОВО")
    assert request(0, "hello", available=["merge", "fix"])["wake"] == ["merge"]


def test_last_budget_wait_is_scoped_expires_and_clears(hub, monkeypatch):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    denied = offer()
    denied["remaining"]["core"] = 7
    assert "wait" in request(0, "claim", **denied)
    first, second, _ = request(None, "status")["nodes"]
    assert first["budget_wait"]["needed"] == 15
    assert second["budget_wait"] is None
    monkeypatch.setattr(pool.time, "time", lambda: 100181)
    assert request(None, "status")["nodes"][0]["budget_wait"] is None
    request(0, "claim", **denied)
    request(0, "claim", **offer())
    assert request(None, "status")["nodes"][0]["budget_wait"] is None


@pytest.mark.parametrize("reset,delay", [(100500, 500), (103000, 600), (None, 0), (99999, 0), (200000, 0)])
def test_negative_quota_hint_is_bounded_and_node_stage_local(hub, monkeypatch, reset, delay):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    args = dict(offer(), core_reset=reset, remaining=vector(0))
    assert "wait" in request(0, "claim", **args)
    assert request(1, "check", **offer())["ok"]
    assert request(0, "check", **offer("merge", False))["ok"]
    if delay:
        assert "wait" in request(0, "check", **offer())
        assert request(None, "status")["nodes"][0]["budget_wait"]["skipped"] == 1
    monkeypatch.setattr(pool.time, "time", lambda: 100000 + delay)
    assert request(0, "check", **offer())["ok"]
    assert "wait" in request(0, "claim", **args)


def test_peer_reservation_is_not_cached_as_exhaustion(hub, monkeypatch):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    ticket = request(0, "claim", **offer())["ticket"]
    request(0, "bind", ticket=ticket, number=3, revision="a"*40)
    assert "wait" in request(1, "claim", **dict(offer(), remaining=vector(20), core_reset=101000))
    request(0, "finish", ticket=ticket, status="failed")
    assert request(1, "check", **offer())["ok"]


def test_observation_expiry_fencing_and_advisory_only(hub, monkeypatch):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    old = request(0, "observe")["ticket"]
    assert request(1, "observe")["wait"] == 120
    monkeypatch.setattr(pool.time, "time", lambda: 100301)
    current = request(1, "observe")["ticket"]
    data = dict(queues={"fix": 23}, captured=100301, delivery="a"*64)
    for who, ticket in [(0, old), (0, current)]:
        with pytest.raises(ValueError):
            request(who, "publish", ticket=ticket, **data)
    with pytest.raises(ValueError):
        request(1, "publish", ticket=current, queues={"fix": "unsafe"}, captured=100301)
    request(1, "publish", ticket=current, **data)
    assert request(0, "observe")["wait"] == 120
    monkeypatch.setattr(pool.time, "time", lambda: 100451)
    check = request(0, "observe")
    assert check["delivery"] == "a"*64
    assert request(0, "release", ticket=check["ticket"], unchanged=True)["wait"] == 90
    status = request(None, "status")
    assert not status["runs"]
    assert json.loads(status["observations"][0]["queues"]) == {"fix": 23}
    assert "ticket" not in status["observations"][0]
    assert not any(q["queued"] for q in status["queue"])


def test_observer_skips_only_configured_profile_and_falls_back(monkeypatch):
    from promptpilot import pool_observer as observer
    calls = []
    monkeypatch.setattr(pi, "sample_active_profiles", lambda series, profile_ids: calls.append(profile_ids) or {})
    monkeypatch.setattr(observer, "reserve", lambda k, p: 45 if k == "a" else None)
    assert observer.sample([], ["a", "b"], {"a": {}, "b": {}})[1] == {"a": 45}
    assert calls == [{"b"}]
    monkeypatch.setattr(observer, "reserve", lambda k, p: 1/0)
    observer.sample([], ["a"], {"a": {}})
    assert calls[-1] == {"a"}


def test_observer_yields_to_active_stage_and_resumes_after_finish(hub):
    _, _, request = hub
    ticket = request(0, "claim", **offer("merge", exact=False))["ticket"]
    for who in (0, 1):
        assert request(who, "observe") == {"wait": 60}
    request(0, "finish", ticket=ticket, status="completed", result="ok")
    assert "ticket" in request(1, "observe")


def test_observer_respects_shared_rest_retry_without_blocking_release(hub, monkeypatch):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    ticket = request(1, "observe")["ticket"]
    low = offer("merge", exact=False)
    low["remaining"]["core"] = 11
    assert "wait" in request(0, "claim", **low, core_reset=100100)
    request(1, "release", ticket=ticket)
    monkeypatch.setattr(pool.time, "time", lambda: 100030)
    assert request(1, "observe") == {"wait": 60}
    monkeypatch.setattr(pool.time, "time", lambda: 100100)
    assert "ticket" in request(1, "observe")


def test_stale_execution_does_not_freeze_observer(hub, monkeypatch):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    request(0, "claim", **offer("merge", exact=False))
    monkeypatch.setattr(pool.time, "time", lambda: 100001 + pool.STALE)
    assert "ticket" in request(1, "observe")


def test_alternating_stage_probes_preserve_each_denial(hub, monkeypatch):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    fix, merge = offer(), offer("merge", False)
    for args, reset in [(fix, 100050), (merge, 100090)]:
        assert "wait" in request(0, "claim", **dict(args, core_reset=reset, remaining=vector(0)))
    assert all("wait" in request(0, "check", **args) for args in (fix, merge))
    monkeypatch.setattr(pool.time, "time", lambda: 100050)
    assert request(0, "check", **fix)["ok"]
    assert "wait" in request(0, "check", **merge)
    assert request(1, "check", **merge)["ok"]


def test_scheduled_fix_yields_to_available_queued_merge(hub, monkeypatch):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    request(None, "enqueue", repo=REPO, stage="merge")
    assert request(0, "hello", available=["merge"])["wake"] == ["merge"]
    assert request(1, "check", **offer())["wait"] == "queued MERGE has priority"
    assert request(1, "claim", **offer())["wait"] == "queued MERGE has priority"
    assert "ticket" in request(0, "claim", **offer("merge", False))


@pytest.mark.parametrize("reason", ["paused", "stale", "quota", "unavailable"])
def test_unavailable_merge_does_not_block_fix(hub, monkeypatch, reason):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    request(None, "enqueue", repo=REPO, stage="merge")
    request(0, "hello", available=[] if reason == "unavailable" else ["merge"], paused=reason == "paused")
    if reason == "stale":
        monkeypatch.setattr(pool.time, "time", lambda: 100001 + pool.STALE)
    if reason == "quota":
        low = dict(offer("merge", False), remaining=vector(0), core_reset=100120)
        assert "wait" in request(0, "claim", **low)
    assert "ticket" in request(1, "claim", **offer())


def test_shared_discovery_is_advisory_and_monotonic(hub, monkeypatch):
    server, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    assert request(0, "catalog") == {"catalog": None}
    ids = {"fix": [-5, 9], "merge": [2975]}
    request(0, "catalog", captured=99990, entries=ids)
    old = request(1, "catalog", captured=99989, entries={"fix": [8]})
    assert old["catalog"]["entries"] == ids
    assert request(1, "catalog")["catalog"]["producer"] == "first"
    assert request(1, "observe") == {"wait": 120}
    other = server.add("other", "sample/else", ["fix"])
    assert server.call("catalog", other["token"], other)["catalog"] is None
    assert request(1, "claim", **offer())["ticket"]
    monkeypatch.setattr(pool.time, "time", lambda: 100890)
    assert request(0, "catalog")["catalog"] is None
    assert not request(None, "status")["catalogs"]


@pytest.mark.parametrize("bad", [[True], [0], ["body"], [-5, 5], [10**9], list(range(1, 152))])
def test_shared_catalog_rejects_invalid_entries(hub, monkeypatch, bad):
    _, _, request = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    with pytest.raises(ValueError):
        request(0, "catalog", captured=100000, entries={"merge": bad})
    assert request(1, "catalog")["catalog"] is None


def test_catalog_only_contains_bounded_numeric_links():
    from promptpilot.pool_catalog import entries
    items = [{"kind": "issue", "number": 9, "body": "private"}]
    items += [{"kind": "pr", "number": i, "title": "private"} for i in range(10, 210)]
    assert entries({"fix": {"items": items}}) == {"fix": [-9] + list(range(10, 159))}


def test_launcher_reload_finishes_worker_before_handoff(isolated_db, monkeypatch):
    from promptpilot import workflows
    monkeypatch.setenv("PP_POOL_CONFIG", "no-network")
    monkeypatch.setenv("PP_RELOAD_VIA_LAUNCHER", "1")
    monkeypatch.setattr(pool_worker, "announce", lambda stop: None)
    monkeypatch.setattr(worker, "CONCURRENCY", 1)
    monkeypatch.setattr(worker.signal, "signal", lambda *_: None)
    monkeypatch.setattr(worker, "live_task_ids", lambda: set())
    monkeypatch.setattr(workflows, "sync_all_tasks", lambda: None)
    monkeypatch.setattr(worker.os, "execv", lambda *_: pytest.fail("detached worker"))
    versions = iter((1, 2))
    monkeypatch.setattr(worker, "_code_snapshot", lambda: next(versions))
    with pytest.raises(SystemExit) as reload:
        worker.run_worker()
    assert reload.value.code == 75
    assert isolated_db.worker_runtime_status()["state"] != "online"


def test_queued_review_has_a_bounded_turn_after_merge_before_scheduled_triage(hub, monkeypatch):
    server, _, req = hub
    server.routing[REPO] = dict(order={}, max_parallel=2, adaptive=True)
    req(None, "assign", node="second", stages=["review"])
    req(None, "assign", node="third", stages=["triage"])
    for stage in ("review", "triage"):
        req(None, "schedule", repo=REPO, stage=stage, cooldown=0, enabled=True)
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    merge = req(0, "claim", **offer("merge", False))["ticket"]
    req(None, "enqueue", repo=REPO, stage="review")
    now += 300
    req(0, "beat", ticket=merge)
    assert not req(1, "hello", available=["review"])["wake"]
    req(0, "finish", ticket=merge, status="completed", result="ПУСТО")
    def triage():
        return req(2, "check", **offer("triage", False))
    assert triage()["wait"] == "queued review due"
    assert req(0, "check", **offer("merge", False))["ok"]
    req(None, "node-pause", node="second", paused=True)
    assert triage()["ok"]
    req(None, "node-pause", node="second", paused=False)
    assert req(1, "hello", available=["review"])["wake"] == ["review"]
    assert triage()["wait"] == "queued review due"
    now += pool.STALE
    assert triage()["ok"]


def test_pending_review_can_wake_signed_peer_beside_bound_fix(hub):
    server, _, req = hub
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    server.routing[REPO] = dict(order={}, max_parallel=2, adaptive=True)
    review = dict(offer("review", False), signed_review=True)
    first = req(1, "claim", **review)["ticket"]
    req(1, "bind", ticket=first, number=8, revision="a"*40)
    req(1, "finish", ticket=first, status="completed", result="ГОТОВО")
    fix = req(0, "claim", **offer())["ticket"]
    req(None, "enqueue", repo=REPO, stage="review")
    assert not req(1, "hello", available=["review"])["wake"]
    req(0, "bind", ticket=fix, number=10, revision="b"*40)
    assert not req(1, "hello", available=["review"], paused=True)["wake"]
    assert req(1, "hello", available=["review"])["wake"] == ["review"]
    assert not req(1, "hello", available=["review"])["wake"]
    assert "wait" in req(1, "claim", **offer("review", False))
    signed = req(1, "claim", **review)
    assert signed["excluded"] == [10]
    assert not req(1, "bind", ticket=signed["ticket"], exclusive=True)["ok"]


@pytest.mark.parametrize("first", ["fix", "review"])
def test_signed_review_concurrent_fix(hub, first):
    _, _, req = hub
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    review = dict(offer("review", False), signed_review=True)
    one, two = ((0, offer()), (1, review)) if first == "fix" else ((1, review), (0, offer()))
    ticket = req(one[0], "claim", **one[1])["ticket"]
    assert "wait" in req(two[0], "claim", **two[1])
    req(one[0], "bind", ticket=ticket, number=10, revision="a"*40)
    reply = req(two[0], "claim", **two[1])
    assert reply["excluded"] == [10]
    if first == "fix":
        assert not req(1, "bind", ticket=reply["ticket"], exclusive=True)["ok"]
    with pytest.raises(sqlite3.IntegrityError):
        req(two[0], "bind", ticket=reply["ticket"], number=10, revision="b"*40)
    assert req(two[0], "bind", ticket=reply["ticket"], number=11, revision="b"*40)["ok"]
    assert "wait" in req(2, "claim", **offer("merge"))


@pytest.mark.parametrize("fault", ["integration", "stale", "review_changed", "legacy", "manual",
                                   "multiple", "no_budget", "new_head", "pause", "ok"])
def test_direct_merge_alongside_ordinary_review(hub, monkeypatch, fault):
    server, _, req = hub
    server.routing[REPO] = dict(order={}, max_parallel=3, adaptive=True)
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    ticket = req(1, "claim", **dict(offer("review", False), signed_review=True))["ticket"]
    req(1, "bind", ticket=ticket, number=11, revision="b"*40, integration=fault=="integration")
    now = int(time.time())
    review = dict(number=11, pr=True, draft=False, head="b"*40, labels=[])
    item = dict(number=22, pr=True, draft=False, head="a"*40, labels=["reviewed","ship"],
                ci="SUCCESS", merge_state="CLEAN")
    mirror = dict(repo=REPO, mode="app", generation=1, scanned=1, captured=now,
                  last_event=now, rows={"11":review, "22":item})
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *a:mirror)
    if fault=="stale":
        mirror["generation"]+=1
    if fault=="review_changed":
        review["head"]="d"*40
    if fault=="manual":
        item["labels"].append("hold")
    if fault=="multiple":
        mirror["rows"]["23"]=dict(item, number=23)
    merge=dict(offer("merge",False), direct_merge=fault!="legacy")
    if fault=="no_budget":
        merge.update(remaining=vector(20))
    reply=req(0,"claim",**merge)
    if fault not in ("ok","new_head","pause"):
        assert "wait" in reply
        return
    assert reply["direct_merge"]==[22,"a"*40] and reply["exact"]
    assert "wait" in req(2,"check",**offer())
    args=dict(ticket=reply["ticket"],number=22,revision="a"*40,direct_merge=True)
    for field,value in [("number",11),("revision","d"*40),("exclusive",True),("direct_merge",False)]:
        assert not req(0,"bind",**dict(args,**{field:value}))["ok"]
    if fault=="new_head":
        item["head"]="e"*40
    if fault=="pause":
        req(None,"node-pause",node="first",paused=True)
    assert req(0,"bind",**args)["ok"]==(fault=="ok")
    assert "wait" in req(2,"check",**offer())
    req(0,"finish",ticket=reply["ticket"],status="pending")
    assert req(1,"beat",ticket=ticket)["ok"]


def test_integration_review_only_with_exact_allowlisted_peer(hub,tmp_path,monkeypatch):
    from types import SimpleNamespace
    from promptpilot import fallback_handoff as fh
    server,clients,req=hub
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE",str(tmp_path/"key"))
    server.routing[REPO]=dict(order={},max_parallel=3,adaptive=True)
    for name in ("first","second","third"):
        req(None,"assign",node=name,stages=["review"])
    req(None,"schedule",repo=REPO,stage="review",cooldown=0,enabled=True)
    review=dict(offer("review",False),signed_review=True)
    first=req(0,"claim",**review)["ticket"]
    req(0,"bind",ticket=first,number=11,revision="b"*40)
    reply=req(1,"claim",**review)
    second=reply["ticket"]
    args=dict(ticket=second,number=22,revision="a"*40,integration=True)
    for allow in [[],[[11,"d"*40]],[[23,"b"*40]],[[11,"b"*40],[22,"a"*40]]]:
        assert not req(1,"bind",**args,parallel_content=allow)["ok"]
    owner=dict(number=22,head="a"*40,stage="integration-review",review_depth=0)
    peer=dict(number=11,head="b"*40,stage="review",review_depth=0)
    config=dict(repository=REPO,trusted_account="owner",base_branch="main",health_command=["checker"],
                parallel_content_review=True,review_completion_gate="target-v1",fallback_handoff="target-v1")
    health=dict(state="yellow",integration_owner=owner,merge_executable=[],review_candidates=[owner],
                findings=[dict(code="single_flight_barrier",severity="yellow",pr=22)],
                content_review_candidates=[peer],parallel_review_candidates=[peer])
    preflight=fh.create(config,health,"review",owner,"integration")
    route=dict(queue_id="review",mode="skill",preflight=preflight,target=preflight["target"],
               next_already_run=True,integration_review_provider="local",gate_command=["gate"])
    client=SimpleNamespace(config=clients[1],call=lambda action,**kw:req(1,action,**kw))
    attempt=pool_worker.Attempt(client,reply,"review",None)
    try:
        assert attempt.confirm(None,route)
    finally:
        attempt.close(None,False)
    assert "wait" in req(2,"check",**review)


@pytest.mark.parametrize("fault", ["ok", "old_worker", "stale", "expired", "held", "changed",
                                   "finished", "lost", "disabled", "pause", "new_owner_head"])
def test_integration_first_requires_two_matching_elections(hub, tmp_path, monkeypatch, fault):
    from types import SimpleNamespace
    from promptpilot import fallback_handoff as fh
    server, clients, req = hub
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE", str(tmp_path / "key"))
    server.routing[REPO] = dict(order={}, max_parallel=3, adaptive=True)
    for name in ("first", "second", "third"):
        req(None, "assign", node=name, stages=["review", "merge", "fix"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    params = dict(offer("review", False), signed_review=True, paired_review=True)
    owner = dict(number=22, head="a"*40, stage="integration-review", review_depth=0)
    peer = dict(number=11, head="b"*40, stage="review", review_depth=0)
    health = dict(state="yellow", integration_owner=owner, review_candidates=[owner], merge_executable=[],
                  findings=[dict(code="single_flight_barrier", severity="yellow", pr=22)],
                  content_review_candidates=[peer], parallel_review_candidates=[peer])
    cfg = dict(repository=REPO, trusted_account="owner", base_branch="main", health_command=["checker"],
               parallel_content_review=True, review_completion_gate="target-v1", fallback_handoff="target-v1")
    now = int(time.time())
    mirror = dict(repo=REPO, mode="app", generation=1, scanned=1, captured=now, last_event=now,
                  rows={str(p["number"]):dict(p, pr=True, draft=False, labels=[]) for p in [owner, peer]})
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *a: mirror)
    def attempt(i, reply):
        client = SimpleNamespace(config=clients[i], call=lambda action, **kw: req(i, action, **kw))
        return pool_worker.Attempt(client, reply, "review", None)
    first = attempt(0, req(0, "claim", **params))
    preflight = fh.create(cfg, health, "review", owner, "integration")
    route = dict(queue_id="review", mode="skill", preflight=preflight, target=preflight["target"],
                 next_already_run=True, integration_review_provider="local", gate_command=["gate"])
    try:
        assert first.confirm(None, route)
        assert "wait" in req(1, "check", **offer("merge", False))
        if fault == "ok":
            req(None, "idle-dispatch", repo=REPO, enabled=True)
            hello = dict(available=["review"], paired_review=True)
            assert not req(1, "hello", **hello, paused=True)["wake"]
            assert req(1, "hello", **hello)["wake"] == ["review"]
            assert not req(1, "hello", **hello)["wake"]
            assert req(1, "claim", **offer())["wait"] == "parallel review invited"
            assert req(2, "check", **offer())["ok"]
            with monkeypatch.context() as m:
                m.setattr(pool.time, "time", lambda: now+pool.STALE+5)
                assert req(0, "beat", ticket=first.ticket, attempt=params["attempt"])["ok"]
                assert req(1, "check", **offer())["ok"]
        if fault == "old_worker":
            params.pop("paired_review")
        if fault == "stale":
            mirror["generation"] += 1
        if fault == "held":
            mirror["rows"]["11"]["labels"] = ["hold"]
        reply = req(1, "claim", **params)
        if fault in ("old_worker", "stale", "held"):
            assert "wait" in reply
            return
        assert reply["paired_review"] == {"owner":[22,"a"*40], "targets":[[11,"b"*40]]}
        assert 22 in reply["excluded"]
        args = dict(ticket=reply["ticket"], number=11, revision="b"*40, review_owner=[22,"a"*40])
        for bad in [dict(integration=True), dict(exclusive=True), dict(number=22), dict(number=12),
                    dict(review_owner=[22,"c"*40]), dict(revision="c"*40)]:
            assert not req(1, "bind", **{**args, **bad})["ok"]
        if fault == "changed":
            mirror["rows"]["11"]["head"] = "d"*40
        if fault == "new_owner_head":
            mirror["rows"]["22"]["head"] = "d"*40
        if fault == "finished":
            req(0, "finish", ticket=first.ticket, status="completed", result="ГОТОВО")
        if fault in ("lost", "expired"):
            later = now + (150 if fault == "lost" else 7300)
            monkeypatch.setattr(pool.time, "time", lambda: later)
            mirror.update(captured=later)
            assert req(1, "beat", ticket=reply["ticket"], attempt=params["attempt"])["ok"]
            if fault == "expired":
                assert req(0, "beat", ticket=first.ticket, attempt=params["attempt"])["ok"]
        if fault == "disabled":
            server.routing[REPO]["adaptive"] = False
        if fault == "pause":
            req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=False)
        if fault != "ok":
            assert not req(1, "bind", **args)["ok"]
            return
        second = attempt(1, reply)
        try:
            assert not second.confirm(None, route)
            lease = dict(version=1, number=11, head="b"*40, stage="review", repository=REPO,
                         expires_at=now+3600, completion_gate="target-v1")
            def audit():
                pre = dict(action="audit", target=peer, lease=pp.encode_signed_lease(lease))
                return second.confirm(None, dict(queue_id="review", mode="tool", preflight=pre))
            assert not audit()
            lease["pool_review_owner"] = [22, "a"*40]
            assert audit()
            assert "wait" in req(2, "check", **params)
        finally:
            second.close(None, False)
    finally:
        first.close(None, False)


def test_exclusive_review_keeps_target_and_respects_contributors(hub, tmp_path):
    from types import SimpleNamespace
    server, _, req = hub
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    ticket = req(1, "claim", **offer("review", False), signed_review=True)["ticket"]
    feeds = []
    server.team = SimpleNamespace(path=tmp_path/"team.db",
                                  call=lambda action, data: feeds.append((action, data["items"])))
    with sqlite3.connect(server.team.path) as db:
        db.execute("CREATE TABLE jobs(repo,number,stage,state,automatic,member,finished)")
        db.execute("INSERT INTO jobs VALUES(?,43,'review','running',1,7,NULL)", (REPO,))
        db.commit()
        bind = dict(ticket=ticket, exclusive=True, number=43, revision="a"*40)
        assert not req(1, "bind", **bind)["ok"]
        db.execute("UPDATE jobs SET state='queued',member=NULL")
        db.commit()
        assert req(1, "bind", **bind) == {"ok": True, "exclusive_target": [43, "a"*40]}
        assert db.execute("SELECT state FROM jobs").fetchone()[0] == "cancelled"
    assert "wait" in req(0, "claim", **offer())
    req(0, "catalog", captured=int(pool.time.time()), entries={"review": [43, 44]})
    assert feeds == [("sync", [44])]


def test_pair_respects_contributor_assignments(hub, tmp_path):
    import sqlite3
    from types import SimpleNamespace
    server, _, _ = hub
    server.team = SimpleNamespace(path=tmp_path/"team.db")
    with sqlite3.connect(server.team.path) as db:
        db.execute("CREATE TABLE jobs(repo,number,stage,state,automatic,member,finished)")
        for n, state, auto, member in [(1, "queued", 1, None), (2, "running", 1, 7),
                                       (3, "queued", 0, None), (4, "quarantine", 1, 7)]:
            db.execute("INSERT INTO jobs VALUES(?,?,'review',?,?,?,NULL)", (REPO,n,state,auto,member))
        db.commit()
        assert server.assigned_reviews(REPO, 10) == {2,3,4}
        assert db.execute("SELECT count(*) FROM jobs WHERE state='cancelled'").fetchone()[0] == 0
        for n in (1,2,3,4):
            assert server.assigned_reviews(REPO, 10, reserve=n) == {2,3,4}
        assert db.execute("SELECT number FROM jobs WHERE state='cancelled'").fetchall() == [(1,)]


def test_review_scratch_is_private_and_only_cleaned_after_stop(tmp_path,monkeypatch):
    from types import SimpleNamespace
    root=tmp_path.resolve()
    client=SimpleNamespace(config={"review_scratch_dir":str(root)})
    a=SimpleNamespace(client=client)
    env=dict(TEMP="prior")
    pool_worker.review_scratch(a,env)
    assert env==dict(TEMP="prior")
    a.review_expires=12345
    info=SimpleNamespace(free=6*1024**3)
    monkeypatch.setattr(pool_worker.shutil,"disk_usage",lambda _:info)
    pool_worker.review_scratch(a,env)
    assert env==dict(TEMP="prior")
    info.free=8*1024**3
    pool_worker.review_scratch(a,env)
    path=a.scratch[1]
    assert path.parent==root and path.is_dir()
    assert set(env.values())=={str(path)} and set(env)=={"TMP","TMPDIR","TEMP","GOTMPDIR"}
    (path/"sqlite.db").write_bytes(b"test")
    (root/"keep").write_text("outside")
    a.stop=threading.Event()
    a.context=pool_worker.current.set(a)
    pool_worker.Attempt.close(a,None,False)
    assert path.is_dir()
    saved=a.scratch
    a.scratch=(*saved[:2],-1)
    pool_worker.cleanup_review_scratch(a)
    assert path.exists()
    a.scratch=saved
    pool_worker.cleanup_review_scratch(a)
    assert not path.exists() and (root/"keep").exists()


def test_review_time_budget_preserves_completion_window():
    from types import SimpleNamespace
    task=SimpleNamespace(task_timeout=5400)
    assert worker._review_time_hint(task,None,0)==""
    assert "01:20:00 UTC" in worker._review_time_hint(task,7200,0)
    assert "00:25:00 UTC" in worker._review_time_hint(task,1800,0)
    task.task_timeout=0
    assert "01:50:00 UTC" in worker._review_time_hint(task,7200,0)


def test_parallel_merge_worker_never_allows_another_target_or_provider():
    from types import SimpleNamespace
    calls=[]
    client=SimpleNamespace(config=dict(repository=REPO),call=lambda action,**kw:calls.append((action,kw)) or {"ok":True})
    attempt=SimpleNamespace(client=client,stage="merge",ticket="ticket",excluded=[11],direct_merge=[22,"a"*40])
    ctx=pool_worker.current.set(attempt)
    try:
        assert not pool_worker.Attempt.confirm(attempt,None,dict(queue_id="merge"))
        lease=dict(version=1,stage="merge",repository=REPO,number=22,head="a"*40,snapshot="digest",
                   proof={"outcome":"reviewed"})
        def check(**change):
            return pool_worker.bind_direct_merge(dict(action="merge",target=dict(number=22, head="a"*40),
                lease=pp.encode_lease(dict(lease,**change))))
        for change in [dict(number=11),dict(repository="a/b"),dict(mode="carry"),dict(intent={}),
                       dict(head="b"*40),dict(proof={"outcome":"changes-requested"})]:
            assert not check(**change)
        for action in ("fallback","wait","cleanup","empty","error"):
            assert not pool_worker.bind_direct_merge(dict(action=action))
        assert not calls
        assert check() and check(ready_owner=True,owner_stage="integration-merge-ready")
        assert [c[0] for c in calls]==["bind","bind"]
    finally:
        pool_worker.current.reset(ctx)


def test_signed_review_worker_verifies_lease_and_exclusive_fallback(hub, tmp_path, monkeypatch):
    from types import SimpleNamespace
    import time
    _, clients, req = hub
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE", str(tmp_path / "key"))
    client = SimpleNamespace(config=clients[1], call=lambda action, **kw: req(1, action, **kw))
    for fallback in (False, True):
        reply = req(1, "claim", **offer("review", False), signed_review=True)
        attempt = pool_worker.Attempt(client, reply, "review", None)
        try:
            target = dict(stage="review", number=42, head="a"*40)
            lease = pp.encode_signed_lease(dict(target, version=1, repository=REPO,
                        completion_gate="target-v1", expires_at=int(time.time())+3600))
            preflight = dict(action="audit", target=dict(target, number=43), lease=lease)
            route = dict(queue_id="review", mode="tool", preflight=preflight)
            assert not attempt.confirm(None, route)
            preflight["target"] = target
            if fallback:
                preflight["action"] = "fallback"
            assert attempt.confirm(None, route)
            assert req(0, "check", **offer()).get("ok", False) == (not fallback)
            req(1, "finish", ticket=reply["ticket"], status="completed")
        finally:
            attempt.close(None, False)

def test_control_profile_round_trip(hub):
    _, _, req = hub
    info = dict(profiles={"fast": "FIX low", "full": "FIX high"}, active="fast", secret="no")
    req(0, "hello", fleet=info)
    assert "secret" not in req(None, "status")["nodes"][0]["fleet"]
    with pytest.raises(ValueError):
        req(None, "profile", node="first", name="other")
    with pytest.raises(PermissionError):
        req(0, "profile", name="full")
    req(None, "profile", node="first", name="full")
    assert req(0, "hello", fleet=info)["profile"] == "full"
    assert "profile" not in req(1, "hello", fleet=info)
    assert "profile" not in req(0, "hello", fleet=dict(info, active="full"))


def test_control_endpoint_scoped(hub):
    import http.client
    import secrets
    server, _, _ = hub
    key = secrets.token_urlsafe(32)
    server.key.with_name("control.key").write_text(key)
    with pool.ThreadingHTTPServer(("127.0.0.1", 0), pool.Handler) as httpd:
        httpd.pool, httpd.control = server, True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            for action, token, expected in [("status", key, 200), ("status", server.key.read_text(), 403),
                                            ("resolve", key, 403), ("team-link", key, 403), ("hello", key, 403)]:
                conn = http.client.HTTPConnection(*httpd.server_address)
                conn.request("POST", "/v1/"+action, "{}", {"Authorization": "Bearer "+token})
                assert conn.getresponse().status == expected
                conn.close()
        finally:
            httpd.shutdown()


def test_usage_window_is_selected_by_duration(tmp_path):
    from datetime import datetime
    import time
    now = int(time.time())
    root = tmp_path / datetime.fromtimestamp(now).strftime("%Y/%m/%d")
    root.mkdir(parents=True)
    event = {"type": "event_msg", "timestamp": datetime.fromtimestamp(now).isoformat(),
             "payload": {"type": "token_count", "rate_limits": {"limit_id": "codex", "primary":
                         {"used_percent": 17, "window_minutes": 10080, "resets_at": now+1200}}}}
    (root / "rollout-sample.jsonl").write_text(json.dumps(event))
    result = pool_worker.codex_windows(tmp_path, now)
    assert result == {"10080": [17, now+1200, now]}
    assert pool.fleet_info(result, now+1200)["limits"] == {}

@pytest.mark.parametrize("stamp,allowed", [
    ("2026-12-21T22:59:59+00:00", False),
    ("2026-12-21T23:00:00+00:00", True),
    ("2026-12-22T06:59:59+00:00", True),
    ("2026-12-22T07:00:00+00:00", False),
    ("2026-07-21T22:00:00+00:00", True),
    ("2026-07-22T06:00:00+00:00", False),
])
def test_belgrade_window(hub, monkeypatch, stamp, allowed):
    from datetime import datetime
    coordinator, _, req = hub
    now = datetime.fromisoformat(stamp).timestamp()
    monkeypatch.setattr(pool.time, "time", lambda: now)
    coordinator.hours["first"] = dict(start=0, end=8, zone="Europe/Belgrade")
    req(0, "hello", available=["fix"])
    first, second = req(None, "status")["nodes"][:2]
    assert first["outside"] is not allowed
    assert not second["outside"]
    assert first["available"] == ("fix" if allowed else "")
    if not allowed:
        for action in ("check", "claim"):
            assert req(0, action, stage="fix")["wait"] == "outside working hours"


def test_balance_uses_local_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(pool_worker, "_limit_cache", {})
    calls = []
    def measure(path):
        calls.append(path)
        return {"300": [92, int(pool.time.time())+600, int(pool.time.time())]}
    monkeypatch.setattr(pool_worker, "account_windows", measure)
    config = dict(quota_cli=str(tmp_path/"cli"), usage_home=str(tmp_path), share_limits=True, quota_balance=True)
    for _ in range(2):
        info = pool_worker.fleet_snapshot(config)
        assert info["balance"] and info["300"][0] == 92
    assert len(calls) == 1


@pytest.mark.parametrize("stage", ["fix", "merge", "review"])
def test_disk_floor_blocks_before_budget_or_claim(monkeypatch, stage):
    import shutil
    from types import SimpleNamespace
    monkeypatch.setattr(pool_worker.Client, "local", lambda: SimpleNamespace(config={"repository": REPO}))
    monkeypatch.setattr(pi, "_matching_queue", lambda _: ("test", {"repository": REPO}, {"id": stage}))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=5*1024**3-1))
    attempt, reason = pool_worker.acquire(SimpleNamespace(working_dir=None))
    assert attempt is None and "disk space 5119 MiB" in reason
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=5*1024**3))
    assert pool_worker.disk_snapshot()["disk_mib"] == 5120


def test_merge_git_gate_uses_project_binary_before_claim(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from promptpilot import base_sync_carry as carry
    queue = {"id": "merge", "execution": {"merge_confirmation": "bounded-v1",
             "command": ["{python}", "-m", "promptpilot.project_pipeline",
                         "--config", "pipeline.json", "next", "merge"]}}
    task = SimpleNamespace(working_dir=str(tmp_path))
    monkeypatch.setattr(pool_worker.Client, "local", lambda: SimpleNamespace(config={"repository": REPO}))
    monkeypatch.setattr(pi, "_matching_queue", lambda _: ("test", {"repository": REPO}, queue))
    monkeypatch.setattr(pool_worker, "disk_snapshot", lambda _: dict(disk_mib=6000, disk_floor=5120))
    assert pool_worker.merge_git_status(queue, task) == "config"
    (tmp_path / "pipeline.json").write_text('{"repository":"a/b","trusted_account":"a",'
                                          '"health_command":["check"],"git_bin":"pinned"}')
    def probe(config, *args, **kwargs):
        assert carry.git_bin(config) == "pinned"
        return 0, "git version 2.37.1 (Apple Git)" if args[0] == "--version" else "usage: merge-tree"
    monkeypatch.setattr(carry, "_git", probe)
    attempt, reason = pool_worker.acquire(task)
    assert attempt is None and "--write-tree" in reason
    assert pool_worker.merge_git_status(dict(queue, id="fix"), task) is None
    assert pool_worker.merge_git_status({"id": "merge"}, task) is None
    monkeypatch.setattr(carry, "_git", lambda *a, **kw: (0, "git version 2.56.1 --write-tree"))
    assert pool_worker.merge_git_status(queue, task) == "ok"
    assert pool.fleet_info({"merge_git": "unsupported"}, 0)["merge_git"] == "unsupported"
    assert "merge_git" not in pool.fleet_info({"merge_git": "private path"}, 0)


def test_unreadable_disk_does_not_hide_heartbeat(monkeypatch):
    import shutil
    def failed(path):
        raise OSError()
    monkeypatch.setattr(shutil, "disk_usage", failed)
    assert pool.fleet_info(pool_worker.disk_snapshot(), 0)["disk_mib"] == -1


def test_pool_scratch_local_only(tmp_path, monkeypatch):
    import tempfile
    import os
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    for key in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(key, "old")
    with pytest.raises(ValueError):
        pool_worker.configure_scratch({"scratch_dir": "relative"})
    path = str(tmp_path.resolve())
    pool_worker.configure_scratch({"scratch_dir": path})
    assert tempfile.gettempdir() == path
    assert all(os.environ[key] == path for key in ("TEMP", "TMP", "TMPDIR"))


def test_coordinator_resources_separate_logs_and_available_memory(hub, monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setattr(pool.sys, "platform", "linux")
    dbdir = tmp_path / "server"
    logs = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=dbdir.stat().st_dev+1))
    memory = tmp_path/"meminfo"
    memory.write_text("MemTotal: 1000 kB\nMemFree: 10 kB\nMemAvailable: 550 kB\n")
    monkeypatch.setattr(pool.shutil, "disk_usage",
                        lambda p: SimpleNamespace(total=500, free=0 if p is logs else 250))
    sample = pool.coordinator_resources(dbdir, logs, memory)
    assert sample["disk"]["available"] == 250
    if pool.os.name == "posix":
        assert sample["logs"]["available"] == 0
    assert sample["ram"] == {"total": 1024000, "available": 563200}
    memory.write_text("MemAvailable: invalid")
    sample = pool.coordinator_resources(dbdir, dbdir, memory)
    assert "logs" not in sample and sample["ram"] is None
    assert "resources" in hub[2](None, "status")


def test_pause_one_node_preserves_running_task_and_assignments(hub):
    _, _, req = hub
    ticket = req(0, "claim", **offer())["ticket"]
    req(None, "node-pause", node="first", paused=True)
    req(0, "finish", ticket=ticket, status="completed")
    req(None, "enqueue", repo=REPO, stage="fix")
    assert not req(0, "hello", available=["fix"])["wake"]
    assert req(0, "observe") == {"wait": 60}
    first = next(n for n in req(None, "status")["nodes"] if n["name"] == "first")
    assert first["central_paused"] and not first["available"]
    for action in ("check", "claim"):
        assert req(0, action, **offer()) == {"wait": "node paused"}
    assert req(1, "hello", available=["fix"])["wake"] == ["fix"]
    req(None, "node-pause", node="first", paused=False)
    assert req(0, "check", **offer())["ok"]


def test_staged_budget_rechecks_other_workers_and_ownership(hub):
    _, _, req = hub
    first = req(0, "claim", **offer())["ticket"]
    req(0, "bind", ticket=first, number=17, revision="a"*40)
    second = req(1, "claim", **offer())["ticket"]
    resize = dict(ticket=second, cost=vector(17), reserve=vector(5), remaining=vector(30))
    with pytest.raises(PermissionError):
        req(2, "resize", **resize)
    assert "wait" in req(1, "resize", **resize)
    req(0, "finish", ticket=first, status="completed")
    assert req(1, "resize", **resize)["ok"]
    req(1, "finish", ticket=second, status="completed")
    with pytest.raises(PermissionError):
        req(1, "resize", **resize)


def test_empty_hint_never_overrides_new_event_ship_or_explicit_request(hub, monkeypatch):
    _, _, req = hub
    now = int(time.time())
    mirror = dict(mode="app", generation=1, scanned=1, captured=now, last_event=now-40, rows={})
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *a: mirror)
    ticket = req(0, "claim", **offer("merge", False))["ticket"]
    req(0, "finish", ticket=ticket, status="completed", result="ПУСТО")
    obs = req(0, "observe")
    req(0, "publish", ticket=obs["ticket"], queues={"merge": 0}, captured=now)
    assert req(1, "check", stage="merge")["wait"] == "recent empty queue"
    # The observer sleeps for twenty quiet minutes. Keep the negative hint
    # valid in its second ten minutes, but never past the refresh deadline.
    with monkeypatch.context() as clock:
        clock.setattr(pool.time, "time", lambda: now+750)
        assert req(1, "check", stage="merge")["wait"] == "recent empty queue"
        clock.setattr(pool.time, "time", lambda: now+1200)
        mirror["captured"] = now+1200
        assert req(1, "check", stage="merge")["ok"]
    mirror["captured"] = now
    mirror["generation"] += 1
    assert req(1, "check", stage="merge")["ok"]
    mirror["scanned"] += 1
    mirror["rows"]["1"] = {"pr": True, "labels": ["ship"]}
    assert req(1, "check", stage="merge")["ok"]
    mirror["rows"].clear()
    req(None, "enqueue", repo=REPO, stage="merge")
    assert req(1, "check", stage="merge")["ok"]


def test_background_scan_yields_to_scheduled_task(hub):
    _, _, req = hub
    req(0, "hello", fleet={"schedule": {"fix": int(time.time())+80}})
    assert req(1, "observe") == {"wait": 60}
    req(None, "node-pause", node="first", paused=True)
    assert "ticket" in req(1, "observe")


def test_cli_meter_never_stores_argv(tmp_path, monkeypatch):
    from promptpilot import gh_meter
    monkeypatch.setenv("PP_DATA_DIR", str(tmp_path))
    (tmp_path / "gh-meter.enabled").touch()
    gh_meter.observe("subprocess.Popen", ("gh.exe", ["gh", "api", "graphql", "secret-argv"]))
    gh_meter.observe("subprocess.Popen", (None, '"gh.exe" api user'))
    assert gh_meter.recent() == {"graphql": 1, "quota": 1}
    assert b"secret-argv" not in (tmp_path / "gh-meter.db").read_bytes()


def test_intake_report_is_advisory_per_node_and_expires(hub, monkeypatch):
    _, _, req = hub
    now = int(time.time())
    report = dict(captured=now, remaining=999, reset=now+300,
                  stages={"fix": dict(active=1, limit=10, flags=0, pool=850, local=2050,
                                      full=2650, items=[[-1900, 1, 1, 0], [2201, 1, 0, 6]])})
    req(0, "intake", report=report)
    req(0, "intake", report=dict(report, captured=now-10, remaining=0))
    nodes = {n["name"]: n for n in req(None, "status")["nodes"]}
    assert nodes["first"]["intake"] == report
    assert "intake" not in nodes["second"]
    assert req(0, "check", **offer())["ok"]
    for bad in (dict(report, title="private"), dict(report, captured=now+3600),
                dict(report, stages={"ship": {"items": [[1, 1, 1, "prompt"]]}})):
        with pytest.raises(ValueError):
            req(0, "intake", report=bad)
    monkeypatch.setattr(pool.time, "time", lambda: now+86401)
    assert "intake" not in req(None, "status")["nodes"][0]


@pytest.mark.parametrize("reset,limit", [(80, 80), (3100, 1200)])
def test_fix_resize_denial_skips_scans_only_until_reset_or_ttl(hub, monkeypatch, reset, limit):
    _, _, req = hub
    now = int(pool.time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    ticket = req(0, "claim", **offer(), core_reset=now + reset)["ticket"]
    assert req(0, "resize", ticket=ticket, cost=vector(27), reserve=vector(5),
               remaining=vector(30))["wait"] == "shared GitHub budget: core"
    req(0, "finish", ticket=ticket, status="pending")
    now += limit - 1
    assert "wait" in req(0, "check", **offer())
    assert req(1, "check", **offer())["ok"]
    assert req(0, "check", **offer("merge", False))["ok"]
    node = next(n for n in req(None, "status")["nodes"] if n["name"] == "first")
    assert node["budget_wait"]["skipped"] == 1
    assert node["budget_wait"]["retry"] == now + 1
    now += 1
    assert req(0, "check", **offer())["ok"]


def test_fix_resize_denial_releases_immediately_with_peer(hub):
    _, _, req = hub
    first = req(0, "claim", **offer())["ticket"]
    req(0, "bind", ticket=first, number=17, revision="a"*40)
    second = req(1, "claim", **offer(), core_reset=int(pool.time.time()) + 600)["ticket"]
    assert "wait" in req(1, "resize", ticket=second, cost=vector(17),
                         reserve=vector(5), remaining=vector(30))
    req(1, "finish", ticket=second, status="pending")
    assert "wait" in req(1, "check", **offer())
    req(0, "finish", ticket=first, status="completed")
    assert req(1, "check", **offer())["ok"]


def test_fix_resize_without_valid_reset_does_not_suppress_scan(hub):
    _, _, req = hub
    ticket = req(0, "claim", **offer())["ticket"]
    assert "wait" in req(0, "resize", ticket=ticket, cost=vector(27),
                         reserve=vector(5), remaining=vector(30))
    req(0, "finish", ticket=ticket, status="pending")
    assert req(0, "check", **offer())["ok"]


@pytest.mark.parametrize("case", [
    "ok", "expiry", "stale", "early", "disabled", "pr", "labelless", "manual", "hold",
    "needs-decision", "plan-needed", "bad_date", "newer", "changed", "failure", "unbound",
])
def test_opt_in_wait_on_confirmed_human_issue(hub, monkeypatch, case):
    from datetime import datetime, timezone
    server, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    stamp = lambda at: datetime.fromtimestamp(at, timezone.utc).isoformat()
    rule = dict(order={}, max_parallel=3, adaptive=True)
    if case != "disabled":
        rule["defer_human_issues"] = True
    server.routing[REPO] = rule
    row = dict(number=72, pr=case=="pr", labels=["approved"], comments=2, updated=stamp(now-90))
    if case in ("manual", "hold", "needs-decision", "plan-needed"):
        row["labels"].append(case)
    if case == "labelless":
        row["labels"] = []
    if case == "bad_date":
        row["updated"] = "2027-01-01"
    if case == "newer":
        row["updated"] = stamp(now)
    if case == "expiry":
        row["labels"] = ["ready-fix"]
    mirror = dict(repo=REPO, mode="app", scanned=1, generation=2 if case=="stale" else 1,
                  captured=now-int(case=="early"), rows={"72":row}, last_event=now,
                  changed=[72] if case=="changed" else [])
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    ticket = req(0, "claim", **offer())["ticket"]
    if case != "unbound":
        req(0, "bind", ticket=ticket, number=72, revision="a"*40)
    end = dict(ticket=ticket, status="completed", result="НЕ СМОГ" if case=="failure" else "НУЖЕН ЧЕЛОВЕК")
    receipt = req(0, "finish", **end)
    assert req(0, "finish", **end) == receipt
    if case not in ("ok", "expiry"):
        assert "fix_cooldown" not in receipt and not req(None, "status")["fix_cooldowns"]
        return
    wait = receipt["fix_cooldown"]
    assert wait["number"] == 72 and wait["until"] == now+14400
    mirror["generation"] = 2
    other = req(1, "claim", **offer())
    assert other["excluded"] == [72]
    req(1, "bind", ticket=other["ticket"], number=73, revision="b"*40)
    req(1, "finish", ticket=other["ticket"], status="completed", result="ГОТОВО")
    assert req(None, "status")["fix_cooldowns"] == [wait]
    if case == "expiry":
        now += 14400
    else:
        now += 25
        row["updated"] = stamp(now)
        mirror.update(scanned=2, captured=now)
    assert not req(None, "status")["fix_cooldowns"]
    mirror["generation"] = 3
    assert not req(None, "status")["fix_cooldowns"]


def test_defer_human_issues_policy_is_explicit_and_boolean(tmp_path):
    cfg = tmp_path/"dispatch-policy.json"
    rule = dict(order={}, max_parallel=2, adaptive=True, defer_human_issues=True)
    cfg.write_text(json.dumps({REPO:rule}))
    assert pool.pool_routing.load(cfg, pool.STAGES)[REPO] == rule
    for value in ("true", 1, None):
        rule["defer_human_issues"] = value
        cfg.write_text(json.dumps({REPO:rule}))
        with pytest.raises(ValueError):
            pool.pool_routing.load(cfg, pool.STAGES)


@pytest.mark.parametrize("next_revision", ["a", "b"])
def test_pool_fix_cooldown_follows_revision_across_nodes(hub, next_revision, monkeypatch):
    _, _, request = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    for who, revision in enumerate(("a", next_revision)):
        claim = request(who, "claim", **offer())
        assert not claim["excluded"]
        ticket = claim["ticket"]
        request(who, "bind", ticket=ticket, number=72, revision=revision*40)
        end = dict(ticket=ticket, status="completed", result="НУЖЕН ЧЕЛОВЕК")
        receipt = request(who, "finish", **end)
        assert receipt == request(who, "finish", **end)
    if next_revision == "b":
        assert receipt == {"ok": True}
        return
    assert receipt["fix_cooldown"]["number"] == 72
    assert request(None, "status")["fix_cooldowns"] == [receipt["fix_cooldown"]]
    assert "wait" in request(2, "claim", **offer(exact=False))
    other = request(2, "claim", **offer())
    assert other["excluded"] == [72]
    with pytest.raises(ValueError):
        request(2, "bind", ticket=other["ticket"], number=72, revision="a"*40)
    request(2, "bind", ticket=other["ticket"], number=73, revision="a"*40)
    request(2, "finish", ticket=other["ticket"], status="completed", result="ГОТОВО")
    now += 14400
    assert not request(0, "claim", **offer())["excluded"]


@pytest.mark.parametrize("fault", ["ok","late","stale","before","hold","pr","replay","wrong_node","disabled"])
def test_fix_repeat_across_decision_isolates_only_rechecked_issue(hub, monkeypatch, fault):
    from datetime import datetime, timezone
    server, _, req = hub
    server.routing[REPO] = dict(order={}, max_parallel=3, adaptive=True)
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    for i, rev in enumerate("ab"):
        ticket = req(0, "claim", **dict(offer(),attempt=f"{i}@time"))["ticket"]
        req(0, "bind", ticket=ticket, number=72, revision=rev*40)
        assert req(0, "finish", ticket=ticket, status="completed",result="НУЖЕН ЧЕЛОВЕК")=={"ok":True}
        now += 30
    changed = now - dict(late=5,before=90).get(fault,45)
    row = dict(number=72,pr=fault=="pr",labels=["approved"],comments=2,updated=datetime.fromtimestamp(
        changed, timezone.utc).isoformat())
    if fault=="hold":
        row["labels"].append("hold")
    if fault=="disabled":
        req(None,"schedule",repo=REPO,stage="fix",enabled=False,cooldown=0)
    mirror = dict(repo=REPO,mode="app",scanned=1,generation=2 if fault=="stale" else 1,
                  captured=now,rows={"72":row},last_event=now)
    monkeypatch.setattr(pool.pool_meter,"cache",lambda *args:mirror)
    attempts=["0@time","1@time" if fault!="replay" else "0@time"]
    who = 1 if fault=="wrong_node" else 0
    reply=req(who,"hello",available=[],paused_fix=attempts)
    if fault!="ok":
        assert "isolated_fix" not in reply and not req(None,"status")["fix_cooldowns"]
        return
    assert reply["isolated_fix"]["number"]==72 and reply["isolated_fix"]["attempts"]==attempts
    assert req(0,"hello",available=[],paused_fix=attempts)["isolated_fix"]==reply["isolated_fix"]
    mirror["generation"]=2
    assert req(1,"claim",**offer())["excluded"]==[72]
    row["updated"]=datetime.fromtimestamp(now,timezone.utc).isoformat()
    mirror["scanned"]=2
    assert not req(None,"status")["fix_cooldowns"]
    assert "isolated_fix" not in req(0,"hello",available=[],paused_fix=attempts)


def test_automatic_fix_resume_requires_current_matching_receipt(monkeypatch):
    from types import SimpleNamespace
    from promptpilot import db
    client=SimpleNamespace(config=dict(repository=REPO))
    seen=[]
    monkeypatch.setattr(db,"resume_resolved_pipeline_blocker",lambda s,t: seen.append((s,t)) or True)
    paused=(3,87,["85@1","87@2"])
    proof=dict(repo=REPO,attempts=paused[2],until=int(time.time())+1000,number=72)
    for bad in [dict(repo="another/repo"),dict(attempts=["85@1","87@3"]),dict(until=0)]:
        assert not pool_worker.resume_isolated_fix(client,paused,dict(isolated_fix=dict(proof,**bad)))
    assert not seen
    assert pool_worker.resume_isolated_fix(client,paused,dict(isolated_fix=proof))
    assert seen==[(3,87)]


@pytest.mark.parametrize("event", ["approved", "head", "ci"])
def test_fresh_change_withdraws_only_matching_fix_penalty(hub, monkeypatch, event):
    from datetime import datetime, timezone
    _, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    row = dict(number=72, pr=event!="approved", head="a"*40, ci="FAILURE", labels=[], comments=1)
    mirror = dict(mode="app", repo=REPO, generation=1, scanned=1, captured=now,
                  rows={"72": row}, last_event=now)
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    for who in (0, 1):
        ticket = req(who, "claim", **offer())["ticket"]
        req(who, "bind", ticket=ticket, number=72, revision="a"*40)
        req(who, "finish", ticket=ticket, status="completed", result="НЕ СМОГ")
    assert req(None, "status")["fix_cooldowns"]
    now += 2
    if event == "approved":
        row.update(updated=datetime.fromtimestamp(now, timezone.utc).isoformat(), labels=["approved"])
    elif event == "head":
        row["head"] = "b"*40
    else:
        row["ci"] = "SUCCESS"
    mirror.update(generation=2)
    assert req(None, "status")["fix_cooldowns"]
    mirror.update(scanned=2, captured=now)
    row["labels"].append("hold")
    assert req(None, "status")["fix_cooldowns"]
    row["labels"].remove("hold")
    assert not req(None, "status")["fix_cooldowns"]
    mirror["generation"] += 1
    assert not req(None, "status")["fix_cooldowns"]


def test_capacity_repeat_beside_review_expires_when_peer_leaves(hub,monkeypatch):
    server,_,req=hub
    now=int(time.time())
    monkeypatch.setattr(pool.time,"time",lambda:now)
    server.routing[REPO]=dict(order={},max_parallel=2,adaptive=True)
    req(None,"assign",node="second",stages=["review"])
    req(None,"schedule",repo=REPO,stage="review",cooldown=0,enabled=True)
    ticket=req(1,"claim",**dict(offer("review",False),signed_review=True))["ticket"]
    req(1,"bind",ticket=ticket,number=22,revision="a"*40)
    mirror=dict(mode="app",repo=REPO,generation=2,scanned=2,captured=now,last_event=now,rows={})
    monkeypatch.setattr(pool.pool_meter,"cache",lambda *a:mirror)
    report=dict(captured=now-2,remaining=999,reset=now+300,
                stages={"fix":dict(active=12,limit=10,flags=0,pool=850,local=2050,full=2650,
                                   items=[[-1900,1,0,0]])})
    req(0,"intake",report=report)
    first=req(0,"claim",**offer())["ticket"]
    req(0,"finish",ticket=first,status="pending",result="Ограничение приёма задач")
    now+=2
    mirror.update(last_event=now,captured=now,generation=3,scanned=3)
    assert req(0,"check",**offer())["wait"]=="intake at capacity"
    req(1,"finish",ticket=ticket,status="completed",result="ГОТОВО")
    assert req(0,"check",**offer())["ok"]


def test_intake_key_ignores_unrelated_ci_but_tracks_eligibility():
    row = dict(pr=True, draft=True, head="first", labels=[], ci="PENDING")
    mirror = dict(mode="app", repo=REPO, generation=2, scanned=2, captured=100,
                  rows={"7":row,"8":dict(pr=False,labels=["approved"],updated="before")})
    key = lambda: pool.pool_routing.intake_key(mirror, REPO, 101, [])
    original = key()
    row.update(ci="SUCCESS",head="second")
    assert original and key() == original
    row.update(draft=False)
    assert key() != original
    row.update(draft=True)
    mirror["rows"]["8"]["updated"]="new decision"
    assert key() != original
    mirror["generation"] += 1
    assert key() is None


def test_flow_uses_github_and_union_of_overlapping_intervals(hub, monkeypatch):
    coordinator, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    with sqlite3.connect(coordinator.db) as db:
        for i in range(2):
            db.execute("""INSERT INTO runs(token,repo,node,stage,started,finished,status,result,phase)
                VALUES(?,?,?,'fix',?,?,'completed','ГОТОВО','done')""",
                       (str(i), REPO, str(i), now-10800, now))
    report = req(None, "status")["throughput"][0]
    assert report["merged"] is None and report["idle"]["6"] == 50
    assert report["counts"]["done"] == 2


def test_flow_merge_hint_and_node_routing(hub, monkeypatch):
    coordinator, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    item = dict(number=27, pr=True, head="a"*40, labels=["reviewed","ship","hold"],
                draft=False, ci="SUCCESS", merge_state="CLEAN")
    cache = dict(repo=REPO, mode="app", captured=now, generation=3, scanned=3,
                 rows={"27": item}, merged_main={"events":[[now-10,12]], "cutoff":0})
    real = pool.pool_meter.cache
    monkeypatch.setattr(pool.pool_meter, "cache", lambda t, repo=None: cache if repo else real(t))
    req(None, "idle-dispatch", repo=REPO, enabled=True)
    assert req(0, "hello", available=["merge"])["wake"] == []
    item["labels"].remove("hold")
    assert req(0, "hello", available=["merge"])["wake"] == ["merge"]
    assert not req(1, "hello", available=["merge"])["wake"]
    ticket = req(0, "claim", **offer("merge", False))["ticket"]
    req(0, "finish", ticket=ticket, status="completed", result="ПУСТО")
    assert not req(1, "hello", available=["merge"])["wake"]
    coordinator.fix_routes = {REPO: {"7":["second"], "8":[]}}
    claim = req(0, "claim", **offer())
    assert claim["excluded"] == [7, 8]
    with pytest.raises(ValueError):
        req(0, "bind", ticket=claim["ticket"], number=7, revision="a"*40)


def test_flow_budget_retry_does_not_cross_nodes(hub):
    _, _, req = hub
    ticket = req(0, "claim", **offer(), core_reset=int(time.time())+1200)["ticket"]
    req(0, "finish", ticket=ticket, status="pending", result="Бюджет GitHub API · повтор позже")
    assert "budget" in req(0, "check", **offer())["wait"]
    assert req(1, "check", **offer())["ok"]


def app_mirror(now):
    return dict(repo=REPO, mode="app", generation=3, scanned=3, captured=now, last_event=now-60,
                rows={"9": dict(number=9, pr=True, draft=False, labels=["Ship"], comments=1, head="a"*40),
                      "2": dict(number=2, pr=False, labels=["ready-fix"], comments=0)})


def test_app_discovery_and_safe_fallback():
    now = int(time.time())
    mirror = app_mirror(now)
    preview = pool.pool_meter.preview
    filters = ["is:open is:pr -is:draft label:ship -label:hold"]
    assert list(preview(mirror, "merge", filters, now)) == [9]
    assert list(preview(mirror, "fix", ["is:issue is:open label:ready-fix"], now)) == [-2]
    assert preview(mirror, "fix", ["is:issue is:open author:me"], now) is None
    assert preview(mirror, "merge", filters, now+900) is None
    assert preview(dict(mirror, generation=4), "merge", filters, now) is None
    assert preview(dict(mirror, mode="public"), "merge", filters, now) is None
    mirror["merged_main"] = {"events": [[now, 42]]}
    assert list(preview(mirror, "tail", [], now)) == [42]


def adaptive(stage="fix"):
    return dict(offer(stage, stage == "fix"), filters=["is:open is:pr label:ship"], execution_core=12,
                ceiling=16, merge_core=10, core_reset=int(time.time())+900)


def test_early_budget_and_merge_floor(hub):
    _, _, req = hub
    assert "budget" in req(0, "claim", **dict(adaptive(), remaining=vector(26)))["wait"]
    assert req(None, "status")["economy"][0]["skips"][0]["reason"] == "merge"
    ticket = req(0, "claim", **dict(adaptive("merge"), remaining=vector(15)))["ticket"]
    req(0, "finish", ticket=ticket, status="completed", result="ГОТОВО")
    ticket = req(1, "claim", **adaptive())["ticket"]
    assert "wait" in req(1, "resize", ticket=ticket, cost=vector(12), reserve=vector(5), remaining=vector(26))
    assert req(1, "resize", ticket=ticket, cost=vector(12), reserve=vector(5), remaining=vector(27))["ok"]
    assert req(None, "status")["economy"][0]["stages"]["merge"]["done"] == 1


def test_unchanged_queue_expires_and_webhook_wakes(hub, monkeypatch):
    _, _, req = hub
    now = int(time.time())
    mirror = app_mirror(now)
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    ticket = req(0, "claim", **adaptive())["ticket"]
    req(0, "finish", ticket=ticket, status="completed", result="ПУСТО")
    assert req(0, "check", **adaptive())["wait"] == "recent empty queue"
    mirror["rows"]["9"]["head"] = "b"*40
    assert req(0, "check", **adaptive())["ok"]
    mirror["rows"]["9"]["head"] = "a"*40
    mirror["generation"] += 1
    assert req(0, "check", **adaptive())["ok"]
    mirror["scanned"] += 1
    mirror["last_event"] = now
    assert req(0, "check", **adaptive())["ok"]
    mirror["last_event"] = now-60
    monkeypatch.setattr(pool.time, "time", lambda: now+1300)
    mirror["captured"] = now+1300
    assert req(0, "check", **adaptive())["ok"]


def test_app_refresh_replaces_only_background_reads(hub, monkeypatch):
    _, _, req = hub
    now = int(time.time())
    mirror = app_mirror(now)
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    ticket = req(0, "observe")["ticket"]
    req(0, "publish", ticket=ticket, queues={"fix": 3}, captured=now-100)
    req(0, "hello", filters={"fix": ["is:issue is:open label:ready-fix"], "tail": []})
    status = req(None, "status")
    assert json.loads(status["app_observations"][0]["queues"]) == {"fix": 1}
    assert json.loads(status["observations"][0]["queues"]) == {"fix": 3}
    assert req(0, "observe") == {"wait": 60}
    mirror["generation"] += 1
    assert "ticket" in req(0, "observe")


def test_forecast_bounds_and_peer_exclusion(hub, monkeypatch):
    server, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    reset = adaptive()["core_reset"]
    for _ in range(5):
        now += 10
        ticket = req(0, "claim", **dict(adaptive(), core_reset=reset, remaining=vector(100)))["ticket"]
        req(0, "finish", ticket=ticket, status="completed", result="ГОТОВО",
            core_end=dict(remaining=50, reset=reset))
    with sqlite3.connect(server.db) as db:
        assert pool.pool_meter.scan_cost(db, REPO, "fix", int(time.time()), 12, 16) == 16
        db.execute("UPDATE rest_meter SET overlapping=1 WHERE run=1")
        assert pool.pool_meter.scan_cost(db, REPO, "fix", int(time.time()), 12, 16) == 12
    db.close()


def test_partial_nodes_share_only_same_app_scan(hub, monkeypatch):
    _, _, req = hub
    mirror = app_mirror(int(time.time()))
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    req(0, "hello", filters={"fix": ["is:issue is:open label:ready-fix"]})
    other = {"merge": ["is:open is:pr label:ship"]}
    req(1, "hello", filters=other)
    assert json.loads(req(None, "status")["app_observations"][0]["queues"]) == {"merge": 1, "fix": 1}
    mirror["captured"] -= 1
    req(1, "hello", filters=other)
    assert json.loads(req(None, "status")["app_observations"][0]["queues"]) == {"merge": 1}


def test_idle_samples_separate_window_and_count_replays_once(hub, monkeypatch):
    _, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    activity = [[now//60, {"graphql": 4, "rest": 5}]]
    for _ in range(2):
        req(0, "hello", activity=activity)
    reset = now+1800
    first = req(0, "claim", **offer(), core_start=dict(remaining=120, reset=reset))
    now += 15
    req(0, "finish", ticket=first["ticket"], status="completed", core_end=dict(remaining=90, reset=reset))
    now += 10
    second = req(1, "claim", **offer(), core_start=dict(remaining=70, reset=reset))
    req(1, "finish", ticket=second["ticket"], status="completed")
    now += 5
    req(0, "claim", **offer(), core_start=dict(remaining=60, reset=reset+60))
    h = req(None, "status")["economy"][0]["history"]
    assert h["calls"]["first"]["rest"] == 5
    assert sum(h["busy"]["first"]) == 15
    assert h["idle_delta"] == 20
    assert sum(v or 0 for v in h["spend"]) == 50


def test_app_ci_hint_is_short_lived_and_never_a_positive_gate(hub, monkeypatch):
    _, _, req = hub
    now = int(time.time())
    mirror = app_mirror(now)
    mirror["rows"]["9"]["ci"] = "PENDING"
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)

    def pending(sha="a"*40):
        return req(0, "cached-pr", number=9, pending_head=sha).get("wait")

    assert not pending("b"*40)
    assert pending()
    assert not pending()
    monkeypatch.setattr(pool.time, "time", lambda: now+601)
    assert not pending()
    mirror["captured"] += 601
    mirror["rows"]["9"]["ci"] = "SUCCESS"
    assert not pending()
    mirror["rows"]["9"]["ci"] = "PENDING"
    assert pending()


@pytest.mark.parametrize("integration,auto,status,result,expected", [
    (True, True, "completed", "ГОТОВО", ["merge"]),
    (False, True, "completed", "ГОТОВО", []),
    (True, False, "completed", "ГОТОВО", []),
    (True, True, "failed", "ГОТОВО", []),
    (True, True, "completed", "НУЖЕН ЧЕЛОВЕК", []),
])
def test_integration_handoff_waits_for_parallel_fix(hub, integration, auto, status, result, expected):
    _, _, req = hub
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    req(None, "idle-dispatch", repo=REPO, enabled=auto)
    review = req(1, "claim", **offer("review", False), signed_review=True)["ticket"]
    req(1, "bind", ticket=review, integration=integration, number=42, revision="a"*40)
    fix = req(0, "claim", **offer())["ticket"]
    req(0, "bind", ticket=fix, number=43, revision="b"*40)
    req(1, "finish", ticket=review, status=status, result=result)
    assert req(2, "hello", available=["merge"])["wake"] == []
    req(0, "finish", ticket=fix, status="completed", result="УЖЕ СДЕЛАНО")
    assert req(2, "hello", available=["merge"])["wake"] == expected
    assert req(0, "hello", available=["merge"])["wake"] == []


@pytest.mark.parametrize("target_stage", ["integration-review", "legacy-integration-review"])
def test_bound_integration_only_allows_another_fix(hub, tmp_path, monkeypatch, target_stage):
    from types import SimpleNamespace
    from promptpilot import fallback_handoff as fh
    _, clients, req = hub
    for name in ("second", "third"):
        req(None, "assign", node=name, stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE", str(tmp_path / "key"))
    client = SimpleNamespace(config=clients[1], call=lambda action, **kw: req(1, action, **kw))
    reply = req(1, "claim", **offer("review", False), signed_review=True)
    attempt = pool_worker.Attempt(client, reply, "review", None)
    try:
        target = dict(stage=target_stage, number=42, head="a"*40)
        issued = int(time.time())
        signed = dict(version=1, purpose=fh.PROTOCOL, stage="review", repository=REPO, target=target,
                      config_sha256="b"*64, issued_at=issued, expires_at=issued+3600)
        envelope = dict(protocol=fh.PROTOCOL, stage="review", repository=REPO,
                        target=target, lease=pp.encode_signed_lease(signed))
        preflight = dict(action="fallback", target=target, handoff=envelope)
        route = dict(queue_id="review", mode="skill", preflight=preflight, target=target,
                     next_already_run=True, integration_review_provider="local", gate_command=["gate"])
        assert not attempt.confirm(None, dict(route, target=dict(target, number=43)))
        assert not getattr(attempt, "review_expires", None)
        with monkeypatch.context() as m:
            m.setattr(client, "call", lambda *args, **kwargs: {"ok": False})
            assert not attempt.confirm(None, route)
            assert not getattr(attempt, "review_expires", None)
        assert attempt.confirm(None, route)
        assert attempt.review_expires == signed["expires_at"]
        client.config["review_scratch_dir"] = str(tmp_path.resolve())
        monkeypatch.setattr(pool_worker.shutil, "disk_usage", lambda _: SimpleNamespace(free=8*1024**3))
        env = {}
        pool_worker.review_scratch(attempt, env)
        assert env["GOTMPDIR"] == env["TEMP"] == str(attempt.scratch[1])
        pool_worker.cleanup_review_scratch(attempt)
        assert "wait" in req(2, "check", **offer("review", False), signed_review=True)
        assert "wait" in req(0, "check", **offer("merge", False))
        assert req(0, "claim", **offer())["excluded"] == [42]
    finally:
        attempt.stop.set()
        pool_worker.current.reset(attempt.context)


def test_idle_probe_once_per_repo_no_work_or_exhausted_window(hub, monkeypatch):
    _, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    options = dict(available=["fix"], idle_meter=True)
    assert req(0, "hello", **options)["sample_at"] == now
    assert "sample_at" not in req(1, "hello", **options)
    data = dict(requested=now, sample=dict(remaining=0, reset=now+600))
    with pytest.raises(ValueError):
        req(1, "sample-core", **data)
    assert req(0, "sample-core", **data)["ok"]
    now += 301
    assert "sample_at" not in req(1, "hello", **options)
    now += 301
    req(0, "claim", **offer())
    assert "sample_at" not in req(1, "hello", **options)


def test_lost_claim_expires_only_before_ack(hub):
    server, _, req = hub
    first = req(0, "claim", **offer(), confirm_start=True)
    ticket = first["ticket"]
    assert first["confirm_start"]
    assert not req(0, "beat", ticket=ticket, attempt="other", activate=True)["ok"]
    assert not req(0, "bind", ticket=ticket, number=7, revision="b"*40)["ok"]
    with sqlite3.connect(server.db) as db:
        db.execute("UPDATE pending_start SET deadline=0")
    second = req(1, "claim", **offer(), confirm_start=True)
    with pytest.raises(PermissionError):
        req(0, "beat", ticket=ticket, attempt="123@now", activate=True)
    assert req(1, "beat", ticket=second["ticket"], attempt="123@now", activate=True)["ok"]
    with sqlite3.connect(server.db) as db:
        assert not db.execute("SELECT 1 FROM pending_start").fetchone()
        db.execute("UPDATE runs SET seen=0")
    assert "wait" in req(0, "claim", **offer())


def test_receipt_after_restart_only_finishes_original(hub, monkeypatch, tmp_path):
    _, nodes, req = hub
    monkeypatch.setenv("PP_POOL_CONFIG", str(tmp_path / "node.json"))
    monkeypatch.setattr(pool_worker.time, "sleep", lambda _: None)
    first = req(0, "claim", **offer())["ticket"]
    client = pool_worker.Client(nodes[0])

    def offline(*args, **kw):
        raise TimeoutError

    client.call = offline
    with pytest.raises(TimeoutError):
        pool_worker.deliver_finish(client, first, "pending", "deferred")
    assert len(list(pool_worker.receipt_dir(client).glob("*.json"))) == 1
    req(0, "finish", ticket=first, status="pending", result="deferred")
    second = req(0, "claim", **offer())["ticket"]
    restarted = pool_worker.Client(nodes[0])
    restarted.call = lambda action, **kw: req(0, action, **kw)
    pool_worker.retry_receipts(restarted)
    assert not list(pool_worker.receipt_dir(client).glob("*.json"))
    assert req(0, "beat", ticket=second)["ok"]


def test_signed_recovery_beside_fix_requires_different_target(hub, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from promptpilot import fallback_handoff as fh
    _, clients, req = hub
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE", str(tmp_path / "key"))
    fix = req(0, "claim", **offer())
    req(0, "bind", ticket=fix["ticket"], number=41, revision="b"*40)
    client = SimpleNamespace(config=clients[1], call=lambda action, **kw: req(1, action, **kw))
    reply = req(1, "claim", **offer("review", False), signed_review=True)
    attempt = pool_worker.Attempt(client, reply, "review", None)
    try:
        for number, evidence, allowed in [(41, True, False), (42, False, False), (42, True, True)]:
            target = dict(stage="review", number=number, head="a"*40)
            issued = int(time.time())
            signed = dict(version=1, purpose=fh.PROTOCOL, stage="review", repository=REPO, target=target,
                          config_sha256="b"*64, issued_at=issued, expires_at=issued+3600)
            if evidence:
                signed["review_recovery"] = dict(review=123, claim=124)
            envelope = dict(protocol=fh.PROTOCOL, stage="review", repository=REPO,
                            target=target, lease=pp.encode_signed_lease(signed))
            preflight = dict(action="fallback", target=target, handoff=envelope)
            route = dict(queue_id="review", mode="skill", preflight=preflight, target=target,
                         next_already_run=True, review_recovery_provider="local", gate_command=["gate"])
            assert attempt.confirm(None, route) is allowed
    finally:
        attempt.stop.set()
        pool_worker.current.reset(attempt.context)


def test_waiting_merge_gets_first_idle_slot_before_review(hub, monkeypatch):
    _, _, req = hub
    monkeypatch.setattr(pool.time, "time", lambda: 100000)
    req(None, "assign", node="second", stages=["review"])
    req(None, "schedule", repo=REPO, stage="review", cooldown=0, enabled=True)
    req(None, "enqueue", repo=REPO, stage="merge")
    monkeypatch.setattr(pool.time, "time", lambda: 100000 + pool.STALE)
    req(0, "hello", available=["merge"])
    assert req(1, "check", **offer("review", False), signed_review=True)["wait"] == "queued MERGE has priority"
    req(0, "hello", available=[])
    assert req(1, "check", **offer("review", False), signed_review=True)["ok"]


@pytest.mark.parametrize("fault", [
    "quiet", "disabled", "manual", "expired", "stale", "earlier", "broken", "unscanned",
    "webhook", "missing", "missing-pr", "changed", "invalid-date", "new", "error", "empty",
])
def test_triage_only_defers_unchanged_empty_scan(hub, monkeypatch, fault):
    from datetime import datetime, timezone
    server, _, req = hub
    now = int(time.time())
    stamp = lambda n: datetime.fromtimestamp(n, timezone.utc).isoformat()
    monkeypatch.setattr(pool.time, "time", lambda: now)
    req(None, "assign", node="first", stages=["triage"])
    req(None, "schedule", repo=REPO, stage="triage", cooldown=0, enabled=True)
    rule = dict(order={}, max_parallel=2, adaptive=True)
    if fault != "disabled":
        rule["triage_quiet_seconds"] = 14400
    server.routing[REPO] = rule
    api = offer("triage", False)
    first = req(0, "claim", **api)["ticket"]
    now += 90
    req(0, "finish", ticket=first, status="completed", result="НЕ СМОГ" if fault=="error" else "ПУСТО")
    now += 14400 if fault=="expired" else 3600
    row = dict(number=11, pr=False, updated=stamp(now-3700), comments=4, labels=["approved"])
    mirror = dict(repo=REPO, mode="app", scanned=1, generation=1, changed=[],
                  captured=now-10, last_event=now-30, rows={"11":row, "12":dict(number=12,pr=True)})
    if fault=="manual":
        req(None, "enqueue", repo=REPO, stage="triage")
    if fault=="stale":
        mirror.update(captured=now-901, last_event=now-950)
    if fault=="earlier":
        now -= 3500
        mirror.update(captured=now-100,last_event=now-200)
    if fault=="broken":
        mirror["failure"] = "Timeout"
    if fault=="unscanned":
        mirror["generation"] = 2
    if fault=="webhook":
        mirror["changed"] = [11]
    if fault=="missing":
        del mirror["scanned"]
    if fault=="missing-pr":
        del row["pr"]
    if fault=="changed":
        row["updated"] = stamp(now-15)
    if fault=="invalid-date":
        row["updated"] = "bad"
    if fault=="new":
        row["labels"] = ["queue:p0"]
    if fault=="empty":
        mirror["rows"] = {}
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    api["attempt"] = "124@now"
    if fault=="quiet":
        for command in ("check", "claim"):
            assert req(0, command, **api) == {"wait":"unchanged issues after empty triage"}
        # A changed excluded issue can have an unfinished route. No timer is renewed.
        row["updated"] = stamp(now-15)
    assert req(0, "check", **api)["ok"]
    assert "ticket" in req(0, "claim", **api)


@pytest.mark.parametrize("fault", ["expiry", "update", "other", "pr", "error"])
def test_extended_wait_needs_unchanged_human_issue(hub, monkeypatch, fault):
    from datetime import datetime, timezone
    server, _, req = hub
    now = int(time.time())
    monkeypatch.setattr(pool.time, "time", lambda: now)
    stamp = lambda n: datetime.fromtimestamp(n, timezone.utc).isoformat()
    server.routing[REPO] = dict(order={}, max_parallel=2, adaptive=True, defer_human_issues=True,
                                human_issue_wait_seconds=86400)
    row = dict(number=11, pr=fault=="pr", head="a"*40, updated=stamp(now-30), labels=["approved"], comments=3)
    mirror = dict(repo=REPO, mode="app", scanned=2, generation=2, changed=[], captured=now,
                  last_event=now, rows={"11":row})
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    for attempt in range(2):
        ticket = req(0, "claim", **{**offer(), "attempt":str(attempt)})["ticket"]
        req(0, "bind", ticket=ticket, number=11, revision="a"*40)
        now += 10
        mirror["captured"] = now
        req(0, "finish", ticket=ticket, status="completed", result="НЕ СМОГ" if fault=="error" else "НУЖЕН ЧЕЛОВЕК")
        if fault not in ("pr", "error"):
            break
    wait, = req(None, "status")["fix_cooldowns"]
    if fault in ("pr", "error"):
        assert wait["until"] == now+14400
        return
    assert wait["until"] == now+86400
    now += 18000
    assert req(None, "status")["fix_cooldowns"] == [wait]
    if fault=="expiry":
        now += 68400
    if fault=="update":
        row["updated"] = stamp(now-60)
        mirror["captured"] = now
    if fault=="other":
        reply = req(1, "claim", **offer())
        assert reply["excluded"] == [11]
        req(1, "bind", ticket=reply["ticket"], number=12, revision="b"*40)
        req(1, "finish", ticket=reply["ticket"], status="completed", result="ГОТОВО")
        assert req(None, "status")["fix_cooldowns"] == [wait]
        return
    assert not req(None, "status")["fix_cooldowns"]


def test_quiet_intervals_require_explicit_valid_policy(tmp_path):
    cfg = tmp_path/"dispatch-policy.json"
    valid = dict(order={}, max_parallel=2, adaptive=True, defer_human_issues=True,
                 triage_quiet_seconds=14400, human_issue_wait_seconds=86400)
    cfg.write_text(json.dumps({REPO:valid}))
    assert pool.pool_routing.load(cfg, pool.STAGES)[REPO] == valid
    for bad in [dict(triage_quiet_seconds=True), dict(triage_quiet_seconds=21601),
                dict(human_issue_wait_seconds=86401), dict(human_issue_wait_seconds=120),
                dict(defer_human_issues=False)]:
        cfg.write_text(json.dumps({REPO:{**valid, **bad}}))
        with pytest.raises(ValueError):
            pool.pool_routing.load(cfg, pool.STAGES)
