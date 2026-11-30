"""A fresh Source can wake one MERGE occurrence; only signed next selects its PR."""
from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from promptpilot import config, fallback_handoff, fix_source_wait, pipeline_insights as pi, worker
from promptpilot.models import TaskCreate
from tests.source_cost_fixtures import checker_receipt
from tests.test_fallback_handoff import health
from tests.test_merge_final_source import merge_dispatch as merge_dispatch
from tests.test_pipeline_source_refresh import continuation as continuation, targeted_merge as targeted_merge


@pytest.fixture
def election(merge_dispatch, monkeypatch):
    f = merge_dispatch
    f.profile["repository"] = "ivanarama/onebase"
    queue = f.profile["queues"][0]
    queue["execution"]["merge_confirmation"] = "bounded-v1"
    queue.update(item_blockers=True, dispatch_gate={"skip_when_empty": True})
    monkeypatch.setattr(pi, "_profiles", lambda: {"onebase": f.profile})
    monkeypatch.setattr(config, "PIPELINE_SNAPSHOT_INTERVAL", 120)
    f.db.mark_completed(f.task.id, "end of fixture's earlier session")
    f.db.create_task(TaskCreate(prompt=f.task.prompt, series_id=f.task.series_id, priority=1))
    f.task = f.db.get_next_runnable()
    assert f.task.session_id is None
    f.health = health("integration-merge-recovery")
    f.events = []

    def checker(_):
        f.events.append("source")
        return checker_receipt(f.health)

    def search(*_):
        pi._ensure_github_scan_lease()
        target = f.health["integration_owner"]
        return {"count": 1, "membership_complete": True, "items": [
            {"key": f"pr:{target['number']}", "kind": "pr",
             "number": target["number"], "head": target["head"]}]}

    def next_merge(*_):
        pi._ensure_github_scan_lease()
        f.events.append("next")
        return fallback_handoff.create({"repository": f.profile["repository"]}, f.health, "merge",
                                       f.health["integration_owner"], "integration owner")

    monkeypatch.setattr(pi, "_run_profile_health_check", checker)
    monkeypatch.setattr(pi, "_github_search", search)
    monkeypatch.setattr(pi, "_tool_preflight", next_merge)
    monkeypatch.setattr(worker, "load_providers", lambda: pytest.fail("deferred MERGE loaded a provider"))
    return f


def publish(f):
    return pi.analyze("onebase", f.db.list_series(), use_cache=False, refresh_diagnostics=True)


def first_wait(f, *, busy=False):
    publish(f)
    if busy:
        scope = pi._GITHUB_SCAN_LEASE_SCOPE
        assert f.db.acquire_pipeline_scan_lease(scope, "separate-sampler", 120)["acquired"]
        try:
            assert publish(f)["cache"]["refresh_blocked"] == "scan_in_progress"
        finally:
            assert f.db.release_pipeline_scan_lease(scope, "separate-sampler")
    else:
        pi._discard_cache("onebase")
    f.events.clear()
    worker._execute_task_inner(f.task)
    pending = f.db.get_task(f.task.id)
    assert pending.status.value == "pending" and pending.session_id is None
    assert pending.next_run_at is None and pending.retry_count == 0
    assert "Required pipeline snapshot unavailable" in pending.error
    assert f.events == ["next"]
    assert f.db.pipeline_github_budget_reservations("github-default")["count"] == 0


@pytest.mark.parametrize("invalidate_while_queued", [False, True])
def test_same_occurrence_reenters_signed_election_after_publication(election, monkeypatch, invalidate_while_queued):
    f = election
    first_wait(f)
    # Occupy the worker before publication. The publisher must leave that task running.
    ongoing = f.db.create_task(TaskCreate(prompt="independent reviewer", priority=1))
    assert f.db.get_next_runnable().id == ongoing.id
    published = publish(f)
    assert not published["cache"]["stale"] and f.db.get_task(ongoing.id).status.value == "running"
    assert f.db.get_task(f.task.id).scheduled_at <= datetime.now(timezone.utc)
    if invalidate_while_queued:
        pi._discard_cache("onebase")
    f.db.mark_completed(ongoing.id, "review complete")
    resumed = f.db.get_next_runnable()
    assert resumed.id == f.task.id and resumed.started_at != f.task.started_at
    analyze = pi.analyze

    def observe_preparation(*args, **kwargs):
        assert getattr(pi._scan_lease_context, "lease", None) is None
        assert kwargs["snapshot_queue_id"] == "merge" and kwargs["dispatch_task"].id == resumed.id
        return analyze(*args, **kwargs)

    monkeypatch.setattr(pi, "analyze", observe_preparation)
    f.events.clear()
    route = pi.execution_route(resumed, resumed.prompt, retain_budget=True)
    assert route["action"] == "prompt" and route["next_already_run"], route
    assert route["target"]["number"] == f.health["integration_owner"]["number"]
    assert route["target"]["head"] == f.health["integration_owner"]["head"]
    assert f.events == (["source", "next"] if invalidate_while_queued else ["next"])


@pytest.mark.parametrize("change", ["paused", "cancelled", "other-head", "other-pr", "hard-deadline"])
def test_publication_cannot_wake_changed_or_unavailable_owner(election, change):
    f = election
    first_wait(f)
    before = f.db.get_task(f.task.id).scheduled_at
    if change == "paused":
        assert f.db.series_action(f.task.series_id, "pause")
    elif change == "cancelled":
        assert f.db.cancel_task(f.task.id)
    elif change == "other-head":
        f.health["integration_owner"]["head"] = "e" * 40
    elif change == "other-pr":
        f.health["integration_owner"]["number"] += 1
    else:
        assert f.db.update_task_fields(f.task.id, {"scheduled_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
        running = f.db.get_next_runnable()
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        assert f.db.defer_task(running.id, deadline, "hard budget reset", hard_not_before=True,
                               expected_started_at=running.started_at)
        before = deadline
    publish(f)
    if change == "cancelled":
        assert f.db.get_task(f.task.id).status.value == "cancelled"
    else:
        assert f.db.get_task(f.task.id).scheduled_at == before
    assert f.db.get_next_runnable() is None


def test_scan_collision_waits_for_publication_and_yields_to_older_budget_waiter(election):
    f = election
    first_wait(f, busy=True)
    publish(f)
    assert f.db.get_task(f.task.id).scheduled_at <= datetime.now(timezone.utc)
    older = f.db.create_task(TaskCreate(prompt="oldest API waiter", priority=8))
    since = datetime.now(timezone.utc) - timedelta(minutes=20)
    with f.db._connect() as conn:
        conn.execute("UPDATE tasks SET budget_wait_scope=?,budget_wait_started_at=? WHERE id=?",
                     ("github-default", since.isoformat(), older.id))
    assert f.db.get_next_runnable(budget_wait_scope="github-default",
                                  budget_starvation_timeout_seconds=900).id == older.id
    assert f.db.get_next_runnable().id == f.task.id


def test_signed_next_cannot_reuse_epoch_invalidated_during_election(election, monkeypatch):
    f = election
    first_wait(f)
    publish(f)
    resumed = f.db.get_next_runnable()
    assert resumed.id == f.task.id
    signed_next = pi._tool_preflight

    def change_epoch(*args):
        result = signed_next(*args)
        pi._discard_cache("onebase")
        return result

    monkeypatch.setattr(pi, "_tool_preflight", change_epoch)
    f.events.clear()
    route = pi.execution_route(resumed, resumed.prompt, retain_budget=True)
    assert f.events == ["next"] and route["action"] == "defer"
    assert "invalidated" in route["reason"] and "gate_command" not in route
    assert f.db.pipeline_github_budget_reservations("github-default")["count"] == 0


def test_cancel_requested_before_sql_defer_cannot_create_a_waiter(election, monkeypatch):
    f = election
    publish(f)
    pi._discard_cache("onebase")
    defer = f.db.defer_task

    def cancel_first(task_id, *args, **kwargs):
        assert kwargs["source_wait"] and f.db.request_cancel(task_id)
        return defer(task_id, *args, **kwargs)

    monkeypatch.setattr(f.db, "defer_task", cancel_first)
    worker._execute_task_inner(f.task)
    assert f.db.get_task(f.task.id).status.value == "cancelled"
    publish(f)
    assert f.db.get_next_runnable() is None


def expire_preparation_window(monkeypatch):
    # Advance both the reader and publisher beyond the original preparation window.
    elapsed = 2 * pi._CACHE_TTL_SECONDS + 1
    real_time = time.time

    class LaterDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=elapsed)

    monkeypatch.setattr(time, "time", lambda: real_time() + elapsed)
    monkeypatch.setattr(pi, "datetime", LaterDateTime)


@pytest.mark.parametrize("same_head", [True, False], ids=["same-owner", "replaced-head"])
def test_only_new_matching_publication_renews_an_expired_merge_wait(election, monkeypatch, same_head):
    f = election
    first_wait(f)
    first = publish(f)
    token = first["cache"]["token"]
    expire_preparation_window(monkeypatch)
    assert pi.read_cached("onebase", f.db.list_series())["cache"]["stale"]
    assert fix_source_wait.wake_cached("onebase") is None

    def ordinary_work_first(task):
        return int(task.id == f.task.id)

    competitor = f.db.create_task(TaskCreate(prompt="ordinary reviewer"))
    assert f.db.get_next_runnable(order_key_fn=ordinary_work_first).id == competitor.id
    assert f.db.get_task(f.task.id).status.value == "pending"
    f.db.mark_completed(competitor.id, "review complete")
    if not same_head:
        f.health["integration_owner"]["head"] = "e" * 40
    competitor = f.db.create_task(TaskCreate(prompt="another ordinary reviewer"))
    f.events.clear()
    fresh = publish(f)
    assert fresh["cache"]["complete"] and not fresh["cache"]["stale"]
    assert fresh["cache"]["token"]["revision"] > token["revision"]
    assert f.events == ["source"]
    selected = f.db.get_next_runnable(order_key_fn=ordinary_work_first)
    if not same_head:
        assert selected.id == competitor.id
        assert f.db.get_task(f.task.id).status.value == "pending"
        return
    assert selected.id == f.task.id and selected.started_at != f.task.started_at
    route = pi.execution_route(selected, selected.prompt, retain_budget=True)
    assert route["action"] == "prompt" and route["next_already_run"], route
    assert route["target"]["head"] == f.health["integration_owner"]["head"]
    assert route["target"]["number"] == f.health["integration_owner"]["number"]
    assert f.events == ["source", "next"]


def test_ordinary_claim_after_window_prepares_source_before_signed_next(election, monkeypatch):
    f = election
    first_wait(f)
    publish(f)
    expire_preparation_window(monkeypatch)
    assert pi.read_cached("onebase", f.db.list_series())["cache"]["stale"]
    claimed = f.db.get_next_runnable()
    assert claimed.id == f.task.id
    f.events.clear()
    route = pi.execution_route(claimed, claimed.prompt, retain_budget=True)
    assert f.events == ["source", "next"], (f.events, route["action"], route.get("reason"))
    assert route["action"] == "prompt" and route["next_already_run"]
    assert route["target"]["head"] == f.health["integration_owner"]["head"]


def merge_wait_state(f):
    with f.db._connect() as conn:
        return conn.execute("""SELECT t.budget_wait_scope,m.target,m.ready_guard FROM tasks t
                            LEFT JOIN pipeline_merge_source_waits m ON m.task_id=t.id WHERE t.id=?""",
                            (f.task.id,)).fetchone()


def test_busy_scan_keeps_only_scheduling_target_until_budget_handoff(election):
    f = election
    first_wait(f)
    original = publish(f)
    claimed = f.db.get_next_runnable()
    assert claimed.id == f.task.id
    scope = pi._GITHUB_SCAN_LEASE_SCOPE
    assert f.db.acquire_pipeline_scan_lease(scope, "active-observer", 120)["acquired"]
    try:
        f.events.clear()
        worker._execute_task_inner(claimed)
        pending = f.db.get_task(f.task.id)
        assert pending.status.value == "pending"
        assert not f.events
        hint = merge_wait_state(f)
        assert hint["budget_wait_scope"] == scope and hint["ready_guard"] is None
        assert hint["target"] is not None
        assert json.loads(hint["target"]) == {k: f.health["integration_owner"][k] for k in ("number", "head", "stage")}
    finally:
        assert f.db.release_pipeline_scan_lease(scope, "active-observer")

    observer = f.db.create_task(TaskCreate(prompt="observer with normal scan admission", priority=1))
    running_observer = f.db.get_next_runnable()
    assert running_observer.id == observer.id
    fresh = pi.analyze("onebase", f.db.list_series(), use_cache=False, refresh_diagnostics=True,
                       snapshot_queue_id="merge", dispatch_task=running_observer)
    assert fresh["cache"]["token"]["revision"] > original["cache"]["token"]["revision"]
    f.db.mark_completed(observer.id, "observation complete")
    sleeping = merge_wait_state(f)
    assert sleeping["budget_wait_scope"] == scope and sleeping["ready_guard"] is None
    competitor = f.db.create_task(TaskCreate(prompt="ordinary work during budget wait"))
    assert f.db.get_next_runnable(order_key_fn=lambda task: int(task.id == f.task.id)).id == competitor.id
    f.db.mark_completed(competitor.id, "ordinary work complete")
    resumed = f.db.get_next_runnable(budget_wait_scope=scope, budget_starvation_timeout_seconds=1,
                                     budget_fairness_now=time.time() + 180)
    assert resumed.id == f.task.id and resumed.started_at != claimed.started_at
    pi._discard_cache("onebase")
    f.events.clear()
    route = pi.execution_route(resumed, resumed.prompt, retain_budget=True)
    assert f.events == ["source", "next"], (f.events, route["action"], route.get("reason"))
    assert route["action"] == "prompt" and route["target"]["head"] == f.health["integration_owner"]["head"]
    assert merge_wait_state(f)["budget_wait_scope"] is None


@pytest.mark.parametrize("hard", [False, True], ids=["feature-hold", "hard-not-before"])
def test_unrelated_dependency_and_hard_deadline_discard_the_scheduling_target(election, hard):
    f = election
    first_wait(f)
    publish(f)
    claimed = f.db.get_next_runnable()
    assert claimed.id == f.task.id and merge_wait_state(f)["target"] is not None
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    reason = "GitHub reset" if hard else "MERGE awaiting owner decision"
    assert f.db.defer_task(claimed.id, deadline, reason, hard_not_before=hard, expected_started_at=claimed.started_at)
    assert merge_wait_state(f)["target"] is None
    publish(f)
    assert f.db.get_task(claimed.id).scheduled_at == deadline
    assert f.db.get_next_runnable() is None

@pytest.mark.parametrize("owns_budget", [True, False], ids=["this-merge", "another-waiter"])
def test_cached_fairness_is_rechecked_against_current_claimant(election, owns_budget):
    f = election
    first_wait(f)
    publish(f)
    merge = f.db.get_next_runnable()
    assert merge.id == f.task.id
    if owns_budget:
        owner = merge
    else:
        competitor = f.db.create_task(TaskCreate(prompt="older budget waiter", priority=1))
        owner = f.db.get_next_runnable()
        assert owner.id == competitor.id
    scope = pi._GITHUB_SCAN_LEASE_SCOPE
    f.db.arm_pipeline_github_budget_waiter(scope, task_id=owner.id, task_started_at=owner.started_at)
    since = datetime.now(timezone.utc) - timedelta(minutes=5)
    with f.db._connect() as conn:
        conn.execute("UPDATE tasks SET budget_wait_started_at=? WHERE id=?", (since.isoformat(), owner.id))
    pi._discard_cache("onebase")
    cached = publish(f)["cache"]
    assert cached["refresh_blocked"] == "fairness_waiter" and f"#{owner.id}" in cached["refresh_blocked_reason"]
    f.events.clear()
    route = pi.execution_route(merge, merge.prompt, retain_budget=True)
    if owns_budget:
        assert f.events == ["source", "next"], route
        assert route["action"] == "prompt" and route["next_already_run"]
    else:
        assert route["action"] == "defer" and route["budget_wait_scope"] == scope
        assert f"#{owner.id}" in route["reason"]
        assert f.events == []
