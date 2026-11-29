from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from promptpilot import fix_source_wait as wait, pipeline_insights as pi, worker
from promptpilot.models import TaskCreate
from tests.source_cost_fixtures import observed_rates
from tests.test_github_budget import _limits
from tests.test_required_snapshot_refresh import full_data, gate as gate


@pytest.fixture
def managed(gate, monkeypatch):
    _, profile, _, _, _ = gate
    profile["repository"] = "ivanarama/onebase"
    monkeypatch.setattr(pi, "_profiles", lambda: {"onebase": profile})
    return gate


@pytest.fixture
def source(managed):
    db, profile, task, _, _ = managed
    first = pi.analyze("onebase", db.list_series(), use_cache=False, refresh_diagnostics=True)
    hint = wait.wait_hint("onebase", profile, profile["queues"][0], first, "refresh_blocked=scan_in_progress")
    assert hint and hint["revision"] == first["cache"]["token"]["revision"]
    return db, profile, task, hint


def row(db, task):
    with db._connect() as conn:
        return conn.execute("SELECT * FROM pipeline_fix_source_waits WHERE task_id=?", (task.id,)).fetchone()


def defer(db, task, hint, seconds=90):
    deadline = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return db.defer_task(task.id, deadline, "snapshot contention", expected_started_at=task.started_at, source_wait=hint)


def publish(db):
    return pi.analyze("onebase", db.list_series(), use_cache=False, refresh_diagnostics=True)


def test_oldest_proven_waiter_gets_the_single_wake_even_with_lower_normal_priority(source):
    db, profile, first, hint = source
    assert defer(db, first, hint)
    second = db.create_task(TaskCreate(prompt="same queue", series_id=first.series_id, priority=1))
    running = db.get_next_runnable()
    assert running.id == second.id and defer(db, running, hint)
    assert row(db, first)["waiting_since"] <= row(db, second)["waiting_since"]
    data = publish(db)
    assert row(db, first)["ready_guard"] and row(db, second)["ready_guard"] is None
    assert wait.wake("onebase", profile, data, db.list_series()) is None
    assert db.get_next_runnable().id == first.id
    assert row(db, first)["ready_guard"] is None
    assert wait.wake_cached("onebase") is None
    assert db.get_next_runnable() is None


def test_age_survives_preflight_retries_but_never_applies_to_new_prerequisite(source):
    db, profile, task, hint = source
    assert defer(db, task, hint, seconds=-1)
    began = row(db, task)["waiting_since"]
    invalidated = {**hint, "create": False}
    running = db.get_next_runnable()
    assert not defer(db, task, invalidated)
    assert defer(db, running, invalidated, seconds=-1)
    running = db.get_next_runnable()
    assert defer(db, running, hint, seconds=-1)
    assert row(db, task)["waiting_since"] == began
    running = db.get_next_runnable()
    hard = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert db.defer_task(running.id, hard, "quota", hard_not_before=True, expected_started_at=running.started_at)
    assert row(db, task) is None
    publish(db)
    assert db.get_task(task.id).next_run_at == hard
    assert db.get_next_runnable() is None


def test_readiness_never_preempts_the_budget_fairness_winner(source):
    db, _, fix, hint = source
    assert defer(db, fix, hint)
    publish(db)
    expense = db.create_task(TaskCreate(prompt="budget waiter", priority=8))
    with db._connect() as conn:
        conn.execute("UPDATE tasks SET budget_wait_scope=?, budget_wait_started_at=? WHERE id=?",
                     ("github-default", "2025-01-01T00:00:00+00:00", expense.id))
    assert db.get_next_runnable(budget_wait_scope="github-default", budget_starvation_timeout_seconds=1).id == expense.id
    assert db.get_next_runnable().id == fix.id


@pytest.mark.parametrize("change", ["stale", "profile", "damaged", "priority", "reschedule", "cancel", "edited"])
def test_changed_or_ineligible_source_waiter_never_receives_claim_preference(source, change):
    db, _, fix, hint = source
    assert defer(db, fix, hint)
    publish(db)
    other = db.create_task(TaskCreate(prompt="normally first", priority=1))
    if change == "profile":
        db.set_setting(pi._published_profile_key("onebase"), "new profile")
    elif change == "stale":
        pi._discard_cache("onebase")
    elif change == "damaged":
        guard = json.loads(row(db, fix)["ready_guard"])
        guard["revision"] = float("inf")
        with db._connect() as conn:
            conn.execute("UPDATE pipeline_fix_source_waits SET ready_guard=? WHERE task_id=?",
                         (json.dumps(guard), fix.id))
    elif change == "priority":
        assert db.update_priority(fix.id, 9)
    elif change == "edited":
        assert db.update_task_fields(fix.id, {"model": "other"})
    elif change == "reschedule":
        deadline = datetime.now(timezone.utc) + timedelta(hours=2)
        assert db.update_task_fields(fix.id, {"scheduled_at": deadline})
        publish(db)
        assert db.get_task(fix.id).scheduled_at == deadline
    else:
        assert db.cancel_task(fix.id)
    assert db.get_next_runnable().id == other.id


def test_empty_wrong_and_malformed_snapshot_hints(source):
    _, profile, _, _ = source
    queue = profile["queues"][0]
    no_cache = {"cache": {"available": False}}
    busy = "refresh_blocked=scan_in_progress"
    assert wait.wait_hint("onebase", profile, queue, no_cache, busy)["revision"] == 0
    assert not wait.wait_hint("other", profile, queue, no_cache, busy)
    assert not wait.wait_hint("onebase", profile, {**queue, "execution": {"mode": "auto"}}, no_cache, busy)
    assert not wait.wait_hint("onebase", profile, queue, no_cache, "refresh_blocked=low")
    assert not wait.wait_hint("onebase", profile, queue, {"cache": {"token": []}}, busy)


@pytest.mark.parametrize("release_before_defer", [False, True])
def test_fix_source_reservation_release_retries_same_occurrence(managed, monkeypatch, release_before_defer):
    db, _, fix, _, calls = managed
    scope = "github-default"
    db.create_task(TaskCreate(prompt="other stage", priority=1))
    other = db.get_next_runnable()
    assert db.reserve_pipeline_github_budget(
        scope, token="other-stage", task_id=other.id, task_started_at=other.started_at,
        profile_id="onebase", queue_id="review", route="skill",
        cost={"core": 0, "search": 19, "graphql": 0}, limits=_limits(),
        minimum_remaining={"core": 250, "search": 2, "graphql": 100},
    )["allowed"]

    def release():
        assert db.release_pipeline_github_budget(
            scope, token="other-stage", task_id=other.id, task_started_at=other.started_at)

    if release_before_defer:
        defer_task = db.defer_task

        def race(*args, **kwargs):
            release()
            return defer_task(*args, **kwargs)

        monkeypatch.setattr(db, "defer_task", race)

    worker._execute_task_inner(fix)
    pending = db.get_task(fix.id)
    assert pending.status.value == "pending"
    assert pending.next_run_at is None
    assert pending.retry_count == 0 and pending.verdict is None
    assert "required_source" in pending.error and calls == []
    assert row(db, fix) is None

    if not release_before_defer:
        assert pending.scheduled_at > datetime.now(timezone.utc)
        assert db.get_next_runnable() is None
        release()
    resumed = db.get_next_runnable(budget_wait_scope=scope)
    assert resumed.id == fix.id and resumed.started_at != fix.started_at
    worker._execute_task_inner(resumed)
    assert calls == ["checker", "search", "execution-admission", "load-provider", "provider"]


def test_fix_source_low_quota_persists_its_reset_deadline(managed, monkeypatch):
    db, profile, fix, _, calls = managed
    reset = int(time.time()) + 900
    monkeypatch.setattr(pi, "_github_rate_limits", lambda: observed_rates(_limits(search=11, reset=reset)))
    worker._execute_task_inner(fix)
    pending = db.get_task(fix.id)
    grace = pi._github_budget_policy(profile)["reset_grace_seconds"]
    assert pending.status.value == "pending"
    assert pending.next_run_at == pending.scheduled_at == datetime.fromtimestamp(reset + grace, timezone.utc)
    assert pending.retry_count == 0 and pending.verdict is None and calls == []
    assert db.get_next_runnable() is None


def test_fix_source_yields_to_aged_waiter_then_resumes(managed):
    db, profile, fix, _, calls = managed
    profile["github_budget"]["starvation_timeout_seconds"] = 900
    scope = "github-default"
    older = db.create_task(TaskCreate(prompt="older budget waiter", priority=8))
    since = datetime.now(timezone.utc) - timedelta(minutes=20)
    with db._connect() as conn:
        conn.execute("UPDATE tasks SET budget_wait_scope=?, budget_wait_started_at=? WHERE id=?",
                     (scope, since.isoformat(), older.id))

    worker._execute_task_inner(fix)
    pending = db.get_task(fix.id)
    assert pending.status.value == "pending" and pending.next_run_at is None
    assert pending.retry_count == 0 and pending.verdict is None and calls == []
    assert str(older.id) in pending.error

    owner = db.get_next_runnable(budget_wait_scope=scope, budget_starvation_timeout_seconds=900)
    assert owner.id == older.id
    assert db.reserve_pipeline_github_budget(
        scope, token="older-stage", task_id=owner.id, task_started_at=owner.started_at,
        profile_id="onebase", queue_id="review", route="skill",
        cost={"core": 0, "search": 5, "graphql": 0}, limits=_limits(),
        minimum_remaining={"core": 250, "search": 2, "graphql": 100},
        starvation_timeout_seconds=900,
    )["allowed"]
    assert db.release_pipeline_github_budget(
        scope, token="older-stage", task_id=owner.id, task_started_at=owner.started_at)

    resumed = db.get_next_runnable(budget_wait_scope=scope)
    assert resumed.id == fix.id
    worker._execute_task_inner(resumed)
    assert calls == ["checker", "search", "execution-admission", "load-provider", "provider"]


@pytest.mark.parametrize("ttl, expected", [(90, ["checker", "search"]), (200, [])])
def test_fix_uses_existing_refresh_ahead_window_before_provider(managed, monkeypatch, ttl, expected):
    db, profile, fix, _, calls = managed
    profile["github_budget"]["refresh_ahead_seconds"] = 90
    real_read = pi.read_cached
    cache = full_data(profile)
    cache["cache"].update(ttl_seconds=300, age_seconds=300 - ttl)

    def first_read(*args):
        monkeypatch.setattr(pi, "read_cached", real_read)
        return cache

    monkeypatch.setattr(pi, "read_cached", first_read)
    worker._execute_task_inner(fix)
    assert calls == expected + ["execution-admission", "load-provider", "provider"]
