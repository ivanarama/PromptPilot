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


def report(db, now, mirror, stale):
    results = []
    for repo, in db.execute("SELECT DISTINCT repo FROM queue"):
        source = mirror if mirror and mirror["repo"] == repo else None
        history = (source or {}).get("merged_main")
        runs = list(db.execute("""SELECT started,finished,seen,status,result,phase FROM runs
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
        results.append(dict(repo=repo, idle=windows, counts=dict(counts),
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
