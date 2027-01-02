"""Named execution profiles for configured recurring project queues."""
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import db, pipeline_insights
from .config import CODEX_EFFORT_LEVELS, EFFORT_LEVELS, load_providers, provider_is_codex


class ExecutionRole(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    model: str | None = None
    effort: str | None = None


class FixRoute(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["off", "flash", "flash-zodchi", "terra-community", "flash-community"]
    scouts: list[Literal["triage", "plan", "fix", "review", "merge", "tail"]] = Field(default_factory=list)
    issues: list[int] = Field(default_factory=list)
    scope: Literal["reviewed", "simple"] = "reviewed"
    max_files: int = Field(default=2, ge=1, le=3)


def _project(profile_id):
    project = pipeline_insights._profiles().get(profile_id)
    if not project or not project.get("execution_providers"):
        raise KeyError(profile_id)
    return project


def _key(profile_id):
    return f"pipeline_execution_profiles:v1:{profile_id}"


def _state(conn, profile_id):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (_key(profile_id),)).fetchone()
    return json.loads(row[0]) if row else {"active": None, "profiles": {}, "history": []}


def _fix_route(project, state, name):
    config = project.get("fix_delegation") or {}
    saved = state.get("fix_routes", {}).get(name)
    if saved is not None:
        return FixRoute.model_validate(saved).model_dump()
    if config and name == config["profile"]:
        return FixRoute(mode="flash", issues=config.get("issues", [])).model_dump()
    return FixRoute(mode="off", scope="simple").model_dump()


def active_fix_route(profile_id):
    project = _project(profile_id)
    with db._connect() as conn:
        state = _state(conn, profile_id)
    return _fix_route(project, state, state["active"])


def _queues(conn, project):
    series = [dict(row) for row in conn.execute(
        "SELECT id,title,provider,model,effort FROM task_series WHERE ended_at IS NULL ORDER BY id"
    )]
    return {
        queue["id"]: {
            "title": queue["title"],
            "series": pipeline_insights._series_replicas_for_queue(queue, series),
        }
        for queue in project["queues"]
    }


def _delegations(project):
    directory = project.get("delegation_evidence_dir")
    if not isinstance(directory, str):
        return []
    root = Path(directory)
    if not root.is_dir():
        return []
    paths = sorted(root.glob("*/receipt.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    rows = []
    for path in paths[:30]:
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            rows.append({key: item.get(key) for key in (
                "issue", "model", "at", "candidate_ready", "executor", "mode",
                "phase", "checks", "usage", "tests_pending", "stage", "attempts", "model_seconds", "pilot", "decision", "reason", "scope",
            )})
        except (OSError, ValueError, AttributeError):
            continue
    return rows


def read(profile_id):
    project = _project(profile_id)
    providers = load_providers()
    choices = {
        name: {
            "models": providers[name].get("models") or [],
            "efforts": list(CODEX_EFFORT_LEVELS if provider_is_codex(providers[name])
                            else EFFORT_LEVELS) if providers[name].get("supports_effort") else [],
        }
        for name in project["execution_providers"] if name in providers
    }
    with db._connect() as conn:
        state = {**_state(conn, profile_id), "queues": _queues(conn, project), "providers": choices}
    return {**state, "delegations": _delegations(project), "fix_delegation": project.get("fix_delegation"),
            "fix_routes": {name: _fix_route(project, state, name) for name in state["profiles"]}}


def save(profile_id, name, roles, *, activate=False, fix_route=None):
    from re import fullmatch

    if not fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name):
        raise ValueError("Use 1–40 lowercase letters, digits, underscores or hyphens")
    project = _project(profile_id)
    providers = read(profile_id)["providers"]
    with db._connect(immediate=True) as conn:
        state = _state(conn, profile_id)
        queues = _queues(conn, project)
        if roles is None:
            if name not in state["profiles"]:
                raise ValueError("Unknown execution profile")
            roles = {key: ExecutionRole.model_validate(role)
                     for key, role in state["profiles"][name].items()}
        if set(roles) != set(queues):
            raise ValueError("Profile must cover every configured queue")
        for role in roles.values():
            if role.provider not in providers:
                raise ValueError(f"Provider is not enabled for this pipeline: {role.provider}")
            if role.effort and role.effort not in providers[role.provider]["efforts"]:
                raise ValueError(f"Reasoning effort is unsupported by {role.provider}")
            if role.model and (not role.model.strip() or role.model.startswith("-")):
                raise ValueError("Invalid model")
        saved = {key: role.model_dump() for key, role in roles.items()}
        previous_route = _fix_route(project, state, name)
        route = previous_route
        if fix_route is not None:
            config = project.get("fix_delegation")
            if not config:
                raise ValueError("Делегирование FIX для этого проекта не настроено")
            if fix_route.mode.endswith("-community") and fix_route.scope != "simple":
                raise ValueError("Community поддерживает только простые исправления")
            if not set(fix_route.scouts) <= set(queues):
                raise ValueError("Неизвестный этап для поиска Luna")
            allowed = config.get("zodchi_issues" if fix_route.mode == "flash-zodchi" else "issues", [])
            issues = sorted(set(fix_route.issues)) if fix_route.mode != "off" else []
            if fix_route.mode != "off" and fix_route.scope == "reviewed" and (
                not issues or not set(issues) <= set(allowed)
            ):
                raise ValueError("Выбери проверенные заявки, доступные для этого режима")
            route = fix_route.model_copy(update={
                "scouts": sorted(set(fix_route.scouts)),
                "issues": issues if fix_route.scope == "reviewed" else [],
            }).model_dump()
        if not activate and state["active"] == name and (
            state["profiles"].get(name) != saved or route != previous_route
        ):
            raise ValueError("Apply the edited active profile to save it")
        state["profiles"][name] = saved
        if fix_route is not None:
            state.setdefault("fix_routes", {})[name] = route
        if activate:
            ids = [series["id"] for queue in queues.values() for series in queue["series"]]
            if len(set(ids)) != len(ids) or any(not queue["series"] for queue in queues.values()):
                raise ValueError("Each queue must have its own configured series")
            for key, queue in queues.items():
                for series in queue["series"]:
                    if not db.update_series(series["id"], saved[key], connection=conn):
                        raise ValueError("A queue changed while applying the profile")
            state["active"] = name
            state["history"].append({"at": db._now(), "name": name, "roles": saved, "fix_route": route})
            state["history"] = state["history"][-100:]
        conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (_key(profile_id), json.dumps(state, ensure_ascii=False)))
    return read(profile_id)
