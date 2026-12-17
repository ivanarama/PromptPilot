"""Hand a fresh OneBase queue snapshot to a waiting FIX or ordinary MERGE occurrence.

This only advances local scheduling. Dispatch, budget admission and target election
still run in the ordinary worker after the task is claimed.
"""
import json
import logging
import math
import sqlite3
import time

from .task_identity import task_execution_fingerprint


_LATCH = "pipeline_fix_source_wake:v1:onebase"
_MERGE_LATCH = "pipeline_merge_admission_source_wake:v1:onebase"
_SCAN = "refresh_blocked=scan_in_progress"


def enabled(profile_id, profile, queue):
    if not isinstance(profile, dict) or not isinstance(queue, dict):
        return False
    budget = profile.get("github_budget")
    gate = queue.get("dispatch_gate")
    route = queue.get("execution", {})
    return (profile_id == "onebase" and profile.get("repository") == "ivanarama/onebase"
            and isinstance(budget, dict) and budget.get("source_cost_protocol") == "source-graphql-cost-v1"
            and queue.get("id") == "fix" and isinstance(gate, dict) and gate.get("require_fresh_snapshot") is True
            and isinstance(route, dict) and (not route or route.get("mode") == "skill")
            and queue.get("replicas", 1) == 1 and queue.get("capacity", 1) == 1)


def unlisted_handoff_wait(diagnostics, exclusions):
    """Return negative scheduling evidence only, never an owner/label decision.

    The checker emits route_transition_open even for held or draft PRs.
    Only live human_waiting members can block the restricted FIX selector.
    A prior scoped failure also blocks a retry while its fingerprint is held.
    """
    fields = ("findings", "human_waiting", "fix_candidates")
    if not isinstance(diagnostics, dict) or any(
        not isinstance(diagnostics.get(field), list) for field in fields
    ):
        return "FIX: нет полных данных для проверки незавершённых передач"

    def numbers(field, key="number", code=None):
        return {
            row[key] for row in diagnostics[field]
            if isinstance(row, dict) and type(row.get(key)) is int and row[key] > 0
            and (code is None or row.get("code") == code)
        }

    unlisted = numbers("human_waiting") - numbers("fix_candidates")
    # Ship is owned by MERGE; a label conflict there cannot elect a FIX repair.
    unlisted -= numbers("findings", "pr", "ship_with_blocking_route")
    conflicts = numbers("findings", "pr", "route_transition_open")
    blocked = unlisted & (conflicts | set(exclusions))
    if not blocked:
        return None
    targets = ", ".join(f"#{n}" for n in sorted(blocked))
    return (f"FIX: незавершённая передача вне списка кандидатов ({targets}). "
            "Сверьте решение владельца и метки. Повторная проверка без модели.")


def wait_hint(profile_id, profile, queue, data, state):
    if state not in (_SCAN, "invalidated") or not enabled(profile_id, profile, queue):
        return None
    return _hint_token(profile, data, create=state == _SCAN)


def _hint_token(profile, data, *, create):
    from . import pipeline_insights as pi

    cache = data.get("cache") if isinstance(data, dict) else None
    if not isinstance(cache, dict):
        return None
    profile_hash = pi._profile_fingerprint(profile)
    token = cache.get("token")
    if token is None and cache.get("available") is False:
        return {"profile_hash": profile_hash, "revision": 0, "epoch": 0, "create": create}
    if not isinstance(token, dict) or token.get("profile_hash") != profile_hash:
        return None
    if any(type(token.get(k)) is not int or not 0 <= token[k] < 2**63 for k in ("revision", "epoch")):
        return None
    return {"profile_hash": profile_hash, "revision": token["revision"], "epoch": token["epoch"],
            "create": create}


def _merge_enabled(profile_id, profile, queue):
    from . import merge_pre_intent_wait

    return (profile_id == "onebase" and isinstance(profile, dict) and isinstance(queue, dict)
            and profile.get("repository") == "ivanarama/onebase" and queue.get("replicas", 1) == 1
            and merge_pre_intent_wait.enabled(queue, profile))


def _merge_target(target):
    from . import fallback_handoff, project_pipeline

    if not isinstance(target, dict) or set(target) != {"number", "head", "stage"}:
        return None
    try:
        value = fallback_handoff.identity(target)
    except project_pipeline.PipelineError:
        return None
    return value if value["stage"] in {"merge", "integration-merge-recovery"} else None


def merge_hint(profile_id, profile, queue, data, state, target):
    """Save a scheduling hint only for an identity already returned by signed next."""
    if state not in (_SCAN, "invalidated", "stale") or not _merge_enabled(profile_id, profile, queue):
        return None
    target = _merge_target(target)
    hint = _hint_token(profile, data, create=True)
    return dict(hint, target=target) if target and hint else None


def pending_merge(task, profile_id, profile, queue):
    """Return an observed target to prepare Source. The next election still chooses it."""
    from . import db, pipeline_insights as pi

    if not _merge_enabled(profile_id, profile, queue) or not getattr(task, "started_at", None):
        return None
    with db._connect() as conn:
        row = conn.execute("""SELECT t.*, w.execution, m.target FROM pipeline_merge_source_waits m
                JOIN pipeline_fix_source_waits w ON w.task_id=m.task_id
                JOIN tasks t ON t.id=w.task_id AND t.series_id=w.series_id
                JOIN task_series s ON s.id=t.series_id
                WHERE t.id=? AND t.series_id=? AND t.status='running' AND t.started_at=?
                AND s.ended_at IS NULL AND NOT s.paused AND w.profile_hash=?
                AND t.next_run_at IS NULL
                AND t.merge_checkpoint_gate IS NULL AND t.retry_count=0
                AND t.session_id IS NULL AND t.herdr_pane IS NULL""",
                (task.id, task.series_id, db._attempt_iso(task.started_at), pi._profile_fingerprint(profile))).fetchone()
    if row and row["budget_wait_scope"] and row["budget_wait_scope"] != (pi._github_budget_policy(profile) or {}).get("lease_scope"):
        return None
    if (row and _execution(row) == row["execution"] and task.priority == row["priority"]
            and task_execution_fingerprint(task) == task_execution_fingerprint(row)):
        try:
            return _merge_target(json.loads(row["target"]))
        except (TypeError, ValueError):
            pass
    return None


def _execution(row):
    return f"{task_execution_fingerprint(row)}:{row['priority']}"


def retain_merge_budget_wait(conn, task_id, reason):
    """Keep the target for a new election. Budget admission owns the next turn."""
    changed = conn.execute("""UPDATE pipeline_merge_source_waits SET ready_guard=NULL WHERE task_id=?
                           AND EXISTS (SELECT 1 FROM tasks WHERE id=? AND status='pending'
                           AND budget_wait_scope IS NOT NULL AND next_run_at IS NULL
                           AND merge_checkpoint_gate IS NULL AND retry_count=0
                           AND session_id IS NULL AND herdr_pane IS NULL)""", (task_id, task_id)).rowcount
    if changed:
        conn.execute("UPDATE pipeline_fix_source_waits SET ready_guard=NULL,reason=? WHERE task_id=?", (reason, task_id))
    return bool(changed)


def record(conn, task_id, hint, reason):
    """Called inside the successful running-attempt -> pending CAS transaction."""
    from . import db

    row = conn.execute("SELECT * FROM tasks WHERE id=? AND status='pending' AND series_id IS NOT NULL",
                       (task_id,)).fetchone()
    if not row or row["next_run_at"] or row["session_id"] or row["herdr_pane"] or row["retry_count"]:
        conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,))
        return
    execution = _execution(row)
    prior = conn.execute("SELECT * FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,)).fetchone()
    merge = conn.execute("SELECT target,expires_at FROM pipeline_merge_source_waits WHERE task_id=?",
                         (task_id,)).fetchone()
    target = _merge_target(hint["target"]) if "target" in hint else None
    if "target" in hint and (target is None or row["merge_checkpoint_gate"] is not None):
        conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,))
        return
    encoded = json.dumps(target, sort_keys=True) if target else None
    same_target = (encoded == merge["target"] and merge["expires_at"] > time.time()
                   if merge is not None else encoded is None)
    same = (same_target and prior is not None and prior["series_id"] == row["series_id"] and prior["execution"] == execution
            and prior["profile_hash"] == hint["profile_hash"])
    if not same and not hint["create"]:
        conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,))
        return
    conn.execute("""INSERT OR REPLACE INTO pipeline_fix_source_waits
                    (task_id,series_id,profile_hash,execution,waiting_since,seen_revision,seen_epoch,reason,ready_guard)
                    VALUES (?,?,?,?,?,?,?,?,NULL)""",
                 (task_id, row["series_id"], hint["profile_hash"], execution,
                  prior["waiting_since"] if same else db._now(), hint["revision"], hint["epoch"], reason))
    if target:
        from . import pipeline_insights as pi
        # A fresh matching publication can renew this scheduling window; failed retries cannot.
        expires = merge["expires_at"] if same else time.time() + 2 * pi._CACHE_TTL_SECONDS
        conn.execute("INSERT INTO pipeline_merge_source_waits(task_id,target,expires_at) VALUES (?,?,?)",
                     (task_id, encoded, expires))


def _guard_current(conn, guard):
    from . import db, pipeline_insights as pi

    try:
        profile_hash = guard["profile_hash"]
        if (not isinstance(profile_hash, str)
                or guard["cache_key"] != pi._cache_key("onebase", profile_hash)
                or guard["revision_key"] != pi._published_revision_key("onebase", profile_hash)
                or guard["epoch_key"] != pi._CACHE_EPOCH_KEY or guard["ttl_seconds"] != pi._CACHE_TTL_SECONDS
                or type(guard["generated_at"]) not in (int, float)
                or not math.isfinite(guard["generated_at"]) or guard["generated_at"] > time.time()
                or not db._pipeline_cache_guard_matches(conn, guard)):
            return False
        latest = dict(conn.execute("SELECT key,value FROM settings WHERE key IN (?,?)",
                      (pi._published_profile_key("onebase"), pi._published_profile_revision_key("onebase"))))
        return (latest.get(pi._published_profile_key("onebase")) == profile_hash
                and latest.get(pi._published_profile_revision_key("onebase")) == str(guard["revision"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def preferred(conn, now):
    """Choose among due tasks only. The existing budget fairness waiter still runs first."""
    for row in conn.execute("""SELECT t.*,w.execution,w.ready_guard FROM pipeline_fix_source_waits w
                              JOIN tasks t ON t.id=w.task_id AND t.series_id=w.series_id
                              JOIN task_series s ON s.id=t.series_id
                              WHERE w.ready_guard IS NOT NULL AND t.status='pending' AND t.error=w.reason
                              AND NOT s.paused AND s.ended_at IS NULL AND t.budget_wait_scope IS NULL
                              AND (t.next_run_at IS NULL OR t.next_run_at<=?)
                              AND (t.scheduled_at IS NULL OR t.scheduled_at<=?)
                              ORDER BY w.waiting_since,t.id""", (now, now)).fetchall():
        try:
            guard = json.loads(row["ready_guard"])
        except (TypeError, ValueError):
            guard = None
        if _execution(row) == row["execution"] and _guard_current(conn, guard):
            return row["id"]
        conn.execute("UPDATE pipeline_fix_source_waits SET ready_guard=NULL WHERE task_id=?", (row["id"],))
    return None


def preferred_merge(conn, now):
    """One prepared MERGE may take a local slot to recheck Source even after invalidation.

    This is not a Source grant. Only a newer complete publication agreeing with the
    signed target can prepare the row. A replacement publication supersedes it.
    """
    from . import fallback_handoff, pipeline_insights as pi, project_pipeline

    rows = conn.execute("""SELECT t.*,w.execution,w.profile_hash,m.ready_guard,m.target
            FROM pipeline_merge_source_waits m JOIN pipeline_fix_source_waits w ON w.task_id=m.task_id
            JOIN tasks t ON t.id=w.task_id AND t.series_id=w.series_id JOIN task_series s ON s.id=t.series_id
            WHERE m.ready_guard IS NOT NULL AND m.expires_at>? AND t.status='pending' AND t.error=w.reason
            AND NOT s.paused AND s.ended_at IS NULL AND t.budget_wait_scope IS NULL
            AND (t.next_run_at IS NULL OR t.next_run_at<=?) AND (t.scheduled_at IS NULL OR t.scheduled_at<=?)
            ORDER BY w.waiting_since,t.id""", (time.time(), now, now))
    for row in rows:
        try:
            guard = json.loads(row["ready_guard"])
            revision = guard["revision"]
            profile_hash = row["profile_hash"]
            cache_key = pi._cache_key("onebase", profile_hash)
            profile_key = pi._published_profile_key("onebase")
            revision_key = pi._published_revision_key("onebase", profile_hash)
            latest_key = pi._published_profile_revision_key("onebase")
            values = dict(conn.execute("SELECT key,value FROM settings WHERE key IN (?,?,?,?,?)",
                                       (cache_key, profile_key, revision_key, latest_key, pi._CACHE_EPOCH_KEY)))
            published = json.loads(values[cache_key])
            if (_execution(row) != row["execution"] or type(revision) is not int or revision <= 0
                    or guard["cache_key"] != cache_key or guard["revision_key"] != revision_key
                    or guard["epoch_key"] != pi._CACHE_EPOCH_KEY or guard["ttl_seconds"] != pi._CACHE_TTL_SECONDS
                    or any(published[k] != guard[k] for k in ("profile_hash", "epoch", "revision", "generated_at"))
                    or not 0 <= time.time() - guard["generated_at"] < 2 * pi._CACHE_TTL_SECONDS
                    or not 0 <= guard["epoch"] <= int(values.get(pi._CACHE_EPOCH_KEY, "0"))
                    or values[profile_key] != profile_hash or values[latest_key] != str(revision)
                    or values[revision_key] != str(revision) or guard["profile_hash"] != profile_hash):
                continue
            target = _merge_target(json.loads(row["target"]))
            if target:
                fallback_handoff.health_gate(published["result"]["diagnostics"], "merge", target, election=True)
                return row["id"]
        except (TypeError, ValueError, KeyError, project_pipeline.PipelineError):
            continue
    return None


def _wake(profile_id, profile, data, series, *, merge=False):
    from . import db, merge_checkpoint, pipeline_insights as pi

    match = _merge_enabled if merge else enabled
    queue = next((q for q in profile.get("queues", []) if match(profile_id, profile, q)), None)
    if not queue or pi._required_snapshot_state(data, profile, queue["id"]) is not None:
        return None
    series_ids = [s["id"] for s in pi._series_replicas_for_queue(queue, series) if not s.get("paused")]
    if not series_ids or (merge and len(series_ids) != 1):
        return None
    guard = pi._wake_cache_guard(profile_id, profile, data["cache"])
    if guard is None:
        return None
    with db._connect(immediate=True) as conn:
        now = db._now()
        # Expiry limits the old claim preference. A newer publication can
        # independently confirm the same waiting occurrence after a busy slot.
        rows = conn.execute("""SELECT t.*,w.execution,m.target FROM pipeline_fix_source_waits w
                              LEFT JOIN pipeline_merge_source_waits m ON m.task_id=w.task_id
                              JOIN tasks t ON t.id=w.task_id AND t.series_id=w.series_id
                              JOIN task_series s ON s.id=t.series_id
                              WHERE (m.task_id IS NOT NULL)=?
                              AND w.series_id=? AND w.profile_hash=? AND w.seen_revision<? AND w.seen_epoch<=?
                              AND t.status='pending' AND t.error=w.reason AND t.budget_wait_scope IS NULL
                              AND NOT s.paused AND s.ended_at IS NULL AND (t.next_run_at IS NULL OR t.next_run_at<=?)
                              ORDER BY w.waiting_since,t.priority,t.id""",
                            (merge, series_ids[0], guard["profile_hash"], guard["revision"],
                             guard["epoch"], now)).fetchall()
        if not rows:
            return None
        paused = conn.execute("SELECT value FROM settings WHERE key='worker_paused'").fetchone()
        if (paused and paused["value"] == "1") or not _guard_current(conn, guard):
            return None
        encoded = json.dumps(guard, sort_keys=True)
        key = _MERGE_LATCH if merge else _LATCH
        latch = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if latch and latch["value"] == encoded:
            return None
        for row in rows:
            if _execution(row) != row["execution"]:
                continue
            if merge:
                target = _merge_target(json.loads(row["target"]))
                if not target or merge_checkpoint.election_source_state(data, profile_id, profile,
                        {"repository": profile["repository"], "target": target}) is not None:
                    # A confirmed different target requires a new signed election.
                    conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (row["id"],))
                    continue
                conn.execute("UPDATE pipeline_merge_source_waits SET ready_guard=?,expires_at=? WHERE task_id=?",
                             (encoded, guard["generated_at"] + 2 * pi._CACHE_TTL_SECONDS, row["id"]))
                conn.execute("UPDATE tasks SET scheduled_at=? WHERE id=? AND scheduled_at>?", (now, row["id"], now))
            else:
                conn.execute("UPDATE pipeline_fix_source_waits SET ready_guard=? WHERE task_id=?", (encoded, row["id"]))
                conn.execute("UPDATE tasks SET scheduled_at=? WHERE id=?", (now, row["id"]))
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, encoded))
            return row["id"]
    return None


def wake(profile_id, profile, data, series):
    try:
        fix = _wake(profile_id, profile, data, series)
        merge = _wake(profile_id, profile, data, series, merge=True)
        return merge or fix
    except (sqlite3.Error, OSError, AttributeError, TypeError, ValueError, KeyError, OverflowError) as exc:
        logging.getLogger(__name__).warning("Pipeline snapshot wake unavailable: %s", exc)


def wake_cached(profile_id):
    from . import db, pipeline_insights as pi

    try:
        profile = pi._profiles().get(profile_id)
        if profile:
            series = db.list_series()
            return wake(profile_id, profile, pi.read_cached(profile_id, series), series)
    except (sqlite3.Error, OSError, AttributeError, TypeError, ValueError, KeyError, OverflowError) as exc:
        logging.getLogger(__name__).warning("Pipeline snapshot catch-up unavailable: %s", exc)
