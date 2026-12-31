"""Optional loopback-only PromptPilot coordinator. No providers, repositories or GitHub credentials."""
import argparse
from contextlib import closing
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import sys
import time

if __package__:
    from . import pool_meter, pool_intake, pool_flow, pool_routing
else:
    import pool_meter
    import pool_flow
    import pool_intake
    import pool_routing

STAGES = ("triage", "plan", "fix", "review", "merge", "tail")
RESOURCES = ("core", "graphql", "search")
STALE = 120
SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
 name TEXT PRIMARY KEY, secret TEXT UNIQUE NOT NULL, repo TEXT NOT NULL, stages TEXT NOT NULL,
 seen INTEGER DEFAULT 0, models TEXT DEFAULT '', state TEXT DEFAULT 'offline');
CREATE TABLE IF NOT EXISTS node_pauses (name TEXT PRIMARY KEY REFERENCES nodes(name));
CREATE TABLE IF NOT EXISTS queue (
 repo TEXT, stage TEXT, enabled INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
 cooldown INTEGER DEFAULT 900, PRIMARY KEY(repo,stage));
CREATE TABLE IF NOT EXISTS merge_priority (
 repo TEXT PRIMARY KEY, signature TEXT NOT NULL, sent INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS plan_overlap (
 run INTEGER PRIMARY KEY, planner INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS integration_notice (
 repo TEXT, number INTEGER, head TEXT, sent INTEGER NOT NULL, PRIMARY KEY(repo,number,head));
CREATE TABLE IF NOT EXISTS requests (
 repo TEXT, stage TEXT, queued INTEGER, notified_until INTEGER DEFAULT 0, PRIMARY KEY(repo,stage));
CREATE TABLE IF NOT EXISTS runs (
 id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, node TEXT, repo TEXT, stage TEXT,
 attempt TEXT, model TEXT, started INTEGER, seen INTEGER, phase TEXT, finished INTEGER,
 number INTEGER, revision TEXT, result TEXT, cost TEXT, exact INTEGER, status TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS pending_start(run INTEGER PRIMARY KEY, deadline INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS owner ON runs(node) WHERE finished IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS target ON runs(repo,number) WHERE finished IS NULL;
CREATE INDEX IF NOT EXISTS live ON runs(repo,stage) WHERE finished IS NULL;
CREATE TABLE IF NOT EXISTS fix_recovery (
 repo TEXT NOT NULL, number INTEGER NOT NULL, node TEXT NOT NULL, run_id INTEGER UNIQUE NOT NULL,
 PRIMARY KEY(repo,number));
CREATE TABLE IF NOT EXISTS refill_notice (run_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS refill (repo TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS intake (name TEXT PRIMARY KEY, captured INTEGER, report TEXT);
CREATE TABLE IF NOT EXISTS catalog (
 repo TEXT PRIMARY KEY, producer TEXT, captured INTEGER, entries TEXT);
CREATE TABLE IF NOT EXISTS observations (
 repo TEXT PRIMARY KEY, owner TEXT, ticket TEXT, expires INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
 producer TEXT, captured INTEGER DEFAULT 0, queues TEXT DEFAULT '{}', delivery TEXT DEFAULT '',
 scans INTEGER DEFAULT 0, skips INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS quota_samples (
 name TEXT, checked INTEGER, stage TEXT, remaining INTEGER, reset INTEGER, PRIMARY KEY(name,checked,stage));
CREATE TABLE IF NOT EXISTS quota_retry (
 name TEXT, stage TEXT, retry INTEGER, skipped INTEGER DEFAULT 0, PRIMARY KEY(name,stage));
CREATE TABLE IF NOT EXISTS fix_scan_wait (
 name TEXT PRIMARY KEY, repo TEXT, remaining INTEGER, needed INTEGER, expires INTEGER, checked INTEGER,
 skipped INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS budget_wait (
 name TEXT PRIMARY KEY, stage TEXT, resource TEXT, remaining INTEGER, needed INTEGER, checked INTEGER);
CREATE TABLE IF NOT EXISTS fleet (
 name TEXT PRIMARY KEY, info TEXT NOT NULL, target TEXT, expires INTEGER);
CREATE TABLE IF NOT EXISTS availability (name TEXT PRIMARY KEY, available TEXT);
CREATE TABLE IF NOT EXISTS merge_observations (
 repo TEXT, number INTEGER, head TEXT, facts TEXT, origin TEXT, created INTEGER,
 probe_after INTEGER, probe_owner TEXT, generation INTEGER DEFAULT 0,
 ready INTEGER DEFAULT 0, confirmed INTEGER DEFAULT 0, PRIMARY KEY(repo,number,head));
CREATE TABLE IF NOT EXISTS merge_sends (
 repo TEXT, number INTEGER, head TEXT, run_id INTEGER, PRIMARY KEY(repo,number,head));
CREATE TABLE IF NOT EXISTS idle_dispatch (repo TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS idle_notice (
 repo TEXT,stage TEXT,signature TEXT,sent INTEGER,PRIMARY KEY(repo,stage));
CREATE TABLE IF NOT EXISTS review_wake (repo TEXT PRIMARY KEY);
"""


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def require(ok):
    if not ok:
        raise ValueError("invalid request")


def counts(raw):
    require(isinstance(raw, dict) and all(type(raw.get(k)) is int and 0 <= raw[k] <= 10**9 for k in RESOURCES))
    return {k: raw[k] for k in RESOURCES}


def portable_merge(facts):
    require(isinstance(facts, dict) and set(facts) == {"number", "intent", "from", "base", "to", "tree"})
    require(all(type(facts[k]) is int and 0 < facts[k] < 2**63 for k in ("number", "intent")))
    require(all(isinstance(facts[k], str) and re.fullmatch("[a-f0-9]{40}", facts[k])
                for k in ("from", "base", "to", "tree")))
    require(len({facts[k] for k in ("from", "base", "to")}) == 3)
    return json.dumps(facts, sort_keys=True)


def stages(values):
    require(isinstance(values, list) and all(s in STAGES for s in values))
    return ",".join(s for s in STAGES if s in values)


def in_hours(window, now):
    """Whole local hours, inclusive start and exclusive end. Missing means unrestricted."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if window is None:
        return True
    start, end = window["start"], window["end"]
    require(type(start) is int and type(end) is int and 0 <= start < 24 and 0 <= end <= 24 and start != end)
    hour = datetime.fromtimestamp(now, ZoneInfo(window["zone"])).hour
    return start <= hour < end if start < end else hour >= start or hour < end


def coordinator_resources(directory, logs=Path("/var/log"), meminfo=Path("/proc/meminfo")):
    """Report capacity only, without disclosing paths or reading any log content."""
    result = {}
    for key, path in (("disk", directory), ("logs", logs)):
        try:
            if key == "logs" and (os.name != "posix" or path.stat().st_dev == directory.stat().st_dev):
                continue
            usage = shutil.disk_usage(path)
            result[key] = {"total": usage.total, "available": usage.free}
        except OSError:
            result[key] = None
    if sys.platform.startswith("linux"):
        try:
            fields = {}
            for line in meminfo.read_text(encoding="ascii").splitlines():
                name, _, data = line.partition(":")
                if name in ("MemTotal", "MemAvailable"):
                    fields[name] = int(data.split()[0]) * 1024
            result["ram"] = {"total": fields["MemTotal"], "available": fields["MemAvailable"]}
        except (OSError, ValueError, KeyError, IndexError):
            result["ram"] = None
    return result


def fleet_info(raw, now):
    """Accept only bounded counters and locally configured profile names."""
    def label(v):
        return isinstance(v, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", v)

    require(isinstance(raw, dict))
    profiles = raw.get("profiles", {})
    require(isinstance(profiles, dict) and len(profiles) <= 32)
    require(all(label(k) and isinstance(v, str) and len(v) <= 500 for k, v in profiles.items()))
    limits = {}
    for key in ("300", "10080"):
        sample = raw.get(key)
        if isinstance(sample, list) and len(sample) == 3:
            used, reset, at = sample
            if (all(type(x) is int for x in sample) and 0 <= used <= 100
                    and now-86400 <= at <= now+60 and now < reset <= now+int(key)*60+120):
                limits[key] = sample
    disk = {}
    for key in ("ram_mib", "ram_total", "ram_floor", "ram_resume", "cpu_pct",
                "quiet_min", "cache_mib", "cache_limit"):
        value = raw.get(key)
        if type(value) is int and 0 <= value <= (100 if key == "cpu_pct" else 2**30):
            disk[key] = value
    for key in ("ram_wait", "ram_unknown"):
        if raw.get(key) is True:
            disk[key] = True
    free, floor = raw.get("disk_mib"), raw.get("disk_floor")
    if type(free) is int and -1 <= free < 2**50 and type(floor) is int and 0 < floor < 2**40:
        disk.update(disk_mib=free, disk_floor=floor)
    if raw.get("merge_git") in ("ok", "unsupported", "config"):
        disk["merge_git"] = raw["merge_git"]
    usage = raw.get("tokens_day")
    if (isinstance(usage, list) and len(usage) == 3
            and all(type(n) is int and 0 <= n < 10**12 for n in usage) and usage[2] <= usage[1]):
        disk["tokens_day"] = usage
    meter = raw.get("gh_calls")
    if isinstance(meter, dict):
        disk["gh_calls"] = {k: v for k, v in meter.items() if k in ("graphql", "quota", "rest", "other")
                            and type(v) is int and 0 <= v <= 10**8}
    schedule = raw.get("schedule", {})
    if isinstance(schedule, dict):
        disk["schedule"] = {k: v for k, v in schedule.items() if k in STAGES
                            and type(v) is int and now - 86400 <= v <= now + 31 * 86400}
    return dict(**disk, profiles=profiles, active=raw.get("active") if raw.get("active") in profiles else None,
                scheduled=raw.get("scheduled") is True, limits=limits, balance=raw.get("balance") is True)


class Coordinator:
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = directory / "pool.sqlite"
        self.fix_routes = pool_flow.load_routes(directory/"fix-routes.json")
        self.routing = pool_routing.load(directory/"dispatch-policy.json", STAGES)
        hours = directory / "hours.json"
        self.hours = json.loads(hours.read_text(encoding="utf-8-sig")) if hours.exists() else {}
        for window in self.hours.values():
            in_hours(window, time.time())
        self.team = None
        if os.environ.get("PP_TEAM_DB"):
            if __package__:
                from .pool_team import Team
            else:
                from pool_team import Team
            self.team = Team(os.environ["PP_TEAM_DB"])
        self.key = directory / "admin.key"
        if not self.key.exists():
            with self.key.open("x", encoding="ascii") as stream:
                stream.write(secrets.token_urlsafe(32))
            self.key.chmod(0o600)
        self.admin = digest(self.key.read_text(encoding="ascii").strip())
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript(SCHEMA + pool_meter.SCHEMA + pool_routing.SCHEMA)
        self.db.chmod(0o600)

    def add(self, name, repo, allowed):
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", name) and
                re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo))
        repo = repo.lower()
        token = secrets.token_urlsafe(32)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO nodes(name,secret,repo,stages) VALUES(?,?,?,?)",
                       (name, digest(token), repo, stages(allowed)))
            db.executemany("INSERT OR IGNORE INTO queue(repo,stage) VALUES(?,?)", [(repo, s) for s in STAGES])
        return {"node": name, "repository": repo, "token": token, "url": "http://127.0.0.1:8741"}

    def call(self, action, token, data):
        with closing(sqlite3.connect(self.db, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            if secrets.compare_digest(self.admin, digest(token)):
                return self.control(db, action, data, now)
            node = db.execute("SELECT * FROM nodes WHERE secret=?", (digest(token),)).fetchone()
            if not node or node["name"] != data.get("node") or node["repo"] != data.get("repository"):
                raise PermissionError
            name = node["name"]
            # Only opt-in claims that never received permission to execute can expire.
            # Serialize expiry with activation. Ordinary disconnected runs remain quarantined.
            for pending in db.execute("""SELECT r.id,r.repo,r.stage FROM pending_start p
                    JOIN runs r ON r.id=p.run WHERE p.deadline<=? AND r.finished IS NULL""", (now,)).fetchall():
                db.execute("""UPDATE runs SET finished=?,phase='resolved',status='stopped',
                              result='Start not acknowledged' WHERE id=?""", (now, pending["id"]))
                db.execute("UPDATE queue SET due=MIN(due,?) WHERE repo=? AND stage=?",
                           (now, pending["repo"], pending["stage"]))
                self.wake_stage(db, pending["repo"], pending["stage"], now)
            db.execute("DELETE FROM pending_start WHERE deadline<=?", (now,))
            if action == "sample-core":
                slot = db.execute("SELECT * FROM sample_slot WHERE repo=?", (node["repo"],)).fetchone()
                require(slot and slot["node"] == name and slot["requested"] == data["requested"]
                        and 0 <= now-slot["requested"] < 90)
                if not db.execute("SELECT 1 FROM runs WHERE finished IS NULL").fetchone():
                    pool_meter.balance(db, node["repo"], name, now, "idle", data["sample"])
                return {"ok": True}
            if action == "cached-pr":
                number = data["number"]
                require(type(number) is int and number > 0)
                cached = pool_meter.cache(now, node["repo"])
                row = cached and cached["rows"].get(str(number))
                if not row or not row["pr"] or cached["generation"] != cached["scanned"]:
                    return {"item": None}
                if "pending_head" in data:
                    # A rollup can include optional checks. Allow one negative
                    # hint per head per ten minutes. Never infer success.
                    if (cached.get("mode") != "app" or not 0 <= now-cached["captured"] <= 120
                            or row.get("ci") not in ("PENDING", "EXPECTED")
                            or not row.get("head") or row["head"] != data["pending_head"]):
                        return {"wait": False}
                    db.execute("DELETE FROM ci_delay WHERE at<=?", (now-600,))
                    inserted = db.execute("INSERT OR IGNORE INTO ci_delay VALUES(?,?,?,?)",
                                          (node["repo"], number, row["head"], now)).rowcount
                    return {"wait": bool(inserted)}
                return {"captured": cached["captured"], "item": {
                    k: row.get(k) for k in ("number", "head", "comments", "ci", "review", "updated")}}
            if action == "intake":
                report = data["report"]
                pool_intake.validate(report, now)
                db.execute("""INSERT INTO intake VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET
                    captured=excluded.captured, report=excluded.report WHERE excluded.captured>=intake.captured""",
                           (name, report["captured"], json.dumps(report, separators=(",", ":"))))
                return {"ok": True}
            if action == "catalog":
                return self.catalog(db, node, data, now)
            if action == "observe" and self.node_paused(db, name):
                return {"wait": 60}
            if action in ("observe", "publish", "release"):
                return self.observe(db, action, node, data, now)
            if action == "merge-ci":
                require("merge" in node["stages"].split(",") and node["state"] == "online")
                key = (node["repo"], data["number"], data["head"])
                row = db.execute("""SELECT * FROM merge_observations WHERE repo=? AND number=? AND head=?
                    AND probe_owner=? AND generation=? AND probe_after>? AND ready=0""",
                    (*key, name, data["generation"], now)).fetchone()
                if not row:
                    return {"ok": False}
                state = data["state"]
                require(state in ("green", "stop", "wait", "backoff"))
                db.execute("""UPDATE merge_observations SET probe_owner=NULL,ready=?,probe_after=?
                              WHERE repo=? AND number=? AND head=?""",
                           (int(state in ("green", "stop")), now + (300 if state == "backoff" else 45), *key))
                if state == "green":
                    self.wake_stage(db, node["repo"], "merge", now)
                return {"ok": True}
            if action == "hello":
                models = data.get("models", "")
                require(isinstance(models, str) and len(models) <= 500)
                db.execute("UPDATE nodes SET seen=?,models=?,state=? WHERE name=?",
                           (now, models, "paused" if data.get("paused") else "online", name))
                pool_meter.activity(db, name, now, data.get("activity"))
                info = fleet_info(data.get("fleet", {}), now)
                db.execute("INSERT INTO fleet(name,info) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET info=excluded.info",
                           (name, json.dumps(info)))
                db.execute("UPDATE fleet SET target=NULL WHERE name=? AND (expires<=? OR target=?)",
                           (name, now, info["active"]))
                target = db.execute("SELECT target FROM fleet WHERE name=?", (name,)).fetchone()[0]
                filters = data.get("filters")
                if isinstance(filters, dict) and filters and set(filters) <= set(STAGES):
                    self.app_observe(db, node["repo"], filters, now)
                enabled = stages(data.get("available", [])).split(",")
                if self.node_paused(db, name) or not in_hours(self.hours.get(name), now):
                    enabled = []
                assigned = node["stages"].split(",") if node["stages"] else []
                db.execute("INSERT OR REPLACE INTO availability VALUES(?,?)", (name, ",".join(enabled)))
                wake = []
                if not data.get("paused") and not db.execute(
                        "SELECT 1 FROM runs WHERE node=? AND finished IS NULL", (name,)).fetchone():
                    if ("review" in assigned and "review" in enabled
                            and self.routing.get(node["repo"], {}).get("adaptive")):
                        self.ready_integration(db, node["repo"], now)
                    reviewing = node["repo"] in self.routing and pool_routing.waiting_review(db, node["repo"], now, STALE)
                    if reviewing:
                        self.wake_stage(db, node["repo"], "review", now)
                    elif "merge" in assigned and "merge" in enabled:
                        self.prioritize_merge(db, node, now)
                    if ("fix" in enabled and "fix" in assigned and node["repo"] in self.routing
                            and db.execute("""SELECT 1 FROM runs WHERE repo=? AND stage='fix'
                                AND finished>? AND result IN ('НЕ СМОГ','НУЖЕН ЧЕЛОВЕК') LIMIT 1""",
                                           (node["repo"], now-14400)).fetchone()):
                        self.fix_cooldowns(db, now)
                    for row in db.execute("""SELECT r.stage,
                            EXISTS (SELECT 1 FROM runs WHERE repo=r.repo AND finished IS NULL) AS busy
                        FROM requests r JOIN queue q USING(repo,stage)
                        WHERE r.repo=? AND q.enabled AND r.notified_until<=? AND q.due<=?
                        ORDER BY (r.stage='merge') DESC,
                            CASE WHEN ? THEN CASE r.stage WHEN 'review' THEN 1 WHEN 'fix' THEN 2 ELSE 3 END END,
                            r.queued""", (node["repo"], now, now, bool(self.routing.get(node["repo"],{}).get("adaptive")))):
                        stage = row["stage"]
                        if reviewing and stage != "review":
                            continue
                        if stage in assigned and stage in enabled:
                            if row["busy"] and stage == "merge":
                                if not self.claim(db, node, {"stage":stage, "direct_merge":True}, now, True).get("ok"):
                                    continue
                            elif row["busy"] and stage != "fix":
                                # Only notify a known signed reviewer beside bound FIX work.
                                # This probe grants no ticket. The worker must claim and bind again.
                                if (stage != "review" or node["repo"] not in self.routing
                                        or not db.execute("""SELECT 1 FROM runs WHERE node=? AND repo=?
                                            AND stage='review' AND exact=1 AND finished>=? LIMIT 1""",
                                                          (name, node["repo"], now-86400)).fetchone()
                                        or db.execute("""SELECT 1 FROM runs WHERE repo=? AND finished IS NULL
                                            AND stage<>'fix'""", (node["repo"],)).fetchone()
                                        or not self.claim(db, node, {"stage": stage, "signed_review": True},
                                                          now, True).get("ok")):
                                    continue
                            elif node["repo"] in self.routing and self.prefer(db, node, stage, now):
                                continue
                            db.execute("UPDATE requests SET notified_until=? WHERE repo=? AND stage=?",
                                       (now + STALE, node["repo"], stage))
                            wake.append(stage)
                            break
                    if not wake and node["repo"] in self.routing:
                        for stage, in db.execute("""SELECT stage FROM dispatch_wait
                                WHERE repo=? AND preferred=? AND started>? AND notified=0
                                ORDER BY (stage='merge') DESC,started""", (node["repo"], name, now-STALE)):
                            if stage in enabled and stage in assigned and self.claim(
                                    db, node, {"stage": stage, "exact": True, "signed_review": True}, now, True).get("ok"):
                                db.execute("UPDATE dispatch_wait SET notified=? WHERE repo=? AND stage=?",
                                           (now, node["repo"], stage))
                                wake.append(stage)
                                break
                    if not wake and db.execute("SELECT 1 FROM idle_dispatch WHERE repo=?", (node["repo"],)).fetchone():
                        available = set(assigned) & set(enabled)
                        if data.get("paired_review") is True and "review" in available:
                            self.wake_companion(db, node, now, wake)
                        if not wake:
                            self.dispatch_idle(db, node, now, available, wake, data.get("filters"))
                    # Only wake a pending local FIX. Admission, budgets and binding remain mandatory.
                    if (not wake and "fix" in assigned and "fix" in enabled
                            and db.execute("SELECT 1 FROM refill WHERE repo=?", (node["repo"],)).fetchone()):
                        self.refill(db, node, now, wake)
                reply = {"stages": assigned, "wake": wake}
                attempts = data.get("paused_fix")
                if (attempts and "fix" in assigned and not data.get("paused")
                        and not self.node_paused(db, name) and in_hours(self.hours.get(name), now)
                        and self.routing.get(node["repo"], {}).get("adaptive")
                        and db.execute("SELECT 1 FROM queue WHERE repo=? AND stage='fix' AND enabled",
                                       (node["repo"],)).fetchone()):
                    rid = pool_routing.repeated_issue(db, node, attempts, pool_meter.cache(now, node["repo"]), now)
                    if rid:
                        for blocked in self.fix_cooldowns(db, now):
                            if blocked["run_id"] == rid:
                                reply["isolated_fix"] = dict(blocked, attempts=attempts)
                                break
                if data.get('sync') is True and 'merge' in assigned:
                    if __package__:
                        from .pool_sync import plan
                    else:
                        from pool_sync import plan
                    reply['sync']=plan(pool_meter.cache(now,node['repo']),now)
                if (data.get("idle_meter") is True and enabled and not data.get("paused") and not wake
                        and not db.execute("SELECT 1 FROM runs WHERE finished IS NULL").fetchone()
                        and not db.execute("""SELECT 1 FROM core_observation WHERE repo=? AND
                            (at>? OR (remaining=0 AND reset>?))""", (node["repo"], now-300, now)).fetchone()
                        and not db.execute("SELECT 1 FROM sample_slot WHERE repo=? AND requested>?",
                                           (node["repo"], now-300)).fetchone()):
                    db.execute("INSERT OR REPLACE INTO sample_slot VALUES(?,?,?)", (node["repo"], name, now))
                    reply["sample_at"] = now
                if target in info["profiles"] and not db.execute(
                        "SELECT 1 FROM runs WHERE node=? AND finished IS NULL", (name,)).fetchone():
                    reply["profile"] = target
                if (data.get("merge_watch") is True and not data.get("paused") and not wake
                        and "merge" in assigned and "merge" in enabled):
                    row = db.execute("""SELECT m.* FROM merge_observations m JOIN queue q USING(repo)
                        WHERE m.repo=? AND q.stage='merge' AND q.enabled AND m.ready=0
                        AND m.created>? AND m.probe_after<=? AND NOT EXISTS
                        (SELECT 1 FROM runs WHERE repo=m.repo AND finished IS NULL)
                        ORDER BY m.probe_after LIMIT 1""", (node["repo"], now-86400, now)).fetchone()
                    if row:
                        db.execute("""UPDATE merge_observations SET generation=generation+1,
                            probe_after=?,probe_owner=? WHERE repo=? AND number=? AND head=?""",
                            (now+90, name, node["repo"], row["number"], row["head"]))
                        reply["probe"] = dict(number=row["number"], head=row["head"], generation=row["generation"]+1)
                return reply
            if action in ("claim", "check"):
                return self.claim(db, node, data, now, action == "check")
            if action not in ("resize", "forecast", "finish", "bind", "beat", "merge-share", "merge-send", "merge-confirmed"):
                raise PermissionError
            run = db.execute("SELECT * FROM runs WHERE token=? AND node=?",
                             (digest(data["ticket"]), name)).fetchone()
            if not run:
                raise PermissionError
            if run["finished"] is not None:
                if (action == "finish" and run["phase"] == "done"
                        and run["status"] == data.get("status") and run["result"] == data.get("result", "")):
                    return self.finish_receipt(db, run, now)
                raise PermissionError
            rid = run["id"]
            if db.execute("SELECT 1 FROM pending_start WHERE run=?", (rid,)).fetchone():
                if action == "beat" and data.get("activate") is True and data.get("attempt") == run["attempt"]:
                    db.execute("DELETE FROM pending_start WHERE run=?", (rid,))
                elif action == "finish":
                    db.execute("DELETE FROM pending_start WHERE run=?", (rid,))
                else:
                    return {"ok": False, "reason": "start not acknowledged"}
            if action == "resize":
                # Serialized with claims. Only the ticket owner can grow its reservation.
                cost, remaining, reserve = (counts(data[k]) for k in ("cost", "remaining", "reserve"))
                floor = db.execute("SELECT amount FROM merge_floor WHERE run=?", (rid,)).fetchone()
                if floor:
                    reserve["core"] = max(reserve["core"], floor[0])
                old = json.loads(run["cost"])
                others = [json.loads(r[0]) for r in db.execute(
                    "SELECT cost FROM runs WHERE finished IS NULL AND id<>?", (rid,))]
                for k in RESOURCES:
                    cost[k] = max(cost[k], old[k])
                    own = reserve[k] + cost[k]
                    needed = own + sum(r[k] for r in others)
                    if remaining[k] < needed:
                        if k == "core" and run["stage"] == "fix" and run["exact"]:
                            # Use only the reset measured for this admission. The
                            # hint can defer a scan but can never admit a worker.
                            sample = db.execute(
                                "SELECT reset FROM quota_samples WHERE name=? AND stage=? AND checked=?",
                                (name, run["stage"], run["started"])).fetchone()
                            if sample and sample[0] and now < sample[0] <= now + 3660:
                                db.execute("""INSERT OR REPLACE INTO fix_scan_wait
                                    (name,repo,remaining,needed,expires,checked) VALUES(?,?,?,?,?,?)""",
                                    (name, run["repo"], remaining[k], own, min(now + 1200, sample[0]), now))
                        return {"wait": "shared GitHub budget: " + k}
                if run["stage"] == "fix":
                    db.execute("DELETE FROM fix_scan_wait WHERE name=?", (name,))
                db.execute("UPDATE runs SET cost=? WHERE id=?", (json.dumps(cost), rid))
                return {"ok": True}
            if action == "forecast":
                return pool_meter.recommendation(db, run, now)
            if action == "finish":
                pool_meter.finish(db, run, now, data.get("core_end"))
                pool_meter.balance(db, run["repo"], name, now, "finish", data.get("core_end"))
                status, result = data["status"], data.get("result", "")
                require(status in ("completed", "failed", "cancelled", "pending", "rate_limited")
                        and isinstance(result, str) and len(result) <= 160)
                db.execute("UPDATE runs SET finished=?,phase='done',status=?,result=? WHERE id=?",
                           (now, status, result, rid))
                if (run["exact"] and run["stage"] == "fix" and status == "completed"
                        and result in ("ГОТОВО", "УЖЕ СДЕЛАНО")):
                    db.execute("DELETE FROM fix_recovery WHERE repo=? AND number=? AND node=?",
                               (run["repo"], run["number"], name))
                    if result == "ГОТОВО" and run["number"] and len(run["revision"]) == 40:
                        # Only wake the normal REVIEW queue. Never nominate a target or pass a lease.
                        db.execute("""INSERT OR IGNORE INTO requests(repo,stage,queued)
                                      SELECT repo,stage,? FROM queue JOIN review_wake USING(repo)
                                      WHERE repo=? AND stage='review' AND enabled""", (now, run["repo"]))
                if (run["stage"] == "review" and status == "completed" and result == "ГОТОВО"
                        and db.execute("SELECT 1 FROM bound_integration WHERE run=?", (rid,)).fetchone()
                        and db.execute("SELECT 1 FROM idle_dispatch WHERE repo=?", (run["repo"],)).fetchone()):
                    # Remember the handoff even while another node is finishing FIX.
                    # A wake requests normal MERGE election, never approval of a PR.
                    if self.routing.get(run["repo"], {}).get("adaptive"):
                        self.advance_poll(db, run["repo"], "merge", now)
                    self.wake_stage(db, run["repo"], "merge", now)
                if status == "pending" and result.startswith("Бюджет GitHub API"):
                    # Avoid repeating a full scan on this node after the execution
                    # gate declined. Keep other nodes and all hard reserves intact.
                    sample = db.execute("SELECT reset FROM quota_samples WHERE name=? AND stage=? ORDER BY checked DESC LIMIT 1",
                                        (name, run["stage"])).fetchone()
                    if sample and sample[0] and now < sample[0] <= now+3660:
                        db.execute("""INSERT OR REPLACE INTO quota_retry(name,stage,retry)
                                      VALUES(?,?,?)""", (name, run["stage"], min(now+600, sample[0])))
                return self.finish_receipt(db, run, now)
            # A disconnected run still owns its reservation. Only its authenticated
            # heartbeat may refresh it, never a bind or a new claim.
            if run["seen"] < now - STALE and not (
                action == "beat" and data.get("attempt") == run["attempt"]
                and run["phase"] in ("selecting", "running")
            ):
                return {"ok": False, "reason": "quarantine"}
            if action in ("merge-share", "merge-send", "merge-confirmed"):
                require(run["stage"] == "merge" and run["phase"] == "running")
                facts = data["facts"]
                encoded = portable_merge(facts)
                key = (run["repo"], facts["number"], facts["to"])
                db.execute("""INSERT OR IGNORE INTO merge_observations
                    (repo,number,head,facts,origin,created,probe_after) VALUES(?,?,?,?,?,?,?)""",
                    (*key, encoded, name, now, now))
                require(db.execute("SELECT facts FROM merge_observations WHERE repo=? AND number=? AND head=?",
                                   key).fetchone()[0] == encoded)
                if action == "merge-send":
                    return {"ok": bool(db.execute("INSERT OR IGNORE INTO merge_sends VALUES(?,?,?,?)",
                                                  (*key, rid)).rowcount)}
                if action == "merge-confirmed":
                    if db.execute("""UPDATE merge_observations SET confirmed=1,ready=1,probe_owner=NULL
                            WHERE repo=? AND number=? AND head=? AND confirmed=0""", key).rowcount:
                        self.wake_stage(db, run["repo"], "review", now)
                return {"ok": True}
            if action == "bind":
                require(run["phase"] == "selecting" and run["exact"])
                pair = db.execute("SELECT owner FROM paired_reviews WHERE run=?", (rid,)).fetchone()
                if pair:
                    proof = pool_routing.companion(db, run["repo"], pair[0],
                        pool_meter.cache(now, run["repo"]), now, STALE, set())
                    if (not proof or data.get("integration") or data.get("exclusive")
                            or not self.routing.get(run["repo"], {}).get("adaptive")
                            or data.get("review_owner") != proof["owner"]
                            or [data.get("number"), data.get("revision")] not in proof["targets"]
                            or self.node_paused(db, name) or not db.execute(
                                "SELECT 1 FROM queue WHERE repo=? AND stage='review' AND enabled",
                                (run["repo"],)).fetchone()):
                        return {"ok": False}
                elif "review_owner" in data:
                    return {"ok": False}
                if run["stage"] == "merge":
                    planner = db.execute("SELECT planner FROM plan_overlap WHERE run=?", (rid,)).fetchone()
                    if planner:
                        peer = db.execute("SELECT * FROM runs WHERE id=? AND repo=? AND finished IS NULL",
                                          (planner[0],run["repo"])).fetchone()
                        if not peer or self.plan_merge(db,run["repo"],peer,now) != [run["number"],run["revision"]]:
                            return {"ok": False}
                    # A parallel MERGE is a single direct completion. The worker
                    # must independently elect the very same target before writing.
                    if (data.get("direct_merge") is not True or data.get("exclusive") or data.get("integration")
                            or type(data.get("number")) is not int or data["number"] != run["number"]
                            or data.get("revision") != run["revision"] or run["seen"] < now-STALE
                            or [run["number"],run["revision"]] not in pool_flow.candidates(
                                pool_meter.cache(now,run["repo"]),now)):
                        return {"ok": False}
                    if not db.execute("SELECT 1 FROM queue WHERE repo=? AND stage='merge' AND enabled",
                                      (run["repo"],)).fetchone() or self.node_paused(db,name):
                        return {"ok": False}
                    db.execute("UPDATE runs SET phase='running',exact=0,seen=? WHERE id=?", (now,rid))
                    return {"ok": True}
                if data.get("exclusive") is True:
                    require(run["stage"] == "review")
                    if db.execute("SELECT 1 FROM runs WHERE repo=? AND id<>? AND finished IS NULL",
                                  (run["repo"], rid)).fetchone():
                        return {"ok": False}
                    db.execute("UPDATE runs SET phase='running',exact=0,seen=? WHERE id=?", (now, rid))
                    return {"ok": True}
                if data.get("integration") is True:
                    require(run["stage"] == "review")
                    other = db.execute("""SELECT * FROM runs WHERE repo=? AND id<>? AND finished IS NULL
                                     AND stage<>'fix'""", (run["repo"], rid)).fetchall()
                    if other:
                        # Only a signed content review on the checker's explicit allowlist
                        # can coexist with one integration owner. No fallback or recovery.
                        peer = other[0]
                        if (len(other)!=1 or not self.routing.get(run["repo"],{}).get("adaptive")
                                or not peer["exact"] or peer["stage"]!="review" or peer["phase"]!="running"
                                or not peer["number"] or peer["number"]==data["number"] or peer["seen"]<now-STALE
                                or data.get("parallel_content") != [[peer["number"],peer["revision"]]]
                                or db.execute("SELECT 1 FROM bound_integration WHERE run=?", (peer["id"],)).fetchone()):
                            return {"ok": False}
                    db.execute("INSERT INTO bound_integration VALUES(?)", (rid,))
                    if self.routing.get(run["repo"], {}).get("adaptive"):
                        pool_routing.offer_reviews(db, rid, data["number"], data, now)
                number, revision = data["number"], data["revision"]
                require(type(number) is int and 0 < number < 2**63 and
                        re.fullmatch(r"[a-f0-9]{40}([a-f0-9]{24})?", revision))
                denied = db.execute("SELECT numbers FROM dispatch_denied WHERE run=?", (rid,)).fetchone()
                require(not denied or number not in json.loads(denied[0]))
                require(not db.execute("SELECT 1 FROM fix_recovery WHERE repo=? AND number=? AND node<>?",
                                       (run["repo"], number, name)).fetchone())
                if run["stage"] == "fix":
                    require(number not in pool_flow.excluded(self.fix_routes, run["repo"], name))
                    require(not any(item["repo"] == run["repo"] and item["number"] == number
                                    for item in self.fix_cooldowns(db, now)))
                if pair:
                    try:
                        if number in self.assigned_reviews(run["repo"], now, reserve=number):
                            return {"ok": False}
                    except sqlite3.Error:
                        return {"ok": False}
                # A different PR can be admitted only after the first election is durable.
                db.execute("UPDATE runs SET phase='running',number=?,revision=? WHERE id=?",
                           (number, revision, rid))
            elif action != "beat":
                raise ValueError
            db.execute("UPDATE runs SET seen=? WHERE id=?", (now, rid))
            return {"ok": True}

    def assigned_reviews(self, repo, now, *, reserve=None):
        """An assigned contributor wins. Withdraw only unclaimed automatic advice at bind."""
        if not self.team:
            return set()
        with closing(sqlite3.connect(self.team.path, timeout=.3)) as team, team:
            if reserve:
                team.execute("BEGIN IMMEDIATE")
            taken = {row[0] for row in team.execute("""SELECT number FROM jobs WHERE repo=? AND stage='review'
                    AND (state IN ('running','quarantine') OR (state='queued'
                    AND (automatic IS NOT 1 OR member IS NOT NULL)))""", (repo,))}
            if reserve and reserve not in taken:
                team.execute("""UPDATE jobs SET state='cancelled',finished=? WHERE repo=? AND number=?
                    AND stage='review' AND state='queued' AND automatic=1 AND member IS NULL""",
                    (now, repo, reserve))
            return taken

    @staticmethod
    def fix_cooldowns(db, now):
        """Two consecutive terminal blockers on a bound target, across all nodes."""
        rows = db.execute("""
            WITH recent AS (
                SELECT repo,number,revision,finished,result,id,
                       row_number() OVER (PARTITION BY repo,number ORDER BY id DESC) AS seq
                FROM runs WHERE stage='fix' AND exact=1 AND number IS NOT NULL
                  AND finished>? AND phase='done' AND status='completed'
            )
            SELECT a.repo,a.number,a.finished+14400 AS until,a.id AS run_id,a.revision,e.ci
            FROM recent a JOIN recent b USING(repo,number)
            LEFT JOIN fix_evidence e ON e.run=a.id
            WHERE a.seq=1 AND b.seq=2 AND a.finished+14400>?
              AND (a.revision=b.revision OR EXISTS
                   (SELECT 1 FROM fix_repeat t WHERE t.run=a.id AND t.previous=b.id))
              AND coalesce(e.cleared,0)=0
              AND a.result IN ('НЕ СМОГ','НУЖЕН ЧЕЛОВЕК')
              AND b.result IN ('НЕ СМОГ','НУЖЕН ЧЕЛОВЕК')
              AND NOT EXISTS (SELECT 1 FROM fix_recovery f
                              WHERE f.repo=a.repo AND f.number=a.number)
            ORDER BY a.repo,a.number
        """, (now-86400, now)).fetchall()
        mirror = pool_meter.cache(now) if rows else None
        pending = []
        for repo, number, until, rid, revision, ci in rows:
            row = pool_routing.target(mirror, repo, number, now)
            if pool_routing.changed_target(row, revision, until-14400, now, ci):
                db.execute("INSERT OR REPLACE INTO fix_evidence VALUES(?,?,?)", (rid,ci,now))
                if db.execute("SELECT 1 FROM idle_dispatch WHERE repo=?", (repo,)).fetchone():
                    Coordinator.wake_stage(db, repo, "fix", now)
            else:
                pending.append(dict(repo=repo, number=number, until=until, run_id=rid))
        return pending

    def finish_receipt(self, db, run, now):
        if run["stage"] == "fix" and run["exact"] and run["number"]:
            if not run["finished"]:
                row = pool_routing.target(pool_meter.cache(now), run["repo"], run["number"], now)
                ci = row.get("ci") if row.get("head") == run["revision"] else None
                db.execute("INSERT OR IGNORE INTO fix_evidence(run,ci) VALUES(?,?)", (run["id"], ci))
                db.execute("DELETE FROM fix_evidence WHERE run IN (SELECT id FROM runs WHERE finished<?)",
                           (now-86400,))
            for item in self.fix_cooldowns(db, now):
                if item["run_id"] == run["id"]:
                    return {"ok": True, "fix_cooldown": item}
        return {"ok": True}

    @staticmethod
    def retry_selection(db, node, queue, now):
        # A deferred exact FIX without a bound target never reached a provider.
        # Permit one local retry per interval, even after a coordinator restart.
        recent = db.execute("""SELECT node,started,finished,exact,number,status FROM runs
                                WHERE repo=? AND stage='fix' ORDER BY id DESC LIMIT 2""",
                            (node["repo"],)).fetchall()
        if not recent:
            return False
        last = recent[0]
        interval = queue["due"] - last["started"]
        return (last["node"] == node["name"] and last["exact"] and last["number"] is None
                and last["status"] == "pending" and last["finished"] is not None
                and now >= last["finished"] + 30
                and (len(recent) == 1 or recent[1]["started"] <= last["started"] - interval))

    def catalog(self, db, node, data, now):
        # Discovery only. Never expose GitHub bodies, credentials or execution authority.
        repo = node["repo"]
        if "entries" in data:
            entries, captured = data["entries"], data["captured"]
            require(type(captured) is int and now - 300 < captured <= now + 15)
            require(isinstance(entries, dict) and entries and set(entries) <= set(STAGES))
            for items in entries.values():
                require(isinstance(items, list) and len(items) <= 150 and
                        all(type(n) is int and 0 < abs(n) < 10**9 for n in items)
                        and len(set(map(abs, items))) == len(items))
            changed = db.execute("""INSERT INTO catalog VALUES(?,?,?,?)
                ON CONFLICT(repo) DO UPDATE SET producer=excluded.producer,
                captured=excluded.captured,entries=excluded.entries
                WHERE excluded.captured>catalog.captured""",
                (repo, node["name"], captured, json.dumps(entries))).rowcount
            if changed:
                for stage in ("review", "merge"):
                    if entries.get(stage) == []:
                        db.execute("DELETE FROM idle_notice WHERE repo=? AND stage=?", (repo, stage))
                if self.team:
                    try:
                        for stage in ("triage", "plan", "review"):
                            if stage in entries:
                                items = [abs(i) for i in entries[stage] if (i>0) == (stage=="review")]
                                if stage == "review" and items:
                                    blocked = pool_routing.external_review_conflicts(pool_meter.cache(now, repo), repo, now)
                                    if blocked:
                                        items = [n for n in items if n not in blocked]
                                self.team.call("sync", dict(repo=repo, stage=stage, captured=captured,
                                    items=items))
                    except (sqlite3.Error, ValueError):
                        print("Team catalog sync deferred", file=sys.stderr)
                # A foreground scan also satisfies the background discovery interval.
                db.execute("INSERT OR IGNORE INTO observations(repo) VALUES(?)", (repo,))
                db.execute("UPDATE observations SET due=max(due,?) WHERE repo=?", (captured+150, repo))
        row = db.execute("SELECT * FROM catalog WHERE repo=?", (repo,)).fetchone()
        if not row or now-row["captured"] >= 900:
            return {"catalog": None}
        return {"catalog": {**dict(row), "entries": json.loads(row["entries"])}}

    @staticmethod
    def app_observe(db, repo, filters, now):
        mirror = pool_meter.cache(now, repo)
        if not mirror:
            return
        queues = {}
        for stage, queries in filters.items():
            # A count of recent merges is not the TAIL backlog.
            if stage == "tail" and not queries:
                continue
            items = pool_meter.preview(mirror, stage, queries, now)
            if items is None:
                return
            queues[stage] = len(items)
        if queues:
            # Nodes may run only part of the pipeline. Combine counters from
            # the same App scan without carrying a queue across snapshots.
            prior = db.execute("""SELECT queues FROM app_observation WHERE repo=?
                AND generation=? AND captured=?""", (repo, mirror["generation"], mirror["captured"])).fetchone()
            if prior:
                queues = {**json.loads(prior["queues"]), **queues}
            db.execute("INSERT OR REPLACE INTO app_observation VALUES(?,?,?,?,?)",
                       (repo, mirror["generation"], mirror["captured"], now, json.dumps(queues)))

    @staticmethod
    def observe(db, action, node, data, now):
        # Advisory counters can defer idle scans, never authorize a write.
        repo, name = node["repo"], node["name"]
        db.execute("INSERT OR IGNORE INTO observations(repo) VALUES(?)", (repo,))
        row = db.execute("SELECT * FROM observations WHERE repo=?", (repo,)).fetchone()
        if action == "observe":
            # Background counters must not compete with either worker's live
            # execution or spend its remaining REST reserve. Never block a
            # publish/release, a foreground scan or an admission check here.
            if (db.execute("""SELECT 1 FROM runs WHERE repo=? AND finished IS NULL
                              AND seen>=? LIMIT 1""", (repo, now-STALE)).fetchone()
                    or db.execute("""SELECT 1 FROM quota_retry JOIN nodes USING(name)
                                     WHERE repo=? AND retry>? LIMIT 1""", (repo, now)).fetchone()):
                db.execute("UPDATE observations SET skips=skips+1 WHERE repo=?", (repo,))
                return {"wait": 60}
            if pool_meter.upcoming(db, repo, now):
                db.execute("UPDATE observations SET skips=skips+1 WHERE repo=?", (repo,))
                return {"wait": 60}
            # Use the App for bulk dashboard reads between periodic audits.
            # Never publish these hints as a local execution snapshot.
            app = db.execute("SELECT * FROM app_observation WHERE repo=? AND checked>?",
                             (repo, now-90)).fetchone()
            if app and 0 <= now-row["captured"] < pool_meter.QUIET_REFRESH:
                mirror = pool_meter.cache(now, repo)
                if (mirror and mirror["generation"] == mirror["scanned"] == app["generation"]
                        and 0 <= now-app["captured"] < 900
                        and set(json.loads(row["queues"])) - {"tail"} <= set(json.loads(app["queues"]))):
                    db.execute("UPDATE observations SET skips=skips+1 WHERE repo=?", (repo,))
                    return {"wait": 60}
            event_delay = pool_meter.observer_delay(db, row, now)
            if event_delay is not None:
                if event_delay > 0:
                    db.execute("UPDATE observations SET skips=skips+1 WHERE repo=?", (repo,))
                    return {"wait": min(60, event_delay)}
            elif row["expires"] > now or row["due"] > now:
                db.execute("UPDATE observations SET skips=skips+1 WHERE repo=?", (repo,))
                return {"wait": min(120, max(row["expires"], row["due"]) - now)}
            ticket = secrets.token_urlsafe(32)
            db.execute("UPDATE observations SET owner=?,ticket=?,expires=? WHERE repo=?",
                       (name, digest(ticket), now+300, repo))
            return {"ticket": ticket, "events": event_delay is not None, "delivery": row["delivery"], "age": now-row["captured"]}
        require(row["owner"] == name and row["expires"] > now
                and secrets.compare_digest(row["ticket"], digest(data["ticket"])))
        due = now + 20
        if action == "publish":
            queues = data["queues"]
            require(isinstance(queues, dict) and queues and set(queues) <= set(STAGES)
                    and all(type(v) is int and 0 <= v < 10**8 for v in queues.values()))
            captured = data["captured"]
            require(type(captured) is int and now-300 < captured <= now+15 and captured >= row["captured"])
            delivery = data.get("delivery", "")
            require(isinstance(delivery, str) and re.fullmatch(r"[a-f0-9]{0,64}", delivery))
            db.execute("""UPDATE observations SET producer=?,captured=?,queues=?,delivery=?,scans=scans+1
                          WHERE repo=?""", (name, captured, json.dumps(queues), delivery, repo))
            due = max(now+30, captured+150)
        elif data.get("unchanged") and row["delivery"] and now-row["captured"] < 240:
            due = row["captured"] + 240
            db.execute("UPDATE observations SET skips=skips+1 WHERE repo=?", (repo,))
        db.execute("UPDATE observations SET owner=NULL,ticket=NULL,expires=0,due=? WHERE repo=?", (due, repo))
        return {"wait": max(1, due-now)}

    @staticmethod
    def advance_poll(db, repo, stage, now):
        # Shorten only the normal inter-poll delay. No change to cooldown, node
        # backoff, quotas, enabled stages, existing tickets or election rules.
        db.execute("""UPDATE queue SET due=? WHERE repo=? AND stage=? AND enabled
                      AND due>? AND due<=?+cooldown""", (now, repo, stage, now, now))

    def ready_integration(self, db, repo, now):
        """A fresh green base sync can wake one REVIEW without another MERGE probe."""
        row = db.execute("""SELECT m.number,m.head,m.created FROM merge_observations m
            JOIN idle_dispatch i USING(repo) JOIN queue q USING(repo)
            WHERE m.repo=? AND q.stage='review' AND q.enabled AND m.ready AND m.confirmed
              AND m.created BETWEEN ? AND ?
              AND NOT EXISTS (SELECT 1 FROM runs WHERE repo=m.repo AND finished IS NULL)
            ORDER BY m.created DESC, m.rowid DESC LIMIT 1""", (repo, now-86400, now)).fetchone()
        if not row:
            return
        key = repo, row["number"], row["head"]
        if db.execute("""SELECT 1 FROM integration_notice WHERE repo=? AND number=? AND head=?
                UNION ALL SELECT 1 FROM runs r JOIN bound_integration b ON b.run=r.id
                  WHERE r.repo=? AND r.number=? AND r.revision=? AND r.started>=? LIMIT 1""",
                      (*key, *key, row["created"])).fetchone():
            return
        snapshot = pool_meter.cache(now, repo)
        if (not snapshot or snapshot.get("mode") != "app" or snapshot.get("failure")
                or snapshot.get("repo") != repo or snapshot.get("generation") is None
                or snapshot["generation"] != snapshot.get("scanned")
                or not max(row["created"], now-299) <= snapshot.get("captured", 0) <= now
                or row["number"] in snapshot.get("changed", [])):
            return
        item = snapshot.get("rows", {}).get(str(row["number"]))
        if (not item or item.get("review") == "CHANGES_REQUESTED"
                or [row["number"], row["head"]] not in pool_flow.candidates(snapshot, now)):
            return
        db.execute("DELETE FROM integration_notice WHERE sent<?", (now-86400,))
        db.execute("INSERT INTO integration_notice VALUES(?,?,?,?)", (*key, now))
        self.advance_poll(db, repo, "review", now)
        self.wake_stage(db, repo, "review", now)

    def plan_merge(self, db, repo, peer, now):
        rule = self.routing.get(repo, {})
        if (not rule.get("adaptive") or rule.get("max_parallel", 1) < 2
                or rule.get("isolated_plan") != peer["node"] or peer["stage"] != "plan"
                or peer["phase"] != "running" or peer["seen"] < now-STALE
                or self.node_paused(db, peer["node"])
                or db.execute("SELECT 1 FROM pending_start WHERE run=?", (peer["id"],)).fetchone()
                or db.execute("SELECT 1 FROM fix_recovery WHERE repo=?", (repo,)).fetchone()
                or db.execute("SELECT 1 FROM merge_observations WHERE repo=? AND confirmed=0 AND created>?",
                              (repo, now-86400)).fetchone()):
            return None
        mirror = pool_meter.cache(now, repo)
        if (not pool_routing.fresh(mirror, now) or mirror.get("changed")
                or now-mirror["captured"] >= 300):
            return None
        choices = pool_flow.candidates(mirror, now)
        if len(choices) == 1:
            number, head = choices[0]
            row = pool_routing.target(mirror, repo, number, now)
            if row.get("plan_safe") == head and row.get("review") != "CHANGES_REQUESTED":
                return choices[0]
        return None

    def prioritize_merge(self, db, node, now):
        repo = node["repo"]
        if (not db.execute("SELECT 1 FROM idle_dispatch WHERE repo=?", (repo,)).fetchone()
                or db.execute("SELECT 1 FROM runs WHERE repo=? AND finished IS NULL AND stage!='plan'", (repo,)).fetchone()
                or db.execute("SELECT 1 FROM requests WHERE repo=? AND stage='merge'", (repo,)).fetchone()):
            return
        ready = pool_flow.candidates(pool_meter.cache(now, repo), now)
        if not ready:
            return
        prior = db.execute("SELECT signature,sent FROM merge_priority WHERE repo=?", (repo,)).fetchone()
        signature = digest(json.dumps(ready))
        if prior and now-prior["sent"] < (3600 if signature == prior["signature"] else STALE):
            return
        if self.claim(db, node, {"stage": "merge", "direct_merge": True}, now, True).get("ok"):
            # Hint only. The worker still elects and verifies the actual PR.
            self.wake_stage(db, repo, "merge", now)
            db.execute("INSERT OR REPLACE INTO merge_priority VALUES(?,?,?)", (repo, signature, now))

    def wake_companion(self, db, node, now, wake):
        """One hint per owner. Never override pauses, admission checks or the provider budget."""
        owner = db.execute("""SELECT o.run FROM integration_offers o JOIN runs r ON r.id=o.run
            WHERE r.repo=? AND r.finished IS NULL AND o.expires>? AND o.notified=0
            AND NOT EXISTS (SELECT 1 FROM paired_reviews p WHERE p.owner=o.run)""",
            (node["repo"], now)).fetchone()
        if owner and self.claim(db, node, {"stage": "review", "signed_review": True,
                                           "paired_review": True}, now, True).get("ok"):
            db.execute("UPDATE integration_offers SET notified=? WHERE run=?", (now, owner[0]))
            db.execute("INSERT OR REPLACE INTO companion_wake VALUES(?,?,?,?)",
                       (node["repo"], owner[0], node["name"], now))
            wake.append("review")

    def dispatch_idle(self, db, node, now, available, wake, filters=None):
        """Notify one idle worker. The usual live election and admission still run."""
        repo = node["repo"]
        if db.execute("SELECT 1 FROM runs WHERE repo=? AND finished IS NULL", (repo,)).fetchone():
            return
        row = db.execute("SELECT * FROM catalog WHERE repo=? AND captured BETWEEN ? AND ?",
                         (repo, now - 299, now + 15)).fetchone()
        if db.execute("SELECT 1 FROM idle_notice WHERE repo=? AND sent>?", (repo, now-STALE)).fetchone():
            return
        catalog = json.loads(row["entries"]) if row else {}
        mirror = pool_meter.cache(now, repo) if isinstance(filters, dict) and filters else None
        for stage in ("merge", "review", "fix", "plan", "triage", "tail"):
            if stage not in available:
                continue
            preview = pool_meter.preview(mirror, stage, filters.get(stage), now) if mirror and stage in filters else None
            if preview is not None:
                items = sorted(preview)
                captured = mirror["captured"]
                signature = digest(json.dumps(preview, sort_keys=True))
            elif stage in ("merge", "review") and catalog.get(stage) and all(n > 0 for n in catalog[stage]):
                items = sorted(catalog[stage])
                captured = row["captured"]
                signature = digest(json.dumps(items))
            else:
                continue
            if not items:
                continue
            if db.execute("SELECT 1 FROM requests WHERE repo=? AND stage=?", (repo, stage)).fetchone():
                continue
            last = db.execute("SELECT finished FROM runs WHERE repo=? AND stage=? ORDER BY id DESC LIMIT 1",
                              (repo, stage)).fetchone()
            if last and captured <= last["finished"]:
                continue
            if preview is not None and stage not in ("merge", "review"):
                # Heavy queues already have a schedule. Only accelerate a new
                # webhook after their last run, never a periodic mirror refresh.
                if not last or mirror["last_event"] <= last["finished"]:
                    continue
            notice = db.execute("SELECT * FROM idle_notice WHERE repo=? AND stage=?", (repo, stage)).fetchone()
            if notice and ((notice["signature"] == signature and
                            (preview is None or now-notice["sent"] < pool_meter.QUIET_REFRESH))
                           or now - notice["sent"] < STALE):
                continue
            if not self.claim(db, node, {"stage": stage, "exact": stage == "fix"}, now, True).get("ok"):
                continue
            db.execute("INSERT OR REPLACE INTO idle_notice VALUES(?,?,?,?)", (repo, stage, signature, now))
            wake.append(stage)
            return

    def refill(self, db, node, now, wake):
        repo = node["repo"]
        # Reserve one notification per productive run. Never accelerate a failed or empty poll.
        last = db.execute("SELECT * FROM runs WHERE repo=? ORDER BY id DESC LIMIT 1", (repo,)).fetchone()
        if not last or last["stage"] not in ("fix", "review", "merge"):
            return
        if last["stage"] == "fix" and not (last["exact"] and last["number"]):
            return
        active = last["finished"] is None
        if active and not (last["exact"] and last["number"]):
            return
        if not active and (last["status"] != "completed" or last["result"] != "ГОТОВО"):
            return
        # A queued whole-repository stage must not starve. Fill a parallel slot only
        # beside a FIX already running when that request arrived, never chain past it.
        if db.execute("""SELECT 1 FROM requests JOIN queue USING(repo,stage)
                       WHERE repo=? AND enabled AND (stage='fix' OR queued<=?)""",
                      (repo, last["started"] if active else now)).fetchone():
            return
        if not self.claim(db, node, {"stage": "fix", "exact": True}, now, True).get("ok"):
            return
        if db.execute("INSERT OR IGNORE INTO refill_notice VALUES(?)", (last["id"],)).rowcount:
            wake.append("fix")

    @staticmethod
    def node_paused(db, name):
        return bool(db.execute("SELECT 1 FROM node_pauses WHERE name=?", (name,)).fetchone())

    def prefer(self, db, node, stage, now):
        return pool_routing.handoff(db, node["repo"], stage, node["name"], self.routing[node["repo"]],
                                    now, STALE, lambda n: in_hours(self.hours.get(n), now))

    def claim(self, db, node, data, now, check):
        if self.node_paused(db, node["name"]):
            return {"wait": "node paused"}
        if not in_hours(self.hours.get(node["name"]), now):
            return {"wait": "outside working hours"}
        repo, stage = node["repo"], data["stage"]
        require(stage in STAGES)
        if stage not in node["stages"].split(","):
            return {"wait": "stage not assigned"}
        queue = db.execute("SELECT * FROM queue WHERE repo=? AND stage=?", (repo, stage)).fetchone()
        if not queue["enabled"]:
            return {"wait": "central pause"}
        exact = ((stage == "fix" and data.get("exact") is True)
                 or (stage == "review" and data.get("signed_review") is True))
        recovery = (db.execute("SELECT number,node FROM fix_recovery WHERE repo=?", (repo,)).fetchall()
                    if stage == "fix" else [])
        cooldowns = ([item["number"] for item in self.fix_cooldowns(db, now)
                      if item["repo"] == repo] if stage == "fix" else [])
        if stage == "fix":
            cooldowns.extend(pool_flow.excluded(self.fix_routes, repo, node["name"]))
        if cooldowns and not exact:
            return {"wait": "FIX cooldown requires exact selection"}
        if recovery and not exact:
            return {"wait": "FIX recovery requires exact selection"}
        busy = db.execute("SELECT * FROM runs WHERE finished IS NULL").fetchall()
        peers = [r for r in busy if r["repo"] == repo]
        if any(r["node"] == node["name"] for r in busy):
            return {"wait": "node busy"}
        rule = self.routing.get(repo)
        reviewing = rule and not recovery and pool_routing.waiting_review(db, repo, now, STALE)
        if reviewing and stage != "review":
            return pool_routing.defer(db, repo, node["name"], stage, "integration review due", now)
        if (rule and not peers and not recovery
                and pool_routing.queued_review_due(db, repo, stage, now, STALE)):
            return pool_routing.defer(db, repo, node["name"], stage, "queued review due", now)
        integration = next((r["id"] for r in peers if db.execute(
            "SELECT 1 FROM bound_integration WHERE run=?", (r["id"],)).fetchone()), None)
        # A local scheduled FIX may already be preparing its claim when the
        # heartbeat wakes REVIEW. Yield briefly on that node only, before admission.
        if (integration and stage == "fix" and rule and rule["adaptive"] and not recovery
                and db.execute("""SELECT 1 FROM companion_wake w
                    JOIN queue q ON q.repo=w.repo AND q.stage='review' AND q.enabled
                    JOIN integration_offers o ON o.run=w.owner
                    WHERE w.repo=? AND w.owner=? AND w.node=? AND w.sent>? AND o.expires>?
                    AND NOT EXISTS (SELECT 1 FROM runs WHERE repo=w.repo AND id>w.owner
                        AND stage='review' AND started>=w.sent)""",
                    (repo, integration, node["name"], now-STALE, now)).fetchone()):
            return {"wait": "parallel review invited"}
        if integration and stage != "fix":
            if (stage != "review" or not exact or not rule or not rule["adaptive"]
                    or (not check and data.get("paired_review") is not True)
                    or any(p["id"] != integration and p["stage"] != "fix" for p in peers)):
                return {"wait": "repository busy"}
        # A scheduled FIX can race a queued MERGE even without a refill
        # notification. Preserve one parallel slot only for FIX work that
        # already started before the request. Never preempt a running task.
        if stage in ("fix", "review", "plan", "triage", "tail") and not recovery and not reviewing:
            if rule and stage in ("fix", "review", "plan") and db.execute("""
                    SELECT 1 FROM queue q JOIN merge_observations o USING(repo)
                    WHERE q.repo=? AND q.stage='merge' AND q.enabled AND q.due<=?
                      AND o.ready AND NOT o.confirmed AND o.created>?""", (repo, now, now-86400)).fetchone():
                if pool_flow.candidates(pool_meter.cache(now, repo), now):
                    self.wake_stage(db, repo, "merge", now)
            # A clean candidate may appear during the ordinary MERGE cooldown.
            # Give a live merger first refusal before an exclusive PLAN begins.
            if (stage == "plan" and not peers and rule and rule["adaptive"]
                    and db.execute("SELECT 1 FROM idle_dispatch WHERE repo=?", (repo,)).fetchone()):
                snap = pool_meter.cache(now, repo)
                ready = pool_flow.candidates(snap, now)
                prior = db.execute("SELECT * FROM merge_priority WHERE repo=?", (repo,)).fetchone()
                if (ready and not snap.get("changed") and (not prior or prior["signature"] != digest(json.dumps(ready))
                                                          or now-prior["sent"] >= 3600)):
                    self.advance_poll(db, repo, "merge", now)
                    self.wake_stage(db, repo, "merge", now)
                    db.execute("INSERT OR REPLACE INTO merge_priority VALUES(?,?,?)",
                               (repo, digest(json.dumps(ready)), now))
            waiting = db.execute("""SELECT r.queued FROM requests r JOIN queue q USING(repo,stage)
                WHERE r.repo=? AND r.stage='merge' AND q.enabled AND q.due<=?
                AND EXISTS (SELECT 1 FROM nodes n JOIN availability a USING(name)
                    WHERE n.repo=r.repo AND n.state='online' AND n.seen>=?
                    AND instr(','||n.stages||',', ',merge,')>0
                    AND instr(','||a.available||',', ',merge,')>0
                    AND NOT EXISTS (SELECT 1 FROM quota_retry t WHERE t.name=n.name
                                    AND t.stage='merge' AND t.retry>?))
                AND (? OR NOT EXISTS (SELECT 1 FROM requests f WHERE f.repo=r.repo
                                AND f.stage='fix' AND f.queued<r.queued))""",
                (repo, now, now-STALE, now, bool(stage == "plan" and rule and rule["adaptive"]))).fetchone()
            # Do not let a new REVIEW/PLAN take an idle repository while an
            # available MERGE has already waited through a heartbeat window.
            if waiting and rule and not integration and (peers or now-waiting["queued"] < STALE):
                return {"wait": "queued MERGE has priority"}
            if (waiting and not integration and
                    (stage == "fix" or peers or now-waiting["queued"] >= STALE) and
                    (not peers or waiting["queued"] <= peers[0]["started"])):
                return {"wait": "queued MERGE has priority"}
        direct = None
        if (peers and stage == "merge" and rule and rule["adaptive"] and not integration
                and data.get("direct_merge") is True and len(peers) == 1
                and peers[0]["stage"] == "review" and queue["due"] <= now):
            snapshot = pool_meter.cache(now, repo)
            peer = peers[0]
            review = pool_routing.target(snapshot, repo, peer["number"], now)
            choices = pool_flow.candidates(snapshot, now)
            if (review.get("pr") and review.get("draft") is False and not review.get("labels")
                    and review.get("head") == peer["revision"] and not snapshot.get("changed")
                    and len(choices) == 1 and choices[0][0] != peer["number"]
                    and not db.execute("SELECT 1 FROM fix_recovery WHERE repo=?", (repo,)).fetchone()):
                direct = choices[0]
                exact = True
        alongside_plan = False
        if (stage == "merge" and len(peers) == 1 and peers[0]["stage"] == "plan"
                and data.get("direct_merge") is True and queue["due"] <= now and not integration):
            direct = self.plan_merge(db, repo, peers[0], now)
            if direct:
                exact = alongside_plan = True
        if peers and not alongside_plan:
            # Whole-stage skills remain exclusive. Direct MERGE additionally binds before completion.
            if (not exact or len(peers) >= (rule["max_parallel"] if rule else 2)
                    or any(not r["exact"] or not r["number"] or r["phase"] != "running"
                                                    or r["seen"] < now - STALE for r in peers)):
                return {"wait": "repository busy"}
        elif queue["due"] > now and not (stage == "fix" and exact and self.retry_selection(db, node, queue, now)):
            return {"wait": "cooldown"}
        mirror = pool_meter.cache(now, repo) if "filters" in data or rule else None
        denied = set()
        if rule and not recovery:
            reason = None
            if (exact or stage == "plan") and stage in ("review", "fix", "plan"):
                requested = db.execute("SELECT 1 FROM requests WHERE repo=? AND stage=?", (repo, stage)).fetchone()
                reason, denied = pool_routing.select(db, node, stage, now, peers,
                    {p["number"] for p in peers} | set(cooldowns), mirror, rule["adaptive"], requested)
            reason = reason or self.prefer(db, node, stage, now)
            if reason:
                return pool_routing.defer(db, repo, node["name"], stage, reason, now)
        paired = None
        if integration and stage == "review":
            paired = pool_routing.companion(db, repo, integration, mirror, now, STALE,
                                            {p["number"] for p in peers} | denied)
            if paired and self.team:
                try:
                    taken = self.assigned_reviews(repo, now)
                except sqlite3.Error:
                    return {"wait": "contributor assignments unavailable"}
                paired["targets"] = [p for p in paired["targets"] if p[0] not in taken]
            if not paired or not paired["targets"]:
                return {"wait": "repository busy"}
        preview = pool_meter.preview(mirror, stage, data.get("filters"), now)
        signature = digest(json.dumps(preview, sort_keys=True)) if preview is not None else None
        if check:
            if signature and not recovery and not peers and stage != "tail":
                previous = db.execute("""SELECT p.signature,r.result,r.finished,r.status FROM pool_preview p
                    JOIN runs r USING(repo,stage) WHERE p.repo=? AND p.stage=? ORDER BY r.id DESC LIMIT 1""",
                    (repo, stage)).fetchone()
                if (previous and previous["signature"] == signature and previous["status"] == "completed"
                        and previous["result"] == "ПУСТО" and previous["finished"]
                        and 0 <= now-previous["finished"] < (2700 if rule and rule["adaptive"]
                            and stage in ("triage", "review", "merge") else pool_meter.QUIET_REFRESH)
                        and not db.execute("SELECT 1 FROM requests WHERE repo=? AND stage=?", (repo, stage)).fetchone()
                        and not db.execute("""SELECT 1 FROM merge_observations WHERE repo=? AND confirmed=0
                            AND created>?""", (repo, now-86400)).fetchone()
                        and (mirror["last_event"] < previous["finished"]-5
                             or (rule and rule["adaptive"] and stage in ("triage", "review", "merge")
                                 and not mirror.get("changed") and mirror["captured"] > previous["finished"]
                                 and mirror["captured"] >= mirror["last_event"]
                                 and (stage != "merge" or not pool_flow.candidates(mirror, now))))):
                    db.execute("INSERT INTO admission_events VALUES(?,?,?,?,?,?,?)",
                               (now, repo, node["name"], stage, "unchanged", None, None))
                    return {"wait": "recent empty queue"}
            if stage in ("review", "merge") and pool_meter.idle_stage(db, repo, stage, now):
                return {"wait": "recent empty queue"}
            if stage == "fix" and exact:
                # Recompute peer costs: do not sleep until reset after a peer
                # releases the capacity that caused an earlier resize denial.
                peer_core = sum(json.loads(r["cost"])["core"] for r in busy)
                if db.execute("""UPDATE fix_scan_wait SET skipped=skipped+1
                                 WHERE name=? AND repo=? AND expires>? AND remaining<needed+?""",
                              (node["name"], repo, now, peer_core)).rowcount:
                    return {"wait": "shared GitHub budget: core"}
            # Negative hint only. An admission still requires fresh worker measurements.
            if db.execute("""UPDATE quota_retry SET skipped=skipped+1
                             WHERE name=? AND stage=? AND retry>?""",
                          (node["name"], stage, now)).rowcount:
                return {"wait": "shared GitHub budget: core"}
            return {"ok": True, "resize": True}
        cost = counts(data["cost"])
        remaining = counts(data["remaining"])
        reserve = counts(data["reserve"])
        reset = data.get("core_reset")
        if type(reset) is not int or not now < reset <= now + 3660:
            reset = None
        db.execute("DELETE FROM fix_scan_wait WHERE expires<=? OR (name=? AND ?='fix')",
                   (now, node["name"], stage))
        db.execute("DELETE FROM quota_samples WHERE checked<?", (now-86400,))
        db.execute("INSERT OR REPLACE INTO quota_samples VALUES(?,?,?,?,?)",
                   (node["name"], now, stage, remaining["core"], reset))
        # Alternating FIX and MERGE probes must not evict each other's
        # unexpired denials. A fresh claim replaces only its own hint.
        db.execute("DELETE FROM quota_retry WHERE retry<=? OR (name=? AND stage=?)",
                   (now, node["name"], stage))
        pool_meter.balance(db, repo, node["name"], now, "claim", data.get("core_start"))
        margin = 0
        if "filters" in data:
            db.execute("DELETE FROM admission_events WHERE at<?", (now-86400,))
            require(all(type(data.get(key)) is int and 0 <= data[key] <= 10**9
                        for key in ("ceiling", "execution_core", "merge_core")))
            if stage != "merge" and not recovery:
                protected = db.execute("""SELECT 1 FROM queue WHERE repo=? AND stage='merge' AND enabled""",
                                       (repo,)).fetchone()
                if protected:
                    margin = data["merge_core"]
                # Reserve the predicted execution cost across peers, not just the
                # cheaper search. A later resize and live worker gate remain mandatory.
                cost["core"] = pool_meter.scan_cost(db, repo, stage, now,
                    max(cost["core"], data["execution_core"]), data["ceiling"])
                reserve["core"] += margin
        for k in RESOURCES:
            total = sum(json.loads(r["cost"])[k] for r in busy)
            if remaining[k] < total + cost[k] + reserve[k]:
                db.execute("INSERT OR REPLACE INTO budget_wait VALUES(?,?,?,?,?,?)",
                           (node["name"], stage, k, remaining[k], total + cost[k] + reserve[k], now))
                if "filters" in data:
                    reason = "peer" if remaining[k] >= cost[k]+reserve[k] else (
                        "merge" if k == "core" and remaining[k] >= cost[k]+reserve[k]-margin else k)
                    db.execute("INSERT INTO admission_events VALUES(?,?,?,?,?,?,?)",
                               (now, repo, node["name"], stage, reason, remaining[k], total+cost[k]+reserve[k]))
                # Never cache a denial caused solely by another run's temporary reservation.
                if k == "core" and remaining[k] < cost[k] + reserve[k] and reset:
                    db.execute("INSERT INTO quota_retry(name,stage,retry) VALUES(?,?,?)",
                               (node["name"], stage, min(now + 600, reset)))
                return {"wait": "shared GitHub budget: " + k}
        attempt, model = data["attempt"], data["model"]
        require(isinstance(attempt, str) and 0 < len(attempt) < 120 and isinstance(model, str) and len(model) <= 160)
        token = secrets.token_urlsafe(32)
        db.execute("""INSERT INTO runs(token,node,repo,stage,attempt,model,started,seen,phase,cost,exact)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                   (digest(token), node["name"], repo, stage, attempt, model, now, now,
                    "selecting" if exact else "running", json.dumps(cost), exact))
        db.execute("DELETE FROM budget_wait WHERE name=?", (node["name"],))
        rid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        if stage == "review":
            db.execute("DELETE FROM paired_reviews WHERE run IN (SELECT id FROM runs WHERE finished IS NOT NULL)")
            db.execute("DELETE FROM integration_offers WHERE run IN (SELECT id FROM runs WHERE finished IS NOT NULL)")
            if paired:
                db.execute("INSERT INTO paired_reviews VALUES(?,?)", (rid, integration))
        if direct:
            db.execute("UPDATE runs SET number=?,revision=? WHERE id=?", (*direct,rid))
            if alongside_plan:
                db.execute("DELETE FROM plan_overlap WHERE run IN (SELECT id FROM runs WHERE finished IS NOT NULL)")
                db.execute("INSERT INTO plan_overlap VALUES(?,?)", (rid, peers[0]["id"]))
        if rule:
            if rule["adaptive"] and stage in ("fix", "plan") and not recovery:
                key = pool_routing.intake_key(mirror, repo, now, set(cooldowns) | {p["number"] for p in peers})
                if key:
                    db.execute("INSERT OR REPLACE INTO intake_signature VALUES(?,?,?,?,?)",
                               (repo, node["name"], stage, rid, key))
            db.execute("DELETE FROM dispatch_wait WHERE repo=? AND stage=?", (repo, stage))
            db.execute("DELETE FROM dispatch_denied WHERE run IN (SELECT id FROM runs WHERE finished IS NOT NULL)")
            if denied:
                db.execute("INSERT INTO dispatch_denied VALUES(?,?)", (rid, json.dumps(sorted(denied))))
        if margin:
            db.execute("DELETE FROM merge_floor WHERE run IN (SELECT id FROM runs WHERE finished IS NOT NULL)")
            db.execute("INSERT INTO merge_floor VALUES(?,?)", (rid, reserve["core"]))
        measured = data.get("core_start")
        if (isinstance(measured, dict) and type(measured.get("remaining")) is int
                and type(measured.get("reset")) is int and now < measured["reset"] <= now+3660
                and 0 <= measured["remaining"] <= 10**7):
            pool_meter.record(db, rid, measured["remaining"], measured["reset"])
        else:
            pool_meter.record(db, rid, remaining["core"], reset)
        db.execute("UPDATE queue SET due=?+cooldown WHERE repo=? AND stage=?", (now, repo, stage))
        db.execute("DELETE FROM requests WHERE repo=? AND stage=?", (repo, stage))
        excluded = {row["number"] for row in peers if row["number"] is not None} | set(cooldowns) | denied
        excluded.update(row["number"] for row in recovery if row["node"] != node["name"])
        db.execute("DELETE FROM pool_preview WHERE repo=? AND stage=?", (repo, stage))
        if signature:
            db.execute("INSERT INTO pool_preview(repo,stage,signature,captured,items) VALUES(?,?,?,?,?)",
                       (repo, stage, signature, mirror["captured"], len(preview)))
            db.execute("INSERT OR REPLACE INTO idle_notice VALUES(?,?,?,?)", (repo, stage, signature, now))
        elif stage in ("review", "merge") and db.execute(
                "SELECT 1 FROM idle_dispatch WHERE repo=?", (repo,)).fetchone():
            cat = db.execute("SELECT entries FROM catalog WHERE repo=? AND captured>?", (repo, now-300)).fetchone()
            items = json.loads(cat["entries"]).get(stage) if cat else None
            if items:
                db.execute("INSERT OR REPLACE INTO idle_notice VALUES(?,?,?,?)",
                           (repo, stage, digest(json.dumps(sorted(items))), now))
        reply = {"ticket": token, "excluded": sorted(excluded), "exact": exact}
        if paired:
            reply["paired_review"] = paired
        if direct:
            reply["direct_merge"] = direct
        if data.get("confirm_start") is True:
            db.execute("INSERT INTO pending_start VALUES(?,?)", (rid, now+STALE))
            reply["confirm_start"] = True
        if stage == "merge":
            row = db.execute("""SELECT facts FROM merge_observations WHERE repo=? AND created>?
                AND confirmed=0 ORDER BY created DESC,rowid DESC LIMIT 1""", (repo, now-86400)).fetchone()
            if row:
                reply["merge_hint"] = json.loads(row[0])
        return reply

    @staticmethod
    def wake_stage(db, repo, stage, now):
        db.execute("""INSERT OR IGNORE INTO requests(repo,stage,queued)
                      SELECT repo,stage,? FROM queue WHERE repo=? AND stage=? AND enabled""",
                   (now, repo, stage))

    def control(self, db, action, data, now):
        if action.startswith("team-"):
            require(self.team is not None)
            name = action[5:]
            require(name in ("status", "direction", "unlimited", "toggle-limit", "link", "approve", "invite", "offer", "decision", "revoke", "report", "feed"))
            if name in ("invite", "link", "offer", "feed"):
                require(db.execute("SELECT 1 FROM queue WHERE repo=?", (data["repo"],)).fetchone())
            if name == "link":
                url = os.environ.get("PP_TEAM_PUBLIC_URL", "").rstrip("/")
                require(re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?", url))
                return {"url": url + self.team.call(name, data)["path"]}
            return self.team.call(name, data)
        if action == "decisions":
            if __package__:
                from . import pool_decisions
            else:
                import pool_decisions
            return pool_decisions.report(os.environ.get("PP_GITHUB_CACHE"), pool_meter.cache(now))
        if action == "profile":
            row = db.execute("SELECT info,seen FROM fleet JOIN nodes USING(name) WHERE name=?",
                             (data["node"],)).fetchone()
            require(row and row["seen"] >= now-STALE and data["name"] in json.loads(row["info"])["profiles"])
            db.execute("UPDATE fleet SET target=?,expires=? WHERE name=?", (data["name"], now+600, data["node"]))
            return {"ok": True}
        if action == "status":
            def rows(sql):
                return [dict(row) for row in db.execute(sql)]
            nodes = rows("""SELECT name,repo,stages,seen,models,state,available FROM nodes
                            LEFT JOIN availability USING(name) ORDER BY name""")
            for n in nodes:
                f = db.execute("SELECT * FROM fleet WHERE name=?", (n["name"],)).fetchone()
                n["fleet"] = json.loads(f["info"]) if f else {}
                preview = db.execute("SELECT report FROM intake WHERE name=? AND captured>?",
                                     (n["name"], now-86400)).fetchone()
                if preview:
                    n["intake"] = json.loads(preview[0])
                if f and f["target"] and f["expires"] > now:
                    n["fleet"]["pending"] = f["target"]
                n["hours"] = self.hours.get(n["name"])
                n["central_paused"] = self.node_paused(db, n["name"])
                n["outside"] = not in_hours(n["hours"], now)
                n["history"] = [dict(r) for r in db.execute("""
                    SELECT CAST((?-finished)/86400 AS INTEGER) AS age, count(*) AS total,
                    sum(status='completed' AND result='ГОТОВО') AS done,
                    sum(status='failed' OR result='НЕ СМОГ') AS errors,
                    sum(status='rate_limited') AS limited
                    FROM runs WHERE node=? AND finished>? AND finished<=? GROUP BY age""",
                    (now, n["name"], now-604800, now))]
                wait = db.execute("""SELECT stage,resource,remaining,needed,checked,retry,skipped
                                     FROM budget_wait LEFT JOIN quota_retry USING(name,stage)
                                     WHERE name=? AND (checked>? OR retry>?)""",
                                  (n["name"], now-180, now)).fetchone()
                if not wait:
                    hint = db.execute("SELECT * FROM fix_scan_wait WHERE name=? AND repo=? AND expires>?",
                                      (n["name"], n["repo"], now)).fetchone()
                    if hint:
                        needed = hint["needed"] + sum(json.loads(r[0])["core"] for r in db.execute(
                            "SELECT cost FROM runs WHERE finished IS NULL AND node<>?", (n["name"],)))
                        if needed > hint["remaining"]:
                            wait = dict(stage="fix", resource="core", remaining=hint["remaining"],
                                        needed=needed, checked=hint["checked"], retry=hint["expires"],
                                        skipped=hint["skipped"])
                n["budget_wait"] = dict(wait) if wait else None
                n["busy_seconds"] = db.execute("""
                    SELECT coalesce(sum(max(0,min(?,CASE WHEN phase='resolved' OR finished IS NULL AND seen<?
                        THEN seen ELSE coalesce(finished,?) END)-max(started,?))),0)
                    FROM runs WHERE node=? AND (finished IS NULL OR finished>?)""",
                    (now, now-STALE, now, now-86400, n["name"], now-86400)).fetchone()[0]
            mirror = pool_meter.cache(now)
            return {"now": now, "stale": STALE, "resources": coordinator_resources(self.db.parent),
                    "routing": {repo: pool_routing.describe(db, repo, now, rule,
                                mirror if mirror and mirror["repo"] == repo else None)
                                for repo, rule in self.routing.items()},
                    "refill": [r[0] for r in db.execute("SELECT repo FROM refill")],
                    "team_enabled": self.team is not None,
                    "economy": pool_meter.metrics(db, now),
                    "github": pool_meter.overview(now),
                    "throughput": pool_flow.report(db, now, mirror, STALE,
                                                   getattr(self.team,'path',None)),
                    "quota": rows("""SELECT name,stage,remaining,checked,reset FROM quota_samples
                                     WHERE reset>%d ORDER BY checked DESC LIMIT 1""" % now),
                    "usage": rows("""SELECT m.*,r.repo,r.node,r.stage,r.started,r.finished FROM rest_meter m
                                      JOIN runs r ON m.run=r.id ORDER BY r.id DESC LIMIT 100"""),
                    "idle_dispatch": [r[0] for r in db.execute("SELECT repo FROM idle_dispatch")],
                    "fix_cooldowns": self.fix_cooldowns(db, now),
                    "recovery": rows("SELECT repo,number,node,run_id FROM fix_recovery ORDER BY repo,number"),
                    "catalogs": rows("SELECT * FROM catalog WHERE captured>%d" % (now-900)),
                    "app_observations": rows("SELECT * FROM app_observation WHERE checked>%d" % (now-90)),
                    "observations": rows("""SELECT repo,producer,captured,queues,scans,skips,owner,expires
                                            FROM observations ORDER BY repo"""),
                    "nodes": nodes,
                    "queue": rows("""SELECT q.*,r.queued,w.repo IS NOT NULL AS after_fix
                                     FROM queue q LEFT JOIN requests r USING(repo,stage)
                                     LEFT JOIN review_wake w ON w.repo=q.repo AND q.stage='review'
                                     ORDER BY q.repo,q.rowid"""),
                    "runs": rows("""SELECT id,node,repo,stage,attempt,model,started,seen,phase,finished,number,
                                    revision,result,status,cost FROM runs ORDER BY finished IS NULL DESC,id DESC LIMIT 100""")}
        if action == "idle-dispatch":
            require(type(data["enabled"]) is bool and db.execute(
                "SELECT 1 FROM queue WHERE repo=?", (data["repo"],)).fetchone())
            db.execute("INSERT OR IGNORE INTO idle_dispatch VALUES(?)" if data["enabled"]
                       else "DELETE FROM idle_dispatch WHERE repo=?", (data["repo"],))
            return {"ok": True}
        if action == "refill":
            require(type(data["enabled"]) is bool and db.execute(
                "SELECT 1 FROM queue WHERE repo=? AND stage='fix'", (data["repo"],)).fetchone())
            db.execute("INSERT OR IGNORE INTO refill VALUES(?)" if data["enabled"]
                       else "DELETE FROM refill WHERE repo=?", (data["repo"],))
            return {"ok": True}
        if action == "review-after-fix":
            require(type(data["enabled"]) is bool and db.execute(
                "SELECT 1 FROM queue WHERE repo=? AND stage='review'", (data["repo"],)).fetchone())
            if data["enabled"]:
                db.execute("INSERT OR IGNORE INTO review_wake(repo) VALUES(?)", (data["repo"],))
            else:
                db.execute("DELETE FROM review_wake WHERE repo=?", (data["repo"],))
            return {"ok": True}
        if action in ("pin-fix", "unpin-fix"):
            require(type(data["id"]) is int)
            run = db.execute("SELECT * FROM runs WHERE id=?", (data["id"],)).fetchone()
            require(run and run["exact"] and run["stage"] == "fix" and run["finished"]
                    and run["number"] and len(run["revision"]) == 40)
            # Do not change election exclusions under an already claimed task.
            require(not db.execute("SELECT 1 FROM runs WHERE repo=? AND stage='fix' AND finished IS NULL",
                                   (run["repo"],)).fetchone())
            if action == "unpin-fix":
                cursor = db.execute("DELETE FROM fix_recovery WHERE run_id=?", (run["id"],))
            else:
                require(run["status"] == "failed"
                        or (run["status"] == "completed" and run["result"] == "НЕ СМОГ"))
                require(not db.execute("SELECT 1 FROM runs WHERE repo=? AND number=? AND id>?",
                                       (run["repo"], run["number"], run["id"])).fetchone())
                require(db.execute("SELECT 1 FROM nodes WHERE name=? AND repo=? AND "
                                   "instr(','||stages||',', ',fix,')>0",
                                   (run["node"], run["repo"])).fetchone())
                cursor = db.execute("INSERT OR IGNORE INTO fix_recovery VALUES(?,?,?,?)",
                                    (run["repo"], run["number"], run["node"], run["id"]))
        elif action == "enqueue":
            cursor = db.execute("""INSERT OR IGNORE INTO requests(repo,stage,queued)
                                   SELECT repo,stage,? FROM queue WHERE repo=? AND stage=? AND enabled""",
                                (now, data["repo"], data["stage"]))
        elif action == "withdraw":
            cursor = db.execute("DELETE FROM requests WHERE repo=? AND stage=?", (data["repo"], data["stage"]))
        elif action == "node-pause":
            name = data["node"]
            require(type(data["paused"]) is bool and isinstance(name, str))
            require(db.execute("SELECT 1 FROM nodes WHERE name=?", (name,)).fetchone())
            if data["paused"]:
                db.execute("INSERT OR IGNORE INTO node_pauses VALUES(?)", (name,))
                db.execute("UPDATE availability SET available='' WHERE name=?", (name,))
            else:
                db.execute("DELETE FROM node_pauses WHERE name=?", (name,))
            return {"ok": True}
        elif action == "assign":
            cursor = db.execute("UPDATE nodes SET stages=? WHERE name=?", (stages(data["stages"]), data["node"]))
        elif action == "schedule":
            require(type(data["enabled"]) is bool and type(data["cooldown"]) is int and
                    0 <= data["cooldown"] <= 86400)
            cursor = db.execute("UPDATE queue SET enabled=?,cooldown=? WHERE repo=? AND stage=?",
                                (data["enabled"], data["cooldown"], data["repo"], data["stage"]))
        elif action == "resolve":
            # A timeout never releases ownership on its own.
            require(data["confirmation"] == "STOPPED " + str(data["id"]))
            cursor = db.execute("""UPDATE runs SET finished=?,phase='resolved',status='stopped'
                                WHERE id=? AND finished IS NULL AND seen<? AND NOT EXISTS
                                (SELECT 1 FROM queue WHERE repo=runs.repo AND enabled=1)""",
                                (now, data["id"], now - STALE))
        else:
            raise PermissionError
        require(cursor.rowcount == 1)
        return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    def respond(self, code, body, mime="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/":
            return self.respond(404, b"{}")
        self.respond(200, Path(__file__).with_name("static").joinpath("pool.html").read_bytes(), "text/html")

    def do_POST(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not self.path.startswith("/v1/"):
            return self.respond(403, b"{}")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            require(0 < size <= 16384)
            data = json.loads(self.rfile.read(size))
            require(isinstance(data, dict))
            action, token = self.path[4:], auth[7:]
            if getattr(self.server, "control", False):
                if action not in {"status", "decisions", "team-status", "team-direction", "team-toggle-limit", "profile", "assign", "node-pause", "schedule", "enqueue", "withdraw"}:
                    raise PermissionError
                key = self.server.pool.key.with_name("control.key").read_text(encoding="ascii").strip()
                if len(key) < 40 or not secrets.compare_digest(digest(token), digest(key)):
                    raise PermissionError
                token = self.server.pool.key.read_text(encoding="ascii").strip()
            result = self.server.pool.call(action, token, data)
            if getattr(self.server, "control", False) and action == "team-status":
                for member in result["members"]:
                    member.pop("fingerprint", None)
        except PermissionError:
            return self.respond(403, b"{}")
        except (ValueError, KeyError, TypeError, sqlite3.Error, OverflowError):
            return self.respond(409, b"{}")
        self.respond(200, json.dumps(result).encode())

    def log_message(self, *args):
        pass


def exchange():
    """One node message on SSH stdin. No administrative actions or arbitrary destinations."""
    request = json.loads(sys.stdin.buffer.readline(16385))
    action = request["action"]
    require(action in ("sample-core", "intake", "resize", "cached-pr", "forecast", "catalog", "hello", "check", "claim", "beat", "bind", "finish", "observe", "publish", "release",
                       "merge-ci", "merge-share", "merge-send", "merge-confirmed"))
    require(re.fullmatch(r"[a-zA-Z0-9_-]{43}", request["token"]))
    with closing(http.client.HTTPConnection("127.0.0.1", 8741, timeout=8)) as connection:
        connection.request("POST", "/v1/" + action, json.dumps(request["data"]),
                           {"Authorization": "Bearer " + request["token"]})
        response = connection.getresponse()
        require(response.status == 200)
        sys.stdout.buffer.write(response.read(16384))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path.home() / ".promptpilot-pool")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("serve").add_argument("--port", type=int, default=8741)
    add = sub.add_parser("add")
    add.add_argument("node")
    add.add_argument("repository")
    add.add_argument("--stages", choices=STAGES, nargs="+", default=["fix"])
    sub.add_parser("status")
    sub.add_parser("exchange")
    args = parser.parse_args()
    if args.action == "exchange":
        return exchange()
    if os.name == "posix":
        os.umask(0o077)
    pool = Coordinator(args.data)
    if args.action == "add":
        print(json.dumps(pool.add(args.node, args.repository, args.stages)))
    elif args.action == "status":
        print(json.dumps(pool.call("status", pool.key.read_text().strip(), {}), indent=2))
    else:
        with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
            server.pool = pool
            address = os.getenv("PP_CONTROL_BIND")
            if address:
                import ipaddress
                import threading
                require(ipaddress.IPv4Address(address).is_private and address != "0.0.0.0")
                key = pool.key.with_name("control.key")
                if not key.exists():
                    with key.open("x", encoding="ascii") as stream:
                        stream.write(secrets.token_urlsafe(32))
                    key.chmod(0o600)
                web = ThreadingHTTPServer((address, 8744), Handler)
                web.pool, web.control = pool, True
                threading.Thread(target=web.serve_forever, daemon=True).start()
            server.serve_forever()


if __name__ == "__main__":
    main()
