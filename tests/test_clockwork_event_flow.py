"""Regression coverage from signed delivery through the Mac's native wake callbacks."""
from datetime import datetime, timezone
import json
import subprocess
import time
from urllib.request import Request, urlopen

import pytest

from promptpilot import pipeline_events as events
from test_pipeline_events import config, receiver, signed


def post(url, cfg, delivery, event, **data):
    payload = {"repository": {"id": cfg["repository_id"], "full_name": cfg["repository"]}, **data}
    raw = json.dumps(payload).encode()
    request = Request(url + "/github", data=raw, headers=signed(raw, cfg, delivery, event))
    with urlopen(request, timeout=3) as response:
        assert response.status == 202


def test_signed_bursts_wake_merge_only_when_ship_pr_is_affected(tmp_path):
    cfg = config(tmp_path)
    local = str(tmp_path / "mac.db")
    events.seed_ship_index(local, cfg["repository_id"], [], observed_at=int(time.time()) - 20)
    epoch = []
    wakes = []
    routes = {"fix": 2, "review": 3, "merge": 4, "owner": 14}
    sha = "a" * 40
    pr_head = {"sha": sha, "repo": {"id": 456}}
    pr_base = {"ref": "main", "repo": {"id": cfg["repository_id"]}}
    link = {"number": 42, "head": pr_head, "base": pr_base}
    suite = {"status": "completed", "conclusion": "success", "head_sha": sha, "pull_requests": [link]}

    def consume(url, expected_count):
        read = dict(cfg, database=local, relay_url=url)
        assert events.pull_once(read) == expected_count
        before = len(epoch)
        wakes.clear()
        result = events.apply_outbox(
            local, lambda: epoch.append(1), lambda s: wakes.append(s) or {"accepted": True},
            paused=lambda: False, repository=cfg["repository"], repository_id=cfg["repository_id"], routes=routes,
        )
        assert result["applied"] == expected_count and len(epoch) == before + 1
        assert len(wakes) == len(set(wakes))
        assert not events.queued(local)
        return set(wakes)

    with receiver(cfg) as url:
        post(url, cfg, "ci-1", "check_suite", action="completed", check_suite=suite)
        post(url, cfg, "ci-2", "check_suite", action="completed", check_suite=suite)
        assert consume(url, 2) == {2, 3, 14}

        updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        pr = dict(number=42, head=pr_head, base=pr_base, updated_at=updated,
                  state="open", labels=[{"name": "ship"}])
        post(url, cfg, "label", "pull_request", action="labeled", label={"name": "ship"}, pull_request=pr)
        post(url, cfg, "ci-3", "check_suite", action="completed", check_suite=suite)
        assert consume(url, 2) == {2, 3, 4, 14}

        post(url, cfg, "ci-4", "check_suite", action="completed", check_suite=suite)
        assert consume(url, 1) == {2, 3, 4, 14}


def test_seed_uses_all_pages_and_refuses_partial_membership(tmp_path, monkeypatch):
    cfg = dict(config(tmp_path), relay_url="https://relay.example")
    pr = {"number": 27, "headRefOid": "a" * 40, "updatedAt": "2026-01-01T00:00:00Z"}
    repo = {"databaseId": cfg["repository_id"], "nameWithOwner": cfg["repository"]}
    def page(next_page, nodes):
        connection = {"nodes": nodes, "pageInfo": {"hasNextPage": next_page, "endCursor": "cursor"}}
        return {"data": {"repository": dict(repo, pullRequests=connection)}}
    pages = [page(True, [pr])]
    def query(cmd, **kwargs):
        assert "--paginate" in cmd and "--slurp" in cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps(pages).encode())
    monkeypatch.setattr(subprocess, "run", query)
    with pytest.raises(ValueError, match="pagination"):
        events.seed_open_ship_prs(cfg)
    assert not (tmp_path / "events.db").exists()
    pages.append(page(False, [dict(pr, number=29)]))
    assert events.seed_open_ship_prs(cfg)["open_ship_prs"] == 2
