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
    assert ("сразу после финализации" in prompt and "требования CI сохраняются" in prompt) == (
        repository == fix_reads.REPOSITORY)
    rendered = json.loads(prompt.split("```json\n")[1].split("\n```")[0])
    if repository == fix_reads.REPOSITORY and stage == "fix-issue":
        assert rendered["related_read_command"] == [sys.executable, "-m", "promptpilot.fix_reads", "related", "42"]
    else:
        assert "related_read_command" not in rendered
    for kind in ("pr", "timeline"):
        key = kind + "_read_command"
        if enabled:
            assert rendered[key] == [sys.executable, "-m", "promptpilot.fix_reads", kind, "42"]
        else:
            assert key not in rendered


def test_related_reads_every_page_and_uses_local_matching():
    class Listing:
        def json(self, *args):
            assert args == ("api","--paginate","--slurp","repos/ivanarama/onebase/pulls?state=open&per_page=100")
            return [[dict(number=8,state="open",title="#420",body=None)],
                    [dict(number=9,state="open",title="title",body="Closes #42."),
                     dict(number=6,state="open",title="Fix #42",body=None)]]
    result = fix_reads.read(Listing(),42,"related")
    assert result["related"] == [6,9] and result["openCount"] == 3 and result["pages"] == 2
    assert result["mutation_authorized"] is False


@pytest.mark.parametrize("raw", [[],[{}],[[{"number":1}]],[[dict(number=2,state="open",title="",body=None)]*2]])
def test_related_rejects_incomplete_listing(raw):
    class Listing:
        def json(self,*args):
            return raw
    with pytest.raises(PipelineError):
        fix_reads.read(Listing(),42,"related")


def test_source_review_pins_both_parents_and_uses_the_canonical_epoch(monkeypatch):
    from promptpilot import base_sync_carry as carry
    old, base, head = "a"*40, "b"*40, "c"*40
    snapshot = dict(state="OPEN", labelsComplete=True, headRefOid=head, baseRefName="main", isDraft=False)
    class Source:
        def json(self,*args):
            assert args == ("api","repos/ivanarama/onebase/commits/"+head)
            return dict(sha=head,parents=[dict(sha=old),dict(sha=base)])
    def facts(data, trusted, previous, current, parent):
        assert (data,trusted,previous,current,parent)==(snapshot,"ivanarama",old,head,base)
        return dict(from_info=dict(hash="e"*64,anchor_id="reset"),from_proof=dict(review_id=5))
    monkeypatch.setattr(fix_reads, "stable_timeline", lambda *args: snapshot)
    monkeypatch.setattr(carry, "timeline_facts", facts)
    result = fix_reads.source_review(Source(),42,head)
    assert result["anchor"]=="reset" and result["epoch"]=="e"*64 and not result["mutation_authorized"]
    snapshot["headRefOid"] = "f"*40
    with pytest.raises(PipelineError):
        fix_reads.source_review(Source(),42,head)


@pytest.mark.parametrize("case", [
    "orphan", "claimed", "committed", "duplicate", "edited", "untrusted", "deleted", "hold",
    "wrong_claim", "wrong_ship", "wrong_parent", "wrong_intent", "override", "blocked", "regular",
])
def test_integration_review_only_recovers_exact_current_transaction(monkeypatch, case):
    from promptpilot import project_pipeline as pp
    old, base, head = "a"*40, "b"*40, "c"*40
    edges = []
    snapshot = dict(state="OPEN", labelsComplete=True, headRefOid=head, baseRefName="main",
                    isDraft=False, edges=edges, labels=["reviewed", "ship"])

    def add(kind, **data):
        edges.append(dict(cursor=str(len(edges)), node=dict(
            __typename=kind, id=str(len(edges)), **data)))

    def comment(body):
        add("IssueComment", author=dict(login="ivanarama"), lastEditedAt=None,
            fullDatabaseId=str(len(edges)), body=body)

    def conclusion(sha, label="reviewed"):
        comment(f"Reviewed-SHA: {sha}\nOutcome-Label: {label}\n<!-- pp:review pp:tail=0 -->")

    add("PullRequestCommit", commit=dict(oid=old))
    previous = pp.epoch(dict(snapshot, headRefOid=old), "ivanarama")["hash"]
    conclusion(old)
    comment(f"<!-- pp:review-claim {old} review-comment=1 epoch-sha256={previous} -->")
    comment(f"<!-- pp:head-reviewed {old} review-comment=1 claim=2 epoch-sha256={previous} -->")
    add("LabeledEvent", label=dict(name="ship"), actor=dict(login="ivanarama"))
    comment(f"<!-- pp:base-sync-intent from={old} base={base} review-comment=1 claim=2 "
            f"completion={33 if case=='wrong_intent' else 3} ship-event=4 previous=none -->")
    add("PullRequestCommit", commit=dict(oid=head))
    comment(f"<!-- pp:base-sync-done intent=5 from={old} to={head} base={base} previous=none "
            f"ship-event={44 if case=='wrong_ship' else 4} -->")
    current = pp.epoch(snapshot, "ivanarama")["hash"]
    if case != "regular":
        conclusion(head, "changes-requested" if case == "blocked" else "reviewed")
    if case == "edited":
        edges[-1]["node"]["lastEditedAt"] = "now"
    if case == "untrusted":
        edges[-1]["node"]["author"]["login"] = "other"
    if case == "duplicate":
        conclusion(head)
    if case == "override":
        comment("pp:review-again")
    if case == "deleted":
        add("CommentDeletedEvent")
    if case == "hold":
        snapshot["labels"].append("hold")
    if case in ("claimed", "committed", "wrong_claim"):
        comment(f"<!-- pp:review-claim {head} review-comment={9 if case=='wrong_claim' else 8} "
                f"epoch-sha256={current} -->")
    if case == "committed":
        comment(f"<!-- pp:head-reviewed {head} review-comment=8 claim=9 epoch-sha256={current} -->")

    class Source:
        def json(self, *args):
            return dict(sha=head, parents=[dict(sha=old), dict(sha="d"*40 if case=="wrong_parent" else base)])
    monkeypatch.setattr(fix_reads, "stable_timeline", lambda *_: snapshot)
    if case in ("regular", "untrusted"):
        result = fix_reads.source_review(Source(), 42, head, inspect_current=True)
        assert result["scope"] == "source-review-timeline-only" and "pending" not in result
    elif case in ("orphan", "claimed"):
        with pytest.raises(PipelineError, match="not a carry"):
            fix_reads.source_review(Source(), 42, head)
        result = fix_reads.source_review(Source(), 42, head, inspect_current=True)
        assert result["scope"] == "current-review-recovery-only" and "proof" not in result
        assert result["pending"] == dict(review=8, claim=9 if case=="claimed" else None,
                                         epoch=current, anchor="6", intent=5, done=7)
        assert result["mutation_authorized"] is False
    else:
        with pytest.raises(PipelineError):
            fix_reads.source_review(Source(), 42, head, inspect_current=True)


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
