import subprocess
from types import SimpleNamespace

import pytest

from promptpilot import candidate_environment as env, pipeline_insights as pi
from promptpilot.models import TaskCreate


@pytest.fixture
def admission(isolated_db, monkeypatch, tmp_path):
    task = isolated_db.create_task(TaskCreate(prompt="Example - FIX", recurrence="15m"))
    rules = [{"number": 1, "head": "a"*40, "git_tree": "b"*40, "linux_docker": True},
             {"number": 2, "head": "a"*40, "host": "darwin/amd64"}]
    policy = {"active_fields": ["candidates"], "max_active": 2,
              "allow_when_match": [{"key": "stage", "values": ["review"]}],
              "candidate_field": "candidates",
              "candidate_environment": {"repository_dir": str(tmp_path), "rules": rules}}
    queue = {"id": "fix", "series_contains": "Example - FIX", "item_blockers": True,
             "item_error_holds": True, "dispatch_gate": {"backpressure": policy}}
    profile = {"queues": [queue]}
    items = [{"number": n, "head": "a"*40, "stage": "review", "updated_at": "2026-10-01"}
             for n in [1, 2, 3]]
    data = {"queues": [{"id": "fix", "membership_complete": True,
                        "backlog": 3, "admission_items": items}],
            "diagnostics": {"candidates": items, "fix_candidates": items},
            "cache": {"complete": True, "stale": False, "available": True}}
    monkeypatch.setattr(pi, "_profiles", lambda: {"example": profile})
    monkeypatch.setattr(pi, "read_cached", lambda *_: data)
    monkeypatch.setattr(pi, "analyze", lambda *a, **kw: data)
    monkeypatch.setattr(env.platform, "system", lambda: "Windows")
    monkeypatch.setattr(env.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(env, "_probe", lambda *_: "")

    def dispatch():
        data["cache"]["profile_hash"] = pi._profile_fingerprint(profile)
        return pi.dispatch_gate(task)

    return dispatch, data, policy, task


def test_same_repo_write_is_bound_to_current_head(admission):
    dispatch, data, policy, _ = admission
    policy["candidate_environment"] = {"rules": [], "require_same_repo_write": True}
    first, second, third = data["queues"][0]["admission_items"]
    for item in (first, second, third):
        item.update(kind="pr", write_scope={"head": "a"*40, "fork": False, "permission": "ADMIN"})
    first["write_scope"]["fork"] = True
    second["write_scope"]["permission"] = "READ"
    assert dispatch()["allowed_numbers"] == [3]
    third["write_scope"]["head"] = "b"*40
    assert dispatch()["action"] == "defer"
    del third["write_scope"]
    assert dispatch()["action"] == "defer"
    second["write_scope"]["permission"] = "WRITE"
    assert dispatch()["allowed_numbers"] == [2]
    third.update(kind="issue", stage="fix-issue", head="")
    policy["allow_when_match"].append({"key": "stage", "values": ["fix-issue"]})
    assert dispatch()["allowed_numbers"] == [2, 3]


def test_missing_environment_and_later_recovery(admission, monkeypatch):
    dispatch, data, policy, _ = admission
    gate = dispatch()
    assert gate["allowed_numbers"] == [3]
    assert gate["environment_waits"] == {1: ["Git tree bbbbbbbb", "Docker Linux"], 2: ["darwin/amd64"]}
    assert "только номера 3." in gate["prompt_constraint"]
    monkeypatch.setattr(env, "_probe", lambda args, _: "tree" if args[0] == "git" else "linux")
    assert dispatch()["allowed_numbers"] == [1, 3]
    monkeypatch.setattr(env.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(env.platform, "machine", lambda: "x86_64")
    assert dispatch()["allowed_numbers"] == [1, 2, 3]


def test_environment_and_automatic_hold_together(admission, isolated_db):
    dispatch, data, policy, task = admission
    assert dispatch()["allowed_numbers"] == [3]
    isolated_db.mark_completed(task.id, "ИТОГ: НЕ СМОГ (PR #3 — нет ресурсов)", verdict="НЕ СМОГ")
    isolated_db.pause_pipeline_series_on_repeated_blocker(task.series_id, task.id)
    assert not isolated_db.list_series()[0]["paused"]
    assert dispatch()["action"] == "defer"
    data["diagnostics"]["candidates"][0]["head"] = "c"*40
    assert dispatch()["allowed_numbers"] == [1]


def test_below_threshold_keeps_exclusions_and_optional_scope(admission):
    dispatch, data, policy, _ = admission
    policy["max_active"] = 10
    data["diagnostics"]["candidates"][2]["stage"] = "issue"
    assert dispatch()["allowed_numbers"] == [3]
    policy["restrict_to_matches"] = True
    assert dispatch()["action"] == "defer"


@pytest.mark.parametrize("bad", ["stale", "partial", "head", "rule", "duplicate"])
def test_uncertain_admission_defers_without_probe(admission, bad, monkeypatch):
    dispatch, data, policy, _ = admission
    items = data["diagnostics"]["candidates"]
    if bad == "stale":
        data["cache"]["stale"] = True
    elif bad == "partial":
        data["queues"][0]["membership_complete"] = False
    elif bad == "head":
        del items[0]["head"]
    elif bad == "rule":
        policy["candidate_environment"]["rules"][0]["git_tree"] = "--help"
    else:
        items.append(items[0])
    monkeypatch.setattr(env, "_probe", lambda *_: pytest.fail("unexpected subprocess"))
    assert dispatch()["action"] == "defer"


def test_changed_or_absent_targets_do_not_probe(monkeypatch):
    monkeypatch.setattr(env, "_probe", lambda *_: pytest.fail("unexpected subprocess"))
    config = {"rules": [{"number": 1, "head": "a"*40, "linux_docker": True}]}
    assert env.unavailable(config, []) == {}
    assert env.unavailable(config, [{"number": 1, "head": "d"*40}]) == {}


def test_missing_cli_and_timeout_are_negative_and_shared(monkeypatch):
    monkeypatch.setattr(env.platform, "system", lambda: "Windows")
    calls = []

    def run(args, **kw):
        assert 0 < kw["timeout"] <= 4 and not kw.get("shell")
        calls.append(args)
        if args[2] == "default":
            raise FileNotFoundError
        raise subprocess.TimeoutExpired(args, 4)

    monkeypatch.setattr(env.subprocess, "run", run)
    items = [{"number": n, "head": "a"*40} for n in (1, 2)]
    config = {"rules": [dict(item, linux_docker=True) for item in items]}
    assert env.unavailable(config, items) == {1: ["Docker Linux"], 2: ["Docker Linux"]}
    assert len(calls) == 2


@pytest.mark.parametrize("reported, missing", [
    ("go1.26.11", []), ("go1.26.12", ["Go 1.26.11"]), ("", ["Go 1.26.11"]),
])
def test_pinned_go_checked_offline_once_per_version(monkeypatch, reported, missing):
    monkeypatch.setattr(env.platform, "system", lambda: "Windows")
    monkeypatch.setattr(env.platform, "machine", lambda: "AMD64")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        assert kwargs["env"]["GOTOOLCHAIN"] == "go1.26.11"
        assert kwargs["env"]["GOPROXY"] == kwargs["env"]["GOWORK"] == "off"
        assert kwargs["timeout"] <= 4
        return SimpleNamespace(returncode=0, stdout=reported)

    monkeypatch.setattr(env.subprocess, "run", run)
    items = [{"number": n, "head": "a"*40} for n in (1, 2)]
    config = {"rules": [dict(item, host="darwin/amd64", go_version="1.26.11") for item in items]}
    assert env.unavailable(config, items) == {n: ["darwin/amd64", *missing] for n in (1, 2)}
    assert calls == [("go", "env", "GOVERSION")]
    calls.clear()
    assert env.unavailable(config, [dict(items[0], head="b"*40)]) == {}
    assert not calls
    config["rules"][0]["go_version"] = "auto"
    with pytest.raises(ValueError, match="Go version"):
        env.unavailable(config, items)
    assert not calls


def test_windows_docker_desktop_fallback(monkeypatch):
    monkeypatch.setattr(env.platform, "system", lambda: "Windows")
    monkeypatch.setattr(env.subprocess, "run", lambda args, **kw: SimpleNamespace(
        returncode=0, stdout="windows" if args[2] == "default" else "linux"))
    item = {"number": 1, "head": "a"*40}
    assert env.unavailable({"rules": [dict(item, linux_docker=True)]}, [item]) == {}


def test_external_handoff_reserves_only_pinned_revision():
    rule = {"number": 7, "head": "a"*40, "external_handoff": True}
    config = {"rules": [rule]}
    rows = [{"number": n, "head": "a"*40} for n in (7, 8)]
    assert set(env.unavailable(config, rows)) == {7}
    rows[0]["head"] = "b"*40
    assert not env.unavailable(config, rows)
    rule["external_handoff"] = "yes"
    with pytest.raises(ValueError):
        env.unavailable(config, rows)


def test_issue_handoff_is_scoped_to_one_eligibility_revision():
    rule = {"number": 7, "eligibility_digest": "a"*40, "external_handoff": True}
    cfg = {"rules": [rule]}
    row = {"number": 7, "stage": "fix-issue", "head": "", "eligibility_digest": "a"*40}
    assert set(env.unavailable(cfg, [row])) == {7}
    assert not env.unavailable(cfg, [dict(row, eligibility_digest="b"*40)])
    assert not env.unavailable(cfg, [{"stage": "review", "head": "a"*40, "number": 7}])
    with pytest.raises(ValueError):
        env.unavailable(cfg, [dict(row, eligibility_digest=None)])


def test_extra_priorities_only_below_limit():
    cfg = {"backpressure": {"max_active": 1, "active_fields": ["busy"], "candidate_field": "fix",
                            "allow_when_match": [{"key": "priority", "values": [0]}],
                            "allow_below_limit": [{"key": "priority", "values": [1, 2]}]}}
    d = {"busy": [], "fix": [{"number": i+1, "priority": i} for i in range(4)]}
    assert pi._backpressure_gate(cfg, {"diagnostics": d})["allowed_numbers"] == [1, 2, 3]
    d["busy"].append({"number": 5, "head": "a"*40})
    assert pi._backpressure_gate(cfg, {"diagnostics": d})["allowed_numbers"] == [1]
