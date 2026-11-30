"""Resolve the explicitly enrolled pre-lint quota hold for a later FIX election."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import ModuleType
from urllib.error import URLError


def require(test, message):
    if not test:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def record_digest(record):
    return sha(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def load_installed(config, sign):
    require(config.is_absolute() and config.resolve(strict=True) == config
            and config.parent == Path(__file__).resolve().parent, "use the installed hold operator")
    raw = config.read_bytes()
    require(sha(raw) == sign, "hold configuration changed")
    files = json.loads(raw)["files"]
    path = config.with_name("onebase_fix_cache_guard.py")
    require(path.resolve(strict=True) == path, "unexpected guard path")
    raw = path.read_bytes()
    require(sha(raw) == files[path.name], "guard pin changed")
    guard = ModuleType(path.stem)
    guard.__file__ = str(path)
    exec(compile(raw, str(path), "exec"), guard.__dict__)
    guard.pinned_bytes(Path(__file__).resolve(), files["onebase_fix_quota_hold.py"])
    lint = guard.pinned_module(config.with_name("onebase_fix_lint_source.py"), files["onebase_fix_lint_source.py"])
    budget = guard.pinned_module(config.with_name("onebase_fix_cache_observe.py"), files["onebase_fix_cache_observe.py"])
    inst, modules = lint.pinned_harness(config, sign)
    lint.verify_enrollment(inst, config, sign)
    return guard, inst, modules["claim"], lambda: budget.current_budget(guard, inst)


def historical_evidence(guard, inst, claim, auth):
    scope = inst.config["lint_source_scope"]
    require(auth["schema"] == "onebase-enrolled-quota-hold-v1" and auth["number"] == scope["pr"] == 2277
            and auth["head"] == claim.HEAD == scope["head"] and auth["owner_id"] == scope["owner_id"]
            and type(auth["task_id"]) is int and auth["task_id"] > 0, "wrong historical hold enrollment")
    folder = Path(auth["run_dir"])
    require(folder.parent == inst.root and folder.resolve(strict=True) == folder, "wrong historical evidence directory")
    def read(name):
        return json.loads(guard.pinned_bytes(folder / name, auth["files"][name]))
    selected = read("selection.json")
    origin = (auth["task_id"], auth["started_at"])
    proof = inst.prepush.selected(selected, 2277, claim.HEAD)
    require((selected["task_id"], selected["task_started_at"]) == origin
            and proof["decision_id"] == auth["owner_id"] and proof["decision_sha256"] == claim.BODY
            and proof["proof"] == claim.PROOF and proof["epoch"] == claim.EPOCH, "historical election changed")
    stop, refusal = read("stopped.json"), read("source-observer.stdout.json")
    require((stop["task_id"], stop["task_started_at"]) == origin and stop["pr"] == 2277
            and stop["source"] == claim.HEAD and str(stop["decision_id"]) == auth["owner_id"]
            and stop["terminal_gate"] == "passive_source_observer" and stop["state"] == "refused"
            and stop["reason"] in {"running FIX budget is unavailable: rate_snapshot_stale",
                                   "running FIX budget is unavailable: rate_window_expired"}
            and refusal == {"state": "refused", "reason": stop["reason"]}
            and all(stop[key] is False for key in ("worktree_created", "lint_claimed",
                    "product_checks_executed", "github_mutations")), "no proven pre-lint quota refusal")


def admission_state(db, token):
    """Rows that can change a successful queue or rate observation during the read."""
    profile = token["profile_hash"]
    scope = sha(b"github-default")
    keys = ("pipeline_github_rate_snapshot:v1:" + scope, "pipeline_github_budget_revision:v1:" + scope,
            "pipeline_github_refresh_status:v1:" + sha(b"onebase"), "pipeline_insights_cache_epoch:v1",
            "pipeline_insights_cache:v1:onebase:" + profile, "pipeline_insights_published_revision:v1:onebase:" + profile,
            "pipeline_insights_published_profile:v1:onebase", "pipeline_insights_published_profile_revision:v1:onebase")
    entries = db.execute("SELECT key,value FROM settings WHERE key IN (?,?,?,?,?,?,?,?) "
                         "OR key GLOB 'pipeline_github_budget_reservations:v1:*' ORDER BY key", keys).fetchall()
    # New or finished running occurrences can change which promises are active.
    running = db.execute("SELECT id,started_at FROM tasks WHERE status='running' ORDER BY id").fetchall()
    return entries, running


def resolve(db, auth, identity, token, verify, still_current):
    task, started, _ = identity
    ledger_key = "pipeline_item_holds:v1:2"
    receipt_key = "onebase_fix_quota_hold_resolution:v1:2:2277"
    def setting(key):
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    existing = setting(receipt_key)
    if existing is not None:
        receipt = json.loads(existing)
        require(receipt["hold_sha256"] == auth["record_sha256"], "another operator resolution exists")
        return receipt
    # Do not hold a writer lock over the read-only status process or local HTTP.
    measured = admission_state(db, token)
    budget = verify()
    db.execute("BEGIN IMMEDIATE")
    try:
        require(admission_state(db, token) == measured and still_current(), "admission changed during live verification")
        require(setting(receipt_key) is None, "another operator resolution was recorded")
        origin = db.execute("SELECT started_at,status,verdict,result FROM tasks WHERE id=? AND series_id=2",
                            (auth["task_id"],)).fetchone()
        require(origin and origin[:3] == (auth["started_at"], "completed", "НЕ СМОГ")
                and sha(origin[3].encode()) == auth["result_sha256"] and task != auth["task_id"],
                "historical FIX report or occurrence changed")
        raw = setting(ledger_key)
        holds = json.loads(raw or "{}")
        held = holds.get("2277")
        require(isinstance(held, dict) and set(held) == {"at", "fingerprint", "task_id", "reason"}
                and record_digest(held) == auth["record_sha256"] and held["task_id"] == auth["task_id"]
                and 0 <= time.time() - held["at"] < 86400, "enrolled hold is no longer active")
        base = json.loads(setting("pipeline_item_baseline:v1:2") or "{}")
        require((base.get("task_id"), base.get("attempt_started_at")) == (task, started)
                and (base.get("states") or {}).get("2277") == held["fingerprint"]
                and (base.get("error_states") or {}).get("2277") == held["fingerprint"],
                "fresh FIX baseline does not match the held target")
        limits = budget["decision"]["github_rate_limit"]
        now = time.time()
        require(0 <= now - budget["rate_observed_at"] < 60 and 0 <= now - token["generated_at"] < 300
                and set(limits) == {"core", "graphql", "search"} and all(item["reset"] > now for item in limits.values()),
                "live budget expired before reconciliation")
        del holds["2277"]
        saved = db.execute("UPDATE settings SET value=? WHERE key=? AND value=?",
                           (json.dumps(holds, ensure_ascii=False), ledger_key, raw))
        require(saved.rowcount == 1, "hold ledger changed")
        receipt = dict(state="released_for_next_election", number=2277, task_id=task, started_at=started,
                       hold_sha256=auth["record_sha256"], original_task=auth["task_id"],
                       budget_receipt_id=budget["receipt_id"], product_mutation_authorized=False)
        db.execute("INSERT INTO settings(key,value) VALUES (?,?)", (receipt_key, json.dumps(receipt)))
        db.commit()
        return receipt
    except BaseException:
        db.rollback()
        raise


def run(config, sign, source):
    guard, inst, claim, budget = load_installed(config, sign)
    manifest = inst.config["quota_hold_recovery"]
    auth = json.loads(guard.pinned_bytes(manifest["path"], manifest["sha256"]))
    historical_evidence(guard, inst, claim, auth)
    identity = inst.identity()
    inst.verify_worker()
    raw = inst.prepush.private(inst.root, source).read_bytes()
    value = json.loads(raw)
    token = inst.prepush.source_token(value, *identity[:2])
    config_bytes = inst.profiles_path.read_bytes()
    def still_current():
        return (inst.identity() == identity and inst.profiles_path.read_bytes() == config_bytes
                and claim.readback() == {"claimed": False, "decision": int(auth["owner_id"])})
    def verify():
        require(value["state"] == "reused" and inst.checked_origin(value, identity)["source_sha256"] == sha(raw)
                and value["fix_pr_heads"].get("2277") == claim.HEAD, "original cache did not witness this target")
        require(inst.prepush.current_fix_token(2277, claim.HEAD, report=inst.current_report()) == token,
                "FIX publication changed")
        ready = budget()
        inst.prepush.budget_now(ready, *identity[:2], token["profile_hash"], time.time(), series_id=inst.series)
        require(ready["effective_policy_sha256"] == inst.config["budget_policy_sha256"], "different live budget policy")
        return ready
    with closing(sqlite3.connect(inst.db.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
        return resolve(db, auth, identity, token, verify, still_current)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--config-sha", required=True)
    parser.add_argument("--source-receipt", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = run(args.config, args.config_sha, args.source_receipt)
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError, URLError) as exc:
        print(json.dumps({"state": "unresolved", "reason": str(exc), "product_mutation_authorized": False}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
