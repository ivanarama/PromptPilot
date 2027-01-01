"""SQLite database layer."""

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import fix_source_wait
from .config import DB_DIR, DB_PATH, DB_OBSERVATION_ONLY
from .models import (
    FindingStatus,
    Stats,
    TaskCreate,
    TaskInDB,
    TaskStatus,
    WorkflowArtifactCreate,
    WorkflowArtifactInDB,
    WorkflowCreate,
    WorkflowEventCreate,
    WorkflowEventInDB,
    WorkflowFindingInDB,
    WorkflowFindingUpsert,
    WorkflowInDB,
    WorkflowPlanInDB,
    WorkflowStageInDB,
    WorkflowStageSpec,
    WorkflowRoundCreate,
    WorkflowRoundInDB,
    WorkflowRunCreate,
    WorkflowRunInDB,
    WorkflowUpdate,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt TEXT NOT NULL,
    working_dir TEXT,
    provider TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 5,
    scheduled_at TEXT,
    next_run_at TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    result TEXT,
    error TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 5,
    exit_code INTEGER,
    model_used TEXT,
    skip_permissions INTEGER DEFAULT 0,
    model TEXT,
    session_id TEXT,
    parent_task_id INTEGER,
    tg_chat_id INTEGER,
    notified_at TEXT,
    recurrence TEXT,
    task_timeout INTEGER,
    detached INTEGER NOT NULL DEFAULT 0,
    keep_pane INTEGER NOT NULL DEFAULT 1,
    herdr_target TEXT,
    machine TEXT,
    worktree INTEGER NOT NULL DEFAULT 0,
    worktree_path TEXT,
    worktree_branch TEXT,
    note TEXT,
    budget_wait_scope TEXT,
    merge_checkpoint_gate TEXT,
    budget_wait_started_at TEXT,
    pipeline_priority_restore INTEGER,
    verdict TEXT
    ,series_id INTEGER REFERENCES task_series(id)
    ,rights TEXT
);

-- Waiting for a FIX queue snapshot does not reserve GitHub budget.
CREATE TABLE IF NOT EXISTS pipeline_fix_source_waits (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    series_id INTEGER NOT NULL,
    profile_hash TEXT NOT NULL,
    execution TEXT NOT NULL,
    waiting_since TEXT NOT NULL,
    seen_revision INTEGER NOT NULL,
    seen_epoch INTEGER NOT NULL,
    reason TEXT NOT NULL,
    ready_guard TEXT
);
-- Keep MERGE readiness separate: an older worker must never interpret it as a ready FIX.
CREATE TABLE IF NOT EXISTS pipeline_merge_source_waits (
    task_id INTEGER PRIMARY KEY REFERENCES pipeline_fix_source_waits(task_id) ON DELETE CASCADE,
    target TEXT NOT NULL,
    expires_at REAL NOT NULL,
    ready_guard TEXT
);
CREATE TRIGGER IF NOT EXISTS pipeline_fix_source_wait_finished
AFTER UPDATE OF status ON tasks WHEN NEW.status NOT IN ('pending','running')
BEGIN
    DELETE FROM pipeline_fix_source_waits WHERE task_id=NEW.id;
END;

CREATE TABLE IF NOT EXISTS task_token_usage (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    input_tokens INTEGER NOT NULL CHECK(input_tokens >= 0),
    output_tokens INTEGER NOT NULL CHECK(output_tokens >= 0),
    cached_input_tokens INTEGER NOT NULL CHECK(cached_input_tokens >= 0),
    model TEXT,
    cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0 CHECK(cache_creation_input_tokens >= 0),
    cost_attributable INTEGER NOT NULL DEFAULT 1
);

-- Original provider text for workflow decisions; display metadata stays in tasks.result.
CREATE TABLE IF NOT EXISTS task_reports (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    task_started_at TEXT,
    result_sha256 TEXT NOT NULL,
    report_text TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS task_reports_invalidate
AFTER UPDATE OF status, started_at, result ON tasks
WHEN NEW.status != 'completed'
  OR NEW.started_at IS NOT OLD.started_at
  OR NEW.result IS NOT OLD.result
BEGIN
    DELETE FROM task_reports WHERE task_id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS task_series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    working_dir TEXT,
    base_recurrence TEXT NOT NULL,
    temporary_recurrence TEXT,
    temporary_until TEXT,
    temporary_empty_limit INTEGER,
    temporary_empty_count INTEGER NOT NULL DEFAULT 0,
    provider TEXT,
    model TEXT,
    effort TEXT,
    priority INTEGER NOT NULL DEFAULT 5,
    task_timeout INTEGER,
    paused INTEGER NOT NULL DEFAULT 0,
    ended_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    tg_chat_id INTEGER NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    pane_id TEXT,
    machine TEXT,
    flow_ref TEXT,
    kind TEXT
);

CREATE TABLE IF NOT EXISTS prompt_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    machine TEXT,
    pane_id TEXT,
    agent TEXT,
    agent_session TEXT,
    project TEXT,
    prompt TEXT NOT NULL,
    source TEXT
);

CREATE TABLE IF NOT EXISTS pipeline_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id TEXT NOT NULL,
    repository TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tail_discovery (
    repository TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    checkpoint_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tail_candidates (
    repository TEXT NOT NULL REFERENCES tail_discovery(repository) ON DELETE RESTRICT,
    pr_number INTEGER NOT NULL CHECK(pr_number > 0),
    merged_at TEXT NOT NULL,
    head TEXT NOT NULL,
    base TEXT NOT NULL,
    last_observed_at TEXT NOT NULL,
    pass_token TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    classified_revision INTEGER,
    state TEXT NOT NULL DEFAULT 'pending-proof',
    review_id TEXT,
    review_updated_at TEXT,
    review_body_digest TEXT,
    epoch_digest TEXT,
    completion_kind TEXT,
    completion_digest TEXT,
    next_check_at TEXT,
    last_reason TEXT,
    recovery_json TEXT,
    proof_error TEXT,
    PRIMARY KEY (repository, pr_number)
);
CREATE INDEX IF NOT EXISTS idx_tail_candidates_pass
    ON tail_candidates(repository, pass_token, pr_number);

CREATE TABLE IF NOT EXISTS pipeline_target_reservations (
    repository TEXT NOT NULL,
    stage TEXT NOT NULL,
    number INTEGER NOT NULL,
    head TEXT NOT NULL,
    task_id INTEGER NOT NULL,
    task_started_at TEXT NOT NULL DEFAULT '',
    ownership_kind TEXT NOT NULL DEFAULT '',
    herdr_session_state TEXT NOT NULL DEFAULT '',
    herdr_pane_id TEXT NOT NULL DEFAULT '',
    herdr_tab_id TEXT NOT NULL DEFAULT '',
    herdr_workspace_id TEXT NOT NULL DEFAULT '',
    token TEXT NOT NULL,
    reserved_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    strict_lifetime INTEGER NOT NULL DEFAULT 0 CHECK(strict_lifetime IN (0, 1)),
    PRIMARY KEY (repository, stage, number, head)
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_runnable ON tasks(status, priority, next_run_at);
CREATE INDEX IF NOT EXISTS idx_prompt_log_project ON prompt_log(project);
CREATE INDEX IF NOT EXISTS idx_pipeline_snapshots_profile_time
    ON pipeline_snapshots(profile_id, captured_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_target_reservations_task
    ON pipeline_target_reservations(repository, task_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_target_reservations_task_global
    ON pipeline_target_reservations(task_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_target_reservations_pr
    ON pipeline_target_reservations(repository, number);
CREATE INDEX IF NOT EXISTS idx_pipeline_target_reservations_expiry
    ON pipeline_target_reservations(expires_at);

CREATE TABLE IF NOT EXISTS workflows (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    objective TEXT NOT NULL,
    repository_path TEXT NOT NULL,
    candidate_branch TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    current_round INTEGER NOT NULL DEFAULT 0,
    current_stage_id TEXT,
    state_version INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS workflow_plans (
    workflow_id TEXT PRIMARY KEY REFERENCES workflows(id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'draft',
    planner_task_id INTEGER,
    input_sha256 TEXT,
    output_sha256 TEXT,
    output_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_at TEXT
);

CREATE TABLE IF NOT EXISTS workflow_gate_executions (
    execution_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
    token TEXT NOT NULL UNIQUE,
    observed_version INTEGER NOT NULL CHECK(observed_version >= 0),
    admitted_version INTEGER NOT NULL CHECK(admitted_version >= observed_version),
    round_id TEXT NOT NULL REFERENCES workflow_rounds(id) ON DELETE RESTRICT,
    stage_id TEXT,
    scope_sha256 TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN
        ('STARTED', 'SETTLED', 'APPLIED', 'NOT_STARTED', 'UNKNOWN', 'RESOLVED')),
    decision_json TEXT,
    decision_sha256 TEXT,
    cleanup_json TEXT,
    created_at TEXT NOT NULL,
    settled_at TEXT,
    projected_version INTEGER,
    recovery_nonce TEXT UNIQUE,
    resolution_json TEXT,
    CHECK(state NOT IN ('SETTLED', 'APPLIED') OR
        (decision_json IS NOT NULL AND decision_sha256 IS NOT NULL
         AND cleanup_json IS NOT NULL AND settled_at IS NOT NULL)),
    CHECK(state != 'APPLIED' OR projected_version IS NOT NULL),
    CHECK(state NOT IN ('UNKNOWN', 'RESOLVED') OR recovery_nonce IS NOT NULL),
    CHECK(state != 'RESOLVED' OR resolution_json IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_gate_execution_active
    ON workflow_gate_executions(workflow_id)
    WHERE state IN ('STARTED', 'SETTLED', 'UNKNOWN');
CREATE TRIGGER IF NOT EXISTS gate_executions_no_delete
BEFORE DELETE ON workflow_gate_executions
BEGIN
    SELECT RAISE(ABORT, 'gate execution history is retained');
END;

CREATE TABLE IF NOT EXISTS workflow_stages (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
    position INTEGER NOT NULL,
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    objective TEXT NOT NULL,
    stage_type TEXT NOT NULL DEFAULT 'implementation',
    status TEXT NOT NULL DEFAULT 'draft',
    spec_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    UNIQUE(workflow_id, position),
    UNIQUE(workflow_id, code)
);

CREATE TABLE IF NOT EXISTS workflow_rounds (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
    round_no INTEGER NOT NULL,
    stage_id TEXT REFERENCES workflow_stages(id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'pending',
    base_sha TEXT,
    candidate_sha TEXT,
    audit_sha TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    summary_json TEXT,
    UNIQUE(workflow_id, round_no)
);

CREATE TABLE IF NOT EXISTS workflow_runs (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
    round_id TEXT NOT NULL REFERENCES workflow_rounds(id) ON DELETE RESTRICT,
    role TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    task_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    input_sha256 TEXT NOT NULL,
    input_json TEXT,
    output_sha256 TEXT,
    output_json TEXT,
    started_at TEXT,
    completed_at TEXT,
    UNIQUE(round_id, role, attempt_no)
);

CREATE TABLE IF NOT EXISTS workorder_role_attempts (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id)
);

CREATE TABLE IF NOT EXISTS workorder_codex_threads (
    workflow_id TEXT PRIMARY KEY REFERENCES workflows(id),
    thread_id TEXT NOT NULL UNIQUE,
    provider_sha256 TEXT NOT NULL,
    last_task_id INTEGER NOT NULL REFERENCES tasks(id)
);

CREATE TABLE IF NOT EXISTS workflow_findings (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
    fingerprint TEXT NOT NULL,
    severity TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    first_seen_round INTEGER NOT NULL,
    last_seen_round INTEGER NOT NULL,
    reopen_count INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(workflow_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS workflow_artifacts (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
    round_id TEXT NOT NULL REFERENCES workflow_rounds(id) ON DELETE RESTRICT,
    run_id TEXT REFERENCES workflow_runs(id) ON DELETE RESTRICT,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(round_id, kind, sha256)
);

CREATE TABLE IF NOT EXISTS workflow_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
    round_id TEXT REFERENCES workflow_rounds(id) ON DELETE RESTRICT,
    run_id TEXT REFERENCES workflow_runs(id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_memory (
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by_task INTEGER,
    PRIMARY KEY (workflow_id, name)
);

CREATE TRIGGER IF NOT EXISTS workflow_events_no_update
BEFORE UPDATE ON workflow_events
BEGIN
    SELECT RAISE(ABORT, 'workflow_events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS workflow_events_no_delete
BEFORE DELETE ON workflow_events
BEGIN
    SELECT RAISE(ABORT, 'workflow_events is append-only');
END;

-- Flows (promptpilot/flows.py): one row per request going through a flow.
CREATE TABLE IF NOT EXISTS flow_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    step_index INTEGER NOT NULL DEFAULT 0,
    step_id TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    trust TEXT NOT NULL DEFAULT 'owner',
    dedup_key TEXT,
    author TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    data_json TEXT NOT NULL DEFAULT '{}',
    wait_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(flow, dedup_key)
);

CREATE TABLE IF NOT EXISTS flow_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES flow_items(id) ON DELETE RESTRICT,
    step_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS flow_events_no_update
BEFORE UPDATE ON flow_events
BEGIN
    SELECT RAISE(ABORT, 'flow_events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS flow_events_no_delete
BEFORE DELETE ON flow_events
BEGIN
    SELECT RAISE(ABORT, 'flow_events is append-only');
END;

CREATE INDEX IF NOT EXISTS idx_flow_items_status ON flow_items(status, flow);
CREATE INDEX IF NOT EXISTS idx_flow_items_flow ON flow_items(flow, created_at);
CREATE INDEX IF NOT EXISTS idx_flow_events_item ON flow_events(item_id, seq);

CREATE INDEX IF NOT EXISTS idx_workflows_status ON workflows(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_workflow_stages_workflow ON workflow_stages(workflow_id, position);
CREATE INDEX IF NOT EXISTS idx_workflow_rounds_workflow ON workflow_rounds(workflow_id, round_no);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_round ON workflow_runs(round_id, role, attempt_no);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_task ON workflow_runs(task_id);
CREATE INDEX IF NOT EXISTS idx_workflow_plans_task ON workflow_plans(planner_task_id);
CREATE INDEX IF NOT EXISTS idx_workflow_findings_workflow ON workflow_findings(workflow_id, status, severity);
CREATE INDEX IF NOT EXISTS idx_workflow_artifacts_round ON workflow_artifacts(round_id, kind);
CREATE INDEX IF NOT EXISTS idx_workflow_events_workflow ON workflow_events(workflow_id, seq);
"""

MIGRATIONS = [
    "ALTER TABLE task_token_usage ADD COLUMN cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE task_token_usage ADD COLUMN cost_attributable INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE tasks ADD COLUMN provider TEXT",
    "ALTER TABLE tasks ADD COLUMN model_used TEXT",
    "ALTER TABLE tasks ADD COLUMN skip_permissions INTEGER DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN session_id TEXT",
    "ALTER TABLE tasks ADD COLUMN parent_task_id INTEGER",
    "ALTER TABLE tasks ADD COLUMN model TEXT",
    "ALTER TABLE tasks ADD COLUMN tg_chat_id INTEGER",
    "ALTER TABLE tasks ADD COLUMN notified_at TEXT",
    "ALTER TABLE tasks ADD COLUMN recurrence TEXT",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "ALTER TABLE tasks ADD COLUMN task_timeout INTEGER",
    "ALTER TABLE tasks ADD COLUMN detached INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN keep_pane INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE tasks ADD COLUMN herdr_target TEXT",
    "ALTER TABLE tasks ADD COLUMN machine TEXT",
    """CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER,
        tg_chat_id INTEGER NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT NOT NULL,
        sent_at TEXT
    )""",
    "ALTER TABLE tasks ADD COLUMN worktree INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN worktree_path TEXT",
    "ALTER TABLE tasks ADD COLUMN worktree_branch TEXT",
    "ALTER TABLE tasks ADD COLUMN note TEXT",
    "ALTER TABLE tasks ADD COLUMN verdict TEXT",
    "ALTER TABLE tasks ADD COLUMN herdr_pane TEXT",
    "ALTER TABLE tasks ADD COLUMN effort TEXT",
    "ALTER TABLE notifications ADD COLUMN pane_id TEXT",
    "ALTER TABLE notifications ADD COLUMN machine TEXT",
    "ALTER TABLE notifications ADD COLUMN kind TEXT",
    "ALTER TABLE workflows ADD COLUMN current_stage_id TEXT",
    "ALTER TABLE workflow_memory ADD COLUMN scope_stage TEXT",
    """CREATE TABLE IF NOT EXISTS workflow_plans (
        workflow_id TEXT PRIMARY KEY REFERENCES workflows(id) ON DELETE RESTRICT,
        status TEXT NOT NULL DEFAULT 'draft', planner_task_id INTEGER,
        input_sha256 TEXT, output_sha256 TEXT, output_json TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, approved_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS workflow_stages (
        id TEXT PRIMARY KEY,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE RESTRICT,
        position INTEGER NOT NULL, code TEXT NOT NULL, title TEXT NOT NULL,
        objective TEXT NOT NULL, stage_type TEXT NOT NULL DEFAULT 'implementation',
        status TEXT NOT NULL DEFAULT 'draft', spec_json TEXT NOT NULL DEFAULT '{}',
        summary_json TEXT, created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT,
        UNIQUE(workflow_id, position), UNIQUE(workflow_id, code)
    )""",
    "ALTER TABLE workflow_rounds ADD COLUMN stage_id TEXT REFERENCES workflow_stages(id) ON DELETE RESTRICT",
    "CREATE INDEX IF NOT EXISTS idx_workflow_stages_workflow ON workflow_stages(workflow_id, position)",
    "ALTER TABLE tasks ADD COLUMN series_id INTEGER REFERENCES task_series(id)",
    """CREATE TABLE IF NOT EXISTS task_series (
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
        prompt TEXT NOT NULL, working_dir TEXT, base_recurrence TEXT NOT NULL,
        temporary_recurrence TEXT, temporary_until TEXT,
        temporary_empty_limit INTEGER, temporary_empty_count INTEGER NOT NULL DEFAULT 0,
        provider TEXT, model TEXT, effort TEXT, priority INTEGER NOT NULL DEFAULT 5,
        task_timeout INTEGER, paused INTEGER NOT NULL DEFAULT 0, ended_at TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    # Schedule refreshes scan narrow health columns for every occurrence. A
    # covering index avoids visiting task rows containing large result payloads.
    "CREATE INDEX IF NOT EXISTS idx_tasks_series_summary ON tasks(series_id, id, status, started_at, completed_at, verdict)",
    # The covering index also supports every lookup using the older
    # idx_tasks_series(series_id, id) prefix. Keeping both can make SQLite
    # prefer the narrow, table-reading scan, so the old one is only dropped:
    # migrations replay on every start, and creating it here first would
    # rebuild it over the whole task table each time just to drop it again.
    "DROP INDEX IF EXISTS idx_tasks_series",
    """CREATE TABLE IF NOT EXISTS pipeline_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_id TEXT NOT NULL, repository TEXT NOT NULL,
        captured_at TEXT NOT NULL, payload_json TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pipeline_snapshots_profile_time ON pipeline_snapshots(profile_id, captured_at)",
    """CREATE TABLE IF NOT EXISTS pipeline_target_reservations (
        repository TEXT NOT NULL, stage TEXT NOT NULL, number INTEGER NOT NULL,
        head TEXT NOT NULL, task_id INTEGER NOT NULL, token TEXT NOT NULL,
        reserved_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        PRIMARY KEY (repository, stage, number, head)
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_target_reservations_task ON pipeline_target_reservations(repository, task_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_target_reservations_task_global ON pipeline_target_reservations(task_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_target_reservations_pr ON pipeline_target_reservations(repository, number)",
    "CREATE INDEX IF NOT EXISTS idx_pipeline_target_reservations_expiry ON pipeline_target_reservations(expires_at)",
    "ALTER TABLE pipeline_target_reservations ADD COLUMN task_started_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE pipeline_target_reservations ADD COLUMN ownership_kind TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE pipeline_target_reservations ADD COLUMN herdr_session_state TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE pipeline_target_reservations ADD COLUMN herdr_pane_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE pipeline_target_reservations ADD COLUMN herdr_tab_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE pipeline_target_reservations ADD COLUMN herdr_workspace_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE pipeline_target_reservations ADD COLUMN strict_lifetime INTEGER NOT NULL DEFAULT 0 CHECK(strict_lifetime IN (0, 1))",
    "ALTER TABLE tasks ADD COLUMN budget_wait_scope TEXT",
    "ALTER TABLE tasks ADD COLUMN merge_checkpoint_gate TEXT",
    "CREATE INDEX IF NOT EXISTS idx_tasks_budget_wait ON tasks(budget_wait_scope, status, priority)",
    "ALTER TABLE tasks ADD COLUMN pipeline_priority_restore INTEGER",
    "ALTER TABLE tail_candidates ADD COLUMN classified_revision INTEGER",
    "ALTER TABLE tail_candidates ADD COLUMN recovery_json TEXT",
    "ALTER TABLE tail_candidates ADD COLUMN proof_error TEXT",
    """CREATE INDEX IF NOT EXISTS idx_tail_candidates_age
       ON tail_candidates(repository, base, merged_at, pr_number)
       WHERE classified_revision IS NOT revision OR state IN ('ready', 'pending-proof')""",
    """CREATE INDEX IF NOT EXISTS idx_tail_candidates_due
       ON tail_candidates(repository, base, next_check_at, pr_number)
       WHERE classified_revision = revision AND state != 'ready' AND next_check_at IS NOT NULL""",
    "ALTER TABLE tasks ADD COLUMN budget_wait_started_at TEXT",
    "CREATE INDEX IF NOT EXISTS idx_tasks_budget_wait_fairness ON tasks(budget_wait_scope, status, budget_wait_started_at, priority, id)",
    # 1С-доработка (epf_tools): связь PP-задачи с проектом обработки
    """CREATE TABLE IF NOT EXISTS epf_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        project_dir TEXT NOT NULL,
        original_name TEXT NOT NULL,
        base_key TEXT,
        base_label TEXT,
        chat_id INTEGER,
        status TEXT NOT NULL DEFAULT 'queued',
        epf_path TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_epf_jobs_task ON epf_jobs(task_id)",
    # the assignment of a stage done outside PromptPilot (issue #122)
    "ALTER TABLE workflow_runs ADD COLUMN input_json TEXT",
    # what the agent run may do (models.TaskRights); NULL = skip_permissions decides
    "ALTER TABLE tasks ADD COLUMN rights TEXT",
    # flow notifications carry "<item>:<step>" (approval) or "<item>:" (stuck item)
    # so the bot adds the matching buttons
    "ALTER TABLE notifications ADD COLUMN flow_ref TEXT",
]

WORKFLOW_SCHEMA_VERSION = "workflow_orchestrator_w0_v1"
WORKFLOW_STAGE_SCHEMA_VERSION = "workflow_stage_planner_w3_v1"
WORKFLOW_GATE_SERIAL_SCHEMA_VERSION = "workflow_gate_serial_v1"
PIPELINE_TARGET_RESERVATION_SCHEMA_VERSION = "pipeline_target_reservations_v1"
PIPELINE_TARGET_ATTEMPT_SCHEMA_VERSION = "pipeline_target_reservations_attempt_v2"
PIPELINE_TARGET_OWNERSHIP_SCHEMA_VERSION = "pipeline_target_reservations_ownership_v3"
PIPELINE_TARGET_HERDR_SCHEMA_VERSION = "pipeline_target_reservations_herdr_v4"
TAIL_DISCOVERY_SCHEMA_VERSION = "tail_discovery_v1"
TAIL_CLASSIFICATION_SCHEMA_VERSION = "tail_classification_v1"
PIPELINE_BUDGET_WAITER_FAIRNESS_SCHEMA_VERSION = \
    "pipeline_github_budget_waiter_fairness_v1"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_utc_iso(dt: Optional[datetime]) -> Optional[str]:
    """Canonical aware-UTC ISO string for the queue's string comparison.

    A naive datetime is read as local time — what a user typing
    '2026-08-13T15:00' means — then converted to UTC, so scheduled_at and
    next_run_at compare correctly against _now() ('...+00:00') regardless of
    who wrote them (CLI naive, bot aware, API with a 'Z' suffix).
    """
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _parse_dt(val: Optional[str]) -> Optional[datetime]:
    if val is None:
        return None
    return datetime.fromisoformat(val)


def _row_to_task(row: sqlite3.Row) -> TaskInDB:
    d = dict(row)
    # Internal scheduler metadata is deliberately not part of the public task
    # model/API. It identifies interruptible budget waits and a temporary
    # route-derived priority that must not leak into recurring successors.
    d.pop("budget_wait_scope", None)
    d.pop("budget_wait_started_at", None)
    d.pop("pipeline_priority_restore", None)
    for field in ("scheduled_at", "next_run_at", "created_at", "started_at", "completed_at"):
        d[field] = _parse_dt(d[field])
    return TaskInDB(**d)


@contextmanager
def _connect(immediate: bool = False, *, initializing=False):
    global _deferred_init
    if DB_OBSERVATION_ONLY.get():
        raise RuntimeError("a passive observation cannot open a writable connection")
    if _deferred_init and not initializing:
        with _deferred_init_lock:
            if _deferred_init:
                init_db()
                _deferred_init = False
    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if immediate:
            # Setup can fail under contention too; always close the connection.
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


INIT_DB_BUSY_DELAYS = (0.1, 0.5, 1.0, 2.0, 4.0)


def _init_db_once():
    with _connect(initializing=True) as conn:
        # Journal mode is persistent database state, not a per-connection
        # setting. Reasserting it on every connection needlessly turns an
        # otherwise read-only open into a lock-taking operation and can make a
        # reader fail while another connection owns the writer transaction.
        # Bootstrap it once; foreign_keys remains per-connection in _connect.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        # Run migrations for existing databases
        for migration in MIGRATIONS:
            try:
                conn.execute(migration)
            except sqlite3.OperationalError as exc:
                # ALTER ADD COLUMN is intentionally replayable for legacy
                # databases.  Do not misclassify SQLITE_BUSY/LOCKED, I/O or
                # corruption as an already-applied migration.
                if "duplicate column name" not in str(exc).lower():
                    raise
        # W0 is the first versioned schema addition. The tables themselves use
        # CREATE IF NOT EXISTS so this safely upgrades both fresh and legacy
        # databases; the marker gives future workflow migrations an explicit,
        # queryable baseline instead of guessing from column presence.
        conn.execute(
            """INSERT OR IGNORE INTO schema_migrations (version, applied_at)
               VALUES (?, ?)""",
            (WORKFLOW_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            """INSERT OR IGNORE INTO schema_migrations (version, applied_at)
               VALUES (?, ?)""",
            (WORKFLOW_STAGE_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            """INSERT OR IGNORE INTO schema_migrations (version, applied_at)
               VALUES (?, ?)""",
            (WORKFLOW_GATE_SERIAL_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            """INSERT OR IGNORE INTO schema_migrations (version, applied_at)
               VALUES (?, ?)""",
            (PIPELINE_TARGET_RESERVATION_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            """INSERT OR IGNORE INTO schema_migrations (version, applied_at)
               VALUES (?, ?)""",
            (PIPELINE_TARGET_ATTEMPT_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            """INSERT OR IGNORE INTO schema_migrations (version, applied_at)
               VALUES (?, ?)""",
            (PIPELINE_TARGET_OWNERSHIP_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            """INSERT OR IGNORE INTO schema_migrations (version, applied_at)
               VALUES (?, ?)""",
            (PIPELINE_TARGET_HERDR_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (TAIL_DISCOVERY_SCHEMA_VERSION, _now()),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (TAIL_CLASSIFICATION_SCHEMA_VERSION, _now()),
        )
        fairness_migrated = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?",
            (PIPELINE_BUDGET_WAITER_FAIRNESS_SCHEMA_VERSION,),
        ).fetchone()
        if fairness_migrated is None:
            migration_now = _now()
            # Existing durable reservation handoffs predate the age column.
            # Give active legacy waiters one common baseline instead of
            # leaving them permanently ineligible for the fairness baton.
            conn.execute(
                """UPDATE tasks SET budget_wait_started_at = ?
                   WHERE budget_wait_scope IS NOT NULL
                     AND budget_wait_started_at IS NULL
                     AND status IN ('pending', 'running')""",
                (migration_now,),
            )
            conn.execute(
                """INSERT INTO schema_migrations (version, applied_at)
                   VALUES (?, ?)""",
                (PIPELINE_BUDGET_WAITER_FAIRNESS_SCHEMA_VERSION,
                 migration_now),
            )
        _backfill_task_series(conn)


def init_db():
    """Initialize or migrate the database despite concurrent process startup.

    The tray launches worker and server together.  Both import this module and
    may reach the persistent ``journal_mode``/schema transaction at the same
    time; some SQLite PRAGMAs report BUSY immediately instead of honoring the
    connection timeout.  Retry the whole idempotent transaction, while still
    surfacing I/O, corruption and every other OperationalError unchanged.
    """
    for attempt in range(len(INIT_DB_BUSY_DELAYS) + 1):
        try:
            return _init_db_once()
        except sqlite3.OperationalError as exc:
            busy = any(marker in str(exc).lower() for marker in ("locked", "busy"))
            if not busy or attempt == len(INIT_DB_BUSY_DELAYS):
                raise
            time.sleep(INIT_DB_BUSY_DELAYS[attempt])


def _pipeline_target_identity(repository: str, stage: str, number: int,
                              head: str, task_id: int) -> tuple[str, str, int, str, int]:
    repository = str(repository or "").strip().lower()
    stage = str(stage or "").strip().lower()
    head = str(head or "").strip().lower()
    if (not repository or "/" not in repository or not stage
            or isinstance(number, bool) or not isinstance(number, int) or number <= 0
            or not re.fullmatch(r"[0-9a-f]{40}", head)
            or isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0):
        raise ValueError("invalid pipeline target reservation identity")
    return repository, stage, number, head, task_id


def _pipeline_reservation_ttl(ttl_seconds: int) -> int:
    if (isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int)
            or not 60 <= ttl_seconds <= 86400):
        raise ValueError("pipeline target reservation TTL must be 60..86400 seconds")
    return ttl_seconds


def _reservation_dict(row: sqlite3.Row) -> dict:
    return {
        "repository": row["repository"], "stage": row["stage"],
        "number": int(row["number"]), "head": row["head"],
        "task_id": int(row["task_id"]),
        "task_started_at": row["task_started_at"],
        "ownership_kind": row["ownership_kind"],
        "herdr_session_state": row["herdr_session_state"],
        "herdr_pane_id": row["herdr_pane_id"],
        "herdr_tab_id": row["herdr_tab_id"],
        "herdr_workspace_id": row["herdr_workspace_id"],
        "token": row["token"],
        "reserved_at": row["reserved_at"], "expires_at": row["expires_at"],
    }


def reserve_pipeline_target(repository: str, stage: str, number: int,
                            head: str, task_id: int, ttl_seconds: int,
                            *, task_started_at: str | None = None,
                            ownership_kind: str | None = None,
                            strict_lifetime: bool = False,
                            now: Optional[datetime] = None) -> Optional[dict]:
    """Atomically reserve one exact project-pipeline target for a task.

    A task owns at most one target per repository. Repeating election for
    the same task is idempotent and renews its existing token; another task
    never steals a live target. Expired rows are crash-recovery leases.
    """
    repository, stage, number, head, task_id = _pipeline_target_identity(
        repository, stage, number, head, task_id)
    ttl_seconds = _pipeline_reservation_ttl(ttl_seconds)
    if type(strict_lifetime) is not bool:
        raise ValueError('strict pipeline lifetime must be boolean')
    ownership_kind = str(ownership_kind or "").strip().lower()
    if ownership_kind not in {"", "headless", "herdr"}:
        raise ValueError("invalid pipeline provider ownership kind")
    with _connect(immediate=True) as conn:
        # A writer wait consumes lease lifetime. Read time only after it.
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_value = current.isoformat()
        expires_at = (current + timedelta(seconds=ttl_seconds)).isoformat()
        attempt = ""
        if strict_lifetime and task_started_at is None:
            return None
        if task_started_at is not None:
            attempt = str(task_started_at).strip()
            try:
                parsed_attempt = datetime.fromisoformat(attempt)
            except (TypeError, ValueError):
                raise ValueError("invalid pipeline task attempt timestamp")
            if parsed_attempt.tzinfo is None:
                raise ValueError("pipeline task attempt timestamp must include timezone")
            task_row = conn.execute(
                "SELECT status, started_at FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if (task_row is None or task_row["status"] != "running"
                    or task_row["started_at"] != attempt):
                return None
            if strict_lifetime and conn.execute(
                    "SELECT 1 FROM settings WHERE key=? AND value='1'",('cancel_task:'+str(task_id),)).fetchone():
                return None
        conn.execute(
            """DELETE FROM pipeline_target_reservations
               WHERE expires_at <= ?
                 AND NOT EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND (pipeline_target_reservations.task_started_at = ''
                            OR tasks.started_at = pipeline_target_reservations.task_started_at)
                 )""",
            (now_value,),
        )
        # A PR is the mutation boundary. Stage and head belong to its immutable
        # election envelope, but a transition between them must not admit a
        # second provider while the first exact attempt is still live.
        existing = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE repository = ? AND number = ?""",
            (repository, number),
        ).fetchone()
        if existing is not None:
            if (existing["stage"] != stage or existing["head"] != head
                    or int(existing["task_id"]) != task_id
                    or (attempt and existing["task_started_at"] != attempt)
                    or (ownership_kind and existing["ownership_kind"] != ownership_kind)):
                return None
            strict_lifetime = strict_lifetime or bool(existing['strict_lifetime'])
            if strict_lifetime and not _strict_pipeline_target_live(conn,existing,current):
                return None
            conn.execute(
                """UPDATE pipeline_target_reservations SET expires_at = ?, strict_lifetime = ?
                   WHERE repository = ? AND stage = ? AND number = ? AND head = ?
                     AND task_id = ? AND token = ?""",
                (expires_at, int(strict_lifetime), repository, stage, number, head, task_id,
                 existing["token"]),
            )
            existing = conn.execute(
                """SELECT * FROM pipeline_target_reservations
                   WHERE repository = ? AND stage = ? AND number = ? AND head = ?""",
                (repository, stage, number, head),
            ).fetchone()
            return _reservation_dict(existing)

        owned = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE task_id = ?""",
            (task_id,),
        ).fetchone()
        if owned is not None:
            # A live task may call election more than once (or two injected
            # calls may race). Never swap its immutable target envelope. A
            # terminal transition releases the old row before a real retry.
            return None
        token = uuid.uuid4().hex
        conn.execute(
            """INSERT INTO pipeline_target_reservations
               (repository, stage, number, head, task_id, task_started_at,
                ownership_kind, herdr_session_state, token, reserved_at, expires_at, strict_lifetime)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (repository, stage, number, head, task_id, attempt, ownership_kind,
             "reserved" if ownership_kind == "herdr" else "", token,
             now_value, expires_at, int(strict_lifetime)),
        )
        row = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?""",
            (repository, stage, number, head),
        ).fetchone()
        return _reservation_dict(row)


def _exact_pipeline_reservation_parts(reservation: dict):
    if not isinstance(reservation, dict):
        raise ValueError("invalid pipeline target reservation")
    repository, stage, number, head, task_id = _pipeline_target_identity(
        reservation.get("repository"), reservation.get("stage"),
        reservation.get("number"), reservation.get("head"),
        reservation.get("task_id"),
    )
    token = reservation.get("token")
    attempt = reservation.get("task_started_at")
    if (not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
            or not isinstance(attempt, str) or not attempt):
        raise ValueError("invalid exact pipeline target reservation")
    return repository, stage, number, head, task_id, token, attempt


def begin_pipeline_target_herdr_session(reservation: dict) -> Optional[dict]:
    """Persist the crash-safe pre-start state for one exact Herdr attempt."""
    parts = _exact_pipeline_reservation_parts(reservation)
    repository, stage, number, head, task_id, token, attempt = parts
    with _connect(immediate=True) as conn:
        row = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?
                 AND task_id = ? AND token = ? AND task_started_at = ?
                 AND ownership_kind = 'herdr'
                 AND EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND tasks.started_at = pipeline_target_reservations.task_started_at
                 )""",
            (repository, stage, number, head, task_id, token, attempt),
        ).fetchone()
        if row is None:
            return None
        state = row["herdr_session_state"]
        if state == "creating":
            if row["herdr_pane_id"] or row["herdr_tab_id"] or row["herdr_workspace_id"]:
                return None
            return _reservation_dict(row)
        if state != "reserved":
            return None
        conn.execute(
            """UPDATE pipeline_target_reservations
               SET herdr_session_state = 'creating'
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?
                 AND task_id = ? AND token = ? AND task_started_at = ?
                 AND herdr_session_state = 'reserved'""",
            (repository, stage, number, head, task_id, token, attempt),
        )
        row = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?""",
            (repository, stage, number, head),
        ).fetchone()
        return _reservation_dict(row) if row is not None else None


def bind_pipeline_target_herdr_session(
        reservation: dict, pane_id: str, tab_id: str,
        workspace_id: str = "") -> Optional[dict]:
    """Durably bind immutable Herdr IDs before its agent may be started."""
    parts = _exact_pipeline_reservation_parts(reservation)
    repository, stage, number, head, task_id, token, attempt = parts
    values = (pane_id, tab_id, workspace_id)
    if any(not isinstance(value, str) or len(value) > 512 for value in values):
        raise ValueError("invalid Herdr ownership descriptor")
    if not pane_id or not tab_id:
        raise ValueError("Herdr ownership descriptor requires pane and tab ids")
    with _connect(immediate=True) as conn:
        row = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?
                 AND task_id = ? AND token = ? AND task_started_at = ?
                 AND ownership_kind = 'herdr'
                 AND EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND tasks.started_at = pipeline_target_reservations.task_started_at
                 )""",
            (repository, stage, number, head, task_id, token, attempt),
        ).fetchone()
        if row is None:
            return None
        state = row["herdr_session_state"]
        descriptor = (
            row["herdr_pane_id"], row["herdr_tab_id"],
            row["herdr_workspace_id"],
        )
        if state == "owned":
            return _reservation_dict(row) if descriptor == values else None
        if state != "creating" or any(descriptor):
            return None
        conn.execute(
            """UPDATE pipeline_target_reservations
               SET herdr_session_state = 'owned', herdr_pane_id = ?,
                   herdr_tab_id = ?, herdr_workspace_id = ?
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?
                 AND task_id = ? AND token = ? AND task_started_at = ?
                 AND herdr_session_state = 'creating'""",
            (pane_id, tab_id, workspace_id, repository, stage, number, head,
             task_id, token, attempt),
        )
        row = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?""",
            (repository, stage, number, head),
        ).fetchone()
        return _reservation_dict(row) if row is not None else None


def _strict_pipeline_target_live(conn,row,current):
    """Persistent typed policy also fences callers using legacy helpers.

    The marker is local storage metadata, never an extra signed wire field.
    Expired running attempts remain ownership barriers until real cleanup.
    """
    try:expiry=datetime.fromisoformat(row['expires_at'])
    except (TypeError,ValueError):return False
    if expiry.tzinfo is None or expiry.utcoffset() is None or expiry<=current:
        return False
    return conn.execute("""SELECT 1 FROM tasks WHERE id=? AND status='running'
        AND started_at=? AND started_at!=''
        AND NOT EXISTS (SELECT 1 FROM settings WHERE key=? AND value='1')""",
        (row['task_id'],row['task_started_at'],'cancel_task:'+str(row['task_id']))).fetchone() is not None


def renew_pipeline_target_reservation(reservation: dict, ttl_seconds: int,
                                      *, now: Optional[datetime] = None) -> Optional[dict]:
    """Renew only the still-live exact lease represented by ``reservation``."""
    if not isinstance(reservation, dict) or not isinstance(reservation.get("token"), str):
        raise ValueError("invalid pipeline target reservation")
    identity = _pipeline_target_identity(
        reservation.get("repository"), reservation.get("stage"),
        reservation.get("number"), reservation.get("head"),
        reservation.get("task_id"),
    )
    repository, stage, number, head, task_id = identity
    token = reservation["token"]
    task_started_at = reservation.get("task_started_at", "")
    if not isinstance(task_started_at, str):
        raise ValueError("invalid pipeline target reservation attempt")
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("invalid pipeline target reservation token")
    ttl_seconds = _pipeline_reservation_ttl(ttl_seconds)
    with _connect(immediate=True) as conn:
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_value = current.isoformat()
        expires_at = (current + timedelta(seconds=ttl_seconds)).isoformat()
        stored=conn.execute('SELECT * FROM pipeline_target_reservations WHERE repository=? AND number=?',
                            (repository,number)).fetchone()
        if stored is not None and stored['strict_lifetime'] and not _strict_pipeline_target_live(conn,stored,current):
            return None
        updated = conn.execute(
            """UPDATE pipeline_target_reservations
               SET expires_at = CASE WHEN expires_at < ? THEN ? ELSE expires_at END
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?
                 AND task_id = ? AND token = ?
                 AND (expires_at > ? OR EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND (pipeline_target_reservations.task_started_at = ''
                            OR tasks.started_at = pipeline_target_reservations.task_started_at)
                 ))
                 AND pipeline_target_reservations.task_started_at = ?
                 AND (pipeline_target_reservations.task_started_at = '' OR EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND tasks.started_at = pipeline_target_reservations.task_started_at
                 ))""",
            (expires_at, expires_at, repository, stage, number, head, task_id, token,
             now_value, task_started_at),
        )
        if not updated.rowcount:
            conn.execute(
                """DELETE FROM pipeline_target_reservations
                   WHERE expires_at <= ?
                     AND NOT EXISTS (
                         SELECT 1 FROM tasks
                         WHERE tasks.id = pipeline_target_reservations.task_id
                           AND tasks.status = 'running'
                           AND (pipeline_target_reservations.task_started_at = ''
                                OR tasks.started_at = pipeline_target_reservations.task_started_at)
                     )""",
                (now_value,),
            )
            return None
        row = conn.execute(
            """SELECT * FROM pipeline_target_reservations
               WHERE repository = ? AND stage = ? AND number = ? AND head = ?""",
            (repository, stage, number, head),
        ).fetchone()
        return _reservation_dict(row)


def renew_task_pipeline_target_reservations(
        task_id: int, ttl_seconds: int = 600,
        *, now: Optional[datetime] = None) -> int:
    """Heartbeat every still-live target owned by one running task.

    Legacy running attempts retain their historical renewal behavior. Strict
    typed rows cannot renew after expiry/cancellation, including through this
    old bulk helper, and remain barriers while their owner is still running.
    A shorter heartbeat never reduces an operator-configured longer TTL.
    """
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        return 0
    ttl_seconds = _pipeline_reservation_ttl(ttl_seconds)
    with _connect(immediate=True) as conn:
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_value = current.isoformat()
        heartbeat_expiry = (current + timedelta(seconds=ttl_seconds)).isoformat()
        stored=conn.execute('SELECT * FROM pipeline_target_reservations WHERE task_id=?',(task_id,)).fetchone()
        if stored is not None and stored['strict_lifetime'] and not _strict_pipeline_target_live(conn,stored,current):
            return 0
        updated = conn.execute(
            """UPDATE pipeline_target_reservations
               SET expires_at = CASE WHEN expires_at < ? THEN ? ELSE expires_at END
               WHERE task_id = ?
                 AND (expires_at > ? OR EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND (pipeline_target_reservations.task_started_at = ''
                            OR tasks.started_at = pipeline_target_reservations.task_started_at)
                 ))
                 AND (task_started_at = '' OR EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND tasks.started_at = pipeline_target_reservations.task_started_at
                 ))""",
            (heartbeat_expiry, heartbeat_expiry, task_id, now_value),
        )
        conn.execute(
            """DELETE FROM pipeline_target_reservations
               WHERE expires_at <= ?
                 AND NOT EXISTS (
                     SELECT 1 FROM tasks
                     WHERE tasks.id = pipeline_target_reservations.task_id
                       AND tasks.status = 'running'
                       AND (pipeline_target_reservations.task_started_at = ''
                            OR tasks.started_at = pipeline_target_reservations.task_started_at)
                 )""",
            (now_value,),
        )
        return updated.rowcount


def release_pipeline_target_reservations(task_id: int) -> int:
    """Release every target owned by one completed/aborted task attempt."""
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        return 0
    with _connect(immediate=True) as conn:
        deleted = conn.execute(
            "DELETE FROM pipeline_target_reservations WHERE task_id = ?",
            (task_id,),
        )
        return deleted.rowcount


def list_pipeline_target_reservations(*, repository: str | None = None,
                                      stage: str | None = None,
                                      now: Optional[datetime] = None) -> list[dict]:
    """Return live reservations for diagnostics without extending their TTL."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    clauses = ["(expires_at > ? OR EXISTS ("
               "SELECT 1 FROM tasks "
               "WHERE tasks.id = pipeline_target_reservations.task_id "
               "AND tasks.status = 'running' "
               "AND (pipeline_target_reservations.task_started_at = '' "
               "OR tasks.started_at = pipeline_target_reservations.task_started_at)))"]
    values: list[object] = [current]
    if repository is not None:
        clauses.append("repository = ?")
        values.append(str(repository).strip().lower())
    if stage is not None:
        clauses.append("stage = ?")
        values.append(str(stage).strip().lower())
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM pipeline_target_reservations WHERE "
            + " AND ".join(clauses)
            + " ORDER BY repository, stage, number, head",
            values,
        ).fetchall()
        return [_reservation_dict(row) for row in rows]


def _series_title(prompt: str) -> str:
    return (prompt or "").splitlines()[0].strip()[:160] or "Повторяющаяся задача"


def _create_series(conn: sqlite3.Connection, task: TaskCreate) -> int:
    now = _now()
    cur = conn.execute(
        """INSERT INTO task_series
           (title, prompt, working_dir, base_recurrence, provider, model, effort,
            priority, task_timeout, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (_series_title(task.prompt), task.prompt, task.working_dir, task.recurrence,
         task.provider, task.model, task.effort, task.priority, task.task_timeout,
         now, now),
    )
    return cur.lastrowid


def workorder_origins(conn: sqlite3.Connection, *, task_id=None, series_id=None) -> tuple[set[int], set[int]]:
    """Immutable guarded roots, including unsupported legacy series aliases."""
    query = (
        "SELECT r.task_id, t.series_id, e.payload_json, w.config_json "
        "FROM workflow_runs r LEFT JOIN tasks t ON t.id=r.task_id "
        "JOIN workflows w ON w.id=r.workflow_id LEFT JOIN workflow_events e "
        "ON e.idempotency_key='workflow.created:' || w.id"
    )
    params = ()
    if task_id is not None:
        query += " WHERE r.task_id=?"
        params = (task_id,)
    elif series_id is not None:
        query += " WHERE r.task_id IN (SELECT id FROM tasks WHERE series_id=?)"
        params = (series_id,)
    rows = conn.execute(query, params).fetchall()
    tasks, series = set(), set()
    fences = ()
    if series_id is not None:
        fences = conn.execute("SELECT value FROM settings WHERE key=?",
                              (f"workorder_no_recurrence:v1:{series_id}",))
    elif task_id is None:
        fences = conn.execute("SELECT value FROM settings WHERE key GLOB 'workorder_no_recurrence:v1:*'")
    for row in fences:
        series.add(int(row["value"]))
    for row in rows:
        try:
            original = _json_load(row["payload_json"]) if row["payload_json"] else {}
            current = _json_load(row["config_json"])
            guarded = ((original.get("config") or {}).get("workorder_guard") is not None
                       or current.get("workorder_guard") is not None)
        except (ValueError, TypeError, AttributeError):
            guarded = True
        if guarded:
            tasks.add(row["task_id"])
            if row["series_id"] is not None:
                series.add(row["series_id"])
    return tasks, series


def _retain_workorder_series_fences(conn):
    """Keep unsupported legacy lineage refused after root task retention cleanup."""
    _, series = workorder_origins(conn)
    conn.executemany("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                     [(f"workorder_no_recurrence:v1:{value}", str(value)) for value in series])


def workorder_recurrence_forbidden(task_id: int, *, conn=None) -> bool:
    with (nullcontext(conn) if conn is not None else _connect()) as connection:
        if task_id in workorder_origins(connection, task_id=task_id)[0]:
            return True
        row = connection.execute("SELECT series_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        return bool(row and row["series_id"] is not None
                    and row["series_id"] in workorder_origins(connection, series_id=row["series_id"])[1])


def _backfill_task_series(conn: sqlite3.Connection):
    """Give legacy recurrence chains a stable identity without changing runs."""
    rows = conn.execute(
        """SELECT * FROM tasks
           WHERE recurrence IS NOT NULL AND recurrence != '' AND series_id IS NULL
           ORDER BY id"""
    ).fetchall()
    if not rows:
        return
    guarded_tasks, _ = workorder_origins(conn)
    groups = {}
    for row in rows:
        if row["id"] in guarded_tasks:
            continue
        groups.setdefault((row["prompt"], row["working_dir"] or ""), []).append(row)
    for chain in groups.values():
        head = next((r for r in reversed(chain)
                     if r["status"] in ("pending", "rate_limited", "running")), chain[-1])
        now = _now()
        cur = conn.execute(
            """INSERT INTO task_series
               (title, prompt, working_dir, base_recurrence, provider, model, effort,
                priority, task_timeout, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (_series_title(head["prompt"]), head["prompt"], head["working_dir"],
             head["recurrence"], head["provider"], head["model"], head["effort"],
             head["priority"], head["task_timeout"], chain[0]["created_at"], now),
        )
        conn.executemany("UPDATE tasks SET series_id = ? WHERE id = ?",
                         [(cur.lastrowid, r["id"]) for r in chain])


def _insert_task(conn: sqlite3.Connection, task: TaskCreate) -> TaskInDB:
    """Insert a queue task inside the caller's transaction."""
    series_id = task.series_id
    if task.recurrence and series_id is None:
        series_id = _create_series(conn, task)
    cur = conn.execute(
        """INSERT INTO tasks (prompt, working_dir, provider, status, priority,
           scheduled_at, created_at, max_retries, skip_permissions, model,
           session_id, parent_task_id, tg_chat_id, recurrence, task_timeout,
           detached, keep_pane, herdr_target, machine, worktree, effort, series_id,
           rights)
           VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            task.prompt,
            task.working_dir,
            task.provider,
            task.priority,
            _to_utc_iso(task.scheduled_at),
            _now(),
            task.max_retries,
            int(task.skip_permissions),
            task.model,
            task.session_id,
            task.parent_task_id,
            task.tg_chat_id,
            task.recurrence,
            task.task_timeout,
            int(task.detached),
            int(task.keep_pane),
            task.herdr_target,
            task.machine,
            int(task.worktree),
            task.effort,
            series_id,
            task.rights,
        ),
    )
    return get_task(cur.lastrowid, conn=conn)


def create_task(task: TaskCreate) -> TaskInDB:
    with _connect() as conn:
        return _insert_task(conn, task)


def create_series_occurrence_if_idle(task: TaskCreate) -> Optional[TaskInDB]:
    """Insert one recurrence only when its series has no live occurrence."""
    if not task.series_id:
        raise ValueError("series occurrence requires series_id")
    with _connect(immediate=True) as conn:
        if task.series_id in workorder_origins(conn, series_id=task.series_id)[1]:
            return None
        series = conn.execute(
            "SELECT ended_at FROM task_series WHERE id = ?",
            (task.series_id,),
        ).fetchone()
        if not series or series["ended_at"]:
            return None
        existing = conn.execute(
            """SELECT 1 FROM tasks WHERE series_id = ?
               AND status IN ('pending', 'running', 'rate_limited') LIMIT 1""",
            (task.series_id,),
        ).fetchone()
        if existing is not None:
            return None
        return _insert_task(conn, task)


def get_task(task_id: int, *, conn=None) -> Optional[TaskInDB]:
    def _query(c):
        row = c.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _row_to_task(row) if row else None

    if conn:
        return _query(conn)
    with _connect() as c:
        return _query(c)


def list_tasks(
    status: Optional[TaskStatus] = None,
    limit: int = 50,
    offset: int = 0,
    statuses: Optional[list] = None,
):
    """statuses — a list of TaskStatus/str values for multi-status filters
    (e.g. the bot's «Активные» view = pending+running+rate_limited)."""
    select = (
        "SELECT tasks.*, task_series.title AS series_title, "
        "COALESCE(task_series.paused, 0) AS series_paused FROM tasks "
        "LEFT JOIN task_series ON task_series.id = tasks.series_id"
    )
    with _connect() as conn:
        if statuses:
            vals = [s.value if hasattr(s, "value") else s for s in statuses]
            marks = ",".join("?" * len(vals))
            rows = conn.execute(
                f"{select} WHERE tasks.status IN ({marks})"
                " ORDER BY tasks.created_at DESC LIMIT ? OFFSET ?",
                (*vals, limit, offset),
            ).fetchall()
        elif status:
            rows = conn.execute(
                f"{select} WHERE tasks.status = ? "
                "ORDER BY tasks.created_at DESC LIMIT ? OFFSET ?",
                (status.value, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                f"{select} ORDER BY tasks.created_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [_row_to_task(r) for r in rows]


def recent_working_dirs(limit: int = 8, machine: Optional[str] = None) -> list:
    """Distinct working_dirs of past tasks, most recent first — candidates for
    the bot's directory picker. Scoped to one machine (None = local): a path
    used on another host is no suggestion here."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT working_dir, MAX(id) AS mid FROM tasks"
            " WHERE working_dir IS NOT NULL AND working_dir != '' AND machine IS ?"
            " GROUP BY working_dir ORDER BY mid DESC LIMIT ?",
            (machine, limit),
        ).fetchall()
        return [r["working_dir"] for r in rows]


class TaskClaimBusy(sqlite3.OperationalError):
    """SQLite refused entry before the task-claim transaction body ran."""


def _is_sqlite_claim_contention(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        # Extended SQLite results retain the primary code in their low byte.
        return isinstance(code, int) and code & 0xff in (5, 6)  # BUSY, LOCKED
    # Python 3.10 does not expose SQLite result codes. Only canonical lock
    # messages qualify; I/O, corruption and other operational errors must fail.
    message = str(error).lower()
    return any(message == text or message.startswith(text + ": ") for text in (
        "database is locked", "database table is locked", "database schema is locked"))


def get_next_runnable(
        busy_keys=(), key_fn=None, order_key_fn=None, *,
        budget_wait_scope: str | None = None,
        budget_starvation_timeout_seconds: int = 0,
        budget_fairness_now: float | None = None) -> Optional[TaskInDB]:
    """Claim the highest-priority runnable task and mark it running.

    The whole select-then-claim runs under the write lock, so several workers
    (threads of one worker, or separate processes) never claim the same row.
    Global pause is checked under this same lock: a worker that passed an
    earlier pause precheck cannot claim after the pause was acknowledged.

    busy_keys/key_fn — when the caller already runs tasks, candidates whose
    key_fn(task) is in busy_keys are passed over: that is how two agents are
    kept out of one work tree while the queue keeps moving.

    order_key_fn — optional policy rank evaluated while the same write
    transaction owns the runnable snapshot. Returning ``None`` excludes a
    candidate; otherwise the smallest key wins before the stable DB order.
    """
    now = _now()
    busy = set(busy_keys or ())
    with ExitStack() as transaction:
        try:
            conn = transaction.enter_context(_connect(immediate=True))
        except sqlite3.OperationalError as exc:
            # _connect has not yielded: no pause/fairness/selection or task
            # mutation has run. Do not catch body/commit/rollback errors here.
            if not _is_sqlite_claim_contention(exc):
                raise
            deferred = TaskClaimBusy(str(exc))
            for name in ("sqlite_errorcode", "sqlite_errorname"):
                if hasattr(exc, name):
                    setattr(deferred, name, getattr(exc, name))
            raise deferred from exc
        paused = conn.execute(
            "SELECT value FROM settings WHERE key = 'worker_paused'"
        ).fetchone()
        if paused and paused["value"] == "1":
            return None
        # The admission baton must reach a worker slot too. Otherwise an
        # endless stream of higher-priority runnable tasks can repeatedly be
        # claimed and denied while the selected waiter never reaches preflight.
        fairness_task_id = None
        if budget_starvation_timeout_seconds:
            if (not isinstance(budget_wait_scope, str)
                    or not budget_wait_scope.strip()):
                raise ValueError(
                    "budget wait scope is required for scheduler fairness")
            fairness = _pipeline_github_budget_waiter_summary(
                conn, budget_wait_scope,
                starvation_timeout_seconds=(
                    budget_starvation_timeout_seconds),
                now=budget_fairness_now).get("fairness_waiter")
            if isinstance(fairness, dict):
                fairness_task_id = fairness.get("task_id")
                # A reservation wait normally carries a short retry deadline.
                # Once its baton matures, make the selected pending attempt
                # runnable in this same claim transaction; otherwise it could
                # block new admissions while sleeping until that deadline.
                conn.execute(
                    """UPDATE tasks SET scheduled_at = ?, next_run_at = NULL
                       WHERE id = ? AND status = 'pending'
                         AND budget_wait_scope = ?""",
                    (now, fairness_task_id, budget_wait_scope),
                )
        # Sequential worker takes just the top task. When some keys are busy we
        # walk the whole runnable queue in priority order until a non-colliding
        # task is found — a hard LIMIT could hide a free task behind a wall of
        # conflicting ones. Rows are materialised before any UPDATE so claiming
        # one doesn't disturb the iteration.
        source_task_id = fix_source_wait.preferred(conn, now)
        merge_task_id = fix_source_wait.preferred_merge(conn, now)
        has_source_waiter = source_task_id is not None or merge_task_id is not None
        limit_clause = "" if (busy or order_key_fn is not None or has_source_waiter
                              or fairness_task_id is not None) else " LIMIT 1"
        rows = conn.execute(
            f"""SELECT * FROM tasks
               WHERE status IN ('pending', 'rate_limited')
                 AND (scheduled_at IS NULL OR scheduled_at <= ?)
                 AND (next_run_at IS NULL OR next_run_at <= ?)
                 AND (series_id IS NULL OR EXISTS (
                       SELECT 1 FROM task_series s WHERE s.id = tasks.series_id
                         AND s.paused = 0 AND s.ended_at IS NULL))
               ORDER BY priority ASC, created_at ASC, id ASC{limit_clause}""",
            (now, now),
        ).fetchall()
        candidates = []
        for position, row in enumerate(rows):
            task = _row_to_task(row)
            if busy and key_fn and key_fn(task) in busy:
                continue
            policy_rank = order_key_fn(task) if order_key_fn is not None else ()
            if order_key_fn is not None and policy_rank is None:
                continue
            fairness_rank = 0 if task.id == fairness_task_id else 1
            source_rank = (task.id != merge_task_id, task.id != source_task_id)
            candidates.append(((fairness_rank, source_rank, policy_rank), position, task))
        if order_key_fn is not None or fairness_task_id is not None or has_source_waiter:
            candidates.sort(key=lambda item: (item[0], item[1]))
        for _rank, _position, task in candidates:
            started_at = _now()
            cur = conn.execute(
                """UPDATE tasks SET status = 'running', started_at = ?,
                                  error = NULL, next_run_at = NULL
                   WHERE id = ? AND status IN ('pending', 'rate_limited')""",
                (started_at, task.id),
            )
            if cur.rowcount:
                if task.id == merge_task_id:
                    conn.execute("UPDATE pipeline_merge_source_waits SET ready_guard=NULL WHERE task_id=?", (task.id,))
                if task.id == source_task_id:
                    conn.execute("UPDATE pipeline_fix_source_waits SET ready_guard=NULL WHERE task_id=?", (task.id,))
                return get_task(task.id, conn=conn)
        return None


def set_note(task_id: int, text: str) -> bool:
    """Attach the human's late word to a task — or clear it with an empty text.

    Lives on the task, not on the run: a task that comes back from a rate limit
    or an environment failure must carry the note into its next attempt, and a
    note written while a run is in flight has to survive that run being killed.
    """
    with _connect() as conn:
        cur = conn.execute("UPDATE tasks SET note = ? WHERE id = ?",
                           (text or None, task_id))
        return cur.rowcount > 0


def clear_note(task_id: int):
    """Drop the note once the task reached a verdict — it was for that attempt.

    Kept on requeue (rate limit, environment failure): there the attempt never
    got to act on it.
    """
    with _connect() as conn:
        conn.execute("UPDATE tasks SET note = NULL WHERE id = ?", (task_id,))


def set_verdict(task_id: int, verdict: str):
    with _connect() as conn:
        conn.execute("UPDATE tasks SET verdict = ? WHERE id = ?", (verdict or None, task_id))


def set_session_id(task_id: int, session_id: str) -> bool:
    """Persist a resumable provider session while its process is still alive.

    Waiting until normal completion loses the session exactly when it matters:
    after a worker/process crash.  The next retry can safely resume only when
    the first stream event was committed independently of the final result.
    """
    if not session_id:
        return False
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE tasks SET session_id = ? WHERE id = ? AND status = 'running'",
            (session_id, task_id),
        )
        return cur.rowcount > 0


def set_worktree(task_id: int, path: str, branch: str):
    """Record where a task's checkout landed, so the UI can point at the diff."""
    with _connect() as conn:
        conn.execute(
            "UPDATE tasks SET worktree_path = ?, worktree_branch = ? WHERE id = ?",
            (path, branch, task_id),
        )


def _drop_cancel_flag(conn, task_id: int):
    """Clear a stale cancel request as a task leaves 'running'.

    Otherwise a cancel that lands just before the run finishes on its own (rate
    limit, env failure) leaves the flag set, and the task's next attempt — or a
    manual reset — is killed on sight by ghost of the old request."""
    conn.execute("DELETE FROM settings WHERE key = ?", (f"cancel_task:{task_id}",))


def _attempt_iso(started_at) -> str | None:
    if isinstance(started_at, datetime):
        return _to_utc_iso(started_at)
    return str(started_at) if started_at else None


def _release_task_pipeline_targets(conn, task_id: int, started_at=None):
    attempt = _attempt_iso(started_at)
    if attempt is None:
        conn.execute(
            "DELETE FROM pipeline_target_reservations WHERE task_id = ?",
            (task_id,),
        )
    else:
        conn.execute(
            """DELETE FROM pipeline_target_reservations
               WHERE task_id = ?
                 AND (task_started_at = '' OR task_started_at = ?)""",
            (task_id, attempt),
        )


def mark_completed(task_id: int, result: str, exit_code: int = 0,
                   model_used: str = None, session_id: str = None,
                   verdict: str = None, *, expected_started_at=None, usage=None,
                   report_text: str = None) -> bool:
    """Finalize a task, optionally committing its verdict atomically."""
    if report_text is not None and not isinstance(report_text, str):
        raise ValueError('report_text must be a string or None')
    with _connect() as conn:
        attempt = _attempt_iso(expected_started_at)
        where = "id = ?"
        values = [result, exit_code, _now(), model_used, session_id, verdict, task_id]
        if attempt is not None:
            where += " AND status = 'running' AND started_at = ?"
            values.append(attempt)
        cur = conn.execute(
            "UPDATE tasks SET status = 'completed', result = ?, error = NULL, "
            "next_run_at = NULL, exit_code = ?, completed_at = ?, model_used = ?, "
            "session_id = COALESCE(?, session_id), "
            f"verdict = COALESCE(?, verdict), note = NULL, "
            f"budget_wait_scope = NULL, budget_wait_started_at = NULL "
            f"WHERE {where}",
            values,
        )
        if cur.rowcount:
            _drop_cancel_flag(conn, task_id)
            _release_task_pipeline_targets(conn, task_id, attempt)
            # The raw/model boundary is recorded by the producer, never inferred
            # by stripping renderer-looking text supplied by the model. Keep it
            # out of ordinary task list projections and bind it to this result.
            conn.execute("DELETE FROM task_reports WHERE task_id = ?", (task_id,))
            if report_text is not None:
                linked = conn.execute(
                    "SELECT started_at FROM tasks WHERE id=? AND EXISTS "
                    "(SELECT 1 FROM workflow_runs WHERE task_id=tasks.id)", (task_id,),
                ).fetchone()
                if linked:
                    conn.execute(
                        "INSERT INTO task_reports (task_id,task_started_at,result_sha256,report_text) "
                        "VALUES (?, ?, ?, ?)",
                        (task_id, linked['started_at'], hashlib.sha256(result.encode('utf-8')).hexdigest(),
                         report_text),
                    )
            # Usage belongs to this successful attempt, never to assistant text.
            conn.execute("DELETE FROM task_token_usage WHERE task_id = ?", (task_id,))
            if isinstance(usage, dict):
                counts = [usage.get("input_tokens"), usage.get("output_tokens"),
                          usage.get("cached_input_tokens", 0),
                          usage.get("cache_creation_input_tokens", 0)]
                if counts[2] is None:
                    counts[2] = 0
                if (all(type(n) is int and 0 <= n <= 2**63 - 1 for n in counts)
                        and counts[2] + counts[3] <= counts[0]):
                    model = usage.get("model") or model_used
                    if not isinstance(model, str):
                        model = None
                    conn.execute(
                        """INSERT INTO task_token_usage
                           (task_id,input_tokens,output_tokens,cached_input_tokens,
                            cache_creation_input_tokens,model,cost_attributable)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (task_id, *counts, model, int(usage.get("cost_attributable", True) is True)),
                    )
        return cur.rowcount > 0


def mark_failed(task_id: int, error: str, exit_code: int = 1,
                *, expected_started_at=None) -> bool:
    with _connect() as conn:
        attempt = _attempt_iso(expected_started_at)
        where = "id = ?"
        values = [error, exit_code, _now(), task_id]
        if attempt is not None:
            where += " AND status = 'running' AND started_at = ?"
            values.append(attempt)
        cur = conn.execute(
            "UPDATE tasks SET status = 'failed', error = ?, exit_code = ?, "
            f"completed_at = ?, note = NULL, budget_wait_scope = NULL, "
            f"budget_wait_started_at = NULL "
            f"WHERE {where}",
            values,
        )
        if cur.rowcount:
            _drop_cancel_flag(conn, task_id)
            _release_task_pipeline_targets(conn, task_id, attempt)
        return cur.rowcount > 0


def fail_running_attempt(task_id: int, started_at, error: str,
                         exit_code: int = 1) -> bool:
    """Fail exactly one claimed attempt after an internal worker crash.

    Recovery can be delayed by SQLite contention. The task may be reset and
    claimed again before that delay clears, so task id alone is not a safe
    fence: only the exact still-running ``started_at`` attempt may be changed.
    """
    if isinstance(started_at, datetime):
        started_at = _to_utc_iso(started_at)
    if not started_at:
        return False
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE tasks
               SET status = 'failed', error = ?, exit_code = ?,
                   completed_at = ?, note = NULL, budget_wait_scope = NULL,
                   budget_wait_started_at = NULL
               WHERE id = ? AND status = 'running' AND started_at = ?""",
            (error, exit_code, _now(), task_id, started_at),
        )
        if cur.rowcount:
            _drop_cancel_flag(conn, task_id)
            _release_task_pipeline_targets(conn, task_id, started_at)
        return cur.rowcount > 0


def mark_rate_limited(task_id: int, next_run_at: datetime, error: str = None,
                      *, expected_started_at=None) -> bool:
    with _connect() as conn:
        attempt = _attempt_iso(expected_started_at)
        where = "id = ?"
        values = [_to_utc_iso(next_run_at), error, task_id]
        if attempt is not None:
            where += " AND status = 'running' AND started_at = ?"
            values.append(attempt)
        cur = conn.execute(
            """UPDATE tasks
               SET status = 'rate_limited',
                   next_run_at = ?,
                   retry_count = retry_count + 1,
                   error = COALESCE(?, error), budget_wait_scope = NULL,
                   budget_wait_started_at = NULL
                WHERE """ + where,
            values,
        )
        if cur.rowcount:
            _drop_cancel_flag(conn, task_id)
            _release_task_pipeline_targets(conn, task_id, attempt)
        return cur.rowcount > 0


def defer_task(task_id: int, next_run_at: datetime, reason: str = None,
               *, hard_not_before: bool = False,
               budget_wait_scope: str | None = None,
               budget_wait_revision: int | None = None,
               source_wait: dict | None = None,
               expected_started_at=None, honor_cancel: bool = False) -> bool:
    """Return a claimed task to pending without consuming a retry attempt.

    Used by deterministic pipeline dependency gates. This is waiting, not a
    provider failure and not a completed run, so retry and run metrics must not
    move.  A hard deadline is additionally stored in ``next_run_at`` so
    automatic queue wake-ups cannot spend GitHub quota before the exact reset;
    an explicit human ``run_now`` still clears that barrier intentionally.

    ``budget_wait_scope`` marks the distinct, interruptible case where live
    quota is sufficient but another task temporarily owns a reservation. The
    ledger release wakes that waiter immediately instead of leaving a
    high-priority task asleep for the whole busy-retry interval.
    """
    if budget_wait_scope is not None:
        if (not isinstance(budget_wait_scope, str)
                or not budget_wait_scope.strip()
                or len(budget_wait_scope) > 256):
            raise ValueError("budget wait scope must contain 1..256 characters")
        if (isinstance(budget_wait_revision, bool)
                or not isinstance(budget_wait_revision, int)
                or budget_wait_revision < 0):
            raise ValueError(
                "budget wait revision must be a non-negative integer")
        if hard_not_before:
            raise ValueError(
                "budget reservation wait cannot also be a hard deadline")
    elif budget_wait_revision is not None:
        raise ValueError("budget wait revision requires a scope")
    deadline = _to_utc_iso(next_run_at)
    with _connect(immediate=budget_wait_scope is not None or source_wait is not None) as conn:
        # Close the release-before-defer race. If the reservation ledger moved
        # after admission observed contention, the sole wake may already have
        # happened. Requeue immediately, but preserve the durable priority
        # handoff until this task actually reserves budget.
        if (budget_wait_scope is not None
                and _pipeline_github_budget_revision(
                    conn, budget_wait_scope) != budget_wait_revision):
            deadline = _now()
        attempt = _attempt_iso(expected_started_at)
        where = "id = ? AND status = 'running'"
        values = [deadline, deadline if hard_not_before else None, reason,
                  budget_wait_scope, budget_wait_scope, _now(),
                  budget_wait_scope, task_id]
        if attempt is not None:
            where += " AND started_at = ?"
            values.append(attempt)
        if honor_cancel:
            where += " AND NOT EXISTS (SELECT 1 FROM settings WHERE key=? AND value='1')"
            values.append(f"cancel_task:{task_id}")
        cur = conn.execute(
            """UPDATE tasks SET status = 'pending', scheduled_at = ?,
                      next_run_at = ?, started_at = NULL,
                      error = COALESCE(?, error),
                      budget_wait_started_at = CASE
                        WHEN ? IS NULL THEN NULL
                        WHEN budget_wait_scope = ?
                          AND budget_wait_started_at IS NOT NULL
                        THEN budget_wait_started_at
                        ELSE ?
                      END,
                      budget_wait_scope = ?
               WHERE """ + where,
            values,
        )
        if cur.rowcount:
            if source_wait is not None and not hard_not_before and budget_wait_scope is None:
                fix_source_wait.record(conn, task_id, source_wait, reason)
            elif not (budget_wait_scope and reason and fix_source_wait.retain_merge_budget_wait(conn, task_id, reason)):
                conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,))
            _drop_cancel_flag(conn, task_id)
            _release_task_pipeline_targets(conn, task_id, attempt)
        return cur.rowcount > 0


def request_cancel(task_id: int) -> bool:
    """Ask the worker to kill a RUNNING task's process (worker polls this)."""
    # immediate: the read-then-write must not race a concurrent writer, or WAL
    # returns SQLITE_BUSY on the upgrade instead of waiting out the busy timeout.
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row or row["status"] != "running":
            return False
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
            (f"cancel_task:{task_id}",),
        )
        return True


def is_cancel_requested(task_id: int) -> bool:
    return get_setting(f"cancel_task:{task_id}") == "1"


def clear_cancel_request(task_id: int):
    with _connect() as conn:
        conn.execute("DELETE FROM settings WHERE key = ?", (f"cancel_task:{task_id}",))


def mark_cancelled(task_id: int, note: str = None,
                   *, expected_started_at=None) -> bool:
    with _connect() as conn:
        attempt = _attempt_iso(expected_started_at)
        where = "id = ?"
        values = [_now(), note, task_id]
        if attempt is not None:
            where += " AND status = 'running' AND started_at = ?"
            values.append(attempt)
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', completed_at = ?, "
            f"error = COALESCE(?, error), note = NULL, "
            f"budget_wait_scope = NULL, budget_wait_started_at = NULL "
            f"WHERE {where}",
            values,
        )
        if cur.rowcount:
            _drop_cancel_flag(conn, task_id)
            _release_task_pipeline_targets(conn, task_id, attempt)
        return cur.rowcount > 0


def cancel_task(task_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', completed_at = ?, "
            "budget_wait_scope = NULL, budget_wait_started_at = NULL "
            "WHERE id = ? "
            "AND status IN ('pending', 'rate_limited')",
            (_now(), task_id),
        )
        if cur.rowcount:
            _release_task_pipeline_targets(conn, task_id)
        return cur.rowcount > 0


def update_priority(task_id: int, priority: int) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE tasks SET priority = ?, pipeline_priority_restore = NULL,
                                  budget_wait_started_at = CASE
                                    WHEN budget_wait_scope IS NOT NULL THEN ?
                                    ELSE NULL
                                  END
               WHERE id = ? AND status IN ('pending', 'rate_limited')""",
            (priority, _now(), task_id),
        )
        if cur.rowcount:
            conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,))
        return cur.rowcount > 0


def promote_running_attempt_priority(task_id: int, started_at,
                                     priority: int) -> int | None:
    """Promote one exact running attempt without changing its series.

    A routed pipeline occurrence can become more urgent only after its signed
    target has been inspected.  Keep that temporary promotion on the task row
    so budget-wait ordering observes it, while the recurring successor still
    inherits the configured series priority.
    """
    if (isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0
            or isinstance(priority, bool) or not isinstance(priority, int)
            or not 1 <= priority <= 10):
        raise ValueError("invalid running task priority promotion")
    attempt = _attempt_iso(started_at)
    if attempt is None:
        raise ValueError("running task attempt is required for priority promotion")
    with _connect(immediate=True) as conn:
        row = conn.execute(
            """SELECT priority, pipeline_priority_restore FROM tasks
               WHERE id = ? AND status = 'running' AND started_at = ?""",
            (task_id, attempt),
        ).fetchone()
        if row is None:
            return None
        current = int(row["priority"])
        restore = row["pipeline_priority_restore"]
        if restore is not None and not 1 <= int(restore) <= 10:
            raise ValueError("stored pipeline priority restore value is invalid")
        if current > priority:
            conn.execute(
                """UPDATE tasks
                   SET priority = ?, pipeline_priority_restore = COALESCE(
                       pipeline_priority_restore, priority)
                   WHERE id = ? AND status = 'running' AND started_at = ?
                     AND priority > ?""",
                (priority, task_id, attempt, priority),
            )
            return priority
        return current


def restore_running_attempt_priority(task_id: int, started_at) -> int | None:
    """Drop a temporary routed promotion after fresh preflight disproves it."""
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        raise ValueError("invalid running task priority restoration")
    attempt = _attempt_iso(started_at)
    if attempt is None:
        raise ValueError("running task attempt is required for priority restoration")
    with _connect(immediate=True) as conn:
        row = conn.execute(
            """SELECT priority, pipeline_priority_restore FROM tasks
               WHERE id = ? AND status = 'running' AND started_at = ?""",
            (task_id, attempt),
        ).fetchone()
        if row is None:
            return None
        restore = row["pipeline_priority_restore"]
        if restore is None:
            return int(row["priority"])
        restored = int(restore)
        if not 1 <= restored <= 10:
            raise ValueError("stored pipeline priority restore value is invalid")
        conn.execute(
            """UPDATE tasks
               SET priority = ?, pipeline_priority_restore = NULL
               WHERE id = ? AND status = 'running' AND started_at = ?""",
            (restored, task_id, attempt),
        )
        return restored


def _effective_series_recurrence(row: dict, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    temporary = row.get("temporary_recurrence")
    until = _parse_dt(row.get("temporary_until"))
    if temporary and (until is None or until > now):
        return temporary
    return row["base_recurrence"]


def list_series() -> list:
    """Durable recurring series with current occurrence and health counters."""
    return _list_series()


def _list_series(series_id: int | None = None) -> list:
    # The dashboard needs every series, while a control acknowledgement needs
    # only its target. Apply the same bound ID to every snapshot projection.
    series_filter = " WHERE s.id = ?" if series_id is not None else ""
    history_filter = " WHERE t.series_id = ?" if series_id is not None else ""
    picked_filter = " AND series_id = ?" if series_id is not None else ""
    bound = (series_id,) if series_id is not None else ()
    with _connect() as conn:
        # The summary and its sparse occurrence details must describe the same
        # queue snapshot even if a worker completes a run between SELECTs.
        conn.execute("BEGIN")
        # An older auxiliary process can recreate idx_tasks_series after our
        # startup migration. SQLite may then choose it and visit every task
        # payload page despite this narrow projection. Prefer the covering
        # index explicitly while preserving reads of a pre-migration database
        # where that index does not exist yet. Metadata is read once per call.
        summary_hint = (" INDEXED BY idx_tasks_series_summary" if any(
            row[1] == "idx_tasks_series_summary"
            for row in conn.execute("PRAGMA index_list(tasks)")) else "")
        series_rows = [dict(r) for r in conn.execute(
            """SELECT s.id, s.title, s.prompt, s.working_dir,
                      s.base_recurrence, s.temporary_recurrence,
                      s.temporary_until, s.temporary_empty_limit,
                      s.temporary_empty_count, s.provider, s.model, s.effort,
                      s.priority, s.task_timeout, s.paused, s.ended_at,
                      auto_pause.value AS auto_pause_data
               FROM task_series AS s
               LEFT JOIN settings AS auto_pause
                 ON auto_pause.key = ? || CAST(s.id AS TEXT)
            """ + series_filter + " ORDER BY s.id DESC",
            (_PIPELINE_REPEAT_BLOCKER_PAUSE_PREFIX,) + bound)]
        # Keep this read deliberately narrow.  Task result/prompt/note payloads
        # can be very large and none of them contributes to series health.
        # Fetching all series histories in one pass also avoids the old N+1
        # SELECT pattern when the schedule page is refreshed.
        task_rows_by_series = {}
        for row in conn.execute(
                """SELECT t.id, t.series_id, t.status, t.started_at,
                          t.completed_at, t.verdict
                   FROM tasks AS t""" + summary_hint + """
                   INNER JOIN task_series AS s ON s.id = t.series_id
                """ + history_filter + " ORDER BY t.series_id DESC, t.id DESC", bound):
            task_rows_by_series.setdefault(row["series_id"], []).append(dict(row))

        # Only the current active occurrence exposes its error/schedule, and
        # only the active or last occurrence supplies ``machine``.  Read those
        # details for all series with one additional query instead of loading
        # those potentially sizeable columns for every historical run.
        task_details = {}
        for row in conn.execute(
                """WITH picked AS (
                       SELECT series_id,
                              MAX(CASE WHEN status IN
                                  ('pending', 'rate_limited', 'running')
                                  THEN id END) AS active_id,
                              MAX(CASE WHEN status IN
                                  ('completed', 'failed', 'cancelled')
                                  THEN id END) AS last_id
                       FROM tasks""" + summary_hint + """
                       WHERE series_id IS NOT NULL""" + picked_filter + """
                       GROUP BY series_id
                   )
                   SELECT 'active' AS kind, t.series_id, t.id, t.machine,
                          t.scheduled_at, t.next_run_at, t.error, t.worktree, t.detached,
                          t.herdr_target
                   FROM tasks AS t
                   INNER JOIN picked ON picked.active_id = t.id
                   INNER JOIN task_series AS s ON s.id = t.series_id
                   UNION ALL
                   SELECT 'last' AS kind, t.series_id, t.id, t.machine,
                          NULL AS scheduled_at, NULL AS next_run_at, NULL AS error,
                          NULL AS worktree, NULL AS detached,
                          NULL AS herdr_target
                   FROM tasks AS t
                   INNER JOIN picked ON picked.last_id = t.id
                   INNER JOIN task_series AS s ON s.id = t.series_id""", bound):
            task_details[(row["kind"], row["series_id"])] = dict(row)

        out = []
        for s in series_rows:
            tasks = task_rows_by_series.get(s["id"], [])
            active = next((r for r in tasks
                           if r["status"] in ("pending", "rate_limited", "running")), None)
            last = next((r for r in tasks
                         if r["status"] in ("completed", "failed", "cancelled")), None)
            active_detail = task_details.get(("active", s["id"]))
            last_detail = task_details.get(("last", s["id"]))
            completed = [r for r in tasks if r["status"] in ("completed", "failed")]
            failures = sum(r["status"] == "failed" for r in completed)
            empties = sum((r["verdict"] or "").upper() == "ПУСТО" for r in completed)
            durations = []
            for r in completed:
                if r["started_at"] and r["completed_at"]:
                    durations.append((_parse_dt(r["completed_at"]) -
                                      _parse_dt(r["started_at"])).total_seconds())
            auto_pause_reason = None
            try:
                auto_pause = json.loads(s["auto_pause_data"])
                reason = auto_pause.get("reason")
                if (auto_pause.get("kind") == "repeated_blocker"
                        and isinstance(reason, str) and reason.strip()):
                    auto_pause_reason = reason.strip()
            except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
                pass
            out.append({
                "id": s["id"], "title": s["title"], "prompt": s["prompt"],
                "working_dir": s["working_dir"], "runs": len(tasks),
                "recurrence": s["base_recurrence"],
                "effective_recurrence": _effective_series_recurrence(s),
                "temporary_recurrence": s["temporary_recurrence"],
                "temporary_until": s["temporary_until"],
                "temporary_empty_limit": s["temporary_empty_limit"],
                "temporary_empty_count": s["temporary_empty_count"],
                "provider": s["provider"], "model": s["model"], "effort": s["effort"],
                "priority": s["priority"], "task_timeout": s["task_timeout"],
                "machine": (active_detail["machine"] if active_detail else
                            (last_detail["machine"] if last_detail else None)),
                "worktree": bool(active_detail["worktree"]) if active_detail else False,
                "detached": bool(active_detail["detached"]) if active_detail else False,
                "herdr_target": active_detail["herdr_target"] if active_detail else None,
                "paused": bool(s["paused"]), "ended": bool(s["ended_at"]),
                "auto_pause_reason": auto_pause_reason if s["paused"] else None,
                "next_task_id": active["id"] if active else None,
                "next_status": active["status"] if active else None,
                # The worker requires both the schedule and retry deadline.
                # Showing only scheduled_at hides a rate-limited retry entirely.
                "next_run_at": max(
                    (value for value in (active_detail["scheduled_at"],
                                         active_detail["next_run_at"]) if value),
                    key=_parse_dt, default=None) if active_detail else None,
                "next_error": active_detail["error"] if active_detail else None,
                "next_started_at": active["started_at"] if active else None,
                "last_task_id": last["id"] if last else None,
                "last_status": last["status"] if last else None,
                "last_at": (last["completed_at"] or last["started_at"]) if last else None,
                "last_verdict": last["verdict"] if last else None,
                "failure_rate": round(failures / len(completed), 3) if completed else 0,
                "empty_rate": round(empties / len(completed), 3) if completed else 0,
                "avg_duration_seconds": round(sum(durations) / len(durations)) if durations else None,
                "broken": not active and not s["ended_at"] and not s["paused"],
            })
    out.sort(key=lambda x: (x["ended"], x["broken"], x["paused"], x["next_run_at"] or ""))
    return out


def get_series(series_id: int) -> Optional[dict]:
    return next(iter(_list_series(series_id)), None)


SERIES_EDITABLE_FIELDS = ("title", "base_recurrence", "temporary_recurrence",
                          "temporary_until", "temporary_empty_limit", "provider",
                          "model", "effort", "priority", "task_timeout")


def update_series(series_id: int, fields: dict, *, connection=None) -> bool:
    fields = {k: v for k, v in fields.items() if k in SERIES_EDITABLE_FIELDS}
    if not fields:
        return False
    if "temporary_until" in fields and isinstance(fields["temporary_until"], datetime):
        fields["temporary_until"] = _to_utc_iso(fields["temporary_until"])
    # Only an explicit clear ends a temporary cadence. Partial PATCHes such as
    # a priority change must leave the active boost and its empty-run limit intact.
    if ("temporary_recurrence" in fields
            and fields["temporary_recurrence"] is None):
        fields.setdefault("temporary_until", None)
        fields.setdefault("temporary_empty_limit", None)
        fields["temporary_empty_count"] = 0
    fields["updated_at"] = _now()
    sets = ", ".join(f"{k} = ?" for k in fields)
    with (_connect(immediate=True) if connection is None else nullcontext(connection)) as conn:
        current = conn.execute(
            "SELECT provider FROM task_series WHERE id = ? AND ended_at IS NULL",
            (series_id,),
        ).fetchone()
        if not current:
            return False
        provider_changed = (
            "provider" in fields and fields["provider"] != current["provider"]
        )
        cur = conn.execute(f"UPDATE task_series SET {sets} WHERE id = ? AND ended_at IS NULL",
                           (*fields.values(), series_id))
        if not cur.rowcount:
            return False
        task_fields = {}
        if "base_recurrence" in fields:
            task_fields["recurrence"] = fields["base_recurrence"]
        for name in ("provider", "model", "effort", "priority", "task_timeout"):
            if name in fields:
                task_fields[name] = fields[name]
        task_sets = [f"{k} = ?" for k in task_fields]
        task_values = list(task_fields.values())
        if "priority" in fields:
            # An explicit series edit supersedes a temporary route-derived
            # promotion and restarts any admission-wait ordering for the
            # edited occurrence.
            task_sets.extend([
                "pipeline_priority_restore = NULL",
                "budget_wait_started_at = CASE "
                "WHEN budget_wait_scope IS NOT NULL THEN ? ELSE NULL END",
            ])
            task_values.append(_now())
        if provider_changed:
            # Resume ids and retry budgets belong to the old provider. Carrying
            # them across a switch can ask a new CLI to resume an incompatible
            # session or fail it immediately on the old provider's last retry.
            task_sets.extend([
                "session_id = NULL", "retry_count = 0", "error = NULL",
                "exit_code = NULL",
                "status = CASE WHEN status = 'rate_limited' THEN 'pending' ELSE status END",
                "next_run_at = CASE WHEN status = 'rate_limited' THEN NULL ELSE next_run_at END",
            ])
        if task_sets:
            conn.execute(
                f"UPDATE tasks SET {', '.join(task_sets)} WHERE series_id = ? "
                "AND status IN ('pending', 'rate_limited')",
                (*task_values, series_id),
            )
        if any(name in fields for name in (
                "base_recurrence", "temporary_recurrence", "temporary_until")):
            # A shorter interval must affect the occurrence that is already in
            # the queue. Previously only future occurrences used it, so a user
            # selecting 30m could still wait four hours. Never postpone an
            # earlier pending run and never override retry backoff.
            updated = conn.execute(
                "SELECT * FROM task_series WHERE id = ?", (series_id,)
            ).fetchone()
            recurrence = _effective_series_recurrence(dict(updated)) if updated else None
            candidate = parse_recurrence(recurrence) if recurrence else None
            if candidate:
                candidate_iso = _to_utc_iso(candidate)
                conn.execute(
                    """UPDATE tasks SET scheduled_at = ?
                       WHERE series_id = ? AND status = 'pending'
                         AND scheduled_at > ?""",
                    (candidate_iso, series_id, candidate_iso),
                )
        return True


def apply_pipeline_series_cadence(
        series_id: int, *, idle_recurrence: str,
        busy_recurrence: Optional[str] = None, boost: bool = False,
        empty_runs_before_idle: int = 0,
        publication_guard: Optional[dict] = None) -> Optional[dict]:
    """Idempotently reconcile one profile-owned adaptive cadence.

    ``idle_recurrence`` is the durable safety interval.  ``busy_recurrence``
    uses the existing temporary-boost fields, so completion and crash recovery
    keep one source of truth.  When ``empty_runs_before_idle`` is non-zero, a
    quiet snapshot does not switch cadence by itself: consecutive ``ПУСТО``
    verdicts retire the boost in :func:`prepare_series_recurrence`.

    A profile that opts into this API owns these recurrence fields.  The write
    is one transaction and never postpones an occurrence already scheduled
    earlier than the new effective cadence.
    """
    if (not idle_recurrence or parse_recurrence(idle_recurrence) is None
            or (busy_recurrence is not None
                and parse_recurrence(busy_recurrence) is None)):
        raise ValueError("invalid adaptive pipeline recurrence")
    if (isinstance(empty_runs_before_idle, bool)
            or not isinstance(empty_runs_before_idle, int)
            or not 0 <= empty_runs_before_idle <= 20):
        raise ValueError("empty_runs_before_idle must be from 0 to 20")

    if publication_guard is not None:
        required = {
            "epoch_key", "epoch", "epoch_default", "profile_key",
            "profile_hash", "revision_key", "revision",
        }
        if (not isinstance(publication_guard, dict)
                or set(publication_guard) != required
                or any(not isinstance(publication_guard[name], str)
                       for name in required)):
            raise ValueError("invalid adaptive cadence publication guard")

    with _connect(immediate=True) as conn:
        if publication_guard is not None:
            def setting(name: str, default: Optional[str] = None):
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = ?",
                    (publication_guard[name],),
                ).fetchone()
                return row["value"] if row else default

            if (setting("epoch_key", publication_guard["epoch_default"])
                    != publication_guard["epoch"]
                    or setting("profile_key")
                    != publication_guard["profile_hash"]
                    or setting("revision_key")
                    != publication_guard["revision"]):
                return None
        row = conn.execute(
            "SELECT * FROM task_series WHERE id = ?", (series_id,)
        ).fetchone()
        if not row or row["ended_at"]:
            return None
        before = dict(row)
        desired = dict(before)
        desired["base_recurrence"] = idle_recurrence

        if busy_recurrence is not None:
            keep_until_empty = (
                not boost and empty_runs_before_idle > 0
                and before.get("temporary_recurrence") == busy_recurrence
            )
            if boost:
                desired["temporary_recurrence"] = busy_recurrence
                desired["temporary_until"] = None
                desired["temporary_empty_limit"] = (
                    empty_runs_before_idle or None)
                # A live busy observation breaks an empty-run streak even if
                # the effective interval itself was already boosted.
                desired["temporary_empty_count"] = 0
            elif not keep_until_empty:
                desired["temporary_recurrence"] = None
                desired["temporary_until"] = None
                desired["temporary_empty_limit"] = None
                desired["temporary_empty_count"] = 0
        else:
            # An adaptive policy owns the whole cadence. Event-only queues do
            # not inherit an unrelated/manual temporary boost forever.
            desired["temporary_recurrence"] = None
            desired["temporary_until"] = None
            desired["temporary_empty_limit"] = None
            desired["temporary_empty_count"] = 0

        changed_fields = [
            name for name in (
                "base_recurrence", "temporary_recurrence", "temporary_until",
                "temporary_empty_limit", "temporary_empty_count",
            )
            if desired.get(name) != before.get(name)
        ]
        if changed_fields:
            now = _now()
            assignments = ", ".join(f"{name} = ?" for name in changed_fields)
            conn.execute(
                f"UPDATE task_series SET {assignments}, updated_at = ? WHERE id = ?",
                (*[desired.get(name) for name in changed_fields], now, series_id),
            )
            if "base_recurrence" in changed_fields:
                conn.execute(
                    """UPDATE tasks SET recurrence = ? WHERE series_id = ?
                       AND status IN ('pending', 'rate_limited')""",
                    (idle_recurrence, series_id),
                )

            effective = _effective_series_recurrence(desired)
            candidate = parse_recurrence(effective)
            if candidate:
                candidate_iso = _to_utc_iso(candidate)
                conn.execute(
                    """UPDATE tasks SET scheduled_at = ?
                       WHERE series_id = ? AND status = 'pending'
                         AND scheduled_at > ?""",
                    (candidate_iso, series_id, candidate_iso),
                )

        return {
            "changed": bool(changed_fields),
            "effective_recurrence": _effective_series_recurrence(desired),
            "base_recurrence": desired["base_recurrence"],
            "temporary_recurrence": desired.get("temporary_recurrence"),
            "temporary_empty_limit": desired.get("temporary_empty_limit"),
            "temporary_empty_count": desired.get("temporary_empty_count") or 0,
        }


def _pipeline_series_wake_intent_key(series_id: int) -> str:
    if isinstance(series_id, bool) or not isinstance(series_id, int) or series_id <= 0:
        raise ValueError("pipeline series id must be a positive integer")
    return f"pipeline_series_wake_intent:v1:{series_id}"


_PIPELINE_BLOCKER_VERDICTS = {
    "НУЖЕН ЧЕЛОВЕК": "human",
    "HUMAN": "human",
    "HUMAN_REQUIRED": "human",
    "NEEDS_HUMAN": "human",
    "НЕ СМОГ": "unable",
    "UNABLE": "unable",
}
_PIPELINE_BLOCKER_LINE_RE = re.compile(
    r"^[ \t>*#-]*ИТОГ:\s*(?P<verdict>"
    + "|".join(re.escape(value) for value in _PIPELINE_BLOCKER_VERDICTS)
    + r")\b(?P<reason>.*)$",
    re.IGNORECASE,
)
_PIPELINE_VOLATILE_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_PIPELINE_VOLATILE_HEX_RE = re.compile(
    r"\b(?=[0-9a-f]{7,64}\b)(?=[0-9a-f]*[a-f])[0-9a-f]+\b",
    re.IGNORECASE,
)
_PIPELINE_VOLATILE_TIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b",
    re.IGNORECASE,
)
_PIPELINE_VOLATILE_TASK_RE = re.compile(
    r"\b(?:(?:scheduler\s+)?task\s*#?\s*\d+"
    r"|задач[аи]\s+(?:promptpilot|планировщика)\s*#?\s*\d+)\b",
    re.IGNORECASE,
)
_PIPELINE_GENERIC_BLOCKER_REASONS = {
    "blocked",
    "failed",
    "unable",
    "не получилось",
    "не смог",
    "нужен человек",
    "нужно решение",
    "подробности выше",
    "см. выше",
    "см. отчет выше",
    "см. отчёт выше",
    "требуется решение",
}

# Issue #37: pipelinectl refuses before the first mutation when a
# single-flight/allowlist race takes the item away (owner appeared, item left
# the allowlist, base-sync lineage changed). That fence doing its job is a
# safe retry — a run ending НЕ СМОГ with one of these reasons must not count
# as an execution incident.
_PIPELINE_SAFE_RACE_MARKERS = (
    "single-flight owner appeared",
    "single-flight/base-sync owner requires the full skill",
    "base-sync lineage requires the full skill",
    "integration/base-sync state requires the full skill",
    "target left the allowlist",
)


def _is_safe_race_refusal(output: str) -> bool:
    text = (output or "").lower()
    return any(marker in text for marker in _PIPELINE_SAFE_RACE_MARKERS)
_PIPELINE_REPEAT_BLOCKER_PAUSE_PREFIX = "pipeline_repeat_blocker_pause:v1:"


def _pipeline_blocker_details(
        verdict: Optional[str], result: Optional[str]) -> Optional[dict]:
    """Stable identity and readable reason of one explicit blocker.

    Provider metadata, commit OIDs and the scheduler's own task id change on
    every run and therefore cannot participate in repeat detection. Issue and
    PR numbers deliberately remain: two blocked targets are two different
    reasons. A bare HUMAN/UNABLE without a reason is not safe to correlate.
    """
    kind = _PIPELINE_BLOCKER_VERDICTS.get(str(verdict or "").strip().upper())
    if kind is None:
        return None

    response = re.split(
        r"(?m)^\s*--- Meta ---\s*$", str(result or ""), maxsplit=1,
    )[0]
    lines = response.splitlines()
    selected = None
    for index, line in enumerate(lines):
        match = _PIPELINE_BLOCKER_LINE_RE.match(line)
        if not match:
            continue
        line_kind = _PIPELINE_BLOCKER_VERDICTS.get(
            match.group("verdict").strip().upper())
        if line_kind != kind:
            continue
        parts = [match.group("reason")]
        # Narrow terminals may wrap the final reason. Only indented lines are
        # presentation continuations; stop before worktree summaries or prose.
        for continuation in lines[index + 1:index + 9]:
            if not continuation.strip():
                break
            if not continuation[:1].isspace():
                break
            parts.append(continuation.strip())
        selected = " ".join(parts)
    if selected is None:
        return None

    display_reason = unicodedata.normalize("NFKC", selected)
    display_reason = re.sub(
        r"^\s*(?:[—–:-]\s*|\(\s*)+", "", display_reason)
    display_reason = re.sub(r"\s+", " ", display_reason).strip(
        " \t\r\n()[]{}.,;:—–-")
    normalized = display_reason.casefold()
    normalized = _PIPELINE_VOLATILE_UUID_RE.sub("<uuid>", normalized)
    normalized = _PIPELINE_VOLATILE_HEX_RE.sub("<oid>", normalized)
    normalized = _PIPELINE_VOLATILE_TIME_RE.sub("<time>", normalized)
    normalized = _PIPELINE_VOLATILE_TASK_RE.sub("task <id>", normalized)
    normalized = re.sub(r"\bpp[/\\]t\d+\b", "pp/t<id>", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip(" \t\r\n()[]{}.,;:—–-")
    if (not normalized
            or normalized in _PIPELINE_GENERIC_BLOCKER_REASONS
            or not any(character.isalnum() for character in normalized)):
        return None
    # Human-required is a terminal handoff, not a retryable execution error.
    # Two consecutive handoffs for the same unambiguous target must stop even
    # when the agent paraphrases the diagnosis (incident: OneBase PR #1505).
    # Keep UNABLE text-sensitive and ambiguous/multi-target reports separate.
    targets = set(re.findall(r"(?<![\w#])#([1-9][0-9]*)\b", display_reason))
    identity = normalized
    if kind == "human" and len(targets) == 1:
        identity = "human-target:#" + next(iter(targets))
    elif kind == "human" and len(targets) > 1:
        # An explicit semicolon-separated list has a diagnosis for each exact
        # target. Correlate its unordered target set, not paraphrased prose.
        # Joint/ambiguous reports ("#1 and #2: ...") remain text-sensitive.
        entries = display_reason.split(";")
        named = [re.match(r"^\s*#([1-9][0-9]*)\s+[—–-]\s+\S", entry)
                 for entry in entries]
        if (len(entries) == len(targets) and all(named)
                and {match.group(1) for match in named} == targets):
            identity = "human-target-set:" + ",".join(sorted(targets, key=int))
    return {
        "fingerprint": hashlib.sha256(
            f"{kind}\0{identity}".encode("utf-8")).hexdigest(),
        "reason": display_reason[:1000],
    }


def _pipeline_blocker_fingerprint(
        verdict: Optional[str], result: Optional[str]) -> Optional[str]:
    details = _pipeline_blocker_details(verdict, result)
    return details["fingerprint"] if details else None


def _pipeline_repeat_blocker_pause_key(series_id: int) -> str:
    if isinstance(series_id, bool) or not isinstance(series_id, int) or series_id <= 0:
        raise ValueError("pipeline series id must be a positive integer")
    return f"{_PIPELINE_REPEAT_BLOCKER_PAUSE_PREFIX}{series_id}"


def _continue_pipeline_recurrence() -> dict:
    return {
        "suppress_recurrence": False,
        "newly_paused": False,
        "repeated": False,
    }


def _pause_pipeline_series_on_repeated_blocker(
        conn, series_id: int, current_task_id: int) -> dict:
    """Transactional implementation shared by recurrence and repair paths."""
    series = conn.execute(
        "SELECT paused, ended_at FROM task_series WHERE id = ?",
        (series_id,),
    ).fetchone()
    if not series or series["ended_at"]:
        return _continue_pipeline_recurrence()

    current = conn.execute(
        """SELECT id, status, verdict, result FROM tasks
           WHERE id = ? AND series_id = ?
             AND id = (SELECT MAX(id) FROM tasks WHERE series_id = ?)""",
        (current_task_id, series_id, series_id),
    ).fetchone()
    if not current or current["status"] != "completed":
        return _continue_pipeline_recurrence()
    from .pipeline_item_holds import handle_blocker
    if handle_blocker(conn, series_id, current_task_id, current["verdict"], current["result"]):
        return _continue_pipeline_recurrence()
    current_details = _pipeline_blocker_details(
        current["verdict"], current["result"])
    if current_details is None:
        return _continue_pipeline_recurrence()

    previous = conn.execute(
        """SELECT id, status, verdict, result FROM tasks
           WHERE series_id = ? AND id < ?
           ORDER BY id DESC LIMIT 1""",
        (series_id, current_task_id),
    ).fetchone()
    if (not previous or previous["status"] != "completed"
            or _pipeline_blocker_fingerprint(
                previous["verdict"], previous["result"]
            ) != current_details["fingerprint"]):
        return _continue_pipeline_recurrence()

    # An operator may have paused the series while this task was running.
    # Never turn their stop into an auto-resumable pause on completion.
    if series["paused"] and not conn.execute(
            "SELECT 1 FROM settings WHERE key = ?",
            (_pipeline_repeat_blocker_pause_key(series_id),)).fetchone():
        return _continue_pipeline_recurrence()

    now = _now()
    changed = conn.execute(
        """UPDATE task_series SET paused = 1, updated_at = ?
           WHERE id = ? AND paused = 0 AND ended_at IS NULL""",
        (now, series_id),
    ).rowcount > 0
    conn.execute(
        "DELETE FROM settings WHERE key = ?",
        (_pipeline_series_wake_intent_key(series_id),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (
            _pipeline_repeat_blocker_pause_key(series_id),
            json.dumps({
                "kind": "repeated_blocker",
                "reason": current_details["reason"],
                "fingerprint": current_details["fingerprint"],
                "previous_task_id": int(previous["id"]),
                "current_task_id": current_task_id,
            }, ensure_ascii=False, separators=(",", ":")),
        ),
    )
    return {
        "suppress_recurrence": True,
        "newly_paused": changed,
        "repeated": True,
        "reason": current_details["reason"],
        "current_task_id": current_task_id,
        "previous_task_id": int(previous["id"]),
    }


def pause_pipeline_series_on_repeated_blocker(
        series_id: int, current_task_id: int) -> dict:
    """Pause after two consecutive occurrences report the same blocker.

    The caller applies this only to a configured project-pipeline series. The
    comparison and pause share one write transaction, so no successor can be
    inserted between the decision and the pause made by this worker.
    """
    with _connect(immediate=True) as conn:
        return _pause_pipeline_series_on_repeated_blocker(
            conn, series_id, current_task_id)


def _recreate_series_occurrence(conn, series_id: int, series,
                                scheduled_at: datetime) -> bool:
    if series_id in workorder_origins(conn, series_id=series_id)[1]:
        return False
    latest_row = conn.execute(
        "SELECT * FROM tasks WHERE series_id = ? ORDER BY id DESC LIMIT 1",
        (series_id,),
    ).fetchone()
    if not latest_row:
        return False
    latest = _row_to_task(latest_row)
    _insert_task(conn, TaskCreate(
        prompt=series["prompt"],
        working_dir=series["working_dir"],
        provider=series["provider"],
        priority=series["priority"],
        scheduled_at=scheduled_at,
        max_retries=latest.max_retries,
        skip_permissions=latest.skip_permissions,
        model=series["model"],
        effort=series["effort"],
        tg_chat_id=latest.tg_chat_id,
        recurrence=series["base_recurrence"],
        task_timeout=series["task_timeout"],
        detached=latest.detached,
        keep_pane=latest.keep_pane,
        herdr_target=latest.herdr_target,
        machine=latest.machine,
        worktree=latest.worktree,
        rights=latest.rights,
        series_id=series_id,
    ))
    return True


def request_pipeline_series_wake(series_id: int) -> dict:
    """Move a pending stage now or remember the wake across its running task."""
    key = _pipeline_series_wake_intent_key(series_id)
    with _connect(immediate=True) as conn:
        series = conn.execute(
            "SELECT * FROM task_series WHERE id = ?",
            (series_id,),
        ).fetchone()
        if not series or series["paused"] or series["ended_at"]:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            return {"accepted": False, "state": "inactive"}
        now = _now()
        moved = conn.execute(
            """UPDATE tasks SET scheduled_at = ?, next_run_at = NULL
               WHERE series_id = ? AND status = 'pending'
                 AND (next_run_at IS NULL OR next_run_at <= ?)""",
            (now, series_id, now),
        )
        if moved.rowcount:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            return {"accepted": True, "state": "scheduled"}
        if conn.execute(
                """SELECT 1 FROM tasks
                   WHERE series_id = ? AND status = 'pending'
                     AND next_run_at > ?""",
                (series_id, now),
        ).fetchone():
            # GitHub reset/budget deadlines are stronger than an automatic
            # successor wake. Preserve the signal for the next occurrence.
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                (key,),
            )
            return {"accepted": True, "state": "latched_deferred"}
        if conn.execute(
                "SELECT 1 FROM tasks WHERE series_id = ? AND status = 'rate_limited'",
                (series_id,),
        ).fetchone():
            # A provider/account backoff is stronger than an automatic wake.
            # Do not shorten it, but remember that another occurrence became
            # useful while this one is waiting. Once the deferred attempt
            # finishes, its successor will be moved to now.
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                (key,),
            )
            return {"accepted": True, "state": "latched_rate_limited"}
        if conn.execute(
                "SELECT 1 FROM tasks WHERE series_id = ? AND status = 'running'",
                (series_id,),
        ).fetchone():
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                (key,),
            )
            return {"accepted": True, "state": "latched"}
        latest = conn.execute(
            """SELECT id, status FROM tasks WHERE series_id = ?
               ORDER BY id DESC LIMIT 1""",
            (series_id,),
        ).fetchone()
        if latest and latest["status"] == "completed":
            repeat_guard = _pause_pipeline_series_on_repeated_blocker(
                conn, series_id, int(latest["id"]))
            if repeat_guard["suppress_recurrence"]:
                return {"accepted": False, "state": "repeat_blocker_paused"}
        if _recreate_series_occurrence(
                conn, series_id, series, datetime.now(timezone.utc)):
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            return {"accepted": True, "state": "recreated"}
        return {"accepted": False, "state": "missing"}


def repair_active_series_occurrences(
        *, repeat_guard_series_ids=()) -> list[int]:
    """Recreate active series lost after a terminal commit and hard crash.

    A worker can die after marking an occurrence completed/failed but before
    its ``finally`` schedules the successor.  Repair only that narrow terminal
    state: a cancelled latest occurrence remains an explicit human stop.
    ``repeat_guard_series_ids`` is an explicit project-profile allowlist;
    generic recurring schedules retain their historical repair behaviour.
    """
    guarded = {
        value for value in repeat_guard_series_ids
        if type(value) is int and value > 0
    }
    repaired = []
    with _connect(immediate=True) as conn:
        series_rows = conn.execute(
            """SELECT * FROM task_series
               WHERE paused = 0 AND ended_at IS NULL ORDER BY id"""
        ).fetchall()
        _, forbidden_series = workorder_origins(conn)
        for series in series_rows:
            series_id = int(series["id"])
            if series_id in forbidden_series:
                continue
            if conn.execute(
                    """SELECT 1 FROM tasks WHERE series_id = ?
                       AND status IN ('pending', 'running', 'rate_limited')
                       LIMIT 1""",
                    (series_id,),
            ).fetchone() is not None:
                continue
            latest = conn.execute(
                """SELECT * FROM tasks WHERE series_id = ?
                   ORDER BY id DESC LIMIT 1""",
                (series_id,),
            ).fetchone()
            if (latest is None
                    or latest["status"] not in ("completed", "failed")):
                continue
            if (series_id in guarded and latest["status"] == "completed"
                    and _pause_pipeline_series_on_repeated_blocker(
                        conn, series_id, int(latest["id"]))[
                            "suppress_recurrence"]):
                continue
            wake_key = _pipeline_series_wake_intent_key(series_id)
            has_wake = conn.execute(
                "SELECT 1 FROM settings WHERE key = ?", (wake_key,)
            ).fetchone() is not None
            anchor = _parse_dt(latest["completed_at"]) \
                or datetime.now(timezone.utc)
            recurrence = _effective_series_recurrence(dict(series), anchor)
            scheduled_at = (datetime.now(timezone.utc) if has_wake
                            else parse_recurrence(recurrence, now=anchor))
            if scheduled_at and not has_wake and latest["verdict"] == "ПУСТО":
                from .merge_ci_wait import defer_time
                hint = defer_time(_row_to_task(latest), conn=conn)
                if hint is not None:
                    scheduled_at = min(scheduled_at, hint)
            if (scheduled_at is not None and _recreate_series_occurrence(
                    conn, series_id, series, scheduled_at)):
                # The immediate repaired occurrence itself satisfies a wake
                # latched before the crash. Keeping the bit would wake an
                # unnecessary second successor after this one completes.
                if has_wake:
                    conn.execute(
                        "DELETE FROM settings WHERE key = ?", (wake_key,))
                repaired.append(series_id)
    return repaired


def consume_pipeline_series_wake(series_id: int) -> bool:
    """Apply one durable wake after the running occurrence creates its next row."""
    key = _pipeline_series_wake_intent_key(series_id)
    with _connect(immediate=True) as conn:
        if conn.execute(
                "SELECT 1 FROM settings WHERE key = ?", (key,)
        ).fetchone() is None:
            return False
        series = conn.execute(
            "SELECT paused, ended_at FROM task_series WHERE id = ?",
            (series_id,),
        ).fetchone()
        if not series or series["paused"] or series["ended_at"]:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            return False
        now = _now()
        moved = conn.execute(
            """UPDATE tasks SET scheduled_at = ?, next_run_at = NULL
               WHERE series_id = ? AND status = 'pending'
                 AND (next_run_at IS NULL OR next_run_at <= ?)""",
            (now, series_id, now),
        )
        if not moved.rowcount:
            return False
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        return True


def clear_pipeline_series_wake(series_id: int) -> bool:
    key = _pipeline_series_wake_intent_key(series_id)
    with _connect() as conn:
        deleted = conn.execute(
            "DELETE FROM settings WHERE key = ?", (key,)
        )
        return deleted.rowcount > 0


class ItemHoldResolutionConflict(ValueError):
    """The operator's exact hold snapshot or nonce no longer matches."""


def _item_hold_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _item_hold_json(raw: str):
    def unique_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate JSON key")
            value[key] = item
        return value

    def no_constant(value):
        raise ValueError("non-finite JSON value")

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("non-finite JSON number")
        return result

    try:
        return json.loads(raw, object_pairs_hook=unique_object,
                          parse_constant=no_constant, parse_float=finite_float)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ItemHoldResolutionConflict("Malformed hold metadata") from exc


def _item_hold_records(raw: str | None) -> dict:
    value = {} if raw is None else _item_hold_json(raw)
    if (not isinstance(value, dict)
            or any(not isinstance(key, str)
                   or not re.fullmatch(r"[1-9][0-9]*", key)
                   or not isinstance(record, dict)
                   for key, record in value.items())):
        raise ItemHoldResolutionConflict("Malformed hold ledger")
    return value


def _item_hold_record_digest(record: dict) -> str:
    return _item_hold_digest(json.dumps(
        record, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False))


def _item_resolution_nonce_key(nonce: str) -> str:
    if (not isinstance(nonce, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", nonce)):
        raise ValueError("request_nonce must contain 1..128 ASCII nonce characters")
    return "pipeline_item_hold_resolution:v1:" + _item_hold_digest(nonce)


def _item_resolution_receipt(raw: str) -> dict:
    value = _item_hold_json(raw)
    fields = {"schema", "receipt_id", "resolved_at", "request", "resolved_record",
              "resolved_record_sha256", "before_raw_holds_sha256", "after_raw_holds_sha256",
              "operator_resolution_only", "product_mutation_authorized",
              "canonical_progress_claimed", "wake_requested"}
    if (not isinstance(value, dict) or set(value) != fields
            or value.get("schema") != "pipeline-item-hold-resolution-v1"
            or not isinstance(value.get("request"), dict)
            or not isinstance(value.get("resolved_record"), dict)
            or not isinstance(value.get("receipt_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", value["receipt_id"])):
        raise ItemHoldResolutionConflict("Malformed resolution receipt")
    request = value["request"]
    request_fields = {"series_id", "number", "expected_head", "expected_task_id",
                      "expected_raw_holds_sha256", "request_nonce"}
    try:
        if set(request) != request_fields:
            raise ValueError("unknown receipt request")
        for name in ("series_id", "number", "expected_task_id"):
            if type(request[name]) is not int or not 0 < request[name] <= 2**63 - 1:
                raise ValueError("invalid receipt request identity")
        _item_resolution_nonce_key(request["request_nonce"])
        for name in ("before_raw_holds_sha256", "after_raw_holds_sha256",
                     "resolved_record_sha256"):
            if not isinstance(value[name], str) or not re.fullmatch(r"[0-9a-f]{64}", value[name]):
                raise ValueError("invalid receipt digest")
        stamp = datetime.fromisoformat(value["resolved_at"])
        if stamp.tzinfo is None:
            raise ValueError("missing receipt timezone")
        record = value["resolved_record"]
        if (not isinstance(request["expected_head"], str)
                or not re.fullmatch(r"[0-9a-f]{40}", request["expected_head"])
                or record.get("head") != request["expected_head"]
                or type(record.get("task_id")) is not int
                or record["task_id"] != request["expected_task_id"]
                or value["before_raw_holds_sha256"] != request["expected_raw_holds_sha256"]
                or value["resolved_record_sha256"] != _item_hold_record_digest(record)
                or value["operator_resolution_only"] is not True
                or any(value[name] is not False for name in (
                    "product_mutation_authorized", "canonical_progress_claimed", "wake_requested"))):
            raise ValueError("receipt contradicts resolution")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ItemHoldResolutionConflict("Malformed resolution receipt") from exc
    return value


def list_pipeline_item_holds(series_id: int) -> dict:
    """Read exact hold bytes and canonical record digests without changing state."""
    if type(series_id) is not int or not 0 < series_id <= 2**63 - 1:
        raise ValueError("Invalid series ID")
    with _connect() as conn:
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM task_series WHERE id=?", (series_id,)).fetchone() is None:
            raise KeyError("Series not found")
        row = conn.execute("SELECT value FROM settings WHERE key=?",
                           (f"pipeline_item_holds:v1:{series_id}",)).fetchone()
        raw = None if row is None else row["value"]
        records = _item_hold_records(raw)
        mode = conn.execute("SELECT value FROM settings WHERE key=?",
                            (f"pipeline_item_hold_mode:v1:{series_id}",)).fetchone()
        return {
            "series_id": series_id, "raw_holds": raw,
            "raw_holds_sha256": None if raw is None else _item_hold_digest(raw),
            "hold_mode": None if mode is None else mode["value"],
            "holds": [{"number": int(key), "record": record,
                       "record_sha256": _item_hold_record_digest(record)}
                      for key, record in sorted(records.items(), key=lambda pair: int(pair[0]))],
        }


def get_pipeline_item_hold_resolution(series_id: int, request_nonce: str) -> dict | None:
    """Reconcile a lost response; this read never repeats the resolution."""
    if type(series_id) is not int or not 0 < series_id <= 2**63 - 1:
        raise ValueError("Invalid series ID")
    key = _item_resolution_nonce_key(request_nonce)
    with _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        receipt = _item_resolution_receipt(row["value"])
        if (receipt["request"].get("series_id") != series_id
                or receipt["request"].get("request_nonce") != request_nonce):
            raise ItemHoldResolutionConflict("Nonce belongs to another resolution")
        return receipt


def resolve_pipeline_item_hold(series_id: int, number: int, *, expected_head: str,
                               expected_task_id: int, expected_raw_holds_sha256: str,
                               request_nonce: str) -> dict:
    """Explicit operator decision for ONE exact HEAD-bound hold, never admission.

    The caller owns authorization and remediation assessment. No reason string,
    quota reset, current review or machine progress is inferred here. Resolving
    a hold does not wake work, alter an existing attempt or grant product rights.
    The hold CAS and immutable nonce receipt commit together.
    """
    for value in (series_id, number, expected_task_id):
        if type(value) is not int or not 0 < value <= 2**63 - 1:
            raise ValueError("IDs must be positive SQLite integers")
    if not isinstance(expected_head, str) or not re.fullmatch(r"[0-9a-f]{40}", expected_head):
        raise ValueError("Expected HEAD must be a lowercase commit SHA")
    if (not isinstance(expected_raw_holds_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_raw_holds_sha256)):
        raise ValueError("Expected raw hold SHA256 is required")
    key = _item_resolution_nonce_key(request_nonce)
    request = {"series_id": series_id, "number": number, "expected_head": expected_head,
               "expected_task_id": expected_task_id,
               "expected_raw_holds_sha256": expected_raw_holds_sha256,
               "request_nonce": request_nonce}
    with _connect(immediate=True) as conn:
        prior = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if prior is not None:
            receipt = _item_resolution_receipt(prior["value"])
            if receipt["request"] != request:
                raise ItemHoldResolutionConflict("Nonce already used for a different request")
            return receipt
        if conn.execute("SELECT 1 FROM task_series WHERE id=?", (series_id,)).fetchone() is None:
            raise KeyError("Series not found")
        if conn.execute("SELECT 1 FROM tasks WHERE series_id=? AND status='running' LIMIT 1",
                        (series_id,)).fetchone() is not None:
            raise ItemHoldResolutionConflict("Series has a running attempt; wait for it to finish")
        hold_key = f"pipeline_item_holds:v1:{series_id}"
        row = conn.execute("SELECT value FROM settings WHERE key=?", (hold_key,)).fetchone()
        if row is None or _item_hold_digest(row["value"]) != expected_raw_holds_sha256:
            raise ItemHoldResolutionConflict("Hold ledger changed; read it again")
        raw = row["value"]
        records = _item_hold_records(raw)
        target = records.get(str(number))
        if (target is None or target.get("head") != expected_head
                or type(target.get("task_id")) is not int
                or target["task_id"] != expected_task_id):
            raise ItemHoldResolutionConflict("Exact HEAD/task hold is absent or changed")
        remaining = {name: record for name, record in records.items() if name != str(number)}
        after = json.dumps(remaining, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        receipt = {
            "schema": "pipeline-item-hold-resolution-v1", "receipt_id": uuid.uuid4().hex,
            "resolved_at": _now(), "request": request, "resolved_record": target,
            "resolved_record_sha256": _item_hold_record_digest(target),
            "before_raw_holds_sha256": expected_raw_holds_sha256,
            "after_raw_holds_sha256": _item_hold_digest(after),
            "operator_resolution_only": True, "product_mutation_authorized": False,
            "canonical_progress_claimed": False, "wake_requested": False,
        }
        changed = conn.execute("UPDATE settings SET value=? WHERE key=? AND value=?",
                               (after, hold_key, raw))
        if changed.rowcount != 1:
            raise ItemHoldResolutionConflict("Hold ledger CAS failed")
        conn.execute("INSERT INTO settings(key,value) VALUES(?,?)",
                     (key, json.dumps(receipt, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":"), allow_nan=False)))
        return receipt

def series_action(series_id: int, action: str, *, retry_blocked: bool = False,
                  preserve_holds: bool = False) -> bool:
    """Maintenance resumes can retain item holds without rearming blocked targets."""
    if preserve_holds and (action != "resume" or retry_blocked):
        raise ValueError("preserve_holds requires a resume without retries")
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT * FROM task_series WHERE id = ?", (series_id,)).fetchone()
        if not row:
            return False
        now = _now()
        if action == "pause":
            conn.execute("UPDATE task_series SET paused = 1, updated_at = ? WHERE id = ?",
                         (now, series_id))
            # An explicit operator pause overrides an earlier automatic pause.
            # A background repair must never resume it on the operator's behalf.
            conn.execute("DELETE FROM settings WHERE key = ?",
                         (_pipeline_repeat_blocker_pause_key(series_id),))
            conn.execute(
                """UPDATE tasks
                   SET budget_wait_scope = NULL,
                       budget_wait_started_at = NULL
                   WHERE series_id = ?
                     AND status IN ('pending', 'rate_limited')""",
                (series_id,),
            )
            conn.execute(
                "DELETE FROM settings WHERE key = ?",
                (_pipeline_series_wake_intent_key(series_id),),
            )
        elif action == "resume":
            resumed = conn.execute(
                """UPDATE task_series SET paused = 0, updated_at = ?
                   WHERE id = ? AND paused = 1 AND ended_at IS NULL""",
                (now, series_id),
            ).rowcount > 0
            if resumed:
                if not preserve_holds:
                    conn.execute("DELETE FROM settings WHERE key = ?",
                                 (f"pipeline_item_holds:v1:{series_id}",))
                conn.execute(
                    "DELETE FROM settings WHERE key = ?",
                    (_pipeline_repeat_blocker_pause_key(series_id),),
                )
            if resumed and conn.execute(
                    """SELECT 1 FROM tasks WHERE series_id = ?
                       AND status IN ('pending', 'running', 'rate_limited')""",
                    (series_id,),
            ).fetchone() is None:
                # An automatic repeat-blocker pause intentionally has no
                # successor. Resume restores exactly one runnable occurrence.
                _recreate_series_occurrence(
                    conn, series_id, row, datetime.now(timezone.utc))
        elif action == "run_now":
            # A paused series is an explicit stop. Creating or moving a task
            # here would still leave it unclaimable and falsely report that
            # the run started; Resume is the only way out of this state.
            if row["paused"] or row["ended_at"]:
                return False
            cur = conn.execute(
                """UPDATE tasks
                   SET scheduled_at = ?, next_run_at = NULL,
                       budget_wait_scope = NULL,
                       budget_wait_started_at = NULL
                   WHERE series_id = ? AND status IN ('pending', 'rate_limited')""",
                (now, series_id),
            )
            if cur.rowcount > 0:
                if retry_blocked:
                    conn.execute("DELETE FROM settings WHERE key = ?",
                                 (f"pipeline_item_holds:v1:{series_id}",))
                conn.execute(
                    "DELETE FROM settings WHERE key = ?",
                    (_pipeline_series_wake_intent_key(series_id),),
                )
                return True
            if conn.execute(
                "SELECT 1 FROM tasks WHERE series_id = ? AND status = 'running'",
                (series_id,),
            ).fetchone():
                return False

            # Cancelling the only occurrence used to leave an active series
            # broken forever: there was no pending row for run_now to move and
            # resume only toggles the pause flag. Recreate exactly one fresh
            # occurrence from the durable series plus non-editable execution
            # settings of its latest run. The UPDATE above takes the SQLite
            # write lock first, so concurrent run_now calls cannot insert two.
            recreated = _recreate_series_occurrence(
                conn, series_id, row, datetime.now(timezone.utc))
            if recreated:
                if retry_blocked:
                    conn.execute("DELETE FROM settings WHERE key = ?",
                                 (f"pipeline_item_holds:v1:{series_id}",))
                conn.execute(
                    "DELETE FROM settings WHERE key = ?",
                    (_pipeline_series_wake_intent_key(series_id),),
                )
            return recreated
        elif action == "end":
            conn.execute("UPDATE task_series SET ended_at = ?, updated_at = ? WHERE id = ?",
                         (now, now, series_id))
            conn.execute("UPDATE tasks SET status = 'cancelled', completed_at = ?, "
                         "budget_wait_scope = NULL, "
                         "budget_wait_started_at = NULL "
                         "WHERE series_id = ? AND status IN ('pending', 'rate_limited')",
                         (now, series_id))
            conn.execute(
                "DELETE FROM settings WHERE key = ?",
                (_pipeline_series_wake_intent_key(series_id),),
            )
            conn.execute(
                "DELETE FROM settings WHERE key = ?",
                (_pipeline_repeat_blocker_pause_key(series_id),),
            )
        else:
            return False
        return True


def resume_resolved_pipeline_blocker(series_id: int, task_id: int) -> bool:
    """Resume only the still-current automatic pause, never an operator pause.

    The caller supplies external proof that the blocker changed. The pause
    record and series state are checked together under SQLite's write lock so
    a manual pause or a newer blocker cannot be overwritten by a stale scan.
    """
    with _connect(immediate=True) as conn:
        series = conn.execute(
            "SELECT * FROM task_series WHERE id = ?", (series_id,),
        ).fetchone()
        if not series or not series["paused"] or series["ended_at"]:
            return False
        key = _pipeline_repeat_blocker_pause_key(series_id)
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,),
        ).fetchone()
        if not row:
            return False
        try:
            pause = json.loads(row["value"])
        except (TypeError, ValueError):
            return False
        if (not isinstance(pause, dict)
                or pause.get("kind") != "repeated_blocker"
                or pause.get("current_task_id") != task_id):
            return False
        now = _now()
        conn.execute(
            "UPDATE task_series SET paused = 0, updated_at = ? WHERE id = ?",
            (now, series_id),
        )
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        if conn.execute(
                """SELECT 1 FROM tasks WHERE series_id = ?
                   AND status IN ('pending', 'running', 'rate_limited')""",
                (series_id,),
        ).fetchone() is None:
            if not _recreate_series_occurrence(
                    conn, series_id, series, datetime.now(timezone.utc)):
                raise RuntimeError(
                    "automatic pipeline resume could not recreate its occurrence")
        return True


def _pipeline_cache_guard_matches(conn, guard: dict) -> bool:
    """Validate one full-cache token inside an existing write transaction."""
    try:
        cache_key = str(guard["cache_key"])
        revision_key = str(guard["revision_key"])
        epoch_key = str(guard["epoch_key"])
        expected_epoch = int(guard["epoch"])
        expected_revision = int(guard["revision"])
        expected_hash = str(guard["profile_hash"])
        generated_at = float(guard["generated_at"])
        ttl_seconds = max(0, int(guard["ttl_seconds"]))
    except (KeyError, TypeError, ValueError):
        return False
    epoch = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (epoch_key,)
    ).fetchone()
    try:
        current_epoch = int(epoch["value"]) if epoch else 0
    except (TypeError, ValueError):
        return False
    if current_epoch != expected_epoch:
        return False
    revision = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (revision_key,)
    ).fetchone()
    try:
        current_revision = int(revision["value"]) if revision else 0
    except (TypeError, ValueError):
        return False
    if current_revision != expected_revision:
        return False
    cached = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (cache_key,)
    ).fetchone()
    if cached is None:
        return False
    try:
        payload = json.loads(cached["value"])
        payload_epoch = int(payload.get("epoch"))
        payload_revision = int(payload.get("revision"))
        payload_generated_at = float(payload.get("generated_at"))
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        return False
    if (payload.get("profile_hash") != expected_hash
            or payload_epoch != expected_epoch
            or payload_revision != expected_revision
            or payload_generated_at != generated_at):
        return False
    return time.time() - generated_at < ttl_seconds


def wake_series_once(series_id: Optional[int], latch_key: str,
                     fingerprint: Optional[str], *, cache_guard: dict) -> bool:
    """Move one pending series task to now once per diagnostic fingerprint.

    The global-pause, latch and task checks share one immediate transaction so
    the API sampler and worker completion hook cannot race each other or a
    pause transition. Manual ``run_now`` intentionally bypasses this latch.
    """
    with _connect(immediate=True) as conn:
        paused = conn.execute(
            "SELECT value FROM settings WHERE key = 'worker_paused'"
        ).fetchone()
        if paused and paused["value"] == "1":
            return False
        if not _pipeline_cache_guard_matches(conn, cache_guard):
            return False
        if fingerprint is None:
            conn.execute("DELETE FROM settings WHERE key = ?", (latch_key,))
            return False
        previous = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (latch_key,),
        ).fetchone()
        if previous and previous["value"] == fingerprint:
            return False
        if series_id is None:
            return False
        series = conn.execute(
            "SELECT paused, ended_at FROM task_series WHERE id = ?", (series_id,),
        ).fetchone()
        if not series or series["paused"] or series["ended_at"]:
            return False
        now = _now()
        task = conn.execute(
            """UPDATE tasks SET scheduled_at = ?, next_run_at = NULL
               WHERE series_id = ? AND status IN ('pending', 'rate_limited')
                 AND (next_run_at IS NULL OR next_run_at <= ?)""",
            (now, series_id, now),
        )
        if not task.rowcount:
            deferred = conn.execute(
                """SELECT 1 FROM tasks
                   WHERE series_id = ?
                     AND status IN ('pending', 'rate_limited')
                     AND next_run_at > ?""",
                (series_id, now),
            ).fetchone()
            if deferred is None:
                return False
            # Accept this diagnostic snapshot exactly once, but retain both
            # the hard deadline and a durable request for the successor.
            wake_key = _pipeline_series_wake_intent_key(series_id)
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                (wake_key,),
            )
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (latch_key, fingerprint),
        )
        return True


def wake_series_group_once(series_ids: list[int], latch_key: str,
                           fingerprint: Optional[str], *, cache_guard: dict, expected_setting: tuple[str, str] | None = None) -> list[int]:
    """Atomically apply one diagnostic wake to every configured replica."""
    normalized = []
    for value in series_ids:
        if type(value) is int and value > 0 and value not in normalized:
            normalized.append(value)
    with _connect(immediate=True) as conn:
        paused = conn.execute(
            "SELECT value FROM settings WHERE key = 'worker_paused'"
        ).fetchone()
        if paused and paused["value"] == "1":
            return []
        if expected_setting is not None and not conn.execute(
                "SELECT 1 FROM settings WHERE key=? AND value=?", expected_setting).fetchone():
            return []
        if not _pipeline_cache_guard_matches(conn, cache_guard):
            return []
        if fingerprint is None:
            conn.execute("DELETE FROM settings WHERE key = ?", (latch_key,))
            return []
        previous = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (latch_key,),
        ).fetchone()
        if previous and previous["value"] == fingerprint:
            return []
        now = _now()
        woken = []
        for series_id in normalized:
            series = conn.execute(
                "SELECT * FROM task_series WHERE id = ?",
                (series_id,),
            ).fetchone()
            if not series or series["paused"] or series["ended_at"]:
                continue
            task = conn.execute(
                """UPDATE tasks SET scheduled_at = ?, next_run_at = NULL
                   WHERE series_id = ? AND status IN ('pending', 'rate_limited')
                     AND (next_run_at IS NULL OR next_run_at <= ?)""",
                (now, series_id, now),
            )
            if not task.rowcount:
                deferred = conn.execute(
                    """SELECT 1 FROM tasks
                       WHERE series_id = ?
                         AND status IN ('pending', 'rate_limited')
                         AND next_run_at > ?""",
                    (series_id, now),
                ).fetchone()
                running = conn.execute(
                    """SELECT 1 FROM tasks
                       WHERE series_id = ? AND status = 'running'""",
                    (series_id,),
                ).fetchone()
                if deferred is None and running is None:
                    # A recurring worker commits its terminal result before
                    # ``_recur_after_run`` creates the successor.  Do not let
                    # the shared diagnostic latch make this replica miss the
                    # wake permanently when the group wake lands in that
                    # narrow gap.  Cancellation is an intentional human stop,
                    # so only repair the same terminal states as
                    # ``repair_active_series_occurrences``.
                    latest = conn.execute(
                        """SELECT id, status FROM tasks WHERE series_id = ?
                           ORDER BY id DESC LIMIT 1""",
                        (series_id,),
                    ).fetchone()
                    if (latest is None
                            or latest["status"] not in ("completed", "failed")):
                        continue
                    if (latest["status"] == "completed"
                            and _pause_pipeline_series_on_repeated_blocker(
                                conn, series_id, int(latest["id"]))[
                                    "suppress_recurrence"]):
                        continue
                    if not _recreate_series_occurrence(
                            conn, series_id, series, datetime.now(timezone.utc)):
                        continue
                    woken.append(series_id)
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                    (_pipeline_series_wake_intent_key(series_id),),
                )
            woken.append(series_id)
        if woken:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (latch_key, fingerprint),
            )
        return woken


def _pipeline_stale_reselect_guard_key(series_id: int) -> str:
    return f"pipeline_stale_reselect_guard:v1:{int(series_id)}"


def prepare_series_recurrence(series_id: int, verdict: Optional[str]) -> Optional[dict]:
    """Update temporary-boost counters and return settings for the next run."""
    # BEGIN IMMEDIATE serializes the read/modify/write with a live cadence
    # reconciliation. A deferred transaction could read the old empty counter
    # and then overwrite a concurrent busy-observation reset.
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT * FROM task_series WHERE id = ?", (series_id,)).fetchone()
        if not row or row["ended_at"]:
            return None
        s = dict(row)
        stale_key = _pipeline_stale_reselect_guard_key(series_id)
        stale = (verdict or "").upper() == "УСТАРЕЛО"
        stale_reselect_immediate = False
        if stale:
            prior = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (stale_key,)
            ).fetchone()
            if prior is None:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, '1')",
                    (stale_key,),
                )
                stale_reselect_immediate = True
        else:
            conn.execute("DELETE FROM settings WHERE key = ?", (stale_key,))
        now = datetime.now(timezone.utc)
        until = _parse_dt(s["temporary_until"])
        expired = bool(until and until <= now)
        empty_count = s["temporary_empty_count"] or 0
        if s["temporary_recurrence"]:
            empty_count = empty_count + 1 if (verdict or "").upper() == "ПУСТО" else 0
        reached = bool(s["temporary_empty_limit"] and
                       empty_count >= s["temporary_empty_limit"])
        if expired or reached:
            conn.execute(
                """UPDATE task_series SET temporary_recurrence = NULL,
                   temporary_until = NULL, temporary_empty_limit = NULL,
                   temporary_empty_count = 0, updated_at = ? WHERE id = ?""",
                (_now(), series_id),
            )
            s.update(temporary_recurrence=None, temporary_until=None,
                     temporary_empty_limit=None, temporary_empty_count=0)
        else:
            conn.execute("UPDATE task_series SET temporary_empty_count = ?, updated_at = ? WHERE id = ?",
                         (empty_count, _now(), series_id))
            s["temporary_empty_count"] = empty_count
        s["effective_recurrence"] = _effective_series_recurrence(s, now)
        s["stale_reselect_immediate"] = stale_reselect_immediate
        return s


EDITABLE_FIELDS = ("provider", "model", "effort", "priority", "recurrence",
                   "scheduled_at", "working_dir")


def update_task_fields(task_id: int, fields: dict) -> bool:
    """Правка ещё не начавшейся задачи: провайдер, модель, эффорт, расписание.

    Только pending/rate_limited: у running менять провайдера поздно (процесс уже
    идёт), а у завершённой бессмысленно — следующее вхождение серии это
    отдельная строка, её и надо править.
    """
    fields = {k: v for k, v in fields.items() if k in EDITABLE_FIELDS}
    if not fields:
        return False
    explicit_reschedule = "scheduled_at" in fields
    if explicit_reschedule:
        fields["scheduled_at"] = _to_utc_iso(fields["scheduled_at"])
        # An explicit operator reschedule supersedes an automatic soft wait.
        # Without this, a task intentionally moved far into the future would
        # keep lower-priority work from reserving GitHub budget indefinitely.
        fields["budget_wait_scope"] = None
        fields["budget_wait_started_at"] = None
    if "priority" in fields:
        # Do not let a later route restoration undo the operator's explicit
        # priority choice for a temporarily promoted waiting occurrence. The
        # edit also starts a fresh fairness history for the new priority.
        fields["pipeline_priority_restore"] = None
    sets = [f"{k} = ?" for k in fields]
    values = list(fields.values())
    if "priority" in fields and not explicit_reschedule:
        sets.append(
            "budget_wait_started_at = CASE "
            "WHEN budget_wait_scope IS NOT NULL THEN ? ELSE NULL END")
        values.append(_now())
    with _connect() as conn:
        if fields.get("recurrence") and workorder_recurrence_forbidden(task_id, conn=conn):
            return False
        cur = conn.execute(
            f"UPDATE tasks SET {', '.join(sets)} "
            "WHERE id = ? AND status IN ('pending', 'rate_limited')",
            (*values, task_id),
        )
        if cur.rowcount and (explicit_reschedule or "priority" in fields):
            conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,))
        return cur.rowcount > 0


def delete_task(task_id: int) -> bool:
    with _connect() as conn:
        _retain_workorder_series_fences(conn)
        # A running provider may still own a checkout and an exact pipeline
        # target. Deletion must follow cancel + confirmed terminal cleanup;
        # otherwise removing the row would also free the reservation while the
        # old agent can still mutate that PR.
        cur = conn.execute(
            "DELETE FROM tasks WHERE id = ? AND status != 'running'",
            (task_id,),
        )
        if cur.rowcount:
            _release_task_pipeline_targets(conn, task_id)
        return cur.rowcount > 0


def get_stats() -> Stats:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) as cnt FROM tasks GROUP BY status"
        ).fetchall()
        data = {row["status"]: row["cnt"] for row in rows}
        total = sum(data.values())
        return Stats(
            pending=data.get("pending", 0),
            running=data.get("running", 0),
            completed=data.get("completed", 0),
            failed=data.get("failed", 0),
            rate_limited=data.get("rate_limited", 0),
            cancelled=data.get("cancelled", 0),
            total=total,
        )


def add_pipeline_snapshot(profile_id: str, repository: str, payload: dict,
                          captured_at: Optional[datetime] = None, *,
                          lease_guard: Optional[dict] = None) -> Optional[dict]:
    """Persist one deterministic observation of an external pipeline.

    Snapshots intentionally contain only public queue metadata (counts, issue/
    PR identifiers and timestamps), never prompts, credentials or agent output.
    """
    captured = _to_utc_iso(captured_at or datetime.now(timezone.utc))
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _connect(immediate=lease_guard is not None) as conn:
        if (lease_guard is not None
                and not _pipeline_scan_lease_guard_matches(conn, lease_guard)):
            return None
        cur = conn.execute(
            """INSERT INTO pipeline_snapshots
               (profile_id, repository, captured_at, payload_json)
               VALUES (?, ?, ?, ?)""",
            (profile_id, repository, captured, encoded),
        )
        row_id = cur.lastrowid
    return {"id": row_id, "profile_id": profile_id, "repository": repository,
            "captured_at": captured, "payload": payload}


def list_pipeline_snapshots(profile_id: str, since: Optional[datetime] = None,
                            limit: int = 1000, *, profile_hash: Optional[str] = None) -> list[dict]:
    """Return profile snapshots oldest-first for trend calculations."""
    clauses = ["profile_id = ?"]
    params: list = [profile_id]
    if since is not None:
        clauses.append("captured_at >= ?")
        params.append(_to_utc_iso(since))
    params.append(max(1, min(int(limit), 10000)))
    with _connect() as conn:
        # Dashboard history can exceed 100 MiB. Map reads on this connection
        # only, and retain only the selected profile's decoded observations.
        if profile_hash is not None:
            conn.execute("PRAGMA mmap_size=268435456")
        rows = conn.execute(
            f"""SELECT id, profile_id, repository, captured_at, payload_json
                FROM pipeline_snapshots WHERE {' AND '.join(clauses)}
                ORDER BY captured_at ASC LIMIT ?""",
            params,
        )
        result = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            # Filter after LIMIT to preserve the original trend window.
            if profile_hash is not None and (
                    not isinstance(payload, dict) or payload.get("profile_hash") != profile_hash):
                continue
            result.append({"id": row["id"], "profile_id": row["profile_id"],
                           "repository": row["repository"], "captured_at": row["captured_at"],
                           "payload": payload})
        return result


_PIPELINE_SNAPSHOT_LOOKUP_LIMIT = 64


def _first_valid_pipeline_snapshot(rows, predicate) -> Optional[tuple]:
    """Decode only a bounded SQL-prefiltered candidate set."""
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and predicate(payload):
            return row, payload
    return None


def latest_pipeline_snapshot(
        profile_id: str, profile_hash: Optional[str] = None,
        allow_legacy: bool = True) -> Optional[dict]:
    """Return the newest matching durable queue observation for one profile."""
    selected = None
    with _connect() as conn:
        select = """SELECT id, profile_id, repository, captured_at, payload_json
                    FROM pipeline_snapshots WHERE profile_id = ?"""
        order = " ORDER BY captured_at DESC, id DESC LIMIT ?"
        if profile_hash is None:
            rows = conn.execute(
                select + order,
                (profile_id, _PIPELINE_SNAPSHOT_LOOKUP_LIMIT),
            ).fetchall()
            selected = _first_valid_pipeline_snapshot(rows, lambda _payload: True)
        else:
            # add_pipeline_snapshot writes compact JSON, so SQL can discard an
            # arbitrary number of newer snapshots for other profile revisions
            # before Python decodes a small candidate set.  The bound protects
            # cache-only UI reads from corrupt/hostile rows containing a false
            # textual marker; parsed top-level equality remains authoritative.
            marker = '"profile_hash":' + json.dumps(
                profile_hash, ensure_ascii=False, separators=(",", ":"))
            rows = conn.execute(
                select + " AND instr(payload_json, ?) > 0" + order,
                (profile_id, marker, _PIPELINE_SNAPSHOT_LOOKUP_LIMIT),
            ).fetchall()
            selected = _first_valid_pipeline_snapshot(
                rows, lambda payload: payload.get("profile_hash") == profile_hash)

            if selected is None and allow_legacy:
                # Legacy snapshots predate profile_hash altogether. Query them
                # separately so thousands of known-mismatching hashed rows do
                # not re-enter the bounded Python validation path.
                rows = conn.execute(
                    select + " AND instr(payload_json, ?) = 0" + order,
                    (profile_id, '"profile_hash"',
                     _PIPELINE_SNAPSHOT_LOOKUP_LIMIT),
                ).fetchall()
                selected = _first_valid_pipeline_snapshot(
                    rows, lambda payload: "profile_hash" not in payload)
    if selected is None:
        return None
    row, payload = selected
    return {
        "id": row["id"], "profile_id": row["profile_id"],
        "repository": row["repository"], "captured_at": row["captured_at"],
        "payload": payload,
    }


def prune_pipeline_snapshots(before: datetime) -> int:
    """Bound local history; aggregated dashboard windows need no raw data forever."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM pipeline_snapshots WHERE captured_at < ?",
                           (_to_utc_iso(before),))
        return cur.rowcount


def pipeline_operational_errors(series_ids: list[int], since: datetime) -> dict:
    """Actual failed executions, separate from a model's human/unable verdict.

    A later completed execution in the same series resolves an older process
    failure. Pauses, missing PIDs and cancelled tasks are not stop evidence.
    """
    ids = sorted({int(value) for value in series_ids if value is not None})
    if not ids:
        return {"complete": True, "items": []}
    marks = ",".join("?" for _ in ids)
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT t.id, t.series_id, t.completed_at,
                       substr(CAST(t.error AS BLOB), 1, 4097) AS error_prefix,
                       length(CAST(t.error AS BLOB)) AS error_bytes
                FROM tasks AS t
                WHERE t.series_id IN ({marks}) AND t.completed_at >= ?
                  AND t.status = 'failed'
                  AND NOT EXISTS (
                    SELECT 1 FROM tasks AS newer
                    WHERE newer.series_id = t.series_id AND newer.id > t.id
                      AND newer.status = 'completed'
                      AND newer.completed_at > t.completed_at)
                ORDER BY t.id DESC LIMIT 51""",
            (*ids, _to_utc_iso(since)),
        ).fetchall()
    items = []
    for row in rows[:50]:
        original_bytes = row["error_bytes"] or 0
        truncated = original_bytes > 4096
        suffix = f"… [сокращено; подробности в задаче #{row['id']}]" if truncated else ""
        prefix = (row["error_prefix"] or b"")[:4096 - len(suffix.encode("utf-8"))]
        summary = prefix.decode("utf-8", errors="ignore") + suffix
        items.append({"task_id": row["id"], "series_id": row["series_id"],
         "category": "tool_error", "source": "task.status=failed",
         "recipient": "engineering", "transition_at": row["completed_at"],
         "summary": summary or "Ошибка выполнения; подробности в задаче",
         "summary_truncated": truncated, "summary_bytes": original_bytes,
         "summary_limit_bytes": 4096})
    return {"complete": len(rows) <= 50,
            "truncated": len(rows) > 50 or any(item["summary_truncated"] for item in items),
            "items": items}


def pipeline_run_metrics(series_ids: list[int], since: datetime) -> dict:
    """Semantic outcomes of scheduled runs belonging to one pipeline profile."""
    ids = sorted({int(value) for value in series_ids if value is not None})
    empty = {"runs": 0, "ready": 0, "empty": 0, "human": 0,
             "no_change": 0, "stale": 0, "unable": 0, "failed": 0,
             "other": 0, "safe_refusal": 0,
             "unresolved_unable": 0, "unresolved_failed": 0,
             "recovered_unable": 0, "recovered_failed": 0,
             "tokens_known_runs": 0, "input_tokens": 0,
             "output_tokens": 0, "total_tokens": 0,
             "cost_known_runs": 0, "total_cost_usd": 0.0}
    if not ids:
        return empty
    marks = ",".join("?" for _ in ids)
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT id, series_id, status, verdict, result FROM tasks
                WHERE series_id IN ({marks}) AND completed_at >= ?""",
            (*ids, _to_utc_iso(since)),
        ).fetchall()
    rows = sorted(rows, key=lambda row: row["id"])
    result = dict(empty)
    unresolved = {series_id: {"unable": 0, "failed": 0} for series_id in ids}
    for row in rows:
        result["runs"] += 1
        verdict = (row["verdict"] or "").strip().upper()
        output = row["result"] or ""
        usage = re.search(r"(?mi)^Tokens:\s*(\d+)\s+in\s*/\s*(\d+)\s+out\s*$", output)
        if usage:
            input_tokens, output_tokens = map(int, usage.groups())
            result["tokens_known_runs"] += 1
            result["input_tokens"] += input_tokens
            result["output_tokens"] += output_tokens
            result["total_tokens"] += input_tokens + output_tokens
        cost = re.search(
            r"(?mi)^Cost:\s*\$(\d+(?:\.\d+)?)\s*$", output)
        if cost:
            result["cost_known_runs"] += 1
            result["total_cost_usd"] += float(cost.group(1))
        reported_no_change = any(pattern in output.lower() for pattern in (
            "github не изменялся", "очередь оставлена без изменений",
            "ничего не влито", "изменений не выполнялось",
            "no github changes", "no changes were made", "nothing was merged",
        ))
        if row["status"] == "failed":
            result["failed"] += 1
            unresolved[int(row["series_id"])]["failed"] += 1
        elif verdict == "УЖЕ СДЕЛАНО" or (verdict == "ГОТОВО" and reported_no_change):
            result["no_change"] += 1
            unresolved[int(row["series_id"])] = {"unable": 0, "failed": 0}
        elif verdict == "ГОТОВО":
            result["ready"] += 1
            unresolved[int(row["series_id"])] = {"unable": 0, "failed": 0}
        elif verdict == "ПУСТО":
            result["empty"] += 1
            unresolved[int(row["series_id"])] = {"unable": 0, "failed": 0}
        elif verdict == "НУЖЕН ЧЕЛОВЕК":
            result["human"] += 1
            # The stage itself completed correctly even if the selected item
            # now waits for a person, so an older execution incident is over.
            unresolved[int(row["series_id"])] = {"unable": 0, "failed": 0}
        elif verdict == "УСТАРЕЛО":
            # An exact target changed before the first mutation. This is a
            # successful safety fence followed by re-election, not an error.
            result["stale"] += 1
            unresolved[int(row["series_id"])] = {"unable": 0, "failed": 0}
        elif verdict == "НЕ СМОГ":
            if _is_safe_race_refusal(output):
                # A pre-mutation owner/allowlist race: the fence worked and
                # re-election follows — neutral, not an incident (issue #37).
                result["safe_refusal"] += 1
                unresolved[int(row["series_id"])] = {"unable": 0, "failed": 0}
            else:
                result["unable"] += 1
                unresolved[int(row["series_id"])]["unable"] += 1
        else:
            result["other"] += 1
    result["unresolved_unable"] = sum(item["unable"] for item in unresolved.values())
    result["unresolved_failed"] = sum(item["failed"] for item in unresolved.values())
    result["recovered_unable"] = result["unable"] - result["unresolved_unable"]
    result["recovered_failed"] = result["failed"] - result["unresolved_failed"]
    result["total_cost_usd"] = round(result["total_cost_usd"], 6)
    return result


def pipeline_series_activity(series_ids: list[int]) -> dict[int, dict]:
    """Return the latest terminal run per series for pipeline dashboards."""
    ids = sorted({int(value) for value in series_ids if value is not None})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    with _connect() as conn:
        rows = conn.execute(
            f"""WITH latest AS (
                    SELECT series_id, MAX(id) AS id
                    FROM tasks WHERE series_id IN ({marks})
                      AND status IN ('completed', 'failed', 'cancelled')
                    GROUP BY series_id
                )
                SELECT t.id, t.series_id, t.status, t.verdict,
                       t.started_at, t.completed_at, t.result
                FROM tasks AS t
                INNER JOIN latest ON latest.id = t.id
                ORDER BY t.id DESC""",
            ids,
        ).fetchall()
    activity = {}
    for row in rows:
        series_id = int(row["series_id"])
        if series_id in activity:
            continue
        output = (row["result"] or "").split("\n--- Meta ---", 1)[0].strip()
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        outcome = next((line for line in reversed(lines)
                        if line.upper().startswith("ИТОГ:")), lines[-1] if lines else "")
        duration = None
        if row["started_at"] and row["completed_at"]:
            duration = round((_parse_dt(row["completed_at"]) -
                              _parse_dt(row["started_at"])).total_seconds())
        usage = re.search(r"(?mi)^Tokens:\s*(\d+)\s+in\s*/\s*(\d+)\s+out\s*$",
                          row["result"] or "")
        activity[series_id] = {
            "task_id": row["id"], "status": row["status"],
            "verdict": row["verdict"], "at": row["completed_at"],
            "duration_seconds": duration, "summary": outcome[:300],
            "input_tokens": int(usage.group(1)) if usage else None,
            "output_tokens": int(usage.group(2)) if usage else None,
        }
    return activity


def get_setting(key: str, default: str = None) -> Optional[str]:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def get_settings_snapshot(keys: list[str]) -> dict[str, str]:
    """Read several settings at one SQLite snapshot/linearization point."""
    unique_keys = list(dict.fromkeys(str(key) for key in keys))
    if not unique_keys:
        return {}
    marks = ",".join("?" for _ in unique_keys)
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({marks})",
            unique_keys,
        ).fetchall()
    return {str(row["key"]): str(row["value"]) for row in rows}


def set_setting(key: str, value: str):
    with _connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def has_setting_prefix(prefix: str) -> bool:
    """Return whether any setting key starts with the exact literal prefix."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM settings WHERE substr(key, 1, ?) = ? LIMIT 1",
            (len(prefix), prefix),
        ).fetchone()
    return row is not None


def settings_with_prefix(prefix: str, limit: int = 200) -> dict[str, str]:
    with _connect() as conn:
        return dict(conn.execute(
            "SELECT key,value FROM settings WHERE substr(key,1,?)=? ORDER BY key LIMIT ?",
            (len(prefix), prefix, limit)).fetchall())


def claim_codex_answer(identity: str) -> bool:
    """One explicit answer attempt across duplicate cards and bot restarts."""
    with _connect(immediate=True) as conn:
        return bool(conn.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            ("codex-app-server.answer." + identity, _now())).rowcount)


def queue_codex_question(key: str, record: dict) -> bool:
    with _connect(immediate=True) as conn:
        if not conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                            (key, _json_dump(record))).rowcount:
            previous = _json_load(conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()["value"], {})
            if previous.get("used") or previous.get("question") != record.get("question"):
                return False
            expired = previous.get("expires_at", 0) < datetime.now(timezone.utc).timestamp()
            previous["expires_at"] = record.get("expires_at", previous.get("expires_at", 0))
            conn.execute("UPDATE settings SET value=? WHERE key=?", (_json_dump(previous), key))
            if not expired or conn.execute(
                    "SELECT 1 FROM notifications WHERE kind='codex.question' AND message=? "
                    "AND sent_at IS NULL LIMIT 1", (key.rsplit(".", 1)[-1],)).fetchone():
                return False
        conn.execute(
            "INSERT INTO notifications(tg_chat_id,message,created_at,machine,pane_id,kind) "
            "VALUES(?,?,?,?,?,?)",
            (record["chat_id"], key.rsplit(".", 1)[-1], _now(), record["machine"],
             record["pane"], "codex.question"))
    return True


def finish_codex_tracking(key: str, turn_id: str, result: str, status: str,
                          notifications: list[dict]) -> bool:
    """Commit completion and its delivery outbox in the same transaction."""
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        record = _json_load(row["value"], {}) if row else {}
        if record.get("done") or record.get("turn_id") != turn_id:
            return False
        record.update(done=True, result=result, status=status)
        conn.execute("UPDATE settings SET value=? WHERE key=?", (_json_dump(record), key))
        for note in notifications:
            conn.execute(
                "INSERT INTO notifications(tg_chat_id,message,created_at,machine,pane_id,kind) "
                "VALUES(?,?,?,?,?,?)",
                (record["chat_id"], note["message"], _now(), record["machine"],
                 record["pane"], note["kind"]))
    return True


def save_codex_tracking(key: str, record: dict, legacy_source: str):
    """Switch file observation to the exact turn without retaining an old manifest."""
    slot = hashlib.sha256(_json_dump([record["pane"], record["chat_id"]]).encode()).hexdigest()
    retired = {"pane": record["pane"], "tg_chat_id": record["chat_id"], "queued": True,
               "expires_at": record["expires_at"]}
    with _connect(immediate=True) as conn:
        conn.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", [
            (key, _json_dump(record)),
            ("result-files.native." + legacy_source + "." + slot, _json_dump(retired)),
        ])


def increment_int_setting(key: str, default: int = 0) -> int:
    """Atomically increment an integer setting shared by all PP processes."""
    with _connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        try:
            current = int(row["value"]) if row else int(default)
        except (TypeError, ValueError):
            current = int(default)
        updated = current + 1
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, str(updated)),
        )
    return updated


def set_setting_if_newer_revision(
        key: str, value: str, *, revision_key: str, revision: int,
        guard_key: str, expected_guard: str,
        guard_default: Optional[str] = None,
        lease_guard: Optional[dict] = None,
        publication_revision_key: Optional[str] = None,
        companion_key: Optional[str] = None,
        companion_value: Optional[str] = None,
        pipeline_snapshot: Optional[dict] = None) -> bool:
    """Atomically publish a newer revision while a durable guard matches."""
    if (companion_key is None) != (companion_value is None):
        raise ValueError("companion_key and companion_value must be set together")
    if pipeline_snapshot is not None:
        continuation = (lease_guard or {}).get("continuation") or {}
        if not continuation or pipeline_snapshot.get("profile_id") != continuation.get("profile_id"):
            raise ValueError("atomic source snapshot requires its Native continuation fence")
    with _connect(immediate=True) as conn:
        if (lease_guard is not None
                and not _pipeline_scan_lease_guard_matches(conn, lease_guard)):
            return False
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (guard_key,)
        ).fetchone()
        actual = row["value"] if row else guard_default
        if actual != expected_guard:
            return False
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (revision_key,)
        ).fetchone()
        try:
            published_revision = int(row["value"]) if row else 0
        except (TypeError, ValueError):
            published_revision = 0
        if published_revision >= int(revision):
            return False
        if publication_revision_key is not None:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (publication_revision_key,),
            ).fetchone()
            try:
                active_revision = int(row["value"]) if row else 0
            except (TypeError, ValueError):
                active_revision = 0
            if active_revision >= int(revision):
                return False
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (revision_key, str(int(revision))),
        )
        if companion_key is not None:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (companion_key, companion_value),
            )
        if publication_revision_key is not None:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (publication_revision_key, str(int(revision))),
            )
        if pipeline_snapshot is not None:
            conn.execute(
                "INSERT INTO pipeline_snapshots(profile_id,repository,captured_at,payload_json) "
                "VALUES(?,?,?,?)",
                (pipeline_snapshot["profile_id"], pipeline_snapshot["repository"],
                 pipeline_snapshot["captured_at"], json.dumps(pipeline_snapshot["payload"],
                     ensure_ascii=False, separators=(",", ":"))),
            )
    return True


def delete_setting(key: str):
    with _connect() as conn:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))


def _valid_pipeline_scan_token(value) -> bool:
    """Return whether a lease token has the exact durable wire type."""
    return isinstance(value, str) and 1 <= len(value) <= 256


def _pipeline_scan_lease_key(scope: str) -> str:
    """Return a bounded settings key for one shared GitHub scan scope."""
    value = str(scope).strip()
    if not value:
        raise ValueError("pipeline scan lease scope must not be empty")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"pipeline_github_scan_lease:v1:{digest}"


_PIPELINE_GITHUB_BUDGET_RESERVATION_PREFIX = \
    "pipeline_github_budget_reservations:v1:"
_PIPELINE_GITHUB_BUDGET_REVISION_PREFIX = \
    "pipeline_github_budget_revision:v1:"
_PIPELINE_GITHUB_RATE_SNAPSHOT_PREFIX = "pipeline_github_rate_snapshot:v1:"
_PIPELINE_GITHUB_BUDGET_RESOURCES = ("core", "search", "graphql")


def _pipeline_github_budget_reservation_key(scope: str) -> str:
    value = str(scope).strip()
    if not value:
        raise ValueError("pipeline GitHub budget scope must not be empty")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{_PIPELINE_GITHUB_BUDGET_RESERVATION_PREFIX}{digest}"


def _pipeline_github_budget_revision_key(scope: str) -> str:
    value = str(scope).strip()
    if not value:
        raise ValueError("pipeline GitHub budget scope must not be empty")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{_PIPELINE_GITHUB_BUDGET_REVISION_PREFIX}{digest}"


def _pipeline_github_budget_revision(conn, scope: str) -> int:
    key = _pipeline_github_budget_revision_key(scope)
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return 0
    try:
        revision = int(row["value"])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "pipeline GitHub budget revision is corrupt") from exc
    if revision < 0:
        raise ValueError("pipeline GitHub budget revision is corrupt")
    return revision


def _advance_pipeline_github_budget_revision(conn, scope: str) -> int:
    revision = _pipeline_github_budget_revision(conn, scope) + 1
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (_pipeline_github_budget_revision_key(scope), str(revision)),
    )
    return revision


def _pipeline_github_rate_snapshot_key(scope: str) -> str:
    value = str(scope).strip()
    if not value:
        raise ValueError("pipeline GitHub budget scope must not be empty")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{_PIPELINE_GITHUB_RATE_SNAPSHOT_PREFIX}{digest}"


def _pipeline_budget_vector(value, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    if set(value) != set(_PIPELINE_GITHUB_BUDGET_RESOURCES):
        raise ValueError(
            f"{name} must contain exactly "
            + ", ".join(_PIPELINE_GITHUB_BUDGET_RESOURCES))
    result = {}
    for resource in _PIPELINE_GITHUB_BUDGET_RESOURCES:
        amount = value.get(resource)
        if (isinstance(amount, bool) or not isinstance(amount, int)
                or amount < 0):
            raise ValueError(f"{name}.{resource} must be a non-negative integer")
        result[resource] = amount
    return result


def _pipeline_final_source_cost(value, queue_id, route, combined_cost):
    credit = _pipeline_budget_vector(value, "final Source cost")
    if (queue_id != "merge" or route not in ("skill", "fallback_targeted", "merge_confirmation", "merge_full_confirmation")
            or not any(credit.values())
            or any(amount > combined_cost[resource] for resource, amount in credit.items())):
        raise ValueError("invalid final Source credit for execution reservation")
    return credit


def _load_pipeline_budget_reservations(conn, key: str) -> list[dict]:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return []
    try:
        payload = json.loads(row["value"])
        values = payload["reservations"]
        if (not isinstance(payload, dict) or payload.get("version") != 1
                or not isinstance(values, list)):
            raise ValueError("invalid reservation ledger envelope")
        result = []
        seen_tokens = set()
        seen_attempts = set()
        for item in values:
            if not isinstance(item, dict):
                raise ValueError("invalid reservation ledger item")
            token = item.get("token")
            task_id = item.get("task_id")
            started_at = item.get("task_started_at")
            if (not _valid_pipeline_scan_token(token)
                    or isinstance(task_id, bool) or not isinstance(task_id, int)
                    or task_id <= 0 or not isinstance(started_at, str)
                    or not started_at or not isinstance(item.get("profile_id"), str)
                    or not item.get("profile_id")
                    or not isinstance(item.get("queue_id"), str)
                    or not item.get("queue_id")
                    or not isinstance(item.get("route"), str)
                    or not item.get("route")
                    or isinstance(item.get("created_at"), bool)
                    or not isinstance(item.get("created_at"), (int, float))
                    or not math.isfinite(float(item["created_at"]))):
                raise ValueError("invalid reservation ledger item identity")
            cost = _pipeline_budget_vector(item.get("cost"), "reservation cost")
            attempt = (task_id, started_at)
            if token in seen_tokens or attempt in seen_attempts:
                raise ValueError("duplicate reservation ledger item")
            seen_tokens.add(token)
            seen_attempts.add(attempt)
            reservation = {
                "token": token, "task_id": task_id,
                "task_started_at": started_at,
                "profile_id": item["profile_id"],
                "queue_id": item["queue_id"], "route": item["route"],
                "cost": cost, "created_at": float(item["created_at"]),
            }
            if "final_source_cost" in item:
                reservation["final_source_cost"] = _pipeline_final_source_cost(
                    item["final_source_cost"], item["queue_id"], item["route"], cost)
            result.append(reservation)
        return result
    except (KeyError, OverflowError, TypeError, ValueError,
            json.JSONDecodeError) as exc:
        # Unlike a mutex lease, reservations represent quota promised to live
        # tasks. Silently discarding malformed state could admit two expensive
        # providers, so corruption is a fail-closed operator condition.
        raise ValueError("pipeline GitHub budget reservation ledger is corrupt") from exc


def _load_or_recover_pipeline_budget_reservations(
        conn, key: str, scope: str) -> tuple[list[dict], dict | None]:
    """Reclaim corrupt state only when no provider attempt can still own it."""
    try:
        return _load_pipeline_budget_reservations(conn, key), None
    except ValueError:
        running = conn.execute(
            "SELECT 1 FROM tasks WHERE status = 'running' LIMIT 1"
        ).fetchone()
        if running is not None:
            raise
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        _advance_pipeline_github_budget_revision(conn, scope)
        woken = _wake_pipeline_github_budget_waiters(conn, scope)
        return [], woken


def _active_pipeline_budget_reservations(conn, values: list[dict]) -> tuple[list[dict], bool]:
    active = []
    for item in values:
        row = conn.execute(
            "SELECT status, started_at FROM tasks WHERE id = ?",
            (item["task_id"],),
        ).fetchone()
        if (row is not None and row["status"] == "running"
                and row["started_at"] == item["task_started_at"]):
            active.append(item)
    return active, len(active) != len(values)


def _pipeline_source_refresh_state(conn, scope, task_id, profile_id, queue_id, route_costs,
                                   starvation_timeout_seconds=0, *, bounded_route=None):
    """Read an admitted running attempt without pruning any foreign ledger."""
    from .config import TASK_TIMEOUT
    from .task_identity import task_execution_fingerprint

    if type(task_id) is not int or task_id <= 0:
        raise ValueError("source refresh requires a worker task identity")
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    session = row["session_id"] or row["herdr_pane"] if row is not None else None
    if (row is None or row["status"] != "running" or not row["series_id"]
            or bounded_route is None and (not isinstance(session, str) or not session)
            or row["machine"] or row["detached"]):
        raise ValueError("source refresh requires a live local Native session")
    series = conn.execute("SELECT paused,ended_at FROM task_series WHERE id=?",
                          (row["series_id"],)).fetchone()
    controls = {r["key"]: r["value"] for r in conn.execute(
        "SELECT key,value FROM settings WHERE key IN ('worker_paused',?)",
        (f"cancel_task:{task_id}",))}
    if (series is None or series["paused"] or series["ended_at"]
            or controls.get("worker_paused", "0") != "0"
            or controls.get(f"cancel_task:{task_id}") == "1"):
        raise ValueError("source refresh attempt is paused, cancelled or ended")
    started = datetime.fromisoformat(row["started_at"])
    now = time.time()
    timeout = row["task_timeout"] if row["task_timeout"] is not None else TASK_TIMEOUT
    if (started.tzinfo is None or started.timestamp() > now
            or timeout and now >= started.timestamp() + timeout):
        raise ValueError("source refresh attempt lifetime is invalid")
    if bounded_route not in (None, "merge_confirmation", "merge_full_confirmation", "merge_receipt", "merge_ci_poll"):
        raise ValueError("unsupported Native-only continuation route")
    routes = (bounded_route,) if bounded_route else ("skill", "fallback_targeted")
    costs = {route: _pipeline_budget_vector(route_costs[route], f"continuation {route} cost")
             for route in routes}
    key = _pipeline_github_budget_reservation_key(scope)
    values = _load_pipeline_budget_reservations(
        conn, key)
    # One task attempt cannot borrow admission from a second account scope.
    for other in conn.execute("SELECT key FROM settings WHERE substr(key,1,?)=? AND key<>?",
            (len(_PIPELINE_GITHUB_BUDGET_RESERVATION_PREFIX),
             _PIPELINE_GITHUB_BUDGET_RESERVATION_PREFIX, key)):
        if any(v["task_id"] == task_id for v in _load_pipeline_budget_reservations(conn, other["key"])):
            raise ValueError("source refresh attempt owns ambiguous admission scopes")
    own = [r for r in values if r["task_id"] == task_id]
    if (len(own) != 1 or own[0]["task_started_at"] != row["started_at"]
            or own[0]["profile_id"] != profile_id or own[0]["queue_id"] != queue_id
            or own[0]["route"] not in costs):
        raise ValueError("source refresh requires its exact existing execution reservation")
    credit = own[0].get("final_source_cost")
    base_cost = costs[own[0]["route"]]
    if any(own[0]["cost"][r] != base_cost[r] + (credit[r] if credit else 0)
           for r in base_cost):
        raise ValueError("source refresh requires its exact existing execution reservation")
    active, _changed = _active_pipeline_budget_reservations(conn, values)
    guard = {"scope": scope, "task_id": task_id, "started_at": row["started_at"],
             "session_id": row["session_id"], "herdr_pane": row["herdr_pane"],
             "series_id": row["series_id"],
             "priority": row["priority"], "profile_id": profile_id, "queue_id": queue_id,
             "execution_sha256": task_execution_fingerprint(row),
             "route": own[0]["route"], "cost": dict(base_cost),
             "route_costs": costs, "token": own[0]["token"]}
    waiting = _pipeline_github_budget_waiter_summary(conn, scope,
        starvation_timeout_seconds=starvation_timeout_seconds, now=now)
    return {"guard": guard, "totals": {r: sum(v["cost"][r] for v in active)
                                        for r in _PIPELINE_GITHUB_BUDGET_RESOURCES},
            "count": len(active), "items": active, "final_source_cost": credit,
            "revision": _pipeline_github_budget_revision(conn, scope),
            "woken_waiters": {"count": 0, "min_priority": None}, "waiting_waiters": waiting}


def pipeline_source_refresh_state(scope, task_id, profile_id, queue_id, route_costs,
                                  *, starvation_timeout_seconds=0):
    """Observe existing Native admission; never reserve, release or clean it."""
    with _connect() as conn:
        conn.execute("BEGIN")
        return _pipeline_source_refresh_state(conn, scope, task_id, profile_id, queue_id, route_costs,
                                              starvation_timeout_seconds)


def _pipeline_source_refresh_guard_matches(conn, guard):
    try:
        observed = _pipeline_source_refresh_state(conn, guard["scope"], guard["task_id"],
            guard["profile_id"], guard["queue_id"], guard["route_costs"],
            bounded_route=(guard["route"] if guard["route"] in ("merge_confirmation", "merge_full_confirmation", "merge_receipt", "merge_ci_poll") else None))
        return observed["guard"] == guard
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def spend_pipeline_final_source_credit(guard, scan_lease_guard, expected_revision, expected_cost) -> bool:
    """Spend one MERGE Source credit while the bound scan holds the account lease."""
    if (not isinstance(guard, dict) or not isinstance(scan_lease_guard, dict)
            or not guard.get("scope") or scan_lease_guard.get("continuation") != guard
            or scan_lease_guard.get("scope") != guard["scope"]
            or type(expected_revision) is not int or expected_revision < 0):
        return False
    credit = _pipeline_budget_vector(expected_cost, "expected final Source cost")
    scope = guard["scope"]
    with _connect(immediate=True) as conn:
        if (not _pipeline_scan_lease_guard_matches(conn, scan_lease_guard)
                or _pipeline_github_budget_revision(conn, scope) != expected_revision):
            return False
        key = _pipeline_github_budget_reservation_key(scope)
        values = _load_pipeline_budget_reservations(conn, key)
        for item in values:
            if item["token"] == guard["token"] and item.get("final_source_cost") == credit:
                item["cost"] = dict(guard["cost"])
                del item["final_source_cost"]
                _write_pipeline_budget_reservations(conn, key, values)
                _advance_pipeline_github_budget_revision(conn, scope)
                return True
        return False


def _write_pipeline_budget_reservations(conn, key: str, values: list[dict]) -> None:
    if not values:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        return
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (key, json.dumps(
            {"version": 1, "reservations": values},
            ensure_ascii=False, separators=(",", ":"))),
    )


def _pipeline_budget_starvation_timeout(value: int) -> int:
    if (isinstance(value, bool) or not isinstance(value, int)
            or not 0 <= value <= 86400):
        raise ValueError(
            "pipeline budget starvation timeout must be 0..86400 seconds")
    return value


def _pipeline_github_budget_waiter_summary(
        conn, scope: str, *, starvation_timeout_seconds: int = 0,
        now: Optional[float] = None) -> dict:
    starvation_timeout_seconds = _pipeline_budget_starvation_timeout(
        starvation_timeout_seconds)
    row = conn.execute(
        """SELECT COUNT(*) AS count, MIN(priority) AS min_priority
           FROM tasks
           WHERE budget_wait_scope = ? AND (
                 status = 'running' OR (
                   status = 'pending'
                   AND (series_id IS NULL OR EXISTS (
                     SELECT 1 FROM task_series s WHERE s.id = tasks.series_id
                       AND s.paused = 0 AND s.ended_at IS NULL))))""",
        (scope,),
    ).fetchone()
    fairness_waiter = None
    if starvation_timeout_seconds:
        oldest = conn.execute(
            """SELECT id, priority, budget_wait_started_at
               FROM tasks
               WHERE budget_wait_scope = ?
                 AND budget_wait_started_at IS NOT NULL
                 AND (status = 'running' OR (
                   status = 'pending'
                   AND (series_id IS NULL OR EXISTS (
                     SELECT 1 FROM task_series s WHERE s.id = tasks.series_id
                       AND s.paused = 0 AND s.ended_at IS NULL))))
               ORDER BY budget_wait_started_at ASC, priority ASC, id ASC
               LIMIT 1""",
            (scope,),
        ).fetchone()
        if oldest is not None:
            try:
                wait_started = datetime.fromisoformat(
                    oldest["budget_wait_started_at"])
                if wait_started.tzinfo is None:
                    raise ValueError("missing timezone")
                wait_started = wait_started.astimezone(timezone.utc)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "pipeline budget waiter timestamp is invalid") from exc
            current = (time.time() if now is None else float(now))
            if not math.isfinite(current):
                raise ValueError("pipeline budget fairness time must be finite")
            eligible_at = wait_started.timestamp() + starvation_timeout_seconds
            if current >= eligible_at:
                fairness_waiter = {
                    "task_id": int(oldest["id"]),
                    "priority": int(oldest["priority"]),
                    "wait_started_at": wait_started.isoformat(),
                    "eligible_at": datetime.fromtimestamp(
                        eligible_at, timezone.utc).isoformat(),
                    "wait_seconds": max(
                        0, int(current - wait_started.timestamp())),
                }
    return {
        "count": int(row["count"] or 0) if row is not None else 0,
        "min_priority": row["min_priority"] if row is not None else None,
        "fairness_waiter": fairness_waiter,
    }


def _wake_pipeline_github_budget_waiters(conn, scope: str) -> dict:
    """Wake soft waits while preserving their priority handoff marker."""
    summary = _pipeline_github_budget_waiter_summary(conn, scope)
    cur = conn.execute(
        """UPDATE tasks
           SET scheduled_at = ?, next_run_at = NULL
           WHERE status = 'pending' AND budget_wait_scope = ?""",
        (_now(), scope),
    )
    return {
        "count": cur.rowcount,
        "min_priority": summary["min_priority"],
    }


def arm_pipeline_github_budget_waiter(
        scope: str, *, task_id: int, task_started_at,
        expected_revision: int | None = None,
        yield_aged_baton_seconds: int = 0,
        now: Optional[float] = None) -> dict:
    """Persist a priority handoff before releasing the admission scan lease.

    New reservations are serialized by that lease, while reservation release
    is intentionally independent. Recording the exact running attempt before
    the lease is released closes both release-before-defer and
    release-before-lower-admission windows. The marker survives wake and claim;
    it is cleared only by successful reservation, terminal settlement, a
    different defer reason, or an explicit operator reschedule.
    """
    if not isinstance(scope, str) or not scope.strip() or len(scope) > 256:
        raise ValueError("pipeline GitHub budget scope must contain 1..256 characters")
    if (expected_revision is not None
            and (isinstance(expected_revision, bool)
                 or not isinstance(expected_revision, int)
                 or expected_revision < 0)):
        raise ValueError(
            "expected pipeline budget revision must be a non-negative integer")
    attempt = _attempt_iso(task_started_at)
    if attempt is None:
        raise ValueError("running task attempt is required for budget waiter")
    current = time.time() if now is None else float(now)
    if not math.isfinite(current):
        raise ValueError("pipeline budget waiter time must be finite")
    wait_started_at = datetime.fromtimestamp(current, timezone.utc).isoformat()
    yield_aged_baton_seconds = _pipeline_budget_starvation_timeout(yield_aged_baton_seconds)
    with _connect(immediate=True) as conn:
        revision = _pipeline_github_budget_revision(conn, scope)
        previous = conn.execute(
            "SELECT budget_wait_scope, budget_wait_started_at FROM tasks "
            "WHERE id=? AND status='running' AND started_at=?", (task_id, attempt)).fetchone()
        yielded = False
        if (yield_aged_baton_seconds and previous is not None
                and previous["budget_wait_scope"] == scope
                and previous["budget_wait_started_at"]):
            started = datetime.fromisoformat(previous["budget_wait_started_at"])
            if started.tzinfo is None:
                raise ValueError("pipeline budget waiter timestamp is invalid")
            yielded = current - started.timestamp() >= yield_aged_baton_seconds
        cur = conn.execute(
            """UPDATE tasks
               SET budget_wait_started_at = CASE
                     WHEN budget_wait_scope = ?
                       AND budget_wait_started_at IS NOT NULL
                       AND ? = 0
                     THEN budget_wait_started_at
                     ELSE ?
                   END,
                   budget_wait_scope = ?
               WHERE id = ? AND status = 'running' AND started_at = ?""",
            (scope, int(yielded), wait_started_at, scope, task_id, attempt),
        )
        return {
            "armed": cur.rowcount > 0,
            **({"fairness_yielded": True} if yielded and cur.rowcount > 0 else {}),
            "revision": revision,
            "revision_changed": (
                expected_revision is not None
                and revision != expected_revision),
        }


def clear_pipeline_github_budget_waiter(
        *, task_id: int, task_started_at) -> bool:
    """Clear one successful attempt's handoff without touching a successor."""
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        raise ValueError("running task id is required for budget waiter clear")
    attempt = _attempt_iso(task_started_at)
    if attempt is None:
        raise ValueError("running task attempt is required for budget waiter clear")
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE tasks
               SET budget_wait_scope = NULL, budget_wait_started_at = NULL
               WHERE id = ? AND status = 'running' AND started_at = ?""",
            (task_id, attempt),
        )
        return cur.rowcount > 0


def pipeline_github_budget_reservations(
        scope: str, *, starvation_timeout_seconds: int = 0,
        now: Optional[float] = None) -> dict:
    """Return live, task-fenced reservations and prune completed attempts."""
    key = _pipeline_github_budget_reservation_key(scope)
    with _connect(immediate=True) as conn:
        values, recovered = _load_or_recover_pipeline_budget_reservations(
            conn, key, scope)
        active, changed = _active_pipeline_budget_reservations(conn, values)
        revision = _pipeline_github_budget_revision(conn, scope)
        woken = recovered or {"count": 0, "min_priority": None}
        if changed:
            _write_pipeline_budget_reservations(conn, key, active)
            revision = _advance_pipeline_github_budget_revision(conn, scope)
            stale_woken = _wake_pipeline_github_budget_waiters(conn, scope)
            priorities = [
                value for value in (
                    woken.get("min_priority"),
                    stale_woken.get("min_priority"))
                if type(value) is int
            ]
            woken = {
                "count": int(woken.get("count") or 0)
                         + int(stale_woken.get("count") or 0),
                "min_priority": min(priorities) if priorities else None,
            }
        totals = {resource: 0 for resource in _PIPELINE_GITHUB_BUDGET_RESOURCES}
        for item in active:
            for resource in totals:
                totals[resource] += item["cost"][resource]
        waiting = _pipeline_github_budget_waiter_summary(
            conn, scope,
            starvation_timeout_seconds=starvation_timeout_seconds,
            now=now)
        fairness_waiter = waiting.pop("fairness_waiter", None)
        result = {"count": len(active), "totals": totals, "items": active,
                  "revision": revision, "woken_waiters": woken,
                  "waiting_waiters": waiting}
        if fairness_waiter is not None:
            result["fairness_waiter"] = fairness_waiter
        return result


def record_pipeline_github_rate_snapshot(
        scope: str, limits: dict, *, observed_at: Optional[float] = None,
        scan_lease_guard: Optional[dict] = None) -> bool:
    """Persist a quota-free UI snapshot while the caller owns scan ordering."""
    key = _pipeline_github_rate_snapshot_key(scope)
    sanitized = {}
    for resource in _PIPELINE_GITHUB_BUDGET_RESOURCES:
        item = limits.get(resource) if isinstance(limits, dict) else None
        if not isinstance(item, dict):
            raise ValueError(f"invalid GitHub {resource} rate limit")
        values = {}
        for name in ("limit", "used", "remaining", "reset"):
            value = item.get(name)
            if type(value) is not int or value < 0:
                raise ValueError(f"invalid GitHub {resource}.{name}")
            values[name] = value
        reset_at = item.get("reset_at")
        if reset_at is not None and not isinstance(reset_at, str):
            raise ValueError(f"invalid GitHub {resource}.reset_at")
        values["reset_at"] = reset_at
        sanitized[resource] = values
    timestamp = time.time() if observed_at is None else float(observed_at)
    if not math.isfinite(timestamp):
        raise ValueError("GitHub rate snapshot time must be finite")
    payload = {"version": 1, "observed_at": timestamp, "limits": sanitized}
    with _connect(immediate=True) as conn:
        if (scan_lease_guard is not None
                and not _pipeline_scan_lease_guard_matches(
                    conn, scan_lease_guard)):
            return False
        existing = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        if existing is not None:
            try:
                previous = json.loads(existing["value"])
                previous_at = float(previous["observed_at"])
            except (KeyError, OverflowError, TypeError, ValueError,
                    json.JSONDecodeError):
                previous_at = -1
            if previous_at > timestamp:
                return True
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, json.dumps(payload, ensure_ascii=False,
                             separators=(",", ":"))),
        )
        return True


def get_pipeline_github_rate_snapshot(scope: str) -> Optional[dict]:
    """Return the last locally observed GitHub limits without network I/O."""
    with _connect() as conn:
        return _read_pipeline_github_rate_snapshot(conn, scope)


def _read_pipeline_github_rate_snapshot(conn, scope: str) -> Optional[dict]:
    key = _pipeline_github_rate_snapshot_key(scope)
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["value"])
        if (not isinstance(payload, dict) or payload.get("version") != 1
                or not math.isfinite(float(payload["observed_at"]))):
            raise ValueError("invalid GitHub rate snapshot")
        # Reuse the strict writer validation without touching SQLite.
        limits = payload["limits"]
        for resource in _PIPELINE_GITHUB_BUDGET_RESOURCES:
            item = limits[resource]
            if (not isinstance(item, dict)
                    or any(type(item.get(name)) is not int
                           or item[name] < 0
                           for name in ("limit", "used", "remaining", "reset"))
                    or (item.get("reset_at") is not None
                        and not isinstance(item.get("reset_at"), str))):
                raise ValueError("invalid GitHub rate snapshot")
        if set(limits) != set(_PIPELINE_GITHUB_BUDGET_RESOURCES):
            raise ValueError("invalid GitHub rate snapshot")
        return {"observed_at": float(payload["observed_at"]),
                "limits": limits}
    except (KeyError, OverflowError, TypeError, ValueError,
            json.JSONDecodeError) as exc:
        raise ValueError("pipeline GitHub rate snapshot is corrupt") from exc


def reserve_pipeline_github_budget(
        scope: str, *, token: str, task_id: int, task_started_at: str,
        profile_id: str, queue_id: str, route: str, cost: dict,
        limits: dict, minimum_remaining: dict,
        starvation_timeout_seconds: int = 0,
        now: Optional[float] = None,
        scan_lease_guard: Optional[dict] = None,
        expected_revision: Optional[int] = None,
        final_source_cost: Optional[dict] = None) -> dict:
    """Atomically reserve quota for one exact running task attempt."""
    key = _pipeline_github_budget_reservation_key(scope)
    if not _valid_pipeline_scan_token(token):
        raise ValueError("pipeline budget token must contain 1..256 characters")
    if isinstance(task_started_at, datetime):
        task_started_at = _to_utc_iso(task_started_at)
    if (isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0
            or not isinstance(task_started_at, str) or not task_started_at
            or not isinstance(profile_id, str) or not profile_id
            or not isinstance(queue_id, str) or not queue_id
            or not isinstance(route, str) or not route):
        raise ValueError("invalid pipeline budget reservation identity")
    if (expected_revision is not None
            and (isinstance(expected_revision, bool)
                 or not isinstance(expected_revision, int)
                 or expected_revision < 0)):
        raise ValueError(
            "expected pipeline budget revision must be a non-negative integer")
    requested = _pipeline_budget_vector(cost, "cost")
    if final_source_cost is not None:
        final_source_cost = _pipeline_final_source_cost(final_source_cost, queue_id, route, requested)
    floor = _pipeline_budget_vector(minimum_remaining, "minimum_remaining")
    starvation_timeout_seconds = _pipeline_budget_starvation_timeout(
        starvation_timeout_seconds)
    reported = {}
    resets = {}
    for resource in _PIPELINE_GITHUB_BUDGET_RESOURCES:
        item = limits.get(resource) if isinstance(limits, dict) else None
        try:
            raw_remaining = item["remaining"]
            raw_reset = item["reset"]
            if (isinstance(raw_remaining, bool) or isinstance(raw_reset, bool)
                    or isinstance(raw_remaining, float)
                    and not raw_remaining.is_integer()
                    or isinstance(raw_reset, float) and not raw_reset.is_integer()):
                raise ValueError("non-integral GitHub rate limit")
            remaining = int(raw_remaining)
            reset = int(raw_reset)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"invalid GitHub {resource} rate limit") from exc
        if remaining < 0 or reset <= 0:
            raise ValueError(f"invalid GitHub {resource} rate limit")
        reported[resource] = remaining
        resets[resource] = reset
    created_at = time.time() if now is None else float(now)
    if not math.isfinite(created_at):
        raise ValueError("pipeline budget reservation time must be finite")

    with _connect(immediate=True) as conn:
        if (scan_lease_guard is not None
                and not _pipeline_scan_lease_guard_matches(
                    conn, scan_lease_guard)):
            return {"allowed": False, "state": "scan_lease_lost",
                    "reason": "GitHub scan lease changed before budget reservation"}
        task = conn.execute(
            "SELECT status, started_at, priority FROM tasks WHERE id = ?",
            (task_id,)
        ).fetchone()
        if (task is None or task["status"] != "running"
                or task["started_at"] != task_started_at):
            return {"allowed": False, "state": "task_fence_lost",
                    "reason": "running task attempt changed before budget reservation"}
        values, recovered = _load_or_recover_pipeline_budget_reservations(
            conn, key, scope)
        active, changed = _active_pipeline_budget_reservations(conn, values)
        revision = _pipeline_github_budget_revision(conn, scope)
        woken = recovered or {"count": 0, "min_priority": None}
        if changed:
            _write_pipeline_budget_reservations(conn, key, active)
            revision = _advance_pipeline_github_budget_revision(conn, scope)
            stale_woken = _wake_pipeline_github_budget_waiters(conn, scope)
            priorities = [
                value for value in (
                    woken.get("min_priority"),
                    stale_woken.get("min_priority"))
                if type(value) is int
            ]
            woken = {
                "count": int(woken.get("count") or 0)
                         + int(stale_woken.get("count") or 0),
                "min_priority": min(priorities) if priorities else None,
            }
        own = [item for item in active if item["token"] == token]
        if own:
            item = own[0]
            if (item["task_id"] != task_id
                    or item["task_started_at"] != task_started_at
                    or item["cost"] != requested or item["route"] != route
                    or item["queue_id"] != queue_id or item["profile_id"] != profile_id
                    or item.get("final_source_cost") != final_source_cost):
                raise ValueError("pipeline budget token was reused inconsistently")
            conn.execute(
                """UPDATE tasks
                   SET budget_wait_scope = NULL,
                       budget_wait_started_at = NULL
                   WHERE id = ? AND status = 'running' AND started_at = ?
                     AND budget_wait_scope = ?""",
                (task_id, task_started_at, scope),
            )
            return {"allowed": True, "state": "reserved",
                    "reported_remaining": reported,
                    "reserved_other": {resource: sum(
                        value["cost"][resource] for value in active
                        if value["token"] != token) for resource in reported},
                    "requested_cost": requested,
                    "minimum_remaining": floor,
                    "effective_after": {resource: reported[resource] - sum(
                        value["cost"][resource] for value in active)
                        for resource in reported},
                    "blocked_resources": [],
                    "active_reservations": len(active),
                    "revision": revision}
        if any(item["task_id"] == task_id
               and item["task_started_at"] == task_started_at for item in active):
            raise ValueError("running task attempt already owns another reservation")

        reserved = {resource: sum(
            item["cost"][resource] for item in active) for resource in reported}
        after = {resource: reported[resource] - reserved[resource] - requested[resource]
                 for resource in reported}
        if expected_revision is not None and revision != expected_revision:
            return {
                "allowed": False, "state": "ledger_changed",
                "reason": (
                    "GitHub budget reservations changed between admission "
                    "and final reservation"),
                "blocked_resources": [],
                "reported_remaining": reported, "reserved_other": reserved,
                "requested_cost": requested, "minimum_remaining": floor,
                "effective_after": after, "active_reservations": len(active),
                "revision": revision,
            }

        waiting = _pipeline_github_budget_waiter_summary(
            conn, scope,
            starvation_timeout_seconds=starvation_timeout_seconds,
            now=created_at)
        fairness_waiter = waiting.get("fairness_waiter")
        if (isinstance(fairness_waiter, dict)
                and fairness_waiter.get("task_id") != task_id):
            return {
                "allowed": False, "state": "fairness_waiter",
                "reason": (
                    "the oldest GitHub budget waiter owns the admission baton"),
                "fairness_waiter": fairness_waiter,
                "blocked_resources": [],
                "reported_remaining": reported, "reserved_other": reserved,
                "requested_cost": requested, "minimum_remaining": floor,
                "effective_after": after, "active_reservations": len(active),
                "revision": revision,
            }
        waiting_priority = waiting.get("min_priority")
        if (fairness_waiter is None
                and type(waiting_priority) is int
                and waiting_priority < int(task["priority"])):
            return {
                "allowed": False, "state": "priority_waiter",
                "reason": (
                    "a higher-priority task is waiting for this GitHub "
                    "budget reservation"),
                "blocked_resources": [],
                "reported_remaining": reported, "reserved_other": reserved,
                "requested_cost": requested, "minimum_remaining": floor,
                "effective_after": after, "active_reservations": len(active),
                "revision": revision,
            }

        # Crash recovery may discover and prune a stale owner while a lower-
        # priority task is trying to reserve. Yield once to a waiter that the
        # same transaction just woke, otherwise the lower-priority task can
        # immediately consume the released budget and recreate the inversion.
        woken_priority = woken.get("min_priority")
        if ((changed or recovered is not None)
                and type(woken_priority) is int
                and woken_priority < int(task["priority"])):
            return {
                "allowed": False, "state": "priority_waiter",
                "reason": (
                    "a higher-priority GitHub budget waiter was woken after "
                    "stale reservation recovery"),
                "blocked_resources": [],
                "reported_remaining": reported,
                "reserved_other": {resource: sum(
                    item["cost"][resource] for item in active)
                    for resource in reported},
                "requested_cost": requested, "minimum_remaining": floor,
                "effective_after": {}, "active_reservations": len(active),
                "revision": revision,
            }
        blocked = [{
            "resource": resource,
            "reported_remaining": reported[resource],
            "reserved_other": reserved[resource],
            "requested_cost": requested[resource],
            "minimum_remaining": floor[resource],
            "effective_after": after[resource],
            "reset": resets[resource],
            "blocked_by": (
                "live" if reported[resource] - requested[resource]
                < floor[resource] else "reservation"),
        } for resource in reported if after[resource] < floor[resource]]
        if blocked:
            state = ("low" if any(item["blocked_by"] == "live"
                                  for item in blocked)
                     else "budget_in_flight")
            if state == "low":
                # A waiter that cannot fit under its unchanged quota floor
                # must relinquish the baton atomically with this decision. A
                # worker crash before defer must not freeze new reservations
                # until GitHub resets.
                conn.execute(
                    """UPDATE tasks
                       SET budget_wait_scope = NULL,
                           budget_wait_started_at = NULL
                       WHERE id = ? AND status = 'running'
                         AND started_at = ? AND budget_wait_scope = ?""",
                    (task_id, task_started_at, scope),
                )
            return {"allowed": False, "state": state,
                    "blocked_resources": blocked,
                    "reported_remaining": reported, "reserved_other": reserved,
                    "requested_cost": requested, "minimum_remaining": floor,
                    "effective_after": after, "active_reservations": len(active),
                    "revision": revision}

        reservation = {
            "token": token, "task_id": task_id,
            "task_started_at": task_started_at, "profile_id": profile_id,
            "queue_id": queue_id, "route": route, "cost": requested,
            "created_at": created_at,
        }
        if final_source_cost is not None:
            reservation["final_source_cost"] = final_source_cost
        active.append(reservation)
        conn.execute("DELETE FROM pipeline_fix_source_waits WHERE task_id=?", (task_id,))
        _write_pipeline_budget_reservations(conn, key, active)
        revision = _advance_pipeline_github_budget_revision(conn, scope)
        conn.execute(
            """UPDATE tasks
               SET budget_wait_scope = NULL,
                   budget_wait_started_at = NULL
               WHERE id = ? AND status = 'running' AND started_at = ?
                 AND budget_wait_scope = ?""",
            (task_id, task_started_at, scope),
        )
        return {"allowed": True, "state": "reserved",
                "reported_remaining": reported, "reserved_other": reserved,
                "requested_cost": requested, "minimum_remaining": floor,
                "effective_after": after,
                "active_reservations": len(active),
                "revision": revision}


def release_pipeline_github_budget(
        scope: str, *, token: str, task_id: int, task_started_at: str) -> bool:
    """Release only the exact reservation owned by this task attempt."""
    key = _pipeline_github_budget_reservation_key(scope)
    if not _valid_pipeline_scan_token(token):
        return False
    if isinstance(task_started_at, datetime):
        task_started_at = _to_utc_iso(task_started_at)
    with _connect(immediate=True) as conn:
        values, _recovered = _load_or_recover_pipeline_budget_reservations(
            conn, key, scope)
        kept = [item for item in values if not (
            item["token"] == token and item["task_id"] == task_id
            and item["task_started_at"] == task_started_at)]
        removed = len(kept) != len(values)
        active, changed = _active_pipeline_budget_reservations(conn, kept)
        if not removed and not changed:
            return False
        _write_pipeline_budget_reservations(conn, key, active)
        _advance_pipeline_github_budget_revision(conn, scope)
        _wake_pipeline_github_budget_waiters(conn, scope)
        return removed


_PIPELINE_REFRESH_STATUS_PREFIX = "pipeline_github_refresh_status:v1:"
_PIPELINE_REFRESH_REVISION_KEY = "pipeline_github_refresh_revision:v1"


def _pipeline_refresh_status_key(profile_id: str) -> str:
    """Return a bounded key for a profile's transient refresh status."""
    value = str(profile_id).strip()
    if not value:
        raise ValueError("pipeline profile id must not be empty")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{_PIPELINE_REFRESH_STATUS_PREFIX}{digest}"


def _pipeline_refresh_current_revision(conn) -> int:
    """Read the durable global event clock and recover it from status rows."""
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?",
        (_PIPELINE_REFRESH_REVISION_KEY,),
    ).fetchone()
    try:
        counter = int(row["value"]) if row is not None else 0
        if counter < 0:
            raise ValueError("negative refresh revision")
    except (TypeError, ValueError):
        counter = 0
    rows = conn.execute(
        "SELECT value FROM settings WHERE substr(key, 1, ?) = ?",
        (len(_PIPELINE_REFRESH_STATUS_PREFIX),
         _PIPELINE_REFRESH_STATUS_PREFIX),
    ).fetchall()
    for status_row in rows:
        try:
            payload = json.loads(status_row["value"])
            revision = payload["revision"]
            if (not isinstance(payload, dict)
                    or payload.get("version") != 1
                    or isinstance(revision, bool)
                    or not isinstance(revision, int)
                    or revision <= 0):
                continue
            counter = max(counter, revision)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
    return counter


def _next_pipeline_refresh_revision(conn) -> int:
    """Allocate one globally monotonic status revision in this transaction."""
    revision = _pipeline_refresh_current_revision(conn) + 1
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (_PIPELINE_REFRESH_REVISION_KEY, str(revision)),
    )
    return revision


def _write_pipeline_refresh_status(
        conn, key: str, repository: str, status: Optional[dict],
        revision: int, *, checker_failure_profile_hash: Optional[str] = None) -> bool:
    """Publish one already-allocated event if it is newer for this profile."""
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    existing_revision = 0
    checker_failures = None
    if row is not None:
        try:
            existing = json.loads(row["value"])
            existing_revision = existing["revision"]
            checker_failures = existing.get("source_checker_failure_revisions")
            if (not isinstance(existing, dict)
                    or existing.get("version") != 1
                    or isinstance(existing_revision, bool)
                    or not isinstance(existing_revision, int)
                    or existing_revision <= 0):
                raise ValueError("invalid refresh status payload")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            existing_revision = 0
    if existing_revision >= revision:
        return False
    if checker_failure_profile_hash is not None:
        if checker_failures is not None and not isinstance(checker_failures,dict):
            raise ValueError("invalid causal Source checker failure watermarks")
        checker_failures = dict(checker_failures or {})
        checker_failures[checker_failure_profile_hash] = revision
    payload = {"version": 1, "repository": str(repository), "revision": revision, "status": status}
    if checker_failures is not None:
        # A later availability event or successful skill admission cannot erase
        # this causal watermark. Only a fresh complete Source can acknowledge it.
        payload["source_checker_failure_revisions"] = checker_failures
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (key, json.dumps(payload, ensure_ascii=False, separators=(",", ":"))),
    )
    return True


def _pipeline_scan_lease_guard_matches(conn, guard: dict) -> bool:
    """Fence a write against the exact live owner inside its transaction."""
    try:
        key = _pipeline_scan_lease_key(str(guard["scope"]))
        token = guard["token"]
    except (KeyError, TypeError, ValueError):
        return False
    if not _valid_pipeline_scan_token(token):
        return False
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return False
    try:
        payload = json.loads(row["value"])
        if not isinstance(payload, dict):
            raise ValueError("invalid lease payload")
        expires_at = float(payload["expires_at"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return False
    owned = (
        isinstance(payload, dict)
        and payload.get("version") == 1
        and _valid_pipeline_scan_token(payload.get("token"))
        and payload.get("token") == token
        and math.isfinite(expires_at)
        and expires_at > time.time()
    )
    if owned and guard.get("continuation") is not None:
        return _pipeline_source_refresh_guard_matches(conn, guard["continuation"])
    return owned


def acquire_pipeline_scan_lease(
        scope: str, token: str, ttl_seconds: float, *,
        now: Optional[float] = None) -> dict:
    """Atomically acquire a renewable cross-process GitHub scan lease.

    The lease lives in the existing SQLite settings table, so the API server,
    worker, bot and any additional PromptPilot processes sharing ``DB_PATH``
    serialize expensive GitHub observations. A crashed owner is recoverable
    after ``expires_at``; atomically committed malformed state is reclaimable.
    """
    key = _pipeline_scan_lease_key(scope)
    owner = token
    ttl = float(ttl_seconds)
    current = time.time() if now is None else float(now)
    if not _valid_pipeline_scan_token(owner):
        raise ValueError("pipeline scan lease token must contain 1..256 characters")
    if not math.isfinite(current):
        raise ValueError("pipeline scan lease time must be finite")
    if not math.isfinite(ttl) or not 0 < ttl <= 86400:
        raise ValueError("pipeline scan lease ttl must be between 0 and 86400 seconds")

    with _connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        if row is not None:
            try:
                existing = json.loads(row["value"])
                if existing.get("version") != 1:
                    raise ValueError("unsupported lease payload")
                existing_token = existing["token"]
                existing_expires = float(existing["expires_at"])
                if (not _valid_pipeline_scan_token(existing_token)
                        or not math.isfinite(existing_expires)
                        or not existing_expires > 0
                        or existing_expires > current + 86400):
                    raise ValueError("invalid lease payload")
            except (AttributeError, KeyError, TypeError, ValueError,
                    json.JSONDecodeError):
                # SQLite commits the value atomically, so malformed JSON cannot
                # be a partially written live lease. Reclaim it under this same
                # BEGIN IMMEDIATE transaction instead of deadlocking forever.
                existing_token = ""
                existing_expires = 0
            if existing_token != owner and existing_expires > current:
                status_revision = _next_pipeline_refresh_revision(conn)
                return {
                    "acquired": False, "expires_at": existing_expires,
                    "state": "busy", "status_revision": status_revision,
                }

        expires_at = current + ttl
        status_revision = _next_pipeline_refresh_revision(conn)
        payload = json.dumps(
            {"version": 1, "token": owner, "expires_at": expires_at},
            separators=(",", ":"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, payload),
        )
    return {
        "acquired": True, "expires_at": expires_at, "state": "owned",
        "status_revision": status_revision,
    }


def renew_pipeline_scan_lease(
        scope: str, token: str, ttl_seconds: float, *,
        now: Optional[float] = None) -> Optional[float]:
    """Extend a scan lease iff ``token`` still owns it."""
    key = _pipeline_scan_lease_key(scope)
    owner = token
    ttl = float(ttl_seconds)
    current = time.time() if now is None else float(now)
    if (not _valid_pipeline_scan_token(owner) or not math.isfinite(current)
            or not math.isfinite(ttl)
            or not 0 < ttl <= 86400):
        return None
    with _connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["value"])
            if not isinstance(payload, dict):
                raise ValueError("invalid lease payload")
            existing_expires = float(payload["expires_at"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        if (payload.get("version") != 1
                or not _valid_pipeline_scan_token(payload.get("token"))
                or payload.get("token") != owner
                or not math.isfinite(existing_expires)
                or existing_expires <= current):
            return None
        expires_at = current + ttl
        conn.execute(
            "UPDATE settings SET value = ? WHERE key = ?",
            (json.dumps(
                {"version": 1, "token": owner, "expires_at": expires_at},
                separators=(",", ":")), key),
        )
    return expires_at


def release_pipeline_scan_lease(
        scope: str, token: str, *,
        refresh_status: Optional[dict] = None,
        checker_failure_guard: Optional[dict] = None) -> bool:
    """Release a lease and optionally publish final refresh status atomically."""
    key = _pipeline_scan_lease_key(scope)
    owner = token
    if not _valid_pipeline_scan_token(owner):
        return False
    status_key = None
    status_repository = None
    final_status = None
    if refresh_status is not None:
        if not isinstance(refresh_status, dict):
            return False
        try:
            status_key = _pipeline_refresh_status_key(
                refresh_status["profile_id"])
            status_repository = str(refresh_status["repository"])
            final_status = refresh_status["status"]
        except (KeyError, TypeError, ValueError):
            return False
        if final_status is not None and not isinstance(final_status, dict):
            return False
    with _connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return False
        try:
            payload = json.loads(row["value"])
            if not isinstance(payload, dict):
                raise ValueError("invalid lease payload")
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if (payload.get("version") != 1
                or not _valid_pipeline_scan_token(payload.get("token"))
                or payload.get("token") != owner):
            return False
        if status_key is not None:
            # Final status and lease deletion share one SQLite linearization
            # point. Its revision is newer than every busy observation that
            # completed while this owner held the lease; a successor can only
            # allocate a later revision after this transaction commits.
            revision = _next_pipeline_refresh_revision(conn)
            failure_hash = ((final_status or {}).get("github_budget") or {}).get("source_checker_failure_profile_hash")
            if failure_hash is not None:
                if (not isinstance(failure_hash, str) or re.fullmatch(r"[0-9a-f]{64}", failure_hash) is None
                        or (final_status or {}).get("refresh_blocked") != "checker_failed"
                        or not isinstance(checker_failure_guard, dict)
                        or checker_failure_guard.get("scope") != scope
                        or checker_failure_guard.get("token") != owner
                        or (isinstance(checker_failure_guard.get("continuation"),dict)
                            and checker_failure_guard["continuation"].get("profile_id") != refresh_status["profile_id"])
                        or not _pipeline_scan_lease_guard_matches(conn, checker_failure_guard)):
                    failure_hash = None
            _write_pipeline_refresh_status(
                conn, status_key, status_repository, final_status, revision,
                checker_failure_profile_hash=failure_hash)
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
    return True


def publish_pipeline_refresh_status(
        profile_id: str, repository: str, status: Optional[dict], *,
        revision: Optional[int] = None,
        lease_guard: Optional[dict] = None) -> bool:
    """Publish a blocked event or clear tombstone on the global SQLite clock."""
    key = _pipeline_refresh_status_key(profile_id)
    if status is not None and not isinstance(status, dict):
        raise ValueError("pipeline refresh status must be an object or null")
    if (revision is not None
            and (isinstance(revision, bool) or not isinstance(revision, int)
                 or revision <= 0)):
        raise ValueError("pipeline refresh status revision must be positive")
    with _connect(immediate=True) as conn:
        if (lease_guard is not None
                and not _pipeline_scan_lease_guard_matches(conn, lease_guard)):
            return False
        if revision is None:
            event_revision = _next_pipeline_refresh_revision(conn)
        else:
            # Caller revisions come only from acquire_pipeline_scan_lease().
            # Reject a fabricated/unallocated future value that could poison
            # the durable ordering. An allocated observation that is no longer
            # the global tip is already superseded, even if its per-profile
            # row has not yet been written by the newer contender/owner.
            current_revision = _pipeline_refresh_current_revision(conn)
            if revision > current_revision:
                raise ValueError("pipeline refresh status revision was not allocated")
            if revision < current_revision:
                return False
            event_revision = revision
        return _write_pipeline_refresh_status(
            conn, key, repository, status, event_revision)


def get_pipeline_refresh_status(profile_id: str, *, strict: bool = False) -> Optional[dict]:
    """Read one validated status event, including a clear tombstone."""
    raw = get_setting(_pipeline_refresh_status_key(profile_id))
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
        revision = payload["revision"]
        status = payload["status"]
        if (not isinstance(payload, dict) or payload.get("version") != 1
                or isinstance(revision, bool) or not isinstance(revision, int)
                or revision <= 0
                or status is not None and not isinstance(status, dict)):
            raise ValueError("invalid refresh status payload")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        if strict:
            raise ValueError("invalid durable pipeline refresh status")
        return None
    return payload


def touch_worker_heartbeat(pid: int, now: Optional[datetime] = None):
    """Publish a portable worker liveness signal for the server and dashboards."""
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = {"pid": int(pid), "heartbeat_at": stamp.isoformat(), "stopped": False,
               "execution_policies": ["internal_codex_v1"]}
    set_setting("worker_runtime", json.dumps(payload, separators=(",", ":")))


def mark_worker_stopped(pid: int, now: Optional[datetime] = None):
    """Make a graceful worker stop visible immediately instead of after TTL."""
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = {"pid": int(pid), "heartbeat_at": stamp.isoformat(), "stopped": True}
    set_setting("worker_runtime", json.dumps(payload, separators=(",", ":")))


def worker_runtime_status(now: Optional[datetime] = None,
                          stale_after_seconds: int = 30) -> dict:
    """Return heartbeat age without relying on platform-specific process APIs."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    raw = get_setting("worker_runtime")
    if not raw:
        return {
            "state": "offline", "heartbeat_at": None, "age_seconds": None,
            "pid": None, "paused": is_paused(),
        }
    try:
        payload = json.loads(raw)
        heartbeat = _parse_dt(payload.get("heartbeat_at"))
        age = max(0, round((current - heartbeat).total_seconds())) if heartbeat else None
        online = not payload.get("stopped") and age is not None and age <= stale_after_seconds
        return {
            "state": "online" if online else "offline",
            "heartbeat_at": heartbeat.isoformat() if heartbeat else None,
            "age_seconds": age, "pid": payload.get("pid"),
            "paused": is_paused(),
            **({"execution_policies": ["internal_codex_v1"]} if online
               and payload.get("execution_policies") == ["internal_codex_v1"] else {}),
        }
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        return {
            "state": "offline", "heartbeat_at": None, "age_seconds": None,
            "pid": None, "paused": is_paused(),
        }


def is_paused() -> bool:
    return get_setting("worker_paused", "0") == "1"


def parse_recurrence(recurrence: str, *,
                     now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse recurrence string and return next run datetime (UTC).

    Supported formats:
      "30m"          — every 30 minutes
      "6h"           — every 6 hours
      "daily@09:00"  — every day at 09:00 UTC
    """
    if not recurrence:
        return None
    s = recurrence.strip().lower()
    now = now or datetime.now(timezone.utc)
    # Nh or Nm
    m = re.fullmatch(r"(\d+)([mh])", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = timedelta(minutes=n) if unit == "m" else timedelta(hours=n)
        return now + delta
    # daily@HH:MM
    m = re.fullmatch(r"daily@(\d{1,2}):(\d{2})", s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate
    return None


def get_cost_stats() -> dict:
    """Parse Cost lines from completed task results and aggregate."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT result, provider, completed_at FROM tasks WHERE status='completed' AND result LIKE '%Cost: $%' AND completed_at IS NOT NULL"
        ).fetchall()

    now = datetime.now(timezone.utc)
    today_str = now.date().isoformat()
    week_ago = (now - timedelta(days=7)).isoformat()

    total = today = week = 0.0
    by_provider: dict = {}

    for row in rows:
        m = re.search(r"Cost: \$(\d+\.\d+)", row["result"] or "")
        if not m:
            continue
        cost = float(m.group(1))
        completed = row["completed_at"] or ""
        provider = row["provider"] or "claude"

        total += cost
        by_provider[provider] = round(by_provider.get(provider, 0.0) + cost, 6)
        if completed[:10] == today_str:
            today += cost
        if completed >= week_ago:
            week += cost

    return {"today": round(today, 6), "week": round(week, 6), "total": round(total, 6), "by_provider": by_provider}


def get_pending_notifications() -> list:
    """Return completed/failed tasks with a tg_chat_id that haven't been notified yet."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM tasks
               WHERE tg_chat_id IS NOT NULL
                 AND notified_at IS NULL
                 AND status IN ('completed', 'failed')""",
        ).fetchall()
        return [_row_to_task(r) for r in rows]


def mark_notified(task_id: int):
    with _connect() as conn:
        conn.execute(
            "UPDATE tasks SET notified_at = ? WHERE id = ?",
            (_now(), task_id),
        )


def mark_notified_with_files(task, files: list) -> bool:
    """Commit this exact completion and its file outbox entries together."""
    with _connect() as conn:
        changed = conn.execute(
            "UPDATE tasks SET notified_at=? WHERE id=? AND notified_at IS NULL "
            "AND status='completed' AND started_at IS ? AND tg_chat_id IS ? AND result IS ?",
            (_now(), task.id, _to_utc_iso(task.started_at), task.tg_chat_id, task.result),
        ).rowcount
        if not changed:
            return False
        for file in files:
            conn.execute(
                "INSERT INTO notifications(task_id,tg_chat_id,message,created_at,machine,kind) "
                "VALUES(?,?,?,?,?,?)",
                (task.id, task.tg_chat_id, file["message"], _now(), task.machine, file["kind"]),
            )
    return True


# ── 1С-доработка (epf_tools): связь задачи с проектом обработки ─────────

def create_epf_job(task_id: int, project_dir: str, original_name: str,
                   base_key: str | None, base_label: str,
                   chat_id: int | None) -> int:
    now = _now()
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO epf_jobs (task_id, project_dir, original_name,
               base_key, base_label, chat_id, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
            (task_id, project_dir, original_name, base_key, base_label,
             chat_id, now, now),
        )
        return int(cur.lastrowid)


def get_epf_job(job_id: int) -> Optional[dict]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM epf_jobs WHERE id = ?", (job_id,),
        ).fetchone()
        return dict(row) if row else None


def get_epf_job_by_task(task_id: int) -> Optional[dict]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM epf_jobs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return dict(row) if row else None


def update_epf_job(job_id: int, fields: dict):
    """Обновить поля epf_jobs (status, epf_path, error, base_key, base_label)."""
    allowed = {"status", "epf_path", "error", "base_key", "base_label"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    sets["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in sets)
    with _connect() as conn:
        conn.execute(
            f"UPDATE epf_jobs SET {cols} WHERE id = ?",
            (*sets.values(), job_id),
        )


def save_native_file_context(source_key: str, context: dict):
    slot = hashlib.sha256(_json_dump([context['pane'], context['tg_chat_id']]).encode()).hexdigest()
    set_setting('result-files.native.' + source_key + '.' + slot, _json_dump(context))


def queue_native_file_manifests(source_key: str, agents: list[dict]) -> int:
    """Observe only completions after the reply, on the same agent instance."""
    prefix = 'result-files.native.' + source_key + '.'
    current = {a.get('pane_id'): a for a in agents if isinstance(a, dict)}
    count = 0
    with _connect(immediate=True) as conn:
        rows = conn.execute('SELECT key,value FROM settings WHERE substr(key,1,?)=?',
                            (len(prefix), prefix)).fetchall()
        for row in rows:
            context = _json_load(row['value'], {})
            if context.get('expires_at', 0) < time.time():
                conn.execute('DELETE FROM settings WHERE key=?', (row['key'],))
                continue
            if context.get('queued'):
                continue
            agent = current.get(context['pane'])
            if not agent or agent.get('agent_status') != 'done':
                continue
            if any(context.get(field) and agent.get(field) != context[field]
                   for field in ('terminal_id', 'agent_session')):
                continue
            sequence = agent.get('completion_seq')
            if sequence is None:
                sequence = agent.get('state_change_seq')
            if type(sequence) is not int or sequence <= context['baseline_seq']:
                continue
            conn.execute(
                'INSERT INTO notifications(tg_chat_id,message,created_at,machine,kind) VALUES(?,?,?,?,?)',
                (context['tg_chat_id'], _json_dump(context), _now(), context['machine'], 'result.manifest'),
            )
            context['queued'] = True
            conn.execute('UPDATE settings SET value=? WHERE key=?', (_json_dump(context), row['key']))
            count += 1
    return count


def expand_file_manifest(notification_id: int, files: list[dict]) -> bool:
    """Persist fetched manifest children and acknowledge the parent atomically."""
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT * FROM notifications WHERE id=? AND sent_at IS NULL AND kind='result.manifest'",
                           (notification_id,)).fetchone()
        if not row:
            return False
        for payload in files:
            conn.execute(
                'INSERT INTO notifications(tg_chat_id,message,created_at,machine,kind) VALUES(?,?,?,?,?)',
                (row['tg_chat_id'], _json_dump(payload), _now(), row['machine'], 'result.file'),
            )
        conn.execute('UPDATE notifications SET sent_at=? WHERE id=?', (_now(), notification_id))
    return True


def queue_herdr_completions(source_key: str, completions: list[dict], chat_ids: list[int], *, machine: str = "",
                            present_panes: Optional[list[str]] = None) -> int:
    """Atomically observe completion identities and enqueue durable delivery.

    First successful observation baselines old sessions. Later observations,
    including the first after a restart, enqueue every visible new identity.
    Delivery uses the existing persistent notification outbox.
    """
    key = "herdr_watch_completion_v2:" + source_key
    queued = 0
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        state = _json_load(row["value"], {}) if row else {}
        initialized = state.get("initialized", False)
        observed = state.setdefault("observed", {})
        if present_panes is not None:
            present = set(present_panes)
            # Without an instance identity, observed absence is the only proof
            # that reusing a pane starts a new lifetime. Stable terminal/session
            # cursors survive layout moves and temporary absence.
            observed = {slot: value for slot, value in observed.items()
                        if not slot.startswith("legacy:") or slot[7:] in present}
            state["observed"] = observed
        for completion in completions:
            pane = completion["pane"]
            terminal = completion.get("terminal_id")
            session = completion.get("agent_session")
            if isinstance(terminal, str) and terminal:
                slot = "terminal:" + terminal
            elif isinstance(session, dict) and session.get("value"):
                slot = "session:" + _json_dump({field: session.get(field) for field in ("agent", "kind", "value")})
            else:
                slot = "legacy:" + pane
            identity = {"sequence": completion["sequence"]}
            if observed.get(slot) == identity:
                continue
            if initialized:
                for chat_id in chat_ids:
                    conn.execute(
                        "INSERT INTO notifications(tg_chat_id,message,created_at,pane_id,machine,kind) VALUES(?,?,?,?,?,?)",
                        (int(chat_id), completion["message"], _now(), pane, machine, "herdr.done"),
                    )
                    queued += 1
            observed[slot] = identity
        state["initialized"] = True
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, _json_dump(state)))
    return queued


def add_notification(tg_chat_id: int, message: str, task_id: int = None,
                     pane_id: str = None, machine: str = None,
                     flow_ref: str = None):
    """Queue a free-form message for the bot's notify loop (e.g. blocked agent).

    pane_id/machine let the bot attach herdr action buttons (confirm/screen/
    reply) to the delivered message instead of sending bare text; flow_ref
    attaches flow buttons: "<item>:<step>" approve/reject an approval,
    "<item>:" retry/skip/cancel an item that needs a person."""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO notifications (task_id, tg_chat_id, message, created_at, pane_id,"
            " machine, flow_ref) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, tg_chat_id, message, _now(), pane_id, machine, flow_ref),
        )


def add_prompt_log(prompt: str, pane_id: str = None, machine: str = None,
                   agent: str = None, agent_session: str = None,
                   project: str = None, source: str = None):
    """Journal a prompt sent straight into a herdr pane (outside the task
    queue). Stores the project (pane cwd) and agent_session — a pointer into
    the agent's own transcript store (~/.claude/projects for Claude Code) —
    never the reply text: duplicating transcripts here would only be a worse
    copy of what the agent already keeps."""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO prompt_log (created_at, machine, pane_id, agent,"
            " agent_session, project, prompt, source)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_now(), machine, pane_id, agent, agent_session, project, prompt, source),
        )


def list_prompt_log(project: str = None, limit: int = 50) -> list:
    """Direct-to-pane prompts, newest first; project filters by pane cwd."""
    sql = "SELECT * FROM prompt_log"
    args = []
    if project:
        sql += " WHERE project = ?"
        args.append(project)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with _connect() as conn:
        rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]


def set_task_pane(task_id: int, pane_id: str):
    """Remember the herdr pane a running task lives in — the bot's task card
    uses it for the «📺 Экран» button."""
    with _connect() as conn:
        conn.execute("UPDATE tasks SET herdr_pane = ? WHERE id = ?", (pane_id, task_id))


def get_unsent_notifications() -> list:
    """Return queued notifications not yet delivered, oldest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM notifications WHERE sent_at IS NULL ORDER BY id",
        ).fetchall()
        return [dict(r) for r in rows]


def mark_notification_sent(notification_id: int):
    with _connect() as conn:
        conn.execute(
            "UPDATE notifications SET sent_at = ? WHERE id = ?",
            (_now(), notification_id),
        )


def recover_running(keep_ids=()):
    """Reset 'running' tasks back to 'pending' (crash recovery).

    keep_ids — tasks whose agent is demonstrably still running. Without it a
    worker restart yanks the queue out from under live agents, and a second
    worker process steals the first one's work on startup.
    """
    keep = [int(i) for i in keep_ids or ()]
    sql = "UPDATE tasks SET status = 'pending', started_at = NULL WHERE status = 'running'"
    if keep:
        sql += f" AND id NOT IN ({','.join('?' * len(keep))})"
    with _connect() as conn:
        conn.execute(sql, keep)


def recover_running_attempt(task_id: int, started_at) -> bool:
    """Settle one exact orphan after its provider was proven stopped.

    A cancellation requested before the crash remains cancellation; every
    other orphan is requeued. The status change, flag consumption and exact
    reservation release share one transaction.
    """
    attempt = _attempt_iso(started_at)
    if attempt is None:
        return False
    with _connect(immediate=True) as conn:
        cancelled = conn.execute(
            "SELECT 1 FROM settings WHERE key = ?",
            (f"cancel_task:{task_id}",),
        ).fetchone() is not None
        if cancelled:
            cur = conn.execute(
                """UPDATE tasks
                   SET status = 'cancelled', completed_at = ?,
                       error = COALESCE(error, ?), note = NULL,
                       budget_wait_scope = NULL,
                       budget_wait_started_at = NULL
                   WHERE id = ? AND status = 'running' AND started_at = ?""",
                (_now(), "Отменена пользователем до перезапуска worker",
                 task_id, attempt),
            )
        else:
            cur = conn.execute(
                """UPDATE tasks SET status = 'pending', started_at = NULL
                   WHERE id = ? AND status = 'running' AND started_at = ?""",
                (task_id, attempt),
            )
        if cur.rowcount:
            _drop_cancel_flag(conn, task_id)
            _release_task_pipeline_targets(conn, task_id, attempt)
        return cur.rowcount > 0


def reset_task(task_id: int) -> bool:
    """Reset a single stuck 'running' task back to 'pending'."""
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE tasks SET status = 'pending', started_at = NULL
               WHERE id = ? AND status = 'running'
                 AND NOT EXISTS (
                     SELECT 1 FROM pipeline_target_reservations AS r
                     WHERE r.task_id = tasks.id
                 )""",
            (task_id,),
        )
        return cur.rowcount > 0


def task_has_live_pipeline_target_reservation(task_id: int) -> bool:
    """Whether reset must wait for an owned provider to stop safely."""
    with _connect() as conn:
        row = conn.execute(
            """SELECT 1 FROM pipeline_target_reservations
               WHERE task_id = ? LIMIT 1""",
            (task_id,),
        ).fetchone()
        return row is not None


def purge_old(before_days: int = 7) -> int:
    with _connect() as conn:
        _retain_workorder_series_fences(conn)
        cutoff = datetime.now(timezone.utc)
        from datetime import timedelta
        cutoff = (cutoff - timedelta(days=before_days)).isoformat()
        cur = conn.execute(
            "DELETE FROM tasks WHERE status IN ('completed', 'failed', 'cancelled') AND completed_at < ?",
            (cutoff,),
        )
        conn.execute(
            "DELETE FROM notifications WHERE sent_at IS NOT NULL AND sent_at < ?",
            (cutoff,),
        )
        return cur.rowcount


# --- Workflow orchestrator storage (W0) -----------------------------------


class WorkflowConflictError(RuntimeError):
    """Optimistic-lock or idempotency conflict in workflow storage."""


class WorkflowNotFoundError(LookupError):
    """The requested workflow aggregate does not exist."""


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _json_dump(value) -> str:
    """Canonical JSON used for hashes, equality and durable DB payloads."""
    return json.dumps(value if value is not None else {}, ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))


_JSON_MISSING = object()


def _json_load(value: Optional[str], default=_JSON_MISSING):
    if not value:
        return {} if default is _JSON_MISSING else default
    return json.loads(value)


def _row_to_workflow(row: sqlite3.Row) -> WorkflowInDB:
    data = dict(row)
    data["config"] = _json_load(data.pop("config_json"))
    for field in ("created_at", "updated_at", "completed_at"):
        data[field] = _parse_dt(data[field])
    return WorkflowInDB(**data)


def _row_to_workflow_round(row: sqlite3.Row) -> WorkflowRoundInDB:
    data = dict(row)
    data["summary"] = _json_load(data.pop("summary_json"), None)
    for field in ("started_at", "completed_at"):
        data[field] = _parse_dt(data[field])
    return WorkflowRoundInDB(**data)


def _row_to_workflow_run(row: sqlite3.Row) -> WorkflowRunInDB:
    data = dict(row)
    data["input"] = _json_load(data.pop("input_json", None), None)
    data["output"] = _json_load(data.pop("output_json"), None)
    for field in ("started_at", "completed_at"):
        data[field] = _parse_dt(data[field])
    return WorkflowRunInDB(**data)


def _row_to_workflow_finding(row: sqlite3.Row) -> WorkflowFindingInDB:
    data = dict(row)
    data["payload"] = _json_load(data.pop("payload_json"))
    return WorkflowFindingInDB(**data)


def _row_to_workflow_artifact(row: sqlite3.Row) -> WorkflowArtifactInDB:
    data = dict(row)
    data["metadata"] = _json_load(data.pop("metadata_json"))
    return WorkflowArtifactInDB(**data)


def _row_to_workflow_event(row: sqlite3.Row) -> WorkflowEventInDB:
    data = dict(row)
    data["payload"] = _json_load(data.pop("payload_json"))
    data["created_at"] = _parse_dt(data["created_at"])
    return WorkflowEventInDB(**data)


def _row_to_workflow_plan(row: sqlite3.Row) -> WorkflowPlanInDB:
    data = dict(row)
    data["output"] = _json_load(data.pop("output_json"), None)
    for field in ("created_at", "updated_at", "approved_at"):
        data[field] = _parse_dt(data[field])
    return WorkflowPlanInDB(**data)


def _row_to_workflow_stage(row: sqlite3.Row) -> WorkflowStageInDB:
    raw = dict(row)
    spec = _json_load(raw.pop("spec_json"))
    summary = _json_load(raw.pop("summary_json"), None)
    spec.update({
        "id": raw["id"],
        "workflow_id": raw["workflow_id"],
        "position": raw["position"],
        "code": raw["code"],
        "title": raw["title"],
        "objective": raw["objective"],
        "stage_type": raw["stage_type"],
        "status": raw["status"],
        "created_at": _parse_dt(raw["created_at"]),
        "started_at": _parse_dt(raw["started_at"]),
        "completed_at": _parse_dt(raw["completed_at"]),
        "summary": summary,
    })
    return WorkflowStageInDB(**spec)


def _append_workflow_event(conn: sqlite3.Connection,
                           event: WorkflowEventCreate) -> WorkflowEventInDB:
    """Insert exactly once, rejecting reuse of a key for different content."""
    payload_json = _json_dump(event.payload)
    existing = conn.execute(
        "SELECT * FROM workflow_events WHERE idempotency_key = ?",
        (event.idempotency_key,),
    ).fetchone()
    if existing:
        same = (
            existing["workflow_id"] == event.workflow_id
            and existing["round_id"] == event.round_id
            and existing["run_id"] == event.run_id
            and existing["event_type"] == event.event_type
            and existing["payload_json"] == payload_json
        )
        if not same:
            raise WorkflowConflictError(
                f"idempotency key {event.idempotency_key!r} already belongs "
                "to a different workflow event"
            )
        return _row_to_workflow_event(existing)

    cur = conn.execute(
        """INSERT INTO workflow_events
           (workflow_id, round_id, run_id, event_type, payload_json,
            idempotency_key, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (event.workflow_id, event.round_id, event.run_id, event.event_type,
         payload_json, event.idempotency_key, _now()),
    )
    row = conn.execute(
        "SELECT * FROM workflow_events WHERE seq = ?", (cur.lastrowid,)
    ).fetchone()
    return _row_to_workflow_event(row)


def append_workflow_event(event: WorkflowEventCreate) -> WorkflowEventInDB:
    """Public append-only event writer with strict idempotency semantics."""
    with _connect(immediate=True) as conn:
        if not conn.execute(
            "SELECT 1 FROM workflows WHERE id = ?", (event.workflow_id,)
        ).fetchone():
            raise WorkflowNotFoundError(event.workflow_id)
        return _append_workflow_event(conn, event)


def create_workflow(data: WorkflowCreate, workflow_id: str = None, *, conn=None) -> WorkflowInDB:
    workflow_id = workflow_id or _new_id("wf")
    now = _now()
    with (nullcontext(conn) if conn is not None else _connect(immediate=True)) as conn:
        try:
            conn.execute(
                """INSERT INTO workflows
                   (id, slug, objective, repository_path, candidate_branch,
                    status, current_round, state_version, config_json,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'draft', 0, 0, ?, ?, ?)""",
                (workflow_id, data.slug, data.objective, data.repository_path,
                 data.candidate_branch, _json_dump(data.config), now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise WorkflowConflictError(
                f"workflow id or slug already exists: {workflow_id}/{data.slug}"
            ) from exc
        _append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=workflow_id,
            event_type="workflow.created",
            idempotency_key=f"workflow.created:{workflow_id}",
            payload={
                "slug": data.slug,
                "objective": data.objective,
                "repository_path": data.repository_path,
                "candidate_branch": data.candidate_branch,
                "config": data.config,
            },
        ))
        row = conn.execute(
            "SELECT * FROM workflows WHERE id = ?", (workflow_id,)
        ).fetchone()
        return _row_to_workflow(row)


def abort_draft_workflow(workflow_id: str) -> bool:
    """Компенсация неатомарного создания миссии с готовым планом.

    Отменяет ТОЛЬКО draft-миссию: терминальный cancelled + slug вида
    «aborted-<slug>-<id>», освобождая исходный slug для повторного запроса.
    Физическое удаление строки невозможно по схеме: workflow_events держит
    FK ON DELETE RESTRICT (при foreign_keys=ON), а события append-only —
    журнал целостности важнее. Планы/этапы/раунды draft-а удаляются.
    """
    with _connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT status, slug FROM workflows WHERE id = ?", (workflow_id,)
        ).fetchone()
        if not row or row["status"] != "draft":
            return False
        require_gate_idle(conn, workflow_id)
        conn.execute(
            "DELETE FROM workflow_stages WHERE workflow_id = ?", (workflow_id,))
        conn.execute(
            "DELETE FROM workflow_plans WHERE workflow_id = ?", (workflow_id,))
        conn.execute(
            "DELETE FROM workflow_rounds WHERE workflow_id = ?", (workflow_id,))
        cur = conn.execute(
            """UPDATE workflows
               SET status = 'cancelled',
                   slug = 'aborted-' || substr(slug, 1, 40) || '-' || substr(id, 4, 8),
                   updated_at = ?
               WHERE id = ? AND status = 'draft'""",
            (_now(), workflow_id))
        return cur.rowcount > 0


def get_workflow(workflow_id: str, *, conn=None) -> Optional[WorkflowInDB]:
    def _query(c):
        row = c.execute(
            "SELECT * FROM workflows WHERE id = ?", (workflow_id,)
        ).fetchone()
        return _row_to_workflow(row) if row else None

    if conn is not None:
        return _query(conn)
    with _connect() as c:
        return _query(c)


def get_workflow_by_ref(reference: str) -> Optional[WorkflowInDB]:
    """Resolve a workflow by its opaque id or human-friendly unique slug."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM workflows WHERE id = ?",
            (reference,),
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT * FROM workflows WHERE slug = ?", (reference,)
            ).fetchone()
        return _row_to_workflow(row) if row else None


def list_workflows(status: str = None, limit: int = 50,
                   offset: int = 0) -> list[WorkflowInDB]:
    with _connect() as conn:
        if status:
            rows = conn.execute(
                """SELECT * FROM workflows WHERE status = ?
                   ORDER BY updated_at DESC LIMIT ? OFFSET ?""",
                (status, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM workflows ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [_row_to_workflow(row) for row in rows]


def get_workflow_plan(workflow_id: str, *, conn=None) -> Optional[WorkflowPlanInDB]:
    def _query(c):
        row = c.execute(
            "SELECT * FROM workflow_plans WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        return _row_to_workflow_plan(row) if row else None

    if conn is not None:
        return _query(conn)
    with _connect() as c:
        return _query(c)


def list_workflow_stages(workflow_id: str, *, conn=None) -> list[WorkflowStageInDB]:
    def _query(c):
        rows = c.execute(
            """SELECT * FROM workflow_stages WHERE workflow_id = ?
               ORDER BY position""",
            (workflow_id,),
        ).fetchall()
        return [_row_to_workflow_stage(row) for row in rows]

    if conn is not None:
        return _query(conn)
    with _connect() as c:
        return _query(c)


def get_workflow_stage(stage_id: str, *, conn=None) -> Optional[WorkflowStageInDB]:
    def _query(c):
        row = c.execute(
            "SELECT * FROM workflow_stages WHERE id = ?", (stage_id,)
        ).fetchone()
        return _row_to_workflow_stage(row) if row else None

    if conn is not None:
        return _query(conn)
    with _connect() as c:
        return _query(c)


def _replace_workflow_stages(conn: sqlite3.Connection, workflow_id: str,
                             stages: list[WorkflowStageSpec]) -> list[WorkflowStageInDB]:
    conn.execute("DELETE FROM workflow_stages WHERE workflow_id = ?", (workflow_id,))
    now = _now()
    for position, stage in enumerate(stages, start=1):
        stage_id = _new_id("stage")
        spec = stage.model_dump(
            mode="json", exclude={"code", "title", "objective", "stage_type"}
        )
        conn.execute(
            """INSERT INTO workflow_stages
               (id, workflow_id, position, code, title, objective, stage_type,
                status, spec_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?)""",
            (stage_id, workflow_id, position, stage.code, stage.title,
             stage.objective, stage.stage_type.value, _json_dump(spec), now),
        )
    rows = conn.execute(
        "SELECT * FROM workflow_stages WHERE workflow_id = ? ORDER BY position",
        (workflow_id,),
    ).fetchall()
    return [_row_to_workflow_stage(row) for row in rows]


def active_gate_execution(conn, workflow_id: str):
    return conn.execute(
        "SELECT * FROM workflow_gate_executions WHERE workflow_id=? "
        "AND state IN ('STARTED','SETTLED','UNKNOWN')", (workflow_id,),
    ).fetchone()


def require_gate_idle(conn, workflow_id: str):
    execution = active_gate_execution(conn, workflow_id)
    if execution:
        raise WorkflowConflictError(
            f"unresolved gate execution {execution['execution_id']} "
            f"({execution['state']}); explicit engineering recovery may be required")


def update_workflow(workflow_id: str, update: WorkflowUpdate) -> WorkflowInDB:
    changes = update.model_dump(
        exclude={"expected_version", "allow_terminal_config"}, exclude_none=True)
    if not changes:
        raise ValueError("workflow update contains no changed fields")
    if "config" in changes:
        changes["config_json"] = _json_dump(changes.pop("config"))

    allowed = {"objective", "repository_path", "candidate_branch", "config_json"}
    if not set(changes).issubset(allowed):
        raise ValueError("unsupported workflow update field")

    with _connect(immediate=True) as conn:
        current = conn.execute(
            "SELECT * FROM workflows WHERE id = ?", (workflow_id,)
        ).fetchone()
        if not current:
            raise WorkflowNotFoundError(workflow_id)
        require_gate_idle(conn, workflow_id)
        metadata_changes = set(changes) - {"config_json"}
        if current["status"] != "draft" and metadata_changes:
            raise WorkflowConflictError(
                "workflow metadata except config can only be edited while status is draft"
            )
        if current["status"] in {"completed", "failed", "cancelled"}:
            # allow_terminal_config: явная семантика правки конфига
            # терминальной миссии (только config; на выполнение не влияет)
            if not (getattr(update, "allow_terminal_config", False)
                    and set(changes) <= {"config_json"}):
                raise WorkflowConflictError(
                    "terminal workflow configuration cannot be edited "
                    "(allow_terminal_config=true разрешает правку только config)"
                )
        if current["state_version"] != update.expected_version:
            raise WorkflowConflictError(
                f"workflow version is {current['state_version']}, "
                f"expected {update.expected_version}"
            )

        if "config_json" in changes or "repository_path" in changes:
            origin = conn.execute(
                "SELECT payload_json FROM workflow_events WHERE idempotency_key=?",
                ("workflow.created:" + workflow_id,),
            ).fetchone()
            original = _json_load(origin["payload_json"]) if origin else {}
            original_guard = (original.get("config") or {}).get("workorder_guard")
            next_config = _json_load(changes.get("config_json", current["config_json"]))
            if original_guard != next_config.get("workorder_guard"):
                raise WorkflowConflictError("workorder guard must match its immutable creation origin")
            if original_guard is not None and "repository_path" in changes:
                import os
                if os.path.realpath(changes["repository_path"]) != original.get("repository_path"):
                    raise WorkflowConflictError("workorder repository is immutable")
                changes["repository_path"] = original["repository_path"]

        new_version = current["state_version"] + 1
        assignments = [f"{field} = ?" for field in changes]
        args = list(changes.values())
        assignments.extend(["state_version = ?", "updated_at = ?"])
        args.extend([new_version, _now(), workflow_id, update.expected_version])
        cur = conn.execute(
            f"UPDATE workflows SET {', '.join(assignments)} "
            "WHERE id = ? AND state_version = ?",
            args,
        )
        if cur.rowcount != 1:
            raise WorkflowConflictError("workflow changed concurrently")

        event_changes = dict(changes)
        if "config_json" in event_changes:
            event_changes["config"] = _json_load(event_changes.pop("config_json"))
        _append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=workflow_id,
            event_type="workflow.updated",
            idempotency_key=f"workflow.updated:{workflow_id}:v{new_version}",
            payload={"version": new_version, "changes": event_changes},
        ))
        row = conn.execute(
            "SELECT * FROM workflows WHERE id = ?", (workflow_id,)
        ).fetchone()
        return _row_to_workflow(row)


def create_workflow_round(data: WorkflowRoundCreate,
                          round_id: str = None) -> WorkflowRoundInDB:
    round_id = round_id or _new_id("round")
    with _connect(immediate=True) as conn:
        require_gate_idle(conn, data.workflow_id)
        workflow = conn.execute(
            "SELECT * FROM workflows WHERE id = ?", (data.workflow_id,)
        ).fetchone()
        if not workflow:
            raise WorkflowNotFoundError(data.workflow_id)
        try:
            conn.execute(
                """INSERT INTO workflow_rounds
                   (id, workflow_id, round_no, status, base_sha, started_at)
                   VALUES (?, ?, ?, 'pending', ?, ?)""",
                (round_id, data.workflow_id, data.round_no, data.base_sha, _now()),
            )
        except sqlite3.IntegrityError as exc:
            raise WorkflowConflictError(
                f"round {data.round_no} already exists for {data.workflow_id}"
            ) from exc
        conn.execute(
            """UPDATE workflows
               SET current_round = MAX(current_round, ?),
                   state_version = state_version + 1, updated_at = ?
               WHERE id = ?""",
            (data.round_no, _now(), data.workflow_id),
        )
        _append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=data.workflow_id,
            round_id=round_id,
            event_type="round.created",
            idempotency_key=f"round.created:{round_id}",
            payload={"round_no": data.round_no, "base_sha": data.base_sha},
        ))
        row = conn.execute(
            "SELECT * FROM workflow_rounds WHERE id = ?", (round_id,)
        ).fetchone()
        return _row_to_workflow_round(row)


def get_workflow_round(round_id: str) -> Optional[WorkflowRoundInDB]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM workflow_rounds WHERE id = ?", (round_id,)
        ).fetchone()
        return _row_to_workflow_round(row) if row else None


def list_workflow_rounds(workflow_id: str) -> list[WorkflowRoundInDB]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM workflow_rounds WHERE workflow_id = ?
               ORDER BY round_no""",
            (workflow_id,),
        ).fetchall()
        return [_row_to_workflow_round(row) for row in rows]


def create_workflow_run(data: WorkflowRunCreate,
                        run_id: str = None) -> WorkflowRunInDB:
    run_id = run_id or _new_id("run")
    with _connect(immediate=True) as conn:
        require_gate_idle(conn, data.workflow_id)
        round_row = conn.execute(
            """SELECT workflow_id FROM workflow_rounds
               WHERE id = ?""",
            (data.round_id,),
        ).fetchone()
        if not round_row or round_row["workflow_id"] != data.workflow_id:
            raise WorkflowNotFoundError(data.round_id)
        try:
            conn.execute(
                """INSERT INTO workflow_runs
                   (id, workflow_id, round_id, role, attempt_no, task_id,
                    status, input_sha256)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (run_id, data.workflow_id, data.round_id, data.role.value,
                 data.attempt_no, data.task_id, data.input_sha256),
            )
        except sqlite3.IntegrityError as exc:
            raise WorkflowConflictError(
                f"run already exists for role {data.role.value} "
                f"attempt {data.attempt_no}"
            ) from exc
        _append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=data.workflow_id,
            round_id=data.round_id,
            run_id=run_id,
            event_type="run.created",
            idempotency_key=f"run.created:{run_id}",
            payload={
                "role": data.role.value,
                "attempt_no": data.attempt_no,
                "task_id": data.task_id,
                "input_sha256": data.input_sha256,
            },
        ))
        row = conn.execute(
            "SELECT * FROM workflow_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return _row_to_workflow_run(row)


def get_workflow_run(run_id: str) -> Optional[WorkflowRunInDB]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM workflow_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return _row_to_workflow_run(row) if row else None


def list_workflow_runs(round_id: str) -> list[WorkflowRunInDB]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM workflow_runs WHERE round_id = ?
               ORDER BY role, attempt_no""",
            (round_id,),
        ).fetchall()
        return [_row_to_workflow_run(row) for row in rows]


def upsert_workflow_finding(data: WorkflowFindingUpsert) -> WorkflowFindingInDB:
    """Materialise current finding state while preserving every change as an event."""
    with _connect(immediate=True) as conn:
        if not conn.execute(
            "SELECT 1 FROM workflows WHERE id = ?", (data.workflow_id,)
        ).fetchone():
            raise WorkflowNotFoundError(data.workflow_id)
        current = conn.execute(
            """SELECT * FROM workflow_findings
               WHERE workflow_id = ? AND fingerprint = ?""",
            (data.workflow_id, data.fingerprint),
        ).fetchone()
        payload_json = _json_dump(data.payload)
        if current:
            unchanged = (
                current["severity"] == data.severity.value
                and current["category"] == data.category
                and current["title"] == data.title
                and current["status"] == data.status.value
                and current["last_seen_round"] == data.round_no
                and current["payload_json"] == payload_json
            )
            if unchanged:
                return _row_to_workflow_finding(current)
            reopened = (
                current["status"] in (
                    FindingStatus.RESOLVED.value,
                    FindingStatus.ACCEPTED_RISK.value,
                )
                and data.status in (FindingStatus.OPEN, FindingStatus.REOPENED)
            )
            reopen_count = current["reopen_count"] + int(reopened)
            conn.execute(
                """UPDATE workflow_findings
                   SET severity = ?, category = ?, title = ?, status = ?,
                       last_seen_round = ?, reopen_count = ?, payload_json = ?
                   WHERE id = ?""",
                (data.severity.value, data.category, data.title,
                 data.status.value, data.round_no, reopen_count, payload_json,
                 current["id"]),
            )
            finding_id = current["id"]
            event_type = "finding.reopened" if reopened else "finding.updated"
        else:
            finding_id = _new_id("finding")
            conn.execute(
                """INSERT INTO workflow_findings
                   (id, workflow_id, fingerprint, severity, category, title,
                    status, first_seen_round, last_seen_round, reopen_count,
                    payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                (finding_id, data.workflow_id, data.fingerprint,
                 data.severity.value, data.category, data.title,
                 data.status.value, data.round_no, data.round_no, payload_json),
            )
            event_type = "finding.created"

        event_payload = {
            "finding_id": finding_id,
            "fingerprint": data.fingerprint,
            "severity": data.severity.value,
            "status": data.status.value,
            "round_no": data.round_no,
            "payload": data.payload,
        }
        event_digest = hashlib.sha256(
            _json_dump(event_payload).encode("utf-8")
        ).hexdigest()
        _append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=data.workflow_id,
            event_type=event_type,
            idempotency_key=f"finding:{finding_id}:{event_digest}",
            payload=event_payload,
        ))
        row = conn.execute(
            "SELECT * FROM workflow_findings WHERE id = ?", (finding_id,)
        ).fetchone()
        return _row_to_workflow_finding(row)


def list_workflow_findings(workflow_id: str,
                           status: str = None) -> list[WorkflowFindingInDB]:
    with _connect() as conn:
        if status:
            rows = conn.execute(
                """SELECT * FROM workflow_findings
                   WHERE workflow_id = ? AND status = ?
                   ORDER BY first_seen_round, fingerprint""",
                (workflow_id, status),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM workflow_findings WHERE workflow_id = ?
                   ORDER BY first_seen_round, fingerprint""",
                (workflow_id,),
            ).fetchall()
        return [_row_to_workflow_finding(row) for row in rows]


MEMORY_MAX_BYTES = 16 * 1024


def list_memory(workflow_id: str) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM workflow_memory WHERE workflow_id = ? ORDER BY name",
            (workflow_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def save_memory(workflow_id: str, name: str, content: str,
                updated_by_task: int = None,
                scope_stage: str = None) -> tuple[bool, str]:
    """Сохранить заметку миссии (замена целиком). Лимит 16КБ — ОТКАЗ, не
    обрезка: агент должен знать, что не влезло, и разбить сам.
    scope_stage привязывает заметку к этапу — конвейер удалит её при
    закрытии этапа (уборка — работа пайплайна)."""
    name = name or "memory.md"
    if not name.strip():
        return False, "пустое имя заметки"
    if len(name) > 64:
        return False, "имя заметки длиннее 64 символов"
    if len(content.encode("utf-8")) > MEMORY_MAX_BYTES:
        return False, (f"заметка {name} больше {MEMORY_MAX_BYTES} байт — "
                       f"сократи или раздели на несколько заметок")
    with _connect(immediate=True) as conn:
        if scope_stage:
            rows = conn.execute(
                """SELECT id FROM workflow_stages WHERE workflow_id=?
                   AND (id=? OR code=?) AND status NOT IN ('completed','skipped')""",
                (workflow_id, scope_stage, scope_stage),
            ).fetchall()
            if len(rows) != 1:
                return False, "scope_stage должен указывать на открытый этап этой миссии"
            scope_stage = rows[0]["id"]
        conn.execute(
            """INSERT INTO workflow_memory (workflow_id, name, content, updated_at, updated_by_task, scope_stage)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(workflow_id, name) DO UPDATE SET
                   content = excluded.content,
                   updated_at = excluded.updated_at,
                   updated_by_task = excluded.updated_by_task,
                   scope_stage = excluded.scope_stage""",
            (workflow_id, name, content, _now(), updated_by_task,
             (scope_stage or None)),
        )
    return True, "сохранено"


def delete_memory(workflow_id: str, name: str) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM workflow_memory WHERE workflow_id = ? AND name = ?",
            (workflow_id, name),
        )
        return cur.rowcount > 0


def create_workflow_artifact(data: WorkflowArtifactCreate,
                             artifact_id: str = None) -> WorkflowArtifactInDB:
    artifact_id = artifact_id or _new_id("artifact")
    with _connect(immediate=True) as conn:
        round_row = conn.execute(
            "SELECT workflow_id FROM workflow_rounds WHERE id = ?",
            (data.round_id,),
        ).fetchone()
        if not round_row or round_row["workflow_id"] != data.workflow_id:
            raise WorkflowNotFoundError(data.round_id)
        if data.run_id:
            run_row = conn.execute(
                """SELECT workflow_id, round_id FROM workflow_runs
                   WHERE id = ?""",
                (data.run_id,),
            ).fetchone()
            if (not run_row or run_row["workflow_id"] != data.workflow_id
                    or run_row["round_id"] != data.round_id):
                raise WorkflowNotFoundError(data.run_id)

        existing = conn.execute(
            """SELECT * FROM workflow_artifacts
               WHERE round_id = ? AND kind = ? AND sha256 = ?""",
            (data.round_id, data.kind, data.sha256),
        ).fetchone()
        metadata_json = _json_dump(data.metadata)
        if existing:
            same = (
                existing["workflow_id"] == data.workflow_id
                and existing["run_id"] == data.run_id
                and existing["path"] == data.path
                and existing["size_bytes"] == data.size_bytes
                and existing["metadata_json"] == metadata_json
            )
            if not same:
                raise WorkflowConflictError(
                    "artifact identity already exists with different metadata"
                )
            return _row_to_workflow_artifact(existing)

        conn.execute(
            """INSERT INTO workflow_artifacts
               (id, workflow_id, round_id, run_id, kind, path, sha256,
                size_bytes, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (artifact_id, data.workflow_id, data.round_id, data.run_id,
             data.kind, data.path, data.sha256, data.size_bytes, metadata_json),
        )
        _append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=data.workflow_id,
            round_id=data.round_id,
            run_id=data.run_id,
            event_type="artifact.created",
            idempotency_key=f"artifact.created:{artifact_id}",
            payload={
                "artifact_id": artifact_id,
                "kind": data.kind,
                "path": data.path,
                "sha256": data.sha256,
                "size_bytes": data.size_bytes,
                "metadata": data.metadata,
            },
        ))
        row = conn.execute(
            "SELECT * FROM workflow_artifacts WHERE id = ?", (artifact_id,)
        ).fetchone()
        return _row_to_workflow_artifact(row)


def list_workflow_artifacts(workflow_id: str,
                            round_id: str = None) -> list[WorkflowArtifactInDB]:
    with _connect() as conn:
        if round_id:
            rows = conn.execute(
                """SELECT * FROM workflow_artifacts
                   WHERE workflow_id = ? AND round_id = ? ORDER BY kind, id""",
                (workflow_id, round_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM workflow_artifacts
                   WHERE workflow_id = ? ORDER BY round_id, kind, id""",
                (workflow_id,),
            ).fetchall()
        return [_row_to_workflow_artifact(row) for row in rows]


def list_workflow_notification_events(after_seq: int = 0, limit: int = 500,
                                      *, tail: bool = False):
    """One global event snapshot, including workflows beyond UI list limits."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT e.*, w.slug AS workflow_slug FROM workflow_events e "
            "JOIN workflows w ON w.id=e.workflow_id WHERE e.seq>? ORDER BY e.seq "
            + ("DESC" if tail else "ASC") + " LIMIT ?", (after_seq, limit),
        ).fetchall()
    if tail:
        rows.reverse()
    return [(row["workflow_slug"], _row_to_workflow_event(row)) for row in rows]


def list_workflow_events(workflow_id: str, after_seq: int = 0,
                         limit: int = 200,
                         tail: bool = False) -> list[WorkflowEventInDB]:
    """tail=True — последние `limit` событий в хронологическом порядке:
    дешевле страницы «всё и отрезать» для длинных миссий."""
    with _connect() as conn:
        order = "DESC" if tail else "ASC"
        rows = conn.execute(
            f"""SELECT * FROM workflow_events
               WHERE workflow_id = ? AND seq > ?
               ORDER BY seq {order} LIMIT ?""",
            (workflow_id, after_seq, limit),
        ).fetchall()
        if tail:
            rows = list(reversed(rows))
        return [_row_to_workflow_event(row) for row in rows]


# Preserve normal startup. If a passive observer imported us first, initialize
# on the first ordinary connection, including for callers sharing the process.
_deferred_init = DB_OBSERVATION_ONLY.get()
_deferred_init_lock = threading.Lock()
if not _deferred_init:
    init_db()
