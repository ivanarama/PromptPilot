"""Data models."""

from datetime import datetime
from enum import Enum
import ipaddress
import os
from pathlib import PurePosixPath
from typing import Any, Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# What an agent run may do, independent of the CLI (config.rights_args maps
# each level to the provider's own flags):
#   none  — no tools: text in, text out
#   read  — may read files, changes nothing
#   write — may read and edit files in its working directory, runs no commands
#   full  — anything (what skip_permissions means)
# None keeps the legacy behaviour: skip_permissions decides.
TaskRights = Literal["none", "read", "write", "full"]


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    RATE_LIMITED = "rate_limited"
    CANCELLED = "cancelled"


class TaskCreate(BaseModel):
    prompt: str
    working_dir: Optional[str] = None
    provider: Optional[str] = None
    priority: int = Field(default=5, ge=1, le=10)
    scheduled_at: Optional[datetime] = None
    max_retries: int = Field(default=5, ge=0, le=50)
    skip_permissions: bool = False
    model: Optional[str] = None  # e.g. "sonnet", "opus", "haiku"
    effort: Optional[str] = None  # Claude --effort: low|medium|high|xhigh|max; None = provider default
    session_id: Optional[str] = None  # Claude session to resume (--resume)
    parent_task_id: Optional[int] = None  # Task this is a reply to
    tg_chat_id: Optional[int] = None  # Telegram chat to notify on completion
    recurrence: Optional[str] = None  # e.g. "6h", "daily@09:00"
    task_timeout: Optional[int] = None  # per-task timeout in seconds; None = use global TASK_TIMEOUT; 0 = no limit
    detached: bool = False  # if True: start process and mark completed immediately (for servers/bots)
    keep_pane: bool = True  # herdr executor: keep the live session open after success
    herdr_target: Optional[str] = None  # herdr: send the prompt into an EXISTING session (agent name or pane id)
    machine: Optional[str] = None  # run on a registered remote machine (machines.json) over ssh
    worktree: bool = False  # run in a fresh git worktree of working_dir (branch pp/t<id>)
    series_id: Optional[int] = None  # durable recurring-series identity (internal/API)
    rights: Optional[TaskRights] = None  # see TaskRights; wins over skip_permissions


class TaskUpdate(BaseModel):
    status: Optional[TaskStatus] = None
    priority: Optional[int] = Field(default=None, ge=1, le=10)
    # Правка ещё не начавшейся задачи. Пустая строка — «снять значение»
    # (например, убрать повтор), None — «не трогать это поле».
    provider: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    recurrence: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    working_dir: Optional[str] = None


class TaskInDB(BaseModel):
    id: int
    prompt: str
    working_dir: Optional[str] = None
    provider: Optional[str] = None
    status: TaskStatus = TaskStatus.PENDING
    priority: int = 5
    scheduled_at: Optional[datetime] = None
    next_run_at: Optional[datetime] = None
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    result: Optional[str] = None
    error: Optional[str] = None
    retry_count: int = 0
    max_retries: int = 5
    exit_code: Optional[int] = None
    model_used: Optional[str] = None
    skip_permissions: bool = False
    model: Optional[str] = None
    effort: Optional[str] = None
    session_id: Optional[str] = None
    parent_task_id: Optional[int] = None
    tg_chat_id: Optional[int] = None
    notified_at: Optional[datetime] = None
    recurrence: Optional[str] = None
    task_timeout: Optional[int] = None
    detached: bool = False
    keep_pane: bool = True
    herdr_target: Optional[str] = None
    machine: Optional[str] = None
    worktree: bool = False
    rights: Optional[str] = None
    worktree_path: Optional[str] = None  # filled in once the checkout exists
    worktree_branch: Optional[str] = None
    herdr_pane: Optional[str] = None  # pane of a herdr-executor run (📺 in the bot)
    note: Optional[str] = None  # the human's late word, injected into the next attempt
    verdict: Optional[str] = None  # ГОТОВО | УЖЕ СДЕЛАНО | НУЖЕН ЧЕЛОВЕК | НЕ СМОГ | УСТАРЕЛО | ПУСТО
    series_id: Optional[int] = None
    series_title: Optional[str] = None
    series_paused: bool = False
    # Атрибуция задач (очередь/миссия): None = задача вне воркфлоу / не в ожидании.
    workflow_id: Optional[str] = None
    role: Optional[str] = None
    workflow_round_no: Optional[int] = None
    workflow_stage_id: Optional[str] = None
    workflow_stage_code: Optional[str] = None
    workflow_stage_title: Optional[str] = None
    # Базовый ранг по времени, состоянию серии и параллельным lock_key.
    # Lanes, fairness, слоты и глобальная пауза не моделируются. Исключённые
    # задачи несут wait_reason; у кандидатов базового допуска он None.
    queue_position: Optional[int] = None
    wait_reason: Optional[str] = None


class Stats(BaseModel):
    pending: int = 0
    running: int = 0
    completed: int = 0
    failed: int = 0
    rate_limited: int = 0
    cancelled: int = 0
    total: int = 0


class CostStats(BaseModel):
    today: float = 0.0
    week: float = 0.0
    total: float = 0.0
    by_provider: dict = {}


# --- Workflow orchestrator -------------------------------------------------


class WorkflowStatus(str, Enum):
    """Durable lifecycle states for an orchestrated engineering workflow."""

    DRAFT = "draft"
    PLANNING = "planning"
    AWAITING_PLAN_APPROVAL = "awaiting_plan_approval"
    QUEUED = "queued"
    EXECUTING = "executing"
    GATING = "gating"
    REVIEWING = "reviewing"
    REVISION_REQUIRED = "revision_required"
    AWAITING_HUMAN = "awaiting_human"
    # A planned wait: the stage is being done outside PromptPilot (issue #122).
    # Unlike AWAITING_HUMAN nothing went wrong, and no process is held.
    AWAITING_EXTERNAL = "awaiting_external"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkflowRoundStatus(str, Enum):
    PENDING = "pending"
    EXECUTING = "executing"
    GATING = "gating"
    REVIEWING = "reviewing"
    REVISION_REQUIRED = "revision_required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkflowRunStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_EXTERNAL = "awaiting_external"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkflowRole(str, Enum):
    PLANNER = "planner"
    EXECUTOR = "executor"
    GATE = "gate"
    REVIEWER = "reviewer"
    ARCHIVER = "archiver"


class FindingSeverity(str, Enum):
    BLOCKER = "blocker"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class FindingStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    REOPENED = "reopened"
    ACCEPTED_RISK = "accepted_risk"


class WorkflowStageStatus(str, Enum):
    DRAFT = "draft"
    PENDING = "pending"
    EXECUTING = "executing"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"


class WorkflowStageType(str, Enum):
    IMPLEMENTATION = "implementation"
    INTEGRATION = "integration"


class WorkflowExecutionMode(str, Enum):
    """Who does a stage: a PromptPilot agent, or someone outside (issue #122)."""
    AUTOMATIC = "automatic"
    EXTERNAL = "external"


class WorkflowRoleConfig(BaseModel):
    """Durable defaults for one AI role in an autonomous workflow."""

    model_config = ConfigDict(extra="forbid")

    provider: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    priority: int = Field(default=5, ge=1, le=10)
    max_retries: int = Field(default=5, ge=0, le=50)
    task_timeout: Optional[int] = Field(default=None, ge=0)
    technical_review_retries: int = Field(default=0, ge=0, le=2)
    skip_permissions: bool = False
    worktree: bool = False
    keep_pane: bool = True
    herdr_target: Optional[str] = None
    machine: Optional[str] = None
    # Дешёвые часы: [{provider, window{from,to,tz_offset_hours,days}}];
    # активное окно задаёт провайдера роли, вне окон — фолбэк на provider
    provider_windows: Optional[list[dict]] = None
    rights: Optional[TaskRights] = None
    prompt_template: str = ""
    # Окно ДИСПАТЧА роли: [{"from":"22:00","to":"06:00","tz_offset_hours":0,
    # "days":"weekdays"}] (по умолчанию 0 = UTC). Вне окна авто-диспетчер
    # ждёт и пишет событие review.deferred — вместо ручного тоггла
    # auto_dispatch_reviewer в часы пиковой нагрузки.
    dispatch_window: Optional[list[dict]] = None

    @field_validator("dispatch_window")
    @classmethod
    def validate_dispatch_windows(cls, windows):
        import re
        names = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        for window in windows or []:
            if set(window) - {"from", "to", "tz_offset_hours", "days"}:
                raise ValueError("unknown dispatch window field")
            for key in ("from", "to"):
                if not isinstance(window.get(key), str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", window[key]):
                    raise ValueError("dispatch window time must be HH:MM (00:00..23:59)")
            offset = window.get("tz_offset_hours", 0)
            if type(offset) is not int or not -23 <= offset <= 23:
                raise ValueError("dispatch window timezone offset must be an integer between -23 and 23")
            days = window.get("days")
            if days is None:
                continue
            if isinstance(days, str) and days.strip().lower() in {"all", "weekdays", "будни", "будни (пн–пт)", "weekend", "выходные", "выходные (сб–вс)"}:
                continue
            if isinstance(days, list) and days and all(isinstance(day, str) and day.lower() in names for day in days):
                continue
            raise ValueError("dispatch window days must name valid weekdays")
        return windows

    @field_validator("provider_windows")
    @classmethod
    def valid_provider_windows(cls, windows):
        import re
        day_names = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        for item in windows or []:
            if set(item) - {"provider", "window"} or not isinstance(item.get("provider"), str) or not item["provider"].strip():
                raise ValueError("provider_windows requires a provider and window")
            window = item.get("window")
            if not isinstance(window, dict) or set(window) - {"from", "to", "tz_offset_hours", "days"}:
                raise ValueError("invalid provider window fields")
            for key in ("from", "to"):
                if not isinstance(window.get(key), str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", window[key]):
                    raise ValueError("provider window time must be HH:MM (00:00..23:59)")
            offset = window.get("tz_offset_hours", 3)
            if type(offset) is not int or not -23 <= offset <= 23:
                raise ValueError("tz_offset_hours must be an integer between -23 and 23")
            days = window.get("days")
            if days is None:
                continue
            if isinstance(days, str) and days.strip().lower() in {"all", "weekdays", "будни", "будни (пн–пт)", "weekend", "выходные", "выходные (сб–вс)"}:
                continue
            if isinstance(days, list) and days and all(isinstance(d, str) and d.lower() in day_names for d in days):
                continue
            raise ValueError("provider window days must name valid weekdays")
        return windows


class WorkflowRolesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    planner: WorkflowRoleConfig = Field(default_factory=WorkflowRoleConfig)
    executor: WorkflowRoleConfig = Field(default_factory=WorkflowRoleConfig)
    reviewer: WorkflowRoleConfig = Field(default_factory=WorkflowRoleConfig)

    @model_validator(mode="after")
    def reviewer_is_not_unrestricted(self):
        if self.reviewer.skip_permissions:
            raise ValueError("reviewer cannot use skip_permissions")
        return self


class WorkflowGateCommand(BaseModel):
    """An explicitly approved argv check with declared repository inputs."""

    model_config = ConfigDict(extra="forbid")
    argv: list[str] = Field(min_length=1, max_length=128)
    inputs: list[str] = Field(min_length=1, max_length=100)
    repeat: Literal["per-attempt"]

    @field_validator("argv")
    @classmethod
    def finite_argv(cls, value):
        if (not value[0].strip() or any("\0" in part or len(part)>8192 for part in value)
                or sum(len(part) for part in value)>32768):
            raise ValueError("gate argv must be a finite argument vector without NUL")
        return value

    @field_validator("inputs")
    @classmethod
    def relative_inputs(cls, value):
        for name in value:
            path = PurePosixPath(name)
            if (not name or len(name)>1024 or "\0" in name or "\\" in name or ":" in name
                    or path.is_absolute() or any(part in {"", ".", ".."} for part in name.split("/"))):
                raise ValueError("gate inputs must be exact repository-relative POSIX file paths")
        if len(set(value)) != len(value):
            raise ValueError("gate inputs must be unique")
        return value


GateCommand = str | WorkflowGateCommand


class WorkflowGateConfig(BaseModel):
    """Deterministic checks executed after a successful executor run."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    commands: list[GateCommand] = Field(default_factory=list, max_length=20)
    timeout_seconds: int = Field(default=1800, ge=1, le=86400)
    stop_on_failure: bool = True

    @field_validator("commands")
    @classmethod
    def commands_are_not_blank(cls, value):
        cleaned = [item.strip() if isinstance(item, str) else item for item in value]
        if any(isinstance(item, str) and not item for item in cleaned):
            raise ValueError("gate commands cannot be blank")
        return cleaned


class WorkflowAutomationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    auto_dispatch_executor: bool = True
    auto_gate: bool = True
    auto_dispatch_reviewer: bool = True
    auto_apply_review: bool = True
    auto_resume_revision: bool = True
    stop_on_human_required: bool = True
    # Stage checkpoint: после stage.completed (ворота зелёные + PASS)
    # автоматический коммит ИМЕННО файлов этапа, доказанно изменённых данным
    # executor run'ом; неудача останавливает миссию до человека. Выключен
    # по умолчанию.
    stage_checkpoint: bool = False


class WorkflowLimitsConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    max_rounds: int = Field(default=6, ge=1, le=100)


class WorkflowPlanningConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    require_approval: bool = True
    max_stages: int = Field(default=20, ge=1, le=50)
    # P21: потолок поднят 20 → 100 по директиве владельца (раунды ревизий
    # съедают лимит на «уже сделано»-циклах; 422 при PATCH>20 ломал resume).
    max_revisions_per_stage: int = Field(default=3, ge=1, le=100)
    # F5: динамическая перепланировка хвоста утверждённого плана.
    # False (дефолт) — план неизменяем после утверждения (поведение автора).
    prompt_template: str = ""
    allow_editing_approved_plan: bool = False


class WorkorderGuardConfig(BaseModel):
    """A fixed website authorization endpoint and one opaque run identity."""

    model_config = ConfigDict(extra="forbid", strict=True)
    site_url: str = Field(min_length=1, max_length=2048)
    run_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    worker_key: str = Field(min_length=1, max_length=200)
    lease_token: str = Field(min_length=1, max_length=4096)
    # Optional execution policy advertised to the website (GET .../capabilities).
    execution_policy: Optional[str] = Field(
        default=None, max_length=64, pattern=r"^[a-z0-9][a-z0-9_]*$")

    @field_validator("worker_key", "lease_token")
    @classmethod
    def printable_header(cls, value):
        if any(ord(char) < 33 or ord(char) > 126 for char in value):
            raise ValueError("workorder headers must be printable ASCII without whitespace")
        return value

    @field_validator("site_url")
    @classmethod
    def fixed_http_origin(cls, value):
        parsed = urlsplit(value)
        host = parsed.hostname
        _ = parsed.port
        loopback = host == "localhost"
        if host and not loopback:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
        if (not host or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or any(char.isspace() for char in value)
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
                or not (parsed.scheme == "https" or parsed.scheme == "http" and loopback)):
            raise ValueError("workorder site must use HTTPS or loopback HTTP without credentials/query/fragment")
        return value.rstrip("/")


class WorkflowConfig(BaseModel):
    """Versioned workflow configuration with legacy-friendly defaults."""

    model_config = ConfigDict(extra="allow")

    schema_version: int = Field(default=1, ge=1, le=1)
    automation: WorkflowAutomationConfig = Field(
        default_factory=WorkflowAutomationConfig
    )
    roles: WorkflowRolesConfig = Field(default_factory=WorkflowRolesConfig)
    gate: WorkflowGateConfig = Field(default_factory=WorkflowGateConfig)
    planning: WorkflowPlanningConfig = Field(default_factory=WorkflowPlanningConfig)
    limits: WorkflowLimitsConfig = Field(default_factory=WorkflowLimitsConfig)
    stage: dict[str, Any] = Field(default_factory=dict)
    workorder_guard: Optional[WorkorderGuardConfig] = None


class WorkflowSetupValidationRequest(BaseModel):
    """Read-only preflight for the workflow creation wizard."""

    repository_path: str = Field(min_length=1)
    candidate_branch: str = Field(min_length=1)
    providers: list[str] = Field(default_factory=list, max_length=3)
    gate_commands: list[GateCommand] = Field(default_factory=list, max_length=20)


class WorkflowSetupCheck(BaseModel):
    code: str
    status: str
    message: str


class WorkflowSetupValidationResponse(BaseModel):
    ready: bool
    checks: list[WorkflowSetupCheck]


def normalize_workflow_config(value: Any = None) -> dict[str, Any]:
    """Validate raw/legacy JSON and return the canonical versioned shape."""

    validated = WorkflowConfig.model_validate(value or {})
    result = validated.model_dump(mode="json")
    if validated.workorder_guard is None:
        result.pop("workorder_guard", None)
    # Keep absence durable: the model default must not become an owner override
    # when a configuration is normalized, persisted, returned, or reloaded.
    if "max_revisions_per_stage" not in validated.planning.model_fields_set:
        result["planning"].pop("max_revisions_per_stage", None)
    return result


class WorkflowCreate(BaseModel):
    slug: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9][a-z0-9._-]*$",
    )
    objective: str = Field(min_length=1)
    repository_path: str = Field(min_length=1)
    candidate_branch: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=normalize_workflow_config)
    # Готовый план дежурного: миссия создаётся сразу в awaiting_plan_approval,
    # минуя запуск планировщика; невалидный план не занимает slug (атомарно).
    plan: Optional[list["WorkflowStageSpec"]] = Field(default=None, min_length=1)

    @field_validator("config", mode="before")
    @classmethod
    def validate_config(cls, value):
        return normalize_workflow_config(value)

    @model_validator(mode="after")
    def plan_within_configured_limit(self):
        if self.config.get("workorder_guard") is not None:
            if self.plan is not None:
                raise ValueError("workorders use their separately approved website plan")
            self.repository_path = os.path.realpath(self.repository_path)
        if self.plan is not None and len(self.plan) > self.config["planning"]["max_stages"]:
            raise ValueError("plan exceeds planning.max_stages")
        return self


class WorkflowUpdate(BaseModel):
    """Editable W0 metadata with optimistic concurrency control.

    Lifecycle transitions are deliberately not exposed here; W1 owns the state
    machine. ``expected_version`` prevents two API clients from silently
    overwriting each other's draft configuration.
    """

    objective: Optional[str] = Field(default=None, min_length=1)
    repository_path: Optional[str] = Field(default=None, min_length=1)
    candidate_branch: Optional[str] = Field(default=None, min_length=1)
    config: Optional[dict[str, Any]] = None
    # Явная семантика правки КОНФИГА терминальной миссии: разрешает менять
    # ТОЛЬКО config (на выполнение терминальной миссии не влияет —
    # история/шаблоны/гигиена), иначе frozen.
    allow_terminal_config: bool = False
    expected_version: int = Field(ge=0)

    @field_validator("config", mode="before")
    @classmethod
    def validate_config(cls, value):
        return None if value is None else normalize_workflow_config(value)


class WorkflowInDB(BaseModel):
    id: str
    slug: str
    objective: str
    repository_path: str
    candidate_branch: str
    status: WorkflowStatus
    current_round: int = 0
    current_stage_id: Optional[str] = None
    state_version: int = 0
    config: dict[str, Any] = Field(default_factory=normalize_workflow_config)
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None

    @field_validator("config", mode="before")
    @classmethod
    def validate_config(cls, value):
        return normalize_workflow_config(value)


class WorkflowRoundCreate(BaseModel):
    workflow_id: str
    round_no: int = Field(ge=1)
    base_sha: Optional[str] = None


class WorkflowRoundInDB(BaseModel):
    id: str
    workflow_id: str
    round_no: int
    stage_id: Optional[str] = None
    status: WorkflowRoundStatus
    base_sha: Optional[str] = None
    candidate_sha: Optional[str] = None
    audit_sha: Optional[str] = None
    started_at: datetime
    completed_at: Optional[datetime] = None
    summary: Optional[dict[str, Any]] = None


class WorkflowRunCreate(BaseModel):
    workflow_id: str
    round_id: str
    role: WorkflowRole
    attempt_no: int = Field(default=1, ge=1)
    input_sha256: str = Field(min_length=1)
    task_id: Optional[int] = None


class WorkflowRunInDB(BaseModel):
    id: str
    workflow_id: str
    round_id: str
    role: WorkflowRole
    attempt_no: int
    task_id: Optional[int] = None
    status: WorkflowRunStatus
    input_sha256: str
    input: Optional[dict[str, Any]] = None
    output_sha256: Optional[str] = None
    output: Optional[dict[str, Any]] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class WorkflowStageSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    title: str = Field(min_length=1, max_length=200)
    objective: str = Field(min_length=1)
    stage_type: WorkflowStageType = WorkflowStageType.IMPLEMENTATION
    dependencies: list[str] = Field(default_factory=list, max_length=20)
    allowed_paths: list[str] = Field(default_factory=list, max_length=100)
    deliverables: list[str] = Field(default_factory=list, max_length=100)
    acceptance_gates: list[GateCommand] = Field(default_factory=list, max_length=20)
    executor_prompt: str = ""
    reviewer_prompt: str = ""
    max_revision_rounds: Optional[int] = Field(default=None, ge=1, le=20)
    execution_mode: WorkflowExecutionMode = WorkflowExecutionMode.AUTOMATIC

    @model_validator(mode="after")
    def declared_gate_inputs_are_deliverables(self):
        for command in self.acceptance_gates:
            if isinstance(command, WorkflowGateCommand):
                missing = set(command.inputs)-set(self.deliverables)
                if missing:
                    raise ValueError("gate inputs must be listed in stage deliverables: "+", ".join(sorted(missing)))
        return self


class WorkflowPlanReplace(BaseModel):
    expected_version: int = Field(ge=0)
    stages: list[WorkflowStageSpec] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def validate_sequential_dependencies(self):
        codes = [stage.code for stage in self.stages]
        if len(codes) != len(set(codes)):
            raise ValueError("workflow stage codes must be unique")
        seen: set[str] = set()
        for stage in self.stages:
            unknown = set(stage.dependencies) - seen
            if unknown:
                raise ValueError(
                    f"stage {stage.code} dependencies must reference earlier stages: "
                    + ", ".join(sorted(unknown))
                )
            seen.add(stage.code)
        if self.stages[-1].stage_type is not WorkflowStageType.INTEGRATION:
            raise ValueError("the final workflow stage must have stage_type=integration")
        return self


class WorkflowPlanAmend(WorkflowPlanReplace):
    """F5: правка хвоста утверждённого плана (замороженный префикс неприкосновенен)."""
    reason: str = Field(min_length=3, max_length=2000)

    @field_validator("reason")
    @classmethod
    def meaningful_reason(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("amendment reason must contain at least three non-space characters")
        return value.strip()


class WorkflowStageInDB(WorkflowStageSpec):
    id: str
    workflow_id: str
    position: int = Field(ge=1)
    status: WorkflowStageStatus
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    summary: Optional[dict[str, Any]] = None


class WorkflowPlanDispatch(BaseModel):
    expected_version: int = Field(ge=0)
    prompt: str = ""
    provider: Optional[str] = None
    priority: int = Field(default=5, ge=1, le=10)
    max_retries: int = Field(default=5, ge=0, le=50)
    model: Optional[str] = None
    effort: Optional[str] = None
    task_timeout: Optional[int] = Field(default=None, ge=0)
    herdr_target: Optional[str] = None
    machine: Optional[str] = None
    keep_pane: bool = True


class WorkflowPlanInDB(BaseModel):
    workflow_id: str
    status: str
    planner_task_id: Optional[int] = None
    input_sha256: Optional[str] = None
    output_sha256: Optional[str] = None
    output: Optional[dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime
    approved_at: Optional[datetime] = None


class WorkflowPlanApproval(BaseModel):
    expected_version: int = Field(ge=0)
    base_sha: Optional[str] = None


class WorkflowFindingUpsert(BaseModel):
    workflow_id: str
    fingerprint: str = Field(min_length=1)
    severity: FindingSeverity
    category: str = Field(min_length=1)
    title: str = Field(min_length=1)
    status: FindingStatus = FindingStatus.OPEN
    round_no: int = Field(ge=1)
    payload: dict[str, Any] = Field(default_factory=dict)


class WorkflowFindingInDB(BaseModel):
    id: str
    workflow_id: str
    fingerprint: str
    severity: FindingSeverity
    category: str
    title: str
    status: FindingStatus
    first_seen_round: int
    last_seen_round: int
    reopen_count: int = 0
    payload: dict[str, Any] = Field(default_factory=dict)


class WorkflowArtifactCreate(BaseModel):
    workflow_id: str
    round_id: str
    kind: str = Field(min_length=1)
    path: str = Field(min_length=1)
    sha256: str = Field(min_length=1)
    size_bytes: int = Field(ge=0)
    run_id: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkflowArtifactInDB(BaseModel):
    id: str
    workflow_id: str
    round_id: str
    run_id: Optional[str] = None
    kind: str
    path: str
    sha256: str
    size_bytes: int
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkflowEventCreate(BaseModel):
    workflow_id: str
    event_type: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    round_id: Optional[str] = None
    run_id: Optional[str] = None


class WorkflowEventInDB(BaseModel):
    seq: int
    workflow_id: str
    event_type: str
    idempotency_key: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    round_id: Optional[str] = None
    run_id: Optional[str] = None


class WorkflowStartRequest(BaseModel):
    expected_version: int = Field(ge=0)
    base_sha: Optional[str] = None


class WorkflowVersionRequest(BaseModel):
    expected_version: int = Field(ge=0)


class WorkflowTaskDispatch(BaseModel):
    expected_version: int = Field(ge=0)
    role: WorkflowRole
    prompt: str = Field(min_length=1)
    provider: Optional[str] = None
    priority: int = Field(default=5, ge=1, le=10)
    max_retries: int = Field(default=5, ge=0, le=50)
    skip_permissions: bool = False
    model: Optional[str] = None
    effort: Optional[str] = None
    working_dir: Optional[str] = None
    worktree: bool = False
    keep_pane: bool = True
    herdr_target: Optional[str] = None
    machine: Optional[str] = None
    task_timeout: Optional[int] = Field(default=None, ge=0)
    # external: no queue task — the prompt becomes an assignment handed out
    # of PromptPilot, and the workflow waits for its result (executor only)
    execution_mode: WorkflowExecutionMode = WorkflowExecutionMode.AUTOMATIC
    rights: Optional[TaskRights] = None


class WorkflowDispatchResult(BaseModel):
    workflow: WorkflowInDB
    round: WorkflowRoundInDB
    run: WorkflowRunInDB
    task: Optional[TaskInDB] = None


class WorkflowExternalRequest(BaseModel):
    expected_version: int = Field(ge=0, strict=True)


class WorkflowExternalResult(BaseModel):
    """The result of a stage done outside PromptPilot, handed in by a person."""
    expected_version: int = Field(ge=0, strict=True)
    run_id: str = Field(min_length=1)
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    result: str = Field(min_length=1, max_length=200000)
    comment: str = Field(default="", max_length=5000)
    performer: str = Field(default="", max_length=200)


class WorkflowExternalAssignment(BaseModel):
    workflow_id: str
    run_id: str
    expected_version: int = Field(ge=0, strict=True)
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    round_no: int
    attempt_no: int
    status: WorkflowRunStatus
    stage_code: str = ""
    stage_title: str = ""
    assignment: str


class GateVerdict(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    HUMAN_REQUIRED = "HUMAN_REQUIRED"


class WorkflowGateDecision(BaseModel):
    verdict: GateVerdict
    expected_version: int = Field(ge=0)
    gate_id: str = Field(default="manual-gate", min_length=1)
    summary: str = ""
    evidence: list[str] = Field(default_factory=list)


class ReviewVerdict(str, Enum):
    PASS = "PASS"
    REVISION_REQUIRED = "REVISION_REQUIRED"
    HUMAN_REQUIRED = "HUMAN_REQUIRED"


class ReviewFindingInput(BaseModel):
    fingerprint: str = Field(min_length=1)
    severity: FindingSeverity
    category: str = Field(min_length=1)
    title: str = Field(min_length=1)
    status: FindingStatus = FindingStatus.OPEN
    payload: dict[str, Any] = Field(default_factory=dict)


class WorkflowReviewDecision(BaseModel):
    verdict: ReviewVerdict
    expected_version: int = Field(ge=0)
    summary: str = ""
    findings: list[ReviewFindingInput] = Field(default_factory=list)
    # Явное человеческое подтверждение PASS без доказанных изменений
    # исполнителя (доказанно пустой diff). Неизвестное происхождение этот
    # флаг не подтверждает; автоприменение вердикта его не ставит.
    allow_no_diff: bool = False


class WorkflowReviewRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, strict=True)
    reason: str = Field(min_length=1, max_length=4000)


class WorkflowGateRecovery(BaseModel):
    """One-use engineering acknowledgement, never machine cleanup evidence."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0, strict=True)
    execution_id: str = Field(min_length=1)
    recovery_nonce: str = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=20000)
    acknowledge_gate_effects_reviewed: bool = Field(default=False, strict=True)


class WorkflowElicitation(BaseModel):
    """A question, never a permission grant or an executable command."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1]
    kind: Literal["information", "permission"]
    question: str = Field(min_length=1, max_length=5000)
    action: Optional[str] = Field(default=None, max_length=8192)
    options: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_version(cls, value):
        if type(value) is not int or value != 1:
            raise ValueError("elicitation schema_version must be integer 1")
        return value

    @model_validator(mode="after")
    def meaningful_question(self):
        if not self.question.strip() or any(not value.strip() or len(value)>2000 for value in self.options):
            raise ValueError("elicitation question/options cannot be blank or oversized")
        if len(set(self.options)) != len(self.options):
            raise ValueError("elicitation options must be unique")
        if self.kind == "permission" and not (self.action or "").strip():
            raise ValueError("permission elicitation must describe the requested action")
        return self


class WorkflowElicitationAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, strict=True)
    request_id: str = Field(min_length=1, max_length=64)
    binding_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    answer: str = Field(min_length=1, max_length=10000)


class WorkflowHumanInput(BaseModel):
    text: str = Field(min_length=1)
    expected_version: int = Field(ge=0)
    resume: bool = False
    restart_checkpoint: bool = False
    checkpoint_head: Optional[str] = Field(
        default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    # What the next agent run must be told. `text` is the journal record of
    # the decision (automation writes its own boilerplate there); only `note`
    # is delivered into the next executor/reviewer prompt.
    note: str = Field(default="", max_length=20000)


class HistoricalFactStatus(str, Enum):
    CLAIMED = "CLAIMED"
    VERIFIED = "VERIFIED"
    DISPROVED = "DISPROVED"
    PARTIAL = "PARTIAL"
    INFERRED = "INFERRED"
    UNKNOWN = "UNKNOWN"


class HistoricalFactImport(BaseModel):
    claim: str = Field(min_length=1)
    status: HistoricalFactStatus
    source: str = Field(min_length=1)
    evidence: list[str] = Field(default_factory=list)
    notes: str = ""


class HistoricalRoundImport(BaseModel):
    round_no: int = Field(ge=1)
    status: WorkflowRoundStatus = WorkflowRoundStatus.COMPLETED
    base_sha: Optional[str] = None
    candidate_sha: Optional[str] = None
    audit_sha: Optional[str] = None
    summary: str = ""
    facts: list[HistoricalFactImport] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class WorkflowHistoryImport(BaseModel):
    expected_version: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1)
    source: str = Field(min_length=1)
    rounds: list[HistoricalRoundImport] = Field(min_length=1)
    notes: str = ""
