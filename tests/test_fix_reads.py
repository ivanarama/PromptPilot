import json
import sys

import pytest

from promptpilot import fix_reads, pipeline_insights
from promptpilot.project_pipeline import PipelineError


class Reader:
    def __init__(self):
        self.calls = []
        self.pr = {"number": 42, "state": "open", "maintainer_can_modify": False,
                   "base": {"repo": {"full_name": fix_reads.REPOSITORY}, "ref": "main"},
                   "head": {"repo": {"full_name": fix_reads.REPOSITORY}, "ref": "topic",
                            "sha": "a" * 40, "maintainer_can_modify": True}}

    def json(self, *args):
        self.calls.append(args)
        return self.pr

    def graphql_page(self, owner, name, number, cursor):
        self.calls.append((owner, name, number, cursor))
        end = cursor is not None
        pr = {"headRefOid": "a" * 40, "state": "OPEN", "baseRefName": "main",
              "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}},
              "timelineItems": {"edges": [{"cursor": "b" if end else "a", "node": {}}],
                                "updatedAt": "2026-12-19T00:00:00Z",
                                "pageInfo": {"hasNextPage": not end, "endCursor": "a"}}}
        return {"data": {"repository": {"pullRequest": pr}}}


def test_pr_permission_is_root_boolean_only():
    gh = Reader()
    result = fix_reads.read(gh, 42, "pr")
    assert result["maintainerCanModify"] is False
    assert result["mutation_authorized"] is False
    assert gh.calls == [("api", "repos/ivanarama/onebase/pulls/42")]
    del gh.pr["maintainer_can_modify"]
    with pytest.raises(PipelineError):
        fix_reads.read(gh, 42, "pr")
    gh.pr["maintainer_can_modify"] = "false"
    with pytest.raises(PipelineError):
        fix_reads.read(gh, 42, "pr")


def test_timeline_reads_all_pages_twice():
    gh = Reader()
    result = fix_reads.read(gh, 42, "timeline")
    assert result["mutation_authorized"] is False
    assert len(result["timeline"]["edges"]) == 2
    assert gh.calls == [("ivanarama", "onebase", 42, c) for c in [None, "a"] * 2]


def test_changed_timeline_exits_without_snapshot(monkeypatch, capsys):
    class Changed(Reader):
        def graphql_page(self, *args):
            data = super().graphql_page(*args)
            if len(self.calls) > 2:
                data["data"]["repository"]["pullRequest"]["headRefOid"] = "b" * 40
            return data

    monkeypatch.setattr(fix_reads, "GitHub", Changed)
    monkeypatch.setattr(sys, "argv", ["fix_reads", "timeline", "42"])
    assert fix_reads.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["mutation_authorized"] is False
    assert "changed" in out["error"] and "timeline" not in out


@pytest.mark.parametrize("repository,stage,enabled", [
    (fix_reads.REPOSITORY, "fix-pr", True), ("other/repo", "fix-pr", False),
    (fix_reads.REPOSITORY, "fix-issue", False)])
def test_reads_only_for_signed_onebase_pr(repository, stage, enabled):
    envelope = {"preflight": {"handoff": {"repository": repository,
                "target": {"stage": stage, "number": 42}}},
                "command": [sys.executable, "-m", "promptpilot.project_pipeline", "next", "fix"]}
    prompt = pipeline_insights._fix_target_prompt(envelope, "skill")
    rendered = json.loads(prompt.split("```json\n")[1].split("\n```")[0])
    for kind in ("pr", "timeline"):
        key = kind + "_read_command"
        if enabled:
            assert rendered[key] == [sys.executable, "-m", "promptpilot.fix_reads", kind, "42"]
        else:
            assert key not in rendered


def test_second_review_keeps_full_history_and_uses_current_head(monkeypatch):
    from promptpilot import project_pipeline as pp
    head = 'a'*40
    edges = []
    def add(kind, **data):
        edges.append(dict(cursor=str(len(edges)), node=dict(__typename=kind, **data)))
    def comment(body):
        add("IssueComment", id=str(len(edges)), author=dict(login="ivanarama"), lastEditedAt=None,
            fullDatabaseId=str(len(edges)), body=body)
    add("PullRequestCommit", id="old", commit=dict(oid='b'*40))
    comment("first round")
    add("PullRequestCommit", id="new", commit=dict(oid=head))
    comment("prior FIX report")
    add("UnlabeledEvent")
    timeline = dict(headRefOid=head, edges=edges, labelsComplete=True, updatedAt="t")
    epoch = pp.epoch(timeline, "ivanarama")["hash"]
    comment(f"Reviewed-SHA: {head}\nOutcome-Label: changes-requested\n<!-- pp:review pp:tail=0 -->")
    comment(f"<!-- pp:review-claim {head} review-comment=5 epoch-sha256={epoch} -->")
    add("LabeledEvent")
    comment(f"<!-- pp:head-reviewed {head} review-comment=5 claim=6 epoch-sha256={epoch} -->")
    monkeypatch.setattr(fix_reads, "stable_timeline", lambda *_: timeline)
    out = fix_reads.read(Reader(), 42, "timeline")
    assert out["current_epoch"]["completion"]["review_id"] == 5
    assert len(out["timeline"]["edges"]) == 9 and not out["mutation_authorized"]
    add("CommentDeletedEvent")
    assert "epoch_error" in fix_reads.read(Reader(), 42, "timeline")
