"""Optional pool accounting. A quota delta covers the account, not just this process."""
import json
import math
import os
import re
from statistics import median
from pathlib import Path


QUIET_REFRESH = 1200

SCHEMA = """
CREATE TABLE IF NOT EXISTS sample_slot(repo TEXT PRIMARY KEY, node TEXT, requested INTEGER);
CREATE TABLE IF NOT EXISTS bound_integration(run INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS ci_delay(repo TEXT, number INTEGER, head TEXT, at INTEGER,
 PRIMARY KEY(repo,number,head));
CREATE TABLE IF NOT EXISTS core_observation(
 repo TEXT, at INTEGER, node TEXT, source TEXT, remaining INTEGER, reset INTEGER,
 PRIMARY KEY(repo, at, node, source));
CREATE INDEX IF NOT EXISTS core_by_time ON core_observation(at);
CREATE TABLE IF NOT EXISTS cli_activity(
 node TEXT, minute INTEGER, counts TEXT, PRIMARY KEY(node,minute));
CREATE TABLE IF NOT EXISTS app_observation(
 repo TEXT PRIMARY KEY, generation INTEGER, captured INTEGER, checked INTEGER, queues TEXT);
CREATE TABLE IF NOT EXISTS pool_preview(
 repo TEXT, stage TEXT, signature TEXT, captured INTEGER, items INTEGER,
 PRIMARY KEY(repo,stage));
CREATE TABLE IF NOT EXISTS merge_floor(run INTEGER PRIMARY KEY, amount INTEGER);
CREATE TABLE IF NOT EXISTS admission_events(
 at INTEGER, repo TEXT, node TEXT, stage TEXT, reason TEXT, available INTEGER, required INTEGER);
CREATE INDEX IF NOT EXISTS admission_time ON admission_events(at);
CREATE TABLE IF NOT EXISTS rest_meter(
 run INTEGER PRIMARY KEY, initial INTEGER NOT NULL, reset INTEGER,
 final INTEGER, spent INTEGER, overlapping INTEGER DEFAULT 0,
 estimate INTEGER, retention INTEGER DEFAULT 100);
"""


def cache(now, repo=None):
    path = os.environ.get("PP_GITHUB_CACHE")
    if not path:
        return None
    try:
        src = Path(path)
        if not 0 <= now-int(src.with_name("alive").stat().st_mtime) <= 90:
            return None
        data = json.loads(src.read_text(encoding="utf8"))
        if (not data.get("last_event") or data.get("failure") or not data.get("captured")
                or not 0 <= now-data["captured"] < 1800 or (repo and data["repo"] != repo)):
            return None
        return data
    except (KeyError, OSError, ValueError, TypeError):
        return None


def overview(now):
    data = cache(now)
    if not data:
        return None
    result = {k: data.get(k) for k in ("repo", "events", "last_event", "captured", "hits",
                                       "requests", "mode", "remaining", "generation", "scanned")}
    result["issues"] = sum(not row["pr"] for row in data["rows"].values())
    result["pulls"] = [dict(number=row["number"], comments=row["comments"], head=row.get("head"),
                             ci=row.get("ci"), review=row.get("review"))
                       for row in data["rows"].values() if row["pr"]]
    return result


def upcoming(db, repo, now):
    # Background health scans hold a local scan lease for up to several minutes.
    for row in db.execute("""SELECT stages,info FROM fleet JOIN nodes USING(name)
            WHERE repo=? AND state='online' AND seen>=?
            AND NOT EXISTS (SELECT 1 FROM node_pauses WHERE name=nodes.name)""", (repo, now-90)):
        schedule = json.loads(row["info"]).get("schedule", {})
        if any(now-30 <= schedule.get(stage, 0) <= now+180
               for stage in row["stages"].split(",") if stage in schedule):
            return True
    return False


def observer_delay(db, row, now):
    data = cache(now, row["repo"])
    if not data or not row["captured"] or row["expires"] > now:
        return None
    if (db is not None and data.get("mode") == "app" and data["generation"] == data["scanned"]
            and data["last_event"] < row["captured"]-5 and now-data["captured"] < 900):
        # Use the App's fresh event mirror for quiet periods. Still refresh periodically.
        return max(0, row["captured"]+QUIET_REFRESH-now)
    if data["last_event"] >= row["captured"]-5:
        # A new event wakes one observer, not the entire fleet.
        return max(0, row["captured"]+60-now, data["last_event"]+5-now
                   if now-row["captured"] < 180 else 0)
    return max(0, row["captured"]+600-now)


def idle_stage(db, repo, stage, now):
    """A short negative hint only. Never elect or authorize work from the App mirror."""
    if stage not in ("review", "merge"):
        return False
    obs = db.execute("SELECT captured,queues FROM observations WHERE repo=?", (repo,)).fetchone()
    if not obs or not 0 <= now - obs["captured"] < QUIET_REFRESH or json.loads(obs["queues"]).get(stage) != 0:
        return False
    if db.execute("SELECT 1 FROM requests WHERE repo=? AND stage=?", (repo, stage)).fetchone():
        return False
    if db.execute("SELECT 1 FROM merge_observations WHERE repo=? AND confirmed=0 AND created>?",
                  (repo, now-86400)).fetchone():
        return False
    last = db.execute("SELECT status,result,finished FROM runs WHERE repo=? AND stage=? ORDER BY id DESC LIMIT 1",
                      (repo, stage)).fetchone()
    if not last or last["status"] != "completed" or last["result"] != "ПУСТО" or not last["finished"]:
        return False
    if not 0 <= now-last["finished"] < 3600:
        return False
    mirror = cache(now, repo)
    if (not mirror or mirror.get("mode") != "app" or mirror["generation"] != mirror["scanned"]
            or mirror["last_event"] >= obs["captured"] - 5 or now-mirror["captured"] >= 900):
        return False
    if stage == "merge" and any(r["pr"] and "ship" in r["labels"] for r in mirror["rows"].values()):
        return False
    return True


def record(db, rid, remaining, reset):
    db.execute("INSERT INTO rest_meter(run,initial,reset) VALUES(?,?,?)", (rid, remaining, reset))


def finish(db, run, now, sample):
    meter = db.execute("SELECT * FROM rest_meter WHERE run=?", (run["id"],)).fetchone()
    if not meter or not isinstance(sample, dict) or not meter["reset"]:
        return
    final = sample.get("remaining")
    if (type(final) is not int or not 0 <= final <= meter["initial"]
            or sample.get("reset") != meter["reset"] or meter["reset"] <= now):
        return
    other = db.execute("""SELECT 1 FROM runs WHERE id<>? AND started<=?
                          AND (finished IS NULL OR finished>=?) LIMIT 1""",
                       (run["id"], now, run["started"])).fetchone()
    db.execute("UPDATE rest_meter SET final=?,spent=initial-?,overlapping=? WHERE run=?",
               (final, final, int(other is not None), run["id"]))


def recommendation(db, run, now):
    repo = run["repo"]
    current = db.execute("SELECT * FROM rest_meter WHERE run=?", (run["id"],)).fetchone()
    if (not current or not current["reset"] or current["reset"] <= now
            or run["stage"] not in ("fix", "review") or not run["exact"]):
        return {}
    # Only clean, isolated, same-window attempts may teach the estimator.
    samples = [r[0] for r in db.execute("""SELECT m.spent FROM rest_meter m JOIN runs r ON r.id=m.run
        WHERE r.repo=? AND r.stage=? AND r.started>=? AND m.spent>0 AND m.overlapping=0
        AND r.number IS NOT NULL AND r.status='completed' AND r.result IN ('ГОТОВО','НУЖЕН ЧЕЛОВЕК')
        ORDER BY r.id DESC LIMIT 12""", (repo, run["stage"], now-30*86400))]
    forecast = math.ceil(max(samples)*1.25) if len(samples) >= 5 else None
    keep = 100
    cat = db.execute("SELECT captured,entries FROM catalog WHERE repo=?", (repo,)).fetchone()
    events = cache(now, repo)
    if (events and cat and 0 <= now-cat["captured"] < 300
            and events["last_event"] < cat["captured"]-5
            and json.loads(cat["entries"]).get("merge") == []
            and not db.execute("SELECT 1 FROM requests WHERE repo=? AND stage='merge'", (repo,)).fetchone()
            and not db.execute("SELECT 1 FROM runs WHERE id<>? AND finished IS NULL", (run["id"],)).fetchone()
            and not db.execute("SELECT 1 FROM merge_observations WHERE repo=? AND confirmed=0 AND created>?",
                               (repo, now-86400)).fetchone()):
        keep = 50 if current["reset"]-now <= 1800 else 75
    db.execute("UPDATE rest_meter SET estimate=?,retention=? WHERE run=?", (forecast, keep, run["id"]))
    return dict(estimate=forecast, retention=keep, reset=current["reset"])


def adapt(policy, recommendation, now):
    if (not recommendation or recommendation.get("retention") not in (50, 75, 100)
            or not now < recommendation.get("reset", 0) <= now+3660):
        return policy
    selected = dict(policy)
    soft = dict(policy.get("priority_one_headroom") or {})
    if soft:
        soft["core"] = math.ceil(soft["core"]*recommendation["retention"]/100)
        selected["priority_one_headroom"] = soft
    estimated = recommendation.get("estimate")
    if type(estimated) is int and estimated > 0 and policy.get("requested_cost"):
        cost = dict(policy["requested_cost"])
        cost["core"] = max(math.ceil(cost["core"]*.8), min(estimated, cost["core"]))
        selected["requested_cost"] = cost
    return selected


def preview(mirror, stage, queries, now):
    """Reproduce only the supported open-list filters for scheduling hints."""
    if (not isinstance(mirror, dict) or mirror.get("mode") != "app"
            or type(mirror.get("captured")) is not int or not 0 <= now-mirror["captured"] < 900
            or type(mirror.get("generation")) is not int or mirror["generation"] != mirror.get("scanned")):
        return None
    if stage == "tail":
        history = mirror.get("merged_main")
        if not history:
            return None
        return {number: [stamp] for stamp, number in history["events"]}
    if not isinstance(queries, list) or not 1 <= len(queries) <= 8:
        return None
    items = {}
    for query in queries:
        if not isinstance(query, str) or len(query) > 512:
            return None
        terms = set(query.lower().split())
        if "is:open" not in terms or len(terms & {"is:pr", "is:issue"}) != 1:
            return None
        labels = terms - {"is:open", "is:pr", "is:issue", "-is:draft"}
        if not all(re.fullmatch("-?label:[a-z0-9_.-]+", t) for t in labels):
            return None
        for row in mirror["rows"].values():
            if row["pr"] != ("is:pr" in terms):
                continue
            if "-is:draft" in terms and type(row.get("draft")) is not bool:
                return None
            if "-is:draft" in terms and row["draft"]:
                continue
            names = {v.lower() for v in row["labels"]}
            if all((term.split(":")[1] in names) != term.startswith("-") for term in labels):
                key = row["number"] if row["pr"] else -row["number"]
                items[key] = [row.get(k) for k in ("updated", "head", "review", "ci", "merge_state",
                                                    "draft", "comments")] + [sorted(names)]
    return items


def scan_cost(db, repo, stage, now, base, ceiling):
    # The account delta can include unrelated reads. Bound its influence and
    # ignore overlapping, failed and reset-straddling samples.
    samples = [r[0] for r in db.execute("""SELECT m.spent FROM rest_meter m JOIN runs r ON r.id=m.run
        WHERE r.repo=? AND r.stage=? AND r.started>=? AND m.spent>0 AND m.overlapping=0
        AND r.status='completed' AND r.result='ГОТОВО' ORDER BY r.id DESC LIMIT 12""",
        (repo, stage, now-30*86400))]
    estimate = math.ceil(median(samples)) if len(samples) >= 5 else base
    return max(base, min(ceiling, estimate))


def metrics(db, now):
    result = []
    for repo, in db.execute("SELECT DISTINCT repo FROM queue"):
        rows = db.execute("""SELECT r.stage,count(*),sum(r.result='ГОТОВО'),
            sum(r.result LIKE 'Бюджет GitHub API%' OR r.result LIKE 'shared GitHub budget%'),
            sum(CASE WHEN m.overlapping=0 THEN m.spent END),
            count(CASE WHEN m.overlapping=0 THEN m.spent END)
            FROM runs r LEFT JOIN rest_meter m ON r.id=m.run
            WHERE r.repo=? AND r.finished>? GROUP BY r.stage""", (repo, now-86400))
        stages = {k: dict(total=n, done=d or 0, budget=b or 0, delta=s, samples=c)
                  for k, n, d, b, s, c in rows}
        skips = [dict(r) for r in db.execute("""SELECT stage,reason,count(*) AS n,max(at) AS last
            FROM admission_events WHERE repo=? AND at>? GROUP BY stage,reason""", (repo, now-86400))]
        result.append(dict(repo=repo, stages=stages, skips=skips, history=history(db, repo, now)))
    return result


def balance(db, repo, name, now, source, sample):
    # Compare only /user samples. Admission may use a different, lower bucket.
    if not isinstance(sample, dict):
        return
    remaining, reset = sample.get("remaining"), sample.get("reset")
    if (type(remaining) is int and 0 <= remaining <= 10**7 and type(reset) is int
            and now < reset <= now+3660):
        db.execute("DELETE FROM core_observation WHERE at<?", (now-90000,))
        db.execute("INSERT OR REPLACE INTO core_observation VALUES(?,?,?,?,?,?)",
                   (repo, now, name, source, remaining, reset))


def activity(db, name, now, rows):
    if not isinstance(rows, list) or len(rows) > 15:
        return
    db.execute("DELETE FROM cli_activity WHERE minute<?", (now//60-1500,))
    for item in rows:
        if not isinstance(item, list) or len(item) != 2:
            continue
        minute, values = item
        if (type(minute) is int and now//60-16 <= minute <= now//60
                and isinstance(values, dict) and set(values) <= {"rest", "graphql", "quota", "other"}
                and all(type(n) is int and 0 <= n <= 10**6 for n in values.values())):
            db.execute("INSERT OR REPLACE INTO cli_activity VALUES(?,?,?)", (name, minute, json.dumps(values)))


def history(db, repo, now):
    start = now//3600*3600-23*3600
    nodes = {r[0]: [0]*24 for r in db.execute("SELECT name FROM nodes WHERE repo=?", (repo,))}
    runs = list(db.execute("""SELECT node,started,coalesce(finished,?) FROM runs
        WHERE (finished IS NULL OR finished>?) ORDER BY started""", (now, start)))
    for name, begin, end in runs:
        if name in nodes:
            for i in range(24):
                left = start+i*3600
                nodes[name][i] += max(0, min(left+3600, end)-max(left, begin))
    calls = {}
    for name, minute, raw in db.execute("SELECT * FROM cli_activity WHERE minute>=?", (start//60,)):
        if name in nodes:
            group = calls.setdefault(name, {})
            for kind, count in json.loads(raw).items():
                group[kind] = group.get(kind, 0)+count
    gaps = []
    spend = [None]*24
    prev = None
    for at, node, source, remaining, reset in db.execute("""SELECT at,node,source,remaining,reset
            FROM core_observation WHERE repo=? AND at>=? AND at<=? ORDER BY at,rowid""", (repo, start, now)):
        if prev and prev[2] == reset and remaining <= prev[1]:
            delta = prev[1]-remaining
            i = (at-start)//3600
            spend[i] = (spend[i] or 0)+delta
            if delta and not any(a < at and b > prev[0] for _, a, b in runs):
                gaps.append(dict(begin=prev[0], end=at, delta=delta, before=prev[3], after=node))
        prev = at, remaining, reset, node
    return dict(start=start, busy=nodes, spend=spend, calls=calls,
                idle_delta=sum(g["delta"] for g in gaps), gaps=gaps[-10:])
