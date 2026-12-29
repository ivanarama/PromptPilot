from datetime import datetime
import json
import sys
import time

import pytest

from promptpilot import team_limits as limits, team_worker as worker


def quota(short=10, week=20):
    return dict(primary=dict(usedPercent=short, windowDurationMins=300, resetsAt=int(time.time())+600),
                secondary=dict(usedPercent=week, windowDurationMins=10080, resetsAt=int(time.time())+600))


@pytest.mark.parametrize("hours,hour,allowed", [
    ("00:00-08:00", 0, True), ("00:00-08:00", 8, False),
    ("22:00-07:00", 23, True), ("22:00-07:00", 6, True), ("22:00-07:00", 12, False),
    ("00:00-24:00", 23, True), ("00:00-00:00", 0, False),
])
def test_schedule(hours, hour, allowed):
    assert limits.in_hours(hours, datetime(2026, 1, 1, hour)) == allowed


@pytest.mark.parametrize("make_value,reason", [
    (dict, "quota unknown"), (lambda: quota(50), "reserve_5h"), (lambda: quota(0, 30), "reserve_week"),
    (lambda: quota(49, 29), ""), (lambda: quota(-1), "quota unknown"), (lambda: quota(True), "quota unknown"),
    (lambda: dict(quota(), primary=None), "quota unknown"),
    (lambda: dict(quota(), limitId="other"), "quota unknown"),
    (lambda: dict(quota(), spendControlReached=True), "quota exhausted"),
])
def test_quota(make_value, reason):
    # The full CI suite can take longer than the fixture's lifetime after collection.
    assert limits.quota_reason(limits.DEFAULTS, make_value()) == reason


def test_weekly_only_requires_local_opt_in():
    result = dict(primary=quota()["secondary"], secondary=None)
    assert limits.quota_reason(limits.DEFAULTS, result) == "quota unknown"
    assert not limits.quota_reason(dict(limits.DEFAULTS, reserve_5h=None), result)
    result["primary"]["resetsAt"] = 1
    assert limits.quota_reason(dict(limits.DEFAULTS, reserve_5h=None), result) == "quota unknown"


def test_local_limits_before_claim_and_across_restarts(tmp_path, monkeypatch):
    path = tmp_path / "limits.json"
    path.write_text(json.dumps(dict(limits.DEFAULTS, daily=1, hours="00:00-24:00")))
    monkeypatch.setattr(limits, "read_quota", lambda: {})
    assert limits.guarded(tmp_path, lambda _: pytest.fail()) == "quota unknown"
    monkeypatch.setattr(limits, "read_quota", quota)
    assert limits.guarded(tmp_path, lambda _: "empty") == "empty"
    def fail(charge):
        charge()
        raise RuntimeError
    with pytest.raises(RuntimeError):
        limits.guarded(tmp_path, fail)
    assert limits.guarded(tmp_path, lambda _: pytest.fail()) == "daily limit"
    path.write_text(json.dumps(dict(limits.DEFAULTS, hours="23:00-25:00")))
    with pytest.raises(ValueError):
        limits.guarded(tmp_path, lambda _: pytest.fail())


def test_concurrent_worker_refused(tmp_path):
    with limits.single_worker(tmp_path):
        with pytest.raises(SystemExit):
            with limits.single_worker(tmp_path):
                pytest.fail()


def test_connect_only_never_claims(monkeypatch, tmp_path):
    monkeypatch.setattr(worker.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(worker.shutil, "which", lambda name: name)
    monkeypatch.setattr(worker, "connect", lambda path, url: tmp_path/"profile.json")
    monkeypatch.setattr(worker, "once", lambda *a: pytest.fail())
    monkeypatch.setattr(sys, "argv", ["pp-team", "--connect", "fake"])
    worker.main()
    assert limits.settings(tmp_path/".promptpilot-team") == limits.DEFAULTS


def test_unlimited_daily_only_by_explicit_setting(tmp_path,monkeypatch):
    path=tmp_path/"limits.json"
    for value in (None, True, -1, 101, ""):
        with pytest.raises(ValueError):
            limits.validate(dict(limits.DEFAULTS,daily=value))
    monkeypatch.setattr(limits, "read_quota", quota)
    path.write_text(json.dumps(dict(limits.DEFAULTS,daily="unlimited",hours="00:00-24:00")))
    for _ in range(4):
        assert limits.guarded(tmp_path, lambda charge:charge() or "submitted")=="submitted"
    monkeypatch.setattr(limits,"read_quota",lambda:{})
    assert limits.guarded(tmp_path,lambda _:pytest.fail())=="quota unknown"
    path.write_text(json.dumps(dict(limits.DEFAULTS,daily=0,hours="00:00-24:00")))
    assert limits.guarded(tmp_path,lambda _:pytest.fail())=="daily limit"
