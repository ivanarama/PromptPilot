"""Exercise first install in a child, without importing the operator's DB or running a provider."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from tools.onebase_windows import install
from tools.onebase_windows.runtime import launch_codex


def artifacts(root):
    root.mkdir()
    repo = root / "onebase"
    contract = repo / ".claude/skills/review-queue/SKILL.md"
    contract.parent.mkdir(parents=True)
    contract.write_bytes(b"fixture")
    (root / "pipelinehealth.exe").write_bytes(b"test fixture only")
    (repo / "pipelinectl.json").write_text(json.dumps({
        "repository": "ivanarama/onebase", "base_branch": "main",
        "trusted_account": "ivanarama", "sync_base_before_health": True,
        "required_checks": ["build"], "health_command": ["checker"],
    }), encoding="utf-8")


def test_new_install_and_refusal_to_overwrite(tmp_path):
    root = (tmp_path / "new worker").resolve()
    artifacts(root)
    code = """
import sys
from pathlib import Path
from tools.onebase_windows import install
root = Path(sys.argv[1])
install.initialize(root, root / 'python.exe', root / 'codex.exe')
from promptpilot import db, pipeline_execution_profiles as profiles, pipeline_insights as pi
assert db.is_paused()
assert len(db.list_series()) == 6 and all(item['paused'] for item in db.list_series())
state = profiles.read('onebase')
assert state['active'] == 'economy'
assert set(state['profiles']) == {'full','economy','flash','flash-auto','community-pilot'}
assert state['profiles']['community-pilot'] == state['profiles']['economy']
assert state['fix_routes']['community-pilot']['mode'] == 'terra-community'
assert state['fix_routes']['community-pilot']['scope'] == 'simple'
assert all(not route['scouts'] for route in state['fix_routes'].values())
assert all((root / file).is_file() for file in install.FILES)
assert profiles.active_fix_route('onebase')['mode'] == 'off'
assert all(p['review']['provider']=='onebase-codex-review' for p in state['profiles'].values())
assert pi._github_budget_policy(pi._profiles()['onebase'])['verify_rest_core']
"""
    source = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PP_DATA_DIR=str(root / "data"),
               PYTHONPATH=os.pathsep.join([str(source), os.environ.get("PYTHONPATH", "")]))
    subprocess.run([sys.executable, "-c", code, str(root)], cwd=tmp_path,
                   env=env, timeout=60, check=True)
    data = root / "data"
    assert len((data / "pipeline-lease.key").read_bytes()) == 32
    assert install.read(root / "prepared_review_pilot_scope.json") == {"allowed": {}, "excluded": []}
    queue = install.read(data / "pipeline_profiles.json")["profiles"]["onebase"]["queues"]
    assert [q["id"] for q in queue if "executor_preflight" in q] == ["fix", "review", "merge"]
    assert install.read(data / "onebase-merge-pipelinectl.json")["verify_base_at_fallback"]
    before = (data / "promptpilot.db").read_bytes()
    with pytest.raises(FileExistsError):
        install.initialize(root, root / "python.exe", root / "codex.exe")
    assert (data / "promptpilot.db").read_bytes() == before


def test_different_project_not_initialized(tmp_path):
    root = tmp_path / "wrong"
    artifacts(root)
    path = root / "onebase/pipelinectl.json"
    path.write_text(json.dumps({**install.read(path), "trusted_account": "other"}), encoding="utf-8")
    with pytest.raises(ValueError, match="trusted account"):
        install.initialize(root, root / "python.exe", root / "codex.exe")
    assert not (root / "data").exists()


@pytest.mark.parametrize("series,stage,enabled,prepared,expected", [
    (3, "fix", True, False, True),
    (4, "review", True, False, True),
    (5, "merge", True, False, True),
    (4, "review", True, True, False),
    (3, "fix", False, False, False),
    (2, "plan", True, False, False),
])
def test_worker_permissions(tmp_path, monkeypatch, series, stage, enabled, prepared, expected):
    root = tmp_path.resolve()
    data = root / "data"
    data.mkdir()
    (data / "codex-path.txt").write_text("codex.exe", encoding="utf-8")
    db = data / "promptpilot.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, status, series_id, started_at, "
                     "working_dir, rights, prompt, provider)")
        conn.execute("CREATE TABLE settings(value)")
        provider = "onebase-codex-review" if stage == "review" else "onebase-codex"
        conn.execute("INSERT INTO tasks VALUES(1,'running',?,'now',?,'full',?,?)",
                     (series, str(root), "OneBase - " + stage.upper(), provider))
        conn.commit()
    finally:
        conn.close()
    monkeypatch.chdir(root)
    monkeypatch.setattr(launch_codex, "ROOT", root)
    monkeypatch.setattr(launch_codex, "CHECKOUT", root)
    monkeypatch.setattr(launch_codex, "DATABASE", db)
    monkeypatch.setenv("PP_DATA_DIR", str(data))
    monkeypatch.setenv("PP_TASK_ID", "1")
    monkeypatch.setenv("PP_TASK_STARTED_AT", "now")
    monkeypatch.setenv("PP_ONEBASE_FULL_ACCESS", "1" if enabled else "0")
    monkeypatch.setenv("PP_PREPARED_REVIEW", "1" if prepared else "")
    monkeypatch.setattr(launch_codex, "worker_env", lambda: {})
    monkeypatch.setattr(sys, "argv", ["launcher", "--json", "-"])
    command = []
    monkeypatch.setattr(subprocess, "call", lambda args, env: command.extend(args) or 0)
    with pytest.raises(SystemExit) as result:
        launch_codex.main()
    assert result.value.code == 0
    assert ("danger-full-access" in command) is expected
    if expected:
        monkeypatch.setenv("PP_TASK_STARTED_AT", "stale")
        with pytest.raises(RuntimeError, match="identity mismatch"):
            launch_codex.main()


@pytest.mark.parametrize("name,verb,mib,stopped", [
    ("golangci-lint.exe", "run", 4097, True),
    ("golangci-lint.exe", "run", 4096, False),
    ("golangci-lint.exe", "version", 4097, False),
    ("go.exe", "run", 4097, False),
])
def test_worker_scopes_lint_memory(name, verb, mib, stopped):
    from types import SimpleNamespace
    exits = []
    child = SimpleNamespace(name=lambda: name, cmdline=lambda: [name, verb],
                            memory_info=lambda: SimpleNamespace(private=mib * 2**20),
                            terminate=lambda: exits.append(1), pid=9)
    root = SimpleNamespace(children=lambda recursive: [child] if recursive else [])
    launch_codex.check_lint_memory(root, 4096 * 2**20, SimpleNamespace(Error=OSError))
    assert bool(exits) == stopped


def test_waiting_for_ship_is_not_active_work():
    path = Path(install.__file__).with_name("profile.json")
    queues = {q["id"]: q for q in json.loads(path.read_text(encoding="utf8"))["queues"]}
    for stage in ("fix", "plan"):
        gate = queues[stage]["dispatch_gate"]["backpressure"]
        assert gate["max_active"] == 10
        assert gate["active_fields"] == ["review_backlog"]


def test_delivery_backlog_does_not_block_development():
    from promptpilot.pipeline_insights import _backpressure_gate
    from tools.install_onebase_release import ACTIVE_FIELDS
    assert ACTIVE_FIELDS == ["review_backlog"]
    delivery = [{"number": n, "head": "a"} for n in range(100, 133)]
    gate = {"backpressure": {"max_active": 10, "active_fields": ACTIVE_FIELDS,
                             "candidate_field": "plan_candidates", "allow_when_match": []}}
    diag = {"review_backlog": [], "reviewed_waiting_ship": delivery,
            "merge_candidates": delivery, "human_waiting": delivery,
            "plan_candidates": [{"number": 42, "head": ""}]}
    assert _backpressure_gate(gate, {"diagnostics": diag}) is None
    diag["review_backlog"] = delivery[:9] + [delivery[0]]
    assert _backpressure_gate(gate, {"diagnostics": diag}) is None
    diag["review_backlog"].append(delivery[9])
    assert _backpressure_gate(gate, {"diagnostics": diag})["action"] == "defer"
    del diag["review_backlog"]
    assert _backpressure_gate(gate, {"diagnostics": diag})["action"] == "defer"
