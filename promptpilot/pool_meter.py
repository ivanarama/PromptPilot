"""Optional pool accounting. A quota delta covers the account, not just this process."""
import json
import math
import os
from pathlib import Path


QUIET_REFRESH = 1200

SCHEMA = """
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
