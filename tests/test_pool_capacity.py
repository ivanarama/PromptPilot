from types import SimpleNamespace
import time
import sqlite3

import pytest

from promptpilot import pool, pool_capacity, pool_routing
from tests.test_pool import REPO, hub as hub, offer


def snapshot(now):
    return dict(repo=REPO, mode='app', generation=2, scanned=2, captured=now, last_event=now,
                rows={'22':dict(number=22, head='b'*40, draft=False, pr=True, ci='SUCCESS',
                                labels=['ship','reviewed'], merge_state='BEHIND')})


@pytest.mark.parametrize('fault', ['ok','stale','changed','edited','held','wrong_target','not_merge'])
def test_pinned_sync_holds_one_exact_pr(hub,monkeypatch,fault):
    server, _, req = hub
    server.routing[REPO] = dict(order={}, max_parallel=3, adaptive=True)
    now = int(time.time())
    mirror = snapshot(now)
    monkeypatch.setattr(pool.pool_meter,'cache',lambda *a:mirror)
    if fault=='stale':
        mirror['captured'] -= 1000
    if fault=='changed':
        mirror['changed']=[22]
    if fault=='edited':
        mirror['rows']['22']['head']='a'*40
    if fault=='held':
        mirror['rows']['22']['labels'].append('hold')
    stage = 'fix' if fault=='not_merge' else 'merge'
    t=req(0,'claim',**offer(stage,False))['ticket']
    assert req(1,'check',**offer())['wait']=='repository busy'
    params=dict(ticket=t,attempt='123@now',sync_target=[23 if fault=='wrong_target' else 22,'b'*40])
    response=req(0,'beat',**params)
    assert response['pinned']==(fault=='ok')
    if fault!='ok':
        assert req(1,'check',**offer())['wait']=='repository busy'
        return
    assert not req(0,'beat',**params)['pinned']
    assert req(1,'check',**offer('merge',False))['wait']=='repository busy'
    fix=req(1,'claim',**offer())
    assert 22 in fix['excluded']
    assert req(1,'bind',ticket=fix['ticket'],number=22,revision='b'*40)['ok'] is False
    assert req(1,'bind',ticket=fix['ticket'],number=18,revision='c'*40)['ok']
    assert req(2,'check',**offer())['wait']=='repository busy'


def test_dirty_allowance_matches_local_snapshot_and_is_bounded(monkeypatch):
    now=int(time.time())
    config=dict(repository=REPO,conflict_slots=2)
    attempt=SimpleNamespace(stage='fix',client=SimpleNamespace(config=config))
    policy=dict(active_fields=['review_backlog'],allow_below_limit=[dict(key='priority',values=[1])])
    mirror=snapshot(now)
    active=[dict(number=i,head='a'*40)for i in range(10)]
    for entry in active:
        mirror['rows'][str(entry['number'])]=dict(entry,pr=True,draft=False,labels=[],merge_state='DIRTY')
    report=dict(captured=now,stages=dict(fix=dict(active=10,limit=10,flags=0),
                                        review=dict(items=[[i,1,0,0]for i in range(10)])))
    monkeypatch.setattr(pool_routing,'snapshot',lambda *a:report)
    def hint():
        return pool_routing.capacity_hint(None,dict(name='a',repo=REPO),'fix',mirror,now,2,[])
    def room():
        return pool_capacity.allowance(attempt,'fix',policy,dict(review_backlog=active))
    mirror['rows']['0']['labels']=['hold']
    attempt.capacity_hint=hint()
    assert room()==2
    attempt.capacity_hint['dirty'][0][1]='f'*40
    assert room()==0
    attempt.capacity_hint=hint()
    attempt.capacity_hint['dirty']*=2
    assert room()==0
    attempt.capacity_hint=hint()
    attempt.capacity_hint['at']-=910
    assert room()==0
    attempt.capacity_hint=hint()
    config['conflict_slots']=0
    assert room()==0
    report['stages']['fix']['active']=12
    assert hint() is None
    report['stages']['fix']['active']=10
    mirror['changed']=[9]
    assert hint() is None


def test_merge_moves_to_available_peer_after_failure(hub):
    server,_,req=hub
    rule=server.routing[REPO]=dict(order={'merge':['first','second']},max_parallel=2,adaptive=True)
    ticket=req(0,'claim',**offer('merge',False))['ticket']
    req(0,'finish',ticket=ticket,status='completed',result='НЕ СМОГ')
    with sqlite3.connect(server.db) as db:
        order=rule['order']['merge']
        assert pool_routing.retry_worker(db,REPO,'merge',order,int(time.time()))==['second','first']
        assert pool_routing.retry_worker(db,REPO,'merge',order,int(time.time())+3601)==order


def test_timing_of_scan_lease_is_bounded_and_rechecks_owner(monkeypatch):
    from promptpilot import pipeline_insights as pi

    class Lock:
        def acquire(self, timeout):
            waits.append(timeout)
            return True

        def release(self):
            pass

    waits = []
    lease = pi._GitHubScanLease("github-default", "owner", 30)
    lease._renew_lock = Lock()
    monkeypatch.setattr(pi.time, "time", lambda: 100)
    renewals = iter([102., None])
    monkeypatch.setattr(pi.db, "renew_pipeline_scan_lease", lambda *args: next(renewals))
    lease.ensure_owned(renew=True)
    with pytest.raises(pi._GitHubScanLeaseLost):
        lease.ensure_owned(renew=True)
    assert waits == [10, 2]
    assert lease.lost


def test_old_intake_must_rebuild_from_current_unlabelled_conflicts(monkeypatch):
    now = int(time.time())
    report = dict(captured=now-1100, stages=dict(fix=dict(limit=10,flags=0,active=12),
                                                review=dict(items=[[88,1,0,0]])))
    monkeypatch.setattr(pool_routing, 'snapshot', lambda *args: report)
    mirror = snapshot(now)
    mirror['rows']['22'].update(merge_state='DIRTY')
    def hint():
        return pool_routing.capacity_hint(None,dict(name='a',repo=REPO),'fix',mirror,now,2,[])
    assert hint() is None
    mirror['rows']['22']['labels'] = []
    assert hint()['dirty'] == [[22,'b'*40]]
    mirror['captured'] -= 901
    assert hint() is None


def test_recheck_after_refresh_uses_only_active_ticket_and_verified_heads(hub, monkeypatch):
    from promptpilot import pool_worker, pipeline_insights as pi

    server, _, req = hub
    server.routing[REPO] = dict(order={}, max_parallel=2, adaptive=True)
    now = int(time.time())
    mirror = snapshot(now)
    mirror["rows"]["22"].update(labels=[], merge_state="DIRTY")
    mirror["rows"]["24"] = dict(mirror["rows"]["22"], number=24, head="a"*40)
    monkeypatch.setattr(pool.pool_meter, "cache", lambda *args: mirror)
    args = offer()
    ticket = req(0,"claim", **args)["ticket"]
    probes = []
    def call(action, **kw):
        probes.append(kw)
        return req(0, action, **kw)

    active = [dict(number=22,head="b"*40),dict(number=24,head="a"*40)]
    policy = dict(max_active=1,active_fields=["review_backlog"],candidate_field="fix_candidates",
                  allow_below_limit=[dict(key="priority",values=[1])],restrict_to_matches=True)
    client = SimpleNamespace(config=dict(repository=REPO,conflict_slots=2),call=call)
    attempt = SimpleNamespace(stage="fix",attempt_id=args["attempt"],ticket=ticket,client=client,
                              fix=True,excluded=[92],capacity_hint=None)
    monkeypatch.setenv("PP_POOL_CONFIG","unit")
    token = pool_worker.current.set(attempt)
    try:
        gate = pi._backpressure_gate(dict(backpressure=policy),dict(diagnostics=dict(
            review_backlog=active,fix_candidates=[dict(number=75,priority=1),dict(number=82,priority=2)])),
            queue_id="fix")
        assert gate["action"] == "restrict_prompt"
        assert attempt.allowed == {75} and set(attempt.excluded) == {82,92}
        assert pool_capacity.allowance(attempt,"fix",policy,dict(review_backlog=active)) == 2
    finally:
        pool_worker.current.reset(token)
    assert len(probes)==1
    kw = probes[0]
    assert not req(0,"beat",**dict(kw,attempt="another"))["capacity"]
    assert not req(0,"beat",**dict(kw,intake_check=dict(kw["intake_check"],active=[22,22])))["capacity"]
    mirror["changed"] = [22]
    assert not req(0,"beat",**kw)["capacity"]
    mirror.pop("changed")
    mirror["rows"]["22"]["labels"] = ["hold"]
    assert not req(0,"beat",**kw)["capacity"]
    mirror["rows"]["22"]["labels"] = []
    assert req(0,"bind",ticket=ticket,number=75,revision="f"*40)["ok"]
    assert not req(0,"beat",**kw)["capacity"]


@pytest.mark.parametrize("case",["timeout","old","different","stale"])
def test_late_check_fails_closed_without_repeating(case):
    now = int(time.time())
    calls = []
    def call(action, **kw):
        calls.append(action)
        if case=="timeout":
            raise TimeoutError
        if case=="old":
            return {"ok":True}
        return {"ok":True,"capacity":dict(at=now if case=="different" else now-930,repo=REPO,
                                           dirty=[[3,("a" if case=="different" else "b")*40]])}
    client = SimpleNamespace(config=dict(repository=REPO,conflict_slots=1),call=call)
    attempt = SimpleNamespace(stage="fix",attempt_id="5@now",ticket="test",client=client)
    policy = dict(active_fields=["review_backlog"],allow_below_limit=[1],max_active=1)
    for _ in range(2):
        assert pool_capacity.allowance(attempt,"fix",policy,
                    dict(review_backlog=[dict(number=3,head="b"*40)])) == 0
    assert calls == ["beat"]
