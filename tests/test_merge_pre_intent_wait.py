"""A final Source collision wakes only a new, ordinary signed MERGE election."""
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from promptpilot import pipeline_item_holds, pipeline_source_refresh, project_pipeline as pp
from promptpilot import config, entrypoint, fallback_handoff, merge_pre_intent_wait, pipeline_insights as pi

from tests.source_cost_fixtures import checker_receipt
from tests.test_fallback_handoff import health
from tests.test_merge_checkpoint import BASE, OLD, dispatch, elect
from tests.test_merge_final_source import aged_waiter, merge_dispatch as merge_dispatch
from tests.test_pipeline_source_refresh import continuation as continuation, ledger, targeted_merge as targeted_merge
from tests.test_merge_source_wait import rolling_tail as rolling_tail, rotate_tail


def test_checkpoint_keeps_explicit_module_runtime(tmp_path):
    prefix = [str(tmp_path / "native runtime" / "python.exe"), "-m", "promptpilot.project_pipeline"]
    assert pi._checkpoint_command(prefix + ["--config", "a.json", "next", "merge"], "merge") == prefix
    default = pi._expanded_command(["{python}", *prefix[1:]], "merge")
    assert pi._checkpoint_command(["custom", "next", "merge"], "merge") == default
    assert pi._checkpoint_command([prefix[0], "-m", "other", "next", "merge"], "merge") == default


def envelope(route):
    return json.loads(route["prompt"].split("```json\n")[-1].split("\n```")[0])


@pytest.fixture
def ordinary(merge_dispatch, monkeypatch):
    return start_ordinary(merge_dispatch, monkeypatch)


def start_ordinary(f, monkeypatch, stage="merge", *, parent_hint=None):
    monkeypatch.setattr(config, "PIPELINE_SNAPSHOT_INTERVAL", 120)
    q = f.profile["queues"][0]
    q["item_blockers"] = True
    q["dispatch_gate"] = {"require_fresh_snapshot": True}
    q["execution"]["merge_confirmation"] = "bounded-v1"
    f.health = elect(f, monkeypatch, OLD, stage)
    if parent_hint is not None:
        f.health["merge_executable"][0]["base_sync_candidate"] = {
            "from": "a" * 40, "base": "f" * 40, "to": parent_hint, "source": "head_parents",
            "current_head_reviewed": True, "from_review": {"state": "missing", "sha": "a" * 40},
            "consumer_must_verify": ["base_ancestry", "merge_tree", "required_checks", "timeline_epoch"],
        }
    monkeypatch.setattr(pi, "_run_profile_health_check", lambda *_: checker_receipt(f.health))
    def publish():
        return pi.analyze("example", f.db.list_series(), use_cache=False, refresh_diagnostics=True)
    f.publish = publish
    f.data = publish()
    f.first = dispatch(f)
    assert f.first["action"] == "prompt", f.first
    monkeypatch.setenv("PP_TASK_ID", str(f.task.id))
    monkeypatch.setenv("PP_TASK_STARTED_AT", f.task.started_at.isoformat())
    return f


def observe(f, monkeypatch, capsys, *, head=OLD, base=BASE, prepare_local=False):
    key = "prepare_local_tree_command" if prepare_local else "before_intent_wait_command"
    cmd = list(envelope(f.first)[key])
    cmd[cmd.index("<planned_base>")] = base
    cmd[cmd.index("--from") + 1] = head
    monkeypatch.setattr(sys, "argv", ["pp", "pipelinectl", *cmd[cmd.index("merge-checkpoint"):]])
    with pytest.raises(SystemExit) as invoked:
        entrypoint.main()
    result = json.loads(capsys.readouterr().out)
    assert result["product_mutation_authorized"] is False
    assert invoked.value.code == int(result["state"] == "refused")
    return result


def leave(f, result, verdict="ПУСТО"):
    pi.release_execution_admission()
    f.db.mark_completed(f.task.id, result, verdict=verdict)
    f.db.repair_active_series_occurrences(repeat_guard_series_ids=[f.task.series_id])


def claim(f):
    f.task = f.db.get_next_runnable()
    assert f.task is not None
    f.db.set_session_id(f.task.id, "resume-session")
    f.task = f.db.get_task(f.task.id)


@pytest.mark.parametrize("change", [None, "pending-send", "malformed-hint"])
def test_reviewed_merge_commit_can_wait_before_first_send(merge_dispatch, monkeypatch, capsys, change):
    from promptpilot import merge_checkpoint

    f = start_ordinary(merge_dispatch, monkeypatch, parent_hint=BASE if change == "malformed-hint" else OLD)
    if change == "pending-send":
        key = merge_checkpoint.pending_key(f.profile["repository"], {"number": 42, "head": OLD})
        f.db.set_setting(key, "pending")
    pi._discard_cache("example")
    result = observe(f, monkeypatch, capsys)
    if change:
        assert result["state"] == "refused"
        assert not f.db.get_setting(merge_pre_intent_wait._key("example"))
    else:
        assert (result["state"], result["reason"]) == ("wait", "invalidated")
        assert f.db.get_setting(merge_pre_intent_wait._key("example"))


@pytest.mark.parametrize("change", [None, "fingerprint", "different-head", "second-held", "expired-hold",
                                    "pending-send", "pending-intent", "old-index", "owner"])
def test_first_ordinary_hold_defers_without_provider_preflight(
        merge_dispatch, monkeypatch, tmp_path, change):
    from promptpilot import merge_checkpoint

    f = start_ordinary(merge_dispatch, monkeypatch)
    pi.release_execution_admission()
    repo = f.profile["repository"]
    adapter = {"repository": repo, "trusted_account": "owner", "health_command": ["checker"],
               "fallback_handoff": "target-v1"}
    adapter_path = tmp_path / "adapter.json"
    adapter_path.write_text(json.dumps(adapter), encoding="utf-8")
    q = f.profile["queues"][0]
    q["execution"]["command"] = ["{python}", "-m", "promptpilot.project_pipeline", "--config",
                                 str(adapter_path), "next", "merge"]
    monkeypatch.setenv("PP_PIPELINE_STATE_DIR", str(tmp_path))
    index = pp._new_merge_comment_index(adapter)
    index.update(initialized=True, checkpoint=pp._format_github_timestamp(
        pp._utc_now() - timedelta(minutes=31 if change == "old-index" else 0)))
    if change == "pending-intent":
        marker = f"<!-- pp:merge-cleanup-intent head={OLD} proof-sha256={'a' * 64} body-sha256={'b' * 64} issues=none -->"
        comment = {"id": 51, "body": marker, "user": {"login": "owner"}, "created_at": "date",
                   "updated_at": "date", "issue_url": f"https://api.github.com/repos/{repo}/issues/43"}
        intent = pp.parse_merge_intent(comment, adapter)
        assert intent is not None
        index["intents"]["51"] = intent
    pp._write_merge_comment_index(pp._merge_comment_index_path(adapter), index)

    target = f.health["merge_executable"][0]
    if change == "owner":
        f.health = health("integration-merge-recovery")
        f.health["integration_owner"]["head"] = OLD
    elif change != "old-index":
        f.health["merge_executable"].append(dict(target, number=43, head=BASE))
    members = [{"number": n, "key": f"pr:{n}", "kind": "pr", "updated_at": "2026-12-06T01:00:00Z",
                "title": str(n), "labels": []} for n in ([42] if change == "old-index" else [42, 43])]
    monkeypatch.setattr(pi, "_github_search", lambda *_: {
        "count": len(members), "items": members, "membership_complete": True})
    data = f.publish()
    if change == "pending-send":
        f.db.set_setting(merge_checkpoint.pending_key(repo, {"number": 43, "head": BASE}), "pending")
    number = 43 if change == "second-held" else 42
    head = BASE if change in {"different-head", "second-held"} else OLD
    at = time.time() - (pipeline_item_holds.TTL + 10 if change == "expired-hold" else 0)
    hold = {"head": head, "stage": "merge", "at": at}
    if change == "fingerprint":
        hold = {"fingerprint": pipeline_item_holds.fingerprints(data, q)[str(number)], "at": at}
    f.db.set_setting(pipeline_item_holds.PREFIX + str(f.task.series_id), json.dumps({str(number): hold}))
    preflights = []

    def preflight(_execution, command, *_args, **_kwargs):
        preflights.append(command)
        return {"action": "wait", "reason": "canonical scheduler path"}

    monkeypatch.setattr(pi, "_tool_preflight", preflight)
    gate = pi.dispatch_gate(f.task)
    route = dispatch(f)
    if change in (None, "fingerprint"):
        assert gate["action"] == route["action"] == "defer"
        assert "#42" in gate["reason"] and route["reason"] == gate["reason"]
        assert not preflights
        assert f.db.pipeline_github_budget_reservations("github-default")["count"] == 0
    else:
        assert gate is None or "waiting on local admission hold" not in gate["reason"]
        if change == "old-index":
            assert gate is None  # the general all-held gate must allow periodic intent reconciliation
        assert sum(command[-2:] == ["next", "merge"] for command in preflights) == 1


@pytest.mark.parametrize("reason", ["scan_in_progress", "invalidated"])
def test_wait_defers_without_provider_until_publication_then_rechecks(ordinary, monkeypatch, capsys, reason):
    f = ordinary
    if reason == "invalidated":
        pi._discard_cache("example")
    else:
        assert f.db.acquire_pipeline_scan_lease("github-default", "sampler", 120)["acquired"]
        final = pipeline_source_refresh.refresh("example", f.env, final=True)
        assert final["state"] == "wait" and final["budget"]["state"] == "scan_in_progress"
    seen = observe(f, monkeypatch, capsys)
    assert seen["reason"] == reason, seen
    leave(f, seen["result_line"])
    if reason == "scan_in_progress":
        assert f.db.release_pipeline_scan_lease("github-default", "sampler")
    sid = f.task.series_id
    assert f.db.series_action(sid, "run_now")
    claim(f)
    with monkeypatch.context() as m:
        m.setattr(pi, "_tool_preflight", lambda *_: pytest.fail("held the worker for an old snapshot"))
        m.setattr(pi, "_github_rate_limits", lambda: pytest.fail("scanned before publication"))
        m.setattr(pi, "analyze", lambda *_a, **_kw: pytest.fail("recursive refresh while waiting"))
        assert pi.dispatch_gate(f.task)["action"] == "defer"
        assert dispatch(f)["action"] == "defer"
    assert f.db.pipeline_github_budget_reservations("github-default")["count"] == 0
    assert f.db.defer_task(f.task.id, datetime.now(timezone.utc) + timedelta(minutes=8),
                           expected_started_at=f.task.started_at)
    fresh = f.publish()
    assert fresh["cache"]["token"]["revision"] > f.data["cache"]["token"]["revision"]
    claim(f)  # no run_now: publication itself made the occurrence runnable
    route = dispatch(f)
    payload = envelope(route)
    assert payload["before_intent_resume"] == {"number": 42, "head": OLD, "planned_base": BASE}
    assert route["gate_command"][-1] != f.first["gate_command"][-1]
    assert "gate-fallback" in route["gate_command"]
    assert "текущие HEAD, REVIEW, ship, CI, Source" in route["prompt"]
    pi.release_execution_admission()
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert f.db.defer_task(f.task.id, deadline, expected_started_at=f.task.started_at)
    merge_pre_intent_wait.wake("example", f.profile, fresh)
    f.publish()
    assert f.db.get_next_runnable() is None  # same or additional publication cannot replay the wake


@pytest.mark.parametrize("change", ["head", "lost-ship", "new-review", "new-owner", "base", "ambiguous-result"])
def test_changed_election_or_result_never_receives_old_resume(ordinary, monkeypatch, capsys, change):
    f = ordinary
    pi._discard_cache("example")
    seen = observe(f, monkeypatch, capsys)
    if change == "ambiguous-result":
        leave(f, "ИТОГ: НУЖЕН ЧЕЛОВЕК (результат отправки неизвестен)", "НУЖЕН ЧЕЛОВЕК")
    else:
        leave(f, seen["result_line"])
    fresh_health = health("merge")
    target = fresh_health["merge_executable"][0]
    target["head"] = OLD if change in {"base", "ambiguous-result"} else "e" * 40
    if change == "base":
        target["base_ref_oid"] = "f" * 40
    if change in {"new-review", "lost-ship"}:
        fresh_health["merge_executable"] = []
        next_result = {"action": "empty", "reason": "no eligible MERGE target"}
    else:
        if change == "new-owner":
            fresh_health = health("integration-merge-recovery")
            target = fresh_health["integration_owner"]
        next_result = fallback_handoff.create({"repository": f.profile["repository"]},
                                              fresh_health, "merge", target, "fresh election")
    f.health = fresh_health
    monkeypatch.setattr(pi, "_tool_preflight", lambda *_: next_result)
    f.publish()
    assert f.db.series_action(f.task.series_id, "run_now")
    claim(f)
    route = dispatch(f)
    if change in {"new-review", "lost-ship"}:
        assert route["action"] == "complete_empty"
    else:
        assert "before_intent_resume" not in envelope(route)


@pytest.mark.parametrize("reason", ["stale", "fairness_waiter"])
def test_changed_source_wait_yields_to_ordinary_recurrence(ordinary, monkeypatch, capsys, reason):
    f = ordinary
    pi._discard_cache("example")
    assert pi.read_cached("example", f.db.list_series())["cache"]["invalidated"]
    if reason == "stale":
        # The sampler publishes during preparation; its replacement expires
        # before the executor asks the native command to attest the old wait.
        assert not f.publish()["cache"]["invalidated"]
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + pi._CACHE_TTL_SECONDS + 1)
        cache = pi.read_cached("example", f.db.list_series())["cache"]
        assert cache["stale"] and not cache["invalidated"]
    else:
        aged_waiter(f)
        cache = f.publish()["cache"]
        assert cache["refresh_blocked"] == reason

    before = ledger(f)
    result = observe(f, monkeypatch, capsys)
    assert result == {"state": "wait", "reason": reason, "number": 42, "head": OLD,
                      "result_line": f"ИТОГ: ПУСТО — нет допуска: {reason}",
                      "product_mutation_authorized": False}
    assert ledger(f) == before
    key = merge_pre_intent_wait._key("example")
    assert not f.db.get_setting(key)
    assert not f.db.get_setting(key + ":wake")
    leave(f, result["result_line"])
    assert not json.loads(f.db.get_setting(f"pipeline_item_holds:v1:{f.task.series_id}") or "{}")


def test_replaced_source_profile_before_intent_stops_before_the_gate(rolling_tail, monkeypatch, capsys):
    f = start_ordinary(rolling_tail, monkeypatch)
    initial_hash = envelope(f.first)["elected_source_profile_hash"]
    assert "Перед первым gate и intent также сверь" in f.first["prompt"]
    rotate_tail(f.profile)
    fresh = f.publish()
    assert fresh["cache"]["profile_hash"] != initial_hash
    assert not fresh["cache"]["stale"] and not fresh["cache"].get("refresh_blocked")
    budget = ledger(f)
    wait = observe(f, monkeypatch, capsys)
    assert (wait["state"], wait["reason"]) == ("wait", "election_profile_changed")
    assert ledger(f) == budget
    assert not f.db.get_setting(merge_pre_intent_wait._key("example"))


@pytest.mark.parametrize("budget_wait", [False, True])
def test_observer_rejects_wrong_claim_and_pending_send(ordinary, monkeypatch, capsys, budget_wait):
    f = ordinary
    pi._discard_cache("example")
    if budget_wait:
        aged_waiter(f)
        assert f.publish()["cache"]["refresh_blocked"] == "fairness_waiter"
    assert observe(f, monkeypatch, capsys, head="d" * 40)["state"] == "refused"
    assert observe(f, monkeypatch, capsys, base=OLD)["state"] == "refused"
    from promptpilot import merge_checkpoint
    f.db.set_setting(merge_checkpoint.pending_key(f.profile["repository"], {"number": 42, "head": OLD}), "pending")
    assert observe(f, monkeypatch, capsys)["state"] == "refused"
    assert not f.db.get_setting(merge_pre_intent_wait._key("example"))


def test_optional_hint_does_not_break_accepted_source_publication(ordinary, monkeypatch):
    f = ordinary
    pi.release_execution_admission()
    f.db.set_setting(merge_pre_intent_wait._key("example"), '{"source":')
    assert f.publish()["cache"]["complete"]
    def locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(merge_pre_intent_wait, "_wake_published", locked)
    assert f.publish()["cache"]["complete"]

@pytest.mark.parametrize("prepare_local", [False, True])
def test_pre_intent_command_in_separate_native_process(ordinary, monkeypatch, tmp_path, prepare_local):
    f = ordinary
    pi._discard_cache("example")
    profile = tmp_path / "profiles.json"
    profile.write_text(json.dumps({"profiles": {"example": f.profile}}), encoding="utf-8")
    command = "prepare_local_tree_command" if prepare_local else "before_intent_wait_command"
    cmd = list(envelope(f.first)[command])
    cmd[cmd.index("<planned_base>")] = BASE
    # The Mac build qualifies the same CLI against its packaged executable.
    executable = os.environ.get("PP_TEST_MAC_NATIVE_BINARY")
    if executable:
        assert Path(executable).is_file()
        cmd = [executable, "pipelinectl", *cmd[cmd.index("merge-checkpoint"):]]
    env = dict(os.environ, PP_DATA_DIR=str(tmp_path), PP_PIPELINE_PROFILES=str(profile),
               PP_PIPELINE_SNAPSHOT_INTERVAL="120", PP_CODEX_APP_SERVER="0", PYTHONIOENCODING="utf-8")
    result = subprocess.run(cmd, cwd=Path(__file__).resolve().parents[1], env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(result.stdout)
    assert observed["reason"] == "invalidated" and observed["product_mutation_authorized"] is False
    assert observed["state"] == ("prepare" if prepare_local else "wait")
    assert bool(f.db.get_setting(merge_pre_intent_wait._key("example"))) is not prepare_local


@pytest.fixture
def prepared(merge_dispatch, monkeypatch, tmp_path, request):
    from promptpilot import project_pipeline as project
    from tests.test_base_sync_carry import commit, git

    f = merge_dispatch
    intent_mode = getattr(request, "param", None)
    if intent_mode:
        f.profile["repository"] = "ivanarama/onebase"
    f.work = tmp_path / "merge"
    git(tmp_path, "init", "-qb", "main", str(f.work))
    commit(f.work, "common", old="common")
    git(f.work, "checkout", "-qb", "feature")
    f.head = commit(f.work, "feature", feature="new")
    git(f.work, "checkout", "-q", "main")
    f.base = commit(f.work, "base", base="new")
    git(f.work, "checkout", "-q", "feature")
    git(f.work, "merge", "--no-commit", "--no-ff", f.base)
    f.tree = git(f.work, "write-tree")
    git(f.work, "update-ref", "refs/pull/42/head", f.head)
    global_config = tmp_path / "test.gitconfig"
    git(f.work, "config", "--file", str(global_config), f"url.{f.work.as_uri()}.insteadOf",
        "https://github.com/" + f.profile["repository"] + ".git")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    f.profile["github_budget"].update(essential_snapshot_headroom=True, refresh_ahead_seconds=150)
    f.profile["github_budget"]["costs"]["insights"]["search"] = 0  # the installed Source meter
    monkeypatch.setattr(sys.modules[__name__], "OLD", f.head)
    # The public dispatcher fixture signs this adapter. Use its exact bytes/digest for the CLI.
    monkeypatch.setattr(project, "load_config", lambda _: {"repository": f.profile["repository"]})
    start_ordinary(f, monkeypatch, intent_mode or "merge")
    cmd = envelope(f.first)["resume_intent_source_command" if intent_mode else "prepared_source_command"]
    assert cmd.index("--config") < cmd.index("merge-checkpoint")
    f.command = [*cmd[cmd.index("--config"):]]
    for placeholder, value in (("<planned_base>", f.base), ("<index_tree>", f.tree),
                               ("<merge_worktree>", str(f.work)), ("<original_intent_id>", "168")):
        if placeholder not in f.command:
            continue
        f.command[f.command.index(placeholder)] = value
    return f


def prepared_cli(f, monkeypatch, capsys, *options):
    monkeypatch.setattr(sys, "argv", ["pp", "pipelinectl", *f.command, *options])
    with pytest.raises(SystemExit) as called:
        entrypoint.main()
    result = json.loads(capsys.readouterr().out)
    assert called.value.code == int(result["state"] == "refused")
    assert result["product_mutation_authorized"] is False
    return result


def age_snapshot(f, monkeypatch, seconds):
    published = f.data["cache"]["token"]["generated_at"]
    # Keep monotonic timers live. Live hydration derives cache age from this clock.
    current = published + seconds
    monkeypatch.setattr(time, "time", lambda: current)
    class SourceClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(current, tz)
    monkeypatch.setattr(pi, "datetime", SourceClock)


@pytest.mark.parametrize("reason", ["invalidated", "scan_in_progress", "stale"])
def test_prepare_locally_during_source_wait_then_use_reserved_final_check(
        prepared, monkeypatch, capsys, reason):
    f = prepared
    if reason == "stale":
        age_snapshot(f, monkeypatch, 312)
    elif reason == "invalidated":
        pi._discard_cache("example")
    else:
        assert f.db.acquire_pipeline_scan_lease("github-default", "sampler", 120)["acquired"]
    initial = ledger(f)
    with monkeypatch.context() as m:
        m.setattr(pi, "_github_rate_limits", lambda: pytest.fail("local preparation contacted GitHub"))
        m.setattr(pi, "analyze", lambda *_a, **_kw: pytest.fail("local preparation refreshed Source"))
        seen = observe(f, m, capsys, head=f.head, base=f.base, prepare_local=True)
    assert (seen["state"], seen["reason"], seen["base"]) == ("prepare", reason, f.base)
    assert not f.db.get_setting(merge_pre_intent_wait._key("example"))
    assert ledger(f) == initial
    if reason == "scan_in_progress":
        assert f.db.release_pipeline_scan_lease("github-default", "sampler")
    final = prepared_cli(f, monkeypatch, capsys)
    assert (final["state"], final["base"], final["tree"]) == ("observed", f.base, f.tree)


@pytest.mark.parametrize("blocker", ["changed-base", "pending-send", "low", "no-credit"])
def test_local_preparation_stops_at_real_blockers(prepared, monkeypatch, capsys, blocker):
    from promptpilot import merge_checkpoint

    f = prepared
    if blocker == "pending-send":
        f.db.set_setting(merge_checkpoint.pending_key(
            f.profile["repository"], {"number": 42, "head": f.head}), "pending")
    elif blocker == "no-credit":
        age_snapshot(f, monkeypatch, 312)
        assert prepared_cli(f, monkeypatch, capsys)["state"] == "observed"
        pi._discard_cache("example")
    else:
        cached = pi.read_cached("example", f.db.list_series())
        if blocker == "changed-base":
            cached["diagnostics"]["merge_executable"][0]["base_ref_oid"] = "e" * 40
        else:
            cached["cache"]["refresh_blocked"] = "low"
        monkeypatch.setattr(pi, "read_cached", lambda *_: cached)
    seen = observe(f, monkeypatch, capsys, head=f.head, base=f.base, prepare_local=True)
    if blocker in {"low", "no-credit"}:
        assert (seen["state"], seen["reason"]) == ("wait", "low" if blocker == "low" else "invalidated")
    else:
        assert seen["state"] == "refused"


@pytest.mark.parametrize("age", [99, 269, 312])
def test_reserved_pre_intent_source_reuses_worktree_and_one_credit(prepared, monkeypatch, capsys, age):
    f = prepared
    before = ledger(f)
    age_snapshot(f, monkeypatch, age)
    initial = f.data["cache"]["token"]["revision"]
    observed = prepared_cli(f, monkeypatch, capsys)
    assert observed["state"] == "observed", observed
    assert (observed["head"], observed["base"], observed["tree"]) == (f.head, f.base, f.tree)
    assert (observed["source_token"]["revision"] > initial) == (age >= 150)
    assert (ledger(f) != before) == (age >= 150)
    after = ledger(f)
    assert prepared_cli(f, monkeypatch, capsys) == observed
    assert ledger(f) == after


@pytest.mark.parametrize(
    "prepared,age,refreshed",
    [("integration-merge-recovery", 312, True), ("merge", 312, True), ("merge", 99, False)],
    indirect=["prepared"],
)
def test_published_intent_reuses_prepared_tree_with_the_correct_credit(
        prepared, monkeypatch, capsys, age, refreshed):
    from promptpilot import merge_branch_plan, project_pipeline

    f = prepared
    seen = []
    monkeypatch.setattr(project_pipeline, "GitHub", lambda: object())

    def read_intent(gh, adapter, number, intent, old, base):
        assert (adapter["repository"], number, intent, old, base) == (
            "ivanarama/onebase", 42, 168, f.head, f.base)
        seen.append(intent)

    monkeypatch.setattr(merge_branch_plan, "read_intent", read_intent)
    age_snapshot(f, monkeypatch, age)
    before = ledger(f)
    if refreshed:
        aged_waiter(f)
    observed = prepared_cli(f, monkeypatch, capsys)
    assert observed["state"] == "observed", observed
    assert observed["intent"] == 168 and seen == [168, 168]
    assert observed["tree"] == f.tree
    assert (ledger(f) != before) is refreshed
    assert (observed["source_token"]["revision"] > f.data["cache"]["token"]["revision"]) is refreshed


@pytest.mark.parametrize("prepared", ["integration-merge-recovery"], indirect=True)
def test_changed_existing_intent_does_not_spend_refresh(prepared, monkeypatch, capsys):
    from promptpilot import merge_branch_plan, project_pipeline

    monkeypatch.setattr(project_pipeline, "GitHub", lambda: object())

    def changed(*_args):
        raise ValueError("edited incident intent")

    monkeypatch.setattr(merge_branch_plan, "read_intent", changed)
    age_snapshot(prepared, monkeypatch, 312)
    before = ledger(prepared)
    result = prepared_cli(prepared, monkeypatch, capsys)
    assert result["state"] == "refused" and result["reason"] == "edited incident intent"
    assert ledger(prepared) == before


@pytest.mark.parametrize("prepared", ["integration-merge-recovery"], indirect=True)
@pytest.mark.parametrize("invalidate", [False, True])
def test_cli_checks_source_again_after_readonly_send_plan(prepared, monkeypatch, capsys, invalidate):
    from promptpilot import merge_branch_plan, project_pipeline

    f = prepared
    cmd = envelope(f.first)["branch_send_plan_command"]
    cmd = [*cmd[cmd.index("--config"):]]
    for token, value in (("<planned_base>", f.base), ("<index_tree>", f.tree),
                         ("<merge_worktree>", str(f.work)), ("<original_intent_id>", "168"),
                         ("<prepared_commit>", "a" * 40)):
        cmd[cmd.index(token)] = value
    f.command = cmd
    monkeypatch.setattr(project_pipeline, "GitHub", lambda: object())

    def read_plan(gh, adapter, args):
        assert (args.old, args.base, args.tree, args.intent) == (f.head, f.base, f.tree, 168)
        if invalidate:
            pi._discard_cache("example")
        return {"state": "planned", "product_mutation_authorized": False}

    monkeypatch.setattr(merge_branch_plan, "prepare", read_plan)
    assert prepared_cli(f, monkeypatch, capsys)["state"] == ("wait" if invalidate else "planned")


@pytest.mark.parametrize("change", ["index", "base", "prior-send", "config", "after-index", "after-owner", "after-main", "after-pr"])
def test_changed_prepared_facts_refuse_before_gate(prepared, monkeypatch, capsys, change):
    from promptpilot import project_pipeline as project, merge_checkpoint
    from tests.test_base_sync_carry import git
    f = prepared
    age_snapshot(f, monkeypatch, 269)
    before = ledger(f)

    def change_index():
        (f.work / "feature").write_text("new staged content")
        git(f.work, "add", "feature")

    if change == "index":
        change_index()
    elif change == "base":
        f.command[f.command.index("--base") + 1] = "a" * 40
    elif change == "prior-send":
        f.db.set_setting(merge_checkpoint.pending_key(f.profile["repository"], {"number": 42, "head": f.head}), "sent")
    elif change == "config":
        monkeypatch.setattr(project, "load_config", lambda _: {"repository": "other/repo"})
    else:
        refresh = pipeline_source_refresh.refresh
        def changed(*args, **kwargs):
            if change == "after-owner":
                f.health = health("integration-merge-recovery")
            result = refresh(*args, **kwargs)
            if change == "after-index":
                change_index()
            if change == "after-main":
                git(f.work, "update-ref", "refs/heads/main", f.head)
            if change == "after-pr":
                git(f.work, "update-ref", "refs/pull/42/head", f.base)
            return result
        monkeypatch.setattr(pipeline_source_refresh, "refresh", changed)
    assert prepared_cli(f, monkeypatch, capsys)["state"] == "refused"
    if not change.startswith("after-"):
        assert ledger(f) == before


def test_previously_attempted_refresh_is_passive_even_under_contention(prepared, monkeypatch, capsys):
    f = prepared
    age_snapshot(f, monkeypatch, 312)
    aged_waiter(f)
    before = ledger(f)
    monkeypatch.setattr(pipeline_source_refresh, "refresh", lambda *_a, **_kw: pytest.fail("unexpected scan"))
    result = prepared_cli(f, monkeypatch, capsys, "--passive-only")
    assert result["state"] == "wait" and result["reason"] == "stale"
    assert ledger(f) == before


def patch_prepared_wait(monkeypatch, sleep, monotonic=time.monotonic):
    # Git subprocess polling can call time.sleep before the final scan starts.
    # Only the publication wait inside the checkpoint may fire this callback.
    clock = SimpleNamespace(time=time.time, monotonic=monotonic, sleep=sleep)
    monkeypatch.setattr(merge_pre_intent_wait, "time", clock)


def test_busy_scanner_publishes_during_prepared_wait(prepared, monkeypatch, capsys):
    from promptpilot import merge_election_source
    f = prepared
    age_snapshot(f, monkeypatch, 269)
    assert f.db.acquire_pipeline_scan_lease("github-default", "sampler", 120)["acquired"]
    before = ledger(f)
    waits = []
    original = f.data["cache"]["token"]

    def publish(seconds):
        assert not waits and 0 < seconds <= 3
        waits.append(seconds)
        assert f.db.release_pipeline_scan_lease("github-default", "sampler")
        assert f.publish()["cache"]["token"]["revision"] > original["revision"]
    patch_prepared_wait(monkeypatch, publish)
    monkeypatch.setattr(pipeline_source_refresh, "refresh", lambda *_a, **_kw: pytest.fail("duplicate scan"))
    result = prepared_cli(f, monkeypatch, capsys)
    assert waits and result["state"] == "observed" and result["source_token"]["revision"] > original["revision"]
    assert ledger(f) == before and not merge_election_source._scan_owner("github-default")


def test_credit_disappears_after_check_no_unreserved_scan(prepared, monkeypatch, capsys):
    f = prepared
    age_snapshot(f, monkeypatch, 269)
    admit = pi._admit_scan_budget
    seen = []

    def raced(policy, limits, reservations, lease, priority, task_id, final_source):
        assert final_source and reservations["final_source_cost"] and lease.continuation.require_final_credit
        seen.append(True)
        changed = dict(reservations, final_source_cost=None)
        return admit(policy, limits, changed, lease, priority, task_id, final_source)
    monkeypatch.setattr(pi, "_admit_scan_budget", raced)
    monkeypatch.setattr(pi, "_analyze_without_budget", lambda *_a, **_kw: pytest.fail("unreserved scan"))
    before = ledger(f)
    result = prepared_cli(f, monkeypatch, capsys)
    assert seen == [True] and result["state"] == "wait" and result["reason"] == "ledger_changed"
    assert ledger(f) == before
    prepared_cli(f, monkeypatch, capsys)
    assert seen == [True]  # a lost admission cannot request a second refresh in this execution


def test_hard_floor_defers_prepared_source(prepared, monkeypatch, capsys):
    from tests.source_cost_fixtures import observed_rates
    from tests.test_github_budget import _limits
    f = prepared
    age_snapshot(f, monkeypatch, 269)
    before = ledger(f)
    monkeypatch.setattr(pi, "_github_rate_limits", lambda: observed_rates(_limits(core=1)))
    monkeypatch.setattr(pi, "_analyze_without_budget", lambda *_a, **_kw: pytest.fail("scan below floor"))
    result = prepared_cli(f, monkeypatch, capsys)
    assert result["state"] == "wait" and result["reason"] == "low"
    assert ledger(f) == before


@pytest.mark.parametrize("age", [269, 312])
def test_cached_fairness_wait_uses_only_own_reserved_credit(prepared, monkeypatch, capsys, age):
    f = prepared
    age_snapshot(f, monkeypatch, age)
    other_task, waiting_since = aged_waiter(f)
    assert f.publish()["cache"]["refresh_blocked"] == "fairness_waiter"
    original = f.data["cache"]["token"]["revision"]
    result = prepared_cli(f, monkeypatch, capsys)
    assert result["state"] == "observed" and result["source_token"]["revision"] > original
    with f.db._connect() as conn:
        waiter = conn.execute("SELECT budget_wait_scope,budget_wait_started_at FROM tasks WHERE id=?", (other_task,))
        assert tuple(waiter.fetchone()) == ("github-default", waiting_since)


def test_prepared_observation_must_include_its_new_publication(prepared, monkeypatch, capsys):
    f = prepared
    age_snapshot(f, monkeypatch, 269)
    refresh = pipeline_source_refresh.refresh
    def newer_receipt(*args, **kwargs):
        result = refresh(*args, **kwargs)
        assert result["state"] == "refreshed"
        return dict(result, snapshot_token=dict(result["snapshot_token"], revision=result["snapshot_token"]["revision"] + 1))
    monkeypatch.setattr(pipeline_source_refresh, "refresh", newer_receipt)
    result = prepared_cli(f, monkeypatch, capsys)
    assert result["state"] == "refused" and "differs from the reserved publication" in result["reason"]


@pytest.mark.parametrize("collision", ["invalidated", "budget_in_flight", "hard-budget", "changed-target"])
def test_prepared_source_recovers_on_new_publication_without_second_scan(
        prepared, monkeypatch, capsys, collision):
    f = prepared
    age_snapshot(f, monkeypatch, 269)
    refresh = pipeline_source_refresh.refresh
    scanned, slept = [], []

    def collide(*args, **kwargs):
        scanned.append(True)
        if collision in {"invalidated", "changed-target"}:
            result = refresh(*args, **kwargs)
            assert result["state"] == "refreshed"
            pi._discard_cache("example")
            return result
        return {"state": "wait", "source_refreshed": False,
                "reason": "low" if collision == "hard-budget" else collision}

    def publish(seconds):
        assert not slept and 0 < seconds <= 3
        slept.append(seconds)
        if collision == "changed-target":
            f.health["merge_executable"][0]["head"] = "e" * 40
        assert f.publish()["cache"]["complete"]

    monkeypatch.setattr(pipeline_source_refresh, "refresh", collide)
    patch_prepared_wait(monkeypatch, publish)
    result = prepared_cli(f, monkeypatch, capsys)
    assert scanned == [True]
    if collision == "hard-budget":
        assert (result["state"], result["reason"], slept) == ("wait", "low", [])
    elif collision == "changed-target":
        assert result["state"] == "refused" and slept
    else:
        assert result["state"] == "observed" and slept
        assert result["source_token"]["revision"] > f.data["cache"]["token"]["revision"]


def test_unfinished_competing_scan_yields_with_old_wait_receipt(prepared, monkeypatch, capsys):
    f = prepared
    age_snapshot(f, monkeypatch, 312)
    before = ledger(f)
    assert f.db.acquire_pipeline_scan_lease("github-default", "sampler", 300)["acquired"]
    clock = [0]
    patch_prepared_wait(monkeypatch, lambda seconds: clock.__setitem__(0, clock[0] + seconds),
                        monotonic=lambda: clock[0])
    monkeypatch.setattr(pipeline_source_refresh, "refresh", lambda *_a, **_kw: pytest.fail("duplicate scan"))
    result = prepared_cli(f, monkeypatch, capsys)
    assert (result["state"], result["reason"]) == ("wait", "scan_in_progress")
    assert 0 < clock[0] <= 120 and ledger(f) == before
    assert f.db.get_setting(merge_pre_intent_wait._key("example"))
