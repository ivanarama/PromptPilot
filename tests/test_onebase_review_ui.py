import hashlib
from pathlib import Path
import sqlite3
import subprocess

import pytest

from tests.test_base_sync_carry import commit, git
from tools import install_onebase_review_ui as installer
from tools import onebase_review_ui as ui


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-qb", "main")
    commit(root, "Go 1.26.11", **{".go-version": "1.26.11\n"})
    tree = git(root, "rev-parse", "HEAD^{tree}")
    monkeypatch.chdir(root)
    runner = tmp_path / "qualified_runner.py"
    runner.write_text("import os,sys\nassert os.environ['GOTOOLCHAIN'] == 'go1.26.11'\n"
                      "assert sys.argv[5:] == ['--race']\nraise SystemExit(23)\n", encoding="utf-8")
    monkeypatch.setattr(ui, "RUNNER_SHA", hashlib.sha256(runner.read_bytes()).hexdigest())
    return tree, runner


def test_old_local_go_is_overridden_and_runner_result_preserved(candidate, monkeypatch):
    tree, runner = candidate
    monkeypatch.setenv("GOTOOLCHAIN", "local")
    original = subprocess.check_output

    def check(command, **kwargs):
        if command == ["go", "env", "GOVERSION"]:
            assert kwargs["env"]["GOTOOLCHAIN"] == "go1.26.11"
            return b"go1.26.11\n"
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", check)
    assert ui.run(["--expect-tree", tree, "--race"], runner=runner) == 23


@pytest.mark.parametrize("discrepancy", ["working-copy", "caller", "pin", "go"])
def test_version_errors_stop_before_the_suite(candidate, monkeypatch, discrepancy):
    tree, runner = candidate
    argv = ["--expect-tree", tree]
    if discrepancy == "working-copy":
        Path(".go-version").write_text("1.26.3\n")
    if discrepancy == "caller":
        argv += ["--expect-go", "go1.26.3"]
    if discrepancy == "pin":
        runner.write_text("raise AssertionError('modified runner')")
    original = subprocess.check_output

    def check(command, **kwargs):
        if command == ["go", "env", "GOVERSION"]:
            assert discrepancy == "go"
            return b"go1.26.3\n"
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", check)
    with pytest.raises(ValueError, match="differs|did not select"):
        ui.run(argv, runner=runner)


def test_existing_review_and_unstarted_occurrences_get_same_binding(monkeypatch):
    anchor = installer.ANCHOR_PREFIX + " fixture"
    monkeypatch.setattr(installer, "ANCHOR_SHA", installer.sha(anchor.encode()))
    original = "first\n\n" + anchor + "\n\nlast"
    binding = installer.note("/release/launcher.py", "a" * 64)
    directory = "/operator/review"
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE task_series(id, title, working_dir, prompt, ended_at, updated_at, paused);
            CREATE TABLE tasks(id, series_id, working_dir, prompt, status, started_at, session_id, retry_count);
        """)
        db.execute("INSERT INTO task_series VALUES(3,?,?,?,NULL,NULL,0)", (installer.TITLE, directory, original))
        db.execute("INSERT INTO tasks VALUES(1,3,?,?,'pending',NULL,NULL,0)", (directory, original))
        db.execute("INSERT INTO tasks VALUES(2,3,?,?,'running','now','existing',0)", (directory, original))
        db.commit()

        def install(action):
            return installer.bind(db, directory, binding, action, series=installer.SERIES,
                                  title=installer.TITLE, transform_prompt=installer.transform)

        assert install("apply")["pending_changed"] == [1]
        assert not install("verify")["series_changed"]
        assert db.execute("SELECT prompt FROM tasks WHERE id=2").fetchone() == (original,)
        assert install("rollback")["pending_changed"] == [1]
        assert db.execute("SELECT DISTINCT prompt FROM tasks").fetchall() == [(original,)]
