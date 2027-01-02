"""Outbound-only coordinator client. Remote responses never supply executable commands."""
from contextvars import ContextVar
from datetime import timezone
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

from .pool import RESOURCES, STAGES, in_hours
from . import pool_resources

current = ContextVar("pool_attempt", default=None)


def result_summary(task):
    """Report the local reason category only. Never forward raw stderr or task data."""
    if task.status.value == "failed" and (task.error or "").startswith("Execution timed out after "):
        return "Истекло время выполнения"
    if (task.status.value == "completed" and task.verdict == "ПУСТО"
            and (getattr(task, "result", None) or "").split("\n", 1)[0].rstrip() ==
            "Pipeline preflight PromptPilot: single-flight owner is waiting for integration REVIEW"):
        return "MERGE ждёт интеграционного REVIEW"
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
    elif error.startswith("Required pipeline snapshot unavailable: refresh_blocked=checker_failed"):
        reason = "Сбой проверки очереди pipelinehealth"
    elif error.startswith("Pool: waiting for available RAM"):
        reason = "Ожидание свободной ОЗУ"
    elif error.startswith("Pool: workflow scope missing"):
        reason = "MERGE ждёт права workflow в GitHub CLI"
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
            # Allow a slow SSH startup within the 120s lease, without replaying claims.
            timeout = 25 if action in ("beat", "hello") else 16
            result = subprocess.run(
                [os.environ.get("PP_POOL_SSH_EXE") or "ssh", "-T", "-o", "BatchMode=yes",
                 "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes",
                 self.ssh, "python3 ~/.local/share/promptpilot-coordinator/pool.py exchange"],
                input=json.dumps(envelope).encode() + b"\n", capture_output=True, timeout=timeout, check=True,
                # Task Scheduler starts workers below normal. A short lease RPC
                # should not be starved by unrelated builds on a busy desktop.
                creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               | getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)))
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


def account_windows(executable):
    """Read usage without opening a conversation. The configured native CLI is local only."""
    messages = [
        dict(id=1, method="initialize", params=dict(clientInfo=dict(name="promptpilot", version="1"))),
        dict(method="initialized"),
        dict(id=2, method="account/rateLimits/read", params={}),
    ]
    with subprocess.Popen([executable, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        timer = threading.Timer(10, proc.kill)
        timer.start()
        try:
            for message in messages:
                proc.stdin.write(json.dumps(message).encode()+b"\n")
            proc.stdin.flush()
            for line in proc.stdout:
                response = json.loads(line)
                if response.get("id") != 2:
                    continue
                limits = response["result"]["rateLimits"]
                if limits.get("limitId") not in ("codex", None):
                    return {}
                at = int(time.time())
                windows = {}
                for key in ("primary", "secondary"):
                    item = limits.get(key) or {}
                    slot = str(item.get("windowDurationMins"))
                    if slot in ("300", "10080") and item["resetsAt"] > at:
                        windows[slot] = [int(item["usedPercent"]), int(item["resetsAt"]), at]
                return windows
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
            timer.cancel()
    return {}


_limit_cache = {}


def codex_windows(root, now):
    """Read recent local usage events only. No extra model or API calls."""
    from datetime import datetime

    windows = {}
    files = []
    for day in (now, now-86400):
        folder = root / datetime.fromtimestamp(day).strftime("%Y/%m/%d")
        files.extend(folder.glob("rollout-*.jsonl"))
    for path in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:6]:
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size-524288))
            for line in reversed(stream.readlines()):
                if b'"rate_limits"' not in line or b'"token_count"' not in line:
                    continue
                try:
                    event = json.loads(line)
                    payload = event["payload"]
                    if event["type"] != "event_msg" or payload["type"] != "token_count":
                        continue
                    limits = payload["rate_limits"]
                    if not limits or limits.get("limit_id") != "codex":
                        continue
                    at = int(datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp())
                    for key in ("primary", "secondary"):
                        item = limits.get(key) or {}
                        slot = str(item.get("window_minutes"))
                        if slot in ("300", "10080") and now-86400 < at <= now and item["resets_at"] > now:
                            if slot not in windows or windows[slot][2] < at:
                                windows[slot] = [int(item["used_percent"]), int(item["resets_at"]), at]
                    break
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                    continue
    return windows


HEAVY_STAGES = frozenset({"fix", "review", "merge"})


def disk_snapshot(working_dir=None):
    """Check local paths only. Never send filesystem paths to the coordinator."""
    import shutil
    paths = {os.environ.get("PP_DATA_DIR") or str(Path.home()), str(Path.cwd())}
    paths.update(os.environ[key] for key in ("TEMP", "TMP", "TMPDIR", "GOCACHE") if os.environ.get(key)
                 and Path(os.environ[key]).is_dir())
    if working_dir:
        paths.add(str(working_dir))
    if os.environ.get("PP_POOL_CONFIG"):
        paths.add(str(Path(os.environ["PP_POOL_CONFIG"]).absolute().parent))
    try:
        free = min(shutil.disk_usage(p).free for p in paths)
    except OSError:
        free = -1
    return {"disk_mib": free // (1024**2), "disk_floor": 5120}


def fleet_snapshot(config):
    info = {"scheduled": config.get("scheduled_only") is True}
    if config.get("share_limits") is True:
        root = config.get("usage_home") or os.environ.get("CODEX_HOME") or "~/.codex"
        try:
            info.update(codex_windows(Path(root).expanduser() / "sessions", int(time.time())))
        except OSError:
            pass
        executable = config.get("quota_cli")
        if executable and Path(executable).is_absolute():
            now = int(time.time())
            checked, windows = _limit_cache.get(executable, (0, {}))
            if now-checked >= 600:
                try:
                    windows = account_windows(executable)
                except Exception:
                    windows = {}
                _limit_cache[executable] = now, windows
            for key, sample in windows.items():
                if sample[1] > now and sample[2] >= info.get(key, [0, 0, 0])[2]:
                    info[key] = sample
        info["balance"] = config.get("quota_balance") is True
    project = config.get("control_project")
    if project:
        from . import pipeline_execution_profiles as profiles
        try:
            if profiles._project(project)["repository"].lower() == config["repository"]:
                state = profiles.read(project)
                info["active"] = state["active"]
                info["profiles"] = {name: " · ".join(
                    k.upper()+" "+(r.get("model") or r["provider"])+" "+(r.get("effort") or "")
                    for k, r in roles.items())[:300] for name, roles in list(state["profiles"].items())[:16]}
        except Exception:
            print("Local execution profiles unavailable", flush=True)
    return info


def outside_hours():
    if not os.environ.get("PP_POOL_CONFIG"):
        return False
    try:
        return not in_hours(Client.local().config.get("hours"), time.time())
    except (ValueError, KeyError, TypeError, OSError):
        return True


def configure_scratch(config):
    """Only the local operator may choose a private worker temp directory."""
    import tempfile
    directory = config.get("scratch_dir")
    if directory is None:
        return
    path = Path(directory)
    if not path.is_absolute() or not path.is_dir() or path.resolve(strict=True) != path:
        raise ValueError("scratch_dir must be an existing absolute directory without links")
    with tempfile.TemporaryFile(dir=path):
        pass
    os.environ.update(TEMP=directory, TMP=directory, TMPDIR=directory)
    tempfile.tempdir = directory


def review_scratch(attempt, env):
    """Keep high-write test data private to this audit. Leave the main scratch as fallback."""
    if not getattr(attempt, "review_expires", None):
        return
    directory = attempt.client.config.get("review_scratch_dir")
    if not directory or getattr(attempt, "scratch", None):
        return
    import tempfile
    root = Path(directory)
    try:
        if (not root.is_absolute() or not root.is_dir() or root.resolve(strict=True) != root
                or root.parent == root or shutil.disk_usage(root).free < 7*1024**3):
            return
        path = Path(tempfile.mkdtemp(prefix="pp-review-",dir=root))
        attempt.scratch = (root,path,path.stat().st_ino)
        env.update(TEMP=str(path), TMP=str(path), TMPDIR=str(path), GOTMPDIR=str(path))
    except (OSError,RuntimeError):
        print("Review SSD scratch unavailable, using the worker temp directory",flush=True)


def cleanup_review_scratch(attempt):
    scratch = getattr(attempt, "scratch", None)
    if not scratch:
        return
    root,path,identity = scratch
    try:
        # Delete only the private directory created for this attempt. Refuse
        # replacements, junctions, or a changed root after provider shutdown.
        if (root.is_absolute() and root.parent != root and path.parent == root and path.name.startswith("pp-review-")
                and path.resolve(strict=True) == path and root.resolve(strict=True) == root
                and identity and path.stat().st_ino == identity and not path.is_symlink()):
            shutil.rmtree(path)
            attempt.scratch = None
    except (OSError,RuntimeError):
        print("Review temp cleanup deferred",flush=True)


def sample_idle(client, login, requested):
    try:
        from .pipeline_insights import _live_rest_core
        live = _live_rest_core(login)
        client.call("sample-core", requested=requested,
                    sample={k: live[k] for k in ("remaining", "reset")})
    except Exception as exc:
        print(f"Pool idle measurement unavailable ({type(exc).__name__})", flush=True)


def merge_git_status(queue, task):
    """Probe the same binary as merge_done_proof, without touching GitHub."""
    execution = queue.get("execution") or {}
    if queue["id"] != "merge" or execution.get("merge_confirmation") != "bounded-v1":
        return None
    from . import base_sync_carry as carry, pipeline_insights as pi, project_pipeline as pp
    try:
        command = pi._tool_command(execution, "merge") or []
        path = Path(getattr(task, "working_dir", None) or ".") / command[command.index("--config")+1]
        config = pp.load_config(str(path))
    except (OSError, ValueError, IndexError, TypeError, pp.PipelineError):
        return "config"
    try:
        carry.ensure_tree_proof_possible(dict(config, base_sync_timeout_seconds=5))
    except (carry._Refused, pp.PipelineError):
        return "unsupported"
    return "ok"


def paused_fix(client, rows):
    """Share attempt IDs only, never local reports or the text of a human decision."""
    if not client.config.get("fix_config"):
        return None
    from . import db, pipeline_insights as pi
    for row in rows:
        if not row["paused"] or row["ended"]:
            continue
        try:
            record = json.loads(db.get_setting(db._pipeline_repeat_blocker_pause_key(row["id"]), "{}"))
            if record.get("kind") != "repeated_blocker":
                continue
            attempts = []
            for key in ("previous_task_id", "current_task_id"):
                task = db.get_task(record[key])
                if (not task or not task.started_at or task.series_id != row["id"]
                        or task.status.value != "completed" or task.verdict != "НУЖЕН ЧЕЛОВЕК"):
                    break
                match = pi._matching_queue(task)
                if (not match or match[2]["id"] != "fix"
                        or match[1]["repository"].lower() != client.config["repository"]):
                    break
                attempts.append(f"{task.id}@{task.started_at.isoformat()}")
            if len(attempts) == 2:
                return row["id"], record["current_task_id"], attempts
        except (KeyError, AttributeError, ValueError, TypeError):
            continue
    return None


def resume_isolated_fix(client, paused, reply):
    from . import db
    isolated = reply.get("isolated_fix") or {}
    if (paused and isolated.get("repo") == client.config["repository"]
            and isolated.get("attempts") == paused[2] and isolated.get("until", 0) > time.time()
            and db.resume_resolved_pipeline_blocker(paused[0], paused[1])):
        print(f"Pool FIX resumed with #{isolated['number']} temporarily excluded", flush=True)
        return True
    return False


def announce(stop):
    from . import db, pipeline_insights as pi
    client = Client.local()
    configure_scratch(client.config)

    def loop():
        while not stop.is_set():
            try:
                retry_receipts(client)
                rows = db.list_series()
                models = {s.get("model") for s in rows if s.get("model")}
                ready = {}
                filters = {}
                reporting = []
                idle_login = None
                watch = None
                schedule = {}
                git_status = None
                disk = disk_snapshot()
                # Remain online for ordinary scheduled claims, without volunteering
                # for early dispatch, refill or CI probes on a limited account.
                for row in rows:
                    if row["paused"] or row["ended"] or (row["next_status"] != "pending" and
                            not (client.config.get("report_usage") is True and row.get("next_task_id"))):
                        continue
                    task = db.get_task(row["next_task_id"])
                    match = pi._matching_queue(task) if task else None
                    if (match and match[1]["repository"].lower() == client.config["repository"]
                            and match[2]["id"] in STAGES):
                        reporting.append(row["id"])
                        if row["next_status"] != "pending":
                            continue
                        if match[2]["id"] == "merge":
                            git_status = merge_git_status(match[2], task)
                            if git_status in ("config", "unsupported"):
                                continue
                        deadlines = [int(t.timestamp()) for t in (getattr(task, "scheduled_at", None),
                                                                   getattr(task, "next_run_at", None)) if t]
                        if deadlines:
                            schedule[match[2]["id"]] = max(deadlines)
                        if client.config.get("scheduled_only") is True:
                            continue
                        if match[2]["id"] in HEAVY_STAGES and getattr(task, "working_dir", None):
                            sample = disk_snapshot(task.working_dir)
                            disk["disk_mib"] = min(disk["disk_mib"], sample["disk_mib"])
                        ready[match[2]["id"]] = row["id"]
                        if client.config.get("adaptive_budget") is True and not filters:
                            idle_login = (match[1].get("priority_control") or {}).get("trusted_account")
                            filters = {q["id"]: q.get("queries", []) for q in match[1].get("queues", [])
                                       if q["id"] in STAGES}
                        if match[2]["id"] == "merge" and client.config.get("merge_watch") is True:
                            watch = match[2]
                info = fleet_snapshot(client.config)
                if reporting and client.config.get("report_usage") is True:
                    try:
                        with db._connect() as conn:
                            row = conn.execute("""SELECT count(*),sum(u.input_tokens+u.output_tokens),
                                sum(u.cached_input_tokens) FROM task_token_usage u JOIN tasks t ON t.id=u.task_id
                                WHERE julianday(t.completed_at)>julianday('now','-1 day')
                                AND t.series_id IN (""" + ",".join("?" for _ in reporting) + ")", reporting).fetchone()
                            info["tokens_day"] = [int(x or 0) for x in row]
                    except Exception:
                        pass
                info.update(disk)
                info.update(pool_resources.snapshot(client.config, monitor=True))
                if info.get("ram_wait"):
                    ready.clear()
                    watch = idle_login = None
                if git_status:
                    info["merge_git"] = git_status
                from .gh_meter import recent, window
                info["gh_calls"] = recent()
                info["schedule"] = schedule
                if disk["disk_mib"] < disk["disk_floor"]:
                    for stage in HEAVY_STAGES:
                        ready.pop(stage, None)
                    watch = None
                if (not in_hours(client.config.get("hours"), time.time()) or
                        info.get("balance") and any(info.get(k, [0])[0] >= 90 for k in ("300", "10080"))):
                    ready.clear()
                    watch = None
                paused = paused_fix(client, rows)
                reply = client.call("hello", filters=filters, fleet=info, activity=window(), models=", ".join(sorted(models))[:500],
                                    **({"paused_fix": paused[2]} if paused else {}),
                                    available=list(ready), paused=db.is_paused(), merge_watch=bool(watch),
                                    paired_review=client.config.get("signed_review") is True,
                                    idle_meter=bool(idle_login), sync=(pi.DB_DIR/'pool-sync.enabled').is_file())
                if paused:
                    resume_isolated_fix(client, paused, reply)
                if 'sync' in reply:
                    from .pool_sync import save
                    try:
                        save(pi.DB_DIR,reply['sync'])
                    except OSError:
                        print("SYNC snapshot unavailable",flush=True)
                if idle_login and reply.get("sample_at"):
                    threading.Thread(target=sample_idle, args=(client, idle_login, reply["sample_at"]),
                                     daemon=True, name="pp-idle-meter").start()
                target = reply.get("profile")
                if target and target != info.get("active") and target in info.get("profiles", {}):
                    from . import pipeline_execution_profiles as profiles
                    if not any(row.get("next_status") == "running" for row in rows):
                        profiles.save(client.config["control_project"], target, None, activate=True)
                        continue
                if watch and reply.get("probe") and not db.is_paused():
                    from . import pool_merge
                    pool_merge.probe(client, reply["probe"], watch)
                for stage in reply["wake"]:
                    if stage in ready and not db.is_paused():
                        db.request_pipeline_series_wake(ready[stage])
                if not any(row.get("next_status") == "running" for row in rows):
                    pool_resources.maintain(client.config)
            except Exception as exc:
                print(f"Pool heartbeat unavailable ({type(exc).__name__})", flush=True)
            stop.wait(30)
    threading.Thread(target=loop, daemon=True, name="pp-pool-node").start()

    def catalog_loop():
        from . import pool_catalog
        next_bench_check = 0
        while not stop.is_set():
            try:
                pool_catalog.sync(client)
            except Exception as exc:
                print(f"Pool catalog unavailable ({type(exc).__name__})", flush=True)
            try:
                from . import pool_intake
                if not db.is_paused():
                    pool_intake.publish(client)
            except Exception as exc:
                print(f"Pool intake unavailable ({type(exc).__name__})", flush=True)
            # Keep slow GitHub reads out of the heartbeat thread.
            if client.config.get("merge_watch") is True and time.monotonic() >= next_bench_check:
                next_bench_check = time.monotonic() + 600
                try:
                    from . import pool_sync
                    path = pi.DB_DIR / "pool-sync.json"
                    if ((pi.DB_DIR / "pool-sync.enabled").is_file() and path.is_file()
                            and pool_sync.resume_green_bench(client.config["repository"],
                                                            json.loads(path.read_bytes()), time.time())):
                        print("Pool MERGE resumed after verified bench recovery", flush=True)
                except Exception as exc:
                    print(f"Pool MERGE recovery unavailable ({type(exc).__name__})", flush=True)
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


def workflow_wait(task, repo):
    """A previous diagnostic is only a hint. Confirm the refusal locally
    before spending another provider turn on the same pending base sync."""
    from . import db
    if not getattr(task, "series_id", None) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return False
    with db._connect() as conn:
        prev = conn.execute("""SELECT status,verdict,result FROM tasks
            WHERE series_id=? AND id<? ORDER BY id DESC LIMIT 1""",
            (task.series_id, task.id)).fetchone()
    if not prev or prev["status"] != "completed" or prev["verdict"] != "НЕ СМОГ":
        return False
    details = db._pipeline_blocker_details(prev["verdict"], prev["result"])
    reason = (details or {}).get("reason", "")
    match = re.match(r"^#([1-9][0-9]{0,8})\b", reason)
    if not match or not re.search(r"\bworkflow\b", reason, re.I) or not re.search(
            r"\b403\b|oauth scope|отсутствует право|не хватает права", reason, re.I):
        return False
    number = int(match[1])
    try:
        raw = subprocess.check_output(
            [os.environ.get("PP_GH_EXE") or "gh", "api", "--hostname", "github.com", "-i",
             f"repos/{repo}/pulls/{number}"], stderr=subprocess.DEVNULL, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        headers, body = raw.replace(b"\r\n", b"\n").split(b"\n\n", 1)
        scopes = re.findall(rb"(?im)^x-oauth-scopes:[ \t]*([^\n]+)$", headers)
        if len(scopes) != 1 or b"repo" not in scopes[0].replace(b" ", b"").split(b","):
            return False
        pr = json.loads(body)
        return (b"workflow" not in scopes[0].replace(b" ", b"").split(b",")
                and pr["number"] == number and pr["state"] == "open" and not pr["draft"]
                and pr["mergeable_state"] == "behind" and pr["base"]["ref"] == "main"
                and {x["name"] for x in pr["labels"]} == {"ship", "reviewed"})
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False


def acquire(task):
    from . import pipeline_insights as pi
    from .config import DEFAULT_CLI, load_providers
    client = Client.local()
    if not in_hours(client.config.get("hours"), time.time()):
        return None, "outside working hours"
    match = pi._matching_queue(task)
    if not match or match[1]["repository"].lower() != client.config["repository"]:
        return None, "unassigned project"
    _, profile, queue = match
    stage = queue["id"]
    health = pool_resources.snapshot(client.config)
    if health.get("ram_wait"):
        return None, "waiting for available RAM" if not health.get("ram_unknown") else "RAM probe unavailable"
    if stage in HEAVY_STAGES:
        disk = disk_snapshot(getattr(task, "working_dir", None))
        if disk["disk_mib"] < disk["disk_floor"]:
            space = str(disk["disk_mib"])+" MiB" if disk["disk_mib"] >= 0 else "unknown"
            return None, f"disk space {space}, need {disk['disk_floor']} MiB"
    git_status = merge_git_status(queue, task)
    if git_status == "config":
        return None, "MERGE configuration unavailable"
    if git_status == "unsupported":
        return None, "MERGE requires git merge-tree --write-tree (Git 2.38+ or PP_GIT_BIN)"
    provider = load_providers().get(task.provider or DEFAULT_CLI, {})
    if (stage not in STAGES or task.machine or task.detached or task.worktree or task.herdr_target
            or provider.get("executor") == "herdr"
            or pi._queue_replica_count(queue) != 1):
        return None, "requires a dedicated local headless pipeline series"
    fix = client.config.get("fix_config") if stage == "fix" else None
    if fix and (not Path(fix).is_absolute() or not Path(fix).is_file() or queue.get("execution")):
        return None, "invalid exact FIX configuration"
    params = {"stage": stage, "exact": bool(fix)}
    if stage in ("fix", "plan") and client.config.get("conflict_slots"):
        params["conflict_slots"] = client.config["conflict_slots"]
    review = stage == "review" and client.config.get("signed_review") is True and review_tool(queue)
    if review:
        params["signed_review"] = True
        params["paired_review"] = True
    if client.config.get("parallel_merge") is True and direct_merge_tool(queue):
        params["direct_merge"] = True
    if client.config.get("adaptive_budget") is True:
        params["filters"] = queue.get("queries", [])
    check = client.call("check", **params)
    if not check.get("ok"):
        return None, check.get("wait", "not admitted")
    if stage == "merge" and workflow_wait(task, client.config["repository"]):
        return None, "workflow scope missing"
    wait = wait_for_local_scan(task, profile)
    if wait:
        return None, wait
    if client.config.get("adaptive_budget") is True:
        params.update(budget(profile, measure=True))
    else:
        params.update(budget(profile))
    staged = check.get("resize") is True and bool(fix or review or (
        stage == "merge" and (queue.get("execution") or {}).get("stage") == "merge"))
    if staged:
        costs = (pi._github_budget_policy(profile) or {}).get("costs") or {}
        staged = "tool_preflight" in costs
        if staged:
            params["cost"] = dict(costs["tool_preflight"])
    if "filters" in params:
        policy = pi._github_budget_policy(profile)
        costs = policy["costs"]
        params["merge_core"] = (policy.get("priority_one_headroom") or {}).get("core", 0)
        params["ceiling"] = max(row["core"] for row in costs.values())
        params["execution_core"] = costs.get("tool", params["cost"])["core"] if staged else params["cost"]["core"]
    attempt_id = f"{task.id}@{task.started_at.isoformat()}"
    reply = client.call("claim", **params, attempt=attempt_id, confirm_start=True,
                        model=f"{task.model or task.provider} {task.effort or ''}".strip())
    if "ticket" not in reply:
        return None, reply.get("wait", "not admitted")
    direct = stage == "merge" and params.get("direct_merge") and reply.get("direct_merge")
    if reply["exact"] and not (fix or review or direct) or (fix and not reply["exact"]):
        raise RuntimeError("Unexpected pool assignment")
    if reply.get("confirm_start") is True:
        try:
            if not client.call("beat", ticket=reply["ticket"], attempt=attempt_id, activate=True)["ok"]:
                return None, "start not acknowledged"
        except Exception:
            # Activation may have committed despite the lost reply. No provider has started.
            deliver_finish(client, reply["ticket"], "pending", "Start acknowledgement lost")
            raise
    attempt = Attempt(client, reply, stage, fix, attempt_id)
    attempt.staged = staged
    if client.config.get("adaptive_budget") is True:
        attempt.login = (profile.get("priority_control") or {}).get("trusted_account")
    return attempt, None


class Attempt:
    def __init__(self, client, reply, stage, fix, attempt_id=None):
        self.attempt_id = attempt_id
        self.client, self.stage, self.fix = client, stage, fix
        self.ticket = reply["ticket"]
        self.sharing = stage == "merge" and client.config.get("merge_watch") is True
        self.merge_hint = reply.get("merge_hint") if self.sharing else None
        self.review = stage == "review" and reply.get("exact") is True
        self.paired_review = reply.get("paired_review") if self.review else None
        self.direct_merge = reply.get("direct_merge") if stage == "merge" and reply.get("exact") else None
        self.capacity_hint = reply.get("capacity")
        self.excluded = reply["excluded"]
        self.allowed = None
        self.login = None
        self.stop = threading.Event()
        self.context = current.set(self)
        threading.Thread(target=self.beat, daemon=True, name="pp-pool-lease").start()

    def beat(self):
        delay = 30
        while not self.stop.wait(delay):
            try:
                if not self.client.call("beat", ticket=self.ticket, attempt=self.attempt_id)["ok"]:
                    print(f"Pool lease rejected ({self.stage})", flush=True)
                    return
            except Exception as exc:
                if delay == 30:
                    print(f"Pool lease unavailable ({self.stage}, {type(exc).__name__})", flush=True)
                delay = 5 if delay == 30 else min(20, delay * 2)
            else:
                if delay != 30:
                    print(f"Pool lease restored ({self.stage})", flush=True)
                delay = 30

    def confirm(self, task, route):
        if getattr(self, "direct_merge", None):
            # No agent, re-election or fallback may share an ordinary review.
            return False
        if route.get("queue_id") != self.stage:
            return False
        if self.review:
            preflight = route.get("preflight") or {}
            recovery = route.get("review_recovery_provider")
            integration = route.get("integration_review_provider")
            pair = self.paired_review
            if pair and (integration or recovery or preflight.get("action") != "audit"):
                return False
            from .fallback_handoff import REVIEW_ESCALATION
            if "handoff" in preflight and (route.get("review_escalation_provider")
                                           or preflight.get("reason") == REVIEW_ESCALATION):
                from .fallback_handoff import validate
                lease = validate(preflight, "review")
                target = lease["target"]
                if (pair or integration or recovery or not route.get("review_escalation_provider")
                        or not lease.get("review_escalation") or route.get("mode") != "skill"
                        or route.get("target") != target or not route.get("next_already_run")
                        or not route.get("gate_command")
                        or lease["repository"].lower() != self.client.config["repository"]
                        or target["number"] in self.excluded):
                    return False
                response = self.client.call("bind", ticket=self.ticket, exclusive=True,
                                            number=target["number"], revision=target["head"])
                return (response.get("ok") is True
                        and response.get("exclusive_target") == [target["number"], target["head"]])
            if recovery or integration and "handoff" in preflight:
                if recovery and (integration or "handoff" not in preflight):
                    return False
                from .fallback_handoff import INTEGRATION_REVIEW_STAGES, validate
                lease = validate(preflight, "review")
                target = lease["target"]
                if (route.get("mode") != "skill" or route.get("target") != target
                        or not route.get("gate_command") or not route.get("next_already_run")
                        or (recovery and (target["stage"] != "review" or not lease.get("review_recovery")))
                        or (not recovery and target["stage"] not in INTEGRATION_REVIEW_STAGES)
                        or lease["repository"].lower() != self.client.config["repository"]
                        or target["number"] in self.excluded):
                    return False
                peers = [p for p in lease.get("parallel_content", []) if p[0] in self.excluded]
                extra = {"parallel_content":peers} if peers and not recovery else {}
                if not recovery and lease.get("parallel_content"):
                    extra.update(review_choices=lease["parallel_content"], review_until=lease["expires_at"])
                confirmed = self.client.call("bind", ticket=self.ticket, number=target["number"],
                                             revision=target["head"], integration=True, **extra)["ok"]
                if confirmed and integration and not recovery:
                    self.review_expires = lease["expires_at"]
                return confirmed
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
            extra = {}
            if pair:
                if (lease.get("pool_review_owner") != pair["owner"]
                        or [number, head] not in pair["targets"] or pair["owner"][0] not in self.excluded):
                    return False
                extra["review_owner"] = pair["owner"]
            elif "pool_review_owner" in lease:
                return False
            confirmed = self.client.call("bind", ticket=self.ticket, number=number, revision=head, **extra)["ok"]
            if confirmed:
                self.review_expires = lease["expires_at"]
            return confirmed
        if not self.fix:
            return self.client.call("beat", ticket=self.ticket, attempt=self.attempt_id)["ok"]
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
        cleanup_review_scratch(self)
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
            receipt = deliver_finish(self.client, self.ticket, latest.status.value, result_summary(latest), sample)
            cooldown = (receipt or {}).get("fix_cooldown")
            if (self.fix and cooldown and cooldown["repo"] == self.client.config["repository"]
                    and cooldown["until"] > time.time() and latest.series_id):
                return cooldown["until"]


def receipt_dir(client):
    config = os.environ.get("PP_POOL_CONFIG")
    if config and isinstance(client, Client):
        return Path(config).resolve().parent / "pool-receipts"


def retry_receipts(client):
    """Replay only stopped attempts, with the original ticket, never another claim."""
    directory = receipt_dir(client)
    if directory is None or not directory.is_dir():
        return
    for path in directory.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf8"))
            if (record["node"], record["repo"]) != (client.config["node"], client.config["repository"]):
                continue
            if client.call("finish", **record["params"]).get("ok"):
                path.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError, http.client.HTTPException,
                RuntimeError, ValueError, KeyError, TypeError) as exc:
            print(f"Pool receipt retry deferred ({type(exc).__name__})", flush=True)


def deliver_finish(client, ticket, status, result, sample=None):
    """Persist only after ownership cleanup. A lost reply must not restart the stage."""
    import tempfile
    import uuid
    params = dict(ticket=ticket, status=status, result=result, **({"core_end": sample} if sample else {}))
    directory = receipt_dir(client)
    path = None
    if directory is not None:
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf8", delete=False) as tmp:
                json.dump(dict(node=client.config["node"], repo=client.config["repository"], params=params), tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            path = Path(tmp.name).replace(directory / (uuid.uuid4().hex + ".json"))
        except OSError as exc:
            print(f"Pool receipt not persisted ({type(exc).__name__})", flush=True)
    for delay in (0, 3, 10, 30):
        if delay:
            time.sleep(delay)
        try:
            reply = client.call("finish", **params)
            if path is not None and reply.get("ok"):
                path.unlink(missing_ok=True)
            return reply
        except (OSError, subprocess.SubprocessError, http.client.HTTPException, json.JSONDecodeError):
            if delay == 30:
                raise


def reserve_route(policy, limits):
    attempt = current.get()
    if not getattr(attempt, "staged", False):
        return
    try:
        reply = attempt.client.call("resize", ticket=attempt.ticket, cost=policy["requested_cost"],
                                    reserve=policy["minimum_remaining"],
                                    remaining={k: limits[k]["remaining"] for k in RESOURCES})
    except Exception as exc:
        raise ValueError("pool reservation unavailable") from exc
    if reply.get("ok") is not True:
        raise ValueError("shared GitHub budget insufficient for execution")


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


def direct_merge_tool(queue):
    execution = queue.get("execution") or {}
    cmd = execution.get("command") or []
    return (queue.get("id") == "merge" and execution.get("stage") == "merge"
            and execution.get("mode") in ("auto","tool") and execution.get("direct_complete") is True
            and not execution.get("review_routing_protocol")
            and cmd[1:4] == ["-m","promptpilot.project_pipeline","--config"]
            and cmd[5:] == ["next","merge"])


def bind_direct_merge(preflight):
    attempt = current.get()
    if not getattr(attempt, "direct_merge", None):
        return True
    from .project_pipeline import decode_lease
    try:
        token = preflight["lease"]
        if preflight.get("action") != "merge" or "." in token:
            return False
        lease = decode_lease(token)
        required = {"version","stage","repository","number","head","snapshot","proof"}
        owner = {"owner_stage","ready_owner"} if lease.get("ready_owner") is True else set()
        number, head = attempt.direct_merge
        target = preflight["target"]
        if (set(lease) != required | owner or lease["version"] != 1 or lease["stage"] != "merge"
                or lease["repository"] != attempt.client.config["repository"]
                or type(number) is not int or number in attempt.excluded
                or (lease["number"],lease["head"]) != (number,head)
                or (target["number"],target["head"]) != (number,head)
                or lease["proof"].get("outcome") != "reviewed"
                or (owner and lease["owner_stage"] not in ("integration-merge-ready","legacy-integration-merge-ready"))):
            return False
        return attempt.client.call("bind",ticket=attempt.ticket,number=number,revision=head,
                                   direct_merge=True).get("ok") is True
    except Exception:
        return False


def review_tool(queue):
    execution = queue.get("execution") or {}
    command = execution.get("command") or []
    return (execution.get("mode") == "tool" and execution.get("stage") == "review"
            and not any(execution.get(k) for k in ("prompt", "prepare_review", "review_routing_protocol"))
            and command[1:4] == ["-m", "promptpilot.project_pipeline", "--config"]
            and command[5:] == ["next", "review"])


def exact_election(task, queue):
    attempt = current.get()
    if getattr(attempt, "direct_merge", None):
        if not direct_merge_tool(queue):
            raise RuntimeError("pool MERGE changed during admission")
        # Preserve the canonical order. A different winner must wait for exclusivity.
        return None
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
