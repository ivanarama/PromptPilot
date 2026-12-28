"""Suspend an ordinary MERGE before its first write until a new Source is published.

The saved base is a scheduling hint. A new signed election and ordinary live
product checks still authorize every publication.
"""
import json
import logging
from pathlib import Path
import sqlite3
import time

from . import db, merge_checkpoint, project_pipeline as pp
from .task_identity import task_execution_fingerprint


_PUBLICATION_WAITS = {"scan_in_progress", "invalidated"}
_RESERVED_REFRESH_WAITS = _PUBLICATION_WAITS | {
    "stale", "priority_waiter", "fairness_waiter", "budget_in_flight", "ledger_changed",
}
_PASSIVE_REPLACEMENT_WAITS = _PUBLICATION_WAITS | {"priority_waiter", "fairness_waiter", "budget_in_flight"}


def enabled(queue, profile):
    from .config import PIPELINE_SNAPSHOT_INTERVAL
    route = queue.get("execution")
    budget = profile.get("github_budget")
    return (isinstance(route, dict) and isinstance(budget, dict) and PIPELINE_SNAPSHOT_INTERVAL > 0 and queue.get("id") == "merge"
            and queue.get("item_blockers") is True and route.get("mode", "auto") == "auto"
            and route.get("merge_confirmation") == "bounded-v1"
            and budget.get("source_cost_protocol") == "source-graphql-cost-v1")


def _key(profile_id):
    return "pipeline_merge_before_intent_wait:v1:" + profile_id


def _result_line(reason):
    return f"ИТОГ: ПУСТО — нет допуска: {reason}"


def observe(conn, task, lease, gate, profile_id, profile, data, base, *, prepare_local=False):
    """Classify Source for an exact election with optional local preparation."""
    from . import config, pipeline_insights as pi, pipeline_item_holds as holds

    target = lease["target"]
    if (target["stage"] != "merge" or not isinstance(base, str)
            or not merge_checkpoint.SHA.fullmatch(base) or base == target["head"]
            or not config.PIPELINE_SNAPSHOT_INTERVAL):
        raise ValueError("pre-intent observation requires an ordinary MERGE, active sampler and planned base")
    key = _key(profile_id)
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row:
        try:
            old_task = json.loads(row["value"])["task_id"]
        except (ValueError, TypeError, KeyError):
            old_task = task.id  # replace a malformed optional hint, never use it
        if old_task == task.id:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
    try:
        records = merge_checkpoint._election_records(conn, task, lease, gate)
        state, token = merge_checkpoint._bound_source_state(conn, records, lease, profile_id, profile, data)
        if data["diagnostics"].get("integration_owner") is not None:
            raise ValueError("integration recovery has its own Source protocol")
        from .pool_sync import elected_base
        if prepare_local and elected_base(data["diagnostics"],target) not in (None, base):
            raise ValueError("protected base changed before local MERGE preparation")
        if state in (None, "stale"):
            # A task-bound final refresh can return busy before the sampler
            # publishes a refresh status. Read the active lease in this transaction.
            scope = pi._github_budget_policy(profile)["lease_scope"]
            scan = conn.execute("SELECT value FROM settings WHERE key=?", (db._pipeline_scan_lease_key(scope),)).fetchone()
            if scan and db._pipeline_scan_lease_guard_matches(
                    conn, {"scope": scope, "token": json.loads(scan["value"])["token"]}):
                state = "scan_in_progress"
        if prepare_local and (state is None or state in _RESERVED_REFRESH_WAITS):
            # Keep the unused credit for the checked tree and final Source.
            return {"state": "prepare", "reason": state, "number": target["number"], "head": target["head"],
                    "base": base, "product_mutation_authorized": False}
        if state is None:
            return {"state": "observed", "reason": None, "product_mutation_authorized": False}
        if state not in holds._SOURCE_WAITS | {"invalidated", "stale", merge_checkpoint.PROFILE_CHANGED}:
            raise ValueError("unrecognized pre-intent Source state")
    except (pp.PipelineError, KeyError, ValueError, TypeError) as exc:
        return {"state": "refused", "reason": str(exc), "product_mutation_authorized": False}
    result = {"state": "wait", "reason": state, "number": target["number"], "head": target["head"],
              "result_line": _result_line(state), "product_mutation_authorized": False}
    if state not in _PUBLICATION_WAITS:
        # A stale snapshot or a budget wait gets an ordinary recurrence. Neither
        # observation requests a wake or overrides the next budget admission.
        return result
    receipt = {
        "series_id": task.series_id, "task_id": task.id, "started_at": task.started_at.isoformat(),
        "gate": gate, "execution": task_execution_fingerprint(task), "repository": lease["repository"],
        "config_sha256": lease["config_sha256"], "target": target, "base": base, "reason": state,
        "source": token, "expires_at": min(lease["expires_at"], time.time() + 2 * pi._CACHE_TTL_SECONDS),
    }
    conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (key, json.dumps(receipt)))
    return result


def prepared_state(conn, task, lease, gate, args, profile, data, ledger, *, claim_scan):
    """A local checkpoint read or one scan claim. Neither operation grants a product write."""
    from . import fallback_handoff, pipeline_insights as pi, pipeline_sampling

    target = lease["target"]
    resuming = args.operation == "resume-intent-source"
    initial_attempt = resuming and target["stage"] == "merge"
    stage = merge_checkpoint.RECOVERY if resuming and not initial_attempt else "merge"
    if (target["stage"] != stage or not merge_checkpoint.SHA.fullmatch(args.base)
            or args.base == args.old or not merge_checkpoint.SHA.fullmatch(args.tree)
            or not Path(args.working_dir).is_absolute() or not Path(args.config).is_absolute()):
        raise ValueError("prepared Source requires the exact ordinary MERGE tree and absolute paths")
    adapter = pp.load_config(args.config)
    if fallback_handoff.config_digest(adapter) != lease["config_sha256"]:
        raise ValueError("prepared MERGE adapter differs from the signed election")
    records = merge_checkpoint._election_records(conn, task, lease, gate)
    reason, token = merge_checkpoint._bound_source_state(conn, records, lease, args.profile, profile, data)
    health = data["diagnostics"]
    owner = health.get("integration_owner")
    from .pool_sync import elected_base
    if (resuming and (not initial_attempt and owner is None
                      or merge_checkpoint.recovery_history(data, lease) is not None)
            or not resuming and owner is not None
            or elected_base(health,target) not in (None, args.base)):
        raise ValueError("prepared MERGE owner or protected base changed")
    published = token.get("generated_at")
    if type(published) not in (int, float) or not 0 <= time.time() - published:
        raise ValueError("prepared MERGE Source has no valid publication time")
    age = time.time() - published
    if reason is None and age >= pi._CACHE_TTL_SECONDS:
        reason = "stale"
    if reason is None and not db._pipeline_cache_guard_matches(conn, pi._wake_cache_guard(args.profile, profile, data["cache"])):
        reason = "invalidated"
    ahead = not pi._snapshot_has_remaining_ttl(data, pipeline_sampling.refresh_ahead_seconds(profile))
    need_scan = reason in _RESERVED_REFRESH_WAITS or (reason is None and ahead)
    inputs = {"base": args.base, "tree": args.tree}
    if resuming and not initial_attempt:
        inputs["intent"] = args.intent
    previous = [row["merge_source_election"].get("pre_intent_scan") for row in records.values()]
    if any(record is not None and record != inputs for record in previous):
        raise ValueError("checked MERGE tree changed since the final Source attempt")
    credit = ledger["final_source_cost"]
    allowed = (need_scan and not any(previous) and not args.passive_only
               and credit is not None and credit == pi._github_budget_policy(profile)["costs"]["insights"])
    if claim_scan and allowed:
        for key, record in records.items():
            record["merge_source_election"]["pre_intent_scan"] = inputs
            conn.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(record), key))
    return {"reason": reason, "need_scan": need_scan, "claimed": claim_scan and allowed, "guard": ledger["guard"],
            "source": token, "adapter": adapter, "can_scan": allowed,
            "busy": min(120, pi._github_budget_policy(profile)["busy_retry_seconds"])}


def prepare_source(args, env):
    """Reuse the checked worktree in this occurrence, up to its single reserved final refresh."""
    from . import merge_branch_plan, merge_done_proof, merge_election_source, pipeline_source_refresh

    def check_index(facts):
        merge_done_proof._prepared_index(facts["adapter"], args.working_dir, args.old, args.base, args.tree, local_only=True)

    first = merge_checkpoint._apply(args, env)
    check_index(first)
    resuming = args.operation == "resume-intent-source"
    if resuming:
        gh = pp.GitHub()
        merge_branch_plan.read_intent(gh, first["adapter"], args.number, args.intent, args.old, args.base)
    guard = first["guard"]

    def observed(*, claim=False):
        return merge_checkpoint._apply(args, env, claim_prepared_scan=claim, expected_guard=guard)

    deadline = time.monotonic() + first["busy"]

    def await_publication():
        scope = guard["scope"]
        owner = merge_election_source._scan_owner(scope)
        while owner and merge_election_source._scan_owner(scope) == owner:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(3, remaining))
        return True

    facts = first
    denied = None
    receipt = None
    if facts["need_scan"]:
        if not await_publication():
            denied = "scan_in_progress"
        facts = observed()
        if not denied and facts["can_scan"]:
            facts = observed(claim=True)
            if facts["claimed"]:
                refreshed = pipeline_source_refresh.refresh(args.profile, env, final=True, reserved_merge_guard=guard)
                if refreshed.get("state") == "refreshed":
                    receipt = refreshed.get("snapshot_token")
                    if (refreshed.get("budget", {}).get("final_source_credit_used") is not True
                            or refreshed.get("source_refreshed") is not True or not isinstance(receipt, dict)):
                        raise ValueError("prepared MERGE refresh has no reserved publication receipt")
                elif refreshed.get("state") == "wait":
                    denied = refreshed.get("reason") or (refreshed.get("budget") or {}).get("state")
                    if (denied == "complete source snapshot was not published"
                            and observed()["reason"] == "invalidated"):
                        denied = "invalidated"
                    from .pipeline_item_holds import _SOURCE_WAITS
                    if denied not in _SOURCE_WAITS | {"invalidated"}:
                        raise ValueError(f"reserved Source could not publish: {denied}")
                    if denied == "scan_in_progress":
                        await_publication()
                else:
                    raise ValueError("reserved pre-intent Source refresh failed")
                # The scan itself may have taken longer than the first local
                # wait. Allow one bounded passive window after its outcome.
                if denied in _PASSIVE_REPLACEMENT_WAITS - {"scan_in_progress"} or receipt is not None:
                    deadline = time.monotonic() + first["busy"]
    final = observed()
    hard_denial = denied if denied is not None and denied not in _PASSIVE_REPLACEMENT_WAITS else None
    wait = hard_denial or final["reason"] or denied
    if wait in _PASSIVE_REPLACEMENT_WAITS:
        # A newer, currently valid publication can satisfy the same exact
        # election. Poll locally, with no second scan or weaker budget gate.
        while wait in _PASSIVE_REPLACEMENT_WAITS:
            if final["reason"] is None and final["source"]["revision"] > first["source"]["revision"]:
                wait = None
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or db.is_paused():
                break
            time.sleep(min(3, remaining))
            final = observed()
            wait = final["reason"] or denied
    if wait is None:
        # Older project health rows omit the protected base OID. Observe both GitHub refs
        # in one transport from the signed adapter repository before the final cache fence.
        adapter = final["adapter"]
        repo = adapter["repository"]
        if not merge_done_proof._REMOTE_NAME.fullmatch(repo) or adapter.get("base_branch", "main") != "main":
            raise ValueError("prepared MERGE requires the signed repository and protected main")
        refs = {"refs/heads/main": args.base, f"refs/pull/{args.number}/head": args.old}
        # Run outside the proposed checkout; its repository-specific remotes do not select the source.
        lines = merge_done_proof.narrow._git(adapter, Path(db.DB_PATH).resolve().parent, "ls-remote", "--refs",
                                              f"https://github.com/{repo}.git", *refs).splitlines()
        if sorted(lines) != sorted(oid + "\t" + name for name, oid in refs.items()):
            raise ValueError("protected main or remote PR HEAD changed")
        if resuming:
            merge_branch_plan.read_intent(gh, adapter, args.number, args.intent, args.old, args.base)
    check_index(facts)
    final = observed()
    token = final["source"]
    if (token["profile_hash"] != first["source"]["profile_hash"]
            or token["revision"] < first["source"]["revision"] or token["epoch"] < first["source"]["epoch"]):
        raise ValueError("prepared Source publication changed identity")
    if receipt is not None and (token["revision"] <= first["source"]["revision"]
            or token["profile_hash"] != receipt.get("profile_hash")
            or type(receipt.get("epoch")) is not int or type(receipt.get("revision")) is not int
            or token["revision"] < receipt["revision"] or token["epoch"] < receipt["epoch"]):
        raise ValueError("prepared Source differs from the reserved publication")
    reason = hard_denial or final["reason"] or wait
    result = {"state": "wait" if reason else "observed", "reason": reason, "number": args.number,
              "head": args.old, "base": args.base, "tree": args.tree, "product_mutation_authorized": False}
    if reason:
        result["result_line"] = _result_line(reason)
    else:
        result["source_token"] = final["source"]
    if resuming:
        result["intent"] = args.intent
    return result


def _receipt(profile_id, profile):
    from . import config, pipeline_insights as pi

    if not config.PIPELINE_SNAPSHOT_INTERVAL:
        return None
    raw = db.get_setting(_key(profile_id))
    if not raw:
        return None
    try:
        saved = json.loads(raw)
        source = saved["source"]
        target = saved["target"]
        if (type(saved["expires_at"]) in (int, float) and time.time() < saved["expires_at"]
                and saved["repository"] == profile.get("repository")
                and source["profile_hash"] == pi._profile_fingerprint(profile)
                and all(type(source[k]) is int for k in ("revision", "epoch"))
                and all(type(saved[k]) is int for k in ("series_id", "task_id"))
                and all(isinstance(saved[k], str) for k in ("started_at", "gate", "execution", "config_sha256"))
                and target["stage"] == "merge" and type(target["number"]) is int
                and merge_checkpoint.SHA.fullmatch(target["head"]) and merge_checkpoint.SHA.fullmatch(saved["base"])
                and saved["reason"] in _PUBLICATION_WAITS):
            return saved
    except (ValueError, TypeError, KeyError):
        pass
    return None


def _clean_exit(row, saved):
    if row["started_at"] != saved["started_at"] or row["merge_checkpoint_gate"] != saved["gate"]:
        return False
    lines = (row["result"] or "").partition("--- Meta ---")[0].rstrip().splitlines()
    return (row["status"] == "completed" and row["verdict"] == "ПУСТО"
            and bool(lines) and lines[-1].strip() == _result_line(saved["reason"]))


def _origin_and_successor(saved):
    with db._connect() as conn:
        origin = conn.execute("""SELECT status,started_at,merge_checkpoint_gate,verdict,result FROM tasks
                                 WHERE id=? AND series_id=?""", (saved["task_id"], saved["series_id"])).fetchone()
        successor = conn.execute("""SELECT id,status FROM tasks WHERE series_id=? AND id>?
                                    ORDER BY id LIMIT 1""", (saved["series_id"], saved["task_id"])).fetchone()
        return origin, successor


def _fresh(profile, data, saved):
    from . import pipeline_insights as pi

    if pi._required_snapshot_state(data, profile, "merge") is not None:
        return False
    token = data["cache"].get("token") or {}
    previous = saved["source"]
    return (token.get("profile_hash") == previous["profile_hash"]
            and type(token.get("revision")) is int and token["revision"] > previous["revision"]
            and type(token.get("epoch")) is int and token["epoch"] >= previous["epoch"])


def catch_up(profile_id, reason):
    from . import pipeline_insights as pi

    if reason not in _PUBLICATION_WAITS:
        return
    try:
        profile = pi._profiles().get(profile_id)
        if profile:
            wake(profile_id, profile, pi.read_cached(profile_id, db.list_series()))
    except (OSError, sqlite3.Error, ValueError) as exc:
        logging.getLogger(__name__).warning("MERGE wait catch-up unavailable: %s", exc)


def wake(profile_id, profile, data):
    """Wake once on publication, including a scan racing with provider completion."""
    try:
        _wake_published(profile_id, profile, data)
    except sqlite3.Error as exc:
        # The snapshot already won its publish CAS; recurrence still polls it.
        logging.getLogger(__name__).warning("MERGE Source wake unavailable: %s", exc)


def _wake_published(profile_id, profile, data):
    from . import pipeline_insights as pi

    saved = _receipt(profile_id, profile)
    if saved is None or not _fresh(profile, data, saved):
        return
    origin, successor = _origin_and_successor(saved)
    if (origin is None or (successor and successor["status"] not in {"pending", "rate_limited"})):
        return
    active = (origin["status"] == "running" and origin["started_at"] == saved["started_at"]
              and origin["merge_checkpoint_gate"] == saved["gate"])
    if not active and not _clean_exit(origin, saved):
        return
    guard = pi._wake_cache_guard(profile_id, profile, data["cache"])
    if guard:
        db.wake_series_group_once([saved["series_id"]], _key(profile_id) + ":wake",
                                  saved["gate"], cache_guard=guard,
                                  expected_setting=(_key(profile_id), json.dumps(saved)))


def dispatch(task, profile_id, profile, data):
    """Only the immediate, identical successor can resume; ordinary next owns election."""
    from . import pipeline_insights as pi

    saved = _receipt(profile_id, profile)
    if (saved is None or saved["series_id"] != task.series_id
            or saved["execution"] != task_execution_fingerprint(task)):
        return None, None
    origin, successor = _origin_and_successor(saved)
    if (origin is None or not _clean_exit(origin, saved) or successor is None
            or successor["id"] != task.id or successor["status"] != "running"):
        return None, None
    if not _fresh(profile, data, saved):
        return None, pi._required_snapshot_defer(profile_id, "merge", "pre-intent MERGE awaits a new Source")
    # Identity inventory is optional on old checkers. A changed base invalidates
    # the resume hint; on both paths the project re-reads the protected ref.
    candidates = (data.get("diagnostics") or {}).get("merge_executable") or []
    if not candidates or any(candidates[0].get(k) != v for k, v in saved["target"].items()):
        return None, None
    if candidates[0].get("base_ref_oid") not in (None, saved["base"]):
        return None, None
    return saved, None
