import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from promptpilot import api, bot, db as database, pipeline_insights, worker
from promptpilot.models import TaskCreate


def _limits(*, core=5000, search=30, graphql=5000, reset=None):
    reset = int(reset if reset is not None else time.time() + 3600)
    return {
        "core": {"limit": 5000, "used": 5000 - core,
                 "remaining": core, "reset": reset,
                 "reset_at": datetime.fromtimestamp(reset, timezone.utc).isoformat()},
        "search": {"limit": 30, "used": 30 - search,
                   "remaining": search, "reset": reset,
                   "reset_at": datetime.fromtimestamp(reset, timezone.utc).isoformat()},
        "graphql": {"limit": 5000, "used": 5000 - graphql,
                    "remaining": graphql, "reset": reset,
                    "reset_at": datetime.fromtimestamp(reset, timezone.utc).isoformat()},
    }


@pytest.mark.parametrize("snapshot,live", [(4970, 1305), (800, 4300), (4700, 0)])
def test_pool_claim_checks_rest_outside_scan(monkeypatch, snapshot, live):
    from promptpilot import pool_worker
    pi = pipeline_insights
    limits = _limits(core=snapshot)
    profile = _profile()
    profile["github_budget"].update(
        verify_rest_core=True, costs={k: {"core": 1200, "graphql": 1000, "search": 12}
                                      for k in pi._GITHUB_BUDGET_ROUTES})
    monkeypatch.setattr(pi, "_profiles", lambda: {"project": profile})
    monkeypatch.setattr(pi, "_gh_api_json", lambda args, value=None: (
        {"resources": limits} if args == ["rate_limit"] else
        {"data": {"viewer": {"login": "owner"},
                  "rateLimit": {**limits["graphql"], "resetAt": limits["graphql"]["reset_at"]}}}))
    probes = []
    monkeypatch.setattr(pi, "_live_rest_core", lambda login: probes.append(login) or _limits(core=live)["core"])
    assert pool_worker.budget(profile)["remaining"]["core"] == min(snapshot, live)
    assert probes == ["owner"]
    monkeypatch.setattr(pi, "_live_rest_core", lambda _: pytest.fail("verification is off"))
    profile["github_budget"]["verify_rest_core"] = False
    assert pool_worker.budget(profile)["remaining"]["core"] == snapshot


def _profile(*, execution=None, minimum=None):
    queue = {
        "id": "review", "title": "Review", "capacity": 1,
        "query": "is:pr", "series_contains": "Example - REVIEW",
        "wake_when": {"field": "review_candidates"},
    }
    if execution is not None:
        queue["execution"] = execution
    return {
        "title": "Example", "repository": "owner/example",
        "github_budget": {
            "minimum_remaining": minimum or {
                "core": 500, "search": 5, "graphql": 500,
            },
            "reset_grace_seconds": 17,
            "busy_retry_seconds": 5,
            "unavailable_retry_seconds": 30,
            "lease_seconds": 30,
        },
        "queues": [queue],
    }


def _budget_costs(*, core=500, search=0, graphql=0):
    return {
        route: {"core": core, "search": search, "graphql": graphql}
        for route in pipeline_insights._GITHUB_BUDGET_ROUTES
    }


def _profile_with_costs(*, execution=None, core=500):
    profile = _profile(
        execution=execution,
        minimum={"core": 100, "search": 0, "graphql": 0},
    )
    profile["github_budget"]["costs"] = _budget_costs(core=core)
    return profile


def _running_task(database, prompt):
    database.create_task(TaskCreate(prompt=prompt, recurrence="4h"))
    task = database.get_next_runnable()
    assert task is not None
    assert task.started_at is not None
    return task


def test_public_wip_gate_explains_existing_scan_lease(isolated_db, monkeypatch):
    profile = _profile_with_costs(core=0)
    profile["queues"][0]["dispatch_gate"] = {"backpressure": {
        "max_active": 10, "active_fields": ["review_backlog"],
        "candidate_field": "fix_candidates"}}
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_cache", {})

    def forbidden(*_args, **_kwargs):
        pytest.fail("An existing scan lease must prevent another GitHub scan")

    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)
    lease = isolated_db.acquire_pipeline_scan_lease("github-default", "existing-scanner", 60)
    assert lease["acquired"]
    task = SimpleNamespace(series_id=1, series_title="Example - REVIEW", prompt="Example - REVIEW")
    result = pipeline_insights.dispatch_gate(task)
    assert result["action"] == "defer"
    assert result["wip_diagnostics"]["snapshot"]["refresh_state"] == "scan_in_progress"


@pytest.mark.parametrize("busy_retry_seconds", [5, 120])
def test_worker_retries_wip_at_scan_retry_without_loading_provider(
        isolated_db, monkeypatch, busy_retry_seconds):
    profile = _profile_with_costs(core=0)
    profile["github_budget"]["busy_retry_seconds"] = busy_retry_seconds
    profile["queues"][0]["dispatch_gate"] = {"backpressure": {
        "max_active": 10, "active_fields": ["review_backlog"],
        "candidate_field": "fix_candidates"}}
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_cache", {})

    def forbidden(*_args, **_kwargs):
        pytest.fail("A busy WIP scan must not start GitHub, preflight or a provider")

    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)
    monkeypatch.setattr(pipeline_insights, "execution_route", forbidden)
    monkeypatch.setattr(worker, "load_providers", forbidden)
    lease = isolated_db.acquire_pipeline_scan_lease("github-default", "existing-scanner", 600)
    assert lease["acquired"]
    task = _running_task(isolated_db, "Example - REVIEW")
    hold_key = f"pipeline_item_holds:v1:{task.series_id}"
    holds = '{"123":{"reason":"awaiting runtime","at":1}}'
    isolated_db.set_setting(hold_key, holds)
    before = datetime.now(timezone.utc)

    worker.execute_task(task)

    after = datetime.now(timezone.utc)
    deferred = isolated_db.get_task(task.id)
    assert deferred.status.value == "pending"
    assert before + timedelta(seconds=busy_retry_seconds) <= deferred.scheduled_at
    assert deferred.scheduled_at <= after + timedelta(seconds=busy_retry_seconds)
    assert "scan_in_progress" in deferred.error
    assert isolated_db.get_setting(hold_key) == holds
    assert isolated_db.acquire_pipeline_scan_lease(
        "github-default", "another-scanner", 600)["acquired"] is False


def test_public_wip_gate_retains_real_scan_denial_beside_allowed_zero_cost_view(isolated_db, monkeypatch):
    profile = _profile_with_costs(core=0)
    profile["github_budget"]["minimum_remaining"] = {"core": 100, "search": 2, "graphql": 100}
    profile["github_budget"]["costs"]["insights"]["search"] = 10
    profile["queues"][0]["dispatch_gate"] = {"backpressure": {
        "max_active": 10, "active_fields": ["review_backlog"], "candidate_field": "fix_candidates"}}
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_cache", {})
    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", lambda: _limits(search=28))
    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", lambda _: {
        "state": "green", "findings": [], "fix_candidates": [],
        "review_backlog": [{"number": n, "head": f"{n:040x}"} for n in range(1, 27)]})
    scans = []

    def search(*args, **kwargs):
        scans.append(args)
        return {"count": 0, "items": [], "membership_complete": True}

    monkeypatch.setattr(pipeline_insights, "_github_search", search)
    initial = pipeline_insights.analyze("example", [], use_cache=False, refresh_diagnostics=True)
    assert initial["cache"]["complete"] is True
    owner = _running_task(isolated_db, "WIP budget owner")
    reserved = isolated_db.reserve_pipeline_github_budget(
        "github-default", token="wip-owner", task_id=owner.id, task_started_at=owner.started_at,
        profile_id="example", queue_id="review", route="skill",
        cost={"core": 0, "search": 25, "graphql": 0}, limits=_limits(search=28),
        minimum_remaining={"core": 100, "search": 2, "graphql": 100})
    assert reserved["allowed"] is True
    assert isolated_db.record_pipeline_github_rate_snapshot("github-default", _limits(search=28))
    monkeypatch.setattr(pipeline_insights, "_CACHE_TTL_SECONDS", 0)
    current = pipeline_insights.read_cached("example", [])
    assert current["github_budget"]["allowed"] is True, current["github_budget"]
    assert current["github_budget"]["requested_cost"]["search"] == 0
    assert current["cache"]["stale"] is True
    scans.clear()
    result = pipeline_insights.dispatch_gate(SimpleNamespace(
        series_id=1, series_title="Example - REVIEW", prompt="Example - REVIEW"))
    assert result["action"] == "defer"
    diagnostic = result["wip_diagnostics"]
    blocked = diagnostic["refresh_budget"]["blocked_resources"][0]
    assert blocked == {"resource": "search", "remaining": 28, "reserved_other": 25,
                       "requested_cost": 10, "effective_after": -7, "minimum_remaining": 2}
    assert diagnostic["wip"]["observed_active"] == 26
    assert diagnostic["wip"]["max_active"] == 10
    assert diagnostic["authoritative"] is False
    assert "прогноз -7" in result["reason"]
    assert scans == []  # The denied attempt did not run a GitHub queue scan.
    assert isolated_db.pipeline_github_budget_reservations("github-default")["totals"]["search"] == 25
    # The public cached read still describes the zero-cost view, while retaining
    # the actual scan attempt separately for subsequent dispatch diagnostics.
    after = pipeline_insights.read_cached("example", [])
    assert after["github_budget"]["allowed"] is True
    assert after["cache"]["refresh_budget"]["allowed"] is False


def _reserve(database, task, token, *, core=500, remaining=1000,
             minimum=100, reset=None, starvation_timeout_seconds=0,
             now=None):
    return database.reserve_pipeline_github_budget(
        "github-default", token=token, task_id=task.id,
        task_started_at=task.started_at, profile_id="example",
        queue_id="review", route="skill",
        cost={"core": core, "search": 0, "graphql": 0},
        limits=_limits(core=remaining, reset=reset),
        minimum_remaining={"core": minimum, "search": 0, "graphql": 0},
        starvation_timeout_seconds=starvation_timeout_seconds,
        now=now,
    )


def _budget_wait_row(database, task_id):
    with database._connect() as conn:
        return dict(conn.execute(
            """SELECT budget_wait_scope, budget_wait_started_at
               FROM tasks WHERE id = ?""",
            (task_id,),
        ).fetchone())


def _arm_and_defer_budget_waiter(
        database, task, *, wait_started_at, scope="github-default",
        defer_until=None):
    revision = database.pipeline_github_budget_reservations(scope)["revision"]
    armed = database.arm_pipeline_github_budget_waiter(
        scope, task_id=task.id, task_started_at=task.started_at,
        expected_revision=revision, now=wait_started_at)
    assert armed == {
        "armed": True, "revision": revision, "revision_changed": False,
    }
    assert database.defer_task(
        task.id, defer_until or (
            datetime.now(timezone.utc) - timedelta(seconds=1)),
        "waiting for a GitHub reservation", budget_wait_scope=scope,
        budget_wait_revision=revision,
        expected_started_at=task.started_at)
    return database.get_task(task.id)


def test_budget_decision_defers_to_exact_latest_reset_plus_grace():
    profile = _profile()
    policy = pipeline_insights._github_budget_policy(profile)
    limits = _limits(core=10, search=1, graphql=5000, reset=1200)
    limits["search"]["reset"] = 1300

    decision = pipeline_insights._evaluate_github_budget(
        policy, limits, now=1000)

    assert decision["allowed"] is False
    assert decision["state"] == "low"
    assert decision["defer_until"] == \
        datetime.fromtimestamp(1317, timezone.utc).isoformat()
    assert {item["resource"] for item in decision["blocked_resources"]} == {
        "core", "search",
    }


def test_projected_budget_clamps_display_but_keeps_signed_admission_value():
    profile = _profile()
    policy = pipeline_insights._github_budget_policy(profile)

    decision = pipeline_insights._evaluate_github_budget(
        policy, _limits(core=10), now=1000,
        reserved_other={"core": 20, "search": 0, "graphql": 0})

    assert decision["allowed"] is False
    assert decision["state"] == "low"
    assert decision["effective_after"]["core"] == -10
    assert decision["projected_post_reservation"]["core"] == {
        "available": 0,
        "deficit": 10,
        "hard_reserve": 500,
        "headroom_above_hard_reserve": 0,
        "shortfall_to_hard_reserve": 510,
    }


def test_budget_denial_reason_explains_signed_projection_in_both_paths():
    profile = _profile_with_costs(core=600)
    profile["github_budget"]["minimum_remaining"] = {
        "core": 250, "search": 0, "graphql": 0,
    }
    policy = pipeline_insights._budget_policy_for_route(
        pipeline_insights._github_budget_policy(profile), "tool_preflight")
    limits = _limits(core=1437)
    reserved_other = {"core": 1400, "search": 0, "graphql": 0}
    expected = (
        "GitHub API-бюджет временно занят выполняемой задачей: "
        "core: прогноз после резервов и оценки запуска -563 < безопасный "
        "остаток 250 (фактический остаток GitHub 1437; активных резервов 1; "
        "другими задачами зарезервировано 1400; оценка этого запуска 600)"
    )

    evaluated = pipeline_insights._evaluate_github_budget(
        policy, limits, now=1000, reserved_other=reserved_other,
        active_reservations=1)
    reserved = pipeline_insights._reservation_denied(
        policy, limits, {
            "blocked_resources": [{
                "resource": "core", "reported_remaining": 1437,
                "reserved_other": 1400, "requested_cost": 600,
                "effective_after": -563, "minimum_remaining": 250,
                "reset": limits["core"]["reset"],
                "blocked_by": "reservation",
            }],
            "reserved_other": reserved_other,
            "effective_after": {
                "core": -563, "search": 30, "graphql": 5000,
            },
            "active_reservations": 1,
        }, status_revision=1)

    assert evaluated["reason"] == expected
    assert reserved["reason"] == expected


def test_cost_schema_requires_every_known_route_and_exact_integer_vectors():
    profile = _profile_with_costs()

    policy = pipeline_insights._github_budget_policy(profile)

    assert set(policy["costs"]) == set(pipeline_insights._GITHUB_BUDGET_ROUTES)
    assert policy["costs"]["skill"] == {
        "core": 500, "search": 0, "graphql": 0,
    }


def test_priority_one_headroom_defaults_to_zero_and_accepts_exact_vector():
    legacy_policy = pipeline_insights._github_budget_policy(
        _profile_with_costs())
    configured = _profile_with_costs()
    configured["github_budget"]["priority_one_headroom"] = {
        "core": 1200, "search": 12, "graphql": 1000,
    }

    policy = pipeline_insights._github_budget_policy(configured)

    assert legacy_policy["priority_one_headroom"] == {
        "core": 0, "search": 0, "graphql": 0,
    }
    assert policy["priority_one_headroom"] == {
        "core": 1200, "search": 12, "graphql": 1000,
    }


def test_starvation_timeout_is_opt_in_and_strictly_bounded():
    assert pipeline_insights._github_budget_policy(
        _profile())["starvation_timeout_seconds"] == 0
    configured = _profile()
    configured["github_budget"]["starvation_timeout_seconds"] = 900
    assert pipeline_insights._github_budget_policy(
        configured)["starvation_timeout_seconds"] == 900

    for invalid in (True, -1, 86401, 1.5):
        invalid_profile = _profile()
        invalid_profile["github_budget"][
            "starvation_timeout_seconds"] = invalid
        with pytest.raises(ValueError):
            pipeline_insights._github_budget_policy(invalid_profile)


def test_route_priority_promotion_is_attempt_fenced_internal_and_reversible(
        isolated_db):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="15m", priority=2))
    task = isolated_db.get_next_runnable()
    assert task.id == created.id
    wrong_attempt = task.started_at + timedelta(microseconds=1)

    assert isolated_db.promote_running_attempt_priority(
        task.id, wrong_attempt, 1) is None
    assert isolated_db.get_task(task.id).priority == 2
    assert isolated_db.promote_running_attempt_priority(
        task.id, task.started_at, 1) == 1
    assert isolated_db.promote_running_attempt_priority(
        task.id, task.started_at, 1) == 1
    promoted = isolated_db.get_task(task.id)
    assert promoted.priority == 1
    assert "pipeline_priority_restore" not in promoted.model_dump()
    with isolated_db._connect() as conn:
        row = conn.execute(
            "SELECT pipeline_priority_restore FROM tasks WHERE id = ?",
            (task.id,),
        ).fetchone()
        columns = {item["name"] for item in conn.execute(
            "PRAGMA table_info(tasks)").fetchall()}
    assert row["pipeline_priority_restore"] == 2
    assert "pipeline_priority_restore" in columns

    assert isolated_db.restore_running_attempt_priority(
        task.id, wrong_attempt) is None
    assert isolated_db.restore_running_attempt_priority(
        task.id, task.started_at) == 2
    restored = isolated_db.get_task(task.id)
    assert restored.priority == 2
    with isolated_db._connect() as conn:
        row = conn.execute(
            "SELECT pipeline_priority_restore FROM tasks WHERE id = ?",
            (task.id,),
        ).fetchone()
    assert row["pipeline_priority_restore"] is None


@pytest.mark.parametrize("edit_scope", ["task", "series"])
def test_explicit_priority_edit_supersedes_temporary_route_promotion(
        isolated_db, edit_scope):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="15m", priority=2))
    task = isolated_db.get_next_runnable()
    assert task.id == created.id
    assert isolated_db.promote_running_attempt_priority(
        task.id, task.started_at, 1) == 1
    assert isolated_db.defer_task(
        task.id, datetime.now(timezone.utc) + timedelta(minutes=5),
        "budget wait", expected_started_at=task.started_at)

    if edit_scope == "task":
        assert isolated_db.update_task_fields(task.id, {"priority": 3})
        expected_priority = 3
    else:
        assert isolated_db.update_series(task.series_id, {"priority": 4})
        expected_priority = 4

    assert isolated_db.get_task(task.id).priority == expected_priority
    with isolated_db._connect() as conn:
        row = conn.execute(
            "SELECT pipeline_priority_restore FROM tasks WHERE id = ?",
            (task.id,),
        ).fetchone()
    assert row["pipeline_priority_restore"] is None


@pytest.mark.parametrize("invalid", [
    [],
    {"core": 1200, "search": 12},
    {"core": 1200, "search": 12, "graphql": 1000, "other": 0},
    {"core": True, "search": 12, "graphql": 1000},
    {"core": "1200", "search": 12, "graphql": 1000},
    {"core": 1200.0, "search": 12, "graphql": 1000},
    {"core": -1, "search": 12, "graphql": 1000},
])
def test_priority_one_headroom_fails_closed_on_invalid_vector(invalid):
    profile = _profile_with_costs()
    profile["github_budget"]["priority_one_headroom"] = invalid

    with pytest.raises(ValueError):
        pipeline_insights._github_budget_policy(profile)


def test_nonzero_priority_one_headroom_requires_route_costs():
    profile = _profile()
    profile["github_budget"]["priority_one_headroom"] = {
        "core": 1, "search": 0, "graphql": 0,
    }

    with pytest.raises(ValueError, match="priority_one_headroom"):
        pipeline_insights._github_budget_policy(profile)


@pytest.mark.parametrize(
    "case",
    [
        "costs_not_object", "missing_route", "unknown_route",
        "route_not_object", "missing_resource", "unknown_resource",
        "bool", "string", "fraction", "negative",
    ],
)
def test_cost_schema_fails_closed_on_partial_or_non_integer_values(case):
    profile = _profile_with_costs()
    costs = profile["github_budget"]["costs"]
    if case == "costs_not_object":
        profile["github_budget"]["costs"] = []
    elif case == "missing_route":
        costs.pop("tool")
    elif case == "unknown_route":
        costs["other"] = {"core": 1, "search": 0, "graphql": 0}
    elif case == "route_not_object":
        costs["skill"] = []
    elif case == "missing_resource":
        costs["skill"].pop("search")
    elif case == "unknown_resource":
        costs["skill"]["other"] = 0
    elif case == "bool":
        costs["skill"]["core"] = True
    elif case == "string":
        costs["skill"]["core"] = "500"
    elif case == "fraction":
        costs["skill"]["core"] = 500.0
    elif case == "negative":
        costs["skill"]["core"] = -1

    with pytest.raises(ValueError):
        pipeline_insights._github_budget_policy(profile)


def test_shared_github_scope_uses_strongest_profile_hard_reserve(
        isolated_db, monkeypatch):
    low = _profile_with_costs()
    high = _profile_with_costs()
    low["github_budget"]["priority_one_headroom"] = {
        "core": 1200, "search": 3, "graphql": 400,
    }
    high["github_budget"]["minimum_remaining"] = {
        "core": 900, "search": 3, "graphql": 700,
    }
    high["github_budget"]["priority_one_headroom"] = {
        "core": 800, "search": 12, "graphql": 1000,
    }
    low["github_budget"]["starvation_timeout_seconds"] = 900
    high["github_budget"]["starvation_timeout_seconds"] = 600
    monkeypatch.setattr(
        pipeline_insights, "_profiles",
        lambda: {"low": low, "high": high})

    policy = pipeline_insights._with_shared_budget_floor(
        pipeline_insights._github_budget_policy(low))

    assert policy["minimum_remaining"] == {
        "core": 900, "search": 3, "graphql": 700,
    }
    assert policy["priority_one_headroom"] == {
        "core": 1200, "search": 12, "graphql": 1000,
    }
    assert policy["starvation_timeout_seconds"] == 600
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1000, search=30, graphql=5000))
    with pipeline_insights._github_scan_admission(
            low, "shared floor test", profile_id="low",
            budget_route="skill") as admission:
        assert admission["allowed"] is False
        assert admission["state"] == "low"
        assert admission["minimum_remaining"] == {
            "core": 900, "search": 3, "graphql": 700,
        }
    cached = pipeline_insights.read_cached("low", [])
    assert cached["github_budget"]["minimum_remaining"] == {
        "core": 900, "search": 3, "graphql": 700,
    }


def test_shared_headroom_fails_closed_for_profile_without_route_costs(
        monkeypatch):
    protected = _profile_with_costs()
    protected["github_budget"]["priority_one_headroom"] = {
        "core": 1200, "search": 12, "graphql": 1000,
    }
    legacy = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles",
        lambda: {"protected": protected, "legacy": legacy})

    with pytest.raises(ValueError, match="каждом профиле"):
        pipeline_insights._with_shared_budget_floor(
            pipeline_insights._github_budget_policy(legacy))


def test_priority_one_can_use_headroom_while_lower_priority_is_deferred():
    profile = _profile_with_costs(core=500)
    profile["github_budget"]["priority_one_headroom"] = {
        "core": 600, "search": 0, "graphql": 0,
    }
    base = pipeline_insights._budget_policy_for_route(
        pipeline_insights._github_budget_policy(profile), "skill")

    priority_one = pipeline_insights._budget_policy_for_admission_priority(
        base, 1)
    lower_priority = pipeline_insights._budget_policy_for_admission_priority(
        base, 2)
    p1_decision = pipeline_insights._evaluate_github_budget(
        priority_one, _limits(core=1100), now=1000)
    lower_decision = pipeline_insights._evaluate_github_budget(
        lower_priority, _limits(core=1100), now=1000)

    assert p1_decision["allowed"] is True
    assert p1_decision["minimum_remaining"]["core"] == 100
    assert p1_decision["base_minimum_remaining"]["core"] == 100
    assert p1_decision["priority_one_headroom"]["core"] == 600
    assert p1_decision["priority_headroom_applied"] is False
    assert p1_decision["admission_priority"] == 1

    assert lower_decision["allowed"] is False
    assert lower_decision["state"] == "low"
    assert lower_decision["minimum_remaining"]["core"] == 700
    assert lower_decision["base_minimum_remaining"]["core"] == 100
    assert lower_decision["priority_one_headroom"]["core"] == 600
    assert lower_decision["priority_headroom_applied"] is True
    assert lower_decision["admission_priority"] == 2


def test_execution_route_applies_priority_one_headroom_before_dispatch(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=500)
    profile["github_budget"]["priority_one_headroom"] = {
        "core": 600, "search": 0, "graphql": 0,
    }
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1100))

    def task(priority):
        return SimpleNamespace(
            series_id=1, series_title="Example - REVIEW",
            prompt="Example - REVIEW", priority=priority)

    priority_one = pipeline_insights.execution_route(
        task(1), "Example - REVIEW")
    lower_priority = pipeline_insights.execution_route(
        task(2), "Example - REVIEW")

    assert priority_one["action"] == "prompt"
    assert lower_priority["action"] == "defer"
    assert lower_priority["github_budget"]["minimum_remaining"]["core"] == 700
    assert lower_priority["github_budget"]["base_minimum_remaining"]["core"] == 100
    assert lower_priority["github_budget"]["priority_one_headroom"]["core"] == 600
    assert lower_priority["github_budget"]["priority_headroom_applied"] is True
    assert lower_priority["github_budget"]["admission_priority"] == 2
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0


def test_legacy_zero_headroom_keeps_admission_unchanged_without_priority():
    profile = _profile_with_costs(core=500)
    base = pipeline_insights._budget_policy_for_route(
        pipeline_insights._github_budget_policy(profile), "skill")

    selected = pipeline_insights._budget_policy_for_admission_priority(
        base, None)
    decision = pipeline_insights._evaluate_github_budget(
        selected, _limits(core=600), now=1000)

    assert selected["minimum_remaining"] == base["minimum_remaining"]
    assert decision["allowed"] is True
    assert decision["priority_one_headroom"] == {
        "core": 0, "search": 0, "graphql": 0,
    }
    assert decision["priority_headroom_applied"] is False
    assert decision["admission_priority"] is None


def test_opt_in_default_core_floor_covers_onebase_full_workflow():
    profile = _profile()
    profile["github_budget"]["minimum_remaining"] = {}

    policy = pipeline_insights._github_budget_policy(profile)

    assert policy["minimum_remaining"]["core"] == 4000


def test_low_budget_blocks_live_analysis_before_health_or_search(
        isolated_db, monkeypatch):
    profile = _profile()
    assert isolated_db.record_pipeline_github_rate_snapshot(
        "github-default", _limits(core=1))
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("low budget started an expensive GitHub scan")

    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)
    pipeline_insights._cache.clear()

    result = pipeline_insights.analyze("example", [], use_cache=False)

    assert result["cache"]["refresh_blocked"] == "low"
    assert result["cache"]["refresh_deferred_until"]
    assert result["github_rate_limit"]["core"]["remaining"] == 1
    assert result["generated_at"] is None
    assert isolated_db.list_pipeline_snapshots("example") == []
    cached = pipeline_insights.read_cached("example", [])
    assert cached["cache"]["refresh_blocked"] == "low"
    assert cached["cache"]["refresh_blocked_reason"] == \
        result["cache"]["refresh_blocked_reason"]
    assert cached["cache"]["refresh_deferred_until"] == \
        result["cache"]["refresh_deferred_until"]
    assert cached["github_rate_limit"]["core"]["remaining"] == 1


def test_insights_refresh_preserves_priority_one_headroom(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=500)
    profile["github_budget"]["priority_one_headroom"] = {
        "core": 600, "search": 0, "graphql": 0,
    }
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1100))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("headroom-protected insights scan started")

    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)
    pipeline_insights._cache.clear()

    result = pipeline_insights.analyze("example", [], use_cache=False)

    assert result["cache"]["refresh_blocked"] == "low"
    assert result["github_budget"]["minimum_remaining"]["core"] == 700
    assert result["github_budget"]["base_minimum_remaining"]["core"] == 100
    assert result["github_budget"]["priority_headroom_applied"] is True
    assert result["github_budget"]["admission_priority"] == 10
    assert isolated_db.list_pipeline_snapshots("example") == []


@pytest.mark.parametrize("cache_state, expected_priority", [
    ("missing", 1), ("expired", 1), ("invalidated", 1), ("fresh", 10),
])
def test_essential_snapshot_borrows_only_soft_headroom(
        isolated_db, monkeypatch, cache_state, expected_priority):
    profile = _profile(minimum={"core": 250, "search": 2, "graphql": 100})
    profile["github_budget"].update({
        "costs": _budget_costs(core=50, search=10),
        "priority_one_headroom": {"core": 1200, "search": 12, "graphql": 1000},
        "essential_snapshot_headroom": True,
    })
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", lambda: _limits(core=2042))
    task = _running_task(isolated_db, "MERGE reservation")
    reserved = isolated_db.reserve_pipeline_github_budget(
        "github-default", token="merge", task_id=task.id,
        task_started_at=task.started_at, profile_id="example", queue_id="merge",
        route="fallback_targeted", cost={"core": 1000, "search": 8, "graphql": 1000},
        limits=_limits(core=2042),
        minimum_remaining={"core": 250, "search": 2, "graphql": 100})
    assert reserved["allowed"] is True
    cached = None if cache_state == "missing" else (
        time.time() - (600 if cache_state == "expired" else 0), {},
        0 if cache_state == "invalidated" else 1, "hash", 1)
    monkeypatch.setattr(pipeline_insights, "_cached_entry", lambda *_: (cached, "memory", 1))
    with pipeline_insights._github_scan_admission(
            profile, "queues", profile_id="example", budget_route="insights") as decision:
        assert decision["admission_priority"] == expected_priority
        assert decision["allowed"] is (expected_priority == 1)
        assert decision["reserved_other"] == {"core": 1000, "search": 8, "graphql": 1000}
        if expected_priority == 1:
            assert decision["minimum_remaining"] == {"core": 250, "search": 2, "graphql": 100}
            assert decision["effective_after"]["search"] == 12
    assert isolated_db.pipeline_github_budget_reservations("github-default")["count"] == 1


def test_public_essential_snapshot_refresh_then_optional_refresh(isolated_db, monkeypatch):
    profile = _profile_with_costs(core=500)
    profile["github_budget"].update({
        "essential_snapshot_headroom": True,
        "priority_one_headroom": {"core": 600, "search": 0, "graphql": 0},
    })
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", lambda: _limits(core=1100))
    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", lambda *_: {"state": "green", "review_candidates": []})
    monkeypatch.setattr(pipeline_insights, "_github_search", lambda *_: {
        "count": 0, "items": [], "membership_complete": True})
    pipeline_insights._cache.clear()
    result = pipeline_insights.analyze("example", [], use_cache=False)
    assert result["cache"]["complete"] is True
    assert len(isolated_db.list_pipeline_snapshots("example")) == 1
    result = pipeline_insights.analyze("example", [], use_cache=False)
    assert result["github_budget"]["admission_priority"] == 10
    assert result["cache"]["refresh_blocked"] == "low"
    # An explicit delivery-report scan never becomes operational recovery.
    with pipeline_insights._github_scan_admission(
            profile, "report delivery", budget_route="insights") as decision:
        assert decision["allowed"] is False
        assert decision["admission_priority"] == 10


@pytest.mark.parametrize("core, search", [(299, 30), (5000, 11)])
def test_essential_snapshot_still_respects_hard_floor(isolated_db, monkeypatch, core, search):
    profile = _profile(minimum={"core": 250, "search": 2, "graphql": 100})
    profile["github_budget"].update({
        "costs": _budget_costs(core=50, search=10), "essential_snapshot_headroom": True})
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", lambda: _limits(core=core, search=search))
    monkeypatch.setattr(pipeline_insights, "_cached_entry", lambda *_: (None, None, 0))
    with pipeline_insights._github_scan_admission(
            profile, "queues", profile_id="example", budget_route="insights") as decision:
        assert decision["allowed"] is False
        assert decision["state"] == "low"


@pytest.mark.parametrize("invalid", ["true", 1, None])
def test_essential_snapshot_opt_in_requires_boolean(invalid):
    profile = _profile_with_costs()
    profile["github_budget"]["essential_snapshot_headroom"] = invalid
    with pytest.raises(ValueError, match="must be a boolean"):
        pipeline_insights._github_budget_policy(profile)


def test_essential_snapshot_yields_to_aged_waiter(isolated_db, monkeypatch):
    profile = _profile_with_costs(core=50)
    profile["github_budget"]["essential_snapshot_headroom"] = True
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", _limits)
    monkeypatch.setattr(pipeline_insights, "_cached_entry", lambda *_: (None, None, 0))
    monkeypatch.setattr(pipeline_insights, "_budget_reservation_ledger", lambda *_: {
        "totals": {"core": 0, "search": 0, "graphql": 0}, "count": 0, "revision": 0,
        "fairness_waiter": {"task_id": 123, "wait_seconds": 900}})
    with pipeline_insights._github_scan_admission(
            profile, "queues", profile_id="example", budget_route="insights") as decision:
        assert decision["allowed"] is False
        assert decision["state"] == "fairness_waiter"


def test_essential_snapshot_cache_check_is_inside_shared_lease(isolated_db, monkeypatch):
    profile = _profile_with_costs(core=500)
    profile["github_budget"].update({
        "essential_snapshot_headroom": True,
        "priority_one_headroom": {"core": 600, "search": 0, "graphql": 0}})
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", lambda: _limits(core=1100))
    acquired = []
    original = isolated_db.acquire_pipeline_scan_lease
    def acquire(*args, **kwargs):
        result = original(*args, **kwargs)
        acquired.append(result["acquired"])
        return result
    def cached(*args):
        assert acquired == [True]
        return (time.time(), {}, 0, "hash", 1), "durable", 0
    monkeypatch.setattr(isolated_db, "acquire_pipeline_scan_lease", acquire)
    monkeypatch.setattr(pipeline_insights, "_cached_entry", cached)
    with pipeline_insights._github_scan_admission(
            profile, "queues", profile_id="example", budget_route="insights") as decision:
        assert decision["admission_priority"] == 10
        assert decision["allowed"] is False


@pytest.mark.parametrize("code,remaining,login", [(200, 357, "Owner"), (403, 0, None)])
def test_verified_core_denies_optimistic_rate_limit(isolated_db, monkeypatch, code, remaining, login):
    pi = pipeline_insights
    profile = _profile()
    profile["github_budget"]["verify_rest_core"] = True
    monkeypatch.setattr(pi, "_profiles", lambda: {"example": profile})
    limits = _limits()
    reset = limits["core"]["reset"] - 100
    calls = []

    def fake_api(args, value=None):
        if args == ["rate_limit"]:
            return {"resources": limits}
        return {"data": {"viewer": {"login": "owner"},
                "rateLimit": {**limits["graphql"], "resetAt": limits["graphql"]["reset_at"], "cost": 1}}}

    def probe(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=int(code != 200), stdout=(
            f"HTTP/2.0 {code}\r\nX-RateLimit-Resource: core\r\nX-RateLimit-Limit: 5000\r\n"
            f"x-ratelimit-used: {5000-remaining}\r\nX-Ratelimit-Remaining: {remaining}\r\n"
            f"X-RateLimit-Reset: {reset}\r\n\r\n" + json.dumps({"login": login})))

    monkeypatch.setattr(pi, "_gh_api_json", fake_api)
    monkeypatch.setattr(pi, "_gh_executable", lambda: "gh")
    monkeypatch.setattr(pi.subprocess, "run", probe)
    with pi._github_scan_admission(profile, "test") as decision:
        assert not decision["allowed"]
        core = pi._github_rate_limits()["core"]
        assert core["remaining"] == remaining and core["reset"] == reset
        assert calls == [["gh", "api", "--include", "user"]]
        with pytest.raises(pi._GitHubRateLimitUnavailable):
            if code == 200:
                pi._live_rest_core("someone-else")
            else:
                monkeypatch.setattr(pi.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="private"))
                pi._live_rest_core("owner")


def test_meter_keeps_live_reset_separate_from_conservative_admission(monkeypatch):
    pi = pipeline_insights
    limits = _limits()
    limits["core"]["remaining"] = 200
    live = dict(limits["core"], remaining=300, reset=limits["core"]["reset"]-50)

    def fake_api(args, value=None):
        if args == ["rate_limit"]:
            return {"resources": limits}
        return {"data": {"viewer": {"login": "owner"},
                         "rateLimit": {**limits["graphql"], "resetAt": limits["graphql"]["reset_at"]}}}

    monkeypatch.setattr(pi, "_gh_api_json", fake_api)
    monkeypatch.setattr(pi, "_live_rest_core", lambda login: live)
    measured = {}
    limits_read = pi._github_rate_limits(verify_rest_core=True, measured_core=measured)
    assert limits_read["core"]["remaining"] == 200
    assert measured == live


def test_unavailable_rate_limit_fails_closed_without_scan(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: None)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("missing rate_limit response started a scan")

    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)

    result = pipeline_insights.analyze("example", [], use_cache=False)

    assert result["cache"]["refresh_blocked"] == "rate_limit_unavailable"
    assert result["generated_at"] is None


@pytest.mark.parametrize("invalid", ["not-an-object", float("inf"), 1.5])
def test_invalid_budget_config_fails_closed_before_github_or_lease(
        isolated_db, monkeypatch, invalid):
    profile = _profile()
    if invalid == "not-an-object":
        profile["github_budget"]["minimum_remaining"] = invalid
    else:
        profile["github_budget"]["lease_seconds"] = invalid
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: (_ for _ in ()).throw(
            AssertionError("invalid policy queried GitHub")))
    monkeypatch.setattr(
        isolated_db, "acquire_pipeline_scan_lease",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("invalid policy acquired a lease")))

    result = pipeline_insights.analyze("example", [], use_cache=False)

    assert result["cache"]["refresh_blocked"] == "invalid_config"


@pytest.mark.parametrize("budget", [None, False, {"enabled": False}])
def test_legacy_or_disabled_budget_does_not_add_worker_admission_calls(
        isolated_db, monkeypatch, budget):
    profile = _profile()
    if budget is None:
        profile.pop("github_budget")
    else:
        profile["github_budget"] = budget
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: (_ for _ in ()).throw(
            AssertionError("legacy worker route queried rate limits")))
    monkeypatch.setattr(
        isolated_db, "acquire_pipeline_scan_lease",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("legacy worker route acquired a lease")))
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    route = pipeline_insights.execution_route(task, task.prompt)

    assert route == {
        "action": "prompt", "mode": "skill", "prompt": task.prompt,
        "profile_id": "example", "queue_id": "review",
    }


def test_legacy_budget_without_costs_keeps_floor_check_but_never_reserves(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=500))
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    route = pipeline_insights.execution_route(
        task, task.prompt, retain_budget=True)

    assert route == {
        "action": "prompt", "mode": "skill", "prompt": task.prompt,
        "profile_id": "example", "queue_id": "review",
    }
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default") == {
            "count": 0,
            "totals": {"core": 0, "search": 0, "graphql": 0},
            "items": [],
            "revision": 0,
            "woken_waiters": {"count": 0, "min_priority": None},
            "waiting_waiters": {"count": 0, "min_priority": None},
        }


def test_two_running_tasks_atomically_compete_for_one_budget_reservation(
        isolated_db):
    first = _running_task(isolated_db, "Atomic first")
    second = _running_task(isolated_db, "Atomic second")
    barrier = threading.Barrier(2)

    def reserve(task, token):
        barrier.wait()
        return token, _reserve(
            isolated_db, task, token, core=600, remaining=1000)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda pair: reserve(*pair),
            [(first, "first-owner"), (second, "second-owner")],
        ))

    winners = [(token, result) for token, result in results
               if result["allowed"]]
    denied = [result for _token, result in results if not result["allowed"]]
    assert len(winners) == 1
    assert len(denied) == 1
    assert winners[0][1]["state"] == "reserved"
    assert winners[0][1]["active_reservations"] == 1
    assert denied[0]["state"] == "budget_in_flight"
    assert denied[0]["active_reservations"] == 1
    assert denied[0]["blocked_resources"][0]["blocked_by"] == "reservation"

    ledger = isolated_db.pipeline_github_budget_reservations("github-default")
    assert ledger["count"] == 1
    assert ledger["totals"] == {"core": 600, "search": 0, "graphql": 0}
    winner_token = winners[0][0]
    winner_task = first if winner_token == "first-owner" else second
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token=winner_token, task_id=winner_task.id,
        task_started_at=winner_task.started_at) is True


def test_reservation_is_fenced_to_exact_running_attempt_and_prunes_stale_rows(
        isolated_db):
    first_attempt = _running_task(isolated_db, "Attempt fencing")
    wrong_started_at = first_attempt.started_at + timedelta(microseconds=1)

    denied = isolated_db.reserve_pipeline_github_budget(
        "github-default", token="wrong-attempt", task_id=first_attempt.id,
        task_started_at=wrong_started_at, profile_id="example",
        queue_id="review", route="skill",
        cost={"core": 500, "search": 0, "graphql": 0},
        limits=_limits(core=1000),
        minimum_remaining={"core": 100, "search": 0, "graphql": 0},
    )
    assert denied["allowed"] is False
    assert denied["state"] == "task_fence_lost"

    reserved = _reserve(
        isolated_db, first_attempt, "first-attempt", remaining=1000)
    assert reserved["allowed"] is True
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="first-attempt", task_id=first_attempt.id,
        task_started_at=wrong_started_at) is False
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 1

    assert isolated_db.reset_task(first_attempt.id) is True
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0
    second_attempt = isolated_db.get_next_runnable()
    assert second_attempt is not None
    assert second_attempt.id == first_attempt.id
    assert second_attempt.started_at != first_attempt.started_at
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="first-attempt", task_id=first_attempt.id,
        task_started_at=first_attempt.started_at) is False

    assert _reserve(
        isolated_db, second_attempt, "second-attempt",
        remaining=1000)["allowed"] is True
    isolated_db.mark_completed(second_attempt.id, "done")
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="second-attempt", task_id=second_attempt.id,
        task_started_at=second_attempt.started_at) is True
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0


def test_execution_route_retains_and_explicitly_releases_provider_budget(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    task = _running_task(isolated_db, "Example - REVIEW")
    pipeline_insights.release_execution_admission()

    try:
        route = pipeline_insights.execution_route(
            task, task.prompt, retain_budget=True)

        assert route["action"] == "prompt"
        assert route["mode"] == "skill"
        ledger = isolated_db.pipeline_github_budget_reservations(
            "github-default")
        assert ledger["count"] == 1
        assert ledger["totals"] == {
            "core": 200, "search": 0, "graphql": 0,
        }
        assert ledger["items"][0]["task_id"] == task.id
        assert ledger["items"][0]["route"] == "skill"
        assert ledger["items"][0]["queue_id"] == "review"
    finally:
        pipeline_insights.release_execution_admission()

    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0
    pipeline_insights.release_execution_admission()


def test_reservation_contention_retries_quickly_but_live_low_waits_for_reset(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=500)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    owner = _running_task(isolated_db, "Budget owner")
    contender = _running_task(isolated_db, "Example - REVIEW")
    reset = int(time.time()) + 120
    current_core = {"value": 1000}
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=current_core["value"], reset=reset))
    assert _reserve(
        isolated_db, owner, "budget-owner", core=500,
        remaining=1000, reset=reset)["allowed"] is True

    before = datetime.now(timezone.utc)
    contention = pipeline_insights.execution_route(
        contender, contender.prompt, retain_budget=True)
    contention_until = datetime.fromisoformat(contention["defer_until"])

    assert contention["action"] == "defer"
    assert contention["github_budget"]["state"] == "budget_in_flight"
    assert contention["github_budget"]["active_reservations"] == 1
    assert contention["defer_policy"] == "reservation_release"
    assert contention["budget_wait_scope"] == "github-default"
    assert type(contention["budget_wait_revision"]) is int
    assert timedelta(0) < contention_until - before <= timedelta(seconds=10)

    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="budget-owner", task_id=owner.id,
        task_started_at=owner.started_at) is True
    current_core["value"] = 500
    genuinely_low = pipeline_insights.execution_route(
        contender, contender.prompt, retain_budget=True)

    assert genuinely_low["action"] == "defer"
    assert genuinely_low["github_budget"]["state"] == "low"
    assert genuinely_low["defer_policy"] == "hard_not_before"
    assert "budget_wait_scope" not in genuinely_low
    assert genuinely_low["defer_until"] == datetime.fromtimestamp(
        reset + 17, timezone.utc).isoformat()
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0


def test_cached_dashboard_overlays_latest_rate_snapshot_and_live_reservations(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    observed_at = time.time() - 3
    assert isolated_db.record_pipeline_github_rate_snapshot(
        "github-default", _limits(core=1000), observed_at=observed_at)
    owner = _running_task(isolated_db, "Budget owner for dashboard")
    assert _reserve(
        isolated_db, owner, "dashboard-owner", core=200,
        remaining=1000)["allowed"] is True

    result = pipeline_insights.read_cached("example", [])

    assert result["github_rate_limit"]["core"]["remaining"] == 1000
    assert datetime.fromisoformat(
        result["github_rate_limit_observed_at"]).timestamp() == pytest.approx(
            observed_at)
    assert result["github_budget"]["active_reservations"] == 1
    assert result["github_budget"]["reserved_in_flight"]["core"] == 200
    assert result["github_budget"]["spendable_before_route"]["core"] == 700
    assert result["github_budget"]["projected_post_reservation"]["core"] == {
        "available": 800,
        "deficit": 0,
        "hard_reserve": 100,
        "headroom_above_hard_reserve": 700,
        "shortfall_to_hard_reserve": 0,
    }
    text = bot._pipeline_text(result)
    assert "прогноз после резервирования (не GitHub remaining)" in text
    assert "доступно 800, дефицит 0" in text


@pytest.mark.parametrize("stale_state", ["budget_in_flight", "low"])
def test_cached_dashboard_recomputes_stale_denial_from_current_local_state(
        isolated_db, monkeypatch, stale_state):
    profile = _profile_with_costs(core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    observed_at = time.time() - 2
    assert isolated_db.record_pipeline_github_rate_snapshot(
        "github-default", _limits(core=1000), observed_at=observed_at)
    stale_budget = {
        "enabled": True, "allowed": False, "state": stale_state,
        "reason": "stale cached denial",
        "defer_until": "2099-01-01T00:00:00+00:00",
        "active_reservations": 7,
        "reserved_in_flight": {"core": 999, "search": 0, "graphql": 0},
        "projected_post_reservation": {
            "core": {"available": 1, "deficit": 0},
        },
        "ledger_state": "unavailable", "ledger_reason": "stale ledger error",
        "rate_snapshot_state": "unavailable",
        "rate_snapshot_reason": "stale snapshot error",
    }
    assert isolated_db.publish_pipeline_refresh_status(
        "example", "owner/example", {
            "refresh_blocked": stale_state,
            "refresh_blocked_reason": "stale cached denial",
            "refresh_deferred_until": "2099-01-01T00:00:00+00:00",
            "github_rate_limit": _limits(core=1),
            "github_budget": stale_budget,
        })

    result = pipeline_insights.read_cached("example", [])
    budget = result["github_budget"]

    # The cache notice is historical (the last refresh was deferred), while
    # the budget object is an explicitly zero-cost, before-route live summary.
    assert result["cache"]["refresh_blocked"] == stale_state
    assert budget["allowed"] is True
    assert budget["state"] == "ok"
    assert budget["reason"] != "stale cached denial"
    assert budget["defer_until"] is None
    assert budget["active_reservations"] == 0
    assert budget["reserved_in_flight"] == {
        "core": 0, "search": 0, "graphql": 0,
    }
    assert budget["requested_cost"] == {
        "core": 0, "search": 0, "graphql": 0,
    }
    assert budget["budget_route"] is None
    assert budget["effective_after"]["core"] == 1000
    assert budget["ledger_state"] == "ok"
    assert budget["rate_snapshot_state"] == "ok"
    assert "ledger_reason" not in budget
    assert "rate_snapshot_reason" not in budget
    assert result["github_rate_limit"]["core"]["remaining"] == 1000
    assert datetime.fromisoformat(
        result["github_rate_limit_observed_at"]).timestamp() == pytest.approx(
            observed_at)
    assert budget["projected_post_reservation"]["core"]["available"] == 1000
    assert budget["spendable_before_route"]["core"] == 900


def test_cached_dashboard_fails_closed_when_rate_snapshot_is_unavailable(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        isolated_db, "get_pipeline_github_rate_snapshot",
        lambda _scope: (_ for _ in ()).throw(
            sqlite3.OperationalError("snapshot database is locked")))
    cached = {
        "github_rate_limit": _limits(core=1000),
        "github_rate_limit_observed_at": "2000-01-01T00:00:00+00:00",
        "github_budget": {
            "enabled": True, "allowed": True, "state": "ok",
            "reason": "stale success",
            "projected_post_reservation": {"core": {"available": 1000}},
            "spendable_before_route": {"core": 900},
        },
    }

    result = pipeline_insights._with_live_github_budget_state(cached, profile)
    budget = result["github_budget"]

    assert budget["allowed"] is False
    assert budget["state"] == "rate_limit_unavailable"
    assert budget["rate_snapshot_state"] == "unavailable"
    assert "snapshot database is locked" in budget["rate_snapshot_reason"]
    assert budget["ledger_state"] == "ok"
    assert result["github_rate_limit"] is None
    assert result["github_rate_limit_observed_at"] is None
    assert "projected_post_reservation" not in budget
    assert "spendable_before_route" not in budget


def test_cached_dashboard_fails_closed_when_reservation_ledger_is_unavailable(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    assert isolated_db.record_pipeline_github_rate_snapshot(
        "github-default", _limits(core=1000))
    monkeypatch.setattr(
        isolated_db, "pipeline_github_budget_reservations",
        lambda _scope: (_ for _ in ()).throw(
            sqlite3.OperationalError("ledger database is locked")))

    result = pipeline_insights.read_cached("example", [])
    budget = result["github_budget"]

    assert budget["allowed"] is False
    assert budget["state"] == "ledger_unavailable"
    assert budget["ledger_state"] == "unavailable"
    assert "ledger database is locked" in budget["ledger_reason"]
    assert budget["rate_snapshot_state"] == "ok"
    assert result["github_rate_limit"]["core"]["remaining"] == 1000
    assert "active_reservations" not in budget
    assert "reserved_in_flight" not in budget
    assert "projected_post_reservation" not in budget
    assert "spendable_before_route" not in budget
    text = bot._pipeline_text(result)
    assert "активных резервов —" in text
    assert "REST зарезервировано —" in text


def test_web_dashboard_labels_projection_as_non_actual_github_remaining():
    html = (Path(__file__).parents[1] / "promptpilot" / "static" /
            "index.html").read_text(encoding="utf-8")

    assert "projected_post_reservation" in html
    assert "прогноз после активных резервов (не фактический GitHub remaining)" \
        in html
    assert "дефицит ${projectedNumber('core', 'deficit')}" in html
    assert "const ledgerKnown = githubBudgetState.ledger_state !== 'unavailable'" \
        in html
    assert "ledgerKnown ? budgetNumber(reservedBudget, 'core') : '—'" in html
    assert "const priorityHeadroom = githubBudgetState.priority_one_headroom || {}" \
        in html
    assert "const hasPriorityHeadroom = ['core', 'search', 'graphql']" in html
    assert "Резерв для приоритета PromptPilot 1: REST " \
        "${budgetNumber(priorityHeadroom, 'core')}" in html
    assert "задачи приоритетов 2–10 и полное обновление статистики " \
        "оставляют этот запас" in html
    assert "${priorityHeadroomNote}" in html


def test_web_task_detail_labels_only_pending_github_wait_as_wait_reason():
    html = (Path(__file__).parents[1] / "promptpilot" / "static" /
            "index.html").read_text(encoding="utf-8")

    assert "const taskErrorLabel = githubApiWait(t) ? " \
        "'Причина ожидания' : 'Error';" in html
    assert "if (t.status !== 'pending'" in html
    assert '<div class="detail-label">${taskErrorLabel}</div>' in html
    assert '<pre>${esc(t.error)}</pre>' in html
    assert 'data-copy="${escAttr(t.error)}"' in html


def test_success_completion_uses_local_successor_graph_without_github_scan(
        isolated_db, monkeypatch):
    profile = _profile_with_costs()
    profile["queues"][0]["wake_after_success"] = ["merge"]
    profile["queues"].append({
        "id": "merge", "title": "Merge", "query": "is:pr label:ship",
        "series_contains": "Example - MERGE",
        "execution": {
            "mode": "auto", "command": ["pipelinectl", "next", "{stage}"],
        },
    })
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights.db, "is_paused", lambda: False)
    monkeypatch.setattr(pipeline_insights.db, "list_series", lambda: [{
        "id": 42, "title": "Example - MERGE", "paused": False,
        "ended": False, "ended_at": None,
    }])
    actions = []
    monkeypatch.setattr(
        pipeline_insights.db, "request_pipeline_series_wake",
        lambda series_id: actions.append(series_id) or {
            "accepted": True, "state": "scheduled",
        })
    invalidations = []
    monkeypatch.setattr(
        pipeline_insights, "_discard_cache",
        lambda profile_id: invalidations.append(profile_id))
    monkeypatch.setattr(
        pipeline_insights, "analyze",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("configured successor wake performed a GitHub scan")))
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    assert pipeline_insights.after_task_completed(task, "ГОТОВО") == ["merge"]
    assert actions == [42]
    assert invalidations == ["example"]


def test_success_completion_durably_marks_pre_completion_cache_stale(
        isolated_db, monkeypatch):
    execution = {
        "mode": "auto", "command": ["pipelinectl", "next", "{stage}"],
    }
    profile = _profile_with_costs(execution=execution)
    profile["queues"][0]["wake_after_success"] = ["merge"]
    profile["queues"].append({
        "id": "merge", "title": "Merge", "capacity": 1,
        "query": "is:pr label:ship", "series_contains": "Example - MERGE",
        "execution": execution,
    })
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    monkeypatch.setattr(
        pipeline_insights, "_run_profile_health_check",
        lambda _profile: {"state": "green", "findings": []})
    monkeypatch.setattr(
        pipeline_insights, "_github_search",
        lambda *_args: {"count": 0, "items": [],
                        "membership_complete": True})
    isolated_db.create_task(TaskCreate(
        prompt="Example - MERGE", recurrence="4h",
        scheduled_at=datetime.now(timezone.utc) + timedelta(hours=4)))
    series = isolated_db.list_series()
    fresh = pipeline_insights.analyze("example", series, use_cache=False)
    assert fresh["cache"]["stale"] is False
    task = SimpleNamespace(
        series_id=999, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    assert pipeline_insights.after_task_completed(
        task, "ГОТОВО") == ["merge"]
    pipeline_insights._cache.clear()
    cached = pipeline_insights.read_cached("example", isolated_db.list_series())

    assert cached["cache"]["source"] == "durable"
    assert cached["cache"]["invalidated"] is True
    assert cached["cache"]["stale"] is True


def test_successor_graph_rejects_queue_without_fresh_project_preflight(
        isolated_db, monkeypatch):
    profile = _profile_with_costs()
    profile["queues"][0]["wake_after_success"] = ["fix"]
    profile["queues"].append({
        "id": "fix", "title": "Fix", "query": "is:issue label:approved",
        "series_contains": "Example - FIX",
    })
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights.db, "is_paused", lambda: False)
    monkeypatch.setattr(pipeline_insights.db, "list_series", lambda: [{
        "id": 42, "title": "Example - FIX", "paused": False,
        "ended": False, "ended_at": None,
    }])
    invalidations = []
    monkeypatch.setattr(
        pipeline_insights, "_discard_cache",
        lambda profile_id: invalidations.append(profile_id))
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    with pytest.raises(ValueError, match="project execution preflight"):
        pipeline_insights.after_task_completed(task, "ГОТОВО")
    assert invalidations == ["example"]


def test_successor_graph_self_wake_moves_created_recurrence_to_now(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(execution={
        "mode": "auto", "command": ["pipelinectl", "next", "{stage}"],
    })
    profile["queues"][0]["wake_after_success"] = ["review"]
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    task = _running_task(isolated_db, "Example - REVIEW")
    isolated_db.mark_completed(task.id, "ИТОГ: ГОТОВО (reviewed)")
    worker._recur_after_run(task)
    future = next(
        item for item in isolated_db.list_tasks(limit=10)
        if item.series_id == task.series_id and item.status.value == "pending")
    assert future.scheduled_at > datetime.now(timezone.utc) + timedelta(hours=3)

    woken = pipeline_insights.after_task_completed(task, "ГОТОВО")

    moved = isolated_db.get_task(future.id)
    assert woken == ["review"]
    assert moved.scheduled_at <= datetime.now(timezone.utc)


def test_successor_wake_is_durable_while_target_occurrence_is_running(
        isolated_db):
    task = _running_task(isolated_db, "Example - REVIEW")

    requested = isolated_db.request_pipeline_series_wake(task.series_id)

    assert requested == {"accepted": True, "state": "latched"}
    isolated_db.mark_completed(task.id, "ИТОГ: ПУСТО (old snapshot raced)")
    worker._recur_after_run(task)
    pending = next(
        item for item in isolated_db.list_tasks(limit=10)
        if item.series_id == task.series_id and item.status.value == "pending")
    assert pending.scheduled_at <= datetime.now(timezone.utc)
    assert isolated_db.consume_pipeline_series_wake(task.series_id) is False


def test_successor_wake_preserves_rate_limit_backoff_and_next_occurrence(
        isolated_db):
    task = _running_task(isolated_db, "Example - REVIEW")
    retry_at = datetime.now(timezone.utc) + timedelta(hours=1)
    isolated_db.mark_rate_limited(task.id, retry_at, "provider budget")

    requested = isolated_db.request_pipeline_series_wake(task.series_id)

    deferred = isolated_db.get_task(task.id)
    assert requested == {"accepted": True, "state": "latched_rate_limited"}
    assert deferred.status.value == "rate_limited"
    assert deferred.next_run_at > datetime.now(timezone.utc) + timedelta(minutes=50)

    isolated_db.mark_completed(task.id, "ИТОГ: ГОТОВО")
    worker._recur_after_run(task)
    pending = next(
        item for item in isolated_db.list_tasks(limit=10)
        if item.series_id == task.series_id and item.status.value == "pending")
    assert pending.scheduled_at <= datetime.now(timezone.utc)


def test_running_wake_survives_deterministic_pending_defer(isolated_db):
    task = _running_task(isolated_db, "Example - REVIEW")
    assert isolated_db.request_pipeline_series_wake(task.series_id) == {
        "accepted": True, "state": "latched"}
    retry_at = datetime.now(timezone.utc) + timedelta(hours=1)
    isolated_db.defer_task(task.id, retry_at, "dependency")

    worker._recur_after_run(task)

    deferred = isolated_db.get_task(task.id)
    assert deferred.status.value == "pending"
    assert deferred.scheduled_at > datetime.now(timezone.utc) + timedelta(minutes=50)
    assert isolated_db.consume_pipeline_series_wake(task.series_id) is True
    assert isolated_db.get_task(task.id).scheduled_at <= datetime.now(timezone.utc)


def test_successor_wake_repairs_active_series_without_an_occurrence(isolated_db):
    task = _running_task(isolated_db, "Example - REVIEW")
    isolated_db.mark_cancelled(task.id, "cancelled occurrence")

    requested = isolated_db.request_pipeline_series_wake(task.series_id)

    assert requested == {"accepted": True, "state": "recreated"}
    pending = [item for item in isolated_db.list_tasks(limit=10)
               if item.series_id == task.series_id
               and item.status.value == "pending"]
    assert len(pending) == 1
    assert pending[0].scheduled_at <= datetime.now(timezone.utc)


def test_successor_wake_and_recurrence_do_not_create_duplicate_occurrences(
        isolated_db):
    task = _running_task(isolated_db, "Example - REVIEW")
    isolated_db.mark_completed(task.id, "ИТОГ: ГОТОВО")

    requested = isolated_db.request_pipeline_series_wake(task.series_id)
    worker._recur_after_run(task)

    assert requested == {"accepted": True, "state": "recreated"}
    pending = [item for item in isolated_db.list_tasks(limit=10)
               if item.series_id == task.series_id
               and item.status.value == "pending"]
    assert len(pending) == 1
    assert pending[0].scheduled_at <= datetime.now(timezone.utc)


def test_startup_repairs_terminal_series_without_a_live_occurrence(isolated_db):
    task = _running_task(isolated_db, "Example - REVIEW")
    assert isolated_db.request_pipeline_series_wake(task.series_id) == {
        "accepted": True, "state": "latched"}
    isolated_db.mark_completed(task.id, "ИТОГ: ГОТОВО")

    assert isolated_db.repair_active_series_occurrences() == [task.series_id]
    assert isolated_db.repair_active_series_occurrences() == []
    assert isolated_db.consume_pipeline_series_wake(task.series_id) is False
    pending = [item for item in isolated_db.list_tasks(limit=10)
               if item.series_id == task.series_id
               and item.status.value == "pending"]
    assert len(pending) == 1
    assert pending[0].scheduled_at <= datetime.now(timezone.utc)


def test_startup_repair_preserves_generic_recurrence_without_wake(isolated_db):
    task = _running_task(isolated_db, "Generic recurring task")
    isolated_db.mark_completed(task.id, "done")

    assert isolated_db.repair_active_series_occurrences() == [task.series_id]
    pending = next(
        item for item in isolated_db.list_tasks(limit=10)
        if item.series_id == task.series_id and item.status.value == "pending")
    assert pending.scheduled_at > datetime.now(timezone.utc) + timedelta(hours=3)


def test_startup_does_not_repair_explicitly_cancelled_occurrence(isolated_db):
    task = _running_task(isolated_db, "Example - REVIEW")
    isolated_db.mark_cancelled(task.id, "operator cancelled")

    assert isolated_db.repair_active_series_occurrences() == []
    assert not [item for item in isolated_db.list_tasks(limit=10)
                if item.series_id == task.series_id
                and item.status.value in {"pending", "running", "rate_limited"}]


@pytest.mark.parametrize("body_raises", [False, True])
def test_worker_inner_always_releases_durable_provider_reservation(
        isolated_db, monkeypatch, body_raises):
    task = _running_task(isolated_db, "Example - REVIEW")
    assert _reserve(
        isolated_db, task, "worker-finally", core=200,
        remaining=1000)["allowed"] is True
    pipeline_insights.release_execution_admission()
    pipeline_insights._execution_budget_context.reservation = \
        pipeline_insights._GitHubBudgetReservation(
            "github-default", "worker-finally", task.id, task.started_at)

    def body(_task):
        if body_raises:
            raise RuntimeError("provider crashed")
        return "done"

    monkeypatch.setattr(worker, "_execute_task_body", body)
    if body_raises:
        with pytest.raises(RuntimeError, match="provider crashed"):
            worker._execute_task_inner(task)
    else:
        assert worker._execute_task_inner(task) == "done"

    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0
    assert getattr(
        pipeline_insights._execution_budget_context,
        "reservation", None) is None


def test_successful_budgeted_scan_publishes_under_lease(
        isolated_db, monkeypatch):
    profile = _profile()
    assert isolated_db.record_pipeline_github_rate_snapshot(
        "github-default", _limits())
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    monkeypatch.setattr(
        pipeline_insights, "_run_profile_health_check", lambda _profile: {
            "state": "green", "findings": [], "review_candidates": [],
        })
    monkeypatch.setattr(pipeline_insights, "_github_search", lambda *_args: {
        "count": 1, "items": [], "membership_complete": False,
    })

    result = pipeline_insights.analyze("example", [], use_cache=False)

    assert result["cache"]["source"] == "live"
    assert result["github_budget"]["state"] == "ok"
    assert result["backlog_total"] == 1
    assert len(isolated_db.list_pipeline_snapshots("example")) == 1
    acquired = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "after-success", 30)
    assert acquired["acquired"] is True
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "after-success") is True


def test_lost_lease_fences_live_cache_and_snapshot_publication(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    monkeypatch.setattr(
        pipeline_insights, "_run_profile_health_check",
        lambda _profile: {"state": "green", "findings": [],
                          "review_candidates": []})

    def steal_lease(*_args):
        isolated_db.set_setting(
            isolated_db._pipeline_scan_lease_key("github-default"),
            json.dumps({
                "version": 1, "token": "new-owner",
                "expires_at": time.time() + 60,
            }),
        )
        return {"count": 1, "items": [], "membership_complete": False}

    monkeypatch.setattr(pipeline_insights, "_github_search", steal_lease)

    try:
        result = pipeline_insights.analyze("example", [], use_cache=False)

        assert result["cache"]["refresh_blocked"] == "lease_lost"
        assert result["generated_at"] is None
        assert isolated_db.list_pipeline_snapshots("example") == []
    finally:
        isolated_db.release_pipeline_scan_lease(
            "github-default", "new-owner")


def test_enabling_budget_keeps_last_good_cache_and_does_not_advance_revision(
        isolated_db, monkeypatch):
    legacy = _profile()
    legacy.pop("github_budget")
    current = {"profile": legacy}
    rate_limits = iter([_limits(), _limits(core=1)])
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": current["profile"]})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: next(rate_limits))
    monkeypatch.setattr(
        pipeline_insights, "_run_profile_health_check",
        lambda _profile: {"state": "green", "findings": [],
                          "review_candidates": []})
    monkeypatch.setattr(pipeline_insights, "_github_search", lambda *_args: {
        "count": 2, "items": [], "membership_complete": False,
    })
    pipeline_insights._cache.clear()

    fresh = pipeline_insights.analyze("example", [], use_cache=False)
    profile_hash = pipeline_insights._profile_fingerprint(legacy)
    revision_key = pipeline_insights._refresh_revision_key("example")
    revision = isolated_db.get_setting(revision_key)
    current["profile"] = _profile()

    blocked = pipeline_insights.analyze("example", [], use_cache=False)

    assert pipeline_insights._profile_fingerprint(current["profile"]) == profile_hash
    assert blocked["generated_at"] == fresh["generated_at"]
    assert blocked["backlog_total"] == 2
    assert blocked["cache"]["refresh_blocked"] == "low"
    assert isolated_db.get_setting(revision_key) == revision
    assert len(isolated_db.list_pipeline_snapshots("example")) == 1


@pytest.mark.parametrize("with_execution", [False, True])
def test_low_budget_defers_skill_and_tool_routes_without_preflight(
        isolated_db, monkeypatch, with_execution):
    execution = ({"mode": "auto", "command": ["pipeline-tool"]}
                 if with_execution else None)
    profile = _profile(execution=execution)
    reset = int(time.time()) + 120
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1, reset=reset))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("low budget probed the pipeline tool")))
    monkeypatch.setattr(
        pipeline_insights, "_tool_preflight",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("low budget ran pipeline preflight")))
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    route = pipeline_insights.execution_route(task, task.prompt)

    assert route["action"] == "defer"
    assert route["mode"] == ("tool" if with_execution else "skill")
    assert route["defer_policy"] == "hard_not_before"
    assert route["defer_until"] == datetime.fromtimestamp(
        reset + 17, timezone.utc).isoformat()
    assert "defer_for" not in route
    assert route["github_budget"]["state"] == "low"
    cached = pipeline_insights.read_cached("example", [])
    assert cached["cache"].get("refresh_blocked") is None
    assert cached["github_budget"]["allowed"] is False
    # This fixture replaces the HTTP reader without persisting its rate
    # observation. A separate dashboard must not invent those missing limits.
    assert cached["github_budget"]["state"] == "rate_limit_unavailable"
    assert isolated_db.get_pipeline_refresh_status("example") is None


def test_low_budget_defer_survives_refresh_status_database_error(
        isolated_db, monkeypatch):
    profile = _profile()
    reset = int(time.time()) + 120
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1, reset=reset))
    monkeypatch.setattr(
        isolated_db, "publish_pipeline_refresh_status",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")))
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    route = pipeline_insights.execution_route(task, task.prompt)

    assert route["action"] == "defer"
    assert route["reason"]
    assert route["defer_until"] == datetime.fromtimestamp(
        reset + 17, timezone.utc).isoformat()


def test_transient_task_lease_failure_does_not_publish_queue_denial(
        isolated_db, monkeypatch):
    execution = {"mode": "tool", "command": ["pipeline-tool"]}
    profile = _profile(execution=execution)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    monkeypatch.setattr(
        pipeline_insights, "_tool_available",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            pipeline_insights._GitHubScanLeaseUnavailable(
                "database is temporarily locked")))
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    route = pipeline_insights.execution_route(task, task.prompt)

    assert route["action"] == "defer"
    assert route["github_budget"]["state"] == "lease_unavailable"
    event = isolated_db.get_pipeline_refresh_status("example")
    assert event is None
    assert pipeline_insights.read_cached(
        "example", [])["cache"].get("refresh_blocked") is None


@pytest.mark.parametrize(("failure", "expected_state"), [
    (pipeline_insights._GitHubScanLeaseUnavailable(
        "database is temporarily locked"), "lease_unavailable"),
    (pipeline_insights._GitHubScanLeaseLost(
        "scan lease ownership changed"), "lease_lost"),
])
def test_post_preflight_rate_recheck_preserves_exact_lease_failure(
        isolated_db, monkeypatch, failure, expected_state):
    execution = {"mode": "tool", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=100)
    calls = []

    def rate_limits():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            return _limits()
        raise failure

    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", rate_limits)
    monkeypatch.setattr(
        pipeline_insights, "_tool_available", lambda *_args: (True, ""))
    monkeypatch.setattr(
        pipeline_insights, "_tool_preflight",
        lambda *_args: {"action": "audit", "target": {"number": 42}})
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    route = pipeline_insights.execution_route(task, task.prompt)

    assert calls == [1, 2]
    assert route["action"] == "defer"
    assert route["github_budget"]["state"] == expected_state
    event = isolated_db.get_pipeline_refresh_status("example")
    assert event is None


def test_post_preflight_budget_denial_keeps_sanitized_context(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=100)
    profile["github_budget"]["costs"]["fallback_targeted"] = {
        "core": 900, "search": 0, "graphql": 0,
    }
    preflight = {
        "action": "fallback",
        "reason": "complex\nstate",
        "target": {
            "number": 1414, "head": "a" * 40,
            "stage": "integration-review",
        },
        "handoff": {"lease": "TOP-SECRET-SIGNED-LEASE"},
        "extra": {"must_not": "persist"},
    }
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=950, search=30, graphql=5000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available", lambda *_args: (True, ""))
    monkeypatch.setattr(
        pipeline_insights, "_tool_preflight", lambda *_args: preflight)
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    route = pipeline_insights.execution_route(task, task.prompt)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "hard_not_before"
    assert route["defer_context"] == {
        "phase": "post_preflight",
        "budget_route": "fallback_targeted",
        "preflight_action": "fallback",
        "preflight_reason": "complex state",
        "handoff_present": True,
        "target": {
            "number": 1414, "head": "a" * 40,
            "stage": "integration-review",
        },
    }
    assert "target=#1414" in route["reason"]
    assert "stage=integration-review" in route["reason"]
    assert f"head={'a' * 40}" in route["reason"]
    assert "complex state" in route["reason"]
    serialized = json.dumps(route, ensure_ascii=False)
    assert "TOP-SECRET-SIGNED-LEASE" not in serialized
    assert "must_not" not in serialized


def test_cached_read_ignores_refresh_status_database_error(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        isolated_db, "get_pipeline_refresh_status",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")))

    cached = pipeline_insights.read_cached("example", [])

    assert cached["profile_id"] == "example"
    assert cached["cache"].get("refresh_blocked") is None


def test_worker_uses_exact_budget_defer_without_loading_provider(
        isolated_db, monkeypatch):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h"))
    task = isolated_db.get_next_runnable()
    target = datetime.now(timezone.utc) + timedelta(minutes=7)
    reason = (
        "low budget; preflight: post_preflight, route=fallback_targeted, "
        f"target=#1414, stage=review, head={'a' * 40}"
    )
    monkeypatch.setattr(pipeline_insights, "dispatch_gate", lambda _task: None)
    monkeypatch.setattr(
        pipeline_insights, "execution_route", lambda *_args, **_kwargs: {
            "action": "defer", "mode": "skill", "reason": reason,
            "defer_until": target.isoformat(),
            "defer_policy": "hard_not_before",
        })
    monkeypatch.setattr(
        worker, "load_providers",
        lambda: (_ for _ in ()).throw(
            AssertionError("deferred task loaded a provider")))

    worker._execute_task_inner(task)

    deferred = isolated_db.get_task(created.id)
    assert deferred.status.value == "pending"
    assert deferred.scheduled_at == target
    assert deferred.next_run_at == target
    assert deferred.error == reason


def test_budget_reservation_release_wakes_deferred_worker_immediately(
        isolated_db, monkeypatch):
    owner = _running_task(isolated_db, "Budget owner")
    assert _reserve(
        isolated_db, owner, "wake-owner", core=500,
        remaining=1000)["allowed"] is True
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    assert waiter is not None and waiter.id == created.id
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    target = datetime.now(timezone.utc) + timedelta(minutes=7)
    reason = "GitHub API budget is temporarily reserved by another task"
    monkeypatch.setattr(pipeline_insights, "dispatch_gate", lambda _task: None)
    monkeypatch.setattr(
        pipeline_insights, "execution_route", lambda *_args, **_kwargs: {
            "action": "defer", "mode": "skill", "reason": reason,
            "defer_until": target.isoformat(),
            "defer_policy": "reservation_release",
            "budget_wait_scope": "github-default",
            "budget_wait_revision": revision,
        })
    monkeypatch.setattr(
        worker, "load_providers",
        lambda: (_ for _ in ()).throw(
            AssertionError("deferred task loaded a provider")))

    worker._execute_task_inner(waiter)

    deferred = isolated_db.get_task(created.id)
    assert deferred.status.value == "pending"
    assert deferred.scheduled_at == target
    assert deferred.next_run_at is None
    with isolated_db._connect() as conn:
        stored = conn.execute(
            "SELECT budget_wait_scope FROM tasks WHERE id = ?",
            (created.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] == "github-default"

    released_at = datetime.now(timezone.utc)
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="wake-owner", task_id=owner.id,
        task_started_at=owner.started_at) is True

    woken = isolated_db.get_task(created.id)
    assert woken.scheduled_at >= released_at
    assert woken.scheduled_at <= datetime.now(timezone.utc)
    assert woken.next_run_at is None
    with isolated_db._connect() as conn:
        stored = conn.execute(
            "SELECT budget_wait_scope FROM tasks WHERE id = ?",
            (created.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] == "github-default"


def test_repeated_fix_budget_waits_keep_one_occurrence_and_all_holds(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(execution={"mode": "skill"}, core=200)
    profile["queues"][0].update(id="fix", series_contains="Example - FIX")
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(worker, "load_providers", lambda: pytest.fail(
        "a machine-owned budget wait must not load a provider"))

    owner_created = isolated_db.create_task(TaskCreate(
        prompt="Higher-priority budget owner", recurrence="4h", priority=1))
    owner = isolated_db.get_next_runnable()
    assert owner is not None and owner.id == owner_created.id
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - FIX", recurrence="4h", priority=2))
    hold_key = f"pipeline_item_holds:v1:{created.series_id}"
    holds = json.dumps({str(number): {
        "head": f"{number:040x}", "stage": "fix", "at": time.time(),
        "reason": f"#{number} — existing blocker", "task_id": number,
    } for number in range(1001, 1015)}, ensure_ascii=False, indent=2)
    isolated_db.set_setting(hold_key, holds)

    # A higher-priority real owner can reacquire between the waiter's wake and
    # admission. Exercise two genuine release/claim/deny cycles, not two
    # fabricated terminal НЕ СМОГ reports or manual run_now operations.
    for attempt in range(2):
        token = f"fix-contention-{attempt}"
        assert _reserve(isolated_db, owner, token, core=800)["allowed"]
        waiter = isolated_db.get_next_runnable()
        assert waiter is not None and waiter.id == created.id
        worker.execute_task(waiter)

        deferred = isolated_db.get_task(created.id)
        series = isolated_db.get_series(created.series_id)
        assert deferred.status.value == "pending"
        assert deferred.verdict is None and deferred.result is None
        assert not series["paused"] and series["auto_pause_reason"] is None
        assert _budget_wait_row(isolated_db, created.id)["budget_wait_scope"] == "github-default"
        assert isolated_db.get_setting(hold_key) == holds
        with isolated_db._connect() as conn:
            assert conn.execute("SELECT count(*) FROM tasks WHERE series_id = ?",
                                (created.series_id,)).fetchone()[0] == 1
        assert isolated_db.get_next_runnable() is None
        assert isolated_db.release_pipeline_github_budget(
            "github-default", token=token, task_id=owner.id,
            task_started_at=owner.started_at)

    # A real reservation release wakes the existing occurrence exactly once,
    # even when two ordinary queue claimers compete for it.
    barrier = threading.Barrier(2)

    def claim_waiter(_):
        barrier.wait()
        return isolated_db.get_next_runnable()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = list(pool.map(claim_waiter, range(2)))
    winners = [task for task in claimed if task is not None]
    assert len(winners) == 1 and winners[0].id == created.id
    try:
        route = pipeline_insights.execution_route(
            winners[0], winners[0].prompt, retain_budget=True)
        assert route["action"] == "prompt" and route["mode"] == "skill"
        ledger = isolated_db.pipeline_github_budget_reservations("github-default")
        assert ledger["count"] == 1 and ledger["totals"]["core"] == 200
        assert ledger["items"][0]["task_id"] == created.id
        assert isolated_db.get_setting(hold_key) == holds
        assert not isolated_db.get_series(created.series_id)["paused"]
    finally:
        pipeline_insights.release_execution_admission()


def test_worker_preserves_budget_handoff_for_soft_retry(
        isolated_db, monkeypatch):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    task = isolated_db.get_next_runnable()
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    target = datetime.now(timezone.utc) + timedelta(seconds=5)
    monkeypatch.setattr(pipeline_insights, "dispatch_gate", lambda _task: None)
    monkeypatch.setattr(
        pipeline_insights, "execution_route", lambda *_args, **_kwargs: {
            "action": "defer", "mode": "skill", "reason": "ordered retry",
            "defer_until": target.isoformat(), "defer_policy": "retry",
            "budget_wait_scope": "github-default",
            "budget_wait_revision": revision,
        })
    monkeypatch.setattr(
        worker, "load_providers",
        lambda: (_ for _ in ()).throw(
            AssertionError("deferred task loaded a provider")))

    worker._execute_task_inner(task)

    deferred = isolated_db.get_task(created.id)
    assert deferred.status.value == "pending"
    assert target <= deferred.scheduled_at <= target + timedelta(seconds=1)
    with isolated_db._connect() as conn:
        stored = conn.execute(
            "SELECT budget_wait_scope FROM tasks WHERE id = ?",
            (created.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] == "github-default"


def test_release_before_defer_cannot_lose_the_only_budget_wake(
        isolated_db, monkeypatch):
    owner = _running_task(isolated_db, "Budget owner")
    assert _reserve(
        isolated_db, owner, "racing-owner", core=500,
        remaining=1000)["allowed"] is True
    observed_revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    assert waiter is not None and waiter.id == created.id

    # The owner finishes after admission observed contention but before the
    # worker persists its defer. No waiter existed at release time.
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="racing-owner", task_id=owner.id,
        task_started_at=owner.started_at) is True
    target = datetime.now(timezone.utc) + timedelta(minutes=7)
    monkeypatch.setattr(pipeline_insights, "dispatch_gate", lambda _task: None)
    monkeypatch.setattr(
        pipeline_insights, "execution_route", lambda *_args, **_kwargs: {
            "action": "defer", "mode": "skill", "reason": "contention",
            "defer_until": target.isoformat(),
            "defer_policy": "reservation_release",
            "budget_wait_scope": "github-default",
            "budget_wait_revision": observed_revision,
        })
    monkeypatch.setattr(
        worker, "load_providers",
        lambda: (_ for _ in ()).throw(
            AssertionError("deferred task loaded a provider")))

    before = datetime.now(timezone.utc)
    worker._execute_task_inner(waiter)

    woken = isolated_db.get_task(created.id)
    assert woken.status.value == "pending"
    assert before <= woken.scheduled_at <= datetime.now(timezone.utc)
    assert woken.next_run_at is None
    with isolated_db._connect() as conn:
        stored = conn.execute(
            "SELECT budget_wait_scope FROM tasks WHERE id = ?",
            (created.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] == "github-default"


def test_budget_wait_revision_closes_release_and_reacquire_aba(isolated_db):
    owner_a = _running_task(isolated_db, "Budget owner A")
    owner_b = _running_task(isolated_db, "Budget owner B")
    waiter = _running_task(isolated_db, "Example - REVIEW")
    first = _reserve(
        isolated_db, owner_a, "aba-owner-a", core=200, remaining=1000)
    assert first["allowed"] is True
    assert first["revision"] == 1

    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="aba-owner-a", task_id=owner_a.id,
        task_started_at=owner_a.started_at) is True
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"] == 2
    second = _reserve(
        isolated_db, owner_b, "aba-owner-b", core=200, remaining=1000)
    assert second["allowed"] is True
    assert second["revision"] == 3

    before = datetime.now(timezone.utc)
    assert isolated_db.defer_task(
        waiter.id, before + timedelta(minutes=7), "stale contention",
        budget_wait_scope="github-default",
        budget_wait_revision=first["revision"],
        expected_started_at=waiter.started_at) is True

    retried = isolated_db.get_task(waiter.id)
    assert before <= retried.scheduled_at <= datetime.now(timezone.utc)
    with isolated_db._connect() as conn:
        stored = conn.execute(
            "SELECT budget_wait_scope FROM tasks WHERE id = ?",
            (waiter.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] == "github-default"


def test_released_budget_handoff_survives_claim_until_waiter_reserves(
        isolated_db):
    owner = _running_task(isolated_db, "Budget owner")
    reserved = _reserve(
        isolated_db, owner, "handoff-owner", core=500, remaining=1000)
    assert reserved["allowed"] is True
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    assert isolated_db.defer_task(
        waiter.id, datetime.now(timezone.utc) + timedelta(minutes=7),
        "waiting for owner", budget_wait_scope="github-default",
        budget_wait_revision=reserved["revision"],
        expected_started_at=waiter.started_at) is True
    low_created = isolated_db.create_task(TaskCreate(
        prompt="Example - TAIL", recurrence="4h", priority=5))
    low = isolated_db.get_next_runnable()
    assert low is not None and low.id == low_created.id

    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="handoff-owner", task_id=owner.id,
        task_started_at=owner.started_at) is True
    claimed_waiter = isolated_db.get_next_runnable()
    assert claimed_waiter is not None and claimed_waiter.id == waiter.id

    denied = _reserve(
        isolated_db, low, "lower-after-release", core=200, remaining=1000)
    assert denied["allowed"] is False
    assert denied["state"] == "priority_waiter"

    admitted = _reserve(
        isolated_db, claimed_waiter, "waiter-after-release",
        core=200, remaining=1000)
    assert admitted["allowed"] is True
    with isolated_db._connect() as conn:
        stored = conn.execute(
            "SELECT budget_wait_scope FROM tasks WHERE id = ?",
            (waiter.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] is None


def test_initial_budget_denial_arms_handoff_before_worker_defer(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("budget-denied task reached project preflight")))

    owner = _running_task(isolated_db, "Budget owner")
    assert _reserve(
        isolated_db, owner, "arm-owner", core=800,
        remaining=1000)["allowed"] is True
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()

    route = pipeline_insights.execution_route(
        waiter, waiter.prompt, retain_budget=True)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "reservation_release"
    with isolated_db._connect() as conn:
        stored = conn.execute(
            "SELECT budget_wait_scope FROM tasks WHERE id = ?",
            (waiter.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] == "github-default"

    low = _running_task(isolated_db, "Example - TAIL")
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="arm-owner", task_id=owner.id,
        task_started_at=owner.started_at) is True
    denied = _reserve(
        isolated_db, low, "lower-before-waiter-defer",
        core=200, remaining=1000)
    assert denied["allowed"] is False
    assert denied["state"] == "priority_waiter"


def test_explicit_reschedule_releases_budget_priority_handoff(isolated_db):
    waiter = _running_task(isolated_db, "Example - REVIEW")
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    assert isolated_db.defer_task(
        waiter.id, datetime.now(timezone.utc) + timedelta(minutes=7),
        "waiting for owner", budget_wait_scope="github-default",
        budget_wait_revision=revision,
        expected_started_at=waiter.started_at) is True

    assert isolated_db.update_task_fields(
        waiter.id,
        {"scheduled_at": datetime.now(timezone.utc) + timedelta(hours=3)}) is True

    with isolated_db._connect() as conn:
        stored = conn.execute(
            """SELECT budget_wait_scope, budget_wait_started_at
               FROM tasks WHERE id = ?""",
            (waiter.id,),
        ).fetchone()
    assert stored["budget_wait_scope"] is None
    assert stored["budget_wait_started_at"] is None


def test_budget_waiter_fairness_activates_at_exact_timeout(isolated_db):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - FIX", recurrence="4h", priority=3))
    waiter = isolated_db.get_next_runnable()
    assert waiter.id == created.id
    _arm_and_defer_budget_waiter(
        isolated_db, waiter, wait_started_at=1000,
        defer_until=datetime.now(timezone.utc) + timedelta(hours=1))

    before = isolated_db.pipeline_github_budget_reservations(
        "github-default", starvation_timeout_seconds=600, now=1599)
    boundary = isolated_db.pipeline_github_budget_reservations(
        "github-default", starvation_timeout_seconds=600, now=1600)

    assert "fairness_waiter" not in before
    assert boundary["fairness_waiter"] == {
        "task_id": waiter.id,
        "priority": 3,
        "wait_started_at": datetime.fromtimestamp(
            1000, timezone.utc).isoformat(),
        "eligible_at": datetime.fromtimestamp(
            1600, timezone.utc).isoformat(),
        "wait_seconds": 600,
    }
    urgent = isolated_db.create_task(TaskCreate(
        prompt="Example - MERGE", recurrence="4h", priority=1))
    claimed = isolated_db.get_next_runnable(
        budget_wait_scope="github-default",
        budget_starvation_timeout_seconds=600,
        budget_fairness_now=1600)
    assert claimed.id == waiter.id
    assert claimed.id != urgent.id
    assert claimed.next_run_at is None


def test_worker_lane_claim_gives_aged_waiter_a_slot(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=200)
    profile["github_budget"]["starvation_timeout_seconds"] = 600
    profile["queues"] = [
        {"id": "merge", "series_contains": " - MERGE"},
        {"id": "plan", "series_contains": " - PLAN"},
    ]
    profile["scheduler"] = {"lanes": [
        {"id": "integration", "queues": ["merge"]},
        {"id": "intake", "queues": ["plan"]},
    ]}
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})

    waiter_created = isolated_db.create_task(TaskCreate(
        prompt="Example - PLAN", recurrence="4h", priority=4))
    waiter = isolated_db.get_next_runnable()
    assert waiter.id == waiter_created.id
    _arm_and_defer_budget_waiter(
        isolated_db, waiter, wait_started_at=time.time() - 601)
    urgent = isolated_db.create_task(TaskCreate(
        prompt="Example - MERGE", recurrence="4h", priority=1))

    claimed, lane_id = worker._claim_next_task()

    assert claimed.id == waiter.id
    assert claimed.id != urgent.id
    assert lane_id == "example:intake"


def test_fairness_rejects_closed_lanes_and_falls_back_to_claim_renamed_waiter(
        isolated_db, monkeypatch):
    profile = _profile_with_costs(core=200)
    profile["github_budget"]["starvation_timeout_seconds"] = 600
    profile["queues"] = [
        {"id": "merge", "series_contains": " - MERGE"},
    ]
    profile["scheduler"] = {"lanes": [
        {"id": "integration", "queues": ["merge"], "borrow": False},
    ]}
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})

    waiter_created = isolated_db.create_task(TaskCreate(
        prompt="Removed queue - FIX", recurrence="4h", priority=4))
    waiter = isolated_db.get_next_runnable()
    assert waiter.id == waiter_created.id
    _arm_and_defer_budget_waiter(
        isolated_db, waiter, wait_started_at=time.time() - 601)
    urgent = isolated_db.create_task(TaskCreate(
        prompt="Example - MERGE", recurrence="4h", priority=1))

    with pytest.raises(ValueError, match="borrow:true recovery lane"):
        pipeline_insights.worker_lane_policy()
    claimed, lane_id = worker._claim_next_task()

    assert claimed.id == waiter.id
    assert claimed.id != urgent.id
    assert lane_id is None


def test_budget_waiter_fairness_is_oldest_first_then_advances(
        isolated_db):
    first_created = isolated_db.create_task(TaskCreate(
        prompt="Example - PLAN", recurrence="4h", priority=4))
    first = isolated_db.get_next_runnable()
    assert first.id == first_created.id
    _arm_and_defer_budget_waiter(
        isolated_db, first, wait_started_at=1000)

    second_created = isolated_db.create_task(TaskCreate(
        prompt="Example - FIX", recurrence="4h", priority=3))
    second = isolated_db.get_next_runnable()
    assert second.id == second_created.id
    _arm_and_defer_budget_waiter(
        isolated_db, second, wait_started_at=1001)

    ledger = isolated_db.pipeline_github_budget_reservations(
        "github-default", starvation_timeout_seconds=600, now=2000)
    assert ledger["fairness_waiter"]["task_id"] == first.id
    assert ledger["fairness_waiter"]["priority"] == 4

    assert isolated_db.update_task_fields(
        first.id, {"scheduled_at": datetime.now(timezone.utc)})
    advanced = isolated_db.pipeline_github_budget_reservations(
        "github-default", starvation_timeout_seconds=600, now=2000)
    assert advanced["fairness_waiter"]["task_id"] == second.id


def test_starved_waiter_baton_blocks_early_and_atomic_new_reservations(
        isolated_db):
    owner = _running_task(isolated_db, "Existing GitHub owner")
    assert _reserve(
        isolated_db, owner, "existing-owner", core=500,
        remaining=2000)["allowed"] is True

    waiter_created = isolated_db.create_task(TaskCreate(
        prompt="Example - FIX", recurrence="4h", priority=3))
    waiter = isolated_db.get_next_runnable()
    assert waiter.id == waiter_created.id
    _arm_and_defer_budget_waiter(
        isolated_db, waiter, wait_started_at=1000)

    urgent_created = isolated_db.create_task(TaskCreate(
        prompt="Example - MERGE", recurrence="4h", priority=1))
    urgent = isolated_db.get_next_runnable()
    assert urgent.id == urgent_created.id
    ledger = isolated_db.pipeline_github_budget_reservations(
        "github-default", starvation_timeout_seconds=600, now=1600)
    profile = _profile_with_costs(core=200)
    profile["github_budget"]["starvation_timeout_seconds"] = 600
    policy = pipeline_insights._github_budget_policy(profile)

    early = pipeline_insights._priority_waiter_decision(
        policy, _limits(core=2000), ledger, priority=urgent.priority,
        task_id=urgent.id, status_revision=7)
    assert early["state"] == "fairness_waiter"
    assert early["fairness_waiter"]["task_id"] == waiter.id
    assert pipeline_insights._priority_waiter_decision(
        policy, _limits(core=2000), ledger, priority=3,
        task_id=waiter.id, status_revision=7) is None

    atomic = _reserve(
        isolated_db, urgent, "urgent-after-timeout", core=200,
        remaining=2000, minimum=100, starvation_timeout_seconds=600,
        now=1600)
    assert atomic["allowed"] is False
    assert atomic["state"] == "fairness_waiter"
    assert atomic["fairness_waiter"]["task_id"] == waiter.id

    assert isolated_db.mark_cancelled(
        urgent.id, expected_started_at=urgent.started_at)
    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="existing-owner", task_id=owner.id,
        task_started_at=owner.started_at)
    selected = isolated_db.get_next_runnable()
    assert selected.id == waiter.id
    admitted = _reserve(
        isolated_db, selected, "selected-starved-waiter", core=500,
        remaining=1300, minimum=700, starvation_timeout_seconds=600,
        now=1601)
    assert admitted["allowed"] is True
    assert admitted["minimum_remaining"]["core"] == 700
    assert admitted["effective_after"]["core"] == 800
    assert _budget_wait_row(isolated_db, waiter.id) == {
        "budget_wait_scope": None, "budget_wait_started_at": None,
    }


def test_unaffordable_aged_waiter_yields_baton_without_lowering_floor(isolated_db):
    owner = _running_task(isolated_db, "existing owner")
    assert _reserve(isolated_db, owner, "owner", core=500, remaining=2000)["allowed"]
    created = isolated_db.create_task(TaskCreate(prompt="Example - TRIAGE", recurrence="4h", priority=4))
    waiter = isolated_db.get_next_runnable()
    assert waiter.id == created.id
    _arm_and_defer_budget_waiter(isolated_db, waiter, wait_started_at=1000)
    selected = isolated_db.get_next_runnable()
    denied = _reserve(isolated_db, selected, "too-expensive", core=1200,
                      remaining=2000, minimum=700, starvation_timeout_seconds=600, now=1600)
    assert denied["state"] == "budget_in_flight"
    yielded = isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=selected.id, task_started_at=selected.started_at,
        expected_revision=denied["revision"], yield_aged_baton_seconds=600, now=1600)
    assert yielded["fairness_yielded"] is True
    assert _budget_wait_row(isolated_db, selected.id)["budget_wait_scope"] == "github-default"
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default", starvation_timeout_seconds=600, now=1600).get("fairness_waiter") is None
    isolated_db.defer_task(selected.id, datetime.now(timezone.utc) + timedelta(minutes=2),
                          "budget busy", expected_started_at=selected.started_at,
                          budget_wait_scope="github-default", budget_wait_revision=yielded["revision"])
    assert isolated_db.get_next_runnable(budget_wait_scope="github-default",
        budget_starvation_timeout_seconds=600, budget_fairness_now=1600) is None
    isolated_db.create_task(TaskCreate(prompt="Example - MERGE", recurrence="4h", priority=1))
    urgent = isolated_db.get_next_runnable()
    admitted = _reserve(isolated_db, urgent, "cheap-merge", core=200,
                        remaining=2000, minimum=100, starvation_timeout_seconds=600, now=1601)
    assert admitted["allowed"]
    assert denied["minimum_remaining"]["core"] == 700


def test_yield_only_restarts_an_aged_exact_attempt(isolated_db):
    task = _running_task(isolated_db, "Example - TRIAGE")
    isolated_db.arm_pipeline_github_budget_waiter("github-default", task_id=task.id,
        task_started_at=task.started_at, now=1000)
    result = isolated_db.arm_pipeline_github_budget_waiter("github-default", task_id=task.id,
        task_started_at=task.started_at, yield_aged_baton_seconds=600, now=1599)
    assert not result.get("fairness_yielded")
    assert _budget_wait_row(isolated_db, task.id)["budget_wait_started_at"] == datetime.fromtimestamp(1000, timezone.utc).isoformat()


def test_starved_baton_keeps_floor_and_low_wait_releases_baton(isolated_db):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - PLAN", recurrence="4h", priority=4))
    waiter = isolated_db.get_next_runnable()
    assert waiter.id == created.id
    _arm_and_defer_budget_waiter(
        isolated_db, waiter, wait_started_at=1000)
    claimed = isolated_db.get_next_runnable()
    assert claimed.id == waiter.id

    denied = _reserve(
        isolated_db, claimed, "starved-but-low", core=500,
        remaining=1100, minimum=700, starvation_timeout_seconds=600,
        now=1600)
    assert denied["allowed"] is False
    assert denied["state"] == "low"
    assert denied["minimum_remaining"]["core"] == 700
    assert _budget_wait_row(isolated_db, waiter.id) == {
        "budget_wait_scope": None, "budget_wait_started_at": None,
    }

    assert isolated_db.defer_task(
        claimed.id, datetime.now(timezone.utc) + timedelta(minutes=5),
        "live GitHub quota is low", expected_started_at=claimed.started_at)
    assert _budget_wait_row(isolated_db, waiter.id) == {
        "budget_wait_scope": None, "budget_wait_started_at": None,
    }


def test_budget_waiter_clear_is_exact_attempt_fenced(isolated_db):
    task = _running_task(isolated_db, "Example - FIX")
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    assert isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=task.id, task_started_at=task.started_at,
        expected_revision=revision, now=1000)["armed"]

    assert not isolated_db.clear_pipeline_github_budget_waiter(
        task_id=task.id,
        task_started_at=task.started_at + timedelta(microseconds=1))
    assert _budget_wait_row(
        isolated_db, task.id)["budget_wait_scope"] == "github-default"
    assert isolated_db.clear_pipeline_github_budget_waiter(
        task_id=task.id,
        task_started_at=task.started_at)
    assert _budget_wait_row(isolated_db, task.id) == {
        "budget_wait_scope": None, "budget_wait_started_at": None,
    }


@pytest.mark.parametrize(("with_costs", "retain_budget"), [
    (False, True),
    (True, False),
])
def test_success_without_reservation_clears_aged_waiter(
        isolated_db, monkeypatch, with_costs, retain_budget):
    profile = (_profile_with_costs(core=100)
               if with_costs else _profile())
    profile["github_budget"]["starvation_timeout_seconds"] = 600
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    pipeline_insights.release_execution_admission()
    task = _running_task(isolated_db, "Example - REVIEW")
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    assert isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=task.id, task_started_at=task.started_at,
        expected_revision=revision, now=time.time() - 601)["armed"]

    route = pipeline_insights.execution_route(
        task, task.prompt, retain_budget=retain_budget)

    assert route["action"] == "prompt"
    assert _budget_wait_row(isolated_db, task.id) == {
        "budget_wait_scope": None, "budget_wait_started_at": None,
    }
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0
    pipeline_insights.release_execution_admission()


def test_unmatched_route_clears_stale_waiter_from_renamed_profile(
        isolated_db, monkeypatch):
    task = _running_task(isolated_db, "Renamed pipeline series")
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    assert isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=task.id, task_started_at=task.started_at,
        expected_revision=revision, now=time.time() - 601)["armed"]
    monkeypatch.setattr(pipeline_insights, "_matching_queue", lambda _task: None)

    route = pipeline_insights.execution_route(task, task.prompt)

    assert route == {
        "action": "prompt", "mode": "skill", "prompt": task.prompt,
    }
    assert _budget_wait_row(isolated_db, task.id) == {
        "budget_wait_scope": None, "budget_wait_started_at": None,
    }


@pytest.mark.parametrize("case", [
    "policy_none", "invalid_config", "acquire_error", "lease_unavailable",
])
def test_early_non_handoff_paths_clear_stale_waiter(
        isolated_db, monkeypatch, case):
    profile = _profile()
    profile["github_budget"]["starvation_timeout_seconds"] = 600
    if case == "policy_none":
        profile.pop("github_budget")
    elif case == "invalid_config":
        profile["github_budget"]["starvation_timeout_seconds"] = True
    elif case == "acquire_error":
        monkeypatch.setattr(
            isolated_db, "acquire_pipeline_scan_lease",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                sqlite3.OperationalError("database is locked")))
    else:
        monkeypatch.setattr(
            isolated_db, "acquire_pipeline_scan_lease",
            lambda *_args, **_kwargs: {
                "acquired": False, "state": "unavailable",
                "status_revision": 0,
            })
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    task = _running_task(isolated_db, "Example - REVIEW")
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    assert isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=task.id, task_started_at=task.started_at,
        expected_revision=revision, now=time.time() - 601)["armed"]

    route = pipeline_insights.execution_route(task, task.prompt)

    assert route["action"] == ("prompt" if case == "policy_none" else "defer")
    assert _budget_wait_row(isolated_db, task.id) == {
        "budget_wait_scope": None, "budget_wait_started_at": None,
    }


def test_budget_wait_timestamp_survives_rearm_and_crash_recovery_but_not_edit(
        isolated_db):
    task = _running_task(isolated_db, "Example - FIX")
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    assert isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=task.id, task_started_at=task.started_at,
        expected_revision=revision, now=1000)["armed"]
    assert isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=task.id, task_started_at=task.started_at,
        expected_revision=revision, now=1200)["armed"]
    expected_timestamp = datetime.fromtimestamp(
        1000, timezone.utc).isoformat()
    assert _budget_wait_row(isolated_db, task.id) == {
        "budget_wait_scope": "github-default",
        "budget_wait_started_at": expected_timestamp,
    }

    assert isolated_db.recover_running_attempt(task.id, task.started_at)
    assert _budget_wait_row(isolated_db, task.id) == {
        "budget_wait_scope": "github-default",
        "budget_wait_started_at": expected_timestamp,
    }
    edited_after = datetime.now(timezone.utc)
    assert isolated_db.update_task_fields(task.id, {"priority": 4})
    edited = _budget_wait_row(isolated_db, task.id)
    assert edited["budget_wait_scope"] == "github-default"
    restarted_at = datetime.fromisoformat(edited["budget_wait_started_at"])
    assert edited_after <= restarted_at <= datetime.now(timezone.utc)


@pytest.mark.parametrize("editor", ["task_priority", "series_priority"])
def test_all_priority_edit_paths_restart_budget_wait_age(
        isolated_db, editor):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - FIX", recurrence="4h", priority=3))
    task = isolated_db.get_next_runnable()
    assert task.id == created.id
    _arm_and_defer_budget_waiter(
        isolated_db, task, wait_started_at=1000,
        defer_until=datetime.now(timezone.utc) + timedelta(minutes=5))
    edited_after = datetime.now(timezone.utc)

    if editor == "task_priority":
        assert isolated_db.update_priority(task.id, 4)
    else:
        assert isolated_db.update_series(task.series_id, {"priority": 4})

    edited = _budget_wait_row(isolated_db, task.id)
    assert edited["budget_wait_scope"] == "github-default"
    restarted_at = datetime.fromisoformat(edited["budget_wait_started_at"])
    assert edited_after <= restarted_at <= datetime.now(timezone.utc)


def test_budget_waiter_fairness_migrates_legacy_database(
        tmp_path, monkeypatch):
    db_path = tmp_path / "legacy-promptpilot.db"
    monkeypatch.setattr(database, "DB_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", db_path)
    legacy_schema = database.SCHEMA.replace(
        "    budget_wait_started_at TEXT,\n", "")
    assert legacy_schema != database.SCHEMA
    with sqlite3.connect(db_path) as conn:
        conn.executescript(legacy_schema)
        conn.execute(
            """INSERT INTO tasks
               (prompt, status, priority, created_at, budget_wait_scope)
               VALUES (?, 'pending', 3, ?, ?)""",
            ("legacy waiter", datetime.now(timezone.utc).isoformat(),
             "github-default"),
        )

    database.init_db()
    database.init_db()

    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(tasks)").fetchall()}
        indexes = {row[1] for row in conn.execute(
            "PRAGMA index_list(tasks)").fetchall()}
        migrated = conn.execute(
            """SELECT budget_wait_scope, budget_wait_started_at
               FROM tasks WHERE prompt = 'legacy waiter'""").fetchone()
        marker = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?",
            (database.PIPELINE_BUDGET_WAITER_FAIRNESS_SCHEMA_VERSION,),
        ).fetchone()
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]

    assert "budget_wait_started_at" in columns
    assert "idx_tasks_budget_wait_fairness" in indexes
    assert migrated[0] == "github-default"
    migrated_at = datetime.fromisoformat(migrated[1])
    assert migrated_at.tzinfo is not None
    assert marker == (1,)
    assert integrity == "ok"


def test_stale_prune_yields_to_woken_higher_priority_waiter(isolated_db):
    owner = _running_task(isolated_db, "Crashed budget owner")
    reserved = _reserve(
        isolated_db, owner, "stale-owner", core=500, remaining=1000)
    assert reserved["allowed"] is True
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    assert isolated_db.defer_task(
        waiter.id, datetime.now(timezone.utc) + timedelta(minutes=7),
        "waiting for stale owner", budget_wait_scope="github-default",
        budget_wait_revision=reserved["revision"],
        expected_started_at=waiter.started_at) is True
    low_created = isolated_db.create_task(TaskCreate(
        prompt="Example - TAIL", recurrence="4h", priority=5))
    low = isolated_db.get_next_runnable()
    assert low is not None and low.id == low_created.id

    # Simulate terminal state committed before explicit reservation cleanup.
    assert isolated_db.mark_completed(
        owner.id, "done", expected_started_at=owner.started_at) is True
    denied = _reserve(
        isolated_db, low, "lower-priority", core=200, remaining=1000)

    assert denied["allowed"] is False
    assert denied["state"] == "priority_waiter"
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0
    woken = isolated_db.get_task(waiter.id)
    assert woken.scheduled_at <= datetime.now(timezone.utc)
    assert woken.next_run_at is None


def test_execution_route_yields_when_initial_scan_wakes_priority_waiter(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("lower-priority task reached project preflight")))

    owner = _running_task(isolated_db, "Crashed budget owner")
    reserved = _reserve(
        isolated_db, owner, "scan-stale-owner", core=500, remaining=1000)
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    assert isolated_db.defer_task(
        waiter.id, datetime.now(timezone.utc) + timedelta(minutes=7),
        "waiting for stale owner", budget_wait_scope="github-default",
        budget_wait_revision=reserved["revision"],
        expected_started_at=waiter.started_at) is True
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=5))
    lower = isolated_db.get_next_runnable()
    assert isolated_db.mark_completed(
        owner.id, "done", expected_started_at=owner.started_at) is True

    route = pipeline_insights.execution_route(
        lower, lower.prompt, retain_budget=True)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "retry"
    assert route["github_budget"]["state"] == "priority_waiter"
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0
    woken = isolated_db.get_task(waiter.id)
    assert woken.scheduled_at <= datetime.now(timezone.utc)
    assert woken.next_run_at is None


def test_execution_route_skips_preflight_for_existing_priority_waiter(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("lower-priority task reached project preflight")))

    owner = _running_task(isolated_db, "Budget owner")
    reserved = _reserve(
        isolated_db, owner, "live-owner", core=200, remaining=1000)
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    assert isolated_db.defer_task(
        waiter.id, datetime.now(timezone.utc) + timedelta(minutes=7),
        "waiting for live owner", budget_wait_scope="github-default",
        budget_wait_revision=reserved["revision"],
        expected_started_at=waiter.started_at) is True
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=5))
    lower = isolated_db.get_next_runnable()

    route = pipeline_insights.execution_route(
        lower, lower.prompt, retain_budget=True)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "retry"
    assert route["github_budget"]["state"] == "priority_waiter"
    ledger = isolated_db.pipeline_github_budget_reservations(
        "github-default")
    assert ledger["count"] == 1
    assert ledger["items"][0]["token"] == "live-owner"


def test_final_reserve_cas_retries_when_release_happens_during_preflight(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available", lambda *_args: (True, ""))

    owner = _running_task(isolated_db, "Budget owner")
    reserved = _reserve(
        isolated_db, owner, "preflight-owner", core=200, remaining=1000)
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=5))
    lower = isolated_db.get_next_runnable()

    def release_during_preflight(*_args, **_kwargs):
        assert isolated_db.defer_task(
            waiter.id, datetime.now(timezone.utc) + timedelta(minutes=7),
            "waiting for owner", budget_wait_scope="github-default",
            budget_wait_revision=reserved["revision"],
            expected_started_at=waiter.started_at) is True
        assert isolated_db.release_pipeline_github_budget(
            "github-default", token="preflight-owner", task_id=owner.id,
            task_started_at=owner.started_at) is True
        return {"action": "fallback", "reason": "full review required"}

    monkeypatch.setattr(
        pipeline_insights, "_tool_preflight", release_during_preflight)

    route = pipeline_insights.execution_route(
        lower, lower.prompt, retain_budget=True)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "retry"
    assert route["github_budget"]["state"] == "ledger_changed"
    assert isolated_db.pipeline_github_budget_reservations(
        "github-default")["count"] == 0
    woken = isolated_db.get_task(waiter.id)
    assert woken.scheduled_at <= datetime.now(timezone.utc)
    assert woken.next_run_at is None


def test_ledger_changed_retry_preserves_handoff_until_reservation(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available", lambda *_args: (True, ""))

    owner = _running_task(isolated_db, "Budget owner")
    reserved = _reserve(
        isolated_db, owner, "cas-handoff-owner", core=200, remaining=1000)
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    armed = isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=waiter.id,
        task_started_at=waiter.started_at,
        expected_revision=reserved["revision"])
    assert armed["armed"] is True
    low_created = isolated_db.create_task(TaskCreate(
        prompt="Example - TAIL", recurrence="4h", priority=5))
    low = isolated_db.get_next_runnable()
    assert low is not None and low.id == low_created.id

    def release_during_preflight(*_args, **_kwargs):
        assert isolated_db.release_pipeline_github_budget(
            "github-default", token="cas-handoff-owner", task_id=owner.id,
            task_started_at=owner.started_at) is True
        return {"action": "fallback", "reason": "full review required"}

    monkeypatch.setattr(
        pipeline_insights, "_tool_preflight", release_during_preflight)

    route = pipeline_insights.execution_route(
        waiter, waiter.prompt, retain_budget=True)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "retry"
    assert route["github_budget"]["state"] == "ledger_changed"
    assert route["budget_wait_scope"] == "github-default"
    assert type(route["budget_wait_revision"]) is int
    assert isolated_db.defer_task(
        waiter.id, datetime.fromisoformat(route["defer_until"]),
        route["reason"], budget_wait_scope=route["budget_wait_scope"],
        budget_wait_revision=route["budget_wait_revision"],
        expected_started_at=waiter.started_at) is True

    denied = _reserve(
        isolated_db, low, "lower-after-cas-retry",
        core=200, remaining=1000)
    assert denied["allowed"] is False
    assert denied["state"] == "priority_waiter"


def test_priority_waiter_retry_preserves_order_behind_higher_waiter(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("priority waiter reached project preflight")))

    isolated_db.create_task(TaskCreate(
        prompt="Example - MERGE", recurrence="4h", priority=1))
    first = isolated_db.get_next_runnable()
    revision = isolated_db.pipeline_github_budget_reservations(
        "github-default")["revision"]
    assert isolated_db.defer_task(
        first.id, datetime.now(timezone.utc) + timedelta(minutes=7),
        "first waiter", budget_wait_scope="github-default",
        budget_wait_revision=revision,
        expected_started_at=first.started_at) is True
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    second = isolated_db.get_next_runnable()

    route = pipeline_insights.execution_route(
        second, second.prompt, retain_budget=True)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "retry"
    assert route["github_budget"]["state"] == "priority_waiter"
    assert route["budget_wait_scope"] == "github-default"
    assert isolated_db.defer_task(
        second.id, datetime.fromisoformat(route["defer_until"]),
        route["reason"], budget_wait_scope=route["budget_wait_scope"],
        budget_wait_revision=route["budget_wait_revision"],
        expected_started_at=second.started_at) is True
    assert isolated_db.cancel_task(first.id) is True

    isolated_db.create_task(TaskCreate(
        prompt="Example - FIX", recurrence="4h", priority=3))
    third = isolated_db.get_next_runnable()
    denied = _reserve(
        isolated_db, third, "third-behind-second", core=200, remaining=1000)
    assert denied["allowed"] is False
    assert denied["state"] == "priority_waiter"


def test_scan_lease_busy_retry_preserves_existing_priority_handoff(
        isolated_db, monkeypatch):
    execution = {"mode": "auto", "command": ["pipeline-tool"]}
    profile = _profile_with_costs(execution=execution, core=200)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1000))
    monkeypatch.setattr(
        pipeline_insights, "_tool_available",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("lower-priority task reached project preflight")))

    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    armed = isolated_db.arm_pipeline_github_budget_waiter(
        "github-default", task_id=waiter.id,
        task_started_at=waiter.started_at)
    assert armed["armed"] is True
    isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=5))
    lower = isolated_db.get_next_runnable()

    held = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "lower-held-scan", 30)
    assert held["acquired"] is True

    route = pipeline_insights.execution_route(
        waiter, waiter.prompt, retain_budget=True)

    assert route["action"] == "defer"
    assert route["defer_policy"] == "retry"
    assert route["github_budget"]["state"] == "scan_in_progress"
    assert route["budget_wait_scope"] == "github-default"
    assert isolated_db.defer_task(
        waiter.id, datetime.fromisoformat(route["defer_until"]),
        route["reason"], budget_wait_scope=route["budget_wait_scope"],
        budget_wait_revision=route["budget_wait_revision"],
        expected_started_at=waiter.started_at) is True
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "lower-held-scan") is True

    lower_route = pipeline_insights.execution_route(
        lower, lower.prompt, retain_budget=True)
    assert lower_route["action"] == "defer"
    assert lower_route["github_budget"]["state"] == "priority_waiter"


def test_safe_corrupt_ledger_recovery_advances_revision_and_wakes_waiter(
        isolated_db):
    owner = _running_task(isolated_db, "Budget owner")
    reserved = _reserve(
        isolated_db, owner, "corrupt-owner", core=200, remaining=1000)
    waiter = _running_task(isolated_db, "Example - REVIEW")
    target = datetime.now(timezone.utc) + timedelta(minutes=7)
    assert isolated_db.defer_task(
        waiter.id, target, "waiting for owner",
        budget_wait_scope="github-default",
        budget_wait_revision=reserved["revision"],
        expected_started_at=waiter.started_at) is True
    assert isolated_db.mark_completed(
        owner.id, "done", expected_started_at=owner.started_at) is True
    with isolated_db._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (isolated_db._pipeline_github_budget_reservation_key(
                "github-default"), "not-json"),
        )

    ledger = isolated_db.pipeline_github_budget_reservations(
        "github-default")

    assert ledger["count"] == 0
    assert ledger["revision"] == reserved["revision"] + 1
    woken = isolated_db.get_task(waiter.id)
    assert woken.scheduled_at <= datetime.now(timezone.utc)
    assert woken.next_run_at is None


def test_live_rate_reset_deadline_is_not_woken_by_reservation_release(
        isolated_db):
    owner = _running_task(isolated_db, "Budget owner")
    assert _reserve(
        isolated_db, owner, "hard-deadline-owner", core=200,
        remaining=1000)["allowed"] is True
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h", priority=2))
    waiter = isolated_db.get_next_runnable()
    target = datetime.now(timezone.utc) + timedelta(minutes=7)
    assert isolated_db.defer_task(
        waiter.id, target, "live rate limit", hard_not_before=True,
        expected_started_at=waiter.started_at) is True

    assert isolated_db.release_pipeline_github_budget(
        "github-default", token="hard-deadline-owner", task_id=owner.id,
        task_started_at=owner.started_at) is True

    deferred = isolated_db.get_task(created.id)
    assert deferred.scheduled_at == target
    assert deferred.next_run_at == target


def test_worker_low_budget_stays_deferred_when_status_database_is_locked(
        isolated_db, monkeypatch):
    created = isolated_db.create_task(TaskCreate(
        prompt="Example - REVIEW", recurrence="4h"))
    task = isolated_db.get_next_runnable()
    profile = _profile()
    reset = int(time.time()) + 120
    monkeypatch.setattr(pipeline_insights, "dispatch_gate", lambda _task: None)
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1, reset=reset))
    monkeypatch.setattr(
        isolated_db, "publish_pipeline_refresh_status",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")))
    monkeypatch.setattr(
        worker, "load_providers",
        lambda: (_ for _ in ()).throw(
            AssertionError("deferred task loaded a provider")))

    worker._execute_task_inner(task)

    deferred = isolated_db.get_task(created.id)
    assert deferred.status.value == "pending"
    assert deferred.scheduled_at == datetime.fromtimestamp(
        reset + 17, timezone.utc)
    assert "GitHub" in deferred.error


def test_past_exact_defer_is_clamped_instead_of_becoming_human_block():
    before = datetime.now(timezone.utc)

    deferred = worker._pipeline_defer_time({
        "defer_until": (before - timedelta(seconds=10)).isoformat(),
    })

    assert deferred is not None
    assert deferred > before


def test_productive_completion_skips_refresh_and_wake_at_low_budget(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("completion crossed the low-budget barrier")

    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)
    monkeypatch.setattr(pipeline_insights, "_wake_ready_queues", forbidden)
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    assert pipeline_insights.after_task_completed(task, "ГОТОВО") == []
    assert isolated_db.list_pipeline_snapshots("example") == []


def test_sampler_does_not_wake_from_budget_blocked_cache(
        isolated_db, monkeypatch):
    profile = {**_profile(), "always_sample": True}
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: _limits(core=1))
    monkeypatch.setattr(
        pipeline_insights, "_wake_ready_queues",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("sampler woke from blocked cache")))

    outcome = pipeline_insights.sample_active_profiles([])

    assert outcome == {"example": "deferred: low"}
    cached = pipeline_insights.read_cached("example", [])
    assert cached["cache"]["refresh_blocked"] == "low"
    assert "GitHub scan отложен:" in bot._pipeline_text(cached)
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(reply_text=AsyncMock(return_value=status))
    asyncio.run(bot._send_pipeline_insights(message, "example"))
    rendered = status.edit_text.await_args.args[0]
    assert "GitHub scan отложен:" in rendered
    assert cached["cache"]["refresh_deferred_until"] in rendered


def test_successful_refresh_clears_persisted_budget_denial(
        isolated_db, monkeypatch):
    profile = _profile()
    current_limits = {"value": _limits(core=1)}
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: current_limits["value"])
    monkeypatch.setattr(
        pipeline_insights, "_run_profile_health_check",
        lambda _profile: {"state": "green", "findings": [],
                          "review_candidates": []})
    monkeypatch.setattr(pipeline_insights, "_github_search", lambda *_args: {
        "count": 3, "items": [], "membership_complete": False,
    })

    denied = pipeline_insights.analyze("example", [], use_cache=False)
    assert denied["cache"]["refresh_blocked"] == "low"
    assert pipeline_insights.read_cached(
        "example", [])["cache"]["refresh_blocked"] == "low"

    current_limits["value"] = _limits()
    refreshed = pipeline_insights.analyze("example", [], use_cache=False)
    cached = pipeline_insights.read_cached("example", [])

    assert refreshed["cache"].get("refresh_blocked") is None
    assert cached["cache"].get("refresh_blocked") is None
    assert cached["backlog_total"] == 3
    status = isolated_db.get_pipeline_refresh_status("example")
    assert status is not None
    assert status["status"] is None


def test_disabling_opt_in_hides_persisted_budget_overlay(
        isolated_db, monkeypatch):
    current = {"profile": _profile()}
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": current["profile"]})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits(core=1))

    denied = pipeline_insights.analyze("example", [], use_cache=False)
    assert denied["cache"]["refresh_blocked"] == "low"
    current["profile"] = {**current["profile"], "github_budget": False}

    cached = pipeline_insights.read_cached("example", [])

    assert cached["cache"].get("refresh_blocked") is None


def test_sqlite_scan_lease_serializes_concurrent_connections(isolated_db):
    barrier = threading.Barrier(12)

    def acquire(index):
        barrier.wait()
        return index, isolated_db.acquire_pipeline_scan_lease(
            "github-default", f"owner-{index}", 60)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(acquire, range(12)))

    winners = [(index, result) for index, result in results
               if result["acquired"]]
    assert len(winners) == 1
    winner = winners[0][0]
    assert all(result["state"] == "busy" for index, result in results
               if index != winner)
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", f"owner-{winner}") is True


def test_scan_lease_retries_transient_sqlite_failure_and_recovers(
        monkeypatch):
    lease = pipeline_insights._GitHubScanLease("github-default", "owner", 30)
    calls = []

    def renew(*_args):
        calls.append(len(calls) + 1)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")
        return time.time() + 30

    monkeypatch.setattr(
        pipeline_insights, "_GITHUB_SCAN_LEASE_RENEW_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(
        pipeline_insights.db, "renew_pipeline_scan_lease", renew)

    lease.ensure_owned(renew=True)

    assert calls == [1, 2, 3]
    assert lease.lost is False
    assert lease.unavailable is False
    assert lease.expires_at > time.time()


def test_scan_lease_does_not_repeat_after_retry_deadline(monkeypatch):
    lease = pipeline_insights._GitHubScanLease("github-default", "owner", 30)
    calls = []
    monotonic = iter([100.0, 102.0])

    def renew(*_args):
        calls.append("renew")
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        pipeline_insights.time, "monotonic", lambda: next(monotonic))
    monkeypatch.setattr(
        pipeline_insights.db, "renew_pipeline_scan_lease", renew)

    with pytest.raises(pipeline_insights._GitHubScanLeaseUnavailable):
        lease.ensure_owned(renew=True)

    assert calls == ["renew"]
    assert lease.lost is False


def test_scan_lease_foreground_does_not_wait_indefinitely_for_heartbeat(
        monkeypatch):
    lease = pipeline_insights._GitHubScanLease("github-default", "owner", 30)
    assert lease._renew_lock.acquire(blocking=False)
    monkeypatch.setattr(
        pipeline_insights,
        "_GITHUB_SCAN_LEASE_RENEW_LOCK_TIMEOUT_SECONDS", 0)
    try:
        with pytest.raises(
                pipeline_insights._GitHubScanLeaseUnavailable,
                match="не завершилась вовремя"):
            lease.ensure_owned(renew=True)
    finally:
        lease._renew_lock.release()

    assert lease.lost is False
    assert lease.unavailable is True


def test_scan_lease_transient_failure_is_fail_closed_but_not_sticky(
        monkeypatch):
    lease = pipeline_insights._GitHubScanLease("github-default", "owner", 30)
    monkeypatch.setattr(
        pipeline_insights, "_GITHUB_SCAN_LEASE_RENEW_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(
        pipeline_insights.db, "renew_pipeline_scan_lease",
        lambda *_args: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")))

    with pytest.raises(
            pipeline_insights._GitHubScanLeaseUnavailable,
            match="временно недоступна"):
        lease.ensure_owned(renew=True)

    assert lease.lost is False
    assert lease.unavailable is True
    with pytest.raises(pipeline_insights._GitHubScanLeaseUnavailable):
        lease.ensure_owned()

    monkeypatch.setattr(
        pipeline_insights.db, "renew_pipeline_scan_lease",
        lambda *_args: time.time() + 30)
    lease.ensure_owned(renew=True)

    assert lease.lost is False
    assert lease.unavailable is False


def test_scan_lease_none_is_a_sticky_fenced_loss(monkeypatch):
    lease = pipeline_insights._GitHubScanLease("github-default", "owner", 30)
    calls = []
    monkeypatch.setattr(
        pipeline_insights.db, "renew_pipeline_scan_lease",
        lambda *_args: calls.append("renew"))

    with pytest.raises(pipeline_insights._GitHubScanLeaseLost):
        lease.ensure_owned(renew=True)

    assert lease.lost is True
    assert lease.unavailable is False
    monkeypatch.setattr(
        pipeline_insights.db, "renew_pipeline_scan_lease",
        lambda *_args: time.time() + 30)
    with pytest.raises(pipeline_insights._GitHubScanLeaseLost):
        lease.ensure_owned(renew=True)
    assert calls == ["renew"]


def test_transient_lease_becomes_sticky_loss_after_successor_takes_over(
        isolated_db, monkeypatch):
    acquired = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "old-owner", 30)
    assert acquired["acquired"] is True
    lease = pipeline_insights._GitHubScanLease(
        "github-default", "old-owner", 30)
    lease.expires_at = acquired["expires_at"]
    real_renew = isolated_db.renew_pipeline_scan_lease
    monkeypatch.setattr(
        pipeline_insights, "_GITHUB_SCAN_LEASE_RENEW_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(
        isolated_db, "renew_pipeline_scan_lease",
        lambda *_args: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")))

    with pytest.raises(pipeline_insights._GitHubScanLeaseUnavailable):
        lease.ensure_owned(renew=True)
    successor = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "new-owner", 30, now=time.time() + 31)
    assert successor["acquired"] is True
    monkeypatch.setattr(
        isolated_db, "renew_pipeline_scan_lease", real_renew)

    with pytest.raises(pipeline_insights._GitHubScanLeaseLost):
        lease.ensure_owned(renew=True)

    assert lease.lost is True
    assert lease.unavailable is False
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "old-owner") is False
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "new-owner") is True


def test_scan_admission_reports_transient_lease_unavailable(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_GITHUB_SCAN_LEASE_RENEW_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    monkeypatch.setattr(
        pipeline_insights.db, "renew_pipeline_scan_lease",
        lambda *_args: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")))

    with pipeline_insights._github_scan_admission(
            profile, "test", profile_id="example",
            budget_route="insights") as admission:
        assert admission["allowed"] is False
        assert admission["state"] == "lease_unavailable"
        assert admission["_lease"].lost is False
        assert admission["_lease"].unavailable is True


def test_sqlite_scan_lease_is_visible_to_another_process(isolated_db):
    acquired = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "parent", 60)
    assert acquired["acquired"] is True
    script = (
        "import json; from promptpilot import db; db.init_db(); "
        "print(json.dumps(db.acquire_pipeline_scan_lease("
        "'github-default','child',60)))"
    )
    env = os.environ.copy()
    env["PP_DATA_DIR"] = str(isolated_db.DB_DIR)
    try:
        child = subprocess.run(
            [sys.executable, "-c", script], cwd=os.getcwd(), env=env,
            capture_output=True, text=True, check=True,
            encoding="utf-8", errors="strict", timeout=30,
        )
        assert json.loads(child.stdout)["state"] == "busy"
    finally:
        isolated_db.release_pipeline_scan_lease(
            "github-default", "parent")


def test_stale_or_corrupt_scan_lease_is_recovered_and_old_owner_is_fenced(
        isolated_db):
    first = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "old", 10, now=100)
    assert first["acquired"] is True
    assert isolated_db.acquire_pipeline_scan_lease(
        "github-default", "new", 10, now=105)["state"] == "busy"
    assert isolated_db.renew_pipeline_scan_lease(
        "github-default", "old", 10, now=111) is None
    assert isolated_db.acquire_pipeline_scan_lease(
        "github-default", "new", 10, now=111)["acquired"] is True
    assert isolated_db.renew_pipeline_scan_lease(
        "github-default", "old", 10, now=112) is None
    assert isolated_db.set_setting_if_newer_revision(
        "result", "value", revision_key="revision", revision=1,
        guard_key="epoch", expected_guard="0", guard_default="0",
        lease_guard={"scope": "github-default", "token": "old"},
    ) is False
    assert isolated_db.add_pipeline_snapshot(
        "example", "owner/example", {"queues": {}},
        lease_guard={"scope": "github-default", "token": "old"},
    ) is None
    assert isolated_db.list_pipeline_snapshots("example") == []
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "old") is False
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "new") is True

    isolated_db.set_setting(
        isolated_db._pipeline_scan_lease_key("github-default"), "not-json")
    recovered = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "recovered", 10, now=200)
    assert recovered["acquired"] is True
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "recovered") is True
    with pytest.raises(ValueError, match="ttl"):
        isolated_db.acquire_pipeline_scan_lease(
            "github-default", "infinite", float("inf"))


@pytest.mark.parametrize("corrupt_token", [None, {}, "", "x" * 257])
def test_corrupt_persisted_lease_token_is_recovered_immediately(
        isolated_db, corrupt_token):
    isolated_db.set_setting(
        isolated_db._pipeline_scan_lease_key("github-default"),
        json.dumps({
            "version": 1, "token": corrupt_token,
            "expires_at": time.time() + 60,
        }),
    )

    recovered = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "valid-owner", 30)

    assert recovered["acquired"] is True
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "valid-owner") is True


@pytest.mark.parametrize("invalid_token", [None, {}, "", "x" * 257])
def test_new_lease_token_must_be_bounded_string(isolated_db, invalid_token):
    with pytest.raises(ValueError, match="token"):
        isolated_db.acquire_pipeline_scan_lease(
            "github-default", invalid_token, 30)
    assert isolated_db.renew_pipeline_scan_lease(
        "github-default", invalid_token, 30) is None
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", invalid_token) is False


def test_refresh_status_tombstone_wins_over_delayed_older_denial(isolated_db):
    blocked = {
        "refresh_blocked": "scan_in_progress",
        "refresh_blocked_reason": "busy",
        "refresh_deferred_until": (
            datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
    }
    assert isolated_db.publish_pipeline_refresh_status(
        "example", "owner/example", blocked) is True
    blocked_revision = isolated_db.get_pipeline_refresh_status(
        "example")["revision"]
    assert isolated_db.publish_pipeline_refresh_status(
        "example", "owner/example", None) is True

    assert isolated_db.publish_pipeline_refresh_status(
        "example", "owner/example", blocked,
        revision=blocked_revision) is False
    assert isolated_db.get_pipeline_refresh_status("example")["status"] is None


def test_lease_release_linearizes_status_clear_before_next_owner(isolated_db):
    isolated_db.acquire_pipeline_scan_lease(
        "github-default", "owner", 30)
    contender = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "contender", 30)
    assert contender["state"] == "busy"

    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "owner", refresh_status={
            "profile_id": "example", "repository": "owner/example",
            "status": None,
        }) is True
    blocked = {
        "refresh_blocked": "scan_in_progress",
        "refresh_blocked_reason": "busy",
        "refresh_deferred_until": (
            datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
    }
    assert isolated_db.publish_pipeline_refresh_status(
        "example", "owner/example", blocked,
        revision=contender["status_revision"]) is False
    assert isolated_db.get_pipeline_refresh_status("example")["status"] is None

    successor = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "successor", 30)
    assert isolated_db.publish_pipeline_refresh_status(
        "example", "owner/example", blocked,
        revision=successor["status_revision"],
        lease_guard={"scope": "github-default", "token": "successor"},
    ) is True
    assert isolated_db.get_pipeline_refresh_status(
        "example")["status"]["refresh_blocked"] == "scan_in_progress"
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "successor") is True


def test_refresh_revision_order_ignores_frozen_wall_clock(
        isolated_db, monkeypatch):
    monkeypatch.setattr(isolated_db.time, "time", lambda: 1000.0)
    monkeypatch.setattr(isolated_db.time, "time_ns", lambda: 7)
    owner = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "owner", 30)
    contender = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "contender", 30)
    assert owner["status_revision"] < contender["status_revision"]

    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "owner", refresh_status={
            "profile_id": "example", "repository": "owner/example",
            "status": None,
        }) is True
    cleared = isolated_db.get_pipeline_refresh_status("example")
    assert cleared["revision"] > contender["status_revision"]


def test_refresh_revision_order_survives_wall_clock_rollback(
        isolated_db, monkeypatch):
    clock = {"value": 1000.0}
    monkeypatch.setattr(
        isolated_db.time, "time", lambda: clock["value"])
    monkeypatch.setattr(
        isolated_db.time, "time_ns", lambda: int(clock["value"] * 10**9))
    owner = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "owner", 30)
    clock["value"] = 1001.0
    contender = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "contender", 30)
    clock["value"] = 10.0

    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "owner", refresh_status={
            "profile_id": "example", "repository": "owner/example",
            "status": None,
        }) is True
    successor = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "successor", 30)

    assert owner["status_revision"] < contender["status_revision"]
    assert contender["status_revision"] < \
        isolated_db.get_pipeline_refresh_status("example")["revision"]
    assert isolated_db.get_pipeline_refresh_status(
        "example")["revision"] < successor["status_revision"]
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "successor") is True


@pytest.mark.parametrize("route, blocked", [
    ("skill", False), ("tool_preflight", False), ("tool", False),
    ("fallback_targeted", False), ("insights", True), (None, True),
])
def test_execution_denial_cannot_poison_fresh_snapshot(isolated_db, monkeypatch, route, blocked):
    profile = _profile_with_costs()
    profile["queues"][0]["dispatch_gate"] = {
        "backpressure": {"max_active": 1, "active_fields": ["merge_candidates"],
                         "candidate_field": "fix_candidates"}}
    data = {"cache": {"complete": True, "stale": False}, "queues": [],
            "diagnostics": {"merge_candidates": [{"number": 123, "head": "abc"}],
                            "fix_candidates": []}}
    monkeypatch.setattr(isolated_db, "get_pipeline_refresh_status", lambda *_: {
        "repository": profile["repository"], "status": {
            "refresh_blocked": "budget_in_flight",
            "refresh_blocked_reason": "TAIL budget denied",
            "refresh_deferred_until": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
            "github_budget": {"budget_route": route}}})
    result = pipeline_insights._with_persisted_refresh_status(data, "example", profile)
    assert bool(result["cache"].get("refresh_blocked")) is blocked
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(isolated_db, "list_series", lambda: [])
    monkeypatch.setattr(pipeline_insights, "read_cached", lambda *_: result)
    decision = pipeline_insights.dispatch_gate(SimpleNamespace(
        series_id=1, series_title="Example - REVIEW", prompt="Example - REVIEW"))
    assert decision["action"] == "defer"
    if blocked:
        assert "свежий полный снимок недоступен" in decision["reason"]
    else:
        assert "активных PR 1" in decision["reason"]
        assert "сначала завершить" in decision["reason"]


def test_essential_sampler_reuses_fresh_snapshot(isolated_db, monkeypatch):
    profile = _profile_with_costs()
    profile["github_budget"]["essential_snapshot_headroom"] = True
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights, "_profile_active", lambda *_: True)
    monkeypatch.setattr(pipeline_insights, "read_cached", lambda *_: {
        "cache": {"complete": True, "stale": False}})
    monkeypatch.setattr(pipeline_insights, "_wake_ready_queues", lambda *_: [])
    def forbidden(*args, **kwargs):
        raise AssertionError("periodic sampler requested a redundant GitHub scan")
    monkeypatch.setattr(pipeline_insights, "analyze", forbidden)
    assert pipeline_insights.sample_active_profiles([]) == {"example": "ok"}


def test_dispatch_gate_ignores_last_good_while_refresh_is_blocked(monkeypatch):
    profile = _profile()
    profile["queues"][0]["dispatch_gate"] = {"skip_when_empty": True}
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pipeline_insights.db, "list_series", lambda: [])
    monkeypatch.setattr(
        pipeline_insights, "read_cached", lambda *_args, **_kwargs: {
            "cache": {"complete": True, "stale": False,
                      "refresh_blocked": "low"},
            "queues": [{"id": "review", "title": "Review", "backlog": 0}],
            "diagnostics": {},
        })
    task = SimpleNamespace(
        series_id=1, series_title="Example - REVIEW",
        prompt="Example - REVIEW")

    assert pipeline_insights.dispatch_gate(task) is None


def test_pause_during_scan_releases_lease(isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())

    def pause_during_health(_profile):
        isolated_db.set_setting("worker_paused", "1")
        return {"state": "green", "findings": [], "review_candidates": []}

    monkeypatch.setattr(
        pipeline_insights, "_run_profile_health_check", pause_during_health)
    monkeypatch.setattr(
        pipeline_insights, "_github_search",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("paused scan continued to GitHub search")))

    try:
        result = pipeline_insights.analyze("example", [], use_cache=False)
        assert result["cache"]["refresh_blocked"] == "worker_paused"
        acquired = isolated_db.acquire_pipeline_scan_lease(
            "github-default", "after-pause", 30)
        assert acquired["acquired"] is True
        assert isolated_db.release_pipeline_scan_lease(
            "github-default", "after-pause") is True
    finally:
        isolated_db.set_setting("worker_paused", "0")


def test_malformed_rate_limit_response_is_treated_as_unavailable(monkeypatch):
    monkeypatch.setattr(pipeline_insights, "_gh_api_json", lambda *_args: {
        "resources": {
            "core": {"limit": 5000, "used": 1, "remaining": 4999,
                     "reset": "not-an-epoch"},
            "search": {"limit": 30, "used": 0, "remaining": 30,
                       "reset": 2000},
            "graphql": {"limit": 5000, "used": 0, "remaining": 5000,
                        "reset": 2000},
        },
    })

    with pytest.raises(
            pipeline_insights._GitHubRateLimitUnavailable,
            match="GitHub REST core rate limit response is invalid"):
        pipeline_insights._github_rate_limits()


def test_graphql_rate_limit_errors_fail_closed_without_leaking_response(
        monkeypatch):
    secret = "ghp_not-for-diagnostics"

    def fake_api(args, _input_value=None):
        if args == ["rate_limit"]:
            return {
                "resources": {
                    "core": {"limit": 5000, "used": 1,
                             "remaining": 4999, "reset": 2000},
                    "search": {"limit": 30, "used": 0,
                               "remaining": 30, "reset": 2000},
                },
            }
        return {"errors": [{"message": f"authorization failed: {secret}"}]}

    monkeypatch.setattr(pipeline_insights, "_gh_api_json", fake_api)

    with pytest.raises(
            pipeline_insights._GitHubRateLimitUnavailable) as caught:
        pipeline_insights._github_rate_limits()

    assert str(caught.value) == \
        "GitHub GraphQL rateLimit response is invalid"
    assert secret not in str(caught.value)


def test_graphql_rate_limit_rejects_invalid_reset_at(monkeypatch):
    def fake_api(args, _input_value=None):
        if args == ["rate_limit"]:
            return {
                "resources": {
                    "core": {"limit": 5000, "used": 1,
                             "remaining": 4999, "reset": 2000},
                    "search": {"limit": 30, "used": 0,
                               "remaining": 30, "reset": 2000},
                },
            }
        return {
            "data": {
                "viewer": {"login": "owner"},
                "rateLimit": {
                    "limit": 5000, "used": 1, "remaining": 4999,
                    "resetAt": "not-a-timestamp",
                },
            },
        }

    monkeypatch.setattr(pipeline_insights, "_gh_api_json", fake_api)
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {})

    with pytest.raises(
            pipeline_insights._GitHubRateLimitUnavailable,
            match="GitHub GraphQL rateLimit resetAt is invalid"):
        pipeline_insights._github_rate_limits()


@pytest.mark.parametrize("inconsistent_source", ["rest", "graphql"])
def test_rate_limit_rejects_overlapping_used_and_remaining(
        monkeypatch, inconsistent_source):
    def fake_api(args, _input_value=None):
        if args == ["rate_limit"]:
            core = {
                "limit": 5000, "used": 100, "remaining": 4900,
                "reset": 2000,
            }
            if inconsistent_source == "rest":
                core.update({"used": 4900, "remaining": 4900})
            return {
                "resources": {
                    "core": core,
                    "search": {"limit": 30, "used": 0,
                               "remaining": 30, "reset": 2000},
                },
            }
        graphql = {
            "limit": 5000, "used": 100, "remaining": 4900,
            "resetAt": "2030-01-01T00:00:00Z",
        }
        if inconsistent_source == "graphql":
            graphql.update({"used": 4900, "remaining": 4900})
        return {
            "data": {
                "viewer": {"login": "owner"},
                "rateLimit": graphql,
            },
        }

    monkeypatch.setattr(pipeline_insights, "_gh_api_json", fake_api)
    monkeypatch.setattr(pipeline_insights, "_profiles", lambda: {})

    with pytest.raises(
            pipeline_insights._GitHubRateLimitUnavailable,
            match=("GitHub REST /rate_limit response is invalid for core"
                   if inconsistent_source == "rest"
                   else "GitHub GraphQL rateLimit response is invalid")):
        pipeline_insights._github_rate_limits()


def test_graphql_viewer_mismatch_blocks_scan_with_clear_diagnostic(
        isolated_db, monkeypatch):
    profile = _profile()
    profile["priority_control"] = {"trusted_account": "expected-owner"}
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})

    def fake_api(args, _input_value=None):
        if args == ["rate_limit"]:
            return {
                "resources": {
                    "core": {"limit": 5000, "used": 1,
                             "remaining": 4999, "reset": 2000},
                    "search": {"limit": 30, "used": 0,
                               "remaining": 30, "reset": 2000},
                },
            }
        return {
            "data": {
                "viewer": {"login": "other-owner"},
                "rateLimit": {
                    "limit": 5000, "used": 1, "remaining": 4999,
                    "resetAt": "2030-01-01T00:00:00Z",
                },
            },
        }

    def forbidden(*_args, **_kwargs):
        raise AssertionError("identity mismatch started a GitHub scan")

    monkeypatch.setattr(pipeline_insights, "_gh_api_json", fake_api)
    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)

    result = pipeline_insights.analyze("example", [], use_cache=False)

    assert result["cache"]["refresh_blocked"] == "rate_limit_unavailable"
    assert result["cache"]["refresh_blocked_reason"] == (
        "GitHub API budget unavailable: GitHub identity mismatch: "
        "authenticated as other-owner, expected expected-owner")
    assert result["generated_at"] is None


def test_scan_exception_releases_lease(isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits", lambda: _limits())
    monkeypatch.setattr(
        pipeline_insights, "_run_profile_health_check", lambda _profile: None)
    monkeypatch.setattr(
        pipeline_insights, "_github_search",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("scan failed")))

    with pytest.raises(RuntimeError, match="scan failed"):
        pipeline_insights.analyze("example", [], use_cache=False)

    acquired = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "after-error", 30)
    assert acquired["acquired"] is True
    assert isolated_db.release_pipeline_scan_lease(
        "github-default", "after-error") is True


def test_busy_global_lease_blocks_different_profile_without_rate_check(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"second": profile})
    monkeypatch.setattr(
        pipeline_insights, "_github_rate_limits",
        lambda: (_ for _ in ()).throw(
            AssertionError("busy contender queried GitHub /rate_limit")))
    owner = isolated_db.acquire_pipeline_scan_lease(
        "github-default", "other-profile", 60)
    assert owner["acquired"] is True
    try:
        result = pipeline_insights.analyze("second", [], use_cache=False)
        assert result["cache"]["refresh_blocked"] == "scan_in_progress"
        assert isolated_db.list_pipeline_snapshots("second") == []
    finally:
        isolated_db.release_pipeline_scan_lease(
            "github-default", "other-profile")


def test_cached_api_and_bot_reads_do_not_touch_github(
        isolated_db, monkeypatch):
    profile = _profile()
    monkeypatch.setattr(
        pipeline_insights, "_profiles", lambda: {"cached": profile})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("cached endpoint touched GitHub")

    monkeypatch.setattr(pipeline_insights, "_github_rate_limits", forbidden)
    monkeypatch.setattr(pipeline_insights, "_github_search", forbidden)
    monkeypatch.setattr(pipeline_insights, "_run_profile_health_check", forbidden)
    monkeypatch.setattr(pipeline_insights, "_tool_preflight", forbidden)
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(reply_text=AsyncMock(return_value=status))

    web = api.api_pipeline_insights("cached", refresh=False)
    asyncio.run(bot._send_pipeline_insights(message, "cached"))

    assert web["cache"]["source"] == "none"
    status.edit_text.assert_awaited_once()


def test_pipeline_sampler_reads_database_off_event_loop(monkeypatch):
    threads = {}

    def list_series():
        threads["database"] = threading.get_ident()
        return [{"id": 1}]

    def sample(series, interval, deadlines):
        threads["sample"] = threading.get_ident()
        assert series == [{"id": 1}]
        assert interval == 1 and deadlines == {}
        raise asyncio.CancelledError

    from promptpilot import pipeline_sampling
    monkeypatch.setattr(api, "PIPELINE_SNAPSHOT_INTERVAL", 1)
    monkeypatch.setattr(api.db, "list_series", list_series)
    monkeypatch.setattr(
        pipeline_sampling, "sample_scheduled_profiles", sample)

    async def run_once():
        threads["event_loop"] = threading.get_ident()
        with pytest.raises(asyncio.CancelledError):
            await api._pipeline_sampler()

    asyncio.run(run_once())

    assert threads["database"] == threads["sample"]
    assert threads["database"] != threads["event_loop"]


def test_bot_pipeline_snapshot_reads_database_off_event_loop(monkeypatch):
    threads = {}
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(reply_text=AsyncMock(return_value=status))

    def list_series():
        threads["database"] = threading.get_ident()
        return [{"id": 2}]

    def read_cached(profile_id, series):
        threads["snapshot"] = threading.get_ident()
        assert profile_id == "example"
        assert series == [{"id": 2}]
        raise asyncio.CancelledError

    monkeypatch.setattr(bot.db, "list_series", list_series)
    monkeypatch.setattr(bot.pipeline_insights, "read_cached", read_cached)

    async def run_once():
        threads["event_loop"] = threading.get_ident()
        with pytest.raises(asyncio.CancelledError):
            await bot._send_pipeline_insights(message, "example")

    asyncio.run(run_once())

    assert threads["database"] == threads["snapshot"]
    assert threads["database"] != threads["event_loop"]


def test_blocked_cache_can_never_wake_a_series(monkeypatch):
    calls = []
    monkeypatch.setattr(
        pipeline_insights.db, "wake_series_once",
        lambda *_args, **_kwargs: calls.append("wake") or True)

    result = pipeline_insights._wake_ready_queues(
        "example",
        {"queues": [{"id": "review", "series_contains": "REVIEW",
                     "wake_when": {"field": "review_candidates"}}]},
        {"cache": {"complete": True, "stale": False,
                   "refresh_blocked": "low"},
         "diagnostics": {"review_candidates": [{"number": 1}]}},
        [{"id": 1, "title": "REVIEW", "paused": False, "ended": False}],
    )

    assert result == []
    assert calls == []
