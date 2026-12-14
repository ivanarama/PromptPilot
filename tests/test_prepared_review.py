import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from promptpilot import prepared_review


TARGET = {"repository": "owner/project", "number": 12, "head": "a" * 40}
COMMAND = ["codex", "exec", "--json", "--model", "model-name", "-c",
           'model_reasoning_effort="low"', "-"]


@pytest.mark.parametrize("scenario,expected_calls", [
    ("ready", ["prepare", "codex", "complete"]),
    ("wrong-head", ["prepare"]),
    ("blocked", ["prepare"]),
    ("human", ["prepare", "codex"]),
    ("stale-completion", ["prepare", "codex", "complete"]),
    ("rate-limit", ["prepare", "codex"]),
])
def test_prepared_review(scenario, expected_calls, tmp_path, monkeypatch, capsys):
    lease = str(tmp_path / "private.lease")
    handoff = {**TARGET, "prepare": ["prepare"], "complete": ["complete", "--lease-file", lease]}
    monkeypatch.setenv("PP_PREPARED_REVIEW", json.dumps(handoff))
    monkeypatch.setenv("GH_TOKEN", "private")
    monkeypatch.setenv("PP_PIPELINE_LEASE_KEY_FILE", "private-key-path")
    monkeypatch.setattr(prepared_review, "DB_PATH", tmp_path / "pilot.db")
    checks = ["go build ./...", "go test ./pkg"]
    calls = []

    def call(args, *, env, timeout, data=None, cwd=None):
        calls.append(args[0])
        assert "PP_PREPARED_REVIEW" not in env
        if args[0] == "prepare":
            assert json.loads(data) == TARGET
            target = {**TARGET, "head": "b" * 40} if scenario == "wrong-head" else TARGET
            payload = {"status": "blocked" if scenario == "blocked" else "ready",
                       "target": target, "diff": "+new line", "checks": checks}
            return CompletedProcess(args, 0, json.dumps(payload).encode(), b"")
        if args[0] == "codex":
            assert "GH_TOKEN" not in env and "PP_PIPELINE_LEASE_KEY_FILE" not in env
            assert lease.encode() not in data and b"+new line" in data
            assert str(tmp_path) != str(cwd)
            assert args[args.index("--disable") + 1] == "shell_tool"
            if scenario == "rate-limit":
                return CompletedProcess(args, 1, b'{"type":"error","message":"rate limit"}\n', b"")
            result = {"change": "New line", "blocking": [], "tail": [],
                      "human": "Need full context" if scenario == "human" else ""}
            Path(args[args.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
            return CompletedProcess(args, 0, b'{"type":"turn.completed","usage":{"input_tokens":100}}\n', b"")
        assert args[:-2] == handoff["complete"]
        assert args[-2] == "--report"
        report = Path(args[-1])
        assert report.parent.name == TARGET["head"]
        assert json.loads(report.read_text(encoding="utf-8"))["checks"] == checks
        receipt = {"action": "completed", "stage": "review", "outcome": "reviewed", **TARGET}
        if scenario == "stale-completion":
            receipt = {"action": "error", "error": "stale lease"}
        return CompletedProcess(args, 0, json.dumps(receipt).encode(), b"")

    monkeypatch.setattr(prepared_review, "_call", call)
    assert prepared_review.main(COMMAND) == int(scenario == "rate-limit")
    assert calls == expected_calls
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    if scenario != "rate-limit":
        expected = {"ready": "ГОТОВО", "human": "НУЖЕН ЧЕЛОВЕК"}.get(scenario, "НЕ СМОГ")
        assert output[-1]["item"]["text"].startswith(f"ИТОГ: {expected}")
    if scenario in ("ready", "human", "stale-completion"):
        assert output[0]["usage"]["input_tokens"] == 100
        assert len(list((tmp_path / "prepared-reviews").rglob("report-*.json"))) == 1


@pytest.mark.parametrize("extra", [
    ["--sandbox", "danger-full-access"], ["--dangerously-bypass-approvals-and-sandbox"],
    ["-c", 'web_search="live"'], ["--output-schema", "custom.json"], ["resume", "session"],
])
def test_review_model_disallows_provider_options_that_override_isolation(extra):
    assert not prepared_review._is_direct_codex([*COMMAND[:-1], *extra, "-"])
