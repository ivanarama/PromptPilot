"""Outbound-only coordinator client. Remote responses never supply executable commands."""
from contextvars import ContextVar
from datetime import timezone
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

from .pool import RESOURCES, STAGES

current = ContextVar("pool_attempt", default=None)


def result_summary(task):
    """Report the local reason category only. Never forward raw stderr or task data."""
    if task.status.value not in {"pending", "rate_limited"}:
        return (task.verdict or "")[:160]
    error = task.error or ""
    if task.status.value == "rate_limited":
        reason = "Лимит провайдера"
    elif error.startswith("Проверка окружения исполнителя"):
        reason = "Проверка окружения исполнителя"
    elif error.startswith(("GitHub API", "GitHub budget", "Журнал резервов GitHub")):
        reason = "Бюджет GitHub API"
    elif error.startswith(("GitHub scan уже выполняется", "Required pipeline snapshot unavailable: refresh_blocked=scan_in_progress")):
        reason = "Идёт локальное сканирование GitHub"
    elif error.startswith(("Required pipeline snapshot", "WIP: обновление снимка",
                           "WIP: свежий полный снимок", "WIP: нет полного снимка")):
        reason = "Нет свежего снимка очереди"
    elif error.startswith("WIP:"):
        reason = "Ограничение приёма задач"
    elif error.startswith("Pool"):
        reason = "Координатор не подтвердил запуск"
    else:
        reason = "Отложено, см. локальное расписание"
    deadlines = [dt.astimezone(timezone.utc) for dt in (task.next_run_at, task.scheduled_at) if dt]
    if deadlines:
        reason += " · повтор " + max(deadlines).strftime("%d.%m %H:%M:%S UTC")
    return reason


class Client:
    def __init__(self, config):
        self.config = config
        match = re.fullmatch(r"http://127\.0\.0\.1:(\d{1,5})", config["url"])
        if not match or not config["token"] or not config["node"] or not config["repository"]:
            raise ValueError("Invalid coordinator configuration")
        self.port = int(match[1])
        self.ssh = config.get("ssh")
        if self.ssh is not None and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", self.ssh):
            raise ValueError("Invalid SSH destination")

    @classmethod
    def local(cls):
        return cls(json.loads(Path(os.environ["PP_POOL_CONFIG"]).read_text(encoding="utf-8-sig")))

    def call(self, action, **params):
        config = self.config
        body = json.dumps(dict(params, node=config["node"], repository=config["repository"]))
        if self.ssh:
            envelope = {"action": action, "token": config["token"], "data": json.loads(body)}
            result = subprocess.run(
                ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes",
                 self.ssh, "python3 ~/.local/share/promptpilot-coordinator/pool.py exchange"],
                input=json.dumps(envelope).encode() + b"\n", capture_output=True, timeout=16, check=True)
            return json.loads(result.stdout)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request("POST", "/v1/" + action, body,
                         {"Authorization": "Bearer " + config["token"], "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"pool {action} HTTP {response.status}")
            return json.loads(response.read(16384))
        finally:
            conn.close()


def announce(stop):
    from . import db, pipeline_insights as pi
    client = Client.local()

    def loop():
        while not stop.is_set():
            try:
                rows = db.list_series()
                models = {s.get("model") for s in rows if s.get("model")}
                ready = {}
                watch = None
                # Remain online for ordinary scheduled claims, without volunteering
                # for early dispatch, refill or CI probes on a limited account.
                for row in ([] if client.config.get("scheduled_only") is True else rows):
                    if row["paused"] or row["ended"] or row["next_status"] != "pending":
                        continue
                    task = db.get_task(row["next_task_id"])
                    match = pi._matching_queue(task) if task else None
                    if (match and match[1]["repository"].lower() == client.config["repository"]
                            and match[2]["id"] in STAGES):
                        ready[match[2]["id"]] = row["id"]
                        if match[2]["id"] == "merge" and client.config.get("merge_watch") is True:
                            watch = match[2]
                reply = client.call("hello", models=", ".join(sorted(models))[:500],
                                    available=list(ready), paused=db.is_paused(), merge_watch=bool(watch))
                if watch and reply.get("probe") and not db.is_paused():
                    from . import pool_merge
                    pool_merge.probe(client, reply["probe"], watch)
                for stage in reply["wake"]:
                    if stage in ready and not db.is_paused():
                        db.request_pipeline_series_wake(ready[stage])
            except Exception as exc:
                print(f"Pool heartbeat unavailable ({type(exc).__name__})", flush=True)
            stop.wait(30)
    threading.Thread(target=loop, daemon=True, name="pp-pool-node").start()

    def catalog_loop():
        from . import pool_catalog
        while not stop.is_set():
            try:
                pool_catalog.sync(client)
            except Exception as exc:
                print(f"Pool catalog unavailable ({type(exc).__name__})", flush=True)
            stop.wait(90)
    threading.Thread(target=catalog_loop, daemon=True, name="pp-pool-catalog").start()


def budget(profile, *, measure=False):
    from . import pipeline_insights as pi
    policy = pi._github_budget_policy(profile)
    if not policy or not policy.get("costs"):
        raise ValueError("pool requires a costed GitHub budget")
    live = {}
    limits = pi._github_rate_limits(verify_rest_core=policy.get("verify_rest_core", False),
                                    **({"measured_core": live} if measure else {}))
    return {**({"core_start": live} if live else {}), "cost": {k: max(row[k] for row in policy["costs"].values()) for k in RESOURCES},
            "core_reset": limits["core"]["reset"],
            "remaining": {k: limits[k]["remaining"] for k in RESOURCES},
            "reserve": policy["minimum_remaining"]}


def wait_for_local_scan(task, profile):
    """Do not occupy the pool or spend a stage cooldown waiting for a dashboard scan."""
    from . import merge_checkpoint, merge_election_source, pipeline_insights as pi
    policy = pi._github_budget_policy(profile)
    if not policy or merge_election_source._scan_owner(policy["lease_scope"]) is None:
        return None
    deadline = time.monotonic() + min(60, policy["busy_retry_seconds"])
    while True:
        if not merge_checkpoint._live_claim(task):
            return "local task paused or changed"
        if merge_election_source._scan_owner(policy["lease_scope"]) is None:
            if pi._matching_queue(task)[1] != profile:
                return "local profile changed"
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "local GitHub scan still running"
        time.sleep(min(3, remaining))


def acquire(task):
    from . import pipeline_insights as pi
    from .config import DEFAULT_CLI, load_providers
    client = Client.local()
    match = pi._matching_queue(task)
    if not match or match[1]["repository"].lower() != client.config["repository"]:
        return None, "unassigned project"
    _, profile, queue = match
    stage = queue["id"]
    provider = load_providers().get(task.provider or DEFAULT_CLI, {})
    if (stage not in STAGES or task.machine or task.detached or task.worktree or task.herdr_target
            or provider.get("executor") == "herdr"
            or pi._queue_replica_count(queue) != 1):
        return None, "requires a dedicated local headless pipeline series"
    fix = client.config.get("fix_config") if stage == "fix" else None
    if fix and (not Path(fix).is_absolute() or not Path(fix).is_file() or queue.get("execution")):
        return None, "invalid exact FIX configuration"
    params = {"stage": stage, "exact": bool(fix)}
    review = stage == "review" and client.config.get("signed_review") is True and review_tool(queue)
    if review:
        params["signed_review"] = True
    check = client.call("check", **params)
    if not check.get("ok"):
        return None, check.get("wait", "not admitted")
    wait = wait_for_local_scan(task, profile)
    if wait:
        return None, wait
    if client.config.get("adaptive_budget") is True:
        params.update(budget(profile, measure=True))
    else:
        params.update(budget(profile))
    reply = client.call("claim", **params, attempt=f"{task.id}@{task.started_at.isoformat()}",
                        model=f"{task.model or task.provider} {task.effort or ''}".strip())
    if "ticket" not in reply:
        return None, reply.get("wait", "not admitted")
    if reply["exact"] and not (fix or review) or (fix and not reply["exact"]):
        raise RuntimeError("Unexpected pool assignment")
    attempt = Attempt(client, reply, stage, fix)
    if client.config.get("adaptive_budget") is True:
        attempt.login = (profile.get("priority_control") or {}).get("trusted_account")
    return attempt, None


class Attempt:
    def __init__(self, client, reply, stage, fix):
        self.client, self.stage, self.fix = client, stage, fix
        self.ticket = reply["ticket"]
        self.sharing = stage == "merge" and client.config.get("merge_watch") is True
        self.merge_hint = reply.get("merge_hint") if self.sharing else None
        self.review = stage == "review" and reply.get("exact") is True
        self.excluded = reply["excluded"]
        self.allowed = None
        self.login = None
        self.stop = threading.Event()
        self.context = current.set(self)
        threading.Thread(target=self.beat, daemon=True, name="pp-pool-lease").start()

    def beat(self):
        while not self.stop.wait(30):
            try:
                if not self.client.call("beat", ticket=self.ticket)["ok"]:
                    return
            except Exception:
                # Keep retrying. A missed heartbeat cannot transfer ownership.
                pass

    def confirm(self, task, route):
        if route.get("queue_id") != self.stage:
            return False
        if self.review:
            preflight = route.get("preflight") or {}
            if preflight.get("action") != "audit":
                # Escalation and integration skills may re-elect. Require sole ownership.
                return self.client.call("bind", ticket=self.ticket, exclusive=True)["ok"]
            from .project_pipeline import decode_signed_lease
            lease = decode_signed_lease(preflight["lease"])
            target = preflight.get("target") or {}
            number, head = target.get("number"), target.get("head")
            if (route.get("mode") != "tool" or target.get("stage") != "review"
                    or lease.get("stage") != "review" or lease.get("completion_gate") != "target-v1"
                    or lease.get("repository", "").lower() != self.client.config["repository"]
                    or number in self.excluded or number != lease.get("number")
                    or not head or head != lease.get("head") or lease.get("expires_at", 0) <= time.time()):
                return False
            return self.client.call("bind", ticket=self.ticket, number=number, revision=head)["ok"]
        if not self.fix:
            return self.client.call("beat", ticket=self.ticket)["ok"]
        reservation = route.get("pipeline_target_reservation") or {}
        if (reservation.get("repository") != self.client.config["repository"]
                or reservation.get("stage") not in ("fix-pr", "fix-issue")
                or reservation.get("task_id") != task.id or not route.get("gate_command")
                or reservation.get("number") in self.excluded or not route.get("next_already_run")
                or (self.allowed is not None and reservation.get("number") not in self.allowed)):
            return False
        return self.client.call("bind", ticket=self.ticket, number=reservation["number"],
                                revision=reservation["head"])["ok"]

    def close(self, task, stopped):
        self.stop.set()
        if stopped and getattr(self, "sharing", False):
            try:
                from . import pool_merge
                pool_merge.export(task)
            except Exception as exc:
                print(f"MERGE observation not shared ({type(exc).__name__})", flush=True)
        current.reset(self.context)
        if not stopped:
            return
        from . import db
        latest = db.get_task(task.id)
        if latest is not None and latest.status.value != "running":
            sample = None
            if getattr(self, "login", None):
                try:
                    from .pipeline_insights import _live_rest_core
                    live = _live_rest_core(self.login)
                    sample = {key: live[key] for key in ("remaining", "reset")}
                except Exception:
                    pass
            deliver_finish(self.client, self.ticket, latest.status.value, result_summary(latest), sample)


def deliver_finish(client, ticket, status, result, sample=None):
    """Retry only a terminal receipt. A lost reply must not restart the stage."""
    for delay in (0, 3, 10, 30):
        if delay:
            time.sleep(delay)
        try:
            return client.call("finish", ticket=ticket, status=status, result=result,
                               **({"core_end": sample} if sample else {}))
        except (OSError, subprocess.SubprocessError, http.client.HTTPException, json.JSONDecodeError):
            if delay == 30:
                raise


def adaptive_policy(policy, queue, route):
    attempt = current.get()
    if (not getattr(attempt, "login", None) or queue.get("id") != attempt.stage
            or not ((attempt.fix and route == "fallback_targeted")
                    or (attempt.review and route == "tool"))):
        return policy
    try:
        from .pool_meter import adapt
        reply = attempt.client.call("forecast", ticket=attempt.ticket)
        return adapt(policy, reply, time.time())
    except Exception:
        return policy


def review_tool(queue):
    execution = queue.get("execution") or {}
    command = execution.get("command") or []
    return (execution.get("mode") == "tool" and execution.get("stage") == "review"
            and not any(execution.get(k) for k in ("prompt", "prepare_review", "review_routing_protocol"))
            and command[1:4] == ["-m", "promptpilot.project_pipeline", "--config"]
            and command[5:] == ["next", "review"])


def exact_election(task, queue):
    attempt = current.get()
    if getattr(attempt, "review", False):
        if queue["id"] != "review" or not review_tool(queue):
            raise RuntimeError("pool REVIEW changed during admission")
        # REVIEW uses its signed target-v1 lease, without local replica reservations.
        return None, attempt.excluded
    if not attempt or not attempt.fix:
        return None
    if queue["id"] != "fix" or queue.get("execution") or task.machine or task.detached:
        raise RuntimeError("pool FIX changed during admission")
    return {"mode": "auto", "stage": "fix", "command": [
        sys.executable, "-m", "promptpilot.project_pipeline", "--config", attempt.fix, "next", "fix"
    ], "timeout_seconds": 360}, attempt.excluded


def main():
    """Check transport and assignment without claiming work or calling a model."""
    import argparse
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--pr", type=int, help="Read shared PR metadata without contacting GitHub")
    args = parser.parse_args()
    client = Client(json.loads(args.config.read_text(encoding="utf-8-sig")))
    if args.pr is not None:
        print(json.dumps(client.call("cached-pr", number=args.pr)))
        return
    print(client.config["node"], client.config["repository"])
    for stage in STAGES:
        result = client.call("check", stage=stage, exact=bool(client.config.get("fix_config")))
        print(stage.upper(), result.get("wait", "available"))


if __name__ == "__main__":
    main()
