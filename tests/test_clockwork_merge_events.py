"""End-to-end routing from GitHub HMAC through the persisted relay projections."""
import hashlib
import hmac
import json
from urllib.request import Request, urlopen

import pytest

from promptpilot import pipeline_events as events
from test_pipeline_events import config, receiver


ROUTES = {"merge": 4, "fix": 2, "review": 3, "owner": 14, "triage": 1}
HEAD, FORK, OLD = "a" * 40, "f" * 40, "c" * 40
REPO = {"id": 123, "full_name": "ivanarama/onebase", "default_branch": "main"}


def deliver(url, cfg, delivery, kind, **payload):
    raw = json.dumps({"repository": REPO, **payload}).encode()
    signature = hmac.new(cfg["webhook_secret"].encode(), raw, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": kind, "X-GitHub-Delivery": delivery, "X-Hub-Signature-256": "sha256=" + signature}
    with urlopen(Request(url + "/github", data=raw, headers=headers), timeout=3) as response:
        assert response.status == 202
        return json.load(response)


def change(seconds, *, head=HEAD, ship=True, state="open", number=12):
    return dict(number=number, state=state, head={"sha": head, "repo": {"id": 777}},
                base={"repo": {"id": 123}}, labels=[{"name": "ship"}] if ship else [],
                updated_at="2026-11-29T00:00:" + f"{seconds:02d}Z")


def link(head, *, number=12, base=123):
    return {"number": number, "head": {"sha": head, "repo": {"id": 777}}, "base": {"repo": {"id": base}}}


def route(cfg, deliveries):
    with events.connect(cfg["database"]) as db:
        result = []
        for delivery in deliveries:
            row = db.execute("SELECT body FROM events WHERE delivery=?", (delivery,)).fetchone()
            result.append(events.plan_wakes(json.loads(row[0]), ROUTES, db=db))
        return result


def test_ship_ci_wakes_across_fork_mixed_associations_and_removal(tmp_path):
    cfg = config(tmp_path)
    events.seed_ship_index(cfg["database"], 123, [], observed_at=1)
    with receiver(cfg) as url:
        deliver(url, cfg, "unrelated-pr", "pull_request", action="opened", pull_request=change(1, ship=False))
        deliver(url, cfg, "add", "pull_request", action="labeled", label={"name": "ship"}, pull_request=change(2))
        deliver(url, cfg, "fork-ci", "workflow_run", action="completed",
                workflow_run={"head_sha": OLD, "pull_requests": [link(FORK, number=33), link(HEAD)]})
        deliver(url, cfg, "empty-links", "check_suite", action="completed",
                check_suite={"head_sha": HEAD, "pull_requests": []})
        deliver(url, cfg, "wrong-ci", "workflow_run", action="completed",
                workflow_run={"head_sha": FORK, "pull_requests": [link(FORK, number=33)]})
        deliver(url, cfg, "remove", "pull_request", action="unlabeled", label={"name": "ship"},
                pull_request=change(4, ship=False))
        deliver(url, cfg, "late", "pull_request", action="labeled", pull_request=change(3))
        deliver(url, cfg, "after-remove", "check_suite", action="completed", check_suite={"head_sha": HEAD})
    results = route(cfg, ["unrelated-pr", "add", "fork-ci", "empty-links", "wrong-ci", "remove", "late", "after-remove"])
    assert [4 in series for series in results] == [False, True, True, True, False, True, False, False]
    assert all(set(series) - {4} == {2, 3, 14} for series in results)


def test_push_and_default_branch_only_when_ship_affected(tmp_path):
    cfg = config(tmp_path)
    events.seed_ship_index(cfg["database"], 123, [dict(number=12, head=HEAD, updated_at=1)], observed_at=2)
    with receiver(cfg) as url:
        deliver(url, cfg, "main", "push", ref="refs/heads/main", before=OLD, after=FORK)
        deliver(url, cfg, "branch", "push", ref="refs/heads/fix", before=HEAD, after=FORK)
        deliver(url, cfg, "tag", "push", ref="refs/tags/build-4", after=HEAD)
        deliver(url, cfg, "unmatched", "push", ref="refs/heads/another", after=FORK)
        deliver(url, cfg, "closed", "pull_request", action="closed", pull_request=change(5, state="closed"))
        deliver(url, cfg, "next-main", "push", ref="refs/heads/main", after=FORK)
    result = route(cfg, ["main", "branch", "tag", "unmatched", "closed", "next-main"])
    assert [4 in wakes for wakes in result] == [True, True, False, False, True, False]


def test_bootstrap_keeps_changes_during_query_and_rejects_older_deliveries(tmp_path):
    cfg = config(tmp_path)
    with receiver(cfg) as url:
        deliver(url, cfg, "closed", "pull_request", action="closed", pull_request=change(7, state="closed"))
        deliver(url, cfg, "during-query", "pull_request", action="opened", pull_request=change(8, number=13, head=FORK))
        deliver(url, cfg, "older", "pull_request", action="opened", pull_request=change(1, number=14, head=OLD))
        deliver(url, cfg, "ci-closed", "check_suite", action="completed", check_suite={"head_sha": HEAD})
        deliver(url, cfg, "ci-open", "check_suite", action="completed", check_suite={"head_sha": FORK})
    route(cfg, ["closed", "during-query"])
    cutoff = events._pr_time("2026-11-29T00:00:04Z")
    assert events.seed_ship_index(cfg["database"], 123,
                                  [dict(number=12, head=HEAD, updated_at=cutoff - 1)], observed_at=cutoff)["state"] == "seeded"
    assert [4 in wakes for wakes in route(cfg, ["older", "ci-closed", "ci-open"])] == [False, False, True]
    assert events.seed_ship_index(cfg["database"], 123, [], observed_at=cutoff + 10)["state"] == "already_seeded"
    assert 4 in route(cfg, ["ci-open"])[0]


def test_legacy_replay_after_upgrade_preserves_original_record(tmp_path):
    cfg = config(tmp_path)
    legacy = dict(event="workflow_run", number=0, head="", repository=REPO["full_name"],
                  repository_id=123, action="completed")
    events.store(cfg["database"], "before", legacy)
    new = dict(legacy, merge={"kind": "check", "heads": [HEAD], "prs": []})
    assert not events.store(cfg["database"], "before", new)[1]
    assert events.queued(cfg["database"])[0]["hint"] == legacy
    changed = dict(new, merge={"kind": "check", "heads": [FORK], "prs": []})
    with pytest.raises(ValueError, match="different content"):
        events.store(cfg["database"], "before", changed)
    events.store(cfg["database"], "after", new)
    assert not events.store(cfg["database"], "after", legacy)[1]
    assert events.queued(cfg["database"])[1]["hint"] == new
    with pytest.raises(ValueError, match="different content"):
        events.store(cfg["database"], "after", dict(new, merge={"kind": "check", "heads": [FORK], "prs": []}))


def test_same_second_heads_and_commit_scoped_checks(tmp_path):
    cfg = config(tmp_path)
    events.seed_ship_index(cfg["database"], 123, [], observed_at=1)
    with receiver(cfg) as url:
        deliver(url, cfg, "add", "pull_request", action="labeled", pull_request=change(2))
        deliver(url, cfg, "sync", "pull_request", action="synchronize", pull_request=change(2, head=FORK))
        for delivery, head, prs in (("related-old", HEAD, []), ("related-new", FORK, []),
                                   ("unrelated", OLD, []), ("same-commit", FORK, [link(FORK, number=77)]),
                                   ("superseded", FORK, [link(OLD)]),
                                   ("foreign", HEAD, [link(HEAD, base=987)])):
            deliver(url, cfg, delivery, "check_suite", action="completed", check_suite={"head_sha": head, "pull_requests": prs})
        deliver(url, cfg, "later", "pull_request", action="synchronize", pull_request=change(3, head=FORK))
        deliver(url, cfg, "expired-alias", "check_suite", action="completed", check_suite={"head_sha": HEAD})
    ids = ["add", "sync", "related-old", "related-new", "unrelated", "same-commit",
           "superseded", "foreign", "later", "expired-alias"]
    assert [4 in wakes for wakes in route(cfg, ids)] == [True, True, True, True, False, True, False, False, True, False]


def test_unknown_check_without_index_and_undated_ship(tmp_path):
    cfg = config(tmp_path)
    with receiver(cfg) as url:
        deliver(url, cfg, "unknown", "workflow_run", action="completed", workflow_run={})
        undated = change(4)
        undated.pop("updated_at")
        deliver(url, cfg, "undated-ship", "pull_request", action="labeled", pull_request=undated)
        deliver(url, cfg, "its-ci", "workflow_run", action="completed", workflow_run={"head_sha": HEAD})
    assert 4 in route(cfg, ["unknown"])[0]
    events.seed_ship_index(cfg["database"], 123, [], observed_at=1)
    assert 4 not in route(cfg, ["unknown"])[0]
    assert all(4 in wakes for wakes in route(cfg, ["undated-ship", "its-ci"]))
