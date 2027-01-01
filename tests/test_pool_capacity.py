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
