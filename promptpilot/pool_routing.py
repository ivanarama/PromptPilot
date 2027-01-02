"""Optional scheduler preferences. Hints only narrow a worker's live election."""
from datetime import datetime
import hashlib
import json
import re

SCHEMA = """
CREATE TABLE IF NOT EXISTS integration_offers(
 run INTEGER PRIMARY KEY, expires INTEGER NOT NULL, targets TEXT NOT NULL, notified INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS paired_reviews(
 run INTEGER PRIMARY KEY, owner INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS companion_wake(
 repo TEXT PRIMARY KEY, owner INTEGER NOT NULL, node TEXT NOT NULL, sent INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fix_evidence(
 run INTEGER PRIMARY KEY, ci TEXT, cleared INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS fix_issue_wait(
 run INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS fix_repeat(
 run INTEGER PRIMARY KEY, previous INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS intake_signature(
 repo TEXT, node TEXT, stage TEXT, run INTEGER, signature TEXT,
 PRIMARY KEY(repo,node,stage));
CREATE TABLE IF NOT EXISTS dispatch_wait(
 repo TEXT, stage TEXT, preferred TEXT, started INTEGER, notified INTEGER,
 PRIMARY KEY(repo,stage));
CREATE TABLE IF NOT EXISTS dispatch_denied(
 run INTEGER PRIMARY KEY, numbers TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dispatch_feedback(
 repo TEXT, node TEXT, stage TEXT, reason TEXT, at INTEGER, skips INTEGER,
 PRIMARY KEY(repo,node,stage));
"""


def load(path, stages):
    policies = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(policies, dict):
        raise ValueError("invalid dispatch policies")
    for repo, rule in policies.items():
        if (not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", repo)
                or not isinstance(rule, dict) or set(rule) - {
                    "defer_human_issues", "human_issue_wait_seconds", "triage_quiet_seconds"
                } != {"order", "max_parallel", "adaptive"}
                or type(rule.get("triage_quiet_seconds", 0)) is not int
                or not 0 <= rule.get("triage_quiet_seconds", 0) <= 21600
                or type(rule.get("human_issue_wait_seconds", 14400)) is not int
                or not 14400 <= rule.get("human_issue_wait_seconds", 14400) <= 86400
                or ("human_issue_wait_seconds" in rule and not rule.get("defer_human_issues"))
                or type(rule.get("defer_human_issues", False)) is not bool
                or type(rule["max_parallel"]) is not int or not 1 <= rule["max_parallel"] <= 3
                or type(rule["adaptive"]) is not bool or not isinstance(rule["order"], dict)
                or not set(rule["order"]) <= set(stages)):
            raise ValueError("invalid dispatch policy")
        for names in rule["order"].values():
            if (not isinstance(names, list) or not names or
                    any(not isinstance(n, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", n)
                        for n in names) or len(names) != len(set(names))):
                raise ValueError("invalid dispatch order")
    return policies


def capacity_hint(db, node, stage, mirror, now, requested, peers):
    # Only the local gate interprets a hint. No relaxation on stale/partial data,
    # recovery, or when another FIX/PLAN could consume the same spare slot.
    if (type(requested) is not int or not 1 <= requested <= 2 or stage not in ("plan", "fix")
            or not fresh(mirror, now) or mirror.get("changed") or mirror.get("repo") != node["repo"]
            or any(p["stage"] in ("plan", "fix") for p in peers)):
        return None
    report = snapshot(db, node["name"], now)
    block = report.get("stages", {}).get(stage)
    review = report.get("stages", {}).get("review", {})
    ids = {v[0] for v in review.get("items", [])}
    if (not block or not block["limit"] or block["flags"]
            or limit(block, mirror, now) != block["limit"]):
        return None
    dirty = conflicts(mirror, now)
    if now-report["captured"] >= 900:
        # A worker may spend a full refresh interval waiting for its turn.
        # Keep only its configured cap. Rebuild candidates from the fresh App
        # mirror, never from the old activity count, items or another node.
        # The worker independently requires a complete non-stale local scan
        # and an exact (number, HEAD) match before increasing its threshold.
        ids = {n for n in dirty if (row := target(mirror, node["repo"], n, now))
               and row.get("labels") == [] and not row.get("review")}
        active = None
    else:
        active = block["active"]
        if len(ids) != active or active < block["limit"] or active >= block["limit"] + requested:
            return None
    pairs = []
    for n in sorted(ids & dirty):
        row = target(mirror, node["repo"], n, now)
        if row and re.fullmatch("[a-f0-9]{40}", row.get("head") or ""):
            pairs.append([n, row["head"]])
    if not pairs or (active is not None and active >= block["limit"] + min(requested, len(pairs))):
        return None
    return dict(repo=node["repo"], at=mirror["captured"], dirty=pairs[:requested])


def confirm_capacity(db, run, data, rule, mirror, now, stale):
    """Re-evaluate a still-unbound attempt against only its own live intake."""
    repo, stage = run["repo"], run["stage"]
    check = data.get("intake_check")
    if (not rule or not rule["adaptive"] or stage not in ("fix", "plan")
            or run["number"] is not None or not run["attempt"] or data.get("attempt") != run["attempt"]
            or run["seen"] < now-stale or run["phase"] != ("selecting" if stage == "fix" else "running")
            or not isinstance(check, dict) or not fresh(mirror, now)
            or mirror.get("changed") or mirror.get("repo") != repo):
        return None
    cap, slots, ids = (check.get(k) for k in ("limit", "slots", "active"))
    if (type(cap) is not int or type(slots) is not int or not 1 <= slots <= 2
            or not isinstance(ids, list) or len(ids) > 64 or not 1 <= cap <= len(ids) < cap + slots
            or any(type(n) is not int or not 0 < n < 2**63 for n in ids) or len(set(ids)) != len(ids)
            or limit({"limit": cap}, mirror, now) != cap):
        return None
    if (db.execute("SELECT 1 FROM fix_recovery WHERE repo=?", (repo,)).fetchone()
            or db.execute("SELECT 1 FROM node_pauses WHERE name=?", (run["node"],)).fetchone()
            or not db.execute("SELECT 1 FROM queue WHERE repo=? AND stage=? AND enabled",
                              (repo, stage)).fetchone()
            or db.execute("""SELECT 1 FROM runs WHERE repo=? AND id<>? AND finished IS NULL
                             AND stage IN ('plan','fix')""", (repo, run["id"])).fetchone()):
        return None
    # The old report can block the request, never supply missing PRs or heads.
    block = snapshot(db, run["node"], now).get("stages", {}).get(stage)
    if block and (block["flags"] or cap != block["limit"]):
        return None
    pairs = []
    for n in sorted(set(ids) & conflicts(mirror, now)):
        row = target(mirror, repo, n, now)
        if (row and row.get("labels") == [] and not row.get("review")
                and re.fullmatch("[a-f0-9]{40}", row.get("head") or "")):
            pairs.append([n, row["head"]])
    if len(ids) < cap + min(slots, len(pairs)):
        return dict(repo=repo, at=mirror["captured"], dirty=pairs[:slots])
    return None


def pin_sync(db, run, data, rule, mirror, now, stale):
    """Narrow a running exclusive MERGE to its one signed base update. Never rebind."""
    pair = data.get("sync_target")
    if (not rule or not rule["adaptive"] or rule["max_parallel"] < 2 or run["stage"] != "merge"
            or run["phase"] != "running" or run["exact"] or run["number"] is not None
            or run["seen"] < now-stale or data.get("attempt") != run["attempt"]
            or not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int or pair[0] <= 0
            or not isinstance(pair[1], str) or not re.fullmatch("[a-f0-9]{40}", pair[1])):
        return False
    n, sha = pair
    repo = run["repo"]
    row = target(mirror, repo, n, now)
    if (not row or mirror.get("changed") or not row.get("pr") or row.get("draft") is not False
            or row.get("head") != sha or row.get("ci") != "SUCCESS" or row.get("merge_state") != "BEHIND"
            or set(row.get("labels", ())) - {"queue:p0", "queue:p1", "queue:p2", "queue:auto:p0",
                    "queue:auto:p1", "queue:auto:p2"} != {"ship", "reviewed"}
            or db.execute("SELECT 1 FROM runs WHERE repo=? AND id<>? AND finished IS NULL",
                          (repo, run["id"])).fetchone()
            or db.execute("SELECT 1 FROM fix_recovery WHERE repo=?", (repo,)).fetchone()):
        return False
    db.execute("UPDATE runs SET exact=1,number=?,revision=? WHERE id=?", (n, sha, run["id"]))
    return True


def retry_worker(db, repo, stage, order, now):
    if stage != "merge" or len(order) < 2:
        return order
    last = db.execute("""SELECT node,finished,result,status FROM runs WHERE repo=? AND stage='merge'
        AND finished IS NOT NULL AND (status='failed' OR result IN ('ГОТОВО','НЕ СМОГ'))
        ORDER BY id DESC LIMIT 1""", (repo,)).fetchone()
    if (last and last[0] in order and 0 <= now-last[1] < 3600
            and (last[2] == "НЕ СМОГ" or last[3] == "failed")):
        return [n for n in order if n != last[0]] + [last[0]]
    return order


def handoff(db, repo, stage, name, rule, now, ttl, in_hours):
    """Prefer idle nodes for one heartbeat window. Never extend a failed handoff."""
    order = retry_worker(db, repo, stage, rule["order"].get(stage, []), now)
    if stage == "review" and len(order) >= 2:
        # Only a finished, bound REVIEW can affect the next election. For a
        # normal review, require the worker's explicit execution timeout.
        last = db.execute("""SELECT r.node,r.status,r.result,r.finished,b.run FROM runs r
            LEFT JOIN bound_integration b ON b.run=r.id WHERE r.repo=? AND r.stage='review'
            AND r.number IS NOT NULL ORDER BY r.id DESC LIMIT 1""", (repo,)).fetchone()
        if last and last[0] == order[0] and last[3] and 0 <= now-last[3] < 3600:
            _, status, result, _, integration = last
            timeout = status == "failed" and result == "Истекло время выполнения"
            failed_integration = integration and (
                status == "failed" or (status == "completed" and result == "НЕ СМОГ"))
            if timeout or failed_integration:
                order = [order[1], order[0], *order[2:]]
    if not order or name == order[0]:
        return
    prior = db.execute("SELECT started FROM dispatch_wait WHERE repo=? AND stage=?", (repo, stage)).fetchone()
    if prior and now-prior[0] >= ttl:
        return
    ready = {r[0] for r in db.execute("""
        SELECT n.name FROM nodes n JOIN availability a USING(name)
        WHERE n.repo=? AND n.state='online' AND n.seen>=?
          AND instr(','||n.stages||',', ','||?||',')>0
          AND instr(','||a.available||',', ','||?||',')>0
          AND NOT EXISTS (SELECT 1 FROM node_pauses p WHERE p.name=n.name)
          AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.node=n.name AND r.finished IS NULL)
          AND NOT EXISTS (SELECT 1 FROM quota_retry t WHERE t.name=n.name AND t.stage=? AND t.retry>?)
          AND NOT EXISTS (SELECT 1 FROM fix_scan_wait w WHERE w.name=n.name AND ?='fix' AND w.expires>?)
        """, (repo, now-ttl, stage, stage, stage, now, stage, now))}
    for candidate in order:
        if candidate == name:
            break
        if candidate in ready and in_hours(candidate):
            db.execute("""INSERT INTO dispatch_wait VALUES(?,?,?,?,0)
                ON CONFLICT(repo,stage) DO UPDATE SET preferred=excluded.preferred, notified=0
                WHERE preferred<>excluded.preferred""", (repo, stage, candidate, now))
            return "preferred worker available"


def fresh(mirror, now):
    return bool(mirror and mirror.get("mode") == "app" and not mirror.get("failure")
                and 0 <= now-mirror.get("captured", 0) < 900
                and mirror.get("scanned") == mirror.get("generation"))


def target(mirror, repo, number, now):
    if (not fresh(mirror, now) or mirror.get("repo") != repo
            or number in mirror.get("changed", [])):
        return {}
    row = mirror.get("rows", {}).get(str(number), {})
    return row if row.get("number") == number else {}


def offer_reviews(db, run, number, data, now):
    """Retain the signed integration worker's bounded list for this run only."""
    choices = data.get("review_choices")
    expires = data.get("review_until")
    if (not isinstance(choices, list) or not 1 <= len(choices) <= 32
            or type(expires) is not int or not now < expires <= now + 7260):
        return
    seen = {number}
    for pair in choices:
        if (not isinstance(pair, list) or len(pair) != 2
                or type(pair[0]) is not int or not 0 < pair[0] < 2**63 or pair[0] in seen
                or not isinstance(pair[1], str) or not re.fullmatch("[0-9a-f]{40}", pair[1])):
            return
        seen.add(pair[0])
    db.execute("INSERT INTO integration_offers(run,expires,targets) VALUES(?,?,?)",
               (run, expires, json.dumps(choices)))


def companion(db, repo, owner, mirror, now, stale, excluded):
    """Narrow the owner's offer. A second, fresh checker election is still required."""
    row = db.execute("""SELECT r.number,r.revision,o.targets FROM runs r
        JOIN bound_integration b ON b.run=r.id JOIN integration_offers o ON o.run=r.id
        WHERE r.repo=? AND r.id=? AND r.stage='review' AND r.phase='running'
        AND r.exact AND r.finished IS NULL AND r.seen>=? AND o.expires>?""",
        (repo, owner, now-stale, now)).fetchone()
    if not row:
        return None
    number, head, choices = row
    def current(n, sha):
        item = target(mirror, repo, n, now)
        return (item.get("pr") is True and item.get("head") == sha and item.get("draft") is False
                and isinstance(item.get("labels"), list)
                and not set(item["labels"]) & {"hold", "manual", "needs-decision", "changes-requested"})
    if not current(number, head):
        return None
    candidates = [[n, sha] for n, sha in json.loads(choices)
                  if n not in excluded and current(n, sha)]
    if candidates:
        return {"owner": [number, head], "targets": candidates}


def quiet_triage(db, repo, mirror, now, seconds):
    """Bound scheduling only. Never decide a route, consume a request or renew the timer."""
    if (not seconds or not isinstance(mirror, dict) or mirror.get("repo") != repo
            or any(type(mirror.get(k)) is not int or mirror[k] <= 0
                   for k in ("captured", "last_event", "scanned", "generation"))
            or not fresh(mirror, now) or mirror.get("changed") != []
            or mirror["last_event"] > mirror["captured"]
            or not isinstance(mirror.get("rows"), dict)):
        return False
    last = db.execute("""SELECT started,finished,status,result,phase FROM runs
        WHERE repo=? AND stage='triage' ORDER BY id DESC LIMIT 1""", (repo,)).fetchone()
    if not last:
        return False
    started, finished, status, result, phase = last
    if (phase != "done" or status != "completed" or result != "ПУСТО"
            or not started or not finished or not started < finished < mirror["captured"]
            or now - finished >= seconds or db.execute(
                "SELECT 1 FROM requests WHERE repo=? AND stage='triage'", (repo,)).fetchone()):
        return False
    # An interrupted route can be hidden behind an exclusion label. Require the
    # previous full scan and no updated issue, including excluded ones.
    issues = 0
    for key, row in mirror["rows"].items():
        if (not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] <= 0
                or str(row["number"]) != key or type(row.get("pr")) is not bool):
            return False
        if row["pr"]:
            continue
        labels = row.get("labels")
        if (not isinstance(labels, list) or not all(isinstance(s, str) for s in labels)
                or not set(labels) & {"needs-decision", "approved", "ready-fix", "in-work", "hold", "manual"}
                or type(row.get("comments")) is not int or row["comments"] < 0):
            return False
        try:
            stamp = datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))
            if stamp.tzinfo is None or not 0 < stamp.timestamp() < started:
                return False
        except (AttributeError, KeyError, ValueError, OverflowError, OSError, TypeError):
            return False
        issues += 1
    return issues > 0


def unchanged_fix_issue(row, started):
    """Require a positively identified, eligible issue unchanged since before selection."""
    labels = row.get("labels")
    if row.get("pr") is not False or not isinstance(labels, list) or not all(
            isinstance(label, str) for label in labels):
        return False
    flags = set(labels)
    if (not flags & {"approved", "ready-fix"}
            or flags & {"hold", "manual", "needs-decision", "plan-needed", "plan-in-review"}):
        return False
    try:
        updated = datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))
        return updated.tzinfo is not None and 0 < updated.timestamp() < started
    except (AttributeError, KeyError, ValueError, OverflowError, OSError):
        return False


def changed_target(row, revision, finished, now, previous_ci):
    # Only withdraw the scheduling penalty. The skill still validates the decision and HEAD.
    labels = set(row.get("labels", []))
    if labels & {"hold", "manual", "needs-decision"}:
        return False
    if row.get("pr") is True:
        head = row.get("head") or ""
        return bool(re.fullmatch("[0-9a-f]{40}", head) and (
            head != revision or (previous_ci in ("PENDING", "FAILURE", "ERROR", "EXPECTED")
                                 and row.get("ci") == "SUCCESS")))
    if row.get("pr") is False and labels & {"approved", "ready-fix"}:
        try:
            updated = datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))
            return updated.tzinfo is not None and finished < updated.timestamp() <= now
        except (KeyError, ValueError, AttributeError):
            pass
    return False


def repeated_issue(db, node, attempts, mirror, now):
    """Confirm two matching, worker-reported automatic stops across an issue decision."""
    if not isinstance(attempts, list) or len(attempts) != 2 or not all(
            isinstance(a, str) and 0 < len(a) < 120 for a in attempts):
        return None
    repo = node["repo"]
    rows = db.execute("""SELECT id,attempt,number,revision,result,started,finished FROM runs
        WHERE repo=? AND node=? AND stage='fix' AND exact=1 AND number IS NOT NULL
        AND finished>? AND phase='done' AND status='completed' ORDER BY id DESC LIMIT 2""",
        (repo, node["name"], now-86400)).fetchall()
    if len(rows) != 2:
        return None
    last, prev = rows
    if (attempts != [prev["attempt"], last["attempt"]] or attempts[0] == attempts[1]
            or prev["number"] != last["number"] or last["finished"] + 14400 <= now
            or last["result"] != "НУЖЕН ЧЕЛОВЕК" or prev["result"] != last["result"]
            or db.execute("""SELECT 1 FROM runs WHERE repo=? AND number=? AND stage='fix'
                AND id>? AND id<>?""", (repo,last["number"],prev["id"],last["id"])).fetchone()
            or db.execute("SELECT 1 FROM fix_recovery WHERE repo=? AND number=?",
                          (repo,last["number"])).fetchone()):
        return None
    if last["revision"] != prev["revision"]:
        row = target(mirror, repo, last["number"], now)
        if (row.get("pr") is not False or "approved" not in row.get("labels", [])
                or set(row["labels"]) & {"manual", "hold", "needs-decision", "plan-needed", "plan-in-review"}):
            return None
        try:
            updated = datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))
            if not updated.tzinfo or not prev["finished"] < updated.timestamp() < last["started"]:
                return None
        except (AttributeError, TypeError, ValueError, KeyError, OverflowError):
            return None
        db.execute("DELETE FROM fix_repeat WHERE run IN (SELECT id FROM runs WHERE finished<=?)", (now-14400,))
        db.execute("INSERT OR IGNORE INTO fix_repeat VALUES(?,?)", (last["id"],prev["id"]))
    return last["id"]


def intake_key(mirror, repo, now, excluded, relief=False):
    if not fresh(mirror, now) or mirror.get("repo") != repo or mirror.get("changed"):
        return None
    # CI events on unrelated PRs cannot create room under a work-in-progress cap.
    data = []
    for key, item in mirror.get("rows", {}).items():
        labels = sorted(item.get("labels", []))
        if item.get("pr"):
            data.append((key, labels, item.get("draft"), item.get("review"),
                         item.get("head") if "changes-requested" in labels or item.get("merge_state") == "DIRTY" else None))
        elif set(labels) & {"approved", "ready-fix", "queue:p0", "ready-plan"}:
            data.append((key, labels, item.get("updated")))
    return hashlib.sha256(json.dumps([sorted(data), sorted(excluded), bool(relief)]).encode()).hexdigest()


def waiting_review(db, repo, now, ttl):
    """One bounded handoff after the MERGE preflight identifies its prerequisite."""
    row = db.execute("""SELECT stage,result,finished FROM runs WHERE repo=? AND stage IN ('merge','review')
                        ORDER BY id DESC LIMIT 1""", (repo,)).fetchone()
    if not row or row[0] != "merge" or row[1] != "MERGE ждёт интеграционного REVIEW" or not row[2]:
        return False
    if not 0 <= now-row[2] < 1200:
        return False
    return _reviewer_available(db, repo, now, ttl)


def queued_review_due(db, repo, stage, now, ttl):
    """Give a due review one heartbeat window when a whole-repo job releases the pool."""
    if stage not in ("triage", "plan", "tail", "fix"):
        return False
    row = db.execute("""SELECT r.queued, q.due, r.notified_until,
            (SELECT MAX(finished) FROM runs WHERE repo=r.repo AND finished>=r.queued)
        FROM requests r JOIN queue q USING(repo,stage)
        WHERE r.repo=? AND r.stage='review' AND q.enabled AND q.due<=?
        AND NOT EXISTS (SELECT 1 FROM requests older WHERE older.repo=r.repo
                        AND older.stage=? AND older.queued<=r.queued)""", (repo, now, stage)).fetchone()
    if not row:
        return False
    queued, due, notified_until, released = row
    deadline = notified_until or max(queued, due, released or 0) + ttl
    return now < deadline and _reviewer_available(db, repo, now, ttl)


def _reviewer_available(db, repo, now, ttl):
    return bool(db.execute("""SELECT 1 FROM nodes n JOIN availability a USING(name)
        JOIN queue q ON q.repo=n.repo AND q.stage='review' AND q.enabled AND q.due<=?
        WHERE n.repo=? AND n.state='online' AND n.seen>=?
        AND instr(','||n.stages||',', ',review,')>0 AND instr(','||a.available||',', ',review,')>0
        AND NOT EXISTS (SELECT 1 FROM node_pauses p WHERE p.name=n.name)
        AND NOT EXISTS (SELECT 1 FROM quota_retry t WHERE t.name=n.name AND t.stage='review' AND t.retry>?)
        AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.node=n.name AND r.finished IS NULL)""",
        (now+ttl, repo, now-ttl, now)).fetchone())


def limit(block, mirror, now):
    """Reduce only new intake while arrivals outpace delivery. Never raise a local cap."""
    hard = block["limit"]
    d = (mirror or {}).get("delivery") or {}
    if (not 0 <= now-d.get("at", 0) < 3600
            or not all(type(d.get(k)) is int and d[k] >= 0 for k in ("prs_in", "merged"))
            or d["prs_in"] <= d["merged"]):
        return hard
    return min(hard, max(4, 2*d["merged"]+2))


def snapshot(db, name, now):
    row = db.execute("SELECT report FROM intake WHERE name=? AND captured BETWEEN ? AND ?",
                     (name, now-1800, now)).fetchone()
    return json.loads(row[0]) if row else {}


def conflicts(mirror, now):
    if not fresh(mirror, now):
        return None
    return {r["number"] for r in mirror["rows"].values() if r["pr"] and r.get("head")
            and r.get("merge_state") == "DIRTY" and r.get("draft") is False
            and not set(r["labels"]) & {"manual", "hold", "needs-decision", "changes-requested"}}


def _prefer_green_review(block, mirror, excluded):
    """After a stalled scan, yield within the same priority only. No grant of ownership."""
    clean = set()
    behind = {}
    for number, priority, *_ in block["items"]:
        row = mirror["rows"].get(str(number))
        if (number in excluded or not row or row.get("number") != number or not row.get("pr")
                or not row.get("head") or row.get("draft") is not False or row.get("labels") != []
                or row.get("review") or row.get("ci") != "SUCCESS"):
            continue
        if row.get("merge_state") == "CLEAN":
            clean.add(priority)
        elif row.get("merge_state") == "BEHIND":
            behind[number] = priority
    return {number for number, priority in behind.items() if priority in clean}


def select(db, node, stage, now, peers, excluded, mirror, adaptive, requested, *, relief=False):
    """Use the node's own pass masks. Bit 1 is current, bit 2 is at the WIP cap."""
    repo = node["repo"]
    denied = set()
    last = db.execute("""SELECT result,started,finished,number FROM runs
        WHERE repo=? AND stage=? AND finished IS NOT NULL ORDER BY id DESC LIMIT 1""",
                      (repo, stage)).fetchone()
    result = (last["result"] or "") if last else ""
    if (peers and stage == "review" and last and not last["number"]
            and result.startswith("Координатор не подтвердил запуск")
            and any(p["started"] <= last["started"] for p in peers)
            and now-last["finished"] < 1200
            and ((mirror or {}).get("last_event", 0) <= last["finished"]
                 or any(p["stage"] == "review" and p["started"] <= last["started"] for p in peers))):
        return "review needs sole ownership", denied
    if not fresh(mirror, now):
        return None, denied
    report = snapshot(db, node["name"], now)
    block = report.get("stages", {}).get(stage)
    if stage == "review":
        dirty = conflicts(mirror, now)
        ids = {n for n, *_ in block["items"]} if block else set()
        # A lone conflict must still reach the canonical integration procedure.
        if any(n not in dirty | excluded and mirror["rows"].get(str(n), {}).get("merge_state")
               in ("CLEAN", "BEHIND") for n in ids):
            denied.update(ids & dirty)
        if (block and result == "ПУСТО" and not last["number"] and 0 <= now-last["finished"] < 1800
                and not db.execute("""SELECT 1 FROM (SELECT result FROM runs WHERE repo=? AND stage=?
                    AND finished IS NOT NULL ORDER BY id DESC LIMIT 1 OFFSET 1) WHERE result=?""",
                                   (repo, stage, result)).fetchone()):
            # A second empty scan restores ordinary order, even with a steady inflow of clean PRs.
            denied.update(_prefer_green_review(block, mirror, excluded))
    if block and stage in ("plan", "fix") and not block["flags"] & 3 and block["limit"]:
        full = block["active"] >= (limit(block, mirror, now) if adaptive else block["limit"])
        mask = 2 if full else 1
        eligible = {abs(n) for n, _, flags, _ in block["items"] if flags & mask}
        if stage == "fix" and adaptive and not requested:
            # Prefer a live correction over opening yet another PR. Never suppress a
            # higher-priority issue, and restore normal order after a missed election.
            rework = [p for n, p, flags, _ in block["items"]
                      if n > 0 and n not in excluded and flags & mask
                      and "changes-requested" in mirror["rows"].get(str(n), {}).get("labels", [])]
            if rework and (not last or last["number"] or now-last["finished"] >= 1200):
                denied.update(-n for n, p, _, _ in block["items"] if n < 0 and p >= min(rework))
        if full and not relief and stage == "fix":
            denied.update(-n for n, _, flags, _ in block["items"] if n < 0 and not flags & mask)
        if full and adaptive and not requested and not eligible - excluded:
            key = intake_key(mirror, repo, now, excluded, relief)
            if key and db.execute("""SELECT 1 FROM intake_signature s JOIN runs r ON r.id=s.run
                    WHERE s.repo=? AND s.node=? AND s.stage=? AND s.signature=?
                    AND r.finished BETWEEN ? AND ? AND r.number IS NULL
                    AND (r.result LIKE 'Ограничение приёма задач%' OR r.result='ПУСТО')
                    AND NOT EXISTS(SELECT 1 FROM runs newer WHERE newer.repo=s.repo
                                   AND newer.stage=s.stage AND newer.id>s.run AND (newer.number IS NOT NULL OR newer.result='ГОТОВО'))""",
                    (repo, node["name"], stage, key, now-1800, now)).fetchone():
                return "intake at capacity", denied
        # A changed input, an explicit wake, or expiry always gets a fresh scan.
        if (not relief and not requested and block["items"] and not eligible - excluded
                and mirror["last_event"] <= report["captured"] and now-report["captured"] < 900):
            return "intake at capacity" if full else "no eligible targets", denied
    if (not relief and not requested and last and not last["number"] and now-last["finished"] < 1200
            and mirror["last_event"] <= last["finished"] and report.get("captured", 0) <= last["finished"]
            and (result == "ПУСТО" or result.startswith("Ограничение приёма задач"))
            and (stage != "fix" or (block and not any(
                f & 1 and abs(n) not in excluded for n, _, f, _ in block["items"])))):
        return "recent empty queue", denied
    return None, denied


def defer(db, repo, name, stage, reason, now):
    db.execute("""INSERT INTO dispatch_feedback VALUES(?,?,?,?,?,1)
        ON CONFLICT(repo,node,stage) DO UPDATE SET reason=excluded.reason,at=excluded.at,skips=skips+1""",
               (repo, name, stage, reason, now))
    return {"wait": reason}


def describe(db, repo, now, policy, mirror):
    dirty = conflicts(mirror, now)
    caps = {}
    for name, in db.execute("SELECT name FROM nodes WHERE repo=?", (repo,)):
        block = snapshot(db, name, now).get("stages", {}).get("fix")
        if block and block["limit"]:
            caps[name] = [block["active"], limit(block, mirror, now) if policy["adaptive"] else block["limit"]]
    return dict(policy, caps=caps, conflicts=sorted(dirty) if dirty is not None else None,
                deferred=[dict(r) for r in db.execute("""SELECT node,stage,reason,at,skips FROM dispatch_feedback
                    WHERE repo=? AND at>? ORDER BY at DESC""", (repo, now-1800))])
