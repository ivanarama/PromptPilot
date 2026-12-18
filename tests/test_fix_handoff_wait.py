from unittest.mock import Mock

import pytest

from promptpilot import pipeline_insights as pi, worker
from promptpilot.models import TaskCreate


@pytest.fixture
def handoff(isolated_db, monkeypatch):
    task = isolated_db.create_task(TaskCreate(prompt="Example - FIX", recurrence="2h"))
    gate = {"defer_for": "15m", "defer_unlisted_fix_handoffs": True,
            "backpressure": {"active_fields": ["fix_candidates"], "max_active": 1,
                             "candidate_field": "fix_candidates",
                             "allow_when_match": [{"key": "stage", "values": ["review"]}]}}
    queue = {"id": "fix", "series_contains": "Example - FIX", "dispatch_gate": gate,
             "item_blockers": True, "item_error_holds": True}
    profile = {"queues": [queue]}
    human = {"number": 41, "stage": "review", "head": "a"*40}
    candidate = {"number": 42, "stage": "review", "head": "b"*40}
    diagnostics = {"human_waiting": [human], "fix_candidates": [candidate],
                   "findings": [{"pr": 41, "code": "route_transition_open"},
                                {"pr": 99, "code": "route_transition_open"}]}
    data = {"diagnostics": diagnostics, "cache": {"complete": True, "available": True, "stale": False},
            "queues": [{"id": "fix", "membership_complete": True, "backlog": 1,
                        "admission_items": [candidate]}]}
    monkeypatch.setattr(pi, "_profiles", lambda: {"example": profile})

    def cached(*args, **kwargs):
        data["cache"]["profile_hash"] = pi._profile_fingerprint(profile)
        return data

    monkeypatch.setattr(pi, "read_cached", cached)
    monkeypatch.setattr(pi, "analyze", cached)
    return task, gate, data


def test_handoff_precedes_restriction_and_releases_when_labels_change(handoff):
    task, _, data = handoff
    wait = pi.dispatch_gate(task)
    assert wait["action"] == "defer" and wait["defer_for"] == "15m"
    assert "#41" in wait["reason"] and "#99" not in wait["reason"]
    data["diagnostics"]["findings"].pop(0)
    assert pi.dispatch_gate(task)["allowed_numbers"] == [42]


@pytest.mark.parametrize("state", ["held", "listed", "ship", "disabled", "other_pr"])
def test_irrelevant_handoff_cannot_block_fix(handoff, state):
    task, gate, data = handoff
    diag = data["diagnostics"]
    if state == "held":
        diag["human_waiting"].clear()
    elif state == "listed":
        diag["fix_candidates"].extend(diag["human_waiting"])
    elif state == "ship":
        diag["findings"].append({"pr": 41, "code": "ship_with_blocking_route"})
    elif state == "disabled":
        del gate["defer_unlisted_fix_handoffs"]
    else:
        diag["findings"][0]["pr"] = 43
    assert pi.dispatch_gate(task)["action"] == "restrict_prompt"


def test_unchanged_unlisted_human_blocker_waits_until_fingerprint_changes(handoff, isolated_db):
    task, _, data = handoff
    diag = data["diagnostics"]
    diag["findings"].clear()
    assert pi.dispatch_gate(task)["allowed_numbers"] == [42]
    isolated_db.mark_completed(task.id, "ИТОГ: НУЖЕН ЧЕЛОВЕК (#41 — незавершённая передача)",
                               verdict="НУЖЕН ЧЕЛОВЕК")
    isolated_db.pause_pipeline_series_on_repeated_blocker(task.series_id, task.id)
    assert pi.dispatch_gate(task)["action"] == "defer"
    diag["human_waiting"][0]["head"] = "c"*40
    assert pi.dispatch_gate(task)["allowed_numbers"] == [42]


def test_worker_waits_without_provider_or_series_pause(handoff, isolated_db, monkeypatch):
    task, _, _ = handoff
    provider = Mock(side_effect=AssertionError("provider loaded"))
    route = Mock(side_effect=AssertionError("execution selected"))
    monkeypatch.setattr(worker, "load_providers", provider)
    monkeypatch.setattr(pi, "execution_route", route)
    worker._execute_task_inner(isolated_db.get_next_runnable())
    pending = isolated_db.get_task(task.id)
    assert pending.status.value == "pending" and "#41" in pending.error
    assert not isolated_db.list_series()[0]["paused"]
    provider.assert_not_called()
    route.assert_not_called()


@pytest.mark.parametrize("missing", ["findings", "human_waiting", "fix_candidates"])
def test_missing_evidence_is_not_an_empty_queue(handoff, missing):
    task, _, data = handoff
    del data["diagnostics"][missing]
    assert pi.dispatch_gate(task)["action"] == "defer"


def test_stale_data_never_reports_a_live_conflict(handoff):
    task, _, data = handoff
    data["cache"]["stale"] = True
    gate = pi.dispatch_gate(task)
    assert gate["action"] == "defer" and "#41" not in gate["reason"]
