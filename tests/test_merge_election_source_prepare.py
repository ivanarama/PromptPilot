"""A deferred MERGE may wait for one scan owner before its next ordinary election."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from promptpilot import merge_election_source as source, pipeline_insights as pi
from tests.test_merge_final_source import merge_dispatch as merge_dispatch
from tests.test_pipeline_source_refresh import continuation as continuation, targeted_merge as targeted_merge


SCOPE = "github-default"
OWNER = "competing-source-scan"


@pytest.fixture
def case(merge_dispatch, monkeypatch):
    f = merge_dispatch
    f.profile["github_budget"]["busy_retry_seconds"] = 300
    queue = f.profile["queues"][0]
    metadata = {"profile_hash": pi._profile_fingerprint(f.profile),
                "available": True, "complete": True, "stale": False}
    fresh = {"profile_id": "example", "repository": f.profile["repository"], "cache": metadata,
             "queues": [{"id": "merge", "membership_complete": True}], "diagnostics": {"state": "green"}}
    stale = deepcopy(fresh)
    stale["cache"].update(stale=True, refresh_blocked="scan_in_progress")
    target = {"number": 2786, "head": "a" * 40, "stage": "integration-merge-recovery"}
    state = SimpleNamespace(db=f.db, task=f.task, profile=f.profile, fresh=fresh, cached=stale,
                            elapsed=0, sleeps=[], refreshes=[], on_sleep=None, response=fresh)

    def sleep(seconds):
        assert 0 < seconds <= 120
        state.sleeps.append(seconds)
        state.elapsed += seconds
        assert state.elapsed <= 120, "wait exceeded the entire allowed scan window"
        if state.on_sleep:
            callback, state.on_sleep = state.on_sleep, None
            callback()

    def analyze(profile_id, series, **kwargs):
        assert profile_id == "example" and series == f.db.list_series()
        assert kwargs == {"use_cache": False, "refresh_diagnostics": True, "reuse_fresh": True,
                          "snapshot_queue_id": "merge", "dispatch_task": f.task}
        state.refreshes.append(profile_id)
        return state.response

    def run(snapshot=None):
        return source.prepare(f.task, "example", f.profile, queue, stale if snapshot is None else snapshot, target)

    def release():
        assert f.db.release_pipeline_scan_lease(SCOPE, OWNER)

    state.run, state.release = run, release
    monkeypatch.setattr(source, "time", SimpleNamespace(monotonic=lambda: state.elapsed, sleep=sleep))
    monkeypatch.setattr(pi, "read_cached", lambda *_: state.cached)
    monkeypatch.setattr(pi, "analyze", analyze)
    assert f.db.acquire_pipeline_scan_lease(SCOPE, OWNER, 600)["acquired"]
    return state


@pytest.mark.parametrize("published", [True, False])
def test_release_reuses_fresh_publication_or_performs_one_budgeted_refresh(case, published):
    def release():
        case.release()
        if published:
            case.cached = case.fresh

    case.on_sleep = release
    snapshot, gate = case.run()
    assert snapshot is case.fresh and gate is None
    assert case.sleeps and len(case.refreshes) == int(not published)


@pytest.mark.parametrize(("busy_retry", "upper_bound"), [(5, 5), (300, 120)])
def test_timeout_preserves_the_competing_owner_and_returns_a_source_deferral(case, busy_retry, upper_bound):
    case.profile["github_budget"]["busy_retry_seconds"] = busy_retry
    snapshot, gate = case.run()
    assert snapshot is case.cached and gate["action"] == "defer"
    assert gate["snapshot_admission"]["state"] == "refresh_blocked=scan_in_progress"
    assert case.elapsed == upper_bound and not case.refreshes
    case.release()


@pytest.mark.parametrize("change", ["pause", "profile"])
def test_change_while_waiting_returns_without_new_traffic(case, monkeypatch, change):
    def change_claim():
        if change == "pause":
            case.db.set_setting("worker_paused", "1")
        else:
            monkeypatch.setattr(pi, "_profiles", lambda: {"example": dict(case.profile, title="new profile")})

    case.on_sleep = change_claim
    _, gate = case.run()
    assert gate["action"] == "defer"
    assert len(case.sleeps) == 1 and not case.refreshes
    case.release()


def test_replacement_owner_does_not_start_another_wait_window(case):
    replacement = "next-source-scan"

    def replace_owner():
        case.release()
        assert case.db.acquire_pipeline_scan_lease(SCOPE, replacement, 600)["acquired"]

    budget = {"action": "defer", "reason": "another scan owns the lease", "budget_wait_scope": SCOPE}
    case.response = dict(case.cached, _dispatch_budget_gate=budget)
    case.on_sleep = replace_owner
    _, gate = case.run()
    assert gate["action"] == "defer"
    assert len(case.sleeps) == 1 and len(case.refreshes) <= 1
    assert case.db.release_pipeline_scan_lease(SCOPE, replacement)


def test_a_distinct_hard_budget_gate_is_returned_intact(case):
    budget = {"action": "defer", "reason": "core below floor", "defer_policy": "hard_not_before",
              "defer_until": "2030-01-01T11:00:00+00:00", "budget_wait_scope": SCOPE}
    case.response = dict(case.cached, cache=dict(case.cached["cache"], refresh_blocked="low"),
                         _dispatch_budget_gate=budget)
    case.on_sleep = case.release
    received, gate = case.run()
    assert received is case.response and gate == budget
    assert len(case.refreshes) == 1


@pytest.mark.parametrize("when", ["before-wait", "after-release"])
def test_cached_quota_floor_keeps_its_reset_time_and_spends_no_refresh(case, when):
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    low = dict(case.cached, cache=dict(case.cached["cache"], refresh_blocked="low", refresh_deferred_until=until))
    if when == "before-wait":
        snapshot, gate = case.run(low)
        case.release()
        assert not case.sleeps
    else:
        def release_with_quota_denial():
            case.release()
            case.cached = low

        case.on_sleep = release_with_quota_denial
        snapshot, gate = case.run()
        assert case.sleeps

    assert snapshot is low and gate["action"] == "defer"
    assert gate["defer_policy"] == "hard_not_before" and gate["defer_until"] == until
    assert gate["snapshot_admission"]["state"] == "refresh_blocked=low" and "source_wait" not in gate
    assert not case.refreshes
