"""Bind a guarded workorder to the thread emitted by its local Codex CLI."""
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID

from . import db
from .config import DEFAULT_CLI, _split_cmd, load_providers


POLICY = "internal_codex_v1"


def provider_fingerprint(name, cfg, model, effort):
    parts = _split_cmd(cfg.get("cmd", ""))
    command = Path(parts[0]).name.casefold() if parts else ""
    prefix = 1
    launcher_hash = ""
    if command in {"node", "node.exe"} and len(parts) >= 2:
        launcher = Path(parts[1])
        if (not launcher.is_absolute() or launcher.resolve() != launcher.absolute()
                or tuple(x.casefold() for x in launcher.parts[-4:]) != ("@openai", "codex", "bin", "codex.js")
                or json.loads((launcher.parent.parent / "package.json").read_bytes()).get("name") != "@openai/codex"):
            raise db.WorkflowConflictError("Only the installed native Codex launcher is supported")
        launcher_hash = hashlib.sha256(launcher.read_bytes()).hexdigest()
        prefix = 2
    elif command not in {"codex", "codex.exe", "codex.cmd"}:
        raise db.WorkflowConflictError("A local native Codex provider is required")
    tail = parts[prefix:]
    if (tail not in (["exec","--json","-"],
                     ["exec","--json","--sandbox","workspace-write","-"],
                     ["exec","--json","--sandbox","read-only","-"])
            or not cfg.get("prompt_stdin") or cfg.get("executor") or cfg.get("kind") not in {None, "codex"}
            or (prefix == 2 and cfg.get("kind") != "codex")):
        raise db.WorkflowConflictError("A bounded local Codex JSONL provider is required")
    descriptor = json.dumps([name, cfg, model, effort, launcher_hash], sort_keys=True).encode()
    return hashlib.sha256(descriptor).hexdigest()


def continuation(conn, workflow, round_row, dispatch, working_dir):
    guard = json.loads(workflow["config_json"]).get("workorder_guard") or {}
    if guard.get("execution_policy") != POLICY or dispatch.role.value != "executor":
        return None
    provider = dispatch.provider or DEFAULT_CLI
    fingerprint = provider_fingerprint(provider, load_providers().get(provider, {}),
                                       dispatch.model, dispatch.effort)
    binding = conn.execute("SELECT * FROM workorder_codex_threads WHERE workflow_id=?",
                           (workflow["id"],)).fetchone()
    if round_row["round_no"] == 1 and binding is None:
        return None
    if not binding or binding["provider_sha256"] != fingerprint:
        raise db.WorkflowConflictError("No matching previous Codex executor context")
    prior = conn.execute("""SELECT t.working_dir,t.session_id,r.status,t.verdict
                            FROM workflow_runs r JOIN workflow_rounds rd ON rd.id=r.round_id
                            JOIN tasks t ON t.id=r.task_id WHERE r.workflow_id=? AND r.role='executor'
                            AND rd.round_no=? AND t.id=? AND t.status='completed'""",
                         (workflow["id"], round_row["round_no"]-1, binding["last_task_id"])).fetchone()
    if (not prior or prior["status"] != "completed" or prior["session_id"] != binding["thread_id"]
            or prior["verdict"] not in {"ГОТОВО", "УЖЕ СДЕЛАНО"}
            or os.path.realpath(prior["working_dir"]) != os.path.realpath(working_dir)):
        raise db.WorkflowConflictError("Previous executor is unavailable for continuation")
    return binding["thread_id"]


def preserve_resume_sandbox(cmd):
    # --sandbox is an exec option. Codex rejects it after the resume
    # subcommand, and dropping it would discard the registered isolation.
    if "resume" in cmd and "--sandbox" in cmd:
        idx = cmd.index("--sandbox")
        mode = cmd[idx:idx+2]
        del cmd[idx:idx+2]
        at = cmd.index("resume")
        cmd[at:at] = mode
    return cmd


def native_thread(stdout):
    first = next((line for line in stdout.splitlines() if line.strip()), "")
    try:
        event = json.loads(first)
        value = event["thread_id"]
        if event["type"] == "thread.started" and isinstance(value, str) and str(UUID(value)) == value:
            return value
    except (KeyError, ValueError, TypeError, IndexError):
        pass
    raise RuntimeError("Codex did not confirm its native thread")


def execution_binding(task, provider, cfg, guard=None):
    """The execution-phase half: one charged attempt per guarded role.

    The upstream ExecutionGuard already proved the dispatch binding before
    the body runs; this adds the policy gate and the attempt/threads tables
    on top of that proof.
    """
    if guard is None:
        return None
    from .workorder_guard import WorkorderAuthorizationError
    with db._connect(immediate=True) as conn:
        row = conn.execute("SELECT workflow_id,role FROM workflow_runs WHERE task_id=?",
                           (task.id,)).fetchone()
        if not row or guard.task_id != task.id:
            raise WorkorderAuthorizationError("Missing workorder role binding")
        workflow = conn.execute("SELECT config_json FROM workflows WHERE id=?",
                                (row["workflow_id"],)).fetchone()
        config = json.loads(workflow["config_json"]).get("workorder_guard") or {}
        if config.get("execution_policy") != POLICY:
            return None
        # Generic queue startup can recover a task whose provider was no
        # longer alive. Never launch a second charged attempt after an
        # interrupted guarded invocation with an uncertain outcome.
        if conn.execute("INSERT OR IGNORE INTO workorder_role_attempts(task_id) VALUES(?)",
                        (task.id,)).rowcount != 1:
            raise WorkorderAuthorizationError(
                "Previous workorder role attempt requires reconciliation")
        if row["role"] != "executor":
            if task.session_id:
                raise WorkorderAuthorizationError("Independent reviewer requires a fresh context")
            return None
        try:
            fingerprint = provider_fingerprint(provider, cfg, task.model, task.effort)
        except db.WorkflowConflictError as exc:
            raise WorkorderAuthorizationError(str(exc)) from exc
        existing = conn.execute("SELECT * FROM workorder_codex_threads WHERE workflow_id=?",
                                (row["workflow_id"],)).fetchone()
        if ((existing is None and task.session_id is not None)
                or existing and (existing["thread_id"] != task.session_id
                                 or existing["provider_sha256"] != fingerprint)):
            raise WorkorderAuthorizationError("Executor context changed before provider start")
        return row["workflow_id"], fingerprint


def record_thread(task, binding, stdout):
    from .workorder_guard import WorkorderAuthorizationError
    try:
        thread = native_thread(stdout)
    except RuntimeError as exc:
        raise WorkorderAuthorizationError(str(exc)) from exc
    if task.session_id is not None and thread != task.session_id:
        raise WorkorderAuthorizationError("Resumed Codex thread differs from the recorded thread")
    workflow, fingerprint = binding
    with db._connect(immediate=True) as conn:
        changed = conn.execute("""INSERT INTO workorder_codex_threads
            (workflow_id,thread_id,provider_sha256,last_task_id) VALUES (?,?,?,?)
            ON CONFLICT(workflow_id) DO UPDATE SET last_task_id=excluded.last_task_id
            WHERE thread_id=excluded.thread_id AND provider_sha256=excluded.provider_sha256""",
            (workflow, thread, fingerprint, task.id)).rowcount
        if changed != 1:
            raise WorkorderAuthorizationError("Cannot bind the Codex thread to its workorder")
    return thread
