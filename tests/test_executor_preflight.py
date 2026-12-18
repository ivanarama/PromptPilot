import subprocess
import sys
from types import SimpleNamespace

import pytest

from promptpilot import pipeline_insights as pi, worker
from promptpilot.models import TaskCreate


def test_maintenance_resume_preserves_unrelated_holds(isolated_db):
    task = isolated_db.create_task(TaskCreate(prompt="Stage", recurrence="4h"))
    key = f"pipeline_item_holds:v1:{task.series_id}"
    isolated_db.set_setting(key, '{"7":{"task_id":3}}')
    assert isolated_db.series_action(task.series_id, "pause")
    assert isolated_db.series_action(task.series_id, "resume", preserve_holds=True)
    assert isolated_db.get_setting(key) == '{"7":{"task_id":3}}'
    assert isolated_db.series_action(task.series_id, "pause")
    assert isolated_db.series_action(task.series_id, "resume")
    assert not isolated_db.get_setting(key)


@pytest.mark.parametrize("failure", ["exit", "timeout", "missing", "relative", "invalid"])
def test_unavailable_executor_defers_before_election_or_provider(isolated_db, monkeypatch, failure):
    check = {"command": [sys.executable, "private-script"], "timeout_seconds": 30}
    if failure == "invalid":
        check = None
    elif failure == "relative":
        check["command"][0] = "relative"
    queue = {"id": "fix", "series_contains": "Example - FIX", "executor_preflight": check}
    monkeypatch.setattr(pi, "_profiles", lambda: {"example": {"queues": [queue]}})
    isolated_db.create_task(TaskCreate(prompt="Example - FIX\nissue text", recurrence="4h"))
    task = isolated_db.get_next_runnable()
    monkeypatch.setattr(pi, "execution_route", lambda *a, **kw: pytest.fail("started election"))

    def run(command, **kwargs):
        assert failure not in ("relative", "invalid")
        assert command == [sys.executable, "private-script"]
        assert kwargs["timeout"] == 30 and kwargs["stdout"] == subprocess.DEVNULL
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 30)
        if failure == "missing":
            raise FileNotFoundError("private-script")
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(pi.subprocess, "run", run)
    worker._execute_task_body(task)
    saved = isolated_db.get_task(task.id)
    assert saved.status == "pending" and "окружения" in saved.error
    assert not saved.result and "private-script" not in saved.error


def test_executor_uses_only_configured_prompt_constraint(monkeypatch, tmp_path):
    task = SimpleNamespace(series_id=1, prompt="Stage", working_dir=str(tmp_path))
    queue = {"id": "fix", "series_contains": "Stage"}
    monkeypatch.setattr(pi, "_profiles", lambda: {"example": {"queues": [queue]}})
    assert pi.executor_preflight(task) is None
    queue["executor_preflight"] = {"command": [sys.executable, "-c", "print('ignored')"],
                                   "prompt_constraint": "use prepared checkout"}
    assert pi.executor_preflight(task) == {"action": "ready", "prompt_constraint": "use prepared checkout"}
