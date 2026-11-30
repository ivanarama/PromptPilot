import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools import onebase_fix_cache_observe as late
from tools import onebase_fix_postpush as post
from tools import onebase_fix_prepush as pre


@pytest.fixture
def attempt(tmp_path):
    root = tmp_path / "fix-runs"
    root.mkdir()
    task, started, binding = 21, "2026-11-26T15:00:00+00:00", "active-worker-binding"
    now = late.time.time()
    token = dict(profile_hash="a" * 64, revision=2, epoch=1, generated_at=now - 30)
    cache = dict(available=True, complete=True, stale=False, invalidated=False, refresh_blocked=None,
                 generated_at=token["generated_at"], token=token, profile_hash=token["profile_hash"],
                 ttl_seconds=300, source="live")
    value = dict(task_id=task, task_started_at=started, state="refreshed", source_refreshed=True,
                 native_session_bound=True, existing_skill_reservation_reused=True,
                 admitted_route="skill", profile_id="onebase", queue_id="fix",
                 scope="Native-source-observation-only", product_mutation_authorized=False,
                 cache=cache, snapshot_token=token)
    source = root / "source.json"
    source.write_bytes(pre.encode(value))
    ready = dict(budget_observation_scope="running-budget-policy-v4", proof_kind="running", state="ready",
                 ready=True, profile_hash=token["profile_hash"], task_id=task, started_at=started,
                 profile_id="onebase", queue_id="fix", series_id=7, decision=dict(allowed=True, budget_route="skill"),
                 native_admission_granted=False, mutable_admission_granted=False,
                 receipt_id="budget", rate_observed_at=now - 8, generated_at=now - 2)
    inst = SimpleNamespace(root=root, data_dir=tmp_path, db=tmp_path / "promptpilot.db", prepush=pre,
                           priority_read=Mock(return_value=False),
                           working_dir=tmp_path, series=7, identity=Mock(return_value=(task, started, binding)),
                           verify_worker=Mock(), checked_origin=Mock())
    return inst, source, value, ready


def test_transient_read_and_replay_share_one_result(attempt):
    inst, source, prior, ready = attempt
    report = dict(profile_id="onebase", repository="ivanarama/onebase", cache={**prior["cache"], "source": "durable"},
                  diagnostics={"exit_code": 0})
    read = Mock(side_effect=[TimeoutError(), report])
    now = [100.0]

    def sleep(seconds):
        now[0] += seconds

    def observe(*args, **kwargs):
        return post.observe(*args, **kwargs, read=read, clock=lambda: now[0], sleep=sleep)

    kwargs = dict(budget=lambda: ready, observe=observe)
    first = late.observe_once(inst, source, 60, **kwargs)
    second = late.observe_once(inst, source, 60, **kwargs)
    assert first == second
    assert first["fresh_snapshot"] == prior["snapshot_token"]
    assert not first["publication_authorized"]
    assert read.call_count == 2
    assert len(list(inst.data_dir.rglob("observe.*.json"))) == 2


def test_reader_error_and_process_restart_cannot_open_second_window(attempt):
    inst, source, _, ready = attempt
    read = Mock(side_effect=ValueError("checker failed"))
    with pytest.raises(ValueError, match="checker failed"):
        late.observe_once(inst, source, 60, budget=lambda: ready, observe=read)
    with pytest.raises(ValueError, match="already opened"):
        late.observe_once(inst, source, 60, budget=lambda: ready, observe=read)
    assert read.call_count == 1
    assert not list(inst.data_dir.rglob("observe.result.json"))


@pytest.mark.parametrize("case", ["wrong-series", "old-budget", "bad-window", "reused-bytes"])
def test_preconditions_do_not_spend_window(attempt, case):
    inst, source, prior, ready = attempt
    seconds = 61
    if case == "wrong-series":
        ready["series_id"] = 2
    elif case == "old-budget":
        ready["rate_observed_at"] -= 100
    elif case == "bad-window":
        seconds = 301
    else:
        prior.update(state="reused", source_reused=True, source_refreshed=False, observed_at=late.time.time(),
                     mutable_admission_granted=False, existing_execution_reservation_reused=True,
                     attempt_binding_sha256="d" * 64)
        prior["cache"]["source"] = "durable"
        source.write_text(json.dumps(prior))
        inst.checked_origin.return_value = {"source_sha256": "b" * 64}
    read = Mock()
    with pytest.raises(ValueError):
        late.observe_once(inst, source, seconds, budget=lambda: ready, observe=read)
    read.assert_not_called()
    assert not list(inst.data_dir.rglob("observe.intent.json"))


def test_attempt_replaced_in_flight_cannot_publish(attempt):
    inst, source, _, ready = attempt

    def observe(*args, **kwargs):
        inst.identity.return_value = (22, "2026-11-26T15:01:00+00:00", "another-worker")
        return {"fresh_snapshot": None, "publication_authorized": False}

    with pytest.raises(ValueError, match="changed during"):
        late.observe_once(inst, source, 10, budget=lambda: ready, observe=observe)
    assert not list(inst.data_dir.rglob("observe.result.json"))


@pytest.fixture
def election(attempt, monkeypatch):
    """Exercise the recorder CLI and the native budget-status response together."""
    inst, source, prior, ready = attempt
    now = [100.0]
    monkeypatch.setattr(late.sys, "argv", ["observe", "--config", str(source), "--config-sha", "release",
                                         "--source-receipt", str(source), "--seconds", "45", "--election-budget"])
    inst.config = {"cache_native": {"path": str(source)}, "budget_policy_sha256": "pinned"}
    inst.profiles_path = source
    observer = Mock(return_value={"fresh_snapshot": prior["snapshot_token"], "publication_authorized": False})
    monkeypatch.setattr(late, "installed_reader", lambda *args: (Mock(), inst, SimpleNamespace(observe=observer)))
    # Each invocation of the child process reads the current time from our test's rate sampler.
    states = []
    def run(cmd, **kwargs):
        assert cmd[1:3] == ["pipelinectl", "budget-status"]
        assert 0 < kwargs["timeout"] <= 30
        state = states.pop(0) if len(states) > 1 else states[0]
        return subprocess.CompletedProcess(cmd, state[0], json.dumps(state[1]).encode())
    monkeypatch.setattr(late.subprocess, "run", run)
    def sleep(seconds):
        now[0] += seconds
    original = late.observe_once
    monkeypatch.setattr(late, "observe_once",
                        lambda *a, **kw: original(*a, **kw, clock=lambda: now[0], sleep=sleep))
    def refused(reason):
        return 2, {**ready, "ready": False, "state": "refused", "effective_policy_sha256": "pinned", "reason": reason}
    return states, refused, ready, observer, now


def running_budget_contention(ready):
    return 3, {**ready, "state": "wait", "ready": False, "read_only": True,
               "reason": "quota held by another task", "effective_policy_sha256": "pinned",
               "decision": {"budget_route": "skill", "state": "budget_in_flight", "allowed": False}}


@pytest.mark.parametrize("reason", ["rate_snapshot_stale", "rate_window_expired", "budget_in_flight"])
def test_new_local_sample_recovers_with_original_deadline(attempt, election, reason):
    states, refused, ready, observer, now = election
    # In FIX 27413 the next ready checkpoint was recorded 24 s after refusal.
    pending = running_budget_contention(ready) if reason == "budget_in_flight" else refused(reason)
    states.extend([pending] * 5 + [(0, ready)])
    assert late.main() == 0
    assert now[0] == 125 and observer.call_args.kwargs["deadline"] == 145
    assert len(list(attempt[0].data_dir.rglob("observe.intent.json"))) == 1


@pytest.mark.parametrize("reason", ["rate_window_expired", "budget_in_flight"])
def test_exhausted_budget_wait_does_not_open_or_restart_source(attempt, election, capsys, reason):
    states, refused, ready, observer, now = election
    states.append(running_budget_contention(ready) if reason == "budget_in_flight" else refused(reason))
    assert late.main() == 3
    assert json.loads(capsys.readouterr().out) == {
        "state": "wait", "reason": reason, "publication_authorized": False}
    assert now[0] == 145
    assert late.main() == 2
    assert not list(attempt[0].data_dir.rglob("observe.intent.json"))
    observer.assert_not_called()


def quota_reports(prior, reason):
    source = {**prior["cache"], "source": "durable"}
    token = {**source["token"], "revision": source["token"]["revision"] + 1}
    return [
        dict(profile_id="onebase", repository="ivanarama/onebase", diagnostics={"exit_code": 0}, cache=cache)
        for cache in ({**source, "refresh_blocked": reason, "refresh_budget": {
            "budget_route": "insights", "state": reason, "allowed": False}},
            source, {**source, "token": token})
    ]


@pytest.mark.parametrize("reason", ["fairness_waiter", "budget_in_flight"])
@pytest.mark.parametrize("recheck", ["ready", "lost-reservation"])
def test_election_waits_for_new_source_then_rechecks_budget(attempt, election, monkeypatch, capsys, reason, recheck):
    inst, _, prior, ready = attempt
    states, refused, _, observer, now = election
    blocked, identical, new = quota_reports(prior, reason)
    read = Mock(side_effect=[blocked, identical, new])
    states.extend([(0, ready), (0, ready) if recheck == "ready" else refused("own_reservation_binding_changed")])
    budget = Mock(wraps=late.current_budget)
    monkeypatch.setattr(late, "current_budget", budget)

    def sleep(seconds):
        now[0] += seconds

    observer.side_effect = lambda *a, **kw: post.observe(*a, **kw, read=read, clock=lambda: now[0], sleep=sleep)
    assert late.main() == (0 if recheck == "ready" else 2)
    result = json.loads(capsys.readouterr().out)
    assert read.call_count == 3 and now[0] == 110
    assert [call.args[2] for call in budget.call_args_list] == [45, 35]
    if recheck == "ready":
        assert result["fresh_snapshot"] == new["cache"]["token"]
        assert result["publication_authorized"] is False
    else:
        assert result == {"state": "refused", "reason": "running FIX budget is unavailable: own_reservation_binding_changed"}
        assert not list(inst.data_dir.rglob("observe.result.json"))


def test_election_quota_wait_expiry_keeps_a_single_observation(attempt, election, capsys):
    inst, _, prior, ready = attempt
    states, _, _, observer, now = election
    states.append((0, ready))
    blocked, _, _ = quota_reports(prior, "fairness_waiter")

    def sleep(seconds):
        now[0] += seconds

    observer.side_effect = lambda *a, **kw: post.observe(*a, **kw, read=lambda _: blocked,
                                                       clock=lambda: now[0], sleep=sleep)
    assert late.main() == 3
    first = json.loads(capsys.readouterr().out)
    assert first["state"] == "wait" and first["reason"] == "fairness_waiter"
    assert first["fresh_snapshot"] is None and first["publication_authorized"] is False
    assert 100 < now[0] <= 145
    now[0] = 100
    assert late.main() == 3
    assert json.loads(capsys.readouterr().out) == first
    assert observer.call_count == 1
    assert len(list(inst.data_dir.rglob("observe.result.json"))) == 1


@pytest.mark.parametrize("mode", ["ordinary-passive", "wrong-route", "contradictory-decision", "checker-failed"])
def test_only_election_can_wait_on_a_verified_scan_deferral(attempt, mode):
    inst, source, prior, ready = attempt
    blocked, _, _ = quota_reports(prior, "fairness_waiter")
    if mode == "wrong-route":
        blocked["cache"]["refresh_budget"]["budget_route"] = "skill"
    if mode == "contradictory-decision":
        blocked["cache"]["refresh_budget"]["allowed"] = True
    if mode == "checker-failed":
        blocked["diagnostics"]["checker_failed"] = True
    read = Mock(return_value=blocked)

    def observe(*a, **kw):
        return post.observe(*a, **kw, read=read)

    with pytest.raises(ValueError, match="Source refused|checker failed"):
        late.observe_once(inst, source, 45, budget=lambda *_: ready, observe=observe,
                          election_budget=mode != "ordinary-passive")
    assert read.call_count == 1
    assert not list(inst.data_dir.rglob("observe.result.json"))


def test_post_push_cli_stops_on_the_same_scan_deferral(attempt, monkeypatch, capsys):
    inst, source, prior, _ = attempt
    blocked, _, _ = quota_reports(prior, "fairness_waiter")
    read = Mock(return_value=blocked)
    observe = post.observe
    monkeypatch.setattr(post, "observe", lambda *a, **kw: observe(*a, **kw, read=read))
    monkeypatch.setenv("PP_TASK_ID", str(inst.identity()[0]))
    monkeypatch.setenv("PP_TASK_STARTED_AT", inst.identity()[1])

    assert post.main(["observe", "--source-receipt", str(source), "--seconds", "45"]) == 2
    assert capsys.readouterr().err.strip() == "Source refused: fairness_waiter"
    assert read.call_count == 1


def test_child_timeout_stays_inside_requested_limit(attempt, monkeypatch):
    inst, source, _, ready = attempt
    inst.config = {"cache_native": {"path": str(source)}, "budget_policy_sha256": "pinned"}
    inst.profiles_path = source
    monkeypatch.setattr(late, "time", SimpleNamespace(monotonic=lambda: 490.13274336283183))
    run = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(ready).encode()))
    monkeypatch.setattr(late.subprocess, "run", run)
    assert late.current_budget(Mock(), inst) == ready
    assert run.call_args.kwargs["timeout"] == 30


@pytest.mark.parametrize("case", ["denied", "policy", "wrong-start", "strict", "lost-reservation"])
def test_other_gates_retain_their_original_stop(attempt, election, case):
    states, refused, _, observer, now = election
    first = refused("rate_snapshot_stale")
    if case == "denied":
        states.extend([first, (3, {"state": "wait", "ready": False, "reason": "budget_low"})])
    elif case == "lost-reservation":
        states.extend([first, refused("own_reservation_binding_changed")])
    else:
        if case == "policy":
            first[1]["effective_policy_sha256"] = "different"
        elif case == "wrong-start":
            first[1]["started_at"] = "different"
        else:
            late.sys.argv.remove("--election-budget")
        states.append(first)
    assert late.main() == 2
    assert now[0] == (105 if case in ("denied", "lost-reservation") else 100)
    observer.assert_not_called()
    assert not list(attempt[0].data_dir.rglob("observe.intent.json"))
