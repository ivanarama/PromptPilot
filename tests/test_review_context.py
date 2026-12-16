import json
import subprocess
import sys
from pathlib import Path

import pytest

from promptpilot import review_context as ctx


def test_pinned_history_requires_an_added_reference_and_verified_patch(tmp_path, monkeypatch):
    target = {"repository": "owner/repo", "head": "a"*40, "number": 47}
    entry = {"number": 47, "ranges": {"file.go": [[1, 1]]}}
    settings = {"repository": target["repository"], "repository_dir": str(tmp_path),
                "targets": {target["head"]: entry}}
    path = tmp_path / "prepared-review-context.json"
    path.write_text(json.dumps(settings))
    original = ctx.plan_for(tmp_path, target)
    entry["history_prs"] = {"42": ["file.go"]}
    path.write_text(json.dumps(settings))
    plan = ctx.plan_for(tmp_path, target)
    assert plan[2] != original[2]
    monkeypatch.setattr(ctx, "_load", lambda *a: ("a"*40, ["new"]))
    pr = {"number": 42, "base": {"repo": {"full_name": "owner/repo"}}, "merged": True,
          "head": {"sha": "c"*40}, "merge_commit_sha": "b"*40}
    patch = "@@ -1 +1 @@\n-old\n+new"
    commit = {"sha": "b"*40, "parents": [{"sha": "d"*40}, {"sha": "c"*40}],
              "files": [{"filename": "file.go", "patch": patch, "status": "modified",
                         "additions": 1, "deletions": 1}, {"filename": "secret", "patch": "private"}]}
    calls = []

    def github(endpoint):
        calls.append(endpoint)
        return {"repos/owner/repo/pulls/42": pr,
                f"repos/owner/repo/commits/{'b'*40}?per_page=100": commit}[endpoint]

    monkeypatch.setattr(ctx, "_github", github)
    for diff in ("-#42", "+other/repo#42", "+#421", "+#43"):
        with pytest.raises(ValueError):
            ctx.prepare(plan, target, tmp_path, tmp_path, diff)
    assert not calls
    pr["merged"] = False
    with pytest.raises(ValueError):
        ctx.prepare(plan, target, tmp_path, tmp_path, "+See #42")
    pr["merged"] = True
    commit["files"][0]["deletions"] = 2
    with pytest.raises(ValueError):
        ctx.prepare(plan, target, tmp_path, tmp_path, "+See #42")
    commit["files"][0]["deletions"] = 1
    source, _, journal = ctx.prepare(plan, target, tmp_path, tmp_path, "+See #42")
    assert source["PR #42 file.go"] == [patch]
    assert "private" not in (tmp_path / "sources.json").read_text()
    assert json.loads(journal.read_bytes())["history"]["PR #42 file.go"]["before"] == "d"*40
    with pytest.raises(FileExistsError):
        ctx.prepare(plan, target, tmp_path, tmp_path, "+See #42")
    entry["history_prs"] = {"42": ["other.go"]}
    path.write_text(json.dumps(settings))
    with pytest.raises(ValueError):
        ctx.plan_for(tmp_path, target)


def test_pinned_source_and_duplicate_claim(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args]).decode().strip()

    git("init", "-q")
    path = tmp_path / "file.go"
    path.write_bytes(b"one\ntwo\n")
    git("add", "file.go")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgSign=false",
        "commit", "-qm", "test")
    head = git("rev-parse", "HEAD")
    path.write_bytes(b"dirty\n")
    target = dict(repository="example/repo", number=42, head=head)
    entry = dict(number=42, ranges={"file.go": [[2, 2]]})
    config = dict(repository="example/repo", repository_dir=str(tmp_path), targets={head: entry})
    (tmp_path / "prepared-review-context.json").write_text(json.dumps(config))
    for field, value in [("head", "b"*40), ("repository", "other/repo"), ("number", 43)]:
        assert ctx.plan_for(tmp_path, {**target, field: value}) is None
    plan = ctx.plan_for(tmp_path, target)
    snippets, option, journal = ctx.prepare(plan, target, tmp_path, tmp_path)
    assert snippets == {"file.go": ["2 two\n"]}
    assert "mcp_servers.review_source=" in option
    assert json.loads(journal.read_bytes())["blobs"]["file.go"] == git("rev-parse", "HEAD:file.go")
    with pytest.raises(FileExistsError):
        ctx.prepare(plan, target, tmp_path, tmp_path)
    with pytest.raises(ValueError):
        ctx._load(tmp_path, head, "../private")
    with pytest.raises(ValueError):
        ctx.prepare((tmp_path, {"file.go": [[1, 3]]}, "other.jsonl"), target, tmp_path, tmp_path)
    assert not (tmp_path / "other.jsonl").exists()


def test_tool_budget_survives_restart(tmp_path):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"allowed": ["first", "needle", "x"*4000]}))
    journal = tmp_path / "journal.jsonl"
    ctx.record(journal, {"event": "prepared"}, create=True)

    def ask(*requests):
        data = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                  "params": {"name": "read_source", "arguments": args}}) + "\n"
                       for i, args in enumerate(requests))
        out = subprocess.check_output([sys.executable, str(Path(ctx.__file__)), str(snapshot), str(journal)],
                                      input=data.encode())
        return [json.loads(line)["result"] for line in out.splitlines()]

    a, b, c = ask({"path": str(journal)}, {"path": "allowed", "count": 36},
                  {"path": "allowed", "needle": "needle"})
    assert a["isError"] and b["isError"] and not c["isError"]
    assert c["content"][0]["text"] == "1 first\n2 needle\n"
    assert ask({"path": "allowed"})[0]["isError"]


@pytest.mark.parametrize("events", [[], ["request", "not_started"], ["audited"],
                                    ["completed"], ["human"], ["provider_error"]])
def test_unconfirmed_or_finished_review_never_retried(tmp_path, events):
    journal = tmp_path / "context-test.jsonl"
    ctx.record(journal, {"event": "prepared"}, create=True)
    for name in events:
        ctx.record(journal, {"event": name})
    assert ctx.next_journal(tmp_path, journal.name) is None
    journal.write_bytes(b"{")
    assert ctx.next_journal(tmp_path, journal.name) is None
