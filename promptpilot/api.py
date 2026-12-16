"""FastAPI web API + static file serving."""

import asyncio
import base64
import json
import os
import time
import ipaddress
import secrets
import sqlite3
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Path as PathParam, Query, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

import re as _re

from . import db, epf_tools, flows, workflows
from . import pipeline_insights, pipeline_execution_profiles, task_sources, external_inbox
from . import task_feed, task_feed_visibility
from . import task_source_settings
from . import agent_admin, agent_mcp
from .config import ALLOWED_HOSTS, ALLOWED_ORIGINS, API_TOKEN, DB_DIR, DEFAULT_CLI, EFFORT_LEVELS, PIPELINE_SNAPSHOT_INTERVAL, get_provider_models, get_skills, load_providers, mask_secret_value, provider_available, RIGHTS_LEVELS, rights_supported, save_catalog_provider, PROJECTS_ROOT
from .provider_catalog import CATALOG, catalog_entry, slugify, build_provider_entry
from .models import (
    WorkflowPlanAmend,
    CostStats,
    FindingStatus,
    Stats,
    TaskCreate,
    TaskInDB,
    TaskStatus,
    TaskUpdate,
    WorkflowArtifactInDB,
    WorkflowCreate,
    WorkflowEventInDB,
    WorkflowExternalAssignment,
    WorkflowExternalRequest,
    WorkflowExternalResult,
    WorkflowFindingInDB,
    WorkflowInDB,
    WorkflowPlanApproval,
    WorkflowPlanDispatch,
    WorkflowPlanInDB,
    WorkflowPlanReplace,
    WorkflowDispatchResult,
    WorkflowGateDecision,
    WorkflowGateRecovery,
    WorkflowReviewRetry,
    WorkflowHistoryImport,
    WorkflowHumanInput,
    WorkflowElicitationAnswer,
    WorkflowReviewDecision,
    WorkflowRoundInDB,
    WorkflowRunInDB,
    WorkflowStageInDB,
    WorkflowStartRequest,
    WorkflowStatus,
    WorkflowSetupCheck,
    WorkflowSetupValidationRequest,
    WorkflowSetupValidationResponse,
    WorkflowTaskDispatch,
    WorkflowUpdate,
    WorkflowVersionRequest,
)
from .version import check_for_update
from .workorder_api import router as workorder_router
from .pipeline_scope_delivery import router as scope_delivery_router


def _sample_pipeline_profiles(deadlines=None):
    """Run the complete snapshot read outside the HTTP event loop.

    ``asyncio.to_thread`` only moves evaluation of its callable and arguments.
    Passing ``db.list_series()`` as an argument evaluated the SQLite read on
    the event-loop thread first, so slow storage could freeze every API route
    before the sampler even reached its worker thread.
    """
    series = db.list_series()
    if deadlines is None:
        return pipeline_insights.sample_active_profiles(series)
    from .pipeline_sampling import sample_scheduled_profiles
    return sample_scheduled_profiles(series, PIPELINE_SNAPSHOT_INTERVAL, deadlines)


async def _pipeline_sampler():
    """Collect profile-scoped queue history without invoking an LLM."""
    deadlines = {}
    while True:
        try:
            delay = await asyncio.to_thread(_sample_pipeline_profiles, deadlines)
        except Exception as exc:
            print(f"pipeline sampler: {exc}", file=sys.stderr)
            delay = PIPELINE_SNAPSHOT_INTERVAL
        await asyncio.sleep(delay)


@asynccontextmanager
async def _lifespan(application: FastAPI):
    task = None
    if PIPELINE_SNAPSHOT_INTERVAL:
        task = asyncio.create_task(_pipeline_sampler())
        application.state.pipeline_sampler = task
    try:
        yield
    finally:
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="PromptPilot", version="0.1.0", lifespan=_lifespan)

app.include_router(workorder_router)
app.include_router(scope_delivery_router)
app.include_router(external_inbox.router)
app.include_router(agent_admin.router)
app.include_router(agent_mcp.router)


@app.exception_handler(RequestValidationError)
async def _source_settings_validation_error(request, exc):
    # Pydantic's normal details may echo a write-only token from request input.
    path = request.url.path
    if path == "/api/task-sources" or path.startswith("/api/task-sources/"):
        return JSONResponse(status_code=422, content={
            "detail": "Неверные параметры источника. Проверьте название, адрес и авторизацию.",
        })
    if path == "/api/agent-control" or path.startswith("/api/agent-control/"):
        return JSONResponse(status_code=422, content={
            "detail": "Неверные настройки проекта или подключения агента.",
        })
    return await request_validation_exception_handler(request, exc)


_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def _hostname(authority: str) -> str:
    """Lowercased host part of a Host header or URL authority, without port."""
    value = (authority or "").strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end > 0 else ""
    if value.count(":") == 1:
        value = value.split(":", 1)[0]
    return value.rstrip(".")


def _trusted_host(authority: str) -> bool:
    """Whether a page served from elsewhere could have produced this Host.

    DNS rebinding points an attacker's own hostname at 127.0.0.1, so the
    browser treats the attacker's page as same-origin with this server and the
    request carries the attacker's hostname. It cannot make the browser send a
    localhost name (browsers resolve *.localhost themselves) or an IP literal,
    so those stay allowed together with the names in PP_ALLOWED_HOSTS.
    """
    hostname = _hostname(authority)
    if not hostname:
        return False
    if "*" in ALLOWED_HOSTS or hostname in ALLOWED_HOSTS:
        return True
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_key(value: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of a serialized origin, or None if it is not one.

    Default ports are filled in: https://pp.example.com and
    https://pp.example.com:443 are one origin, another scheme or port of the
    same name is not.
    """
    try:
        parts = urlsplit((value or "").strip())
    except ValueError:
        return None
    if (parts.scheme not in _DEFAULT_PORTS or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return parts.scheme, parts.hostname.rstrip("."), port or _DEFAULT_PORTS[parts.scheme]


def _same_origin(origin: str, authority: str, scheme: str) -> bool:
    """Whether a browser Origin header is this server or an allowed origin.

    Origins compare as (scheme, host, port). A page on another port of the
    same machine is "same-site", not same-origin, and so is another scheme or
    port of a proxied name. Behind a reverse proxy the request reaches the
    upstream address while Origin keeps the public URL: that URL must be
    listed in full in PP_ALLOWED_ORIGINS — PP_ALLOWED_HOSTS only admits a
    Host name.
    """
    key = _origin_key(origin)
    if key is None:
        return False
    if key == _origin_key(f"{scheme}://{(authority or '').strip()}"):
        return True
    return any(key == _origin_key(allowed) for allowed in ALLOWED_ORIGINS)


@app.middleware("http")
async def _auth(request, call_next):
    """Optional auth: enabled by PP_API_TOKEN. Accepts Bearer <token> or
    HTTP Basic with the token as password (browser shows a native prompt).

    Regardless of the token, a state-changing request that a browser marks as
    cross-site is refused: without this, a malicious page open in the user's
    browser could POST to the loopback server (no token by default) and queue a
    task that runs with --dangerously-skip-permissions. curl/scripts don't send
    Sec-Fetch-Site, so they're unaffected.

    Without a token the loopback bind is the only boundary, and "cross-site"
    does not cover every way around it: DNS rebinding makes a hostile page
    same-origin with this server, and a page on another localhost port is
    "same-site". So a foreign Host is refused on every request, and a
    state-changing request whose Origin is neither this server nor an origin
    listed in PP_ALLOWED_ORIGINS — compared as scheme, host and port — is
    refused too. Scripts send neither a foreign Host nor an Origin and keep
    working."""
    if request.method not in _SAFE_METHODS:
        if request.headers.get("sec-fetch-site") == "cross-site":
            return Response(status_code=403, content="cross-site request refused")
    if request.url.path == agent_mcp.MCP_PATH:
        # Only this exact endpoint accepts scoped creator credentials. Its
        # router authenticates and rechecks project grants. Ordinary REST
        # mutations still require the administrator's independent token.
        if not agent_mcp._origin_allowed(request):
            return Response(status_code=403, content="Origin is not allowed")
        return await call_next(request)
    if not API_TOKEN:
        host = request.headers.get("host", "")
        if not _trusted_host(host):
            return Response(
                status_code=403,
                content="host not allowed: add it to PP_ALLOWED_HOSTS or set PP_API_TOKEN",
            )
        origin = request.headers.get("origin")
        if (request.method not in _SAFE_METHODS and origin is not None
                and not _same_origin(origin, host, request.url.scheme)):
            return Response(
                status_code=403,
                content="cross-origin request refused: add the page origin to "
                        "PP_ALLOWED_ORIGINS or set PP_API_TOKEN",
            )
        return await call_next(request)
    header = request.headers.get("authorization", "")
    ok = False
    if header.startswith("Bearer "):
        ok = secrets.compare_digest(header[7:].strip(), API_TOKEN)
    elif header.startswith("Basic "):
        try:
            _, _, password = base64.b64decode(header[6:]).decode().partition(":")
            ok = secrets.compare_digest(password, API_TOKEN)
        except Exception:
            ok = False
    if ok:
        return await call_next(request)
    return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="PromptPilot"'})

# When frozen by PyInstaller, __file__ points into the temp extraction dir
if getattr(sys, "frozen", False):
    STATIC_DIR = Path(sys._MEIPASS) / "promptpilot" / "static"
else:
    STATIC_DIR = Path(__file__).parent / "static"

# PyInstaller one-file builds unpack bundled data into a temporary directory.
# macOS may clean an old extraction directory while a launchd service is still
# running, so opening index.html lazily on every request eventually turns the
# otherwise healthy API into HTTP 500. Keep the small single-file UI in memory
# for the lifetime of the server; a broken package now also fails at startup
# instead of surfacing only when somebody opens the dashboard.
_INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
_TASK_FEED_JS = (STATIC_DIR / "task-feed.js").read_text(encoding="utf-8")
_TASK_SOURCE_SETTINGS_JS = (STATIC_DIR / "task-source-settings.js").read_text(encoding="utf-8")
_AGENT_CONNECTIONS_JS = (STATIC_DIR / "agent-connections.js").read_text(encoding="utf-8")
_AGENT_CONNECTIONS_CSS = (STATIC_DIR / "agent-connections.css").read_text(encoding="utf-8")
_WORKFLOW_PROGRESS_JS = (STATIC_DIR / "workflow-progress.js").read_text(encoding="utf-8")
_WORKFLOW_PROGRESS_CSS = (STATIC_DIR / "workflow-progress.css").read_text(encoding="utf-8")


# --- API ---

def _task_with_epf(task: TaskInDB) -> dict:
    """TaskInDB + карточка 1С-доработки (epf_jobs), если задача из /epf."""
    d = task.model_dump()
    job = db.get_epf_job_by_task(task.id)
    if job:
        d["epf"] = {
            "base_label": job["base_label"],
            "status": job["status"],
            "epf_path": job["epf_path"] or "",
        }
    return d


def _attach_workflow_attribution(tasks: list, *, queue_details: bool = True) -> list:
    """Атрибуция и честная позиция для карточек задач.

    Принадлежность задачи к миссии (workflow_id/role из workflow_runs) и
    позиция в очереди. Базовый ранг учитывает paused-серии, отложенные
    scheduled/next_run_at и, в параллельном режиме, занятые рабочие деревья.
    Lanes, budget fairness, слоты и глобальная пауза не моделируются;
    исключённые базовыми фильтрами задачи получают wait_reason.
    Расчёт read-only (worker.admission_snapshot), claim не меняется.
    """
    if not tasks:
        return tasks
    task_ids = [t.id for t in tasks]
    marks = ",".join("?" * len(task_ids))
    runs = {}
    with db._connect() as conn:
        for row in conn.execute(
            f"""SELECT r.task_id, r.workflow_id, r.role, q.round_no,
                       s.id AS stage_id, s.code AS stage_code, s.title AS stage_title
                FROM workflow_runs r
                LEFT JOIN workflow_rounds q
                  ON q.id=r.round_id AND q.workflow_id=r.workflow_id
                LEFT JOIN workflow_stages s
                  ON s.id=q.stage_id AND s.workflow_id=r.workflow_id
                WHERE r.task_id IN ({marks})
                UNION ALL
                SELECT planner_task_id, workflow_id, 'planner', NULL, NULL, NULL, NULL
                FROM workflow_plans WHERE planner_task_id IN ({marks})""", task_ids + task_ids,
        ):
            runs.setdefault(row["task_id"], []).append(dict(row))
    try:
        from .worker import admission_snapshot
        admission = (admission_snapshot() if queue_details and any(
            task.status in {TaskStatus.PENDING, TaskStatus.RATE_LIMITED}
            for task in tasks) else {})
    except Exception as exc:  # noqa: BLE001 - проекция не должна ронять API
        print(f"  !! admission_snapshot недоступен: {exc}", flush=True)
        admission = {}
    for task in tasks:
        attribution = runs.get(task.id, [])
        # Ambiguous stored links do not justify guessing a workflow or role.
        if len(attribution) == 1:
            item = attribution[0]
            task.workflow_id, task.role = item["workflow_id"], item["role"]
            task.workflow_round_no = item["round_no"]
            task.workflow_stage_id = item["stage_id"]
            task.workflow_stage_code = item["stage_code"]
            task.workflow_stage_title = item["stage_title"]
        info = admission.get(task.id)
        if info is not None:
            task.queue_position = info["queue_position"]
            task.wait_reason = info["wait_reason"]
    return tasks


def _feed_external_activity(items):
    """Decorate local business rows with observed transport facts, not execution claims."""
    by_workflow = {}
    for activity in external_inbox.client_activity():
        by_workflow[activity["workflow_id"]] = activity
    for item in items:
        if item["kind"] != "workflow" or item["source_id"] != "local":
            continue
        activity = by_workflow.get(item["object_id"])
        if activity is None:
            continue
        exact = (activity.get("assignment_current") is True
                 and activity.get("expected_version") == item.get("workflow", {}).get("state_version"))
        configured = item.get("external_execution")
        if not exact and (configured is not None or activity["state"] != "submitted"):
            continue
        info = {"client_id": activity["client_id"], "client_label": activity["client_id"],
                "state": activity["state"], "run_id": activity["run_id"],
                "last_seen_at": activity.get("last_signal_at"),
                "execution_observed": False, "historical": not exact}
        info["status_label"] = {
            "claimed": "Приложение получило задание. Сигнал не доказывает активную работу модели.",
            "submitted": "Результат передан в процесс. Проверки и приёмка учитываются отдельно.",
            "submitting": "Передача результата ещё не подтверждена.",
            "unknown": "Исход сдачи требует сверки. Повторная выдача остановлена.",
        }.get(activity["state"], "Состояние подключения требует уточнения.")
        if not exact:
            info["status_label"] = "Последняя подтверждённая сдача внешнего исполнителя."
        if exact and activity["state"] == "claimed" and item["status"] == "blocked":
            item.update(status="active", status_label="Задание получено",
                        status_reason="Внешнее приложение подтвердило получение текущего задания.")
        if exact and activity["state"] == "unknown":
            item.update(status="needs_attention", status_label="Требуется сверка сдачи",
                        status_reason="Исход отправки неизвестен. Повторная выдача остановлена до сверки.")
        item["external_execution"] = info


class TaskSourceDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(min_length=1, max_length=64)


class TaskSourceProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_id: str | None = Field(default=None, min_length=1, max_length=48)
    draft: task_source_settings.SourceDraft | None = None


@app.get("/api/task-sources")
def api_task_source_settings():
    try:
        return task_source_settings.get_settings()
    except task_source_settings.SettingsError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


@app.post("/api/task-sources/probe")
def api_task_source_probe(request: TaskSourceProbeRequest):
    if (request.source_id is None) == (request.draft is None):
        raise HTTPException(400, "Выберите сохранённый источник или укажите настройки подключения")
    try:
        return task_source_settings.probe_source(source_id=request.source_id, draft=request.draft)
    except task_source_settings.SettingsError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


@app.put("/api/task-sources/{source_id}")
def api_task_source_save(source_id: str, request: task_source_settings.SourceUpdate):
    if source_id != request.id:
        raise HTTPException(400, "Идентификатор источника не совпадает")
    try:
        return task_source_settings.upsert_source(source_id, request)
    except task_source_settings.SettingsError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


@app.delete("/api/task-sources/{source_id}")
def api_task_source_delete(source_id: str, request: TaskSourceDeleteRequest):
    try:
        return task_source_settings.delete_source(source_id, request.revision)
    except task_source_settings.SettingsError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


@app.get("/api/task-feed")
def api_task_feed(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    status: Optional[task_feed.FeedStatus] = None,
    kind: Optional[task_feed.FeedKind] = None,
    q: Optional[str] = Query(default=None, max_length=200),
    local_only: bool = False,
    include_hidden: bool = False,
    source_id: Optional[str] = Query(default=None, min_length=1, max_length=64,
                                     pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$"),
):
    # local_only is also the federation recursion boundary for upgraded peers.
    try:
        items = task_feed.list_local_items()
        _feed_external_activity(items)
    except task_feed.FeedUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    sources = [task_feed.local_source()]
    errors = []
    if not local_only:
        remote = task_sources.list_source_items()
        items.extend(remote["items"])
        sources.extend(remote["sources"])
        errors = remote["errors"]
        # Preferences belong to this dashboard. Peer exports retain every item.
        try:
            items = task_feed_visibility.apply(items, include_hidden=include_hidden)
        except task_feed.FeedUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
    if source_id:
        if source_id not in {source["id"] for source in sources}:
            raise HTTPException(404, "Источник не зарегистрирован")
        items = [item for item in items if item["source_id"] == source_id]
    selected = task_feed.paginate_items(
        items, limit=limit, offset=offset, status=status, kind=kind, q=q)
    counted = [item for item in items if (kind is None or item["kind"] == kind)
               and (not q or q.casefold().strip() in
                    (item["title"] + " " + item["objective"]).casefold())]
    counts = {state: sum(item["status"] == state for item in counted)
              for state in task_feed.STATUSES}
    return {**selected, "sources": sources, "errors": errors, "counts": counts}


class FeedVisibilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    hidden: bool


@app.put("/api/task-feed/{source_id}/{kind}/{object_id}/visibility")
def api_task_feed_visibility(
    request: FeedVisibilityRequest,
    source_id: str = PathParam(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"),
    kind: task_feed.FeedKind = PathParam(),
    object_id: str = PathParam(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"),
):
    # Only a local preference write; never forwards a mutation to a source.
    task_feed_visibility.set_hidden(source_id, kind, object_id, request.hidden)
    return {"ok": True, "hidden": request.hidden}


@app.get("/api/task-feed/local/{kind}/{object_id}")
def api_task_feed_detail(kind: task_feed.FeedKind, object_id: str):
    try:
        detail = task_feed.get_detail(kind, object_id)
        if kind == "workflow":
            _feed_external_activity([detail["item"]])
            detail["external_execution"] = detail["item"].get("external_execution")
            detail["external_result"] = external_inbox.client_result(object_id)
        return detail
    except task_feed.ItemNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except task_feed.FeedUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/task-feed/{source_id}/{kind}/{object_id}")
def api_task_feed_source_detail(source_id: str, kind: task_feed.FeedKind,
                                object_id: str):
    if source_id == "local":
        return api_task_feed_detail(kind, object_id)
    if kind == "task":
        if len(object_id) > 19 or not object_id.isascii() or not object_id.isdecimal():
            raise HTTPException(404, "Задача источника не найдена")
        object_id = int(object_id)
        if object_id < 1 or object_id > 2**63 - 1:
            raise HTTPException(404, "Задача источника не найдена")
    detail = task_sources.get_source_detail(source_id, kind, object_id)
    if detail.get("item") is None:
        error = detail.get("error", {})
        code = 404 if error.get("code") in {"source_not_found", "not_found"} else 503
        raise HTTPException(code, error.get("message", "Источник временно недоступен"))
    return detail


@app.get("/api/tasks")
def api_list_tasks(status: Optional[TaskStatus] = None, limit: int = 50, offset: int = 0):
    tasks = _attach_workflow_attribution(
        db.list_tasks(status=status, limit=limit, offset=offset))
    return [_task_with_epf(t) for t in tasks]


@app.post("/api/tasks", response_model=TaskInDB, status_code=201)
def api_create_task(task: TaskCreate):
    # Allowlist providers: an unknown name would otherwise be turned into a raw
    # command by build_cmd's fallback (provider='touch x' → run `touch x`). The
    # UI only ever offers registered providers, so this rejects nothing real.
    if task.provider and task.provider not in load_providers():
        raise HTTPException(400, f"Неизвестный провайдер «{task.provider}»")
    if task.rights:
        # Refuse up front what the worker would refuse at run time.
        cfg = load_providers().get(task.provider or DEFAULT_CLI, {})
        if not rights_supported(cfg, task.rights):
            raise HTTPException(
                400, f"Провайдер «{task.provider or DEFAULT_CLI}» не умеет ограничивать "
                     f"права до «{task.rights}» (задайте rights в providers.json)")
        if task.herdr_target and task.rights != "full":
            raise HTTPException(400, "Задачу в открытую сессию herdr нельзя ограничить")
    return db.create_task(task)


@app.get("/api/tasks/{task_id}")
def api_get_task(task_id: int):
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    # Point reads enrich only this task; queue ranking belongs to the list.
    return _task_with_epf(_attach_workflow_attribution([task], queue_details=False)[0])


@app.patch("/api/tasks/{task_id}", response_model=dict)
def api_update_task(task_id: int, update: TaskUpdate):
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    if update.status == TaskStatus.CANCELLED:
        # Cancelling settles the task; a priority change alongside it is moot, so
        # don't half-apply both (the old code cancelled, then 400'd on priority).
        if task.status == TaskStatus.RUNNING:
            # running: ask the worker to kill the process (it polls every ~2s)
            if not db.request_cancel(task_id):
                raise HTTPException(400, "Task is no longer running")
        elif not db.cancel_task(task_id):
            raise HTTPException(400, "Can only cancel pending, rate_limited or running tasks")
        return {"ok": True}

    if update.status is not None:
        raise HTTPException(400, "Через API поддерживается только отмена (status=cancelled)")

    # Сначала проверяем ВСЁ, пишем одним запросом: иначе правка «провайдер +
    # приоритет» с опечаткой в провайдере успевала применить приоритет и
    # вернуть 400 — половина применена, а человеку сказано «не вышло».
    fields = {}
    if update.priority is not None:
        fields["priority"] = update.priority
    if update.provider is not None:
        provider = update.provider.strip()
        if provider and provider not in load_providers():
            raise HTTPException(400, f"Провайдер «{provider}» не найден")
        fields["provider"] = provider or None
    if update.model is not None:
        fields["model"] = update.model.strip() or None
    if update.effort is not None:
        effort = update.effort.strip().lower()
        if effort and effort not in EFFORT_LEVELS:
            raise HTTPException(400, f"Эффорт: {', '.join(EFFORT_LEVELS)} или пусто")
        fields["effort"] = effort or None
    if update.recurrence is not None:
        recurrence = update.recurrence.strip()
        if recurrence and db.parse_recurrence(recurrence) is None:
            raise HTTPException(400, "Повтор не разобран: «6h», «90m», «daily@09:00»")
        if recurrence and db.workorder_recurrence_forbidden(task_id):
            raise HTTPException(409, "Workorder tasks cannot acquire a recurring schedule")
        fields["recurrence"] = recurrence or None
    if update.scheduled_at is not None:
        fields["scheduled_at"] = update.scheduled_at
    if update.working_dir is not None:
        fields["working_dir"] = update.working_dir.strip() or None
    if fields and not db.update_task_fields(task_id, fields):
        raise HTTPException(400, "Править можно только задачу в очереди (pending/rate_limited)")

    return {"ok": True}


@app.get("/api/schedule")
def api_schedule():
    """Повторяющиеся задачи как серии: период, следующий запуск, исход прошлого."""
    return db.list_series()


class SeriesUpdate(BaseModel):
    title: Optional[str] = None
    recurrence: Optional[str] = None
    temporary_recurrence: Optional[str] = None
    temporary_until: Optional[datetime] = None
    temporary_empty_limit: Optional[int] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    priority: Optional[int] = None
    task_timeout: Optional[int] = None


class SeriesAction(BaseModel):
    action: str
    retry_blocked: bool = False


class PipelinePriorityUpdate(BaseModel):
    level: str
    run_now: bool = False


@app.patch("/api/schedule/{series_id}")
def api_update_series(series_id: int, update: SeriesUpdate):
    fields = {}
    supplied = update.model_fields_set
    if "title" in supplied:
        fields["title"] = (update.title or "").strip() or "Повторяющаяся задача"
    if "recurrence" in supplied:
        recurrence = (update.recurrence or "").strip()
        if not recurrence or db.parse_recurrence(recurrence) is None:
            raise HTTPException(400, "Повтор не разобран: «6h», «90m», «daily@09:00»")
        fields["base_recurrence"] = recurrence
    if "temporary_recurrence" in supplied:
        temporary = (update.temporary_recurrence or "").strip()
        if temporary and db.parse_recurrence(temporary) is None:
            raise HTTPException(400, "Временный интервал не разобран")
        fields["temporary_recurrence"] = temporary or None
    if "temporary_until" in supplied:
        fields["temporary_until"] = update.temporary_until
    if "temporary_empty_limit" in supplied:
        if update.temporary_empty_limit is not None and not 1 <= update.temporary_empty_limit <= 20:
            raise HTTPException(400, "Порог ПУСТО: от 1 до 20")
        fields["temporary_empty_limit"] = update.temporary_empty_limit
    if "provider" in supplied:
        provider = (update.provider or "").strip()
        if provider and provider not in load_providers():
            raise HTTPException(400, f"Провайдер «{provider}» не найден")
        fields["provider"] = provider or None
    if "model" in supplied:
        fields["model"] = (update.model or "").strip() or None
    if "effort" in supplied:
        effort = (update.effort or "").strip().lower()
        if effort and effort not in EFFORT_LEVELS:
            raise HTTPException(400, f"Эффорт: {', '.join(EFFORT_LEVELS)} или пусто")
        fields["effort"] = effort or None
    if "priority" in supplied:
        if update.priority is None or not 1 <= update.priority <= 10:
            raise HTTPException(400, "Приоритет: от 1 до 10")
        fields["priority"] = update.priority
    if "task_timeout" in supplied:
        if update.task_timeout is not None and update.task_timeout < 0:
            raise HTTPException(400, "Таймаут не может быть отрицательным")
        fields["task_timeout"] = update.task_timeout
    if not fields or not db.update_series(series_id, fields):
        raise HTTPException(404, "Активная серия не найдена")
    return db.get_series(series_id)


@app.post("/api/schedule/{series_id}/action")
def api_series_action(series_id: int, body: SeriesAction):
    if body.action not in ("run_now", "pause", "resume", "end"):
        raise HTTPException(400, "Неизвестное действие")
    if body.retry_blocked and body.action != "run_now":
        raise HTTPException(400, "Повтор блокированных задач доступен только для run_now")
    try:
        if not db.series_action(series_id, body.action, retry_blocked=body.retry_blocked):
            raise HTTPException(400, "Действие неприменимо к этой серии")
        return {"ok": True, "series": db.get_series(series_id)}
    except sqlite3.OperationalError as exc:
        code = getattr(exc, "sqlite_errorcode", None)
        busy = (type(code) is int and code & 0xff in {5, 6}) or (
            code is None and str(exc).lower().startswith((
                "database is locked", "database table is locked", "database schema is locked")))
        if not busy:
            raise
        # A write may already have committed before a readback became busy.
        # Never claim it did not happen or automatically replay the action.
        raise HTTPException(
            503, "Действие не удалось подтвердить: расписание временно занято. "
                 "Обновите состояние перед повтором действия.",
            headers={"Retry-After": "1"},
        ) from exc


class ItemHoldResolutionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    expected_head: str = Field(pattern=r"^[0-9a-f]{40}$", strict=True)
    expected_task_id: int = Field(gt=0, le=2**63 - 1, strict=True)
    expected_raw_holds_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    request_nonce: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", strict=True)


def _item_hold_api(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, "Series not found") from exc
    except db.ItemHoldResolutionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except sqlite3.OperationalError as exc:
        code = getattr(exc, "sqlite_errorcode", None)
        busy = (type(code) is int and code & 0xff in {5, 6}) or (
            code is None and str(exc).lower().startswith((
                "database is locked", "database table is locked", "database schema is locked")))
        if not busy:
            raise
        raise HTTPException(
            503, "Hold metadata is busy. Reconcile the request nonce receipt before retrying.",
            headers={"Retry-After": "1"},
        ) from exc


@app.get("/api/schedule/{series_id}/holds")
def api_pipeline_item_holds(series_id: int):
    return _item_hold_api(db.list_pipeline_item_holds, series_id)


@app.get("/api/schedule/{series_id}/hold-resolutions/{request_nonce}")
def api_pipeline_item_hold_resolution(series_id: int, request_nonce: str):
    receipt = _item_hold_api(db.get_pipeline_item_hold_resolution, series_id, request_nonce)
    if receipt is None:
        raise HTTPException(404, "No committed resolution for this nonce")
    return receipt


@app.post("/api/schedule/{series_id}/holds/{number}/resolve")
def api_resolve_pipeline_item_hold(series_id: int, number: int,
                                   body: ItemHoldResolutionRequest):
    return _item_hold_api(db.resolve_pipeline_item_hold, series_id, number,
                          **body.model_dump())

@app.get("/api/pipeline-insights/profiles")
def api_pipeline_profiles():
    return pipeline_insights.list_profiles()


@app.get("/api/pipeline-insights/{profile_id}/execution-profiles")
def api_pipeline_execution_profiles(profile_id: str):
    try:
        return pipeline_execution_profiles.read(profile_id)
    except KeyError as exc:
        raise HTTPException(404, "Execution profiles are not configured") from exc


class PipelineExecutionProfileUpdate(BaseModel):
    roles: dict[str, pipeline_execution_profiles.ExecutionRole] | None = None
    activate: bool = False
    fix_route: pipeline_execution_profiles.FixRoute | None = None


@app.put("/api/pipeline-insights/{profile_id}/execution-profiles/{name}")
def api_save_pipeline_execution_profile(profile_id: str, name: str,
                                        update: PipelineExecutionProfileUpdate):
    try:
        return pipeline_execution_profiles.save(profile_id, name, update.roles,
                                                activate=update.activate, fix_route=update.fix_route)
    except KeyError as exc:
        raise HTTPException(404, "Execution profiles are not configured") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/pipeline-insights/{profile_id}/report")
def api_pipeline_report(
        profile_id: str,
        hours: int = Query(24),
        refresh: bool = False,
        format: str = Query("json", pattern="^(json|markdown)$")):
    try:
        report = pipeline_insights.build_period_report(
            profile_id, db.list_series(), hours=hours,
            refresh_delivery=refresh)
        if format == "markdown":
            return Response(
                content=pipeline_insights.render_period_report_markdown(report),
                media_type="text/markdown")
        return report
    except KeyError:
        raise HTTPException(404, "Профиль анализа конвейера не найден")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, str(exc))


@app.get("/api/pipeline-insights/{profile_id}")
def api_pipeline_insights(profile_id: str, refresh: bool = False):
    try:
        series = db.list_series()
        if not refresh:
            return pipeline_insights.read_cached(profile_id, series)
        return pipeline_insights.analyze(
            profile_id, series, use_cache=False, refresh_diagnostics=True)
    except KeyError:
        raise HTTPException(404, "Профиль анализа не найден")
    except (RuntimeError, ValueError, OSError) as exc:
        raise HTTPException(503, str(exc))


@app.post("/api/pipeline-insights/{profile_id}/queues/{queue_id}/items/{kind}/{number}/priority")
def api_pipeline_item_priority(profile_id: str, queue_id: str, kind: str, number: int,
                               body: PipelinePriorityUpdate):
    try:
        return pipeline_insights.set_item_priority(
            profile_id, queue_id, kind, number, body.level.lower(), body.run_now,
            db.list_series(),
        )
    except KeyError:
        raise HTTPException(404, "Профиль анализа не найден")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, str(exc))


@app.delete("/api/tasks/{task_id}", response_model=dict)
def api_delete_task(task_id: int):
    task = db.get_task(task_id)
    if task and task.status.value == "running":
        raise HTTPException(409, "Cancel the running task and wait for it to stop first")
    if not db.delete_task(task_id):
        raise HTTPException(404, "Task not found")
    return {"ok": True}


@app.post("/api/tasks/{task_id}/reset", response_model=dict)
def api_reset_task(task_id: int):
    if not db.reset_task(task_id):
        task = db.get_task(task_id)
        if (task and task.status.value == "running"
                and db.task_has_live_pipeline_target_reservation(task_id)):
            raise HTTPException(
                409,
                "This pipeline task still owns a live provider/target; cancel it "
                "and wait for cleanup before resetting",
            )
        raise HTTPException(400, "Task not found or not in running state")
    return {"ok": True}


@app.get("/api/stats", response_model=Stats)
def api_stats():
    return db.get_stats()


@app.get("/api/stats/costs", response_model=CostStats)
def api_cost_stats():
    return db.get_cost_stats()


class NoteBody(BaseModel):
    text: str = ""


@app.post("/api/tasks/{task_id}/note")
def api_set_note(task_id: int, body: NoteBody):
    """Дописать решателю. Пустой текст убирает приписку.

    Живёт при задаче, а не при прогоне: идущий прогон её уже не увидит, зато
    увидит следующий — в том числе повтор после rate limit или срыва среды.
    """
    if not db.set_note(task_id, body.text):
        raise HTTPException(404, "Задача не найдена")
    return {"ok": True, "note": body.text or None}


# --- Workflow orchestrator W0/W1 ------------------------------------------


def _setup_check(code: str, status: str, message: str) -> WorkflowSetupCheck:
    return WorkflowSetupCheck(code=code, status=status, message=message)


# Preflight probes start other programs, and starting one is not instant: a
# cold powershell.exe on a loaded Windows machine takes seconds. This is a
# "the process hung" limit, not a measure of how long a parse should take.
_PROBE_TIMEOUT = 20


def _validate_gate_syntax(command: str) -> tuple[str, str]:
    """Parse one gate command without executing it.

    Returns the check status: "ok" when the parser accepted the command,
    "error" when it rejected it, and "warning" when the parser could not be
    run at all — not managing to check is not proof the command is broken.
    """
    try:
        if os.name == "nt":
            env = os.environ.copy()
            env["PP_GATE_VALIDATE_COMMAND"] = command
            script = (
                "$tokens=$null; $errors=$null; "
                "[System.Management.Automation.Language.Parser]::ParseInput("
                "$env:PP_GATE_VALIDATE_COMMAND,[ref]$tokens,[ref]$errors) | Out-Null; "
                "if($errors.Count){$errors | ForEach-Object {$_.Message}; exit 1}"
            )
            parsed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=_PROBE_TIMEOUT,
                errors="replace", env=env,
            )
        else:
            parsed = subprocess.run(
                ["/bin/sh", "-n", "-c", command], capture_output=True,
                text=True, timeout=_PROBE_TIMEOUT, errors="replace",
            )
    except subprocess.TimeoutExpired:
        return "warning", f"синтаксис не проверен: парсер не ответил за {_PROBE_TIMEOUT} с"
    except (OSError, subprocess.SubprocessError) as exc:
        return "warning", f"синтаксис не проверен: не удалось запустить parser ({exc})"
    detail = ((parsed.stdout or "") + (parsed.stderr or "")).strip()
    return ("ok" if parsed.returncode == 0 else "error"), detail


@app.post(
    "/api/workflows/validate-setup",
    response_model=WorkflowSetupValidationResponse,
)
def api_validate_workflow_setup(request: WorkflowSetupValidationRequest):
    """Validate repository, branch, providers and gate syntax without mutation."""
    checks: list[WorkflowSetupCheck] = []
    # Required checks that could not be performed at all (a probe timed out).
    # They are not errors and not successes: nothing was proven either way.
    unverified: list[str] = []
    repo = Path(request.repository_path).expanduser()
    if not repo.exists():
        checks.append(_setup_check("repository", "error", "Каталог репозитория не найден"))
    elif not repo.is_dir():
        checks.append(_setup_check("repository", "error", "Путь не является каталогом"))
    else:
        try:
            git = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=_PROBE_TIMEOUT, errors="replace",
            )
            if git.returncode:
                checks.append(_setup_check(
                    "repository", "error", "Каталог не является доступным Git-репозиторием",
                ))
            else:
                checks.append(_setup_check(
                    "repository", "ok", f"Git-репозиторий: {git.stdout.strip()}",
                ))
        # A git that did not answer in time proves nothing about the directory;
        # a git that cannot be started at all is a real problem. Keep them apart
        # — TimeoutExpired is a SubprocessError, so it has to be caught first.
        except subprocess.TimeoutExpired:
            unverified.append("repository")
            checks.append(_setup_check(
                "repository", "warning",
                f"не проверен: git не ответил за {_PROBE_TIMEOUT} с",
            ))
        except (OSError, subprocess.SubprocessError) as exc:
            checks.append(_setup_check("repository", "error", f"Git недоступен: {exc}"))

    try:
        branch = subprocess.run(
            ["git", "check-ref-format", "--branch", request.candidate_branch],
            capture_output=True, text=True, timeout=_PROBE_TIMEOUT, errors="replace",
        )
        checks.append(_setup_check(
            "branch", "ok" if branch.returncode == 0 else "error",
            (f"Допустимое имя ветки: {request.candidate_branch}"
             if branch.returncode == 0 else "Недопустимое имя Git-ветки"),
        ))
    except subprocess.TimeoutExpired:
        unverified.append("branch")
        checks.append(_setup_check(
            "branch", "warning", f"не проверено: git не ответил за {_PROBE_TIMEOUT} с",
        ))
    except (OSError, subprocess.SubprocessError) as exc:
        checks.append(_setup_check("branch", "error", f"Git недоступен: {exc}"))

    configured = load_providers()
    for name in dict.fromkeys(request.providers):
        info = configured.get(name)
        if not info:
            checks.append(_setup_check("provider", "error", f"Провайдер «{name}» не настроен"))
        elif not provider_available(info):
            checks.append(_setup_check("provider", "error", f"Провайдер «{name}» недоступен"))
        else:
            checks.append(_setup_check("provider", "ok", f"Провайдер «{name}» доступен"))

    if not request.gate_commands:
        checks.append(_setup_check(
            "gate", "warning", "Gate-команды не заданы: функциональная готовность не проверяется",
        ))
    for index, command in enumerate(request.gate_commands, start=1):
        if isinstance(command,str):
            status, detail = _validate_gate_syntax(command)
        else:
            from .declared_gates import prepare
            prepared = prepare([command.model_dump(mode="json")],request.repository_path)
            status = "error" if prepared["validation_errors"] else "ok"
            detail = "; ".join(prepared["validation_errors"])
        if status == "warning":
            # A gate the operator did specify, whose syntax we could not check.
            unverified.append(f"gate#{index}")
        checks.append(_setup_check(
            "gate", status,
            (f"Gate #{index}: синтаксис корректен" if status == "ok"
             else f"Gate #{index}: {detail or 'ошибка синтаксиса'}"),
        ))

    # ready opens «Создать и запустить» in the wizard, so it must mean «checked
    # and fine», not merely «nothing came back wrong». A probe that did not
    # answer keeps its own warning status — the message says what was not
    # checked — but readiness is withheld: an unchecked gate must not let an
    # unattended run start. A gate nobody specified is a different thing: there
    # is nothing to check, and that warning stays non-blocking.
    return WorkflowSetupValidationResponse(
        ready=(not any(check.status == "error" for check in checks)
               and not unverified),
        checks=checks,
    )


@app.post("/api/workflows", response_model=WorkflowInDB, status_code=201)
def api_create_workflow(workflow: WorkflowCreate):
    try:
        # One transaction: no other request can observe/start an intermediate
        # draft before its supplied plan and approval barrier have been stored.
        if workflow.plan:
            WorkflowPlanReplace(
                expected_version=0, stages=workflow.plan)
        with db._connect(immediate=True) as conn:
            created = db.create_workflow(workflow, conn=conn)
            if workflow.plan:
                workflows.provide_plan(created.id, WorkflowPlanReplace(
                    expected_version=created.state_version,
                    stages=workflow.plan,
                ), conn=conn)
            return db.get_workflow(created.id, conn=conn)
    except db.WorkflowConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        # невалидный план (например, финал не integration) — миссии в БД нет,
        # slug свободен, повторный запрос с исправленным планом пройдёт
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/workflows", response_model=List[WorkflowInDB])
def api_list_workflows(
    status: Optional[WorkflowStatus] = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    return db.list_workflows(
        status=status.value if status else None,
        limit=limit,
        offset=offset,
    )


@app.get("/api/workflows/{workflow_id}", response_model=WorkflowInDB)
def api_get_workflow(workflow_id: str):
    workflow = db.get_workflow(workflow_id)
    if not workflow:
        raise HTTPException(404, "Workflow not found")
    return workflow


@app.get("/api/workflows/{workflow_id}/progress")
def api_workflow_progress(workflow_id: str):
    from . import workflow_progress
    try:
        return workflow_progress.get_progress(workflow_id)
    except workflow_progress.ProgressNotFound:
        raise HTTPException(404, "Workflow not found") from None
    except workflow_progress.ProgressUnavailable:
        raise HTTPException(503, "Workflow progress is unavailable") from None


@app.patch("/api/workflows/{workflow_id}", response_model=WorkflowInDB)
def api_update_workflow(workflow_id: str, update: WorkflowUpdate):
    try:
        db.update_workflow(workflow_id, update)
        return workflows.advance_workflow(workflow_id)
    except db.WorkflowNotFoundError as exc:
        raise HTTPException(404, "Workflow not found") from exc
    except db.WorkflowConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get(
    "/api/workflows/{workflow_id}/rounds",
    response_model=List[WorkflowRoundInDB],
)
def api_list_workflow_rounds(workflow_id: str):
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    return db.list_workflow_rounds(workflow_id)


@app.get(
    "/api/workflows/{workflow_id}/rounds/{round_id}/runs",
    response_model=List[WorkflowRunInDB],
)
def api_list_workflow_runs(workflow_id: str, round_id: str):
    round_data = db.get_workflow_round(round_id)
    if not round_data or round_data.workflow_id != workflow_id:
        raise HTTPException(404, "Workflow round not found")
    return db.list_workflow_runs(round_id)


@app.get("/api/stats/tokens")
def api_token_stats():
    """Structured counters recorded atomically by the completing worker."""
    from . import usage_conveyor

    return usage_conveyor.summary()


class NoteBody(BaseModel):
    text: str = ""


HEALTH_PROCESS_NAMES = (
    "server", "worker", "cascade", "verdict_watcher",
    "bot", "bot_vk", "quota_failover",
)
HEALTH_LABELS = {
    "server": "сервер API", "worker": "воркер задач",
    "cascade": "каскад ревью", "verdict_watcher": "вотчер вердиктов",
    "bot": "Telegram-бот", "bot_vk": "VK-бот",
    "quota_failover": "вотчер лестницы смен",
}
HEALTH_PIDS_PATH = Path(__file__).resolve().parent.parent / ".pp-pids.json"
# квен-H3: якорь = корень репозитория (тот же, что у лаунчеров);
# DB_DIR.parent в frozen/Docker расползается с этим путём


def _pid_alive(pid: int):
    """True/False/None(не знаем). Квен-L11: ACCESS_DENIED — не «смерть»;
    прототипы ctypes заданы явно, HANDLE не урезается."""
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except (PermissionError, OSError, OverflowError):
            return None
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # noqa: N806 - win api
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                         ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetLastError.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, 0, int(pid))
        if not handle:
            # 5 = ERROR_ACCESS_DENIED: процесс чужой/элевированный — жив
            return None if kernel32.GetLastError() == 5 else False
        kernel32.CloseHandle(handle)
        return True
    except Exception:  # noqa: BLE001 - не-Windows или без прав: не знаем
        return None


@app.get("/api/health/processes")
def api_health_processes():
    try:
        pids = json.loads(HEALTH_PIDS_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        pids = {}
    if not isinstance(pids, dict):
        pids = {}
    runtime = db.worker_runtime_status()
    worker_state = ("alive" if runtime["state"] == "online" else
                    "dead" if runtime.get("heartbeat_at") else "unknown")
    processes = [
        {"name": "server", "label": HEALTH_LABELS["server"], "pid": os.getpid(),
         "state": "alive", "alive": True},
        {"name": "worker", "label": HEALTH_LABELS["worker"],
         "pid": runtime.get("pid"), "state": worker_state,
         "alive": None if worker_state == "unknown" else worker_state == "alive",
         "heartbeat_at": runtime.get("heartbeat_at"), "paused": runtime["paused"]},
    ]
    for name in HEALTH_PROCESS_NAMES:
        if name in {"server", "worker"}:
            continue
        raw = pids.get(name)
        pid = raw if type(raw) is int and 0 < raw <= 2**32 - 1 else 0
        if not pid:
            continue  # Optional companions are not required by a core install.
        alive = _pid_alive(pid)
        state = "unknown" if alive is None else "alive" if alive else "dead"
        processes.append({"name": name, "label": HEALTH_LABELS.get(name, name),
                          "pid": pid, "state": state, "alive": alive})
    return {
        "ok": all(p["state"] == "alive" for p in processes),
        "processes": processes,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get(
    "/api/workflows/{workflow_id}/events",
    response_model=List[WorkflowEventInDB],
)
def api_list_workflow_events(
    workflow_id: str,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
    tail: bool = Query(default=False),
):
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    return db.list_workflow_events(workflow_id, after_seq=after_seq, limit=limit, tail=tail)


@app.get(
    "/api/workflows/{workflow_id}/findings",
    response_model=List[WorkflowFindingInDB],
)
def api_list_workflow_findings(
    workflow_id: str,
    status: Optional[FindingStatus] = None,
):
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    return db.list_workflow_findings(
        workflow_id, status=status.value if status else None
    )


@app.get("/api/workflows/{workflow_id}/memory")
def api_get_memory(workflow_id: str):
    return db.list_memory(workflow_id)


@app.put("/api/workflows/{workflow_id}/memory")
def api_put_memory(workflow_id: str, body: dict):
    """Заметки памяти миссии (например memory.md). Замена целиком;
    лимит 16КБ на заметку — осознанный отказ, не обрезка."""
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    name = str(body.get("name") or "memory.md")
    content = str(body.get("content") or "")
    ok, msg = db.save_memory(workflow_id, name, content,
                             scope_stage=body.get("scope_stage"))
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "name": name}


@app.delete("/api/workflows/{workflow_id}/memory/{name}")
def api_delete_memory(workflow_id: str, name: str):
    if not db.delete_memory(workflow_id, name):
        raise HTTPException(404, "Note not found")
    return {"ok": True}


@app.get(
    "/api/workflows/{workflow_id}/artifacts",
    response_model=List[WorkflowArtifactInDB],
)
def api_list_workflow_artifacts(
    workflow_id: str,
    round_id: Optional[str] = None,
):
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    if round_id:
        round_data = db.get_workflow_round(round_id)
        if not round_data or round_data.workflow_id != workflow_id:
            raise HTTPException(404, "Workflow round not found")
    return db.list_workflow_artifacts(workflow_id, round_id=round_id)


@app.get(
    "/api/workflows/{workflow_id}/plan",
    response_model=Optional[WorkflowPlanInDB],
)
def api_get_workflow_plan(workflow_id: str):
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    return db.get_workflow_plan(workflow_id)


@app.get(
    "/api/workflows/{workflow_id}/stages",
    response_model=List[WorkflowStageInDB],
)
def api_list_workflow_stages(workflow_id: str):
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    return db.list_workflow_stages(workflow_id)


def _workflow_action(call, *args):
    try:
        return call(*args)
    except db.WorkflowNotFoundError as exc:
        raise HTTPException(404, "Workflow not found") from exc
    except db.WorkflowConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post(
    "/api/workflows/{workflow_id}/start",
    response_model=WorkflowInDB,
)
def api_start_workflow(workflow_id: str, request: WorkflowStartRequest):
    started = _workflow_action(workflows.start_workflow, workflow_id, request)
    return workflows.advance_workflow(started.id)


@app.post(
    "/api/workflows/{workflow_id}/plan/dispatch",
    response_model=WorkflowPlanInDB,
)
def api_dispatch_workflow_planner(
    workflow_id: str, dispatch: WorkflowPlanDispatch
):
    if dispatch.provider and dispatch.provider not in load_providers():
        raise HTTPException(400, f"Неизвестный провайдер «{dispatch.provider}»")
    return _workflow_action(workflows.dispatch_planner, workflow_id, dispatch)


@app.post(
    "/api/workflows/{workflow_id}/plan/amend",
    response_model=List[WorkflowStageInDB],
)
def api_amend_workflow_plan(
    workflow_id: str, amendment: WorkflowPlanAmend,
):
    """F5: правка хвоста утверждённого плана (opt-in, замороженный префикс
    неприкосновенен, событие plan.amended с причиной)."""
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    return _workflow_action(workflows.amend_plan, workflow_id, amendment)


@app.put(
    "/api/workflows/{workflow_id}/plan",
    response_model=List[WorkflowStageInDB],
)
def api_replace_workflow_plan(
    workflow_id: str, replacement: WorkflowPlanReplace
):
    return _workflow_action(workflows.replace_plan, workflow_id, replacement)


@app.post(
    "/api/workflows/{workflow_id}/plan/approve",
    response_model=WorkflowInDB,
)
def api_approve_workflow_plan(
    workflow_id: str, approval: WorkflowPlanApproval
):
    approved = _workflow_action(workflows.approve_plan, workflow_id, approval)
    return workflows.advance_workflow(approved.id)


@app.post(
    "/api/workflows/{workflow_id}/dispatch",
    response_model=WorkflowDispatchResult,
)
def api_dispatch_workflow_task(
    workflow_id: str, dispatch: WorkflowTaskDispatch
):
    if dispatch.provider and dispatch.provider not in load_providers():
        raise HTTPException(400, f"Неизвестный провайдер «{dispatch.provider}»")
    return _workflow_action(workflows.dispatch_task, workflow_id, dispatch)


@app.post(
    "/api/workflows/{workflow_id}/gate",
    response_model=WorkflowInDB,
)
def api_record_workflow_gate(
    workflow_id: str, decision: WorkflowGateDecision
):
    return _workflow_action(workflows.record_gate, workflow_id, decision)


@app.post("/api/workflows/{workflow_id}/gate/recover", response_model=WorkflowInDB)
def api_recover_workflow_gate(workflow_id: str, request: WorkflowGateRecovery):
    from .gate_execution import recover_unknown_gate

    return _workflow_action(recover_unknown_gate, workflow_id, request)


@app.post(
    "/api/workflows/{workflow_id}/review",
    response_model=WorkflowInDB,
)
def api_record_workflow_review(
    workflow_id: str, decision: WorkflowReviewDecision
):
    return _workflow_action(workflows.record_review, workflow_id, decision)


@app.get(
    "/api/workflows/{workflow_id}/external",
    response_model=WorkflowExternalAssignment,
)
def api_workflow_external(workflow_id: str):
    """The assignment of the current stage done outside PromptPilot (issue #122)."""
    try:
        assignment = workflows.external_assignment(workflow_id)
    except db.WorkflowNotFoundError as exc:
        raise HTTPException(404, "Workflow not found") from exc
    if assignment is None:
        raise HTTPException(404, "У текущего раунда нет внешнего задания")
    return assignment


@app.post(
    "/api/workflows/{workflow_id}/external-request",
    response_model=WorkflowInDB,
)
def api_workflow_external_request(workflow_id: str, request: WorkflowExternalRequest):
    return _workflow_action(workflows.request_external, workflow_id,
                            request.expected_version)


@app.post(
    "/api/workflows/{workflow_id}/external-result",
    response_model=WorkflowInDB,
)
def api_workflow_external_result(workflow_id: str, submission: WorkflowExternalResult):
    submitted = _workflow_action(workflows.submit_external_result, workflow_id, submission)
    return workflows.advance_workflow(submitted.id)


@app.get("/api/workflows/{workflow_id}/elicitation")
def api_workflow_elicitation(workflow_id: str):
    from . import workflow_elicitation
    return _workflow_action(workflow_elicitation.get, workflow_id)


@app.post("/api/workflows/{workflow_id}/elicitation/answer", response_model=WorkflowInDB)
def api_workflow_elicitation_answer(workflow_id: str, action: WorkflowElicitationAnswer):
    from . import workflow_elicitation
    return _workflow_action(workflow_elicitation.answer, workflow_id, action)


@app.post("/api/workflows/{workflow_id}/review-retry", response_model=WorkflowInDB)
def api_workflow_review_retry(workflow_id: str, action: WorkflowReviewRetry):
    from . import workflow_review_recovery
    result = _workflow_action(workflow_review_recovery.retry, workflow_id,
                              action.expected_version, action.reason)
    return workflows.advance_workflow(result.id)


@app.post(
    "/api/workflows/{workflow_id}/human-input",
    response_model=WorkflowInDB,
)
def api_workflow_human_input(
    workflow_id: str, action: WorkflowHumanInput
):
    return _workflow_action(workflows.human_input, workflow_id, action)


@app.post(
    "/api/workflows/{workflow_id}/cancel",
    response_model=WorkflowInDB,
)
def api_cancel_workflow(workflow_id: str, request: WorkflowVersionRequest):
    return _workflow_action(
        workflows.cancel_workflow, workflow_id, request.expected_version
    )


@app.post("/api/workflows/{workflow_id}/sync")
def api_sync_workflow(workflow_id: str):
    if not db.get_workflow(workflow_id):
        raise HTTPException(404, "Workflow not found")
    return {
        "ok": True,
        "runs_synced": workflows.sync_all_tasks(workflow_id),
        "workflow": db.get_workflow(workflow_id),
    }


@app.post(
    "/api/workflows/{workflow_id}/advance",
    response_model=WorkflowInDB,
)
def api_advance_workflow(workflow_id: str):
    return _workflow_action(workflows.advance_workflow, workflow_id)


@app.get("/api/workflows/{workflow_id}/report")
def api_workflow_report(
    workflow_id: str,
    format: str = Query(default="json", pattern="^(json|markdown)$"),
):
    try:
        if format == "markdown":
            return Response(
                content=workflows.workflow_report_markdown(workflow_id),
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition":
                    f'attachment; filename="workflow-{workflow_id}.md"'
                },
            )
        return workflows.workflow_report(workflow_id)
    except db.WorkflowNotFoundError as exc:
        raise HTTPException(404, "Workflow not found") from exc


@app.post(
    "/api/workflows/{workflow_id}/history/import",
    response_model=WorkflowInDB,
)
def api_import_workflow_history(
    workflow_id: str, history: WorkflowHistoryImport
):
    return _workflow_action(workflows.import_history, workflow_id, history)


# --- Вложения к задачам ---

UPLOADS_DIR = DB_DIR / "uploads"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


@app.post("/api/upload")
async def api_upload(files: List[UploadFile] = File(...)):
    """Принять вложения (файлы/скриншоты) для будущей задачи.

    Файлы ложатся в ~/.promptpilot/uploads под случайными именами — имя клиента
    в путь не попадает, а наружу каталог не раздаётся: агент читает вложения по
    абсолютному пути, который фронт дописывает в промпт. Отказ по любому файлу
    убирает и уже сохранённые — либо весь набор, либо ничего.
    """
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    try:
        for up in files:
            ext = Path(up.filename or "").suffix
            if not _re.fullmatch(r"[A-Za-z0-9.]{1,10}", ext):
                ext = ""
            dest = UPLOADS_DIR / f"{uuid.uuid4().hex}{ext}"
            size = 0
            try:
                with open(dest, "wb") as out:
                    # потоково: сам FastAPI размер тела не ограничивает
                    while chunk := await up.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_UPLOAD_BYTES:
                            raise HTTPException(413, f"«{up.filename}» больше 20 МБ")
                        out.write(chunk)
            except HTTPException:
                dest.unlink(missing_ok=True)
                raise
            saved.append({"path": str(dest), "name": up.filename or dest.name, "size": size})
    except HTTPException:
        for s in saved:
            Path(s["path"]).unlink(missing_ok=True)
        raise
    return saved


# --- Доработка обработок 1С (/epf) ---

class EpfSettings(BaseModel):
    exe_path: str = ""
    bases_root: str = ""
    base_path: str = ""
    ut11: str = ""
    bp3: str = ""
    erp: str = ""
    unf: str = ""
    aa: str = ""
    skills_repo: str = ""
    skills_dir: str = ""


@app.get("/api/epf/status")
def api_epf_status():
    v8 = epf_tools.find_v8_exe()
    return {
        "available": v8 is not None,
        "v8_path": str(v8) if v8 else "",
        "bases_count": len(epf_tools.scan_available_bases()),
        "env_keys": epf_tools.env_overridden_keys(),
        "config": epf_tools.load_1c_config(),
    }


@app.post("/api/epf/settings")
def api_epf_save_settings(s: EpfSettings):
    """Записать секцию "1c" в tg_config.json. Переменные PP_1C_* в env
    сильнее — их из UI не перекрыть (см. status.env_keys)."""
    epf_tools.save_1c_config(s.model_dump())
    return api_epf_status()


@app.get("/api/epf/bases")
def api_epf_bases():
    bases = [{"key": "stub", "label": "🧩 Авто (Stub-DB)"}]
    for key, label in epf_tools.PRESET_LABELS.items():
        path, _ = epf_tools.resolve_base(key)
        bases.append({"key": key, "label": label, "missing": path is None})
    for b in epf_tools.scan_available_bases():
        bases.append({"key": b["path"], "label": f"📁 {b['name']}"})
    return bases


@app.post("/api/epf/rework", status_code=201)
async def api_epf_rework(
    file: UploadFile = File(...),
    prompt: str = Form(...),
    base_key: str = Form("stub"),
):
    """Создать доработку обработки 1С: декомпиляция → задача в очереди.

    Декомпиляция тяжёлая (до нескольких минут) — преп-фаза в threadpool.
    Сборка результата происходит в боте по завершении задачи (epf_jobs).
    """
    if not epf_tools.is_available():
        raise HTTPException(409, "1cv8.exe не найден — 1С-доработка недоступна")

    name = Path(file.filename or "").name
    if not name.lower().endswith((".epf", ".erf")):
        raise HTTPException(400, "Нужен файл .epf или .erf")

    base_path, base_label = epf_tools.resolve_base(base_key)
    if base_key != "stub" and not base_path:
        raise HTTPException(400, f"База «{base_key}» не найдена на этой машине")

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    dest = UPLOADS_DIR / f"{uuid.uuid4().hex}{Path(name).suffix}"
    size = 0
    try:
        with open(dest, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, f"«{name}» больше 20 МБ")
                out.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise

    try:
        projects_root = Path(PROJECTS_ROOT) if PROJECTS_ROOT else Path.cwd() / "pp-epf-projects"
        projects_root.mkdir(parents=True, exist_ok=True)
        project_dir, warnings = await run_in_threadpool(
            epf_tools.prepare_project, dest, name, base_path, projects_root,
        )
    except epf_tools.EpfError as e:
        raise HTTPException(422, f"Не удалось декомпилировать: {str(e)[:800]}")
    finally:
        dest.unlink(missing_ok=True)

    task = db.create_task(TaskCreate(
        prompt=prompt.strip(),
        working_dir=str(project_dir),
        skip_permissions=True,  # агенту нужен запуск 1cv8/epf-build и правка файлов
    ))
    db.create_epf_job(
        task_id=task.id, project_dir=str(project_dir), original_name=name,
        base_key=base_key, base_label=base_label, chat_id=None,
    )
    return {"task": task.model_dump(), "base_label": base_label, "warnings": warnings}


# --- Экран агента herdr-задачи ---

# РОВНО эти клавиши: подтвердить/выбрать один из четырёх вариантов в диалоге агента. Произвольный
# ввод и обращение по сырому pane_id — сознательно не в V1: только через id
# задачи, чтобы не открывать все панели машины наружу.
HERDR_UI_KEYS = ("enter", "1", "2", "3", "4", "esc")
SCREEN_TAIL_LINES = 30


class KeyBody(BaseModel):
    key: str


def _herdr_task_pane(task_id: int):
    """(pane, host) herdr-задачи; 404, если у задачи нет панели."""
    from .config import load_machines, machine_remote
    task = db.get_task(task_id)
    if not task or not task.herdr_pane:
        raise HTTPException(404, "У задачи нет herdr-панели")
    host = None
    if task.machine:
        m = load_machines().get(task.machine)
        if not m or not m.get("host"):
            raise HTTPException(404, "Машина задачи не найдена в реестре")
        host = machine_remote(m)
    return task.herdr_pane, host


def screen_tail(pane: str, host=None, lines_n: int = SCREEN_TAIL_LINES) -> str:
    """Хвост видимого экрана панели (как 📺 в боте, но для веб-карточки)."""
    from .herdr_exec import _run
    rc, _, raw = _run(["agent", "read", pane, "--source", "visible",
                       "--format", "text"], host=host, timeout=20)
    if rc != 0:
        raise HTTPException(502, f"herdr agent read failed — панель закрыта? ({raw[:200]})")
    lines = [l.rstrip() for l in raw.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines[-lines_n:])


@app.get("/api/tasks/{task_id}/screen")
def api_task_screen(task_id: int):
    from .herdr_exec import HerdrError, _agent_status, _run
    pane, host = _herdr_task_pane(task_id)
    try:
        text = screen_tail(pane, host)
        rc, data, _ = _run(["agent", "get", pane], host=host, timeout=20)
        status = _agent_status(data) if rc == 0 else ""
    except HerdrError as e:
        raise HTTPException(502, str(e))
    return {"text": text, "agent_status": status}


@app.post("/api/tasks/{task_id}/keys")
def api_task_keys(task_id: int, body: KeyBody):
    from .herdr_exec import HerdrError, _run
    key = body.key.strip().lower()
    if key not in HERDR_UI_KEYS:
        raise HTTPException(400, f"Клавиша не поддерживается (можно: {', '.join(HERDR_UI_KEYS)})")
    pane, host = _herdr_task_pane(task_id)
    try:
        rc, data, raw = _run(["agent", "send-keys", pane, key], host=host, timeout=20)
    except HerdrError as e:
        raise HTTPException(502, str(e))
    if rc != 0 or not (data or {}).get("result"):
        raise HTTPException(502, f"Не удалось отправить — агент ещё существует? ({raw[:200]})")
    return {"ok": True, "key": key}


@app.get("/api/stats/usage")
def api_usage(hours: float = 5.0):
    """Расход за окно лимита по ВСЕМ сессиям Claude Code на машине.

    Отдельно от /stats/costs: тот считает по результатам задач и herdr-задач не
    видит вовсе. Разбор транскриптов идёт синхронно, но по mtime отсеиваются все
    файлы вне окна — на сотнях сессий это доли секунды.
    """
    from .usage import summary
    try:
        return summary(hours)
    except Exception as e:  # дашборд не должен падать из-за чужого журнала
        return {"error": f"{type(e).__name__}: {e}", "cost": 0, "sessions": 0}


@app.get("/api/worker/status")
def api_worker_status():
    return db.worker_runtime_status()


@app.post("/api/worker/pause")
def api_worker_pause():
    db.set_setting("worker_paused", "1")
    pipeline_insights.invalidate_cache()
    return {"ok": True, "paused": True}


@app.post("/api/worker/resume")
def api_worker_resume():
    db.set_setting("worker_paused", "0")
    pipeline_insights.invalidate_cache()
    return {"ok": True, "paused": False}


@app.get("/api/version")
def api_version():
    return check_for_update()


def _provider_display(info: dict) -> dict:
    human = info.get("human")
    order = info.get("ui_order")
    return {
        "human": {key: human[key] for key in ("label", "role", "desc")
                  if isinstance(human, dict) and isinstance(human.get(key), str)},
        "ui_order": order if type(order) is int and 0 <= order <= 2**53 - 1 else None,
    }


@app.get("/api/providers")
def api_providers():
    providers = load_providers()
    return {
        name: {
            "description": info.get("description", name),
            "supports_skills": info.get("supports_skills", False),
            "supports_effort": info.get("supports_effort", False),
            # Dynamic discovery for Claude-type providers (cached); falls back to
            # the provider's own list or the sonnet/opus/haiku tiers.
            "models": get_provider_models(name),
            # Эффорт провайдера — дефолт, который мастер показывает как
            # «по умолчанию» и который задача может перекрыть.
            "effort": info.get("effort", ""),
            "available": provider_available(info),
            "hidden": bool(info.get("hidden")),
            "executor": info.get("executor", ""),
            "session_target": bool(info.get("session_target")),
            **_provider_display(info),
            # rights levels this provider can be confined to (models.TaskRights)
            "rights": [level for level in RIGHTS_LEVELS if rights_supported(info, level)],
        }
        for name, info in providers.items()
    }


@app.get("/api/herdr/agents")
def api_herdr_agents(machine: str = ""):
    """Live herdr agents for the session-target picker (locally or on a machine)."""
    import json as _json
    import subprocess as _sp
    from .config import load_machines, machine_remote
    from .herdr_exec import herdr_argv

    host = None
    if machine:
        m = load_machines().get(machine)
        if not m or not m.get("host"):
            raise HTTPException(404, "Машина не найдена")
        host = machine_remote(m)

    def _cli_json(*args):
        try:
            proc = _sp.run(
                herdr_argv(args, host), capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=20, stdin=_sp.DEVNULL,
            )
            return _json.loads((proc.stdout or "").strip() or "{}")
        except (OSError, TypeError, ValueError, _sp.TimeoutExpired):
            return {}

    data = _cli_json("agent", "list")
    agents = ((data.get("result") or {}).get("agents")) or []
    ws = _cli_json("workspace", "list")
    ws_labels = {w.get("workspace_id"): w.get("label") or w.get("workspace_id")
                 for w in ((ws.get("result") or {}).get("workspaces")) or []}
    return [
        {
            "target": a.get("name") or a.get("pane_id"),
            "pane_id": a.get("pane_id"),
            "name": a.get("name"),
            "agent": a.get("display_agent") or a.get("agent") or "",
            "status": a.get("agent_status"),
            "cwd": a.get("cwd") or "",
            "title": (a.get("terminal_title_stripped") or "")[:80],
            "workspace": ws_labels.get(a.get("workspace_id"), a.get("workspace_id") or ""),
        }
        for a in agents
        if a.get("pane_id")
    ]


@app.get("/api/machines")
def api_machines():
    from .config import load_machines
    return load_machines()


from pydantic import BaseModel as _PydanticBase


class MachineCreate(_PydanticBase):
    name: str
    host: str


@app.post("/api/machines", status_code=201)
def api_machine_create(m: MachineCreate):
    from .config import probe_machine, save_machine
    import re as __re
    if not __re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", m.name):
        raise HTTPException(400, "Имя: латиница/цифры/-/_/. до 32 символов")
    # A host starting with '-' is read by ssh as an option: '-oProxyCommand=...'
    # would run a local command on the first probe. Enforce [user@]host[:port].
    host = m.host.strip()
    if host.startswith("-") or not __re.fullmatch(r"[A-Za-z0-9._@:\-]{1,255}", host):
        raise HTTPException(400, "Некорректный хост (ожидается [user@]host[:port])")
    m.host = host
    providers, shell = probe_machine(m.host)
    if not shell:
        raise HTTPException(400, "Машина недоступна по ssh (проверь ключи и BatchMode)")
    if not providers:
        raise HTTPException(400, "На машине не найдено ни одного известного CLI")
    save_machine(m.name, m.host, providers, shell)
    return {"ok": True, "providers": providers, "shell": shell}


@app.post("/api/machines/{name}/probe")
def api_machine_probe(name: str):
    from .config import load_machines, probe_machine, save_machine
    machine = load_machines().get(name)
    if not machine:
        raise HTTPException(404, "Машина не найдена")
    providers, shell = probe_machine(machine["host"])
    if not shell:
        raise HTTPException(400, "Машина недоступна по ssh (проверь ключи и BatchMode)")
    save_machine(name, machine["host"], providers, shell)
    return {"ok": True, "providers": providers, "shell": shell}


@app.delete("/api/machines/{name}")
def api_machine_delete(name: str):
    from .config import remove_machine
    if not remove_machine(name):
        raise HTTPException(404, "Машина не найдена")
    return {"ok": True}


from pydantic import BaseModel as _BaseModel


class ProviderCreate(_BaseModel):
    name: str
    source_name: Optional[str] = None  # provider the edit form was opened from
    description: str = ""
    cmd: Optional[str] = None
    executor: Optional[str] = None  # "herdr"
    kind: Optional[str] = None
    keep_pane: bool = False
    env: dict = {}
    models: list = []
    args: list = []
    effort: Optional[str] = None


@app.get("/api/providers/manage")
def api_providers_manage():
    """Full provider info for the settings UI."""
    from .config import load_providers_detailed
    providers = load_providers_detailed()
    return {
        name: {
            "description": info.get("description", ""),
            "cmd": info.get("cmd", ""),
            "executor": info.get("executor", ""),
            "kind": info.get("kind", ""),
            "keep_pane": bool(info.get("keep_pane")),
            "models": info.get("models") or [],
            "args": info.get("args") or [],
            "effort": info.get("effort", ""),
            "supports_skills": info.get("supports_skills", False),
            "supports_effort": info.get("supports_effort", False),
            "env": {k: mask_secret_value(k, v) for k, v in (info.get("env") or {}).items()},
            "available": provider_available(info),
            "hidden": bool(info.get("hidden")),
            "source": info.get("_source", "builtin"),
            **_provider_display(info),
        }
        for name, info in providers.items()
    }


@app.post("/api/providers", status_code=201)
def api_provider_create(p: ProviderCreate):
    from .config import save_provider
    source = load_providers().get(p.source_name or p.name, {})
    stdin_transport = bool(source.get("prompt_stdin") and source.get("cmd") == p.cmd)
    if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", p.name):
        raise HTTPException(400, "Имя: латиница/цифры/-/_, до 32 символов")
    # "***" — оставленный без изменений секрет: берём сохранённое значение
    # (из провайдера-источника при копировании, иначе из одноимённого)
    if p.env:
        stored = load_providers().get(p.source_name or p.name, {}).get("env", {})
        resolved = {}
        for k, v in p.env.items():
            if v == "***":
                if not stored.get(k):
                    raise HTTPException(400, f"Секрет {k} не найден — введите значение вместо ***")
                resolved[k] = stored[k]
            else:
                resolved[k] = v
        p.env = resolved
    if p.executor:
        if p.executor != "herdr":
            raise HTTPException(400, "Поддерживаемый executor: herdr")
        save_provider(p.name, description=p.description, env=p.env or None,
                      executor=p.executor, kind=p.kind, keep_pane=p.keep_pane,
                      models=p.models or None, args=p.args or None, effort=p.effort)
    else:
        if not p.cmd or ("{prompt}" not in p.cmd and not stdin_transport):
            raise HTTPException(400, "cmd обязателен и должен содержать {prompt}")
        # Остальные флаги cmd-провайдера живут в шаблоне, а эффорт — поле:
        # он единственный, который приходится менять от этапа к этапу.
        save_provider(p.name, p.cmd, p.description, env=p.env or None,
                      models=p.models or None, effort=p.effort, prompt_stdin=stdin_transport)
    return {"ok": True}


@app.get("/api/providers/{name}/models")
def api_provider_models(name: str):
    """U13: живой список моделей с эндпоинта провайдера (ключ не покидает сервер).

    Работает для OpenAI-совместимых провайдеров: env провайдера ищет
    OPENAI_BASE_URL/OPENAI_API_KEY или LLM_BASE_URL/LLM_API_KEY, дергает
    GET {base}/models. Ответ содержит только id моделей и сам эндпоинт —
    секреты не возвращаются никогда.
    """
    from .provider_catalog import fetch_models
    cfg = load_providers().get(name)
    if not cfg:
        raise HTTPException(404, "Provider not found")
    env = cfg.get("env") or {}
    base = env.get("OPENAI_BASE_URL") or env.get("LLM_BASE_URL") or env.get("ANTHROPIC_BASE_URL") or ""
    key = env.get("OPENAI_API_KEY") or env.get("LLM_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or ""
    try:
        ids = fetch_models(base, key, "anthropic" if env.get("ANTHROPIC_BASE_URL") else "openai")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError:
        raise HTTPException(502, "Could not fetch models; check endpoint and credentials") from None
    return {"endpoint": base, "models": ids, "count": len(ids)}



# ── Каталог известных CLI: визард «Установить → Настроить → Подобрать модель» ──

class CatalogConfig(_BaseModel):
    base: str = ""
    key: str = ""
    model: str = ""
    title: str = ""


@app.get("/api/provider-catalog")
def api_provider_catalog():
    """Каталог известных CLI-агентов + статус установки + уже подключённые."""
    from .provider_catalog import resolve_cli
    providers = load_providers()
    items = []
    for e in CATALOG:
        configured = [name for name, p in providers.items()
                      if p.get("catalog_id") == e["id"]]
        items.append({
            "id": e["id"], "title": e["title"], "icon": e["icon"],
            "desc": e["desc"], "default_base": e.get("default_base", ""),
            "install_hint": e.get("install_hint", ""),
            "installed": bool(resolve_cli(e)),
            "configured": configured,
        })
    return {"items": items}


@app.post("/api/provider-catalog/{cid}/install")
def api_provider_catalog_install(cid: str):
    """Поставить CLI в систему (npm-пакет или официальный zip)."""
    import shutil
    import subprocess
    entry = catalog_entry(cid)
    if not entry:
        raise HTTPException(404, "Нет в каталоге")
    from .provider_catalog import install_command
    try:
        argv = install_command(entry)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    resolved = shutil.which(argv[0])
    if not resolved:
        raise HTTPException(400, f"«{argv[0]}» не найден в системе — {entry.get('install_hint', 'установите вручную')}")
    argv[0] = resolved
    try:
        from .process_tree import run_owned
        proc = run_owned(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=900,
                              check=False)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Установка не успела за 15 минут — проверьте сеть и повторите")
    tail = "\n".join(((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines()[-15:])
    return {"ok": proc.returncode == 0, "returncode": proc.returncode, "output": tail}


@app.post("/api/provider-catalog/{cid}/models")
def api_provider_catalog_models(cid: str, body: CatalogConfig):
    """Подобрать известные модели: запрос идёт с сервера, ключ не возвращается."""
    from .provider_catalog import fetch_models
    entry = catalog_entry(cid)
    if not entry:
        raise HTTPException(404, "Not in catalog")
    try:
        ids = fetch_models(body.base or entry.get("default_base", ""), body.key, entry["api"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError:
        raise HTTPException(502, "Could not fetch models; check endpoint and credentials") from None
    return {"models": ids, "count": len(ids)}



@app.post("/api/provider-catalog/{cid}/create")
def api_provider_catalog_create(cid: str, body: CatalogConfig):
    """Создать помощника по выбору: короткое имя «CLI · Модель», cmd уже с моделью."""
    entry = catalog_entry(cid)
    if not entry:
        raise HTTPException(404, "Нет в каталоге")
    if not body.model:
        raise HTTPException(400, "Сначала подберите модель")
    from .config import _PROVIDER_WRITE_LOCK
    try:
        prov = build_provider_entry(entry, body.base, body.key, body.model, body.title)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    with _PROVIDER_WRITE_LOCK:
        providers = load_providers()
        slug = f"{cid}-{slugify(body.model) or 'model'}"[:32]
        name, n = slug, 2
        while name in providers:
            suffix = f"-{n}"
            name = slug[:32 - len(suffix)] + suffix
            n += 1
        save_catalog_provider(name, prov)
    return {"ok": True, "name": name, "label": prov["human"]["label"]}



@app.post("/api/providers/{name}/probe")
def api_provider_probe(name: str, body: dict | None = None):
    """Проверка провайдера ДО включения в конвейер.

    Зонд идёт тем же путём, что и реальные задачи (build_cmd + env +
    stdin/argv по конфигу), и проверяет три вещи:
      1) процесс вообще запускается (и не упёрся в лимит длины командной строки);
      2) промпт ДОСТАВЛЕН — модель повторила контрольную строку со случайным
         токеном (ловит «-» вместо промпта, неработающий stdin и т.п.);
      3) модель держит контракт вердикта — в ответе есть строка «ИТОГ:».
    long=True прогоняет промпт ~40К символов: argv-провайдеры без stdin
    на нём честно падают — так заранее видно, тянет ли провайдер роль исполнителя.
    """
    from .config import build_cmd, get_provider_env
    providers = load_providers()
    cfg = providers.get(name)
    if not cfg:
        raise HTTPException(404, "Провайдер не найден")
    long_mode = bool((body or {}).get("long"))
    token = "ПРОБА-" + secrets.token_hex(3)
    prompt = ("Это тестовая проверка связи. Напиши ровно две строки и ничего больше:\n"
              f"{token}\nИТОГ: ГОТОВО — тест")
    if long_mode:
        prompt += ("\n\n(Далее длинный служебный текст для проверки доставки больших промптов; "
                   "читать и повторять его не нужно:)\n" + ("наполнитель-пробы-доставки. " * 2400))
    try:
        cmd = build_cmd(name, prompt, guard=True)
    except Exception as exc:
        raise HTTPException(400, "Не удалось собрать команду") from exc
    env = get_provider_env(name)
    use_stdin = bool(cfg.get("prompt_stdin"))
    # .CMD-шимы (npm CLIs: qwen, opencode) не запускаются по «голому» имени —
    # резолвим полный путь так же, как это делает воркер (worker.py:1786).
    import shutil as _shutil
    resolved = _shutil.which(cmd[0], path=env.get("PATH"))
    if resolved:
        cmd[0] = resolved
    import tempfile
    from .process_tree import run_owned
    started = time.time()
    try:
        with tempfile.TemporaryDirectory(prefix="pp-provider-probe-") as cwd:
            proc = run_owned(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=300,
                input=prompt if use_stdin else None, env=env, cwd=cwd)
    except subprocess.TimeoutExpired:
        return {"ok": False, "delivered": False, "verdict": False,
                "issues": ["Provider probe timed out after 300 seconds"]}
    except OSError:
        return {"ok": False, "delivered": False, "verdict": False,
                "issues": ["Provider could not be started"]}

    from .worker import is_stream_json, parse_stream_json, parse_verdict
    text = (parse_stream_json(proc.stdout)["text"] if is_stream_json(proc.stdout or "")
            else proc.stdout or "")
    delivered = token in text
    verdict = parse_verdict(text) == "ГОТОВО"
    issues = []
    if not delivered:
        issues.append("ПРОМПТ НЕ ДОСТАВЛЕН: ответ не содержит контрольную строку. "
                      "Типичные причины: провайдер не читает stdin (символ «-» уходит в модель "
                      "как текст), сломанный шаблон {prompt}, чужая ошибка авторизации.")
    if not verdict:
        issues.append("Нет строки «ИТОГ:» — контракт вердикта не соблюдён; для ролей конвейера "
                      "это критично (задачи будут падать в ожидание человека).")
    if delivered and verdict and long_mode and not use_stdin:
        issues.append("Примечание: длинный тест прошёл, но провайдер работает через argv — "
                      "промпты заметно длиннее 30К символов могут не пройти.")
    return {
        "ok": delivered and verdict and proc.returncode == 0,
        "delivered": delivered,
        "verdict": verdict,
        "stdin_mode": use_stdin,
        "long_mode": long_mode,
        "exit_code": proc.returncode,
        "latency_s": round(time.time() - started, 1),
        "issues": issues,
    }


@app.post("/api/providers/reorder")
def api_providers_reorder(body: dict):
    """Save the helper-card order (list of provider names, desired order)."""
    from .config import set_providers_ui_order
    names = body.get("names")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise HTTPException(400, "Ожидается {\"names\": [имена провайдеров по порядку]}")
    set_providers_ui_order(names)
    return {"ok": True}


@app.delete("/api/providers/{name}")
def api_provider_delete(name: str):
    from .config import BUILTIN_PROVIDERS, remove_provider
    if name in BUILTIN_PROVIDERS:
        raise HTTPException(409, "Built-in providers can only be hidden")

    def references(value):
        if isinstance(value, dict):
            return value.get("provider") == name or any(references(v) for v in value.values())
        return isinstance(value, list) and any(references(v) for v in value)

    with db._connect(immediate=True) as conn:
        busy = conn.execute(
            "SELECT 1 FROM tasks WHERE provider=? AND status NOT IN ('completed','failed','cancelled') LIMIT 1", (name,)).fetchone()
        busy = busy or conn.execute(
            "SELECT 1 FROM task_series WHERE provider=? AND ended_at IS NULL LIMIT 1", (name,)).fetchone()
        configs = conn.execute(
            "SELECT config_json FROM workflows WHERE status NOT IN ('completed','failed','cancelled')").fetchall()
        for row in configs:
            try:
                busy = busy or references(json.loads(row["config_json"]))
            except (ValueError, TypeError):
                busy = True
        if busy:
            raise HTTPException(409, "Provider is referenced by active tasks, series or workflows")
        if not remove_provider(name):
            raise HTTPException(404, "Custom provider not found")
    return {"ok": True}



@app.post("/api/providers/{name}/hide")
def api_provider_hide(name: str):
    from .config import set_provider_hidden
    if not set_provider_hidden(name, True):
        raise HTTPException(404, "Провайдер не найден")
    return {"ok": True}


@app.post("/api/providers/{name}/unhide")
def api_provider_unhide(name: str):
    from .config import set_provider_hidden
    if not set_provider_hidden(name, False):
        raise HTTPException(404, "Провайдер не найден")
    return {"ok": True}


@app.get("/api/skills")
def api_skills(provider: Optional[str] = None, workdir: Optional[str] = None):
    """Return available Claude Code skills. Empty list if provider doesn't support skills."""
    if provider is not None:
        providers = load_providers()
        if not providers.get(provider, {}).get("supports_skills", False):
            return []
    return get_skills(working_dir=workdir)


@app.get("/api/projects")
def api_projects():
    """Return sorted list of {name, path, git} for subdirs under PP_PROJECTS_ROOT.

    `git` tells the UI whether "own worktree" is even offerable for that project.
    """
    if not PROJECTS_ROOT:
        return []
    try:
        entries = []
        for d in sorted(os.listdir(PROJECTS_ROOT)):
            full = os.path.join(PROJECTS_ROOT, d)
            if os.path.isdir(full) and not d.startswith("."):
                entries.append({"name": d, "path": full,
                                "git": os.path.exists(os.path.join(full, ".git"))})
        return entries
    except OSError:
        return []


# --- Flows (маршруты заявок) ---

class FlowActionRequest(BaseModel):
    expected_version: int = Field(ge=0, strict=True)
    confirm_command_stopped: bool = False
    confirm_side_effect_reviewed: bool = False
    note: str = ""


class FlowDecisionRequest(FlowActionRequest):
    decision: str
    note: str = ""
    step: Optional[str] = None  # the approval the caller saw; stale buttons are refused


class FlowItemRequest(BaseModel):
    title: str
    text: str = ""
    fields: dict = {}


def _flow_call(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except flows.FlowError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/flows")
def api_flows():
    loaded, errors = flows.load_flows()
    counts = flows.status_counts()
    return {
        "dir": str(flows.flows_dir()),
        "flows": [
            {"name": flow.name, "title": flow.title, "trust": flow.trust,
             "input": flow.input.type if flow.input else None,
             "steps": [{"id": step.id, "kind": step.kind, "title": step.title}
                       for step in flow.steps],
             "counts": counts.get(flow.name, {})}
            for flow in loaded.values()
        ],
        "errors": errors,
    }


@app.get("/api/flows/items")
def api_flow_items(
    flow: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    return [flows.summary(item) for item in flows.list_items(flow, status, limit, offset)]


@app.get("/api/flows/items/{item_id}")
def api_flow_item(item_id: int):
    item = flows.get_item(item_id)
    if item is None:
        raise HTTPException(404, "Заявка не найдена")
    return {**item, "events": flows.item_events(item_id)}


@app.post("/api/flows/items/{item_id}/decision")
def api_flow_decision(item_id: int, body: FlowDecisionRequest):
    if body.decision not in ("approve", "reject"):
        raise HTTPException(400, "decision: approve | reject")
    item = _flow_call(flows.decide, item_id, body.decision, body.note, "web", step_id=body.step,
                      expected_version=body.expected_version)
    return flows.summary(item)


@app.post("/api/flows/items/{item_id}/{action}")
def api_flow_action(item_id: int, action: str, body: FlowActionRequest):
    calls = {"retry": flows.retry, "skip": flows.skip, "cancel": flows.cancel}
    if action not in calls:
        raise HTTPException(404, "Действие: retry | skip | cancel")
    return flows.summary(_flow_call(calls[action], item_id, "web",
                                    expected_version=body.expected_version,
                                    confirm_command_stopped=body.confirm_command_stopped,
                                    confirm_side_effect_reviewed=body.confirm_side_effect_reviewed, note=body.note))


@app.post("/api/flows/{name}/items", status_code=201)
def api_flow_create_item(name: str, body: FlowItemRequest):
    loaded, _errors = flows.load_flows()
    flow = loaded.get(name)
    if flow is None:
        raise HTTPException(404, "Маршрута нет или он не прошёл проверку")
    request = {**body.fields, "title": body.title, "body": body.text}
    return flows.summary(flows.create_item(flow, request, title=body.title, by="web"))


# --- Frontend ---

@app.get("/assets/task-feed.js")
def task_feed_script():
    return Response(content=_TASK_FEED_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-store"})


@app.get("/assets/task-source-settings.js")
def task_source_settings_script():
    return Response(content=_TASK_SOURCE_SETTINGS_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-store"})


@app.get("/assets/agent-connections.js")
def agent_connections_script():
    return Response(content=_AGENT_CONNECTIONS_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-store"})


@app.get("/assets/agent-connections.css")
def agent_connections_style():
    return Response(content=_AGENT_CONNECTIONS_CSS, media_type="text/css",
                    headers={"Cache-Control": "no-store"})


@app.get("/")
def index():
    return Response(content=_INDEX_HTML, media_type="text/html")


@app.get("/assets/workflow-progress.js")
def workflow_progress_script():
    return Response(content=_WORKFLOW_PROGRESS_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-store"})


@app.get("/assets/workflow-progress.css")
def workflow_progress_style():
    return Response(content=_WORKFLOW_PROGRESS_CSS, media_type="text/css",
                    headers={"Cache-Control": "no-store"})
