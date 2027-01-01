"""Pool throughput and dispatch hints. GitHub mutations stay in stage workers."""
from collections import Counter
from datetime import datetime
import json


def merged_history(data):
    if not data:
        return None
    events = []
    for pr in data["nodes"]:
        at = int(datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")).timestamp())
        events.append([at, pr["number"]])
    oldest = data["nodes"][-1]["updatedAt"] if data["nodes"] else None
    cutoff = int(datetime.fromisoformat(oldest.replace("Z", "+00:00")).timestamp()) if (
        oldest and data["pageInfo"]["hasNextPage"]) else 0
    return {"events": sorted(events, reverse=True), "cutoff": cutoff}


def candidates(cache, now):
    if (not cache or cache.get("mode") != "app" or cache["generation"] != cache["scanned"]
            or not 0 <= now-cache["captured"] < 900):
        return []
    return sorted([r["number"], r["head"]] for r in cache["rows"].values()
                  if r["pr"] and r.get("head") and r.get("ci") == "SUCCESS"
                  and r.get("merge_state") == "CLEAN" and r.get("draft") is False
                  and {"ship", "reviewed"} <= set(r["labels"])
                  and not {"hold", "manual", "needs-decision", "changes-requested"} & set(r["labels"]))


def delivery(repo, now, fetch):
    """Optional outcome snapshot. Never used to grant admission or change a PR."""
    from datetime import timezone
    from statistics import median
    import re
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("invalid repository")
    since = datetime.fromtimestamp(now-86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    week = datetime.fromtimestamp(now-7*86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts = {"issues_in": "is:issue created:", "issues_out": "is:issue closed:",
              "prs_in": "is:pr created:", "prs_out": "is:pr closed:"}
    query = "query { " + " ".join(
        f'{k}:search(type:ISSUE,first:1,query:"repo:{repo} {q}>={since}"){{issueCount}}'
        for k, q in counts.items())
    weekly = {"week_in": "created:>="+week, "week_out": "closed:>="+week,
              "week_merged": "base:main merged:>="+week, "pr_open": "is:open"}
    query += "".join(f' {k}:search(type:ISSUE,first:1,query:"repo:{repo} is:pr {q}"){{issueCount}}'
                     for k, q in weekly.items())
    query += (' merged:search(type:ISSUE,first:100,query:"repo:' + repo +
              ' is:pr base:main merged:>=' + since +
              '"){issueCount nodes{... on PullRequest{createdAt mergedAt}}} }')
    data = fetch("graphql", {"query": query})
    if data.get("errors"):
        raise ValueError("partial delivery data")
    d = data["data"]
    result = {key: d[key]["issueCount"] for key in counts}
    result.update(at=now, merged=d["merged"]["issueCount"])
    if all(k in d for k in weekly):
        result.update({k: d[k]["issueCount"] for k in weekly})
    def stamp(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    times = [(stamp(x["mergedAt"])-stamp(x["createdAt"]))/3600 for x in d["merged"]["nodes"]]
    if times and len(times) == result["merged"]:
        result["median_h"] = round(median(times), 1)
    try:
        runs = fetch(f"repos/{repo}/actions/workflows/release.yml/runs?branch=main&event=push&per_page=100", None)
        if runs["total_count"] <= 100 or (runs["workflow_runs"] and stamp(runs["workflow_runs"][-1]["created_at"]) < now-86400):
            completed = [r for r in runs["workflow_runs"] if r["status"] == "completed"
                         and stamp(r["created_at"]) >= now-86400]
            result.update(releases=len(completed), successful=sum(r["conclusion"] == "success" for r in completed))
    except Exception:
        pass  # Not every project has release.yml or Actions access.
    return result


def bottlenecks(source):
    groups = Counter()
    for row in source["rows"].values():
        if not row["pr"] or row.get("draft") is not False:
            continue
        labels = set(row["labels"])
        blocked = labels.intersection({"needs-decision", "hold", "changes-requested", "manual"})
        if "ship" in labels and blocked:
            groups["blocked"] += 1
        elif not blocked and "reviewed" in labels and "ship" not in labels:
            groups["waiting"] += 1
            if row.get("ci") == "SUCCESS" and row.get("merge_state") == "CLEAN":
                groups["clean"] += 1
    return dict(groups)


def external(path,repo,now):
    """Aggregate project results only. No handles, reports, credentials or device identifiers."""
    if not path:
        return None
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=.3)) as db:
            outcomes=dict(db.execute("""SELECT stage,count(*) FROM jobs WHERE repo=?
                AND state IN ('submitted','accepted','rejected') AND finished BETWEEN ? AND ?
                GROUP BY stage""",(repo,now-86400,now)))
            slots=db.execute("""SELECT count(*) FROM fix_board b WHERE repo=? AND phase='open' AND valid>?
                AND NOT EXISTS (SELECT 1 FROM team_exclusions WHERE repo=b.repo AND number=b.number)
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE repo=b.repo AND number=b.number
                    AND (state IN ('running','quarantine','queued') OR (stage='fix' AND state!='cancelled')))""",
                (repo,now)).fetchone()[0]
            rows=db.execute("""SELECT j.pr,d.phase FROM jobs j LEFT JOIN team_delivery d ON
                d.job=j.id AND d.pr=j.pr AND d.revision=j.revision AND d.checked BETWEEN ? AND ?
                WHERE j.repo=? AND j.state='submitted' AND j.stage='fix' AND j.pr IS NOT NULL ORDER BY j.pr""",
                (now-1800,now,repo)).fetchall()
            grouped={}
            for pr,phase in rows:
                grouped.setdefault(phase or 'unknown',[]).append(pr)
            return dict(outcomes=outcomes,slots=slots,groups=grouped)
    except (sqlite3.Error,OSError):
        return None


def separation(source,now):
    if __package__:
        from .pool_sync import plan
    else:
        from pool_sync import plan
    snapshot=plan(source,now)
    if not snapshot:
        return None
    return {state:sorted(n for n,_,_,s in snapshot['rows'] if s==state)
            for state in ('CLEAN','BEHIND','DIRTY')}


def participation(path, repo, now):
    """Count outcomes by submission cohort. Submitted drafts are not accepted work."""
    if not path:
        return None
    from pathlib import Path
    import sqlite3
    from contextlib import closing
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=.3)) as db:
            rows=db.execute("""SELECT state,count(*) FROM jobs WHERE repo=? AND finished BETWEEN ? AND ?
                AND state IN ('accepted','rejected','submitted') GROUP BY state""",(repo,now-604800,now))
            return dict(rows)
    except (sqlite3.Error,OSError):
        return None


def utilization(runs, now, stale):
    result = {}
    for r in runs:
        item = result.setdefault(r["node"], dict(busy=0, done=0, intake=0))
        end = r["finished"] or now
        if r["phase"] == "resolved" or (not r["finished"] and r["seen"] < now-stale):
            end = r["seen"]
        seconds = max(0, min(now,end)-max(now-86400,r["started"]))
        item["busy"] += seconds
        if r["finished"] and r["status"] == "completed" and r["result"] == "ГОТОВО":
            item["done"] += seconds
        if (r["result"] or "").startswith("Ограничение приёма задач"):
            item["intake"] += seconds
    return result


def performance(runs, events, now, ready):
    """Completed attempts in the rolling day, excluding partial older observations."""
    from statistics import median
    nodes = {}
    stages = {}
    for r in runs:
        if not r['finished'] or not now-86400 < r['finished'] <= now:
            continue
        result = r['result'] or ''
        outcome = ('done' if result == 'ГОТОВО' and r['status'] == 'completed' else
                   'deferred' if result.startswith('Ограничение приёма задач') else
                   'empty' if result == 'ПУСТО' else 'other')
        for bucket, key in ((nodes, r["node"]), (stages, r["stage"])):
            counter = bucket.setdefault(key, Counter())
            counter['attempts'] += 1
            counter[outcome] += 1
            if outcome in ('empty','deferred'):
                counter['wait_seconds'] += max(0,r['finished']-max(now-86400,r['started']))
    stamps = sorted({ts for ts, _ in events if now-7*86400 <= ts <= now}, reverse=True)[:15]
    interval = eta = None
    if len(stamps) >= 3:
        interval = round(median(a-b for a, b in zip(stamps,stamps[1:])))
        if ready and stamps[0]+interval > now:
            eta = stamps[0]+interval
    return dict(nodes=nodes, stages=stages, interval=interval, eta=eta, samples=len(stamps))


def report(db, now, mirror, stale, team_path=None):
    results = []
    for repo, in db.execute("SELECT DISTINCT repo FROM queue"):
        source = mirror if mirror and mirror["repo"] == repo else None
        history = (source or {}).get("merged_main")
        runs = list(db.execute("""SELECT node,stage,started,finished,seen,status,result,phase FROM runs
            WHERE repo=? AND (finished>? OR finished IS NULL) ORDER BY started""", (repo, now-86400)))
        counts = Counter()
        windows = {}
        for hours in (6, 24):
            cursor = now-3600*hours
            busy = 0
            for r in runs:
                end = r["finished"] or now
                if r["phase"] == "resolved" or (not r["finished"] and r["seen"] < now-stale):
                    end = r["seen"]
                busy += max(0, min(now, end)-max(cursor, r["started"]))
                cursor = max(cursor, end)
            windows[str(hours)] = round(100*(1-busy/(3600*hours)))
        for r in runs:
            if not r["finished"]:
                continue
            result = r["result"] or ""
            if result.startswith('Ограничение приёма задач'):
                counts['intake']+=1
            if result.startswith(("Бюджет GitHub API", "shared GitHub budget")):
                counts["budget"] += 1
            elif result.startswith("Нет свежего снимка"):
                counts["snapshot"] += 1
            elif result == "ПУСТО":
                counts["empty"] += 1
            elif result == "НУЖЕН ЧЕЛОВЕК":
                counts["human"] += 1
            elif result == "НЕ СМОГ" or r["status"] == "failed":
                counts["failed"] += 1
            elif result == "ГОТОВО":
                counts["done"] += 1
            counts["total"] += 1
        fresh = source and source["generation"] == source["scanned"]
        complete = history and fresh and history["cutoff"] <= now-86400
        events = history["events"] if history and fresh else []
        outcome = (source or {}).get("delivery") or {}
        if not 0 <= now-outcome.get("at", -2000) <= 1800:
            outcome = {}
        sync=separation(source,now)
        stalled=bool(sync and (sync['CLEAN'] or sync['BEHIND']) and history
                     and history["cutoff"]<=now-10800 and not any(at>now-10800 for at,_ in history['events']))
        results.append(dict(repo=repo, delivery=outcome, gates=bottlenecks(source) if fresh else None, idle=windows, counts=dict(counts),
                            external=external(team_path,repo,now), sync=sync, stalled=stalled,
                            participation=participation(team_path,repo,now), utilization=utilization(runs,now,stale),
                            performance=performance(runs, events, now, candidates(source, now)),
                            merged=sum(at > now-86400 for at, _ in events) if complete else None,
                            latest=events[0] if events and events[0][0] >= history["cutoff"] else None,
                            ready=[n for n, _ in candidates(source, now)],
                            captured=source["captured"] if source else None))
    return results


def excluded(rules, repo, node):
    return {int(n) for n, names in rules.get(repo, {}).items() if node not in names}


def load_routes(path):
    if not path.exists():
        return {}
    routes = json.loads(path.read_text(encoding="utf8"))
    for items in routes.values():
        for n, names in items.items():
            if (not n.isdecimal() or int(n) <= 0 or not isinstance(names, list)
                    or not all(isinstance(name, str) and name for name in names)):
                raise ValueError("invalid FIX route")
    return routes
