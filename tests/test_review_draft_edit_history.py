"""A draft test-build link correction must preserve the lifetime REVIEW fence."""

import copy

import pytest

from promptpilot import project_pipeline as pp
from promptpilot.review_routing_adapter import journal_directory
from promptpilot.review_routing_journal import Journal
from promptpilot.review_routing_policy import require_legacy
from promptpilot.review_routing_wire import render
from tests.test_pipeline_replicas import _candidate, _health
from tests.test_project_pipeline import HEAD, edge, trusted_comment
from tests.test_review_routing_wire import publication


CONFIG = {"repository": "owner/repo", "trusted_account": "owner", "base_branch": "main",
          "fallback_handoff": "target-v1", "review_completion_gate": "target-v1"}
PR = 42
CREATED = "2026-11-24T12:58:36Z"
EDITED = "2026-11-24T13:04:52Z"
READY = "2026-11-25T17:46:04Z"
AFTER_READY = "2026-11-26T13:04:52Z"


def build_note(run, artifact, commit):
    # The edit on OneBase #2751 updated all three references to the new build.
    root = "https://github.com/owner/repo"
    return (f"[Ubuntu archive]({root}/actions/runs/{run}/artifacts/{artifact}) "
            f"· commit `{commit[:8]}`\n\n"
            f"[Setup guide]({root}/blob/{commit}/docs/ubuntu-domain-login.md).\n"
            f"[Test run]({root}/actions/runs/{run}).")


ORIGINAL = build_note("45398289989", "14921762984", "18c2b2bf47363395ae94f5d7ffee002d26d305f5")
UPDATED = build_note("45399215149", "14922941540", "ae9891fd707561a6b20a3c110ab85bfbd31941a6")


class HistoryPeer:
    """Serve the two GitHub projections independently, including repeated reads."""

    def __init__(self):
        comment = trusted_comment("comment-cursor", 7132174892, UPDATED)
        self.comment = comment["node"]
        self.comment.update(createdAt=CREATED, lastEditedAt=EDITED)
        self.revisions = [
            {"id": f"edit-{i}", "editedAt": stamp, "deletedAt": None,
             "editor": {"login": "owner"}, "diff": text}
            for i, (stamp, text) in enumerate(((EDITED, UPDATED), (CREATED, ORIGINAL)))
        ]
        self.edits = {"totalCount": 2, "pageInfo": {"hasNextPage": False},
                      "nodes": self.revisions}
        self.comment["userContentEdits"] = self.edits
        self.ready = edge("ready-cursor", "ReadyForReviewEvent", id="ready-node",
                          createdAt=READY, actor={"login": "owner"})
        self.events = [
            edge("initial-commit", "PullRequestCommit", id="commit-node"), comment, self.ready,
            edge("reference", "CrossReferencedEvent", id="ref-node"),
        ]
        self.state = "OPEN"
        self.change_observation = lambda _: None
        self.reads = 0

    def graphql_page(self, owner, name, number, cursor):
        assert (owner, name, number, cursor) == ("owner", "repo", PR, None)
        events = [copy.deepcopy(x) for x in self.events
                  if x["node"]["__typename"] in ("IssueComment", "CommentDeletedEvent")]
        for item in events:
            item["node"].pop("userContentEdits", None)
        events.append(edge("anchor", "PullRequestCommit", id="head-commit", commit={"oid": HEAD}))
        pr = {"headRefOid": HEAD, "baseRefOid": "b" * 40, "baseRefName": "main",
              "state": self.state, "isDraft": False,
              "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}},
              "timelineItems": {"pageInfo": {"hasNextPage": False}, "edges": events,
                                "updatedAt": READY}}
        return {"data": {"repository": {"pullRequest": pr}}}

    def json(self, *args, input_value):
        assert args == ("api", "graphql", "--input", "-")
        assert "PreReadyEditHistory" in input_value["query"] and "userContentEdits" in input_value["query"]
        variables = input_value["variables"]
        assert (variables["owner"], variables["name"], variables["number"]) == ("owner", "repo", PR)
        self.reads += 1
        offset = 0 if variables["cursor"] is None else next(
            i + 1 for i, item in enumerate(self.events) if item["cursor"] == variables["cursor"]
        )
        events = copy.deepcopy(self.events[offset:offset + 100])
        pr = {"id": "PR-42", "number": PR, "createdAt": "2026-11-23T08:08:56Z",
              "headRefOid": HEAD, "state": self.state, "isDraft": False,
              "timelineItems": {"totalCount": len(self.events), "edges": events,
                                "pageInfo": {"hasNextPage": offset + len(events) < len(self.events),
                                             "endCursor": events[-1]["cursor"]}}}
        self.change_observation(pr)
        return {"data": {"repository": {"nameWithOwner": "owner/repo", "pullRequest": pr}}}


@pytest.fixture
def peer(tmp_path, monkeypatch):
    monkeypatch.setenv("PP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PP_PIPELINE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE", str(tmp_path / "lease.key"))
    monkeypatch.setenv("PP_PIPELINE_REPLICAS", "1")
    monkeypatch.setattr(pp, "run_health", lambda *_a, **_k: _health(_candidate(PR, HEAD)))
    return HistoryPeer()


def test_draft_build_reference_edit_reaches_independent_content_review(peer):
    selected = pp.next_review(peer, CONFIG)
    assert selected["action"] == "audit", selected
    assert selected["target"]["number"] == PR
    require_legacy(peer, CONFIG, PR)
    assert peer.reads >= 4  # Admission and the downstream fence each read stable edit evidence.


def assert_fenced(peer):
    selected = pp.next_review(peer, CONFIG)
    assert (selected["action"], selected["number"]) == ("wait", PR)
    with pytest.raises(pp.PipelineError, match="existing or uncertain trusted history"):
        require_legacy(peer, CONFIG, PR)


@pytest.mark.parametrize("field,value", [
    ("diff", ORIGINAL + "\n<!-- pp:review-routing-v1: destroyed publication -->"),
    ("diff", ORIGINAL.replace("Setup guide", "Change the product contract")),
    ("diff", ORIGINAL.replace("github.com/owner/repo/actions", "github.com/other/repo/actions")),
    ("diff", None),
    ("editor", None),
    ("editor", {"login": "somebody-else"}),
    ("deletedAt", EDITED),
    ("id", "edit-0"),  # Repeats the ID of the most recent revision.
    ("editedAt", EDITED),
])
def test_draft_edit_never_hides_unknown_or_substantive_history(peer, field, value):
    peer.revisions[-1][field] = value
    assert_fenced(peer)


@pytest.mark.parametrize("fault", [
    "latest-body-mismatch", "missing-revision", "truncated-revisions",
    "late-edit", "edit-at-ready", "bad-timestamp", "no-ready", "draft-cycle", "deleted-comment", "unknown-event",
    "different-head", "different-comment", "unstable-read", "truncated-timeline",
])
def test_only_complete_matching_evidence_from_the_original_draft_is_usable(peer, fault):
    if fault == "latest-body-mismatch":
        peer.revisions[0]["diff"] = ORIGINAL
    elif fault == "missing-revision":
        peer.edits["totalCount"] = 3
    elif fault == "truncated-revisions":
        peer.edits["pageInfo"]["hasNextPage"] = True
    elif fault in ("late-edit", "edit-at-ready", "bad-timestamp"):
        stamp = {"late-edit": AFTER_READY, "edit-at-ready": READY, "bad-timestamp": "yesterday"}[fault]
        peer.comment["lastEditedAt"] = peer.revisions[0]["editedAt"] = stamp
    elif fault == "no-ready":
        peer.events.remove(peer.ready)
    elif fault == "draft-cycle":
        peer.events.insert(0, edge("back", "ConvertToDraftEvent", id="back", createdAt=CREATED))
    elif fault == "deleted-comment":
        peer.events.append(edge("deleted", "CommentDeletedEvent", id="deleted", createdAt=READY))
    elif fault == "unknown-event":
        peer.events.append(edge("unknown", "UnknownEvent", id="unknown"))
    elif fault == "different-head":
        peer.change_observation = lambda pr: pr.update(headRefOid="c" * 40)
    elif fault == "different-comment":
        peer.change_observation = lambda pr: pr["timelineItems"]["edges"][1]["node"].update(id="swapped")
    elif fault == "unstable-read":
        def change_second_pass(pr):
            if peer.reads % 2 == 0:
                pr["timelineItems"]["edges"][1]["node"]["userContentEdits"]["nodes"][1]["id"] = "different-id"
        peer.change_observation = change_second_pass
    elif fault == "truncated-timeline":
        peer.change_observation = lambda pr: pr["timelineItems"].update(totalCount=12)
    assert_fenced(peer)


def test_two_pages_of_complete_history_preserve_the_downstream_merged_fence(peer):
    peer.state = "MERGED"
    peer.events[:0] = [edge(f"cursor-{i}", "PullRequestCommit", id=f"commit-{i}") for i in range(100)]
    require_legacy(peer, CONFIG, PR)
    assert peer.reads == 4


def test_protocol_markers_in_unchanged_prose_cannot_qualify_as_a_build_edit(peer):
    hint = "\nreviewed-sha: " + HEAD
    peer.comment["body"] += hint
    for version in peer.revisions:
        version["diff"] += hint
    assert_fenced(peer)


def test_real_local_typed_journal_keeps_priority_over_proven_build_links(peer):
    record = publication()
    Journal(journal_directory(CONFIG)).prepare(owner=record["owner"], phase="publication",
                                               repository="owner/repo", number=PR, body=render(record))
    assert_fenced(peer)


def test_draft_build_correction_remains_provable_after_a_later_ordinary_comment(peer):
    later = trusted_comment("more", 7168918625, "Test build on Windows passed.")
    later["node"].update(createdAt=AFTER_READY, userContentEdits={
        "totalCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": [],
    })
    peer.events.append(later)
    assert pp.next_review(peer, CONFIG)["action"] == "audit"


def test_typed_local_history_appearing_during_network_reads_still_fences(peer):
    def prepare_during_read(_pr):
        if peer.reads == 1:
            record = publication()
            Journal(journal_directory(CONFIG)).prepare(owner=record["owner"], phase="publication",
                                                       repository="owner/repo", number=PR, body=render(record))
    peer.change_observation = prepare_during_read
    assert_fenced(peer)
