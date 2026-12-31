from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from promptpilot import db, pipeline_insights as pi, pool_sync


@pytest.mark.parametrize("fault", [
    "ok", "short", "manual", "stale", "missing_hold", "wrong_stage", "other_reason",
    "changed", "incomplete", "third_party", "failed", "ambiguous", "old_snapshot",
    "draft", "dirty", "hold", "fork", "removed_ship", "paused_during_read", "operator_pause",
])
def test_pool_bench_recovery_only_wakes_proven_schedule(monkeypatch, fault):
    sha = "a" * 40
    repo = "owner/repo"
    reason = "#3000 — UNSTABLE из-за bench, отсутствует merge-cleanup-intent"
    if fault == "short":
        reason = "#3000 — UNSTABLE из-за bench без merge-cleanup-intent"
    row = dict(id=3, last_task_id=666, paused=True, ended=False, last_verdict="НЕ СМОГ",
               auto_pause_reason=reason)
    held = dict(number=3000, record=dict(stage="merge", head=sha))
    snapshot = dict(repo=repo, captured=999, rows=[[3000, sha, "timestamp", "CLEAN"]])
    run = dict(name="bench", status="completed", conclusion="success", head_sha=sha,
               app=dict(id=15368, slug="github-actions"))
    checks = dict(total_count=1, check_runs=[run])
    pr = dict(number=3000, state="open", draft=False, mergeable=True, mergeable_state="clean",
              base=dict(ref="main", repo=dict(full_name=repo)),
              head=dict(sha=sha, repo=dict(full_name=repo)), updated_at="timestamp",
              labels=[dict(name="reviewed"), dict(name="ship")])
    if fault == "manual":
        row["auto_pause_reason"] = None
    if fault == "other_reason":
        row["auto_pause_reason"] += " и конфликт"
    if fault == "stale":
        snapshot["captured"] = 700
    if fault == "old_snapshot":
        snapshot["captured"] = 990
    if fault == "missing_hold":
        held["number"] = 3001
    if fault == "changed":
        pr["head"]["sha"] = "b" * 40
    if fault == "incomplete":
        snapshot["rows"][0][3] = "BEHIND"
    if fault == "third_party":
        run["app"]["id"] = 1
    if fault == "failed":
        run["conclusion"] = "failure"
    if fault == "ambiguous":
        checks["total_count"] = 2
    if fault == "draft":
        pr["draft"] = True
    if fault == "dirty":
        pr["mergeable_state"] = "dirty"
    if fault == "hold":
        pr["labels"].append(dict(name="hold"))
    if fault == "fork":
        pr["head"]["repo"]["full_name"] = "someone/repo"
    if fault == "removed_ship":
        pr["labels"].pop()
    resumed, reads = [], []
    task = SimpleNamespace(series_id=3, completed_at=datetime.fromtimestamp(990, timezone.utc))
    stage = "fix" if fault == "wrong_stage" else "merge"
    monkeypatch.setattr(db, "is_paused", lambda: fault == "paused_during_read" and bool(reads))
    monkeypatch.setattr(db, "list_series", lambda: [row])
    monkeypatch.setattr(db, "get_task", lambda _: task)
    monkeypatch.setattr(db, "list_pipeline_item_holds", lambda _: dict(holds=[held]))
    monkeypatch.setattr(pi, "_matching_queue", lambda _: (None, dict(repository=repo), dict(id=stage)))

    def read(args):
        reads.append(args)
        return {f"repos/{repo}/commits/{sha}/check-runs?check_name=bench&filter=latest&per_page=100": checks,
                f"repos/{repo}/pulls/3000": pr}[args[0]]

    def resume(sid, tid):
        assert (sid, tid) == (3, 666)
        if fault == "operator_pause":
            return False
        resumed.append((sid, tid))
        return True

    monkeypatch.setattr(pi, "_gh_api_json", read)
    monkeypatch.setattr(db, "resume_resolved_pipeline_blocker", resume)
    expected = fault in {"ok", "short"}
    assert pool_sync.resume_green_bench(repo, snapshot, 1000) is expected
    assert bool(resumed) is expected
    if fault in {"manual", "stale", "old_snapshot", "wrong_stage", "other_reason", "missing_hold", "incomplete"}:
        assert not reads
