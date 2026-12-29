"""MERGE election uses the same authority as its signed fallback gate."""

from promptpilot import project_pipeline as pp


FIRST = "a" * 40
OTHER = "b" * 40


def health():
    return {
        "state": "green", "findings": [], "integration_owner": None,
        "review_candidates": [], "content_review_candidates": [],
        "merge_executable": [
            {"number": 42, "head": FIRST, "stage": "merge"},
            {"number": 99, "head": OTHER, "stage": "merge"},
        ],
    }


def rest_queue():
    return [
        {"number": 99, "head": {"sha": OTHER}},
        {"number": 42, "head": {"sha": FIRST}},
    ]


def snapshot(number):
    head = FIRST if number == 42 else OTHER
    return {
        "headRefOid": head, "baseRefOid": "c" * 40,
        "baseRefName": "main", "state": "OPEN", "isDraft": False,
        "labels": ["ship"], "labelsComplete": True, "updatedAt": "now",
        "edges": [{"cursor": "c1", "node": {"__typename": "PullRequestCommit",
                                          "id": "anchor", "commit": {"oid": head}}}],
    }


def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE", str(tmp_path / "lease.key"))
    monkeypatch.setattr(pp, "pending_merge_intents", lambda *_: [])
    monkeypatch.setattr(pp, "run_health", lambda *_args, **_kwargs: health())
    monkeypatch.setattr(pp, "list_ship", lambda *_: rest_queue())
    monkeypatch.setattr(pp, "stable_timeline", lambda _gh, _config, number: snapshot(number))
    return {"repository": "owner/repo", "trusted_account": "owner",
            "base_branch": "main", "fallback_handoff": "target-v1"}


def test_next_merge_uses_health_first_even_when_rest_sort_disagrees(monkeypatch, tmp_path):
    config = setup(monkeypatch, tmp_path)
    result = pp.next_merge(object(), config)
    assert result["action"] == "fallback"
    assert result["target"]["number"] == 42


def test_sync_only_deprioritizes_a_verified_conflict(monkeypatch,tmp_path):
    import time
    from promptpilot import pool_sync as sync, fallback_handoff as hand
    cfg=setup(monkeypatch,tmp_path)
    monkeypatch.setenv('PP_DATA_DIR',str(tmp_path))
    h=health()
    monkeypatch.setattr(pp,'run_health',lambda *a,**kw:h)
    rows={}
    for p in h['merge_executable']:
        n=p['number']
        p.update(updated_at='t',url=f'https://github.com/owner/repo/pull/{n}')
        rows[n]=dict(p,updated='t',pr=True,draft=False,labels=['ship','reviewed'],
                     merge_state='DIRTY' if n==42 else 'BEHIND')
    now=int(time.time())
    src=dict(repo='owner/repo',mode='app',scanned=2,generation=2,captured=now,rows=rows)
    hint=sync.plan(src,now)
    sync.save(tmp_path,hint)
    assert pp.next_merge(object(),cfg)['target']['number']==42
    (tmp_path/'pool-sync.enabled').touch()
    assert pp.next_merge(object(),cfg)['target']['number']==99
    hand.health_gate(h,'merge',h['merge_executable'][1],election=True)
    assert sync.eligible(dict(h,integration_owner={'number':42}))[0]['number']==42
    assert sync.eligible(dict(h,findings=[{'code':'single_flight_barrier'}]))[0]['number']==42
    for field,value in [('draft',True),('updated','new'),('head','a'*39+'b'),('labels',['ship','reviewed','hold'])]:
        sync.save(tmp_path,sync.plan(dict(src,rows={**rows,42:dict(rows[42],**{field:value})}),now))
        assert pp.next_merge(object(),cfg)['target']['number']==42
    sync.save(tmp_path,dict(hint,captured=now-901))
    assert pp.next_merge(object(),cfg)['target']['number']==42
    assert sync.plan(dict(src,scanned=1),now) is None
    assert [r[0] for r in sync.plan(dict(src,scanned=1,changed=[42]),now)['rows']]==[99]
    assert sync.plan(dict(src,failure='timeout'),now) is None


def test_next_merge_waits_when_health_target_disagrees_with_rest(monkeypatch, tmp_path):
    config = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(pp, "list_ship", lambda *_: rest_queue()[:1])
    result = pp.next_merge(object(), config)
    assert result["action"] == "wait"
    assert result["number"] == 42


def test_next_merge_ignores_rest_only_priority_without_fallback_contract(monkeypatch, tmp_path):
    config = setup(monkeypatch, tmp_path)
    config.pop("fallback_handoff")
    result = pp.next_merge(object(), config)
    assert result["action"] == "fallback"
    assert "proof" in result["reason"]
