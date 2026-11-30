"""Prepare Source for a deferred ordinary MERGE before taking its preflight scan lease."""
import json
import sqlite3
import time
from datetime import datetime, timezone

from . import db, fix_source_wait, merge_checkpoint, pipeline_insights as pi


_WAITABLE = {"stale", "invalidated", "incomplete", "refresh_blocked=scan_in_progress"}
_SOFT_BUDGET = {"refresh_blocked=" + state for state in
                ("budget_in_flight", "priority_waiter", "fairness_waiter", "ledger_changed")}


def defer(profile_id, profile, queue, data, state, target):
    route = pi._required_snapshot_defer(profile_id, "merge", state)
    if state == "refresh_blocked=low":
        until = pi._parse_time((data.get("cache") or {}).get("refresh_deferred_until"))
        if until and until > datetime.now(timezone.utc):
            route.update(defer_until=until.isoformat(), defer_policy="hard_not_before")
        return route
    hint = fix_source_wait.merge_hint(profile_id, profile, queue, data, state, target)
    if hint:
        route["source_wait"] = hint
    return route


def _scan_owner(scope):
    with db._connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (db._pipeline_scan_lease_key(scope),)).fetchone()
        if row:
            token = json.loads(row[0])["token"]
            if db._pipeline_scan_lease_guard_matches(conn, {"scope": scope, "token": token}):
                return token
    return None


def prepare(task, profile_id, profile, queue, data, target):
    # The previous next supplied a scheduling hint. This occurrence must run
    # its own next, once, against a current Source and the ordinary budget.
    def current():
        return merge_checkpoint._live_claim(task) and pi._profiles().get(profile_id) == profile

    def changed():
        return data, pi._required_snapshot_defer(profile_id, "merge", "MERGE task or profile changed")

    try:
        if not current():
            return changed()
        state = pi._required_snapshot_state(data, profile, "merge")
        if state is None:
            return data, None
        if state not in _WAITABLE and state not in _SOFT_BUDGET:
            return data, defer(profile_id, profile, queue, data, state, target)
        policy = pi._github_budget_policy(profile)
        scope = policy["lease_scope"]
        # A dashboard refusal can refer to this very task. Let the real
        # task-attributed admission evaluate the ledger and retain its waiter.
        with db._connect() as conn:
            budget_waiting = conn.execute("SELECT 1 FROM tasks WHERE id=? AND budget_wait_scope=?",
                                          (task.id, scope)).fetchone()
        owner = _scan_owner(scope) if not budget_waiting and state in _WAITABLE else None
        deadline = time.monotonic() + min(120, policy["busy_retry_seconds"])
        while owner and _scan_owner(scope) == owner:
            if not current():
                return changed()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                data = pi.read_cached(profile_id, db.list_series())
                state = pi._required_snapshot_state(data, profile, "merge")
                if state is None:
                    return data, None
                if state in _SOFT_BUDGET:
                    break
                if state in _WAITABLE:
                    state = "refresh_blocked=scan_in_progress"
                return data, defer(profile_id, profile, queue, data, state, target)
            time.sleep(min(3, remaining))

        if not current():
            return changed()
        data = pi.read_cached(profile_id, db.list_series())
        state = pi._required_snapshot_state(data, profile, "merge")
        if state and state not in _WAITABLE and state not in _SOFT_BUDGET:
            return data, defer(profile_id, profile, queue, data, state, target)
        if state is not None:
            data = pi.analyze(profile_id, db.list_series(), use_cache=False, refresh_diagnostics=True,
                              reuse_fresh=True, snapshot_queue_id="merge", dispatch_task=task)
        if not current():
            return changed()
        state = pi._required_snapshot_state(data, profile, "merge")
        if state:
            budget = data.get("_dispatch_budget_gate")
            if state.startswith("refresh_blocked=") and budget:
                return data, budget
            return data, defer(profile_id, profile, queue, data, state, target)
        return data, None
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, RuntimeError):
        return data, pi._required_snapshot_defer(profile_id, "merge", "MERGE Source preparation unavailable")
