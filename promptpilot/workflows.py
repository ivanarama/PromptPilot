"""W1 workflow state machine and manual executor/reviewer pilot.

The module deliberately owns lifecycle decisions while :mod:`promptpilot.db`
remains the persistence layer. Every state change and materialized projection
update is committed in the same SQLite transaction as its append-only event.
"""

import hashlib
import html
from contextlib import nullcontext
import json
import os
import re
import sqlite3
import subprocess
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from typing import Optional

from . import db, stage_checkpoint, gate_execution, checkpoint_cleanup
from .process_tree import run_owned
from .models import (
    FindingStatus,
    FindingSeverity,
    GateVerdict,
    ReviewVerdict,
    ReviewFindingInput,
    TaskCreate,
    WorkflowDispatchResult,
    WorkflowEventCreate,
    WorkflowExecutionMode,
    WorkflowExternalAssignment,
    WorkflowExternalResult,
    WorkflowFindingInDB,
    WorkflowHistoryImport,
    WorkflowHumanInput,
    WorkflowInDB,
    WorkflowPlanApproval,
    WorkflowPlanDispatch,
    WorkflowPlanInDB,
    WorkflowPlanReplace,
    WorkflowReviewDecision,
    WorkflowRole,
    WorkflowRoundStatus,
    WorkflowRunInDB,
    WorkflowStageInDB,
    WorkflowStageSpec,
    WorkflowStartRequest,
    WorkflowStatus,
    WorkflowTaskDispatch,
    WorkflowGateDecision,
    WorkflowConfig,
    WorkflowRoleConfig,
)


ALLOWED_TRANSITIONS = {
    WorkflowStatus.DRAFT: {
        WorkflowStatus.PLANNING,
        WorkflowStatus.QUEUED,
        # старт с неконфигурированным гейтом останавливается сразу
        WorkflowStatus.AWAITING_HUMAN,

        # готовый план дежурного при создании миссии
        WorkflowStatus.AWAITING_PLAN_APPROVAL,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.PLANNING: {
        WorkflowStatus.AWAITING_PLAN_APPROVAL,
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.AWAITING_PLAN_APPROVAL: {
        WorkflowStatus.PLANNING,
        WorkflowStatus.QUEUED,
        # утверждение плана с неконфигурированным гейтом стадии
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.QUEUED: {
        WorkflowStatus.EXECUTING,
        WorkflowStatus.AWAITING_EXTERNAL,
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.CANCELLED,
    },
    # A stage done outside PromptPilot: its handed-in result goes through the
    # same gate and independent review as an agent's.
    WorkflowStatus.AWAITING_EXTERNAL: {
        WorkflowStatus.GATING,
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.EXECUTING: {
        WorkflowStatus.GATING,
        WorkflowStatus.REVISION_REQUIRED,
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.FAILED,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.GATING: {
        WorkflowStatus.REVIEWING,
        WorkflowStatus.REVISION_REQUIRED,
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.FAILED,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.REVIEWING: {
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.COMPLETED,
        WorkflowStatus.REVISION_REQUIRED,
        WorkflowStatus.FAILED,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.REVISION_REQUIRED: {
        WorkflowStatus.QUEUED,
        WorkflowStatus.AWAITING_HUMAN,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.AWAITING_HUMAN: {
        WorkflowStatus.GATING,
        WorkflowStatus.PLANNING,
        WorkflowStatus.QUEUED,
        WorkflowStatus.REVIEWING,
        WorkflowStatus.REVISION_REQUIRED,
        WorkflowStatus.COMPLETED,
        WorkflowStatus.CANCELLED,
    },
    WorkflowStatus.COMPLETED: {
        # неудавшийся чекпоинт финальной стадии откатывает завершение к
        # человеку тем же ребром, что и reopen
        WorkflowStatus.AWAITING_HUMAN,
    },
    WorkflowStatus.FAILED: set(),
    WorkflowStatus.CANCELLED: set(),
}


TERMINAL_STATES = {
    WorkflowStatus.COMPLETED,
    WorkflowStatus.FAILED,
    WorkflowStatus.CANCELLED,
}


WORKFLOW_VERDICT_INSTRUCTION = """

<promptpilot-workflow-contract version="w1-verdict-v1">
Не завершай ответ уточняющим вопросом, если можешь продолжить самостоятельно.
Последней строкой ответа обязательно напиши ровно один вариант:
ИТОГ: ГОТОВО — задача выполнена, изменения и проверки перечислены выше
ИТОГ: УЖЕ СДЕЛАНО — изменений не потребовалось, причина доказана выше
ИТОГ: НУЖЕН ЧЕЛОВЕК — требуется конкретное решение или доступ
ИТОГ: НЕ СМОГ — задача не выполнена, блокер доказан выше
</promptpilot-workflow-contract>
"""

SUCCESS_VERDICTS = {"ГОТОВО", "УЖЕ СДЕЛАНО"}

STAGE_PROMPTS_NOTE = (
    "executor_prompt и reviewer_prompt необязательны и содержат только указания "
    "этого этапа: код, название и проверяемую цель этапа (objective), разрешённые "
    "пути, ожидаемые результаты, отчёты, замечания аудита, результаты gate и формат "
    "ответа аудитора PromptPilot добавляет к ним сам."
)

DEFAULT_PLANNER_PROMPT = """Ты — ведущий инженер-планировщик PromptPilot.
Изучи репозиторий и разложи общую задачу на короткие последовательные этапы,
которые сможет надёжно выполнить более слабый исполнитель.

Цель: {{objective}}
Репозиторий: {{repository_path}}
Ветка кандидата: {{candidate_branch}}

Требования к плану:
- каждый этап даёт один проверяемый инженерный результат;
- зависимости могут ссылаться только на предыдущие этапы;
- укажи разрешённые пути, deliverables и deterministic acceptance gates;
- новые gate-проверки задавай объектами {"argv":["python","tests/check.py"],"inputs":["tests/check.py"],"repeat":"per-attempt"};
- каждый inputs-файл gate включи в deliverables этапа; подготовку окружения выполни заранее, gate — проверка результата;
- repeat означает один запуск в текущей попытке, а не доказательство идемпотентности произвольного скрипта;
- ограничивай scope этапа, не объединяй независимые функциональные области;
- последним добавь integration-этап, проверяющий результат целиком;
- не изменяй файлы репозитория: твой результат — только план.

Верни план между маркерами строго как JSON-объект {"stages": [...]}.
Для каждого этапа обязательны code, title, objective; доступны stage_type
(implementation/integration), dependencies, allowed_paths, deliverables,
acceptance_gates, executor_prompt, reviewer_prompt, max_revision_rounds,
execution_mode (automatic — делает агент PromptPilot; external — этап выполнит
человек или внешний инструмент, PromptPilot выдаст задание и примет результат).
""" + STAGE_PROMPTS_NOTE + "\n"

PLAN_OUTPUT_CONTRACT = """
<promptpilot-plan-contract version="stage-plan-v1">
WORKFLOW_PLAN_JSON_BEGIN
{"stages":[{"code":"S1","title":"...","objective":"...","stage_type":"implementation","dependencies":[],"allowed_paths":[],"deliverables":[],"acceptance_gates":[]},{"code":"FINAL","title":"Интеграционный аудит","objective":"Проверить результат целиком","stage_type":"integration","dependencies":["S1"],"allowed_paths":[],"deliverables":[],"acceptance_gates":[]}]}
WORKFLOW_PLAN_JSON_END
</promptpilot-plan-contract>
"""

DEFAULT_EXECUTOR_PROMPT = """Ты — исполнитель в автономном инженерном workflow PromptPilot.

Цель: {{objective}}
Текущий этап: {{stage_code}} {{stage_title}}
Цель этапа: {{stage_goal}}
Разрешённые пути: {{allowed_paths}}
Ожидаемые результаты: {{deliverables}}
Репозиторий: {{repository_path}}
Ветка кандидата: {{candidate_branch}}
Раунд: {{round_no}}

Замечания предыдущего независимого аудита:
{{previous_review}}

Результаты предыдущих deterministic gate:
{{gate_evidence}}

Исправь замечания в заданном scope, проверь результат, сохрани доказательства и
сделай локальные коммиты. Не меняй критерии приёмки и не объявляй готовность без
проверяемых фактов. В итоговом ответе перечисли изменения, команды проверок,
commit SHA, незакрытые ограничения и пути к evidence.
"""

DEFAULT_EXTERNAL_PROMPT = """Задание для внешнего исполнителя (workflow PromptPilot).

Общая цель: {{objective}}
Этап: {{stage_code}} {{stage_title}}
Цель этапа: {{stage_goal}}
Ожидаемые результаты: {{deliverables}}
Ограничения — разрешённые пути: {{allowed_paths}}
Критерии приёмки — проверки: {{acceptance_gates}}
Раунд: {{round_no}}

Результаты предыдущих этапов:
{{previous_stages}}

Замечания независимого аудита к прошлой попытке этого этапа:
{{stage_review}}

Результаты предыдущих автоматических проверок:
{{gate_evidence}}

Верните результат текстом: что сделано, выводы и факты, на которых они
основаны, ссылки на материалы. Результат пройдёт автоматические проверки и
независимое ревью; при замечаниях этап вернётся к вам на доработку.
"""

EXTERNAL_REVIEW_NOTICE = """

<внешний-исполнитель>
Этот этап выполнен вне PromptPilot, результат сдан вручную.
Исполнитель: {performer}
Комментарий: {comment}
Проверяй сам результат по цели и критериям этапа: изменений в репозитории
может не быть.
</внешний-исполнитель>"""

# The auditor's answer format. Every reviewer prompt carries it exactly once,
# whatever the role template or stage text says (``{{audit_contract}}``).
AUDIT_RESPONSE_CONTRACT = """В конце отчёта обязательно выведи
две машинно-читаемые строки (каждая целиком на одной строке):
AUDIT_FINDINGS_JSON: []
AUDIT_VERDICT: PASS

Весь текст отчёта и объяснения размещай перед этими строками. Выводи их
обычным текстом, вне цитат и блоков кода. После AUDIT_VERDICT допустима
только завершающая строка ИТОГ установленного workflow-формата.

Для замечаний верни JSON-массив объектов с полями fingerprint, severity
(blocker/high/medium/low/info), category, title, status (open/resolved/reopened/
accepted_risk), payload. AUDIT_VERDICT допускает только PASS,
REVISION_REQUIRED или HUMAN_REQUIRED.

Если список незакрытых замечаний выше не пуст, верни в AUDIT_FINDINGS_JSON
каждый прежний fingerprint: со status=resolved, когда исправление проверено, либо
со status=open/reopened и вердиктом REVISION_REQUIRED. Не возвращай PASS с
пустым массивом, пока в реестре есть незакрытые замечания.
"""
AUDIT_CONTRACT_PLACEHOLDER = "{{audit_contract}}"

DEFAULT_REVIEWER_PROMPT = """Ты — независимый аудитор в автономном workflow PromptPilot.
Не исправляй код и не принимай заявления исполнителя на веру.

Цель: {{objective}}
Текущий этап: {{stage_code}} {{stage_title}}
Цель этапа: {{stage_goal}}
Репозиторий: {{repository_path}}
Ветка кандидата: {{candidate_branch}}
Раунд: {{round_no}}

Отчёт исполнителя:
{{executor_report}}

Deterministic gate:
{{gate_evidence}}

Незакрытые замечания предыдущих аудитов:
{{open_findings}}

Проверь diff, историю Git, тесты и evidence. """ + AUDIT_RESPONSE_CONTRACT

# Context a stage text or a custom role template must not lose: the placeholders
# that already place a section, and the section added when none of them is in
# the text.
_CONTEXT_SECTIONS = {
    # The card's verifiable goal must reach the agent even when the stage text
    # only says how to work, and an edited goal must not be silently ignored.
    "stage_goal": (("stage_goal",),
                   "Этап: {{stage_label}}\nПроверяемая цель этапа:\n{{stage_goal}}"),
    "executor_report": (("executor_report",), "Отчёт исполнителя:\n{{executor_report}}"),
    "gate_evidence": (("gate_evidence",),
                      "Результаты автоматических проверок (gate):\n{{gate_evidence}}"),
    "open_findings": (("open_findings",),
                      "Незакрытые замечания предыдущих аудитов:\n{{open_findings}}"),
    "allowed_paths": (("allowed_paths",), "Разрешённые пути:\n{{allowed_paths}}"),
    "deliverables": (("deliverables",), "Ожидаемые результаты:\n{{deliverables}}"),
    "previous_review": (("previous_review",),
                        "Замечания предыдущего независимого аудита:\n{{previous_review}}"),
}
_ROLE_CONTEXT = {
    "reviewer": ("stage_goal", "executor_report", "gate_evidence", "open_findings",
                 "allowed_paths", "deliverables"),
    "executor": ("stage_goal", "allowed_paths", "deliverables", "previous_review",
                 "gate_evidence"),
}


def _workflow_row(conn: sqlite3.Connection, workflow_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM workflows WHERE id = ?", (workflow_id,)
    ).fetchone()
    if not row:
        raise db.WorkflowNotFoundError(workflow_id)
    return row


def _current_round_row(conn: sqlite3.Connection,
                       workflow: sqlite3.Row) -> sqlite3.Row:
    row = conn.execute(
        """SELECT * FROM workflow_rounds
           WHERE workflow_id = ? AND round_no = ?""",
        (workflow["id"], workflow["current_round"]),
    ).fetchone()
    if not row:
        raise db.WorkflowConflictError(
            f"workflow {workflow['id']} has no current round"
        )
    return row


def _require_version(conn: sqlite3.Connection, workflow: sqlite3.Row,
                     expected_version: int, *, allow_gate_execution=False, allow_elicitation=False, allow_checkpoint_cleanup=False):
    if not allow_gate_execution:
        db.require_gate_idle(conn, workflow["id"])
    if workflow["state_version"] != expected_version:
        raise db.WorkflowConflictError(
            f"workflow version is {workflow['state_version']}, "
            f"expected {expected_version}"
        )

    if not allow_checkpoint_cleanup and checkpoint_cleanup.active(conn,workflow['id']):
        raise db.WorkflowConflictError('checkpoint cleanup must be confirmed before another workflow action')

    if not allow_elicitation:
        from . import workflow_elicitation
        if workflow_elicitation.active(conn,workflow):
            raise db.WorkflowConflictError('answer the current bound elicitation before continuing')


def _event_key(prefix: str, workflow_id: str, version: int) -> str:
    return f"{prefix}:{workflow_id}:v{version}"


def _transition(conn: sqlite3.Connection, workflow: sqlite3.Row,
                target: WorkflowStatus, event_type: str, payload: dict,
                round_id: str = None, idempotency_key: str = None) -> sqlite3.Row:
    current = WorkflowStatus(workflow["status"])
    if target not in ALLOWED_TRANSITIONS[current]:
        raise db.WorkflowConflictError(
            f"invalid workflow transition: {current.value} -> {target.value}"
        )
    version = workflow["state_version"] + 1
    now = db._now()
    completed_at = now if target in TERMINAL_STATES else None
    cur = conn.execute(
        """UPDATE workflows
           SET status = ?, state_version = ?, updated_at = ?, completed_at = ?
           WHERE id = ? AND state_version = ?""",
        (target.value, version, now, completed_at, workflow["id"],
         workflow["state_version"]),
    )
    if cur.rowcount != 1:
        raise db.WorkflowConflictError("workflow changed concurrently")
    db._append_workflow_event(conn, WorkflowEventCreate(
        workflow_id=workflow["id"],
        round_id=round_id,
        event_type=event_type,
        idempotency_key=idempotency_key or _event_key(event_type, workflow["id"], version),
        payload={
            "from": current.value,
            "to": target.value,
            "version": version,
            **payload,
        },
    ))
    return _workflow_row(conn, workflow["id"])


def _touch(conn: sqlite3.Connection, workflow: sqlite3.Row,
           event_type: str, payload: dict, round_id: str = None,
           run_id: str = None, idempotency_key: str = None) -> sqlite3.Row:
    """Record an aggregate-changing action without changing lifecycle state."""
    version = workflow["state_version"] + 1
    cur = conn.execute(
        """UPDATE workflows SET state_version = ?, updated_at = ?
           WHERE id = ? AND state_version = ?""",
        (version, db._now(), workflow["id"], workflow["state_version"]),
    )
    if cur.rowcount != 1:
        raise db.WorkflowConflictError("workflow changed concurrently")
    db._append_workflow_event(conn, WorkflowEventCreate(
        workflow_id=workflow["id"],
        round_id=round_id,
        run_id=run_id,
        event_type=event_type,
        idempotency_key=idempotency_key or _event_key(event_type, workflow["id"], version),
        payload={"version": version, **payload},
    ))
    return _workflow_row(conn, workflow["id"])


def _insert_round(conn: sqlite3.Connection, workflow_id: str, round_no: int,
                  base_sha: str = None, status: WorkflowRoundStatus =
                  WorkflowRoundStatus.PENDING, candidate_sha: str = None,
                  audit_sha: str = None, summary: dict = None,
                  historical: bool = False, stage_id: str = None) -> sqlite3.Row:
    round_id = db._new_id("round")
    now = db._now()
    if not base_sha and not historical:
        # Базовый HEAD раунда — чтобы no-diff ревью видел и закоммиченные
        # изменения исполнителя, а не только рабочее дерево (best effort).
        try:
            repo = conn.execute(
                "SELECT repository_path FROM workflows WHERE id = ?",
                (workflow_id,),
            ).fetchone()["repository_path"]
            head = subprocess.run(
                ["git", "-C", repo, "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=15, errors="replace",
            )
            if head.returncode == 0:
                base_sha = head.stdout.strip()
        except (OSError, subprocess.TimeoutExpired, TypeError, KeyError):
            pass
    completed_at = now if status in {
        WorkflowRoundStatus.COMPLETED,
        WorkflowRoundStatus.FAILED,
        WorkflowRoundStatus.CANCELLED,
        WorkflowRoundStatus.REVISION_REQUIRED,
    } else None
    try:
        conn.execute(
            """INSERT INTO workflow_rounds
               (id, workflow_id, round_no, stage_id, status, base_sha, candidate_sha,
                audit_sha, started_at, completed_at, summary_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (round_id, workflow_id, round_no, stage_id, status.value, base_sha,
             candidate_sha, audit_sha, now, completed_at,
             db._json_dump(summary) if summary is not None else None),
        )
    except sqlite3.IntegrityError as exc:
        raise db.WorkflowConflictError(
            f"round {round_no} already exists for {workflow_id}"
        ) from exc
    conn.execute(
        """UPDATE workflows SET current_round = MAX(current_round, ?),
           updated_at = ? WHERE id = ?""",
        (round_no, now, workflow_id),
    )
    db._append_workflow_event(conn, WorkflowEventCreate(
        workflow_id=workflow_id,
        round_id=round_id,
        event_type="round.imported" if historical else "round.created",
        idempotency_key=(
            f"round.imported:{workflow_id}:{round_no}"
            if historical else f"round.created:{round_id}"
        ),
        payload={
            "round_no": round_no,
            "base_sha": base_sha,
            "candidate_sha": candidate_sha,
            "audit_sha": audit_sha,
            "status": status.value,
            "stage_id": stage_id,
            "historical": historical,
        },
    ))
    return conn.execute(
        "SELECT * FROM workflow_rounds WHERE id = ?", (round_id,)
    ).fetchone()


def _max_automated_rounds(workflow: sqlite3.Row) -> int:
    config = db._json_load(workflow["config_json"])
    raw = (config.get("limits") or {}).get("max_rounds", 6)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 6
    return max(1, value)


def _first_automated_round(conn: sqlite3.Connection,
                           workflow_id: str) -> Optional[int]:
    row = conn.execute(
        """SELECT payload_json FROM workflow_events
           WHERE workflow_id = ? AND event_type IN ('workflow.started', 'plan.approved')
           ORDER BY seq LIMIT 1""",
        (workflow_id,),
    ).fetchone()
    if not row:
        return None
    payload = db._json_load(row["payload_json"])
    return payload.get("first_automated_round") or payload.get("first_round")


def _check_round_budget(conn: sqlite3.Connection, workflow: sqlite3.Row,
                        next_round: int) -> bool:
    first = _first_automated_round(conn, workflow["id"])
    if first is None:
        return True
    used_after_create = next_round - first + 1
    return used_after_create <= _max_automated_rounds(workflow)


def _context_text(value) -> str:
    """Dynamic data cannot close any of the surrounding context frames."""
    return html.escape(str(value), quote=False)


def _render_planner_prompt(workflow: WorkflowInDB, custom_prompt: str = "") -> str:
    rendered = _config_for(workflow).planning.prompt_template or DEFAULT_PLANNER_PROMPT
    values = {
        "objective": workflow.objective,
        "repository_path": workflow.repository_path,
        "candidate_branch": workflow.candidate_branch,
    }
    rendered = re.sub(r"\{\{([a-z_]+)\}\}",
                      lambda match: _context_text(values.get(match.group(1), match.group(0))), rendered)
    if custom_prompt.strip():
        rendered += "\n\nДополнительные указания пользователя:\n" + _context_text(custom_prompt.strip())
    return rendered.strip() + "\n\n" + PLAN_OUTPUT_CONTRACT.strip()


def parse_workflow_plan(report: str, max_stages: int = 20) -> list[WorkflowStageSpec] | None:
    match = re.search(
        r"WORKFLOW_PLAN_JSON_BEGIN\s*(\{.*?\})\s*WORKFLOW_PLAN_JSON_END",
        report or "",
        flags=re.DOTALL,
    )
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
        replacement = WorkflowPlanReplace(
            expected_version=0, stages=payload.get("stages") or []
        )
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if len(replacement.stages) > max_stages:
        return None
    return replacement.stages


def dispatch_planner(workflow_id: str,
                     dispatch: WorkflowPlanDispatch) -> WorkflowPlanInDB:
    with db._connect(immediate=True) as conn:
        workflow_row = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow_row, dispatch.expected_version)
        state = WorkflowStatus(workflow_row["status"])
        if state not in {
            WorkflowStatus.DRAFT,
            WorkflowStatus.AWAITING_PLAN_APPROVAL,
            WorkflowStatus.AWAITING_HUMAN,
        }:
            raise db.WorkflowConflictError(
                f"cannot dispatch planner while workflow is {state.value}"
            )
        if state is WorkflowStatus.AWAITING_HUMAN and workflow_row["current_round"]:
            raise db.WorkflowConflictError(
                "planner can only be retried before stage execution starts"
            )
        workflow = db._row_to_workflow(workflow_row)
        config = _config_for(workflow)
        role = config.roles.planner
        provider = dispatch.provider if dispatch.provider is not None else resolve_role_provider(workflow, "planner")
        herdr_target = dispatch.herdr_target or role.herdr_target
        if provider == "herdr-session" and not herdr_target:
            raise db.WorkflowConflictError("planner using herdr-session needs herdr_target")
        prompt = _render_planner_prompt(workflow, dispatch.prompt)
        from .workflow_permissions import attach
        prompt = attach(prompt, role="planner", rights=role.rights)
        task = db._insert_task(conn, TaskCreate(
            prompt=prompt.rstrip() + WORKFLOW_VERDICT_INSTRUCTION,
            working_dir=workflow.repository_path,
            provider=provider,
            priority=dispatch.priority if dispatch.priority != 5 else role.priority,
            max_retries=(
                dispatch.max_retries if dispatch.max_retries != 5 else role.max_retries
            ),
            skip_permissions=False,
            rights=role.rights,
            model=dispatch.model or role.model,
            effort=dispatch.effort or role.effort,
            task_timeout=(
                dispatch.task_timeout
                if dispatch.task_timeout is not None else role.task_timeout
            ),
            keep_pane=dispatch.keep_pane,
            herdr_target=herdr_target,
            machine=dispatch.machine or role.machine,
        ))
        input_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        now = db._now()
        conn.execute(
            """INSERT INTO workflow_plans
               (workflow_id, status, planner_task_id, input_sha256,
                created_at, updated_at)
               VALUES (?, 'planning', ?, ?, ?, ?)
               ON CONFLICT(workflow_id) DO UPDATE SET status='planning',
                 planner_task_id=excluded.planner_task_id,
                 input_sha256=excluded.input_sha256,
                 output_sha256=NULL, output_json=NULL,
                 updated_at=excluded.updated_at, approved_at=NULL""",
            (workflow_id, task.id, input_sha, now, now),
        )
        workflow_row = _transition(
            conn, workflow_row, WorkflowStatus.PLANNING,
            "planner.dispatched",
            {"task_id": task.id, "provider": provider, "input_sha256": input_sha},
        )
        row = conn.execute(
            "SELECT * FROM workflow_plans WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        return db._row_to_workflow_plan(row)


def sync_planner_task(task_id: int) -> Optional[WorkflowPlanInDB]:
    auto_approve: tuple[str, int] | None = None
    with db._connect(immediate=True) as conn:
        plan = conn.execute(
            "SELECT * FROM workflow_plans WHERE planner_task_id = ?", (task_id,)
        ).fetchone()
        if not plan:
            return None
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise db.WorkflowConflictError(f"planner task {task_id} is missing")
        workflow = _workflow_row(conn, plan["workflow_id"])
        if db.active_gate_execution(conn, workflow["id"]):
            return db._row_to_workflow_plan(plan)
        if task["status"] in {"pending", "rate_limited", "running"}:
            return db._row_to_workflow_plan(plan)
        output = {
            "task_status": task["status"], "result": task["result"],
            "error": task["error"], "exit_code": task["exit_code"],
            "verdict": task["verdict"], "model_used": task["model_used"],
        }
        output_json = db._json_dump(output)
        output_sha = hashlib.sha256(output_json.encode("utf-8")).hexdigest()
        if plan["output_sha256"] == output_sha:
            return db._row_to_workflow_plan(plan)
        config = _config_for(db._row_to_workflow(workflow))
        stages = (
            parse_workflow_plan(task["result"] or "", config.planning.max_stages)
            if task["status"] == "completed" and task["verdict"] in SUCCESS_VERDICTS
            else None
        )
        if stages:
            db._replace_workflow_stages(conn, workflow["id"], stages)
            conn.execute(
                """UPDATE workflow_plans SET status='awaiting_approval',
                   output_sha256=?, output_json=?, updated_at=?
                   WHERE workflow_id=?""",
                (output_sha, output_json, db._now(), workflow["id"]),
            )
            workflow = _transition(
                conn, workflow, WorkflowStatus.AWAITING_PLAN_APPROVAL,
                "planner.completed",
                {"task_id": task_id, "stage_count": len(stages),
                 "stage_codes": [stage.code for stage in stages],
                 "output_sha256": output_sha},
            )
            # LLM-authored shell commands are never executed without a human
            # seeing the plan, even when command-free plans may auto-approve.
            has_generated_commands = any(stage.acceptance_gates for stage in stages)
            if not config.planning.require_approval and not has_generated_commands:
                auto_approve = (workflow["id"], workflow["state_version"])
        else:
            conn.execute(
                """UPDATE workflow_plans SET status='failed', output_sha256=?,
                   output_json=?, updated_at=? WHERE workflow_id=?""",
                (output_sha, output_json, db._now(), workflow["id"]),
            )
            _transition(
                conn, workflow, WorkflowStatus.AWAITING_HUMAN,
                "planner.invalid_output",
                {"task_id": task_id, "output_sha256": output_sha,
                 "reason": "planner did not return a valid stage-plan-v1 contract"},
            )
        row = conn.execute(
            "SELECT * FROM workflow_plans WHERE workflow_id = ?",
            (plan["workflow_id"],),
        ).fetchone()
        result = db._row_to_workflow_plan(row)
    if auto_approve:
        approve_plan(
            auto_approve[0],
            WorkflowPlanApproval(expected_version=auto_approve[1]),
        )
        return db.get_workflow_plan(auto_approve[0])
    return result


def _require_plan_limit(workflow, stages) -> None:
    limit = _config_for(workflow).planning.max_stages
    if len(stages) > limit:
        raise db.WorkflowConflictError(f"plan exceeds max_stages={limit}")


def provide_plan(workflow_id: str,
                  replacement: WorkflowPlanReplace, *, conn=None) -> list[WorkflowStageInDB]:
    """Готовый план дежурного при создании миссии.

    Миссия сразу попадает в awaiting_plan_approval — планировщик не
    запускается вообще. Утверждение (approve_plan) остаётся обязательным
    переходом, даже если план написал человек.
    """
    with (nullcontext(conn) if conn is not None else db._connect(immediate=True)) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, replacement.expected_version)
        if WorkflowStatus(workflow["status"]) is not WorkflowStatus.DRAFT:
            raise db.WorkflowConflictError(
                "plan can only be provided for a draft workflow"
            )
        _require_plan_limit(workflow, replacement.stages)
        now = db._now()
        conn.execute(
            """INSERT INTO workflow_plans
               (workflow_id, status, input_sha256, created_at, updated_at)
               VALUES (?, 'awaiting_approval', ?, ?, ?)
               ON CONFLICT(workflow_id) DO UPDATE SET
                 status='awaiting_approval', planner_task_id=NULL,
                 output_sha256=NULL, output_json=NULL,
                 updated_at=excluded.updated_at, approved_at=NULL""",
            (workflow_id, "human-provided", now, now),
        )
        stages = db._replace_workflow_stages(
            conn, workflow_id, replacement.stages)
        _transition(
            conn, workflow, WorkflowStatus.AWAITING_PLAN_APPROVAL,
            "plan.provided",
            {"stage_count": len(stages),
             "stage_codes": [stage.code for stage in stages],
             "source": "human"},
        )
        return stages


def replace_plan(workflow_id: str,
                 replacement: WorkflowPlanReplace) -> list[WorkflowStageInDB]:
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, replacement.expected_version)
        state = WorkflowStatus(workflow["status"])
        if state not in {
            WorkflowStatus.AWAITING_PLAN_APPROVAL,
            WorkflowStatus.PLANNING,
        }:
            raise db.WorkflowConflictError("plan can only be edited before approval")
        _require_plan_limit(workflow, replacement.stages)
        if state is WorkflowStatus.PLANNING:
            # Замена зависшего планировщика готовым планом: его задачи
            # отменяются, поздние sync упавшего трака игнорируются
            # (planner_task_id обнуляется).
            plan_row = conn.execute(
                "SELECT planner_task_id FROM workflow_plans WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            if plan_row and plan_row["planner_task_id"]:
                task_id = plan_row["planner_task_id"]
                cur = conn.execute(
                    """UPDATE tasks SET status='cancelled', completed_at=?,
                       error=COALESCE(error, ?)
                       WHERE id=? AND status IN ('pending', 'rate_limited')""",
                    (db._now(),
                     "Отменена: план положен вручную (замена планировщика)",
                     task_id),
                )
                if not cur.rowcount:
                    task_status = conn.execute(
                        "SELECT status FROM tasks WHERE id = ?", (task_id,),
                    ).fetchone()
                    if task_status and task_status["status"] == "running":
                        conn.execute(
                            "INSERT OR REPLACE INTO settings (key, value) "
                            "VALUES (?, '1')",
                            (f"cancel_task:{task_id}",),
                        )
                conn.execute(
                    """UPDATE workflow_plans SET status='awaiting_approval',
                       planner_task_id=NULL, output_sha256=NULL,
                       output_json=NULL, updated_at=? WHERE workflow_id=?""",
                    (db._now(), workflow_id),
                )
                stages = db._replace_workflow_stages(
                    conn, workflow_id, replacement.stages)
                _transition(
                    conn, workflow, WorkflowStatus.AWAITING_PLAN_APPROVAL,
                    "plan.replaced_hanging_planner",
                    {"stage_count": len(stages),
                     "stage_codes": [stage.code for stage in stages],
                     "cancelled_planner_task": plan_row["planner_task_id"]},
                )
                return stages
        stages = db._replace_workflow_stages(conn, workflow_id, replacement.stages)
        conn.execute(
            "UPDATE workflow_plans SET updated_at=? WHERE workflow_id=?",
            (db._now(), workflow_id),
        )
        _touch(
            conn, workflow, "plan.edited",
            {"stage_count": len(stages), "stage_codes": [stage.code for stage in stages]},
        )
        return stages


def amend_plan(workflow_id: str,
               amendment) -> list:
    """F5: динамическая перепланировка хвоста утверждённого плана (opt-in).

    planning.allow_editing_approved_plan=true разрешает менять ТОЛЬКО
    будущие карточки: замороженный префикс (завершённые этапы + текущий)
    сохраняет свои id/статусы/времена как git-коммиты; финал обязан
    остаться integration; deps хвоста — только на существующие коды.
    Каждая правка пишет событие plan.amended с причиной (append-only)."""
    from .models import WorkflowPlanAmend

    try:
        amendment = WorkflowPlanAmend(
            expected_version=amendment.expected_version,
            stages=amendment.stages, reason=amendment.reason)
    except ValueError as exc:
        raise db.WorkflowConflictError(str(exc)) from exc
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, amendment.expected_version)
        status = WorkflowStatus(workflow["status"])
        live = status in {
            WorkflowStatus.QUEUED, WorkflowStatus.EXECUTING,
            WorkflowStatus.GATING, WorkflowStatus.REVIEWING,
            WorkflowStatus.REVISION_REQUIRED, WorkflowStatus.AWAITING_HUMAN,
            WorkflowStatus.AWAITING_EXTERNAL,
        }
        if not live:
            raise db.WorkflowConflictError(
                "amend доступен только живому воркфлоу после утверждения "
                f"(статус {status.value}); до утверждения используйте обычную правку плана")
        planning = _config_for(db._row_to_workflow(workflow)).planning
        if not planning.allow_editing_approved_plan:
            raise db.WorkflowConflictError(
                "planning.allow_editing_approved_plan выключен — "
                "утверждённый план неизменяем (поведение по умолчанию)")
        plan = conn.execute("SELECT status FROM workflow_plans WHERE workflow_id=?", (workflow_id,)).fetchone()
        if not plan or plan["status"] != "approved":
            raise db.WorkflowConflictError("an approved plan is required")

        existing = conn.execute(
            "SELECT * FROM workflow_stages WHERE workflow_id=? ORDER BY position",
            (workflow_id,)).fetchall()
        if not existing:
            raise db.WorkflowConflictError("workflow plan has no stages")
        # замороженный префикс: все до и включая текущий этап
        frozen_n = 0
        for row in existing:
            frozen_n += 1
            if row["id"] == workflow["current_stage_id"]:
                break
        else:
            raise db.WorkflowConflictError("current stage is missing from the plan; amendment refused")
        frozen_codes = [row["code"] for row in existing[:frozen_n]]
        incoming_codes = [stage.code for stage in amendment.stages]
        if incoming_codes[:frozen_n] != frozen_codes:
            raise db.WorkflowConflictError(
                "замороженный префикс плана неприкосновенен (завершённые + "
                f"текущий этап): ожидались коды {frozen_codes}, получено "
                f"{incoming_codes[:frozen_n]}")
        def original_spec(row):
            return WorkflowStageSpec(
                code=row["code"], title=row["title"], objective=row["objective"],
                stage_type=row["stage_type"], **db._json_load(row["spec_json"]))

        for row, incoming in zip(existing[:frozen_n], amendment.stages[:frozen_n]):
            if original_spec(row).model_dump(mode="json") != incoming.model_dump(mode="json"):
                raise db.WorkflowConflictError("замороженный префикс: stage specification cannot change")
        for row in existing[frozen_n:]:
            history = conn.execute("SELECT 1 FROM workflow_rounds WHERE stage_id=? LIMIT 1", (row["id"],)).fetchone()
            if (row["status"] != "pending" or row["started_at"] or row["completed_at"]
                    or row["summary_json"] or history):
                raise db.WorkflowConflictError("only never-started pending tail stages can be replaced")
        if len(amendment.stages) > planning.max_stages:
            raise db.WorkflowConflictError(
                f"plan exceeds max_stages={planning.max_stages}")
        if amendment.stages[-1].stage_type.value != "integration":
            raise db.WorkflowConflictError(
                "the final workflow stage must have stage_type=integration")
        # зависимости хвоста — на замороженные коды или предыдущие хвостовые
        known = set(frozen_codes)
        for stage in amendment.stages[frozen_n:]:
            unknown = set(stage.dependencies) - known
            if unknown:
                raise db.WorkflowConflictError(
                    f"stage {stage.code} dependencies must reference earlier stages: "
                    + ", ".join(sorted(unknown)))
            known.add(stage.code)

        tail_by_code = {row["code"]: row for row in existing[frozen_n:]}
        # Stage-scoped memory is optional (introduced independently). A future
        # stage keeps its identity when its code survives an amendment. Removing
        # a stage with notes requires an explicit note deletion/reassignment.
        if any(column["name"] == "scope_stage" for column in conn.execute(
                "PRAGMA table_info(workflow_memory)")):
            for code, row in tail_by_code.items():
                if code not in incoming_codes and conn.execute(
                    "SELECT 1 FROM workflow_memory WHERE workflow_id=? AND scope_stage=? LIMIT 1",
                    (workflow_id, row["id"]),
                ).fetchone():
                    raise db.WorkflowConflictError(
                        f"stage {code} has scoped memory; delete or reassign its notes before removing it")

        # пересобрать ТОЛЬКО хвост: замороженный префикс не трогаем вовсе
        # (id/статусы/времена и FK от workflow_rounds остаются целыми)
        frozen_ids = [row["id"] for row in existing[:frozen_n]]
        placeholders = ",".join("?" * len(frozen_ids))
        conn.execute(
            f"DELETE FROM workflow_stages WHERE workflow_id=? AND id NOT IN ({placeholders})",
            [workflow_id, *frozen_ids])
        now = db._now()
        for position, stage in enumerate(amendment.stages[frozen_n:], start=frozen_n + 1):
            previous = tail_by_code.get(stage.code)
            spec = stage.model_dump(
                mode="json", exclude={"code", "title", "objective", "stage_type"})
            conn.execute(
                """INSERT INTO workflow_stages
                   (id, workflow_id, position, code, title, objective, stage_type,
                    status, spec_json, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (previous["id"] if previous else db._new_id("stage"), workflow_id, position, stage.code,
                 stage.title, stage.objective, stage.stage_type.value,
                 "pending", db._json_dump(spec), previous["created_at"] if previous else now))
        conn.execute(
            "UPDATE workflow_plans SET updated_at=? WHERE workflow_id=?",
            (now, workflow_id))
        old_codes = [row["code"] for row in existing]
        _touch(
            conn, workflow, "plan.amended",
            {
                "reason": amendment.reason,
                "frozen_codes": frozen_codes,
                "old_codes": old_codes,
                "new_codes": incoming_codes,
                "added": [c for c in incoming_codes if c not in old_codes],
                "removed": [c for c in old_codes if c not in incoming_codes],
                "old_tail": [original_spec(row).model_dump(mode="json") for row in existing[frozen_n:]],
                "new_tail": [s.model_dump(mode="json") for s in amendment.stages[frozen_n:]],
            },
        )
        rows = conn.execute(
            "SELECT * FROM workflow_stages WHERE workflow_id=? ORDER BY position",
            (workflow_id,)).fetchall()
        return [db._row_to_workflow_stage(r) for r in rows]


def approve_plan(workflow_id: str,
                 approval: WorkflowPlanApproval) -> WorkflowInDB:
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, approval.expected_version)
        if WorkflowStatus(workflow["status"]) is not WorkflowStatus.AWAITING_PLAN_APPROVAL:
            raise db.WorkflowConflictError("workflow plan is not awaiting approval")
        stages = conn.execute(
            "SELECT * FROM workflow_stages WHERE workflow_id=? ORDER BY position",
            (workflow_id,),
        ).fetchall()
        if not stages:
            raise db.WorkflowConflictError("workflow plan has no stages")
        now = db._now()
        conn.execute(
            "UPDATE workflow_stages SET status='pending' WHERE workflow_id=?",
            (workflow_id,),
        )
        first = stages[0]
        conn.execute(
            """UPDATE workflow_stages SET status='executing', started_at=?
               WHERE id=?""",
            (now, first["id"]),
        )
        conn.execute(
            """UPDATE workflow_plans SET status='approved', approved_at=?,
               updated_at=? WHERE workflow_id=?""",
            (now, now, workflow_id),
        )
        conn.execute(
            "UPDATE workflows SET current_stage_id=? WHERE id=?",
            (first["id"], workflow_id),
        )
        # Валидация гейта первой стадии ДО запуска исполнителя:
        # «включён, но без команд» ловим сразу, а не после пустого раунда.
        config = _config_for(db._row_to_workflow(workflow))
        if config.gate.enabled and not config.gate.commands:
            first_spec = db._json_load(first["spec_json"]) or {}
            if not (first_spec.get("acceptance_gates") or []):
                round_row_mis = _insert_round(
                    conn, workflow_id, workflow["current_round"] + 1,
                    base_sha=approval.base_sha, stage_id=first["id"],
                )
                workflow = _workflow_row(conn, workflow_id)
                _transition(
                    conn, workflow, WorkflowStatus.AWAITING_HUMAN,
                    "gate.misconfigured",
                    {
                        "reason": (
                            "Гейт включён (gate.enabled=true), но нет ни "
                            "одной deterministic-команды: ни gate.commands, "
                            "ни acceptance_gates у стадии. Настройте команды "
                            "или выключите gate.enabled"
                        ),
                        "stage_code": first["code"],
                    },
                    round_id=round_row_mis["id"],
                )
                return db._row_to_workflow(workflow)
        round_no = workflow["current_round"] + 1
        round_row = _insert_round(
            conn, workflow_id, round_no, base_sha=approval.base_sha,
            stage_id=first["id"],
        )
        workflow = _workflow_row(conn, workflow_id)
        workflow = _transition(
            conn, workflow, WorkflowStatus.QUEUED, "plan.approved",
            {"stage_count": len(stages), "stage_id": first["id"],
             "stage_code": first["code"], "first_round": round_no},
            round_id=round_row["id"],
        )
        return db._row_to_workflow(workflow)


def start_workflow(workflow_id: str,
                   request: WorkflowStartRequest) -> WorkflowInDB:
    with db._connect() as conn:
        workflow_row = _workflow_row(conn, workflow_id)
        planning_cfg = _config_for(workflow_row).planning
        if planning_cfg.enabled and WorkflowStatus(workflow_row["status"]) is not WorkflowStatus.DRAFT:
            _require_version(conn, workflow_row, request.expected_version)
            return db._row_to_workflow(workflow_row)
    if planning_cfg.enabled:
        # Старт миссии с включённым планированием — это запуск
        # планировщика, а не исполнителя: исполнитель не должен получить
        # путь в gating/review мимо утверждения плана.
        dispatch_planner(
            workflow_id,
            WorkflowPlanDispatch(expected_version=request.expected_version),
        )
        return db.get_workflow(workflow_id)
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, request.expected_version)
        if WorkflowStatus(workflow["status"]) is not WorkflowStatus.DRAFT:
            raise db.WorkflowConflictError("only a draft workflow can be started")
        round_no = workflow["current_round"] + 1
        round_row = _insert_round(
            conn, workflow_id, round_no, base_sha=request.base_sha
        )
        workflow = _workflow_row(conn, workflow_id)
        workflow = _transition(
            conn,
            workflow,
            WorkflowStatus.QUEUED,
            "workflow.started",
            {
                "first_automated_round": round_no,
                "base_sha": request.base_sha,
            },
            round_id=round_row["id"],
        )
        return db._row_to_workflow(workflow)


def _input_sha(dispatch: WorkflowTaskDispatch, working_dir: str) -> str:
    payload = dispatch.model_dump(mode="json")
    payload["working_dir"] = working_dir
    payload["output_contract"] = "w1-verdict-v1"
    if dispatch.execution_mode is not WorkflowExecutionMode.EXTERNAL:
        from .workflow_permissions import VERSION
        payload["rights_policy"] = VERSION
    return hashlib.sha256(db._json_dump(payload).encode("utf-8")).hexdigest()


def _previous_dispatch(conn, workflow, dispatch):
    """A lost HTTP acknowledgement can return only the original, identical role task."""
    from .workorder_guard import prepare_dispatch, WorkorderAuthorizationError
    role = dispatch.role.value
    event = conn.execute("SELECT round_id,payload_json FROM workflow_events "
                         "WHERE workflow_id=? AND idempotency_key=? AND event_type=?",
                         (workflow["id"], _event_key(role+".dispatched", workflow["id"],
                                                    dispatch.expected_version+1),
                          role+".dispatched")).fetchone()
    if not event:
        return None
    round_row = _current_round_row(conn, workflow)
    if event["round_id"] != round_row["id"]:
        return None
    task_id = json.loads(event["payload_json"])["task_id"]
    run = conn.execute("SELECT * FROM workflow_runs WHERE workflow_id=? AND round_id=? "
                       "AND role=? AND task_id=?", (workflow["id"], round_row["id"], role,
                                                    task_id)).fetchone()
    if not run:
        return None
    try:
        prepared, _ = prepare_dispatch(conn, workflow, dispatch)
    except WorkorderAuthorizationError as exc:
        raise db.WorkflowConflictError(str(exc)) from exc
    if run["input_sha256"] != _input_sha(
            prepared, prepared.working_dir or workflow["repository_path"]):
        return None
    return WorkflowDispatchResult(workflow=db._row_to_workflow(workflow),
                                  round=db._row_to_workflow_round(round_row),
                                  run=db._row_to_workflow_run(run),
                                  task=db.get_task(task_id, conn=conn))


def dispatch_task(workflow_id: str,
                  dispatch: WorkflowTaskDispatch) -> WorkflowDispatchResult:
    if dispatch.role not in {WorkflowRole.EXECUTOR, WorkflowRole.REVIEWER}:
        raise db.WorkflowConflictError("W1 can dispatch only executor or reviewer")
    external = dispatch.execution_mode is WorkflowExecutionMode.EXTERNAL
    if external and dispatch.role is not WorkflowRole.EXECUTOR:
        raise db.WorkflowConflictError(
            "only the executor can work outside PromptPilot; review stays independent"
        )
    if dispatch.role is WorkflowRole.REVIEWER and dispatch.skip_permissions:
        raise db.WorkflowConflictError(
            "reviewer cannot use skip_permissions in the W1 manual pilot"
        )
    if dispatch.role is WorkflowRole.REVIEWER and dispatch.rights == "full":
        # Same rule as skip_permissions: an auditor judges, it does not act.
        raise db.WorkflowConflictError("reviewer cannot run with full rights")

    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        guard = json.loads(workflow["config_json"]).get("workorder_guard") or {}
        if (guard.get("execution_policy") == "internal_codex_v1"
                and workflow["state_version"] != dispatch.expected_version):
            replay = _previous_dispatch(conn, workflow, dispatch)
            if replay:
                return replay
        _require_version(conn, workflow, dispatch.expected_version)
        from .workorder_guard import prepare_dispatch, WorkorderAuthorizationError
        try:
            dispatch, workorder_binding = prepare_dispatch(conn, workflow, dispatch)
        except WorkorderAuthorizationError as exc:
            raise db.WorkflowConflictError(str(exc)) from exc
        state = WorkflowStatus(workflow["status"])
        required = (
            WorkflowStatus.QUEUED
            if dispatch.role is WorkflowRole.EXECUTOR
            else WorkflowStatus.REVIEWING
        )
        if state is not required:
            raise db.WorkflowConflictError(
                f"cannot dispatch {dispatch.role.value} while workflow is {state.value}"
            )
        round_row = _current_round_row(conn, workflow)
        working_dir = dispatch.working_dir or workflow["repository_path"]
        if external:
            return _open_external_run(conn, workflow, round_row, dispatch, working_dir)
        from .workflow_permissions import attach
        prompt = attach(dispatch.prompt, role=dispatch.role.value,
                        rights=dispatch.rights,
                        skip_permissions=dispatch.skip_permissions)
        from .workorder_context import continuation
        session = continuation(conn, workflow, round_row, dispatch, working_dir)
        task = db._insert_task(conn, TaskCreate(
            prompt=prompt + WORKFLOW_VERDICT_INSTRUCTION,
            session_id=session,
            working_dir=working_dir,
            provider=dispatch.provider,
            priority=dispatch.priority,
            max_retries=dispatch.max_retries,
            skip_permissions=dispatch.skip_permissions,
            model=dispatch.model,
            effort=dispatch.effort,
            task_timeout=dispatch.task_timeout,
            worktree=dispatch.worktree,
            keep_pane=dispatch.keep_pane,
            herdr_target=dispatch.herdr_target,
            machine=dispatch.machine,
            rights=dispatch.rights,
        ))
        attempt_no = conn.execute(
            """SELECT COALESCE(MAX(attempt_no), 0) + 1
               FROM workflow_runs WHERE round_id = ? AND role = ?""",
            (round_row["id"], dispatch.role.value),
        ).fetchone()[0]
        run_id = db._new_id("run")
        input_sha = _input_sha(dispatch, working_dir)
        conn.execute(
            """INSERT INTO workflow_runs
               (id, workflow_id, round_id, role, attempt_no, task_id, status,
                input_sha256)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (run_id, workflow_id, round_row["id"], dispatch.role.value,
             attempt_no, task.id, input_sha),
        )
        db._append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=workflow_id,
            round_id=round_row["id"],
            run_id=run_id,
            event_type="run.created",
            idempotency_key=f"run.created:{run_id}",
            payload={
                "role": dispatch.role.value,
                "attempt_no": attempt_no,
                "task_id": task.id,
                "input_sha256": input_sha,
                "provider": dispatch.provider,
                "herdr_target": dispatch.herdr_target,
                "machine": dispatch.machine,
                **({"workorder_binding": workorder_binding} if workorder_binding is not None else {}),
            },
        ))
        if dispatch.role is WorkflowRole.EXECUTOR:
            conn.execute(
                "UPDATE workflow_rounds SET status = 'executing' WHERE id = ?",
                (round_row["id"],),
            )
            # Снимок дерева ДО запуска — база доказательства «этот запуск
            # изменил именно эти файлы» для no-diff проверки и безопасного
            # stage checkpoint.
            tree_snapshot = _executor_tree_snapshot(working_dir)
            dispatch_payload = {"task_id": task.id, "run_id": run_id}
            if tree_snapshot is not None:
                dispatch_payload["tree_snapshot"] = tree_snapshot
            workflow = _transition(
                conn, workflow, WorkflowStatus.EXECUTING,
                "executor.dispatched",
                dispatch_payload,
                round_id=round_row["id"],
            )
        else:
            workflow = _touch(
                conn, workflow, "reviewer.dispatched",
                {"task_id": task.id, "run_id": run_id},
                round_id=round_row["id"], run_id=run_id,
            )
        run_row = conn.execute(
            "SELECT * FROM workflow_runs WHERE id = ?", (run_id,)
        ).fetchone()
        round_row = conn.execute(
            "SELECT * FROM workflow_rounds WHERE id = ?", (round_row["id"],)
        ).fetchone()
        return WorkflowDispatchResult(
            workflow=db._row_to_workflow(workflow),
            round=db._row_to_workflow_round(round_row),
            run=db._row_to_workflow_run(run_row),
            task=task,
        )


def _open_external_run(conn: sqlite3.Connection, workflow: sqlite3.Row,
                       round_row: sqlite3.Row, dispatch: WorkflowTaskDispatch,
                       working_dir: str) -> WorkflowDispatchResult:
    """Hand the stage out: a run with the assignment and no queue task.

    The wait survives restarts (it is only rows) and holds no CLI process.
    """
    attempt_no = conn.execute(
        """SELECT COALESCE(MAX(attempt_no), 0) + 1
           FROM workflow_runs WHERE round_id = ? AND role = 'executor'""",
        (round_row["id"],),
    ).fetchone()[0]
    run_id = db._new_id("run")
    input_sha = _input_sha(dispatch, working_dir)
    assignment = dispatch.prompt.strip()
    conn.execute(
        """INSERT INTO workflow_runs
           (id, workflow_id, round_id, role, attempt_no, task_id, status,
            input_sha256, input_json, started_at)
           VALUES (?, ?, ?, 'executor', ?, NULL, 'awaiting_external', ?, ?, ?)""",
        (run_id, workflow["id"], round_row["id"], attempt_no, input_sha,
         db._json_dump({"execution_mode": "external", "assignment": assignment}),
         db._now()),
    )
    db._append_workflow_event(conn, WorkflowEventCreate(
        workflow_id=workflow["id"],
        round_id=round_row["id"],
        run_id=run_id,
        event_type="run.created",
        idempotency_key=f"run.created:{run_id}",
        payload={"role": "executor", "attempt_no": attempt_no,
                 "execution_mode": "external", "input_sha256": input_sha},
    ))
    conn.execute(
        "UPDATE workflow_rounds SET status = 'executing' WHERE id = ?",
        (round_row["id"],),
    )
    workflow = _transition(
        conn, workflow, WorkflowStatus.AWAITING_EXTERNAL, "external.requested",
        {"run_id": run_id, "attempt_no": attempt_no},
        round_id=round_row["id"],
    )
    run_row = conn.execute(
        "SELECT * FROM workflow_runs WHERE id = ?", (run_id,)
    ).fetchone()
    round_row = conn.execute(
        "SELECT * FROM workflow_rounds WHERE id = ?", (round_row["id"],)
    ).fetchone()
    return WorkflowDispatchResult(
        workflow=db._row_to_workflow(workflow),
        round=db._row_to_workflow_round(round_row),
        run=db._row_to_workflow_run(run_row),
        task=None,
    )


def request_external(workflow_id: str, expected_version: int) -> WorkflowInDB:
    """Hand the current stage out of PromptPilot (manual mode or a manual retry)."""
    workflow = db.get_workflow(workflow_id)
    if not workflow:
        raise db.WorkflowNotFoundError(workflow_id)
    if workflow.state_version != expected_version:
        raise db.WorkflowConflictError(
            f"workflow version is {workflow.state_version}, expected {expected_version}"
        )
    return _dispatch_configured_role(
        workflow, WorkflowRole.EXECUTOR, external=True
    ).workflow


def external_assignment(workflow_id: str) -> Optional[WorkflowExternalAssignment]:
    """The assignment of the current round's latest external run, if there is one."""
    with db._connect() as conn:
        workflow = _workflow_row(conn, workflow_id)
        if not workflow["current_round"]:
            return None
        round_row = _current_round_row(conn, workflow)
        run = conn.execute(
            """SELECT * FROM workflow_runs WHERE round_id = ? AND role = 'executor'
               AND input_json IS NOT NULL ORDER BY attempt_no DESC LIMIT 1""",
            (round_row["id"],),
        ).fetchone()
        stage = (conn.execute("SELECT * FROM workflow_stages WHERE id = ?",
                              (workflow["current_stage_id"],)).fetchone()
                 if workflow["current_stage_id"] else None)
    if not run:
        return None
    data = db._json_load(run["input_json"])
    if data.get("execution_mode") != "external":
        return None
    return WorkflowExternalAssignment(
        workflow_id=workflow_id, run_id=run["id"], round_no=round_row["round_no"],
        expected_version=workflow["state_version"], input_sha256=run["input_sha256"],
        attempt_no=run["attempt_no"], status=run["status"],
        stage_code=stage["code"] if stage else "", stage_title=stage["title"] if stage else "",
        assignment=data.get("assignment", ""),
    )


def submit_external_result(workflow_id: str,
                           submission: WorkflowExternalResult) -> WorkflowInDB:
    """Accept the result of an external stage; it goes on to gate and review.

    Handing a result in does not complete the stage: an independent review
    decides that, and may send the stage back out for revision.
    """
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, submission.expected_version)
        if WorkflowStatus(workflow["status"]) is not WorkflowStatus.AWAITING_EXTERNAL:
            raise db.WorkflowConflictError(
                "workflow is not waiting for an external result"
            )
        round_row = _current_round_row(conn, workflow)
        run = conn.execute(
            """SELECT * FROM workflow_runs WHERE round_id = ? AND role = 'executor'
               AND status = 'awaiting_external' ORDER BY attempt_no DESC LIMIT 1""",
            (round_row["id"],),
        ).fetchone()
        if not run:
            raise db.WorkflowConflictError("current round has no external assignment")
        if run["id"] != submission.run_id or run["input_sha256"] != submission.input_sha256:
            raise db.WorkflowConflictError("external assignment identity changed; load its actual assignment")
        if not submission.result.strip():
            raise db.WorkflowConflictError("external result cannot be blank")
        external = {"performer": submission.performer.strip(),
                    "comment": submission.comment.strip()}
        output = {"task_status": "completed", "result": submission.result,
                  "error": None, "verdict": "ГОТОВО", "external": external}
        output_json = db._json_dump(output)
        output_sha = hashlib.sha256(output_json.encode("utf-8")).hexdigest()
        conn.execute(
            """UPDATE workflow_runs SET status = 'completed', output_json = ?,
               output_sha256 = ?, completed_at = ? WHERE id = ?""",
            (output_json, output_sha, db._now(), run["id"]),
        )
        db._append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=workflow_id,
            round_id=round_row["id"],
            run_id=run["id"],
            event_type="run.completed",
            idempotency_key=f"run.completed:{run['id']}:external",
            payload={"execution_mode": "external", "output_sha256": output_sha},
        ))
        conn.execute(
            "UPDATE workflow_rounds SET status = 'gating' WHERE id = ?",
            (round_row["id"],),
        )
        workflow = _transition(
            conn, workflow, WorkflowStatus.GATING, "external.submitted",
            {"run_id": run["id"], "output_sha256": output_sha, **external},
            round_id=round_row["id"],
        )
        return db._row_to_workflow(workflow)


def record_gate(workflow_id: str,
                decision: WorkflowGateDecision) -> WorkflowInDB:
    # Manual decisions never act as cleanup proof for an automatic execution.
    with gate_execution.execution_lock(workflow_id) as acquired:
        if not acquired:
            raise db.WorkflowConflictError("gate execution is busy")
        with db._connect(immediate=True) as conn:
            db.require_gate_idle(conn, workflow_id)
            return _record_gate(conn, workflow_id, decision)


def _record_gate(conn: sqlite3.Connection, workflow_id: str,
                 decision: WorkflowGateDecision, *, execution_id=None, token=None) -> WorkflowInDB:
    if execution_id is None:
        db.require_gate_idle(conn, workflow_id)
    else:
        execution = db.active_gate_execution(conn, workflow_id)
        if (execution is None or execution["state"] != "SETTLED"
                or execution["execution_id"] != execution_id or execution["token"] != token
                or execution["admitted_version"] != decision.expected_version):
            raise db.WorkflowConflictError("automatic gate requires its SETTLED ownership token")
    workflow = _workflow_row(conn, workflow_id)
    _require_version(conn, workflow, decision.expected_version,
                     allow_gate_execution=True)
    if WorkflowStatus(workflow["status"]) is not WorkflowStatus.GATING:
        raise db.WorkflowConflictError("workflow is not waiting for gates")
    round_row = _current_round_row(conn, workflow)
    common = {
        "gate_id": decision.gate_id,
        "summary": decision.summary,
        "evidence": decision.evidence,
        "verdict": decision.verdict.value,
    }
    if execution_id is not None:
        common.update(execution_id=execution_id, scope_sha256=execution["scope_sha256"])
    if decision.verdict is GateVerdict.PASS:
        round_status = WorkflowRoundStatus.REVIEWING
        target = WorkflowStatus.REVIEWING
        event_type = "gate.passed"
    elif decision.verdict is GateVerdict.FAIL:
        round_status = WorkflowRoundStatus.REVISION_REQUIRED
        target = WorkflowStatus.REVISION_REQUIRED
        event_type = "gate.failed"
    else:
        round_status = WorkflowRoundStatus.FAILED
        target = WorkflowStatus.AWAITING_HUMAN
        event_type = "gate.human_required"
    conn.execute(
        "UPDATE workflow_rounds SET status = ? WHERE id = ?",
        (round_status.value, round_row["id"]),
    )
    workflow = _transition(
        conn, workflow, target, event_type, common,
        round_id=round_row["id"],
    )
    return db._row_to_workflow(workflow)


def _upsert_review_finding(conn: sqlite3.Connection, workflow_id: str,
                           round_no: int, finding) -> WorkflowFindingInDB:
    current = conn.execute(
        """SELECT * FROM workflow_findings
           WHERE workflow_id = ? AND fingerprint = ?""",
        (workflow_id, finding.fingerprint),
    ).fetchone()
    payload_json = db._json_dump(finding.payload)
    if current:
        reopened = (
            current["status"] in {
                FindingStatus.RESOLVED.value,
                FindingStatus.ACCEPTED_RISK.value,
            }
            and finding.status in {FindingStatus.OPEN, FindingStatus.REOPENED}
        )
        reopen_count = current["reopen_count"] + int(reopened)
        conn.execute(
            """UPDATE workflow_findings SET severity = ?, category = ?,
               title = ?, status = ?, last_seen_round = ?, reopen_count = ?,
               payload_json = ? WHERE id = ?""",
            (finding.severity.value, finding.category, finding.title,
             finding.status.value, round_no, reopen_count, payload_json,
             current["id"]),
        )
        finding_id = current["id"]
        event_type = "finding.reopened" if reopened else "finding.updated"
    else:
        finding_id = db._new_id("finding")
        conn.execute(
            """INSERT INTO workflow_findings
               (id, workflow_id, fingerprint, severity, category, title,
                status, first_seen_round, last_seen_round, reopen_count,
                payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
            (finding_id, workflow_id, finding.fingerprint,
             finding.severity.value, finding.category, finding.title,
             finding.status.value, round_no, round_no, payload_json),
        )
        event_type = "finding.created"
    digest_payload = {
        "round_no": round_no,
        "fingerprint": finding.fingerprint,
        "severity": finding.severity.value,
        "status": finding.status.value,
        "payload": finding.payload,
    }
    digest = hashlib.sha256(
        db._json_dump(digest_payload).encode("utf-8")
    ).hexdigest()
    db._append_workflow_event(conn, WorkflowEventCreate(
        workflow_id=workflow_id,
        event_type=event_type,
        idempotency_key=f"review.finding:{workflow_id}:{digest}",
        payload={"finding_id": finding_id, **digest_payload},
    ))
    row = conn.execute(
        "SELECT * FROM workflow_findings WHERE id = ?", (finding_id,)
    ).fetchone()
    return db._row_to_workflow_finding(row)


def _advance_after_stage(conn, workflow, round_row, common,
                         extra: dict = None, cleanup: dict = None):
    """Перевод завершённой стадии дальше: следующая — в executing с новым
    раундом (миссия queued), иначе миссия завершается.

    Вызывается ТОЛЬКО после успешного чекпоинта (когда он был назначен):
    переход следующей стадии становится виден воркеру лишь за барьером.
    Параллельный актор, уже проведший миссию дальше, не дублируется.
    """
    workflow = _workflow_row(conn, workflow["id"])
    if WorkflowStatus(workflow["status"]) is not WorkflowStatus.AWAITING_HUMAN:
        return workflow  # барьер уже завершён, миссия проведена дальше
    extra = extra or {}
    def move(target, event, payload, *, round_id):
        if cleanup is None:
            return _transition(conn, workflow, target, event, payload, round_id=round_id)
        cleanup['target'] = target.value
        cleanup['memory_stage'] = current_stage['id'] if current_stage else None
        return _touch(conn, workflow, event,
                      {**payload, 'checkpoint_cleanup_generation': cleanup['generation']}, round_id=round_id)
    current_stage = None
    if workflow["current_stage_id"]:
        current_stage = conn.execute(
            "SELECT * FROM workflow_stages WHERE id=?",
            (workflow["current_stage_id"],),
        ).fetchone()
    if not current_stage:
        return move(
            WorkflowStatus.COMPLETED, "review.passed",
            {**common, **extra}, round_id=round_row["id"],
        )
    # Acceptance is durable only after the checkpoint barrier succeeds.
    # Keep stage notes available during failures/restarts, and delete only
    # this stage's notes in the same transaction as the successful advance.
    if cleanup is None:
        conn.execute(
            "DELETE FROM workflow_memory WHERE workflow_id=? AND scope_stage=?",
            (workflow["id"], current_stage["id"]),
        )
    next_stage = conn.execute(
        """SELECT * FROM workflow_stages
           WHERE workflow_id=? AND position>? AND status='pending'
           ORDER BY position LIMIT 1""",
        (workflow["id"], current_stage["position"]),
    ).fetchone()
    if next_stage:
        conn.execute(
            """UPDATE workflow_stages SET status='executing',
               started_at=? WHERE id=?""",
            (db._now(), next_stage["id"]),
        )
        conn.execute(
            "UPDATE workflows SET current_stage_id=? WHERE id=?",
            (next_stage["id"], workflow["id"]),
        )
        new_round = _insert_round(
            conn, workflow["id"], workflow["current_round"] + 1,
            base_sha=round_row["candidate_sha"],
            stage_id=next_stage["id"],
        )
        workflow = _workflow_row(conn, workflow["id"])
        return move(
            WorkflowStatus.QUEUED,
            "stage.advanced",
            {"completed_stage_id": current_stage["id"],
             "completed_stage_code": current_stage["code"],
             "next_stage_id": next_stage["id"],
             "next_stage_code": next_stage["code"], **extra},
            round_id=new_round["id"],
        )
    return move(
        WorkflowStatus.COMPLETED,
        "review.passed",
        {**common, "final_stage_id": current_stage["id"],
         "final_stage_code": current_stage["code"], **extra},
        round_id=round_row["id"],
    )


def record_review(workflow_id: str,
                  decision: WorkflowReviewDecision) -> WorkflowInDB:
    # Чекпоинт — барьер: пока он не завершён, следующая стадия недоступна
    # (миссия остаётся у человека), вердикт повторно не применяется.
    checkpoint_deferred = None
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, decision.expected_version)
        if WorkflowStatus(workflow["status"]) is not WorkflowStatus.AWAITING_HUMAN:
            raise db.WorkflowConflictError(
                "workflow is not waiting for a manual review verdict"
            )
        round_row = _current_round_row(conn, workflow)
        reviewer = conn.execute(
            """SELECT * FROM workflow_runs WHERE round_id = ?
               AND role = 'reviewer' AND status = 'completed'
               ORDER BY attempt_no DESC LIMIT 1""",
            (round_row["id"],),
        ).fetchone()
        if not reviewer:
            raise db.WorkflowConflictError(
                "current round has no completed reviewer run"
            )
        gate = conn.execute(
            """SELECT 1 FROM workflow_events WHERE workflow_id = ?
               AND round_id = ? AND event_type = 'gate.passed'""",
            (workflow_id, round_row["id"]),
        ).fetchone()
        if not gate:
            raise db.WorkflowConflictError("current round has no passed gate")
        if _pending_stage_checkpoint(conn, workflow_id):
            raise db.WorkflowConflictError(
                "stage checkpoint is pending — complete it via human "
                "resume before applying another verdict"
            )

        for finding in decision.findings:
            _upsert_review_finding(
                conn, workflow_id, round_row["round_no"], finding
            )

        common = {
            "verdict": decision.verdict.value,
            "summary": decision.summary,
            "finding_count": len(decision.findings),
            "reviewer_output_sha256": reviewer["output_sha256"],
        }
        if decision.verdict is ReviewVerdict.PASS:
            blockers = conn.execute(
                """SELECT COUNT(*) FROM workflow_findings
                   WHERE workflow_id = ? AND severity IN ('blocker', 'high')
                   AND status IN ('open', 'reopened')""",
                (workflow_id,),
            ).fetchone()[0]
            if blockers:
                raise db.WorkflowConflictError(
                    f"review cannot pass with {blockers} open blocker/high findings"
                )
            external_run = conn.execute(
                """SELECT * FROM workflow_runs WHERE round_id=? AND role='executor'
                   ORDER BY attempt_no DESC LIMIT 1""", (round_row["id"],),
            ).fetchone()
            external_result = bool(
                external_run and external_run["status"] == "completed"
                and external_run["task_id"] is None
                and (db._json_load(external_run["input_json"]) or {}).get("execution_mode") == "external"
                and (db._json_load(external_run["output_json"]) or {}).get("external") is not None
                and hashlib.sha256(external_run["output_json"].encode("utf-8")).hexdigest()
                    == external_run["output_sha256"]
            )
            if external_result:
                # Accept the submitted text, not any files currently in the repo.
                # A taskless external run has no attributable repository diff.
                check_dir = workflow["repository_path"]
                run_changes = {"available": False, "changed": [], "unknown": False}
                common["external_result_run_id"] = external_run["id"]
                common["external_result_sha256"] = external_run["output_sha256"]
            else:
                # No-diff привязан к конкретному executor run: PASS без
                # доказанных изменений данного запуска — холостой исход; чужая
                # заранее существовавшая грязь автопассом не считается.
                # Проверки происхождения выполняются и при allow_no_diff:
                # явное подтверждение «принимаю без изменений» не может
                # подтверждать НЕИЗВЕСТНУЮ базу рана.
                executor_task = _latest_completed_executor_with_run(
                    conn, round_row["id"])
                check_dir = (
                    (executor_task["worktree_path"]
                     or executor_task["working_dir"])
                    if executor_task else workflow["repository_path"])
                snapshot = (
                    _executor_before_snapshot(
                        conn, round_row["id"], executor_task["run_id"])
                    if executor_task else None)
                run_changes = _executor_run_changes(
                    check_dir, snapshot, round_row["base_sha"])
                if run_changes["available"] and snapshot is None:
                    workflow = _touch(
                        conn, workflow, "review.diff_origin_unknown",
                        {
                            "reason": (
                                "База рана неизвестна: снимок дерева до запуска "
                                "исполнителя отсутствует (легаси-раунд), "
                                "доказать ни отсутствие изменений, ни их "
                                "происхождение нельзя. Авто-PASS запрещён; "
                                "явное allow_no_diff неизвестное не "
                                "подтверждает. Перезапустите раунд (resume) — "
                                "новый запуск получит снимок старта"
                            ),
                            "round_no": round_row["round_no"],
                            "changed_sample": run_changes["changed"][:20],
                        },
                        round_id=round_row["id"],
                        run_id=reviewer["id"],
                    )
                    return db._row_to_workflow(workflow)
                if run_changes["available"] and run_changes["unknown"]:
                    workflow = _touch(
                        conn, workflow, "review.diff_origin_unknown",
                        {
                            "reason": (
                                "Ревьюер дал PASS, в дереве есть изменения "
                                f"({len(run_changes['changed'])} путей), но "
                                "доказать, что их сделал именно этот запуск "
                                "исполнителя, нельзя (снимок до запуска "
                                "либо итоговый снимок обрезан или недоступен). Неизвестное происхождение требует "
                                "человека; перезапустите раунд (resume)"
                            ),
                            "round_no": round_row["round_no"],
                            "changed_sample": run_changes["changed"][:20],
                        },
                        round_id=round_row["id"],
                        run_id=reviewer["id"],
                    )
                    return db._row_to_workflow(workflow)
                if (run_changes["available"] and not run_changes["changed"]
                        and not decision.allow_no_diff):
                    workflow = _touch(
                        conn, workflow, "review.no_diff",
                        {
                            "reason": (
                                "Ревьюер дал PASS, но данный запуск "
                                "исполнителя не изменил ни одного файла "
                                "(сравнение с снимком до запуска: diff пуст). "
                                "Холостой PASS запрещён: проверьте работу "
                                "исполнителя или подтвердите приём без "
                                "изменений явно (allow_no_diff)"
                            ),
                            "round_no": round_row["round_no"],
                        },
                        round_id=round_row["id"],
                        run_id=reviewer["id"],
                    )
                    return db._row_to_workflow(workflow)
            conn.execute(
                """UPDATE workflow_rounds SET status = 'completed',
                   completed_at = ?, summary_json = ? WHERE id = ?""",
                (db._now(), db._json_dump(common), round_row["id"]),
            )
            current_stage = None
            if workflow["current_stage_id"]:
                current_stage = conn.execute(
                    "SELECT * FROM workflow_stages WHERE id=?",
                    (workflow["current_stage_id"],),
                ).fetchone()
            if current_stage:
                conn.execute(
                    """UPDATE workflow_stages SET status='completed',
                       completed_at=?, summary_json=? WHERE id=?""",
                    (db._now(), db._json_dump(common), current_stage["id"]),
                )
                db._append_workflow_event(conn, WorkflowEventCreate(
                    workflow_id=workflow_id,
                    round_id=round_row["id"],
                    event_type="stage.completed",
                    idempotency_key=f"stage.completed:{current_stage['id']}:{round_row['id']}",
                    payload={"stage_id": current_stage["id"],
                             "stage_code": current_stage["code"], **common},
                ))
                # Stage checkpoint — барьер: коммит ТОЛЬКО доказанно
                # изменённых данным run'ом файлов этапа (частичный коммит
                # с pathspec, без add -A). Пока барьер не завершён,
                # миссия НЕ уходит в очередь: следующая стадия недоступна
                # воркеру, вердикт повторно не применяется. Флаг
                # automation.stage_checkpoint, по умолчанию ВЫКЛ.
                if (not external_result and _config_for(db._row_to_workflow(workflow))
                        .automation.stage_checkpoint):
                    spec = db._json_load(current_stage["spec_json"]) or {}
                    checkpoint_deferred = {
                        "workflow_id": workflow["id"],
                        "stage_id": current_stage["id"],
                        "stage_code": current_stage["code"],
                        "check_dir": check_dir,
                        "changed": list(run_changes["changed"]),
                        "allowed": list(spec.get("allowed_paths") or []),
                        "common": common,
                    }
                    checkpoint_paths = sorted({
                        path for path in run_changes["changed"]
                        if not checkpoint_deferred["allowed"] or
                        _paths_within(path, checkpoint_deferred["allowed"])
                    })
                    checkpoint_deferred["checkpoint_paths"] = checkpoint_paths
                    checkpoint_deferred["run_id"] = reviewer["id"]
                    try:
                        checkpoint_deferred["reviewed"] = stage_checkpoint.reviewed(
                            check_dir, checkpoint_paths, _file_sig)
                    except (stage_checkpoint.CheckpointError, OSError, subprocess.SubprocessError) as exc:
                        checkpoint_deferred["reviewed"] = None
                        checkpoint_deferred["reviewed_error"] = str(exc)[:400]
                    db._append_workflow_event(conn, WorkflowEventCreate(
                        workflow_id=workflow_id,
                        round_id=round_row["id"],
                        run_id=reviewer["id"],
                        event_type="stage.checkpoint_pending",
                        idempotency_key=(
                            f"stage.checkpoint_pending:{current_stage['id']}"
                            f":{db._now()}"),
                        payload=dict(checkpoint_deferred,
                                      run_id=reviewer["id"]),
                    ))
                    workflow = _workflow_row(conn, workflow_id)
            if checkpoint_deferred is None:
                workflow = _advance_after_stage(
                    conn, workflow, round_row, common)
        elif decision.verdict is ReviewVerdict.REVISION_REQUIRED:
            conn.execute(
                """UPDATE workflow_rounds SET status = 'revision_required',
                   completed_at = ?, summary_json = ? WHERE id = ?""",
                (db._now(), db._json_dump(common), round_row["id"]),
            )
            workflow = _transition(
                conn, workflow, WorkflowStatus.REVISION_REQUIRED,
                "review.revision_required", common,
                round_id=round_row["id"],
            )
        else:
            workflow = _touch(
                conn, workflow, "review.human_required", common,
                round_id=round_row["id"], run_id=reviewer["id"],
            )
        result = db._row_to_workflow(workflow)
    if checkpoint_deferred is not None:
        with db._connect() as conn:
            pending = _pending_stage_checkpoint(conn, workflow_id)
        if pending is not None:
            result = _complete_pending_checkpoint(
                workflow_id, result.state_version, pending, {}, resume=False)
    return result


def _revision_budget(raw_config: dict, stage: dict) -> int:
    planning = raw_config.get("planning") or {}
    explicit = planning.get("max_revisions_per_stage")
    if explicit is not None:
        return int(explicit)
    return int(stage.get("max_revision_rounds") or WorkflowConfig().planning.max_revisions_per_stage)


def human_input(workflow_id: str,
                action: WorkflowHumanInput) -> WorkflowInDB:
    # The note is recorded next to the decision text and later rendered into
    # the next executor/reviewer prompt (see _operator_notes).
    with db._connect() as conn:
        db.require_gate_idle(conn, workflow_id)
    said = {"text": action.text}
    if action.note.strip():
        said["note"] = action.note.strip()
    # Барьер чекпоинта: resume при висящем чекпоинте сначала ПОВТОРЯЕТ его
    # (git-операции вне транзакции) и только после успеха проводит миссию
    # дальше; иначе миссия остаётся у человека. Обычный resume мимо
    # незавершённого чекпоинта запрещён.
    if action.restart_checkpoint and action.resume:
        raise db.WorkflowConflictError("restart_checkpoint and resume are mutually exclusive")
    with db._connect() as conn:
        cleanup_probe = checkpoint_cleanup.active(conn, workflow_id)
    if cleanup_probe:
        if not action.resume or action.restart_checkpoint:
            raise db.WorkflowConflictError('finish the owned checkpoint cleanup before another decision')
        result = checkpoint_cleanup.retry(workflow_id, action.expected_version, manual=True, said=said)
        with db._connect() as conn:
            still_pending = checkpoint_cleanup.active(conn, workflow_id)
        if still_pending or cleanup_probe.get('accepted') or result.status is not WorkflowStatus.AWAITING_HUMAN:
            return result
        action = action.model_copy(update={'expected_version': result.state_version})
    if action.resume or action.restart_checkpoint:
        with db._connect() as conn:
            probe = _pending_stage_checkpoint(conn, workflow_id)
        if probe is not None:
            if action.restart_checkpoint:
                return _restart_pending_checkpoint(workflow_id, action, said, probe)
            return _resume_pending_checkpoint(workflow_id, action, said,
                                              probe)
        if action.restart_checkpoint:
            raise db.WorkflowConflictError("workflow has no pending checkpoint")
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, action.expected_version)
        state = WorkflowStatus(workflow["status"])
        if state not in {
            WorkflowStatus.AWAITING_HUMAN,
            WorkflowStatus.REVISION_REQUIRED,
        }:
            raise db.WorkflowConflictError(
                f"workflow is not waiting for human input: {state.value}"
            )
        round_row = (
            _current_round_row(conn, workflow)
            if workflow["current_round"] else None
        )
        if not action.resume:
            workflow = _touch(
                conn, workflow, "human.input",
                {**said, "resume": False},
                round_id=round_row["id"] if round_row else None,
            )
            return db._row_to_workflow(workflow)
        if round_row is None:
            raise db.WorkflowConflictError(
                "planning failure must be retried with planner dispatch"
            )

        revision_context = (
            state is WorkflowStatus.REVISION_REQUIRED
            or round_row["status"] == WorkflowRoundStatus.REVISION_REQUIRED.value
        )
        if revision_context:
            next_round = workflow["current_round"] + 1
            current_stage = None
            if workflow["current_stage_id"]:
                current_stage = conn.execute(
                    "SELECT * FROM workflow_stages WHERE id=?",
                    (workflow["current_stage_id"],),
                ).fetchone()
            revision_limit_reason = None
            if current_stage:
                spec = db._json_load(current_stage["spec_json"])
                configured_limit = _revision_budget(db._json_load(workflow["config_json"]), spec)
                revision_count = conn.execute(
                    """SELECT COUNT(*) FROM workflow_rounds
                       WHERE stage_id=? AND status='revision_required'""",
                    (current_stage["id"],),
                ).fetchone()[0]
                revision_limit_reason = {
                    **said, "stage_id": current_stage["id"],
                    "stage_code": current_stage["code"],
                    "max_revision_rounds": int(configured_limit),
                }
            else:
                # Planless workflows have no stage row, but config.stage can
                # still carry a revision budget. It used to be ignored here,
                # so the executor/auditor loop ran unbounded (issue #88:
                # 14+ rounds with max_revision_rounds=6).
                stage_cfg = (db._json_load(workflow["config_json"]).get("stage") or {})
                configured_limit = _revision_budget(db._json_load(workflow["config_json"]), stage_cfg)
                revision_count = conn.execute(
                    """SELECT COUNT(*) FROM workflow_rounds
                       WHERE workflow_id=? AND status='revision_required'""",
                    (workflow["id"],),
                ).fetchone()[0]
                revision_limit_reason = {
                    **said,
                    "max_revision_rounds": int(configured_limit),
                }
            if revision_count >= int(configured_limit):
                if state is WorkflowStatus.AWAITING_HUMAN:
                    return _keep_refused_note(
                        conn, workflow, said, round_row, "stage_revisions")
                workflow = _transition(
                    conn, workflow, WorkflowStatus.AWAITING_HUMAN,
                    "limit.stage_revisions",
                    revision_limit_reason,
                    round_id=round_row["id"],
                )
                return db._row_to_workflow(workflow)
            if not _check_round_budget(conn, workflow, next_round):
                if state is WorkflowStatus.AWAITING_HUMAN:
                    return _keep_refused_note(
                        conn, workflow, said, round_row, "max_rounds")
                workflow = _transition(
                    conn, workflow, WorkflowStatus.AWAITING_HUMAN,
                    "limit.max_rounds",
                    {
                        **said,
                        "max_rounds": _max_automated_rounds(workflow),
                        "refused_round": next_round,
                    },
                    round_id=round_row["id"],
                )
                return db._row_to_workflow(workflow)
            new_round = _insert_round(
                conn, workflow_id, next_round,
                base_sha=round_row["candidate_sha"],
                stage_id=workflow["current_stage_id"],
            )
            workflow = _workflow_row(conn, workflow_id)
            workflow = _transition(
                conn, workflow, WorkflowStatus.QUEUED, "human.resumed",
                {
                    **said,
                    "new_round": next_round,
                    "previous_round": round_row["round_no"],
                },
                round_id=new_round["id"],
            )
        else:
            conn.execute(
                """UPDATE workflow_rounds SET status = 'pending',
                   completed_at = NULL WHERE id = ?""",
                (round_row["id"],),
            )
            workflow = _transition(
                conn, workflow, WorkflowStatus.QUEUED, "human.resumed",
                {**said, "same_round": round_row["round_no"]},
                round_id=round_row["id"],
            )
        return db._row_to_workflow(workflow)


def _restart_pending_checkpoint(workflow_id, action, said, pending):
    if not action.checkpoint_head or not action.text.strip():
        raise db.WorkflowConflictError("checkpoint restart requires observed HEAD and reason")
    owned = {}
    generation = checkpoint_cleanup.new_generation()

    def validate(conn):
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, action.expected_version)
        if (WorkflowStatus(workflow["status"]) is not WorkflowStatus.AWAITING_HUMAN
                or _pending_stage_checkpoint(conn, workflow_id) != pending):
            raise db.WorkflowConflictError("checkpoint restart state/identity changed")
        return workflow

    with db._connect() as conn:
        validate(conn)

    @contextmanager
    def admit():
        with db._connect(immediate=True) as conn:
            owned.update(conn=conn, workflow=validate(conn))
            yield

    try:
        with stage_checkpoint.restart(pending, action.checkpoint_head, admit) as proof:
            conn, workflow = owned["conn"], owned["workflow"]
            round_row = _current_round_row(conn, workflow)
            conn.execute("UPDATE workflow_rounds SET status='revision_required' WHERE id=?",
                         (round_row["id"],))
            conn.execute("""UPDATE workflow_stages SET status='executing',
                            completed_at=NULL, summary_json=NULL WHERE id=?""",
                         (pending["stage_id"],))
            workflow = _touch(conn, workflow, "stage.checkpoint_invalidated", {
                    **said, **proof, "pending_seq": pending["pending_seq"],
                    "stage_code": pending["stage_code"], "old_pass_revoked": True,
                }, round_id=round_row["id"])
            if said.get("note"):
                db._append_workflow_event(conn, WorkflowEventCreate(
                    workflow_id=workflow_id, round_id=round_row["id"],
                    event_type="human.input",
                    idempotency_key=f"human.input:checkpoint-restart:{pending['pending_seq']}",
                    payload={**said, "checkpoint_restart": True},
                ))
            owned['cleanup_binding']=checkpoint_cleanup.hold(conn,workflow,generation,pending,None,
                target=WorkflowStatus.REVISION_REQUIRED.value,accepted=False)
            owned['cleanup_version']=workflow['state_version']
        checkpoint_cleanup.register(generation,lambda:None,lambda:True,binding=owned['cleanup_binding'])
        return checkpoint_cleanup.finish(workflow_id,generation,expected_version=owned['cleanup_version'])
    except stage_checkpoint.CheckpointCleanupError as exc:
        with db._connect(immediate=True) as conn:
            workflow=_workflow_row(conn,workflow_id)
            held=checkpoint_cleanup.active(conn,workflow_id)
            if held is not None and held.get('generation')!=generation:
                raise db.WorkflowConflictError('checkpoint restart cleanup ownership changed') from exc
            if held is None:
                workflow=validate(conn)
            if WorkflowStatus(workflow['status']) not in TERMINAL_STATES:
                workflow=_touch(conn,workflow,'checkpoint.restart.cleanup_failed',
                    dict(generation=generation,reason=str(exc)[:800]))
            if held is None:
                owned['cleanup_binding']=checkpoint_cleanup.hold(conn,workflow,generation,pending,None,
                    target=WorkflowStatus.AWAITING_HUMAN.value,accepted=False)
            result=db._row_to_workflow(workflow)
        checkpoint_cleanup.register(generation,exc.cleanup,exc.ready,binding=owned['cleanup_binding'])
        return result
    except stage_checkpoint.CheckpointError as exc:
        raise db.WorkflowConflictError(str(exc)) from exc


def _resume_pending_checkpoint(workflow_id: str,
                               action: WorkflowHumanInput,
                               said: dict, pending: dict) -> WorkflowInDB:
    return _complete_pending_checkpoint(
        workflow_id, action.expected_version, pending, said, resume=True)


def _complete_pending_checkpoint(workflow_id, expected_version, pending, said, *, resume):
    owned = {"version": expected_version}
    cleanup = {"generation": checkpoint_cleanup.new_generation()}

    def record_note(conn, workflow):
        if resume and said.get("note"):
            db._append_workflow_event(conn, WorkflowEventCreate(
                workflow_id=workflow_id,
                round_id=_current_round_row(conn, workflow)["id"],
                event_type="human.input",
                idempotency_key=f"human.input:checkpoint:{pending['pending_seq']}:{expected_version}",
                payload={**said, "resume": True, "checkpoint_pending": True},
            ))

    def validate(conn, version):
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, version)
        if WorkflowStatus(workflow["status"]) is not WorkflowStatus.AWAITING_HUMAN:
            raise db.WorkflowConflictError("workflow is not waiting for checkpoint")
        if not pending or _pending_stage_checkpoint(conn, workflow_id) != pending:
            raise db.WorkflowConflictError("pending checkpoint identity changed")
        return workflow

    # Reject stale/terminal requests before even creating private Git intent.
    with db._connect() as conn:
        validate(conn, expected_version)

    def claim():
        with db._connect(immediate=True) as conn:
            workflow = validate(conn, expected_version)
            workflow = _touch(conn, workflow, "stage.checkpoint_claimed", {
                "pending_seq": pending["pending_seq"],
                "stage_code": pending["stage_code"],
            }, round_id=_current_round_row(conn, workflow)["id"])
            record_note(conn, workflow)
            owned["version"] = workflow["state_version"]

    @contextmanager
    def admit():
        # Only publication and the lifecycle commit hold the SQLite writer.
        # Cancellation during object preparation invalidates this admission.
        with db._connect(immediate=True) as conn:
            workflow = validate(conn, owned["version"])
            owned.update(conn=conn, workflow=workflow,
                         round=_current_round_row(conn, workflow))
            yield

    try:
        context = _stage_checkpoint_commit(
            workflow_id, pending["stage_code"], pending["check_dir"],
            pending["changed"], pending["allowed"], pending=pending,
            claim=claim, admit=admit)
        if context is False:
            raise stage_checkpoint.CheckpointError("checkpoint preparation failed")
        with context as sha:
            conn, workflow, round_row = owned["conn"], owned["workflow"], owned["round"]
            db._append_workflow_event(conn, WorkflowEventCreate(
                workflow_id=workflow_id, round_id=round_row["id"],
                event_type="stage.checkpoint",
                idempotency_key=f"stage.checkpoint:{pending['pending_seq']}",
                payload={"stage_code": pending["stage_code"], "sha": sha,
                         "pending_seq": pending["pending_seq"],
                         "files": pending.get("checkpoint_paths", [])},
            ))
            if resume:
                workflow = _touch(conn, workflow, "human.resumed", {
                    **said, "checkpoint_resumed": True,
                    "stage_code": pending["stage_code"],
                }, round_id=round_row["id"])
            workflow = _advance_after_stage(
                conn, workflow, round_row, pending.get("common") or {},
                extra={"after_checkpoint": True, "checkpoint_resumed": resume}, cleanup=cleanup)
            owned['cleanup_binding']=checkpoint_cleanup.hold(conn, workflow, cleanup['generation'], pending, sha,
                target=cleanup['target'], memory_stage=cleanup.get('memory_stage'))
            owned['cleanup_version'] = workflow['state_version']
        # Acceptance committed with index/ref fences held; readiness is still
        # blocked in the durable cleanup marker until every resource closes.
        checkpoint_cleanup.register(cleanup['generation'], lambda: None, lambda: True,binding=owned['cleanup_binding'])
        return checkpoint_cleanup.finish(workflow_id, cleanup['generation'],
                                         expected_version=owned['cleanup_version'])
    except stage_checkpoint.CheckpointBusyError as exc:
        raise db.WorkflowConflictError(str(exc)) from exc
    except (stage_checkpoint.CheckpointError, OSError, subprocess.SubprocessError) as exc:
        with db._connect(immediate=True) as conn:
            workflow = _workflow_row(conn, workflow_id)
            held = checkpoint_cleanup.active(conn, workflow_id)
            if held is not None:
                if held.get('generation') != cleanup['generation']:
                    raise db.WorkflowConflictError('checkpoint cleanup ownership changed') from exc
                if WorkflowStatus(workflow['status']) not in TERMINAL_STATES:
                    workflow = _touch(conn, workflow, 'checkpoint.cleanup.failed', {
                        'generation': cleanup['generation'], 'reason': str(exc)[:800]})
            else:
                workflow = validate(conn, owned['version'])
                record_note(conn, workflow)
                workflow = _touch(conn, workflow, 'stage.checkpoint_failed', {
                    **said, 'stage_code': pending['stage_code'], 'reason': str(exc)[:800],
                }, round_id=_current_round_row(conn, workflow)['id'])
                if isinstance(exc, stage_checkpoint.CheckpointCleanupError):
                    owned['cleanup_binding']=checkpoint_cleanup.hold(conn, workflow, cleanup['generation'], pending, None,
                        target=WorkflowStatus.AWAITING_HUMAN.value, accepted=False)
            result = db._row_to_workflow(workflow)
        if isinstance(exc, stage_checkpoint.CheckpointCleanupError):
            checkpoint_cleanup.register(cleanup['generation'], exc.cleanup, exc.ready,binding=owned['cleanup_binding'])
        return result


def _keep_refused_note(conn: sqlite3.Connection, workflow: sqlite3.Row,
                       said: dict, round_row: sqlite3.Row,
                       limit: str) -> WorkflowInDB:
    """A resume refused by an exhausted limit must not swallow the note.

    The workflow stays where it is, but the operator's words are journaled
    so the run that eventually follows (after the limit is raised) gets them.
    """
    if "note" not in said:
        return db._row_to_workflow(workflow)
    workflow = _touch(
        conn, workflow, "human.input",
        {**said, "resume": True, "refused_by_limit": limit},
        round_id=round_row["id"],
    )
    return db._row_to_workflow(workflow)


def cancel_workflow(workflow_id: str,
                    expected_version: int) -> WorkflowInDB:
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        _require_version(conn, workflow, expected_version, allow_gate_execution=True, allow_elicitation=True, allow_checkpoint_cleanup=True)
        state = WorkflowStatus(workflow["status"])
        if state in TERMINAL_STATES:
            raise db.WorkflowConflictError(
                f"workflow is already terminal: {state.value}"
            )
        linked = conn.execute(
            """SELECT t.id, t.status, r.id AS run_id FROM workflow_runs r
               JOIN tasks t ON t.id = r.task_id
               WHERE r.workflow_id = ? AND t.status IN
               ('pending', 'rate_limited', 'running')""",
            (workflow_id,),
        ).fetchall()
        for item in linked:
            if item["status"] == "running":
                conn.execute(
                    """INSERT OR REPLACE INTO settings (key, value)
                       VALUES (?, '1')""",
                    (f"cancel_task:{item['id']}",),
                )
            else:
                conn.execute(
                    """UPDATE tasks SET status = 'cancelled', completed_at = ?
                       WHERE id = ?""",
                    (db._now(), item["id"]),
                )
            conn.execute(
                "UPDATE workflow_runs SET status = 'cancelled' WHERE id = ?",
                (item["run_id"],),
            )
        planner_task = conn.execute(
            """SELECT t.id, t.status FROM workflow_plans p
               JOIN tasks t ON t.id=p.planner_task_id
               WHERE p.workflow_id=? AND t.status IN
               ('pending','rate_limited','running')""",
            (workflow_id,),
        ).fetchone()
        if planner_task:
            if planner_task["status"] == "running":
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                    (f"cancel_task:{planner_task['id']}",),
                )
            else:
                conn.execute(
                    """UPDATE tasks SET status='cancelled', completed_at=?
                       WHERE id=?""",
                    (db._now(), planner_task["id"]),
                )
            conn.execute(
                "UPDATE workflow_plans SET status='cancelled', updated_at=? WHERE workflow_id=?",
                (db._now(), workflow_id),
            )
        conn.execute(
            """UPDATE workflow_runs SET status = 'cancelled', completed_at = ?
               WHERE workflow_id = ? AND status = 'awaiting_external'""",
            (db._now(), workflow_id),
        )
        round_row = None
        if workflow["current_round"]:
            round_row = _current_round_row(conn, workflow)
            conn.execute(
                """UPDATE workflow_rounds SET status = 'cancelled',
                   completed_at = ? WHERE id = ?""",
                (db._now(), round_row["id"]),
            )
        workflow = _transition(
            conn, workflow, WorkflowStatus.CANCELLED, "workflow.cancelled",
            {"linked_tasks": [item["id"] for item in linked]
             + ([planner_task["id"]] if planner_task else [])},
            round_id=round_row["id"] if round_row else None,
        )
        return db._row_to_workflow(workflow)


def import_history(workflow_id: str,
                   history: WorkflowHistoryImport) -> WorkflowInDB:
    """Import pre-orchestrator evidence while preserving provenance labels."""
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        payload = history.model_dump(mode="json", exclude={"expected_version"})
        key = f"history.imported:{workflow_id}:{history.idempotency_key}"
        existing = conn.execute(
            "SELECT * FROM workflow_events WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if existing:
            if existing["payload_json"] != db._json_dump(payload):
                raise db.WorkflowConflictError(
                    "history idempotency key was reused with different content"
                )
            return db._row_to_workflow(workflow)
        _require_version(conn, workflow, history.expected_version)
        if WorkflowStatus(workflow["status"]) is not WorkflowStatus.DRAFT:
            raise db.WorkflowConflictError(
                "history can only be imported into a draft workflow"
            )

        seen = set()
        for historical_round in history.rounds:
            if historical_round.status not in {
                WorkflowRoundStatus.COMPLETED,
                WorkflowRoundStatus.REVISION_REQUIRED,
                WorkflowRoundStatus.FAILED,
                WorkflowRoundStatus.CANCELLED,
            }:
                raise db.WorkflowConflictError(
                    "historical rounds must have a terminal status"
                )
            if historical_round.round_no in seen:
                raise db.WorkflowConflictError(
                    f"duplicate historical round {historical_round.round_no}"
                )
            seen.add(historical_round.round_no)
            summary = {
                "historical": True,
                "source": history.source,
                "summary": historical_round.summary,
                "metrics": historical_round.metrics,
            }
            round_row = _insert_round(
                conn,
                workflow_id,
                historical_round.round_no,
                base_sha=historical_round.base_sha,
                status=historical_round.status,
                candidate_sha=historical_round.candidate_sha,
                audit_sha=historical_round.audit_sha,
                summary=summary,
                historical=True,
            )
            for index, fact in enumerate(historical_round.facts):
                db._append_workflow_event(conn, WorkflowEventCreate(
                    workflow_id=workflow_id,
                    round_id=round_row["id"],
                    event_type="history.fact_imported",
                    idempotency_key=(
                        f"history.fact:{workflow_id}:{history.idempotency_key}:"
                        f"{historical_round.round_no}:{index}"
                    ),
                    payload={
                        "round_no": historical_round.round_no,
                        **fact.model_dump(mode="json"),
                    },
                ))

        workflow = _workflow_row(conn, workflow_id)
        workflow = _touch(
            conn,
            workflow,
            "history.imported",
            payload,
        )
        # _touch creates a version-derived key; append the caller's stable key
        # as an alias event so a replay after other metadata edits is still
        # recognized by the explicit idempotency check above.
        db._append_workflow_event(conn, WorkflowEventCreate(
            workflow_id=workflow_id,
            event_type="history.import_marker",
            idempotency_key=key,
            payload=payload,
        ))
        return db._row_to_workflow(workflow)


def _config_for(workflow: WorkflowInDB | sqlite3.Row) -> WorkflowConfig:
    raw = (
        db._json_load(workflow["config_json"])
        if isinstance(workflow, sqlite3.Row)
        else workflow.config
    )
    return WorkflowConfig.model_validate(raw or {})


_ANY_STAGE = object()


def _latest_run_output(workflow_id: str, role: WorkflowRole,
                       *, before_round: int = None, stage_id=_ANY_STAGE) -> str:
    with db._connect() as conn:
        params: list[object] = [workflow_id, role.value]
        round_filter = ""
        if before_round is not None:
            round_filter = " AND rd.round_no < ?"
            params.append(before_round)
        if stage_id is not _ANY_STAGE:
            # IS also matches a workflow without a plan, whose rounds have no stage.
            round_filter += " AND rd.stage_id IS ?"
            params.append(stage_id)
        row = conn.execute(
            f"""SELECT r.output_json FROM workflow_runs r
                JOIN workflow_rounds rd ON rd.id = r.round_id
                WHERE r.workflow_id = ? AND r.role = ?
                  AND r.status = 'completed'{round_filter}
                ORDER BY rd.round_no DESC, r.attempt_no DESC LIMIT 1""",
            params,
        ).fetchone()
    if not row:
        return "(нет: это первый раунд)"
    output = db._json_load(row["output_json"])
    return output.get("result") or output.get("error") or "(пустой отчёт)"


def _latest_gate_evidence(workflow_id: str, *, before_round: int = None) -> str:
    with db._connect() as conn:
        params: list[object] = [workflow_id]
        round_filter = ""
        if before_round is not None:
            round_filter = " AND rd.round_no <= ?"
            params.append(before_round)
        row = conn.execute(
            f"""SELECT e.payload_json FROM workflow_events e
                LEFT JOIN workflow_rounds rd ON rd.id = e.round_id
                WHERE e.workflow_id = ? AND e.event_type IN
                  ('gate.passed', 'gate.failed'){round_filter}
                ORDER BY e.seq DESC LIMIT 1""",
            params,
        ).fetchone()
    if not row:
        return "(gate ещё не выполнялся)"
    payload = db._json_load(row["payload_json"])
    summary = payload.get("summary") or payload.get("verdict") or "gate"
    evidence = payload.get("evidence") or []
    return summary + ("\n" + "\n".join(evidence) if evidence else "")


def _previous_stage_results(workflow: WorkflowInDB, limit: int = 3000) -> str:
    """What the stages already completed produced (their accepted executor reports)."""
    stages = [stage for stage in db.list_workflow_stages(workflow.id)
              if stage.status.value == "completed"]
    if not stages:
        return "(нет: это первый этап)"
    with db._connect() as conn:
        blocks = []
        for stage in stages:
            row = conn.execute(
                """SELECT r.output_json FROM workflow_runs r
                   JOIN workflow_rounds rd ON rd.id = r.round_id
                   WHERE rd.stage_id = ? AND r.role = 'executor' AND r.status = 'completed'
                   ORDER BY rd.round_no DESC, r.attempt_no DESC LIMIT 1""",
                (stage.id,),
            ).fetchone()
            report = (db._json_load(row["output_json"]).get("result") if row else "") or "(нет отчёта)"
            blocks.append(f"{stage.code} {stage.title}:\n{report[:limit]}")
    return "\n\n".join(blocks)


def _stage_review_output(workflow: WorkflowInDB) -> str:
    """The last review of an earlier round of the SAME stage — its remarks.

    previous_review reaches across stages (the PASS report of the stage
    before); a person doing this stage must not read that as remarks.
    """
    with db._connect() as conn:
        current = conn.execute(
            "SELECT stage_id FROM workflow_rounds WHERE workflow_id = ? AND round_no = ?",
            (workflow.id, workflow.current_round),
        ).fetchone()
        if not current or not current["stage_id"]:
            return _latest_run_output(workflow.id, WorkflowRole.REVIEWER,
                                      before_round=workflow.current_round)
        row = conn.execute(
            """SELECT r.output_json FROM workflow_runs r
               JOIN workflow_rounds rd ON rd.id = r.round_id
               WHERE r.workflow_id = ? AND rd.stage_id = ? AND rd.round_no < ?
                 AND r.role = 'reviewer' AND r.status = 'completed'
               ORDER BY rd.round_no DESC, r.attempt_no DESC LIMIT 1""",
            (workflow.id, current["stage_id"], workflow.current_round),
        ).fetchone()
    if not row:
        return "(нет: это первая попытка этапа)"
    output = db._json_load(row["output_json"])
    return output.get("result") or output.get("error") or "(пустой отчёт)"

_ROLE_DISPATCH_EVENT = {
    WorkflowRole.EXECUTOR: "executor.dispatched",
    WorkflowRole.REVIEWER: "reviewer.dispatched",
}
# Events that journal a human decision and may carry a note for the agents.
_OPERATOR_NOTE_EVENTS = (
    "human.input", "human.resumed", "limit.stage_revisions", "limit.max_rounds", "elicit.answered",
)


_SNAPSHOT_MAX_PATHS = 2000


def _file_sig(path: str) -> str:
    """SHA256 всего файла + размер; для симлинка хешируется сама ссылка."""
    import hashlib
    h = hashlib.sha256()
    size = 0
    try:
        if os.path.islink(path):
            target = os.fsencode(os.readlink(path))
            return "sha256:" + hashlib.sha256(target).hexdigest() + ":link"
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                h.update(chunk)
    except OSError:
        return "unreadable"
    return f"sha256:{h.hexdigest()}:{size}"


def _porcelain_dirty(check_dir: str):
    """(dict путь→сигнатура, truncated) незакоммиченного по git status."""
    def run_git(args):
        try:
            return subprocess.run(
                ["git", "-C", check_dir, *args],
                capture_output=True, text=True, timeout=30,
                encoding="utf-8", errors="surrogateescape",
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    status = run_git(["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    if status is None or status.returncode != 0:
        return None, False
    dirty = {}
    truncated = False
    entries = iter((status.stdout or "").split("\0"))
    for line in entries:
        if len(line) < 4:
            continue
        xy, path = line[:2], line[3:]
        old_path = next(entries, None) if "R" in xy or "C" in xy else None
        if old_path and "R" in xy:
            dirty[old_path] = "D"
        if any(0xD800 <= ord(c) <= 0xDFFF for c in path) or (old_path is None and ("R" in xy or "C" in xy)):
            dirty["__unverifiable_path__"] = "unreadable"
            continue
        if not path:
            continue
        if len(dirty) >= _SNAPSHOT_MAX_PATHS:
            truncated = True
            break
        if xy[1] == "D" or xy == "D " or xy == "DD":
            dirty[path] = "D"
            continue
        try:
            dirty[path] = _file_sig(os.path.join(check_dir, path))
        except OSError:
            dirty[path] = "unreadable"
    return dirty, truncated


def _git_head(check_dir: str):
    try:
        out = subprocess.run(
            ["git", "-C", check_dir, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15, errors="replace",
        )
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _executor_tree_snapshot(check_dir: str):
    """Снимок дерева ДО запуска исполнителя: HEAD + сигнатуры грязи.

    Доказательная база no-diff: после рана сравнение показывает, что изменил
    ИМЕННО этот запуск; чужая заранее существовавшая грязь работой
    исполнителя не считается. None — каталог не git (проверка неприменима).
    """
    dirty, truncated = _porcelain_dirty(check_dir)
    if dirty is None:
        return None
    return {"head": _git_head(check_dir), "dirty": dirty,
            "truncated": truncated}


def _executor_run_changes(check_dir: str, snapshot, base_sha=None):
    """Что доказанно изменил данный запуск исполнителя (снимок до/после).

    Возвращает dict:
      available=False — не git: проверка неприменима;
      changed=[paths] — изменённые/новые пути + файлы коммитов после головы
        снимка;
      unknown=True — изменения есть, но приписать их именно этому запуску
        нельзя (легаси-раунд без снимка или обрезанный снимок) → человек.
    """
    def run_git(args):
        try:
            return subprocess.run(
                ["git", "-C", check_dir, *args],
                capture_output=True, text=True, timeout=30,
                errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    dirty_now, truncated = _porcelain_dirty(check_dir)
    if dirty_now is None:
        directory = os.path.abspath(check_dir)
        known_git = snapshot is not None
        while not known_git:
            known_git = os.path.lexists(os.path.join(directory, ".git"))
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
        return {"available": known_git, "changed": [], "unknown": known_git}
    head_now = _git_head(check_dir)

    if snapshot is None:
        changed = set(dirty_now)
        from_sha = base_sha or head_now
        committed = (run_git(["diff", "--name-only", f"{from_sha}...HEAD"])
                     if from_sha else None)
        if committed is not None and committed.returncode == 0:
            changed.update(l.strip() for l in committed.stdout.splitlines()
                           if l.strip())
        return {"available": True, "changed": sorted(changed),
                "unknown": True}

    changed = {p for p, sig in dirty_now.items()
               if snapshot.get("dirty", {}).get(p) != sig}
    changed.update(set(snapshot.get("dirty", {})) - set(dirty_now))
    snap_head = snapshot.get("head")
    unknown = bool(truncated or snapshot.get("truncated") or not snap_head or not head_now)
    signatures = [*dirty_now.values(), *snapshot.get("dirty", {}).values()]
    unknown = unknown or any(not isinstance(sig, str) or (sig != "D" and not sig.startswith("sha256:")) for sig in signatures)
    if snap_head and head_now and snap_head != head_now:
        ancestry = run_git(["merge-base", "--is-ancestor", snap_head, head_now])
        unknown = unknown or ancestry is None or ancestry.returncode != 0
        committed = run_git(["diff", "--name-only",
                             "-z", snap_head, head_now])
        if committed is not None and committed.returncode == 0:
            changed.update(path for path in committed.stdout.split("\0") if path)
        else:
            unknown = True
    return {"available": True, "changed": sorted(changed), "unknown": unknown}


def _executor_before_snapshot(conn, round_id: str, run_id: str):
    """Снимок дерева ДО рана (run_id в payload события).

    Приоритет — снимок фактического старта рана (run.snapshot: воркер
    пишет его в уже созданном worktree непосредственно перед запуском
    агента). Диспатч-снимок старше и может не описывать дерево старта:
    между диспатчем и стартом воркера ветка успела уйти. Легаси-раунды
    без run.snapshot продолжают сравниваться с диспатч-снимком.
    """
    for event_type in ("run.snapshot", "executor.dispatched"):
        rows = conn.execute(
            """SELECT payload_json FROM workflow_events
               WHERE round_id = ? AND event_type = ?
               ORDER BY seq DESC LIMIT 20""",
            (round_id, event_type),
        ).fetchall()
        for row in rows:
            payload = db._json_load(row["payload_json"], {})
            if payload.get("run_id") == run_id:
                snap = payload.get("tree_snapshot")
                if snap is not None:
                    return snap
    return None


def record_run_snapshot(task_id: int, run_dir: str) -> None:
    """Снимок дерева на фактическом старте рана — доказательная база
    no-diff/чекпоинта. Вызывает воркер после создания worktree, ДО
    запуска агента. Телеметрия: любая неудача не ломает запуск рана.
    """
    try:
        with db._connect() as conn:
            run = conn.execute(
                """SELECT id, round_id, workflow_id FROM workflow_runs
                   WHERE task_id = ? AND role = 'executor'
                     AND status IN ('pending', 'running')
                   ORDER BY attempt_no DESC LIMIT 1""",
                (task_id,),
            ).fetchone()
            if not run:
                return
            snap = _executor_tree_snapshot(run_dir)
            if snap is None:
                return
            db._append_workflow_event(conn, WorkflowEventCreate(
                workflow_id=run["workflow_id"],
                round_id=run["round_id"],
                run_id=run["id"],
                event_type="run.snapshot",
                idempotency_key=f"run.snapshot:{run['id']}:{db._now()}",
                payload={"task_id": task_id, "run_id": run["id"],
                         "run_dir": run_dir, "tree_snapshot": snap},
            ))
    except Exception as exc:  # noqa: BLE001 — не вносить падение в запуск
        print(f"  !! run.snapshot #{task_id}: {exc}", flush=True)


def _pending_stage_checkpoint(conn, workflow_id: str):
    """Висящий чекпоинт стадии: stage.checkpoint_pending для текущей
    стадии, после которого нет успешного stage.checkpoint того же кода.

    Пока он есть, следующая стадия недоступна (барьер): миссия не уходит
    в очередь, вердикт повторно не применяется; выход — resume, который
    повторяет чекпоинт.
    """
    workflow = conn.execute(
        "SELECT current_stage_id FROM workflows WHERE id = ?",
        (workflow_id,),
    ).fetchone()
    if not workflow or not workflow["current_stage_id"]:
        return None
    pending = conn.execute(
        """SELECT seq, payload_json FROM workflow_events
           WHERE workflow_id = ? AND event_type = 'stage.checkpoint_pending'
           ORDER BY seq DESC LIMIT 1""",
        (workflow_id,),
    ).fetchone()
    if not pending:
        return None
    payload = db._json_load(pending["payload_json"], {})
    if payload.get("stage_id") != workflow["current_stage_id"]:
        return None
    done = conn.execute(
        """SELECT payload_json FROM workflow_events
           WHERE workflow_id = ? AND event_type IN ('stage.checkpoint', 'stage.checkpoint_invalidated')
             AND seq > ?
           ORDER BY seq""",
        (workflow_id, pending["seq"]),
    ).fetchall()
    for row in done:
        if (db._json_load(row["payload_json"], {}).get("stage_code")
                == payload.get("stage_code")):
            return None
    payload["pending_seq"] = int(pending["seq"])
    return payload


def _latest_completed_executor_with_run(conn, round_id: str):
    """(worktree_path, working_dir, run_id) последнего завершённого рана."""
    return conn.execute(
        """SELECT t.worktree_path AS worktree_path, t.working_dir AS working_dir,
                  r.id AS run_id
           FROM workflow_runs r JOIN tasks t ON t.id = r.task_id
           WHERE r.round_id = ? AND r.role = 'executor'
             AND r.status = 'completed'
           ORDER BY r.attempt_no DESC LIMIT 1""",
        (round_id,),
    ).fetchone()


def _paths_within(path: str, allowed: list) -> bool:
    """Путь принадлежит allowed_paths стадии (префикс по границе каталога)."""
    p = (path or "").replace(chr(92), "/").rstrip("/")
    for prefix in allowed or []:
        a = (prefix or "").replace(chr(92), "/").rstrip("/")
        if not a:
            continue
        if p == a or p.startswith(a + "/"):
            return True
    return False


def _stage_checkpoint_commit(workflow_id: str, stage_code: str,
                             check_dir: str, changed_paths: list,
                             allowed_paths: list, *, pending: dict, claim, admit):
    """Create the publication context; admission and lifecycle are caller-owned."""
    return stage_checkpoint.publish(pending, _file_sig, claim, admit)

_WINDOW_ALL_DAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}


def _utcnow():
    """Единая точка времени для окон/бэкоффов — мокается в тестах."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _window_days(raw) -> set:
    """Дни окна: "weekdays"/"будни", "weekend"/"выходные", нет = все дни;
    иначе список mon..sun (посторонние игнорируются, пусто = все дни)."""
    if raw is None:
        return set(_WINDOW_ALL_DAYS)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("weekdays", "будни", "будни (пн–пт)"):
            return {"mon", "tue", "wed", "thu", "fri"}
        if low in ("weekend", "выходные", "выходные (сб–вс)"):
            return {"sat", "sun"}
        return set(_WINDOW_ALL_DAYS)
    if isinstance(raw, (list, tuple, set)):
        allowed = {str(d).strip().lower()[:3] for d in raw} & _WINDOW_ALL_DAYS
        return allowed or set(_WINDOW_ALL_DAYS)
    return set(_WINDOW_ALL_DAYS)


def _parse_window_item(item: dict):
    """Разобрать запись dispatch_window: (from_min, to_min, allowed_days,
    tz_offset_minutes) или None при кривом формате."""
    if not isinstance(item, dict):
        return None
    try:
        item = WorkflowRoleConfig(dispatch_window=[item]).dispatch_window[0]
        fh, fm = str(item.get("from", "0:0")).split(":")[:2]
        th, tm = str(item.get("to", "0:0")).split(":")[:2]
        offset = int(item.get("tz_offset_hours", 0)) * 60
    except (ValueError, TypeError):
        return None
    return (
        int(fh) * 60 + int(fm),
        int(th) * 60 + int(tm),
        _window_days(item.get("days")),
        offset,
    )


def _dispatch_window_allows(role_config, now=None) -> "tuple[bool, str | None]":
    """Можно ли диспатчить роль сейчас.

    Возвращает (внутри_окна, "HH:MM UTC" следующего открытия). Окна без
    записей не ограничивают; tz_offset_hours=0 (дефолт) — интервалы UTC.
    Поиск ближайшего открытия — полный недельный цикл (0..7 дней): окно
    «понедельник 09:00–17:00» в пятницу вечером обязано ЗАПРЕЩАТЬ до
    понедельника, а не разворачиваться в «разрешено».
    """
    windows = getattr(role_config, "dispatch_window", None)
    if not windows:
        return True, None
    from datetime import timedelta
    now = now or _utcnow()
    from datetime import timezone
    now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    best_open = None
    day_names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    parsed = [w for w in (_parse_window_item(item) for item in windows) if w]
    if len(parsed) != len(windows):
        return False, "исправления конфигурации окна"
    for start, end, allowed, offset in parsed:
        local = now + timedelta(minutes=offset)
        local_min = local.hour * 60 + local.minute
        today = day_names[local.weekday()]
        yesterday = day_names[(local.weekday() - 1) % 7]
        if start <= end:
            if start <= local_min < end and today in allowed:
                return True, None
        elif ((today in allowed and local_min >= start)
              or (yesterday in allowed and local_min < end)):
            return True, None
        for day_shift in range(0, 8):
            candidate_local = (local + timedelta(days=day_shift)).replace(
                hour=start // 60, minute=start % 60, second=0, microsecond=0)
            if day_shift == 0 and local_min >= start:
                continue
            if day_names[candidate_local.weekday()] not in allowed:
                continue
            candidate_utc = candidate_local - timedelta(minutes=offset)
            if best_open is None or candidate_utc < best_open:
                best_open = candidate_utc
            break
    if best_open is None:
        return False, "исправления конфигурации окна"
    return False, best_open.strftime("%H:%M UTC")


def _defer_review_until_window(workflow, until: str) -> bool:
    """Записать review.deferred (один раз на момент until) и вернуть True."""
    with db._connect(immediate=True) as conn:
        row = conn.execute(
            """SELECT payload_json FROM workflow_events
               WHERE workflow_id = ? AND event_type = 'review.deferred'
               ORDER BY seq DESC LIMIT 1""",
            (workflow.id,),
        ).fetchone()
        payload = db._json_load(row["payload_json"], {}) if row else {}
        if payload.get("until") == until:
            return True
        workflow_row = _workflow_row(conn, workflow.id)
        round_row = (
            _current_round_row(conn, workflow_row)
            if workflow_row["current_round"] else None
        )
        _touch(
            conn, workflow_row, "review.deferred",
            {
                "until": until,
                "reason": (
                    "Текущее время вне окна диспатча ревьюера "
                    "(roles.reviewer.dispatch_window) — ревью отложено до "
                    f"{until} вместо ручного тоггла auto_dispatch_reviewer"
                ),
            },
            round_id=round_row["id"] if round_row else None,
        )
    return True


def _latest_event_seq(conn: sqlite3.Connection, workflow_id: str,
                      event_type: str, round_id: str = None) -> int:
    """Newest seq of one event type, independent of how long the journal is."""
    sql = """SELECT COALESCE(MAX(seq), 0) FROM workflow_events
             WHERE workflow_id = ? AND event_type = ?"""
    params = [workflow_id, event_type]
    if round_id is not None:
        sql += " AND round_id = ?"
        params.append(round_id)
    return int(conn.execute(sql, params).fetchone()[0])


def _operator_notes(workflow_id: str, role: WorkflowRole) -> list[str]:
    """Operator notes this role has not been shown yet, oldest first.

    A note rides along with a human decision (human_input). Each role gets it
    once, in its first run after the note was written: that run is where the
    operator's correction applies, and repeating it forever would pile old
    instructions onto every later round.
    """
    with db._connect() as conn:
        since = _latest_event_seq(conn, workflow_id, _ROLE_DISPATCH_EVENT[role])
        marks = ",".join("?" * len(_OPERATOR_NOTE_EVENTS))
        rows = conn.execute(
            f"""SELECT payload_json FROM workflow_events
                WHERE workflow_id = ? AND seq > ? AND event_type IN ({marks})
                ORDER BY seq""",
            (workflow_id, since, *_OPERATOR_NOTE_EVENTS),
        ).fetchall()
    notes = []
    for row in rows:
        note = str(db._json_load(row["payload_json"], {}).get("note") or "").strip()
        if note and note not in notes:
            notes.append(note)
    return notes


def _operator_notes_block(notes: list[str]) -> str:
    return "\n\n".join(notes) if notes else "(нет)"


def resolve_role_provider(workflow, role_name: str, now=None) -> str | None:
    """Провайдер роли по окнам времени и дням недели («дешёвые часы»).

    roles.<role>.provider_windows = [{"provider": str,
        "window": {"from": "HH:MM", "to": "HH:MM", "tz_offset_hours": int,
                   "days": "weekdays"|"weekend"|"all"|["mon".."sun"]}}].
    Активное окно (учитывая переход через полночь) определяет провайдера;
    ночное окно принадлежит дню СТАРТА (раннее утро до `to` засчитывается,
    если в days есть вчерашний день). Первое совпавшее окно по порядку
    выигрывает; вне всех окон и без окон — обычный roles.<role>.provider.
    """
    from datetime import timedelta
    from datetime import timezone as _tz

    role = (workflow.config or {}).get("roles", {}).get(role_name) or {}
    windows = role.get("provider_windows") or []
    fallback = role.get("provider")
    if not windows:
        return fallback
    now = now or datetime.now(_tz.utc)
    now = now.replace(tzinfo=_tz.utc) if now.tzinfo is None else now.astimezone(_tz.utc)
    day_names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    for item in windows:
        if not isinstance(item, dict):
            continue
        window = item.get("window") or {}
        local_dt = now + timedelta(hours=window.get("tz_offset_hours", 3))
        today = day_names[local_dt.weekday()]
        yesterday = day_names[(local_dt.weekday() - 1) % 7]
        local = local_dt.hour * 60 + local_dt.minute
        try:
            fh, fm = str(window.get("from", "0:0")).split(":")[:2]
            th, tm = str(window.get("to", "0:0")).split(":")[:2]
        except (ValueError, TypeError):
            continue
        allowed = _window_days(window.get("days"))
        start = int(fh) * 60 + int(fm)
        end = int(th) * 60 + int(tm)
        if start <= end:
            inside = start <= local < end and today in allowed
        else:
            inside = ((today in allowed and local >= start)
                      or (yesterday in allowed and local < end))
        if inside and item.get("provider"):
            return item["provider"]
    return fallback


def _context_block(text: str, kind: str) -> str:
    """Sections of the role context that ``text`` does not place itself."""
    parts = []
    for name in _ROLE_CONTEXT[kind]:
        placeholders, section = _CONTEXT_SECTIONS[name]
        if not any("{{" + item + "}}" in text for item in placeholders):
            parts.append(section)
    if kind == "reviewer" and not _has_audit_contract(text):
        parts.append(AUDIT_CONTRACT_PLACEHOLDER)
    if not parts:
        return ""
    return ("<контекст-этапа>\nЭти разделы добавил PromptPilot к заданию этапа.\n\n"
            + "\n\n".join(parts) + "\n</контекст-этапа>")


def _has_audit_contract(text: str) -> bool:
    return (AUDIT_CONTRACT_PLACEHOLDER in text
            or AUDIT_RESPONSE_CONTRACT.strip() in text)


def _place_audit_contract(text: str, role: WorkflowRole) -> str:
    """Put the auditor's answer format into a reviewer prompt exactly once."""
    if role is not WorkflowRole.REVIEWER or AUDIT_RESPONSE_CONTRACT.strip() in text:
        return text.replace(AUDIT_CONTRACT_PLACEHOLDER, "")
    head, placed, tail = text.partition(AUDIT_CONTRACT_PLACEHOLDER)
    if not placed:
        return text
    return (head + AUDIT_RESPONSE_CONTRACT.strip()
            + tail.replace(AUDIT_CONTRACT_PLACEHOLDER, ""))


def _render_role_prompt(workflow: WorkflowInDB, role: WorkflowRole,
                        template: str, *, external: bool = False) -> str:
    from .declared_gates import display as display_gate
    round_no = workflow.current_round
    stage_row = (
        db.get_workflow_stage(workflow.current_stage_id)
        if workflow.current_stage_id else None
    )
    stage = (
        stage_row.model_dump(mode="json")
        if stage_row else (workflow.config.get("stage") or {})
    )
    values = {
        "objective": workflow.objective,
        "repository_path": workflow.repository_path,
        "candidate_branch": workflow.candidate_branch,
        "round_no": str(round_no),
        "stage_code": str(stage.get("code") or ""),
        "stage_title": str(stage.get("title") or ""),
        "stage_goal": str(stage.get("objective") or stage.get("goal") or workflow.objective),
        "stage_label": (f"{stage.get('code') or ''} {stage.get('title') or ''}".strip()
                        or "единственный этап workflow"),
        "allowed_paths": "\n".join(stage.get("allowed_paths") or []) or "(не ограничены планом)",
        "deliverables": "\n".join(stage.get("deliverables") or []) or "(см. цель этапа)",
        "previous_review": _latest_run_output(
            workflow.id, WorkflowRole.REVIEWER, before_round=round_no
        ),
        "executor_report": _latest_run_output(
            workflow.id, WorkflowRole.EXECUTOR
        ),
        "gate_evidence": _latest_gate_evidence(
            workflow.id, before_round=round_no
        ),
        "acceptance_gates": "\n".join(display_gate(item) for item in (stage.get("acceptance_gates") or [])) or "(нет автоматических)",
        "previous_stages": _previous_stage_results(workflow),
        "stage_review": _stage_review_output(workflow),
        "open_findings": json.dumps([
            {
                "fingerprint": finding.fingerprint,
                "severity": finding.severity.value,
                "category": finding.category,
                "title": finding.title,
                "status": finding.status.value,
                "payload": finding.payload,
            }
            for finding in db.list_workflow_findings(workflow.id)
            if finding.status in {FindingStatus.OPEN, FindingStatus.REOPENED}
        ], ensure_ascii=False, indent=2),
    }
    notes = _operator_notes(workflow.id, role)
    values["human_input"] = _operator_notes_block(notes)
    values = {name: _context_text(value) for name, value in values.items()}
    stage_text = ""
    if stage_row:
        stage_text = (
            stage_row.executor_prompt
            if role is WorkflowRole.EXECUTOR else stage_row.reviewer_prompt
        ) or ""
    base = stage_text or (DEFAULT_EXTERNAL_PROMPT if external else template) or (
        DEFAULT_EXECUTOR_PROMPT
        if role is WorkflowRole.EXECUTOR else DEFAULT_REVIEWER_PROMPT
    )
    builtin = not (stage_text or template)
    # A stage text or custom template supplements the role: PromptPilot adds
    # the context and answer format it does not place itself. The built-in
    # templates already carry every section.
    block = "" if builtin else _context_block(base, role.value)
    rendered = base.rstrip() + "\n\n" + block if block else base
    rendered = _place_audit_contract(rendered, role)
    # Placeholders are filled in one pass, so a report quoting "{{...}}" is
    # left as written.
    placed_by_template = "{{human_input}}" in rendered
    places_executor_report = "{{executor_report}}" in rendered
    rendered = re.sub(r"\{\{([a-z_]+)\}\}",
                      lambda match: values.get(match.group(1), match.group(0)), rendered)
    # Only a run of this same stage: the first round of the next stage has
    # another goal and other allowed paths, so its predecessor's report is
    # not a session to resume.
    previous_executor = _latest_run_output(
        workflow.id, WorkflowRole.EXECUTOR, stage_id=workflow.current_stage_id)
    if (role is WorkflowRole.EXECUTOR
            and previous_executor != "(нет: это первый раунд)"
            and not places_executor_report):
        # A resumed executor may run in a fresh CLI session. Give it the prior
        # result as context; the repository remains the source of truth.
        if len(previous_executor) > 12000:
            previous_executor = "[Начало отчёта опущено]\n" + previous_executor[-12000:]
        rendered = rendered.rstrip() + (
            "\n\n<предыдущий-запуск-исполнителя>\n"
            "Это отчёт предыдущей сессии того же workflow. Проверь его выводы "
            "по Git и фактическому состоянию проекта.\n"
            + _context_text(previous_executor)
            + "\n</предыдущий-запуск-исполнителя>"
        )
    # A template may place the notes itself; otherwise they go last, marked
    # as outranking the round's instructions — the same rule as a task note.
    if notes and not placed_by_template:
        rendered = (
            rendered.rstrip()
            + "\n\n<указания-оператора>\n"
            "Это написал человек, возобновляя работу, и это главнее инструкций "
            "выше.\n"
            + _context_text(_operator_notes_block(notes))
            + "\n</указания-оператора>"
        )
    if role is WorkflowRole.REVIEWER:
        handed_in = _latest_external_output(workflow)
        if handed_in is not None:
            rendered += EXTERNAL_REVIEW_NOTICE.format(
                performer=_context_text(handed_in.get("performer") or "not specified"),
                comment=_context_text(handed_in.get("comment") or "none"),
            )
    return rendered.strip()


def _latest_external_output(workflow: WorkflowInDB) -> Optional[dict]:
    """performer/comment of the current round's result, if it was handed in."""
    with db._connect() as conn:
        row = conn.execute(
            """SELECT r.output_json FROM workflow_runs r
               JOIN workflow_rounds rd ON rd.id = r.round_id
               WHERE r.workflow_id = ? AND rd.round_no = ? AND r.role = 'executor'
                 AND r.status = 'completed'
               ORDER BY r.attempt_no DESC LIMIT 1""",
            (workflow.id, workflow.current_round),
        ).fetchone()
    if not row:
        return None
    return db._json_load(row["output_json"]).get("external")


def _current_stage_external(workflow: WorkflowInDB) -> bool:
    stage = (db.get_workflow_stage(workflow.current_stage_id)
             if workflow.current_stage_id else None)
    if stage is not None:
        return stage.execution_mode is WorkflowExecutionMode.EXTERNAL
    return (workflow.config.get("stage") or {}).get("execution_mode") == "external"


def _dispatch_configured_role(workflow: WorkflowInDB,
                              role: WorkflowRole, *,
                              external: bool = False) -> WorkflowDispatchResult:
    config = _config_for(workflow)
    role_config = (
        config.roles.executor
        if role is WorkflowRole.EXECUTOR else config.roles.reviewer
    )
    provider = resolve_role_provider(workflow, role.value)
    if not external and provider == "herdr-session" and not role_config.herdr_target:
        raise ValueError(
            f"autonomous {role.value} using herdr-session needs herdr_target"
        )
    return dispatch_task(workflow.id, WorkflowTaskDispatch(
        expected_version=workflow.state_version,
        role=role,
        execution_mode=(WorkflowExecutionMode.EXTERNAL if external
                        else WorkflowExecutionMode.AUTOMATIC),
        prompt=_render_role_prompt(
            workflow, role, role_config.prompt_template, external=external
        ),
        provider=provider,
        priority=role_config.priority,
        max_retries=role_config.max_retries,
        skip_permissions=role_config.skip_permissions,
        model=role_config.model,
        effort=role_config.effort,
        working_dir=workflow.repository_path,
        worktree=role_config.worktree,
        keep_pane=role_config.keep_pane,
        herdr_target=role_config.herdr_target,
        machine=role_config.machine,
        task_timeout=role_config.task_timeout,
        rights=role_config.rights,
    ))


def _run_gate_commands(workflow: WorkflowInDB, *, snapshot=None) -> WorkflowGateDecision:
    owned_snapshot = snapshot is not None
    if snapshot is None:
        with db._connect() as conn:
            snapshot = gate_execution.snapshot(conn, workflow)
    gate = WorkflowConfig.model_validate({"gate": snapshot["gate"]}).gate
    commands = snapshot["commands"]
    evidence: list[str] = []
    if not gate.enabled:
        return WorkflowGateDecision(
            expected_version=workflow.state_version,
            verdict=GateVerdict.PASS,
            gate_id="automatic-gate",
            summary="Gate отключён настройками",
            evidence=[],
        )
    if snapshot.get("validation_errors"):
        return WorkflowGateDecision(
            expected_version=workflow.state_version, verdict=GateVerdict.HUMAN_REQUIRED,
            gate_id="automatic-gate", summary="Declared gate preflight failed before execution",
            evidence=snapshot["validation_errors"],
        )
    if not commands:
        # Включённый гейт без единой команды раньше «проходил» автоматически.
        # Это конфигурационная ошибка, а не успех.
        return WorkflowGateDecision(
            expected_version=workflow.state_version,
            verdict=GateVerdict.HUMAN_REQUIRED,
            gate_id="automatic-gate",
            summary=(
                "Гейт включён, но не настроено ни одной deterministic-команды"
            ),
            evidence=[
                "Добавьте gate.commands (или acceptance_gates в стадии плана) "
                "— либо явно выключите gate.enabled, если проверки не нужны",
            ],
        )
    if not os.path.isdir(snapshot["cwd"]):
        return WorkflowGateDecision(
            expected_version=workflow.state_version, verdict=GateVerdict.HUMAN_REQUIRED,
            gate_id="automatic-gate", summary="Gate working directory does not exist",
            evidence=["Validation failed before entering any process factory"],
        )
    failures = 0
    for index, (command, argv) in enumerate(zip(commands, snapshot["argv"]), start=1):
        if owned_snapshot and (index > 1 or "inputs" in snapshot):
            with db._connect() as conn:
                current = db.get_workflow(workflow.id, conn=conn)
                unchanged = (current is not None and current.status is WorkflowStatus.GATING
                             and current.state_version == workflow.state_version
                             and gate_execution.snapshot(conn, current) == snapshot)
            if not unchanged:
                return WorkflowGateDecision(
                    expected_version=workflow.state_version, verdict=GateVerdict.HUMAN_REQUIRED,
                    gate_id="automatic-gate", summary="Gate context changed; remaining commands stopped",
                    evidence=evidence,
                )
        try:
            # The shell can exit while descendants retain captured pipes or
            # keep editing the checkout. Retain its private lifetime boundary
            # through output collection and clean it on success and timeout.
            completed = run_owned(
                argv,
                cwd=snapshot["cwd"],
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
                capture_output=True,
                text=True,
                timeout=gate.timeout_seconds,
                errors="replace",
            )
            output = ((completed.stdout or "") + (completed.stderr or ""))[-4000:]
            evidence.append(
                f"[{index}] exit={completed.returncode}: {command}\n{output}".rstrip()
            )
            if completed.returncode:
                failures += 1
            if completed.returncode and gate.stop_on_failure:
                from .workflow_progress import external_diagnostic
                diagnostic = external_diagnostic(output)
                return WorkflowGateDecision(
                    expected_version=workflow.state_version,
                    verdict=GateVerdict.FAIL,
                    gate_id="automatic-gate",
                    summary=diagnostic["summary"] if diagnostic else
                        f"Команда gate #{index} завершилась с кодом {completed.returncode}",
                    evidence=evidence,
                )
        except subprocess.TimeoutExpired:
            evidence.append(
                f"[{index}] timeout={gate.timeout_seconds}s: {command}"
            )
            return WorkflowGateDecision(
                expected_version=workflow.state_version,
                verdict=GateVerdict.FAIL,
                gate_id="automatic-gate",
                summary=f"Команда gate #{index} превысила timeout",
                evidence=evidence,
            )
        # Any other exception after entering run_owned can mean a child was
        # created or close failed. The journal owner conservatively marks UNKNOWN.
    if failures:
        return WorkflowGateDecision(
            expected_version=workflow.state_version,
            verdict=GateVerdict.FAIL,
            gate_id="automatic-gate",
            summary=f"Команд gate с ошибкой: {failures} из {len(commands)}",
            evidence=evidence,
        )
    return WorkflowGateDecision(
        expected_version=workflow.state_version,
        verdict=GateVerdict.PASS,
        gate_id="automatic-gate",
        summary=f"Пройдено команд gate: {len(commands)}",
        evidence=evidence,
    )


def parse_reviewer_report(report: str) -> WorkflowReviewDecision | None:
    """Parse the strict reviewer tail while retaining a safe human fallback.

    P24: отчёты ревью цитируют прошлые аудиты и вывод гейта — в них
    встречаются ЧУЖИЕ строки AUDIT_VERDICT/AUDIT_FINDINGS_JSON. Решающее
    значение имеет ПОСЛЕДНЯЯ пара строк (финал отчёта), а не первый матч
    (инциденты 2026-10-04: цитированный PASS порождал ложный
    «PASS + открытый blocker» и человеческий блокер при фактической
    REVISION_REQUIRED)."""
    lines = (report or "").splitlines()
    plain_lines = set()
    fence = None
    for index, line in enumerate(lines):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence is not None:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= fence[1]
                    and not marker[2].strip()):
                fence = None
        elif marker:
            fence = (marker[1][0], len(marker[1]))
        else:
            plain_lines.add(index)
    verdicts = [(i, line.split(":", 1)[1].strip().upper()) for i, line in enumerate(lines)
                if i in plain_lines and re.match(r"(?i)^AUDIT_VERDICT:", line)]
    blocks = [(i, line.split(":", 1)[1].strip()) for i, line in enumerate(lines)
              if i in plain_lines and re.match(r"(?i)^AUDIT_FINDINGS_JSON:", line)]
    if not verdicts or not blocks:
        return None
    verdict_index, verdict_text = verdicts[-1]
    findings_index, findings_text = blocks[-1]
    if (findings_index >= verdict_index or any(line.strip() for line in lines[findings_index + 1:verdict_index])
            or verdict_text not in {verdict.value for verdict in ReviewVerdict}):
        return None
    tail = [line.strip() for line in lines[verdict_index + 1:] if line.strip()]
    if tail:
        from .herdr_exec import WORKFLOW_CLOSING_VERDICT_RE

        # The worker footer may follow the terminal audit pair. Current prose,
        # a new incomplete audit or a quoted example cannot reuse an old PASS.
        if len(tail) != 1 or not WORKFLOW_CLOSING_VERDICT_RE.fullmatch(tail[0]):
            return None
    findings: list[ReviewFindingInput] = []
    try:
        raw_findings = json.loads(findings_text)
        if not isinstance(raw_findings, list):
            return None
        findings = [ReviewFindingInput.model_validate(item) for item in raw_findings]
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    verdict = ReviewVerdict(verdict_text)
    if verdict is ReviewVerdict.REVISION_REQUIRED and not findings:
        digest = hashlib.sha256((report or "").encode("utf-8")).hexdigest()[:16]
        findings = [ReviewFindingInput(
            fingerprint=f"review-report-{digest}",
            severity=FindingSeverity.MEDIUM,
            category="independent_review",
            title="Аудитор потребовал доработку; подробности в полном отчёте",
            payload={"report": report},
        )]
    return WorkflowReviewDecision(
        expected_version=0,
        verdict=verdict,
        summary=report or "",
        findings=findings,
    )


def _latest_completed_reviewer(workflow: WorkflowInDB) -> Optional[WorkflowRunInDB]:
    rounds = db.list_workflow_rounds(workflow.id)
    current = next(
        (item for item in rounds if item.round_no == workflow.current_round), None
    )
    if not current:
        return None
    reviewers = [
        item for item in db.list_workflow_runs(current.id)
        if item.role is WorkflowRole.REVIEWER
    ]
    latest = max(reviewers, key=lambda item: item.attempt_no) if reviewers else None
    return latest if latest and latest.status.value == "completed" else None


def _pause_automation(workflow_id: str, reason: str,
                      *, expected_version: int) -> WorkflowInDB:
    with db._connect(immediate=True) as conn:
        workflow = _workflow_row(conn, workflow_id)
        if db.active_gate_execution(conn, workflow_id):
            return db._row_to_workflow(workflow)
        # A failed observation does not own a later operator action or run.
        # Return that newer state instead of retrying the stale stop against it.
        if workflow["state_version"] != expected_version:
            return db._row_to_workflow(workflow)
        state = WorkflowStatus(workflow["status"])
        round_row = _current_round_row(conn, workflow)
        if state is WorkflowStatus.AWAITING_HUMAN:
            latest = conn.execute(
                """SELECT event_type, round_id, payload_json FROM workflow_events
                   WHERE workflow_id = ? ORDER BY seq DESC LIMIT 1""",
                (workflow_id,),
            ).fetchone()
            previous = db._json_load(latest["payload_json"]) if latest else {}
            if (latest and latest["event_type"] == "automation.paused"
                    and latest["round_id"] == round_row["id"]
                    and previous.get("version") == expected_version
                    and previous.get("reason") == reason):
                return db._row_to_workflow(workflow)
            workflow = _touch(
                conn, workflow, "automation.paused", {"reason": reason},
                round_id=round_row["id"],
            )
        elif state not in TERMINAL_STATES:
            workflow = _transition(
                conn, workflow, WorkflowStatus.AWAITING_HUMAN,
                "automation.paused", {"reason": reason},
                round_id=round_row["id"],
            )
        return db._row_to_workflow(workflow)


def advance_workflow(workflow_id: str, max_actions: int = 12) -> WorkflowInDB:
    """Advance all deterministic hand-offs until an agent or human must act."""
    workflow = db.get_workflow(workflow_id)
    if not workflow:
        raise db.WorkflowNotFoundError(workflow_id)
    for _ in range(max_actions):
        workflow = db.get_workflow(workflow_id)
        if not workflow:
            raise db.WorkflowNotFoundError(workflow_id)
        with db._connect() as conn:
            cleanup_pending = checkpoint_cleanup.active(conn, workflow.id)
        if cleanup_pending:
            if not _config_for(workflow).automation.enabled:
                return workflow
            return checkpoint_cleanup.retry(workflow.id, workflow.state_version)
        blocked = gate_execution.reconcile_unresolved(workflow.id)
        if blocked is not None:
            return blocked
        config = _config_for(workflow)
        if not config.automation.enabled or workflow.status in TERMINAL_STATES:
            return workflow
        try:
            if workflow.status is WorkflowStatus.AWAITING_PLAN_APPROVAL:
                if config.planning.require_approval:
                    return workflow
                stages = db.list_workflow_stages(workflow.id)
                if any(stage.acceptance_gates for stage in stages):
                    return workflow
                workflow = approve_plan(
                    workflow.id,
                    WorkflowPlanApproval(expected_version=workflow.state_version),
                )
                continue

            if workflow.status is WorkflowStatus.QUEUED:
                external = _current_stage_external(workflow)
                if not external and not config.automation.auto_dispatch_executor:
                    return workflow
                if config.planning.enabled and config.planning.require_approval:
                    with db._connect() as conn:
                        approved = conn.execute(
                            "SELECT status FROM workflow_plans "
                            "WHERE workflow_id = ?",
                            (workflow.id,),
                        ).fetchone()
                    if not (approved and approved["status"] == "approved"):
                        # resume с любой инструкцией не открывает путь в
                        # executing/review/completed мимо утверждения плана
                        with db._connect(immediate=True) as conn:
                            workflow_row = _workflow_row(conn, workflow.id)
                            round_row = (
                                _current_round_row(conn, workflow_row)
                                if workflow_row["current_round"] else None
                            )
                            _touch(
                                conn, workflow_row, "automation.paused",
                                {"reason": (
                                    "исполнитель заблокирован: план не "
                                    "утверждён (planning.require_approval) "
                                    "— утвердите план или перезапустите "
                                    "планировщик")},
                                round_id=round_row["id"] if round_row else None,
                            )
                        return db.get_workflow(workflow.id)
                return _dispatch_configured_role(
                    workflow, WorkflowRole.EXECUTOR, external=external).workflow

            if workflow.status is WorkflowStatus.AWAITING_EXTERNAL:
                return workflow  # the result comes in through submit_external_result

            if workflow.status is WorkflowStatus.GATING:
                if not config.automation.auto_gate:
                    return workflow
                previous_version = workflow.state_version
                workflow = gate_execution.execute_automatic_gate(
                    workflow.id, previous_version)
                if workflow.status in {WorkflowStatus.GATING, WorkflowStatus.AWAITING_HUMAN}:
                    return workflow
                continue

            if workflow.status is WorkflowStatus.REVIEWING:
                if not config.automation.auto_dispatch_reviewer:
                    return workflow
                current_round = next(
                    item for item in db.list_workflow_rounds(workflow.id)
                    if item.round_no == workflow.current_round
                )
                # Ask for the newest seq directly: listing a capped number of
                # events returns the OLDEST ones, so in a long workflow the
                # current round's dispatch was invisible and a restart during
                # review launched a second reviewer.
                with db._connect() as conn:
                    latest_gate_seq = _latest_event_seq(
                        conn, workflow.id, "gate.passed",
                        round_id=current_round.id)
                    latest_reviewer_dispatch_seq = _latest_event_seq(
                        conn, workflow.id, "reviewer.dispatched",
                        round_id=current_round.id)
                if latest_reviewer_dispatch_seq > latest_gate_seq:
                    return workflow
                # Окно диспатча ревьюера — вместо ручного тоггла
                # auto_dispatch_reviewer в часы пиковой нагрузки.
                inside, next_open = _dispatch_window_allows(
                    config.roles.reviewer)
                if not inside:
                    _defer_review_until_window(workflow, next_open)
                    return workflow
                return _dispatch_configured_role(workflow, WorkflowRole.REVIEWER).workflow

            if workflow.status is WorkflowStatus.AWAITING_HUMAN:
                from . import workflow_elicitation
                with db._connect() as conn:
                    if workflow_elicitation.active(conn,_workflow_row(conn,workflow.id)):
                        return db.get_workflow(workflow.id,conn=conn)
                if not workflow.current_round:
                    return workflow
                from .workflow_review_recovery import automatic_retry
                recovered = automatic_retry(workflow)
                if recovered.state_version != workflow.state_version:
                    workflow = recovered
                    continue
                current_round = next(
                    item for item in db.list_workflow_rounds(workflow.id)
                    if item.round_no == workflow.current_round
                )
                with db._connect() as conn:
                    if _pending_stage_checkpoint(conn, workflow.id):
                        # Барьер чекпоинта: вердикт повторно не применяется,
                        # следующая стадия недоступна до успешного повтора
                        # (human resume).
                        return workflow
                if (
                    current_round.status is WorkflowRoundStatus.REVISION_REQUIRED
                    and config.automation.auto_resume_revision
                ):
                    workflow = human_input(workflow.id, WorkflowHumanInput(
                        expected_version=workflow.state_version,
                        text="Автоматическое продолжение после увеличения лимита раундов",
                        resume=True,
                    ))
                    if workflow.status is WorkflowStatus.AWAITING_HUMAN:
                        return workflow
                    continue
                if not config.automation.auto_apply_review:
                    return workflow
                reviewer = _latest_completed_reviewer(workflow)
                if not reviewer:
                    return workflow
                review_output = reviewer.output or {}
                report = (review_output["report_text"] if "report_text" in review_output
                          else review_output.get("result") or "")
                # no-diff или неизвестное происхождение уже превратили это
                # ревью в ожидание человека — не применяем тот же вердикт
                # повторно (touch-спам).
                with db._connect() as conn:
                    applied_human = conn.execute(
                        "SELECT 1 FROM workflow_events WHERE workflow_id=? AND run_id=? "
                        "AND event_type='review.human_required' AND "
                        "(json_extract(payload_json,'$.reviewer_output_sha256')=? OR "
                        "(json_extract(payload_json,'$.reviewer_output_sha256') IS NULL AND "
                        "json_extract(payload_json,'$.summary')=?)) LIMIT 1",
                        (workflow.id, reviewer.id, reviewer.output_sha256, report),
                    ).fetchone()
                    if applied_human:
                        return workflow
                    blocked_seq = conn.execute(
                        """SELECT MAX(e.seq) FROM workflow_events e
                           JOIN workflow_runs r ON r.id = e.run_id
                           WHERE e.workflow_id = ?
                             AND e.event_type IN ('review.no_diff',
                                                  'review.diff_origin_unknown')
                             AND r.id = ?""",
                        (workflow.id, reviewer.id),
                    ).fetchone()[0]
                    reviewer_done_seq = conn.execute(
                        """SELECT COALESCE(MAX(seq), 0) FROM workflow_events
                           WHERE workflow_id = ? AND run_id = ?
                             AND event_type = 'review.awaiting_decision'""",
                        (workflow.id, reviewer.id),
                    ).fetchone()[0]
                if blocked_seq and blocked_seq >= reviewer_done_seq:
                    return workflow  # уже превращено в ожидание человека
                decision = parse_reviewer_report(report)
                if not decision:
                    return _pause_automation(
                        workflow.id,
                        "Аудитор не вернул валидные AUDIT_VERDICT/AUDIT_FINDINGS_JSON",
                        expected_version=workflow.state_version,
                    )
                decision = decision.model_copy(update={
                    "expected_version": workflow.state_version
                })
                workflow = record_review(workflow.id, decision)
                if decision.verdict is ReviewVerdict.HUMAN_REQUIRED:
                    return workflow
                continue

            if workflow.status is WorkflowStatus.REVISION_REQUIRED:
                if not config.automation.auto_resume_revision:
                    return workflow
                workflow = human_input(workflow.id, WorkflowHumanInput(
                    expected_version=workflow.state_version,
                    text="Автоматический новый раунд по результатам gate/review",
                    resume=True,
                ))
                if workflow.status is WorkflowStatus.AWAITING_HUMAN:
                    return workflow
                continue

            return workflow
        except db.WorkflowConflictError as exc:
            # Retry only actual optimistic-version races. A semantic conflict
            # (for example PASS with an open blocker) requires human review.
            if "version is" in str(exc) or "changed concurrently" in str(exc):
                continue
            return _pause_automation(
                workflow.id, f"WorkflowConflictError: {exc}",
                expected_version=workflow.state_version,
            )
        except Exception as exc:
            return _pause_automation(
                workflow.id, f"{type(exc).__name__}: {exc}",
                expected_version=workflow.state_version,
            )
    return _pause_automation(
        workflow_id, f"Превышен лимит внутренних переходов: {max_actions}",
        expected_version=workflow.state_version,
    )


def advance_linked_task(task_id: int) -> Optional[WorkflowInDB]:
    with db._connect() as conn:
        row = conn.execute(
            "SELECT workflow_id FROM workflow_runs WHERE task_id = ?", (task_id,)
        ).fetchone()
        planner = conn.execute(
            "SELECT workflow_id FROM workflow_plans WHERE planner_task_id = ?",
            (task_id,),
        ).fetchone()
    if planner:
        sync_planner_task(task_id)
        return advance_workflow(planner["workflow_id"])
    return advance_workflow(row["workflow_id"]) if row else None


def sync_task(task_id: int) -> Optional[WorkflowRunInDB]:
    """Reconcile one linked queue task into its workflow projection.

    The operation is safe to repeat after crashes. Final task status, run
    projection and lifecycle transition are committed atomically.
    """
    with db._connect(immediate=True) as conn:
        run = conn.execute(
            "SELECT * FROM workflow_runs WHERE task_id = ?", (task_id,)
        ).fetchone()
        if not run:
            return None
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if not task_row:
            raise db.WorkflowConflictError(
                f"workflow run {run['id']} references missing task {task_id}"
            )
        workflow = _workflow_row(conn, run["workflow_id"])
        if db.active_gate_execution(conn, workflow["id"]):
            return db._row_to_workflow_run(run)
        task_status = task_row["status"]

        if task_status in {"pending", "rate_limited"}:
            if run["status"] != "pending":
                conn.execute(
                    """UPDATE workflow_runs SET status = 'pending',
                       started_at = NULL WHERE id = ?""",
                    (run["id"],),
                )
            db._append_workflow_event(conn, WorkflowEventCreate(
                workflow_id=run["workflow_id"],
                round_id=run["round_id"],
                run_id=run["id"],
                event_type="run.queued" if task_status == "pending" else "run.requeued",
                idempotency_key=(
                    f"run.{task_status}:{run['id']}:retry{task_row['retry_count']}"
                ),
                payload={"task_id": task_id, "task_status": task_status,
                         "retry_count": task_row["retry_count"]},
            ))
        elif task_status == "running":
            conn.execute(
                """UPDATE workflow_runs SET status = 'running', started_at = ?
                   WHERE id = ?""",
                (task_row["started_at"] or db._now(), run["id"]),
            )
            db._append_workflow_event(conn, WorkflowEventCreate(
                workflow_id=run["workflow_id"],
                round_id=run["round_id"],
                run_id=run["id"],
                event_type="run.started",
                idempotency_key=(
                    f"run.started:{run['id']}:retry{task_row['retry_count']}"
                ),
                payload={"task_id": task_id,
                         "retry_count": task_row["retry_count"]},
            ))
        elif task_status in {"completed", "failed", "cancelled"}:
            final_status = task_status
            output = {
                "task_status": task_status,
                "result": task_row["result"],
                "error": task_row["error"],
                "exit_code": task_row["exit_code"],
                "model_used": task_row["model_used"],
                "session_id": task_row["session_id"],
                "verdict": task_row["verdict"],
            }
            # Legacy outputs retain the exact old JSON/hash. New worker output
            # has a separate boundary before display-only Meta/worktree notes.
            provider_report = conn.execute(
                "SELECT * FROM task_reports WHERE task_id=?", (task_id,),
            ).fetchone()
            if provider_report is not None:
                valid_boundary = (
                    provider_report["task_started_at"] == task_row["started_at"]
                    and provider_report["result_sha256"]
                    == hashlib.sha256((task_row["result"] or "").encode('utf-8')).hexdigest())
                output["report_text"] = provider_report["report_text"] if valid_boundary else ""
            output_json = db._json_dump(output)
            output_sha = hashlib.sha256(output_json.encode("utf-8")).hexdigest()
            # A terminal run whose durable output is already projected is a
            # complete no-op. Without this guard, worker startup replayed an
            # old ``invalid_output`` transition after a human had resumed the
            # same round, racing ``queued`` back to ``awaiting_human``.
            if (
                run["status"] == final_status
                and run["output_sha256"] == output_sha
            ):
                return db._row_to_workflow_run(run)
            conn.execute(
                """UPDATE workflow_runs SET status = ?, output_json = ?,
                   output_sha256 = ?, completed_at = ? WHERE id = ?""",
                (final_status, output_json, output_sha,
                 task_row["completed_at"] or db._now(), run["id"]),
            )
            db._append_workflow_event(conn, WorkflowEventCreate(
                workflow_id=run["workflow_id"],
                round_id=run["round_id"],
                run_id=run["id"],
                event_type=f"run.{final_status}",
                idempotency_key=f"run.{final_status}:{run['id']}:task{task_id}",
                payload={"task_id": task_id, "output_sha256": output_sha,
                         "exit_code": task_row["exit_code"]},
            ))

            state = WorkflowStatus(workflow["status"])
            role = WorkflowRole(run["role"])
            if final_status == "completed":
                from . import workflow_elicitation
                projected=conn.execute("SELECT * FROM workflow_runs WHERE id=?",(run["id"],)).fetchone()
                if workflow_elicitation.capture(conn,workflow,projected,task_row):
                    return db._row_to_workflow_run(projected)
            if (
                final_status == "completed"
                and task_row["verdict"] not in SUCCESS_VERDICTS
                and not (
                    role is WorkflowRole.REVIEWER
                    and task_row["verdict"] == "НУЖЕН ЧЕЛОВЕК"
                    and (review_decision := parse_reviewer_report(
                        output.get("report_text", output.get("result") or ""))) is not None
                    and review_decision.verdict is ReviewVerdict.HUMAN_REQUIRED
                )
            ):
                if (
                    state not in TERMINAL_STATES
                    and state is not WorkflowStatus.AWAITING_HUMAN
                ):
                    conn.execute(
                        """UPDATE workflow_rounds SET status = 'failed',
                           completed_at = ? WHERE id = ?""",
                        (db._now(), run["round_id"]),
                    )
                    workflow = _transition(
                        conn,
                        workflow,
                        WorkflowStatus.AWAITING_HUMAN,
                        f"{role.value}.invalid_output",
                        {
                            "task_id": task_id,
                            "run_id": run["id"],
                            "verdict": task_row["verdict"],
                            "reason": "missing successful workflow verdict",
                        },
                        round_id=run["round_id"],
                    )
                refreshed = conn.execute(
                    "SELECT * FROM workflow_runs WHERE id = ?", (run["id"],)
                ).fetchone()
                return db._row_to_workflow_run(refreshed)
            if final_status == "completed" and role is WorkflowRole.EXECUTOR:
                if state is WorkflowStatus.EXECUTING:
                    conn.execute(
                        "UPDATE workflow_rounds SET status = 'gating' WHERE id = ?",
                        (run["round_id"],),
                    )
                    workflow = _transition(
                        conn, workflow, WorkflowStatus.GATING,
                        "executor.completed",
                        {"task_id": task_id, "run_id": run["id"],
                         "output_sha256": output_sha},
                        round_id=run["round_id"],
                    )
            elif final_status == "completed" and role is WorkflowRole.REVIEWER:
                if state is WorkflowStatus.REVIEWING:
                    workflow = _transition(
                        conn, workflow, WorkflowStatus.AWAITING_HUMAN,
                        "review.awaiting_decision",
                        {"task_id": task_id, "run_id": run["id"],
                         "output_sha256": output_sha},
                        round_id=run["round_id"],
                    )
            elif state not in TERMINAL_STATES and state is not WorkflowStatus.AWAITING_HUMAN:
                conn.execute(
                    """UPDATE workflow_rounds SET status = 'failed',
                       completed_at = ? WHERE id = ?""",
                    (db._now(), run["round_id"]),
                )
                workflow = _transition(
                    conn, workflow, WorkflowStatus.AWAITING_HUMAN,
                    f"{role.value}.{final_status}",
                    {"task_id": task_id, "run_id": run["id"],
                     "error": task_row["error"]},
                    round_id=run["round_id"],
                )

        refreshed = conn.execute(
            "SELECT * FROM workflow_runs WHERE id = ?", (run["id"],)
        ).fetchone()
        return db._row_to_workflow_run(refreshed)


def sync_all_tasks(workflow_id: str = None) -> int:
    with db._connect() as conn:
        if workflow_id:
            rows = conn.execute(
                """SELECT task_id, workflow_id FROM workflow_runs
                   WHERE workflow_id = ? AND task_id IS NOT NULL""",
                (workflow_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT task_id, workflow_id FROM workflow_runs
                   WHERE task_id IS NOT NULL"""
            ).fetchall()
        recoverable = conn.execute(
            """SELECT id FROM workflows WHERE status NOT IN
               ('completed', 'failed', 'cancelled')"""
        ).fetchall() if workflow_id is None else []
        if workflow_id:
            planner_rows = conn.execute(
                """SELECT planner_task_id AS task_id, workflow_id
                   FROM workflow_plans WHERE workflow_id=? AND status='planning'
                   AND planner_task_id IS NOT NULL""",
                (workflow_id,),
            ).fetchall()
        else:
            planner_rows = conn.execute(
                """SELECT planner_task_id AS task_id, workflow_id
                   FROM workflow_plans WHERE status='planning'
                   AND planner_task_id IS NOT NULL"""
            ).fetchall()
    count = 0
    workflow_ids: set[str] = {row["id"] for row in recoverable}
    for row in rows:
        if sync_task(row["task_id"]):
            count += 1
            workflow_ids.add(row["workflow_id"])
    for row in planner_rows:
        if sync_planner_task(row["task_id"]):
            count += 1
            workflow_ids.add(row["workflow_id"])
    for linked_workflow_id in workflow_ids:
        advance_workflow(linked_workflow_id)
    return count


def workflow_report(workflow_id: str) -> dict:
    """Build a self-contained, provenance-rich report for analysis/articles."""
    workflow = db.get_workflow(workflow_id)
    if not workflow:
        raise db.WorkflowNotFoundError(workflow_id)
    rounds = db.list_workflow_rounds(workflow_id)
    runs = []
    for round_item in rounds:
        runs.extend(db.list_workflow_runs(round_item.id))
    findings = db.list_workflow_findings(workflow_id)
    artifacts = db.list_workflow_artifacts(workflow_id)
    events = db.list_workflow_events(workflow_id, limit=100000)
    plan = db.get_workflow_plan(workflow_id)
    stages = db.list_workflow_stages(workflow_id)
    task_ids = [run.task_id for run in runs if run.task_id]
    task_ids.extend(
        event.payload.get("task_id") for event in events
        if event.event_type == "planner.dispatched" and event.payload.get("task_id")
    )
    tasks = [db.get_task(task_id) for task_id in dict.fromkeys(task_ids)]
    tasks = [task for task in tasks if task]

    provider_counts = Counter(task.provider or "default" for task in tasks)
    model_counts = Counter(
        task.model_used or task.model or "unknown" for task in tasks
    )
    finding_statuses = Counter(item.status.value for item in findings)
    finding_severities = Counter(item.severity.value for item in findings)
    event_counts = Counter(item.event_type for item in events)
    stage_statuses = Counter(item.status.value for item in stages)
    runtime_seconds = sum(
        max(0.0, (task.completed_at - task.started_at).total_seconds())
        for task in tasks if task.started_at and task.completed_at
    )
    metrics = {
        "rounds_total": len(rounds),
        "rounds_imported": sum(bool(item.summary and item.summary.get("historical")) for item in rounds),
        "rounds_promptpilot": sum(not bool(item.summary and item.summary.get("historical")) for item in rounds),
        "executor_attempts": sum(run.role is WorkflowRole.EXECUTOR for run in runs),
        "external_attempts": sum(
            (run.input or {}).get("execution_mode") == "external" for run in runs),
        "reviewer_attempts": sum(run.role is WorkflowRole.REVIEWER for run in runs),
        "planner_attempts": event_counts["planner.dispatched"],
        "stages_total": len(stages),
        "stages_by_status": dict(stage_statuses),
        "gate_passes": event_counts["gate.passed"],
        "gate_failures": event_counts["gate.failed"],
        "review_revisions": event_counts["review.revision_required"],
        "review_passes": (
            event_counts["stage.completed"] if stages else event_counts["review.passed"]
        ),
        "human_pauses": event_counts["automation.paused"] + event_counts["review.human_required"],
        "agent_runtime_seconds": round(runtime_seconds, 3),
        "elapsed_seconds": round((workflow.updated_at - workflow.created_at).total_seconds(), 3),
        "providers": dict(provider_counts),
        "models": dict(model_counts),
        "findings_by_status": dict(finding_statuses),
        "findings_by_severity": dict(finding_severities),
        "artifacts": len(artifacts),
        "events": len(events),
    }
    return {
        "schema_version": 2,
        "generated_at": db._now(),
        "workflow": workflow.model_dump(mode="json"),
        "metrics": metrics,
        "plan": plan.model_dump(mode="json") if plan else None,
        "stages": [item.model_dump(mode="json") for item in stages],
        "rounds": [item.model_dump(mode="json") for item in rounds],
        "runs": [item.model_dump(mode="json") for item in runs],
        "findings": [item.model_dump(mode="json") for item in findings],
        "artifacts": [item.model_dump(mode="json") for item in artifacts],
        "events": [item.model_dump(mode="json") for item in events],
    }


def workflow_report_markdown(workflow_id: str) -> str:
    report = workflow_report(workflow_id)
    workflow = report["workflow"]
    metrics = report["metrics"]
    lines = [
        f"# Workflow report: {workflow['slug']}",
        "",
        f"- Objective: {workflow['objective']}",
        f"- Status: {workflow['status']}",
        f"- Repository: `{workflow['repository_path']}`",
        f"- Candidate branch: `{workflow['candidate_branch']}`",
        f"- Created: {workflow['created_at']}",
        f"- Updated: {workflow['updated_at']}",
        "",
        "## Metrics",
        "",
    ]
    for name, value in metrics.items():
        rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value
        lines.append(f"- {name}: {rendered}")
    lines.extend(["", "## Stage plan", ""])
    if report["stages"]:
        for stage in report["stages"]:
            mode = " · external" if stage.get("execution_mode") == "external" else ""
            lines.append(
                f"- {stage['position']}. `{stage['code']}` — {stage['title']} "
                f"[{stage['stage_type']}/{stage['status']}{mode}]: {stage['objective']}"
            )
    else:
        lines.append("- No stage plan recorded.")
    lines.extend(["", "## Rounds", ""])
    for round_item in report["rounds"]:
        lines.append(
            f"- Round {round_item['round_no']}: {round_item['status']} "
            f"({round_item['started_at']} → {round_item.get('completed_at') or 'active'})"
        )
    lines.extend(["", "## Findings", ""])
    if report["findings"]:
        for finding in report["findings"]:
            lines.append(
                f"- [{finding['severity']}/{finding['status']}] "
                f"{finding['title']} (`{finding['fingerprint']}`)"
            )
    else:
        lines.append("- No structured findings recorded.")
    lines.extend(["", "## Provenance timeline", ""])
    for event in report["events"]:
        lines.append(
            f"- #{event['seq']} {event['created_at']} — `{event['event_type']}`"
        )
    lines.append("")
    return "\n".join(str(line) for line in lines)
