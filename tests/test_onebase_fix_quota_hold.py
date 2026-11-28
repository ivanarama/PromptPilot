import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from tools import onebase_fix_cache_guard as guard, onebase_fix_prepush as pre, onebase_fix_quota_hold as hold


def setup_operator(tmp_path, monkeypatch):
    database = tmp_path / "test.db"
    now = time.time()
    task, started = 19, "2026-11-29T00:00:00+00:00"
    record = {"at": now - 300, "fingerprint": "a" * 64, "task_id": 8, "reason": "typed budget hold"}
    other = {"at": now, "reason": "manual"}
    ledger = {"2277": record, "2280": other}
    baseline = {"task_id": task, "attempt_started_at": started, "states": {"2277": record["fingerprint"]},
                "error_states": {"2277": record["fingerprint"]}}
    with sqlite3.connect(database) as db:
        db.executescript("""
        CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE tasks(id INTEGER PRIMARY KEY,series_id,started_at,status,verdict,result);
        CREATE TABLE pipeline_target_reservations(repository,number,head,task_id,task_started_at,expires_at);
        """)
        db.executemany("INSERT INTO settings VALUES(?,?)", [
            ("pipeline_item_holds:v1:2", json.dumps(ledger)), ("pipeline_item_baseline:v1:2", json.dumps(baseline))])
        db.execute("INSERT INTO tasks VALUES(8,2,'old','completed','НЕ СМОГ','historical report')")
    number, head = 2277, "b" * 40
    scope = {"pr": number, "head": head, "owner_id": "13"}
    auth = dict(schema="onebase-enrolled-quota-hold-v1", number=number, head=head, owner_id="13", task_id=8,
                started_at="old", run_dir=str(tmp_path / "origin"), record_sha256=hold.record_digest(record),
                result_sha256=hold.sha(b"historical report"), files={})
    folder = Path(auth["run_dir"])
    folder.mkdir()
    refusal = {"state": "refused", "reason": "running FIX budget is unavailable: rate_window_expired"}
    stop = dict(task_id=8, task_started_at="old", pr=number, source=head, decision_id=13,
                terminal_gate="passive_source_observer", **refusal, worktree_created=False,
                lint_claimed=False, product_checks_executed=False, github_mutations=False)
    proof = {"review_id": 1, "review_node": "r", "claim_id": 2, "claim_node": "c", "completion_id": 3,
             "completion_node": "d", "outcome": "needs-decision"}
    selected = dict(task_id=8, task_started_at="old", number=2277, head=head, owner="FIX", decision_id="13",
                    decision_sha256="d" * 64, epoch="e" * 64, proof=proof)
    for filename, value in (("selection.json", selected), ("stopped.json", stop), ("source-observer.stdout.json", refusal)):
        raw = json.dumps(value).encode()
        (folder / filename).write_bytes(raw)
        auth["files"][filename] = hold.sha(raw)
    manifest = tmp_path / "enrollment.json"
    manifest.write_text(json.dumps(auth))
    identity = (task, started, "binding")
    token = {"profile_hash": "f" * 64, "generated_at": now}
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"state": "reused", "fix_pr_heads": {"2277": head}}))
    ready = dict(ready=True, state="ready", proof_kind="running", budget_observation_scope="running-budget-policy-v4",
                 profile_id="onebase", queue_id="fix", series_id=2, profile_hash=token["profile_hash"],
                 task_id=task, started_at=started, mutable_admission_granted=False, native_admission_granted=False,
                 decision={"allowed": True, "budget_route": "skill", "github_rate_limit": {
                     name: {"reset": now + 100} for name in ("core", "graphql", "search")}},
                 receipt_id="freshbudget", rate_observed_at=now, generated_at=now, effective_policy_sha256="p")
    inst = guard.Installation.__new__(guard.Installation)
    inst.series, inst.root, inst.db = 2, tmp_path, database
    inst.profiles_path = manifest
    inst.config = {"budget_policy_sha256": "p", "lint_source_scope": scope,
                   "quota_hold_recovery": {"path": str(manifest), "sha256": hold.sha(manifest.read_bytes())}}
    inst.prepush = SimpleNamespace(private=pre.private, selected=pre.selected, budget_now=pre.budget_now,
                                   source_token=lambda *_: token, current_fix_token=lambda *_, **__: token,
                                   REPO=pre.REPO)
    inst.verify_worker = lambda: None
    inst.identity = lambda: identity
    inst.current_report = lambda: {}
    inst.checked_origin = lambda *_: {"source_sha256": hold.sha(source.read_bytes())}
    claim = SimpleNamespace(HEAD=head, BODY=selected["decision_sha256"], PROOF=proof, EPOCH=selected["epoch"],
                            readback=lambda: {"claimed": False, "decision": 13})
    state = SimpleNamespace(ready=lambda: ready)
    monkeypatch.setattr(hold, "load_installed", lambda *_: (guard, inst, claim, state.ready))
    return SimpleNamespace(**locals())


def test_enrolled_quota_hold_is_only_released_for_the_next_election(tmp_path, monkeypatch):
    f = setup_operator(tmp_path, monkeypatch)
    result = hold.run(None, "", f.source)
    assert result["state"] == "released_for_next_election"
    assert result["product_mutation_authorized"] is False
    assert hold.run(None, "", f.source) == result
    with sqlite3.connect(f.database) as db:
        raw, = db.execute("select value from settings where key='pipeline_item_holds:v1:2'").fetchone()
        assert json.loads(raw) == {"2280": f.other}
    with pytest.raises(ValueError, match="later ordinary"):
        f.inst.check_target(f.identity, 2277, f.head)
    f.inst.check_target((20, "next", "binding"), 2277, f.head)


@pytest.mark.parametrize("change", ["stale", "reset", "head", "history", "other_record", "baseline", "race", "claimed"])
def test_refusal_preserves_hold_and_creates_no_release(tmp_path, monkeypatch, change):
    f = setup_operator(tmp_path, monkeypatch)
    with sqlite3.connect(f.database) as db:
        if change == "history":
            db.execute("UPDATE tasks SET result='changed' WHERE id=8")
        if change == "baseline":
            f.baseline["error_states"] = {}
            db.execute("UPDATE settings SET value=? WHERE key='pipeline_item_baseline:v1:2'", (json.dumps(f.baseline),))
        if change == "other_record":
            f.record["reason"] += " manual decision"
            db.execute("UPDATE settings SET value=? WHERE key='pipeline_item_holds:v1:2'", (json.dumps(f.ledger),))
    if change == "stale":
        f.ready["rate_observed_at"] -= 100
    if change == "reset":
        f.ready["decision"]["github_rate_limit"]["core"]["reset"] = 1
    if change == "head":
        f.source.write_text(json.dumps({"state": "reused", "fix_pr_heads": {"2277": "0" * 40}}))
    if change == "claimed":
        f.claim.readback = lambda: {"claimed": True, "decision": 13}
    if change == "race":
        def race():
            with sqlite3.connect(f.database) as other:
                other.execute("INSERT INTO settings VALUES('pipeline_insights_cache_epoch:v1','new')")
            return f.ready
        f.state.ready = race
    with pytest.raises(ValueError):
        hold.run(None, "", f.source)
    with sqlite3.connect(f.database) as db:
        raw, = db.execute("select value from settings where key='pipeline_item_holds:v1:2'").fetchone()
        assert json.loads(raw) == f.ledger
        assert not db.execute("select 1 from settings where key like 'onebase_fix_quota_hold_%'").fetchone()
