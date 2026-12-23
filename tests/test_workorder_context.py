import json
import sqlite3
from uuid import uuid4
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import pytest

from promptpilot import config, db, workflows, workorder_context as context
from promptpilot.models import WorkflowCreate, WorkflowGateDecision, WorkflowHumanInput, WorkflowStartRequest, WorkflowTaskDispatch


PROVIDER = {"kind": "codex", "cmd": "codex exec --json -", "prompt_stdin": True}
THREAD = "01234567-89ab-4def-8cde-012345678901"


GUARD = {"site_url": "https://site.invalid", "run_id": "test-run",
         "worker_key": "test-worker", "lease_token": "SECRET-lease",
         "execution_policy": context.POLICY}


def started(slug):
    wf = db.create_workflow(WorkflowCreate(slug=slug, objective="Test", repository_path="D:/test",
        candidate_branch="master", config={"workorder_guard": dict(GUARD)}))
    return workflows.start_workflow(wf.id, WorkflowStartRequest(expected_version=wf.state_version))


def request(wf, role="executor"):
    return WorkflowTaskDispatch(expected_version=wf.state_version, provider="test-codex",
                                prompt="test", role=role, max_retries=0, task_timeout=60)


@pytest.fixture(autouse=True)
def providers(monkeypatch):
    monkeypatch.setattr(config, "load_providers", lambda: {"test-codex": PROVIDER})
    monkeypatch.setattr(context, "load_providers", config.load_providers)


def complete(task, thread=None):
    assert db.get_next_runnable().id == task.id
    workflows.sync_task(task.id)
    db.mark_completed(task.id, "ok", exit_code=0, session_id=thread)
    db.set_verdict(task.id, "ГОТОВО")
    workflows.sync_task(task.id)


def revise(wid):
    wf = db.get_workflow(wid)
    wf = workflows.record_gate(wid, WorkflowGateDecision(expected_version=wf.state_version,
                                                        verdict="FAIL", gate_id="test", summary="fail"))
    return workflows.human_input(wid, WorkflowHumanInput(expected_version=wf.state_version,
                                                         text="same budget", resume=True))


def record(wid, task, thread=THREAD):
    return context.record_thread(task, (wid, context.provider_fingerprint("test-codex", PROVIDER, None, None)),
                                 json.dumps({"type": "thread.started", "thread_id": thread}))


def test_same_role_replays_and_next_executor_resumes_with_independent_reviewer(isolated_db):
    wf = started("ctx-one")
    req = request(wf)
    task = workflows.dispatch_task(wf.id, req).task
    assert task.session_id is None
    replay = workflows.dispatch_task(wf.id, req)
    assert replay.task.id == task.id
    with pytest.raises(db.WorkflowConflictError):
        workflows.dispatch_task(wf.id, req.model_copy(update={"prompt":"different"}))
    complete(task, record(wf.id, task))
    next_round = revise(wf.id)
    second = workflows.dispatch_task(wf.id, request(next_round)).task
    assert second.id != task.id and second.session_id == THREAD
    with pytest.raises(RuntimeError):
        record(wf.id, second, str(uuid4()))
    complete(second, record(wf.id, second))
    wf = db.get_workflow(wf.id)
    review = workflows.record_gate(wf.id, WorkflowGateDecision(expected_version=wf.state_version,
                                  verdict="PASS", gate_id="test", summary="pass"))
    assert workflows.dispatch_task(wf.id, request(review, "reviewer")).task.session_id is None


def test_missing_native_binding_rejects_even_if_task_contains_a_uuid(isolated_db):
    wf = started("ctx-no-proof")
    task = workflows.dispatch_task(wf.id, request(wf)).task
    complete(task, THREAD)
    with pytest.raises(db.WorkflowConflictError):
        workflows.dispatch_task(wf.id, request(revise(wf.id)))


def test_worker_refuses_a_second_start_after_interruption(isolated_db):
    wf = started("ctx-recovery")
    task = workflows.dispatch_task(wf.id, request(wf)).task
    guard = SimpleNamespace(task_id=task.id)
    binding = context.execution_binding(task, "test-codex", PROVIDER, guard)
    assert binding[0] == wf.id
    with pytest.raises(RuntimeError, match="Previous workorder"):
        context.execution_binding(task, "test-codex", PROVIDER, guard)


def test_capability_requires_fresh_compatible_unpaused_worker(isolated_db):
    from promptpilot.workorder_api import capabilities
    assert capabilities() == {"execution_policies":[]}
    now = datetime.now(timezone.utc)
    db.set_setting("worker_runtime", json.dumps({"pid":1,"heartbeat_at":now.isoformat(),"stopped":False}))
    assert capabilities()["execution_policies"] == []
    db.touch_worker_heartbeat(1, now-timedelta(minutes=5))
    assert capabilities()["execution_policies"] == []
    db.touch_worker_heartbeat(1, now)
    assert capabilities()["execution_policies"] == [context.POLICY]
    db.set_setting("worker_paused","1")
    assert capabilities()["execution_policies"] == []


def test_native_thread_cannot_cross_orders(isolated_db):
    a, b = started("ctx-a"), started("ctx-b")
    first = workflows.dispatch_task(a.id, request(a)).task
    other = workflows.dispatch_task(b.id, request(b)).task
    record(a.id, first)
    with pytest.raises(sqlite3.IntegrityError):
        record(b.id, other)


@pytest.mark.parametrize("message", [
    THREAD, json.dumps({"type":"item.completed","item":{"text":THREAD}}),
    json.dumps({"type":"system","session_id":THREAD}),
    json.dumps({"type":"thread.started","thread_id":"--last"}),
    json.dumps({"type":"turn.started"}) + "\n" + json.dumps({"type":"thread.started","thread_id":THREAD}),
])
def test_even_plausible_agent_text_cannot_choose_a_thread(message):
    with pytest.raises(RuntimeError):
        context.native_thread(message)


def test_official_node_launcher_preserves_sandbox_on_resume(tmp_path):
    launcher=tmp_path/"@openai"/"codex"/"bin"/"codex.js"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("// native launcher fixture")
    (launcher.parent.parent/"package.json").write_text('{"name":"@openai/codex"}')
    cfg={**PROVIDER,"cmd":f'node "{launcher}" exec --json --sandbox workspace-write -'}
    bound=context.provider_fingerprint("local",cfg,None,None)
    cmd=["node",str(launcher),"exec","resume","--json","--sandbox","workspace-write",THREAD,"-"]
    assert context.preserve_resume_sandbox(cmd)==["node",str(launcher),"exec","--sandbox","workspace-write","resume","--json",THREAD,"-"]
    launcher.write_text("// changed")
    assert bound!=context.provider_fingerprint("local",cfg,None,None)
    with pytest.raises(db.WorkflowConflictError):
        context.provider_fingerprint("local",{**cfg,"cmd":cfg["cmd"].replace("workspace-write","danger-full-access")},None,None)
