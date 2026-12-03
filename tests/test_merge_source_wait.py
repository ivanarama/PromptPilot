"""Ordinary, signed MERGE dispatch through its passive Source read and recurring recovery."""
from copy import deepcopy
import json
import sys
import time

import pytest

from promptpilot import entrypoint, pipeline_insights as pi, pipeline_item_holds as holds
from tests.test_merge_checkpoint import OLD, elect, run_cli
from tests.test_merge_final_source import merge_dispatch as merge_dispatch
from tests.test_pipeline_source_refresh import continuation as continuation, targeted_merge as targeted_merge


@pytest.fixture
def attempt(merge_dispatch, monkeypatch):
    f = merge_dispatch
    return start_attempt(f, monkeypatch, elect(f, monkeypatch, OLD, "merge"))


def start_attempt(f, monkeypatch, current):
    f.profile["queues"][0]["item_blockers"] = True
    cache = pi._cache_metadata("durable", time.time(), 2, 3, 2, pi._profile_fingerprint(f.profile))
    data = {"profile_id": "example", "repository": f.profile["repository"], "diagnostics": current, "cache": cache,
            "queues": [{"id": "merge", "membership_complete": True, "backlog": 0, "items": []}]}
    monkeypatch.setattr(pi, "read_cached", lambda *_: data)
    f.route = pi.execution_route(f.task, f.task.prompt, retain_budget=True)
    assert f.route["action"] == "prompt", f.route
    f.envelope = json.loads(f.route["prompt"].split("```json\n")[-1].split("\n```")[0])
    f.data = data
    monkeypatch.setenv("PP_TASK_ID", str(f.task.id))
    monkeypatch.setenv("PP_TASK_STARTED_AT", f.task.started_at.isoformat())
    return f


def observer(f, monkeypatch, capsys, *, number=None, head=None):
    cmd = list(f.envelope["source_wait_command"])
    pos = cmd.index("merge-checkpoint")
    assert cmd[:pos] == [sys.executable, "-m", "promptpilot.project_pipeline"]
    assert cmd[0] != f.envelope["gate_command"][0]
    if number is not None:
        cmd[cmd.index("--number") + 1] = str(number)
    if head is not None:
        cmd[cmd.index("--from") + 1] = head
    monkeypatch.setattr(sys, "argv", ["pp", "pipelinectl", *cmd[pos:]])
    with pytest.raises(SystemExit) as invoked:
        entrypoint.main()
    result = json.loads(capsys.readouterr().out)
    assert result["product_mutation_authorized"] is False
    assert invoked.value.code == int(result["state"] == "refused")
    assert "lease" not in result
    return result


def finish(f, verdict, reason):
    f.db.mark_completed(f.task.id, "ИТОГ: " + verdict + " (" + reason + ")", verdict=verdict)
    return f.db.repair_active_series_occurrences(repeat_guard_series_ids=[f.task.series_id])


@pytest.mark.parametrize("wait", ["invalidated", "scan_in_progress", "budget_in_flight", "stale"])
def test_source_wait_recreates_scheduled_occurrence_without_park(attempt, monkeypatch, capsys, wait):
    f = attempt
    if wait in {"invalidated", "stale"}:
        f.data["cache"][wait] = True
    else:
        f.data["cache"]["refresh_blocked"] = wait
    before = f.db.pipeline_github_budget_reservations("github-default")
    measured = observer(f, monkeypatch, capsys)
    assert measured["state"] == "wait" and measured["reason"] == wait
    assert measured["result_line"] == f"ИТОГ: ПУСТО — нет допуска: {wait}"
    assert f.db.pipeline_github_budget_reservations("github-default") == before
    assert f.searches == f.checks == []
    old = {"42": {"stage": "merge", "at": time.time() - holds.TTL - 60, "head": OLD, "task_id": 91},
           "99": {"stage": "merge", "at": time.time(), "head": OLD, "reason": "human", "task_id": 92}}
    raw = json.dumps(old)
    key = holds.PREFIX + str(f.task.series_id)
    f.db.set_setting(key, raw)
    assert finish(f, "НЕ СМОГ", "#42 — нет допуска: " + wait) == [f.task.series_id]
    with f.db._connect() as conn:
        successor = conn.execute("select id,status,scheduled_at from tasks where series_id=? order by id desc",
                                 (f.task.series_id,)).fetchone()
    assert successor["id"] != f.task.id and successor["status"] == "pending"
    assert successor["scheduled_at"] > f.db.get_task(f.task.id).completed_at.isoformat()
    assert f.db.get_setting(key) == raw
    assert not f.db.get_series(f.task.series_id)["paused"]


@pytest.mark.parametrize("fault", ["unobserved", "other-head", "other-attempt", "foreign-source",
    "replaced-target", "incomplete", "reconciled", "human", "ambiguous", "changed-cause", "unknown",
    "pending-send", "updated-head", "later-refusal", "later-timeout"])
def test_unmeasured_or_other_failures_keep_normal_holds(attempt, monkeypatch, capsys, fault):
    f = attempt
    f.data["cache"]["invalidated"] = True
    verdict, reason = "НЕ СМОГ", "#42 — нет допуска: invalidated"
    if fault == "foreign-source":
        f.data["repository"] = "foreign/repo"
    if fault == "other-attempt":
        monkeypatch.setenv("PP_TASK_STARTED_AT", "another attempt")
    if fault == "pending-send":
        from promptpilot import merge_checkpoint
        f.db.set_setting(merge_checkpoint.pending_key(f.profile["repository"], {"number": 42, "head": OLD}), "pending")
    if fault == "updated-head":
        recovery = elect(f, monkeypatch, OLD, "integration-merge-recovery")
        recovery["integration_owner"]["base_sync_candidate"] = {"source": "head_parents", "to": OLD}
        f.data["diagnostics"] = recovery
    if fault == "replaced-target":
        f.data["diagnostics"]["merge_executable"][0]["head"] = "c" * 40
    if fault == "incomplete":
        f.data["queues"][0]["membership_complete"] = False
    if fault != "unobserved":
        got = observer(f, monkeypatch, capsys, head="c" * 40 if fault == "other-head" else None)
        if fault in ("foreign-source", "other-attempt", "other-head", "incomplete", "replaced-target", "pending-send", "updated-head"):
            assert got["state"] == "refused"
        else:
            assert got["state"] == "wait"
    if fault == "reconciled":
        f.data["cache"]["invalidated"] = False
        assert observer(f, monkeypatch, capsys)["state"] == "observed"
    if fault in ("later-refusal", "later-timeout"):
        if fault == "later-refusal":
            f.data["diagnostics"]["merge_executable"][0]["head"] = "c" * 40
        else:
            def failed_read(*_):
                raise TimeoutError("cache unavailable")
            monkeypatch.setattr(pi, "read_cached", failed_read)
        assert observer(f, monkeypatch, capsys)["state"] == "refused"
    if fault == "human":
        verdict = "НУЖЕН ЧЕЛОВЕК"
    if fault == "ambiguous":
        reason += "; результат отправки неизвестен"
    if fault == "changed-cause":
        reason = "#42 — нет допуска: scan_in_progress"
    if fault == "unknown":
        reason = "#42 — не удалось проверить результат отправки"
    assert finish(f, verdict, reason) == [f.task.series_id]
    hold = json.loads(f.db.get_setting(holds.PREFIX + str(f.task.series_id)))["42"]
    assert hold["head"] == OLD and hold["task_id"] == f.task.id

def test_two_verified_waits_keep_series_active_and_elect_again(attempt, monkeypatch, capsys):
    f = attempt
    sid = f.task.series_id
    first_task = f.task.id
    for cycle in range(2):
        f.data["cache"]["invalidated"] = True
        assert observer(f, monkeypatch, capsys)["state"] == "wait"
        assert finish(f, "НЕ СМОГ", "#42 — нет допуска: invalidated") == [sid]
        assert not f.db.get_series(sid)["paused"] and f.db.get_setting(holds.PREFIX + str(sid)) is None
        if cycle == 0:
            pi.release_execution_admission()
            # Simulate the next scheduled time; keep the same recurrence, holds and budget gates.
            assert f.db.series_action(sid, "run_now")
            task = f.db.get_next_runnable()
            assert task.id != first_task and task.series_id == sid
            f.db.set_session_id(task.id, "next-native-session")
            f.task = f.db.get_task(task.id)
            f.data["cache"]["invalidated"] = False
            current = elect(f, monkeypatch, OLD, "integration-merge-recovery")
            f.data["diagnostics"] = current
            f.route = pi.execution_route(f.task, f.task.prompt, retain_budget=True)
            assert f.route["action"] == "prompt" and f.route["next_already_run"]
            f.envelope = json.loads(f.route["prompt"].split("```json\n")[-1].split("\n```")[0])
            monkeypatch.setenv("PP_TASK_ID", str(f.task.id))
            monkeypatch.setenv("PP_TASK_STARTED_AT", f.task.started_at.isoformat())


@pytest.fixture
def rolling_tail(merge_dispatch):
    f = merge_dispatch
    f.profile["queues"].append({"id": "tail", "title": "Tail", "query": "is:pr is:merged merged:>=2026-11-18"})
    return f


@pytest.fixture
def tail_election(rolling_tail, monkeypatch):
    return start_attempt(rolling_tail, monkeypatch, elect(rolling_tail, monkeypatch, OLD, "merge"))


def rotate_tail(profile):
    next(queue for queue in profile["queues"] if queue["id"] == "tail")["query"] = "is:pr is:merged merged:>=2026-11-19"


def replace_source_profile(f):
    old = f.data["cache"]["token"]
    rotate_tail(f.profile)
    current = pi._profile_fingerprint(f.profile)
    assert current != old["profile_hash"]
    f.data["cache"] = pi._cache_metadata("durable", time.time(), old["epoch"] + 1,
                                         old["revision"] + 1, old["epoch"] + 2, current)
    return old


def test_new_source_profile_after_intent_retires_claim_and_reelects_recovery(tail_election, monkeypatch, capsys):
    f = tail_election
    first_gate = f.envelope["gate_command"]
    old = replace_source_profile(f)
    assert f.envelope["elected_source_profile_hash"] == old["profile_hash"]
    assert "перед отправкой сверь" in f.route["prompt"]
    f.data["diagnostics"] = elect(f, monkeypatch, OLD, "integration-merge-recovery")
    sid = f.task.series_id
    hold_key = holds.PREFIX + str(sid)
    unrelated = json.dumps({"99": {"stage": "merge", "at": time.time(), "head": OLD,
                                   "reason": "human decision", "task_id": 91}})
    f.db.set_setting(hold_key, unrelated)
    budget = f.db.pipeline_github_budget_reservations("github-default")
    result = observer(f, monkeypatch, capsys)
    assert result == {"state": "wait", "reason": "election_profile_changed", "number": 42, "head": OLD,
                      "result_line": "ИТОГ: ПУСТО — нет допуска: election_profile_changed",
                      "product_mutation_authorized": False}
    assert f.db.pipeline_github_budget_reservations("github-default") == budget
    assert not f.db.get_setting("pipeline_merge_before_intent_wait:v1:example")
    pi.release_execution_admission()
    f.db.mark_completed(f.task.id, result["result_line"], verdict="ПУСТО")
    assert f.db.repair_active_series_occurrences(repeat_guard_series_ids=[sid]) == [sid]
    assert f.db.get_setting(hold_key) == unrelated
    # Simulate only the normal recurrence becoming due, with the unrelated hold intact.
    with f.db._connect() as conn:
        conn.execute("UPDATE tasks SET scheduled_at=NULL WHERE series_id=? AND status='pending'", (sid,))
    successor = f.db.get_next_runnable()
    assert successor.id != f.task.id and successor.series_id == sid
    f.db.set_session_id(successor.id, "new-session")
    f.data["cache"]["invalidated"] = f.data["cache"]["stale"] = False
    route = pi.execution_route(f.db.get_task(successor.id), successor.prompt, retain_budget=True)
    envelope = json.loads(route["prompt"].split("```json\n")[-1].split("\n```")[0])
    assert route["action"] == "prompt" and route["next_already_run"]
    assert envelope["gate_command"] != first_gate
    assert envelope["elected_source_profile_hash"] == pi._profile_fingerprint(f.profile)
    assert route["target"]["stage"] == "integration-merge-recovery"


@pytest.mark.parametrize("fault", ["head", "owner", "foreign-repo", "same-revision", "epoch-rollback",
                                   "expired", "malformed-token", "changed-checker", "changed-merge",
                                   "reservation", "pending-send", "recorded-head"])
def test_profile_change_cannot_hide_an_unresolved_or_divergent_election(tail_election, monkeypatch, capsys, fault):
    from promptpilot import merge_checkpoint
    from promptpilot.models import TaskCreate

    f = tail_election
    old = replace_source_profile(f)
    diag = f.data["diagnostics"]
    if fault == "head":
        diag["merge_executable"][0]["head"] = "f" * 40
    elif fault == "owner":
        f.data["diagnostics"] = elect(f, monkeypatch, OLD, "integration-merge-recovery")
        f.data["diagnostics"]["integration_owner"]["number"] = 51
    elif fault == "foreign-repo":
        f.data["repository"] = "another/repository"
    elif fault == "same-revision":
        f.data["cache"]["token"]["revision"] = old["revision"]
    elif fault == "epoch-rollback":
        f.data["cache"]["token"]["epoch"] = old["epoch"] - 1
    elif fault == "expired":
        monkeypatch.setattr(time, "time", lambda: f.data["cache"]["token"]["generated_at"] + pi._CACHE_TTL_SECONDS)
    elif fault == "malformed-token":
        f.data["cache"]["token"]["generated_at"] = None
    elif fault in {"changed-checker", "changed-merge"}:
        if fault == "changed-checker":
            f.profile["health_check"]["command"] = ["changed-checker"]
        else:
            f.profile["queues"][0]["query"] = "is:pr is:open"
        fingerprint = pi._profile_fingerprint(f.profile)
        f.data["cache"]["profile_hash"] = f.data["cache"]["token"]["profile_hash"] = fingerprint
    elif fault == "reservation":
        f.db.create_task(TaskCreate(prompt="another worker"))
        other = f.db.get_next_runnable()
        assert f.db.reserve_pipeline_target(f.profile["repository"], "merge", 42, OLD, other.id, 300)
    elif fault == "pending-send":
        f.db.set_setting(merge_checkpoint.pending_key(f.profile["repository"], {"number": 42, "head": OLD}), "pending")
    else:
        assert run_cli(monkeypatch, capsys, f, f.route, "record", old=OLD, head="e" * 40)["state"] == "recorded"
    assert observer(f, monkeypatch, capsys)["state"] == "refused"


def reviewed_history():
    # The two parents of the already-reviewed source in OneBase #2786.
    previous = "dce36bd2819947c28a8babd15ea50321b6b891ce"
    return {
        "source": "head_parents", "from": previous, "base": "b3609ef56c30aec13f46a4914b98959365f43906",
        "to": OLD, "from_review": {"state": "missing", "sha": previous}, "current_head_reviewed": True,
        "consumer_must_verify": ["base_ancestry", "merge_tree", "required_checks", "timeline_epoch"],
    }


def historical_source(f, monkeypatch):
    health = elect(f, monkeypatch, OLD, "integration-merge-recovery")
    health["integration_owner"]["base_sync_candidate"] = reviewed_history()
    health["merge_executable"] = [deepcopy(health["integration_owner"])]
    return health


@pytest.mark.parametrize("side", ["owner", "executable"])
@pytest.mark.parametrize("phase", ["election", "observation"])
def test_missing_copy_of_historical_candidate_is_not_a_measured_wait(
        merge_dispatch, monkeypatch, capsys, side, phase):
    f = merge_dispatch
    health = historical_source(f, monkeypatch)
    row = health["integration_owner"] if side == "owner" else health["merge_executable"][0]
    if phase == "election":
        del row["base_sync_candidate"]
    start_attempt(f, monkeypatch, health)
    if phase == "election":
        row["base_sync_candidate"] = reviewed_history()
    else:
        del row["base_sync_candidate"]
    f.data["cache"]["invalidated"] = True
    assert observer(f, monkeypatch, capsys)["state"] == "refused"


def test_history_first_seen_after_a_clean_election_requires_reconciliation(
        merge_dispatch, monkeypatch, capsys):
    f = merge_dispatch
    health = elect(f, monkeypatch, OLD, "integration-merge-recovery")
    start_attempt(f, monkeypatch, health)
    health["integration_owner"]["base_sync_candidate"] = reviewed_history()
    health["merge_executable"] = [deepcopy(health["integration_owner"])]
    f.data["cache"]["invalidated"] = True
    assert observer(f, monkeypatch, capsys)["state"] == "refused"


@pytest.mark.parametrize(("field", "value"), [
    ("current_head_reviewed", False),
    ("current_head_reviewed", 1),
    ("source", "inferred"),
    ("base", OLD),
    ("to", "a" * 40),
    ("from_review", {"state": "missing", "sha": "f" * 40}),
    ("from_review", {"state": "consistent", "sha": reviewed_history()["from"]}),
    ("consumer_must_verify", ["base_ancestry", "merge_tree", "timeline_epoch"]),
])
def test_incomplete_or_different_history_at_both_reads_stays_in_reconciliation(
        merge_dispatch, monkeypatch, capsys, field, value):
    f = merge_dispatch
    health = historical_source(f, monkeypatch)
    for row in (health["integration_owner"], health["merge_executable"][0]):
        row["base_sync_candidate"][field] = value
    start_attempt(f, monkeypatch, health)
    f.data["cache"]["refresh_blocked"] = "fairness_waiter"
    assert observer(f, monkeypatch, capsys)["state"] == "refused"


@pytest.mark.parametrize("change", ["changed-parent", "removed-both", "other-owner", "older-token",
                                    "pending-send", "checkpoint"])
def test_reviewed_history_cannot_hide_changes_or_an_unresolved_send(
        merge_dispatch, monkeypatch, capsys, change):
    from promptpilot import merge_checkpoint

    f = merge_dispatch
    health = historical_source(f, monkeypatch)
    start_attempt(f, monkeypatch, health)
    f.data["cache"]["refresh_blocked"] = "fairness_waiter"
    first = observer(f, monkeypatch, capsys)
    assert (first["state"], first["reason"]) == ("wait", "fairness_waiter")
    if change == "changed-parent":
        for row in (health["integration_owner"], health["merge_executable"][0]):
            row["base_sync_candidate"]["base"] = "f" * 40
    elif change == "removed-both":
        for row in (health["integration_owner"], health["merge_executable"][0]):
            del row["base_sync_candidate"]
    elif change == "other-owner":
        health["integration_owner"]["number"] = 43
    elif change == "older-token":
        f.data["cache"]["token"]["revision"] -= 1
    elif change == "pending-send":
        f.db.set_setting(merge_checkpoint.pending_key(f.profile["repository"], health["integration_owner"]), "pending")
    else:
        recorded = run_cli(monkeypatch, capsys, f, f.route, "record", old=reviewed_history()["from"], head=OLD)
        assert recorded["state"] == "recorded"
    assert observer(f, monkeypatch, capsys)["state"] == "refused"
    # The previous transient wait must not suppress the normal item hold.
    assert finish(f, "НЕ СМОГ", "#42 — нет допуска: fairness_waiter") == [f.task.series_id]
    hold = json.loads(f.db.get_setting(holds.PREFIX + str(f.task.series_id)))["42"]
    assert (hold["task_id"], hold["head"]) == (f.task.id, OLD)


@pytest.mark.parametrize("read_again", [False, True])
def test_recorded_push_in_this_attempt_invalidates_wait_on_its_old_head(
        merge_dispatch, monkeypatch, capsys, read_again):
    f = merge_dispatch
    start_attempt(f, monkeypatch, historical_source(f, monkeypatch))
    f.data["cache"]["invalidated"] = True
    assert observer(f, monkeypatch, capsys)["state"] == "wait"

    # Record OLD -> new head while the cached recovery owner still points to OLD.
    recorded = run_cli(monkeypatch, capsys, f, f.route, "record", old=OLD, head="e" * 40)
    assert recorded["state"] == "recorded"
    if read_again:
        assert observer(f, monkeypatch, capsys)["state"] == "refused"
    assert finish(f, "НЕ СМОГ", "#42 — нет допуска: invalidated") == [f.task.series_id]
    hold = json.loads(f.db.get_setting(holds.PREFIX + str(f.task.series_id)))["42"]
    assert (hold["task_id"], hold["head"]) == (f.task.id, OLD)


@pytest.mark.parametrize("invalidated_before_election", [False, True])
def test_real_cached_source_invalidation_is_bound_to_new_attempt(
        merge_dispatch, monkeypatch, capsys, invalidated_before_election):
    f = merge_dispatch
    f.profile["queues"][0]["item_blockers"] = True
    health = elect(f, monkeypatch, OLD, "merge")
    _, generation = pi._cache_snapshot("example")
    revision = f.db.increment_int_setting(pi._refresh_revision_key("example"))
    assert pi._publish_cache("example", f.profile, generation, pi._cache_epoch(), revision, {
        "profile_id": "example", "repository": f.profile["repository"], "generated_at": time.time(),
        "queues": [{"id": "merge", "backlog": 1, "membership_complete": True, "items": [
            {"kind": "pr", "number": 42, "updated_at": OLD, "head": OLD}]}], "diagnostics": health})
    if invalidated_before_election:
        f.db.increment_int_setting(pi._CACHE_EPOCH_KEY)
    route = pi.execution_route(f.task, f.task.prompt, retain_budget=True)
    assert route["action"] == "prompt"
    f.envelope = json.loads(route["prompt"].split("```json\n")[-1].split("\n```")[0])
    monkeypatch.setenv("PP_TASK_ID", str(f.task.id))
    monkeypatch.setenv("PP_TASK_STARTED_AT", f.task.started_at.isoformat())
    monkeypatch.setattr(pi, "_github_search", lambda *_: pytest.fail("passive read searched GitHub"))
    monkeypatch.setattr(pi, "_github_rate_limits", lambda: pytest.fail("passive read refreshed rates"))
    if invalidated_before_election:
        assert "source_wait_command" not in f.envelope
        return
    f.db.increment_int_setting(pi._CACHE_EPOCH_KEY)
    assert observer(f, monkeypatch, capsys)["state"] == "wait"


@pytest.mark.parametrize("confirmation", [False, True])
@pytest.mark.parametrize("publication", ["matching", "recovery", "historical-recovery", "other-head", "still-invalidated"])
def test_managed_merge_binds_publication_at_signed_dispatch(
        merge_dispatch, monkeypatch, capsys, publication, confirmation):
    f = merge_dispatch
    queue = f.profile["queues"][0]
    queue["item_blockers"] = True
    if confirmation:
        queue["execution"]["merge_confirmation"] = "bounded-v1"
    queue["dispatch_gate"] = {"skip_when_empty": True} if confirmation else {"require_fresh_snapshot": True}
    stage = "integration-merge-recovery" if publication in {"recovery", "historical-recovery"} else "merge"
    health = elect(f, monkeypatch, OLD, stage)
    next_command = pi._tool_preflight

    def publish(snapshot):
        _, generation = pi._cache_snapshot("example")
        revision = f.db.increment_int_setting(pi._refresh_revision_key("example"))
        assert pi._publish_cache("example", f.profile, generation, pi._cache_epoch(), revision, {
            "profile_id": "example", "repository": f.profile["repository"], "generated_at": time.time(),
            "queues": [{"id": "merge", "membership_complete": True, "backlog": 1,
                        "items": [{"kind": "pr", "number": 42, "updated_at": OLD}]}],
            "diagnostics": snapshot})

    publish(health)
    f.db.increment_int_setting(pi._CACHE_EPOCH_KEY)
    calls = []

    def signed_next(*args):
        calls.append("next")
        if publication != "still-invalidated":
            if publication == "historical-recovery":
                health["integration_owner"]["base_sync_candidate"] = reviewed_history()
                health["merge_executable"] = [deepcopy(health["integration_owner"])]
            if publication == "other-head":
                health["merge_executable"][0]["head"] = "d" * 40
            publish(health)
        return next_command(*args)

    monkeypatch.setattr(pi, "_tool_preflight", signed_next)
    route = pi.execution_route(f.task, f.task.prompt, retain_budget=True)
    assert calls == ["next"]
    if publication in {"still-invalidated", "other-head"}:
        assert route["action"] == "defer" and "snapshot_admission" in route, route
        assert f.db.pipeline_github_budget_reservations("github-default")["count"] == 0
        with f.db._connect() as conn:
            assert conn.execute("select merge_checkpoint_gate from tasks where id=?", (f.task.id,)).fetchone()[0] is None
        return

    assert route["action"] == "prompt", route
    f.envelope = json.loads(route["prompt"].split("```json\n")[-1].split("\n```")[0])
    monkeypatch.setenv("PP_TASK_ID", str(f.task.id))
    monkeypatch.setenv("PP_TASK_STARTED_AT", f.task.started_at.isoformat())
    f.db.increment_int_setting(pi._CACHE_EPOCH_KEY)
    got = observer(f, monkeypatch, capsys)
    assert got["state"] == "wait" and got["reason"] == "invalidated", got
    assert finish(f, "НЕ СМОГ", "#42 — нет допуска: invalidated") == [f.task.series_id]
    assert not f.db.get_series(f.task.series_id)["paused"]
    assert f.db.get_setting(holds.PREFIX + str(f.task.series_id)) is None


@pytest.mark.parametrize("retain,costed", [(False, True), (True, False), (True, True)])
def test_legacy_merge_without_required_source_keeps_its_provider(
        merge_dispatch, monkeypatch, retain, costed):
    f = merge_dispatch
    queue = f.profile["queues"][0]
    queue.update(item_blockers=True, dispatch_gate={"skip_when_empty": True})
    if not costed:
        del f.profile["github_budget"]
        del f.profile["health_check"]["source_graphql_cost"]
    elect(f, monkeypatch, OLD, "merge")
    route = pi.execution_route(f.task, f.task.prompt, retain_budget=retain)
    assert route["action"] == "prompt", route
    envelope = json.loads(route["prompt"].split("```json\n")[-1].split("\n```")[0])
    assert "gate_command" in envelope and "source_wait_command" not in envelope


def test_frozen_observer_uses_running_native_executable(merge_dispatch, monkeypatch):
    f = merge_dispatch
    f.profile["queues"][0]["item_blockers"] = True
    health = elect(f, monkeypatch, OLD, "merge")
    cache = pi._cache_metadata("durable", time.time(), 2, 3, 2, pi._profile_fingerprint(f.profile))
    monkeypatch.setattr(pi, "read_cached", lambda *_: {
        "profile_id": "example", "repository": f.profile["repository"], "diagnostics": health, "cache": cache,
        "queues": [{"id": "merge", "membership_complete": True, "backlog": 1, "items": []}]})
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    route = pi.execution_route(f.task, f.task.prompt, retain_budget=True)
    envelope = json.loads(route["prompt"].split("```json\n")[-1].split("\n```")[0])
    assert envelope["gate_command"][0] == "pipeline"
    observer = envelope["source_wait_command"]
    assert observer[:4] == [sys.executable, "pipelinectl", "merge-checkpoint", "source-wait"]
    assert observer[-2:] == route["gate_command"][-2:]
