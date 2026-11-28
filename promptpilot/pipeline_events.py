"""Durable GitHub hints. Events never confer source, review or merge authority.

The public receiver has no GitHub credentials and cannot reach the worker.
The worker pulls signed, minimal hints over HTTPS and applies a durable outbox.
Canonical admission and periodic reconciliation remain required.
"""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


EVENTS = {"ping", "pull_request", "pull_request_review", "issue_comment", "issues",
          "check_run", "check_suite", "workflow_run", "workflow_job", "push", "release"}
MAX_BODY = 2_000_000
HINT_KEYS = {"repository", "repository_id", "event", "action", "number", "head"}
MAX_ID = 2**63 - 1
MAX_LINKED_PRS = 32


def _number(value):
    return type(value) is int and 0 < value <= MAX_ID


def _sha(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{40}", value)) and value != "0" * 40


def _object(value):
    return value if isinstance(value, dict) else {}


def _pr_time(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", value):
        return 0
    try:
        return max(0, int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()))
    except (ValueError, OSError, OverflowError):
        return 0


def _valid_merge(hint):
    signal = hint.get("merge")
    if signal is None:
        return True
    if not isinstance(signal, dict):
        return False
    kind = signal.get("kind")
    if kind == "ignore":
        return set(signal) == {"kind"}
    if kind == "base":
        return hint["event"] == "push" and set(signal) == {"kind"}
    if kind == "pr":
        return (hint["event"] in ("pull_request", "pull_request_review") and _number(hint["number"])
                and set(signal) == {"kind", "active", "ship_change", "updated_at"}
                and type(signal["active"]) is bool and type(signal["ship_change"]) is bool
                and type(signal["updated_at"]) is int and 0 <= signal["updated_at"] <= MAX_ID)
    if kind == "check" and set(signal) == {"kind", "heads", "prs"}:
        heads, prs = signal["heads"], signal["prs"]
        return (hint["event"] in ("workflow_run", "workflow_job", "check_run", "check_suite", "push")
                and isinstance(heads, list) and len(heads) <= 2 and all(_sha(v) for v in heads)
                and isinstance(prs, list) and len(prs) <= MAX_LINKED_PRS and all(
                    isinstance(p, list) and len(p) == 2 and _number(p[0]) and (p[1] == "" or _sha(p[1])) for p in prs))
    return False


def _merge_signal(event, payload, repo):
    pr = _object(payload.get("pull_request"))
    if event in ("pull_request", "pull_request_review"):
        labels = pr.get("labels")
        if (not _number(pr.get("number")) or not isinstance(labels, list)
                or not all(isinstance(_object(label).get("name"), str) for label in labels)
                or pr.get("state") not in ("open", "closed")
                or _object(_object(pr.get("base")).get("repo")).get("id") != repo):
            return None
        shipped = any(label["name"].casefold() == "ship" for label in labels)
        label = _object(payload.get("label")).get("name")
        ship_change = (event == "pull_request" and (
            (payload.get("action") in ("labeled", "unlabeled") and isinstance(label, str)
             and label.casefold() == "ship") or (shipped and pr["state"] == "closed")))
        return dict(kind="pr", active=pr["state"] == "open" and shipped,
                    updated_at=_pr_time(pr.get("updated_at")), ship_change=ship_change)
    if event == "push":
        ref = payload.get("ref")
        default = _object(payload.get("repository")).get("default_branch")
        if not isinstance(ref, str):
            return None
        if not ref.startswith("refs/heads/"):
            return {"kind": "ignore"}
        if isinstance(default, str) and ref == "refs/heads/" + default:
            return {"kind": "base"}
        heads = [payload.get("after"), payload.get("before")]
        return dict(kind="check", heads=[s for s in heads if _sha(s)], prs=[])
    if event not in ("workflow_run", "workflow_job", "check_suite", "check_run"):
        return {"kind": "ignore"}
    check = _object(payload.get(event))
    associated = check.get("pull_requests", [])
    if not isinstance(associated, list) or len(associated) > MAX_LINKED_PRS:
        return None
    pairs = set()
    foreign = 0
    for link in associated:
        number = _object(link).get("number")
        base = _object(_object(_object(link).get("base")).get("repo")).get("id")
        if _number(base) and base != repo:
            foreign += 1
        if not _number(number) or base != repo:
            continue
        head = _object(link.get("head")).get("sha")
        pairs.add((number, head if _sha(head) else ""))
    if associated and foreign == len(associated):
        return {"kind": "ignore"}
    head = check.get("head_sha")
    return dict(kind="check", heads=[head] if _sha(head) else [], prs=[list(pair) for pair in sorted(pairs)])


@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
              seq INTEGER PRIMARY KEY AUTOINCREMENT, delivery TEXT UNIQUE NOT NULL,
              digest TEXT NOT NULL, body TEXT NOT NULL, received REAL NOT NULL,
              invalidated INTEGER NOT NULL DEFAULT 0, applied INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS applied_event_time ON events(received) WHERE applied=1;
            CREATE INDEX IF NOT EXISTS pending_event_batch ON events(invalidated DESC,seq) WHERE applied=0;
            CREATE TABLE IF NOT EXISTS wakes (
              delivery TEXT NOT NULL, series INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(delivery,series));
            CREATE TABLE IF NOT EXISTS upgraded_events (delivery TEXT PRIMARY KEY, digest TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS expire_upgraded_hint AFTER DELETE ON events
              BEGIN DELETE FROM upgraded_events WHERE delivery=OLD.delivery; END;
            CREATE TABLE IF NOT EXISTS workflow_progress (
              delivery TEXT PRIMARY KEY,
              run_key TEXT);
            CREATE INDEX IF NOT EXISTS workflow_progress_run ON workflow_progress(run_key);
            CREATE TABLE IF NOT EXISTS ship_index_seed (
              repository_id INTEGER PRIMARY KEY, observed_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS ship_prs (
              repository_id INTEGER NOT NULL, number INTEGER NOT NULL, updated_at INTEGER NOT NULL,
              active INTEGER NOT NULL, head TEXT NOT NULL, PRIMARY KEY(repository_id,number));
            CREATE TABLE IF NOT EXISTS ship_head_aliases (
              repository_id INTEGER NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL,
              PRIMARY KEY(repository_id,number,head));
            CREATE INDEX IF NOT EXISTS active_ship_heads ON ship_prs(repository_id,head) WHERE active=1;
            CREATE TRIGGER IF NOT EXISTS expire_workflow_progress AFTER DELETE ON events
              BEGIN DELETE FROM workflow_progress WHERE delivery=OLD.delivery; END;
        """)
        with db:
            yield db
    finally:
        db.close()


def validate_hint(hint):
    if (not isinstance(hint, dict) or set(hint) not in (HINT_KEYS, HINT_KEYS | {"merge"})
            or not isinstance(hint["repository"], str)
            or not _number(hint["repository_id"]) or not isinstance(hint["event"], str)
            or hint["event"] not in EVENTS or not isinstance(hint["action"], str)
            or len(hint["action"]) > 80 or type(hint["number"]) is not int or not 0 <= hint["number"] <= MAX_ID
            or not isinstance(hint["head"], str)
            or (hint["head"] and not re.fullmatch(r"[0-9a-f]{40}", hint["head"])) or not _valid_merge(hint)):
        raise ValueError("invalid event hint")
    return hint


def _signed_delivery(raw, headers, config):
    delivery = headers.get("X-GitHub-Delivery", "")
    event = headers.get("X-GitHub-Event", "")
    signature = "sha256=" + hmac.new(config["webhook_secret"].encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, headers.get("X-Hub-Signature-256", "")):
        raise PermissionError("invalid signature")
    if (len(raw) > MAX_BODY or not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", delivery)
            or event not in EVENTS):
        raise ValueError("invalid delivery")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("invalid payload")
    repository = _object(payload.get("repository"))
    if (repository.get("full_name") != config["repository"]
            or repository.get("id") != config["repository_id"]):
        raise PermissionError("wrong repository")
    pr = _object(payload.get("pull_request"))
    hint = validate_hint(dict(repository=config["repository"], repository_id=config["repository_id"],
                              event=event, action=payload.get("action", ""),
                              number=pr.get("number") or _object(payload.get("issue")).get("number") or 0,
                              head=_object(pr.get("head")).get("sha") or "",
                              merge=_merge_signal(event, payload, repository["id"])))
    return delivery, hint, payload


def normalize(raw, headers, config):
    delivery, hint, _ = _signed_delivery(raw, headers, config)
    return delivery, hint


def _workflow_progress_key(hint, payload):
    run = payload.get("workflow_run")
    if (hint["event"] != "workflow_run" or hint["action"] != "in_progress"
            or hint["head"] or hint["number"] or not isinstance(run, dict)
            or run.get("status") != "in_progress" or "conclusion" not in run or run["conclusion"] is not None):
        return None
    run_id, attempt, head = run.get("id"), run.get("run_attempt"), run.get("head_sha")
    if (type(run_id) is not int or not 0 < run_id <= 2**63 - 1
            or type(attempt) is not int or not 0 < attempt <= 2**63 - 1
            or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head)):
        return None
    return json.dumps([hint["repository"], hint["repository_id"], run_id, attempt, head], separators=(",", ":"))


def _expire_acknowledged(db, now):
    db.execute("DELETE FROM events WHERE applied=1 AND received<?", (now - 7 * 86400,))


def store(path, delivery, hint, *, progress_key=None):
    validate_hint(hint)
    if not isinstance(delivery, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", delivery):
        raise ValueError("invalid delivery id")
    body = json.dumps(hint, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(body.encode()).hexdigest()
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT seq,digest,body FROM events WHERE delivery=?", (delivery,)).fetchone()
        if row:
            if row["digest"] != digest:
                # A lost ACK across an upgrade or rollback retains the first durable
                # wire representation. Pin the first richer observation as well.
                prior = json.loads(row["body"])
                if (("merge" in prior) == ("merge" in hint)
                        or any(prior[k] != hint[k] for k in HINT_KEYS)):
                    raise ValueError("delivery id reused with different content")
                if "merge" in hint:
                    db.execute("INSERT OR IGNORE INTO upgraded_events VALUES(?,?)", (delivery, digest))
                    pinned = db.execute("SELECT digest FROM upgraded_events WHERE delivery=?", (delivery,)).fetchone()
                    if pinned[0] != digest:
                        raise ValueError("delivery id reused with different content")
            previous = db.execute("SELECT run_key FROM workflow_progress WHERE delivery=?", (delivery,)).fetchone()
            if previous is not None and previous["run_key"] != progress_key:
                raise ValueError("delivery id reused with different workflow run")
            return row["seq"], False
        received = time.time()
        repeated = False
        if progress_key is not None:
            # Suppressed events produce no consumer ACK, so also expire tombstones here.
            _expire_acknowledged(db, received)
            repeated = db.execute("SELECT 1 FROM workflow_progress WHERE run_key=? LIMIT 1",
                                  (progress_key,)).fetchone() is not None
        cursor = db.execute("INSERT INTO events(delivery,digest,body,received,applied) VALUES(?,?,?,?,?)",
                            (delivery, digest, body, received, int(repeated)))
        if hint["event"] == "workflow_run" and hint["action"] == "in_progress":
            # Keep each delivery's identity through acknowledgement and normal tombstone retention.
            db.execute("INSERT INTO workflow_progress(delivery,run_key) VALUES(?,?)", (delivery, progress_key))
        return cursor.lastrowid, True


def queued(path, limit=100):
    with connect(path) as db:
        return [dict(seq=r["seq"], delivery=r["delivery"], hint=json.loads(r["body"]))
                for r in db.execute("SELECT * FROM events WHERE applied=0 ORDER BY seq LIMIT ?", (limit,))]


def acknowledge(path, deliveries):
    if (not isinstance(deliveries, list) or len(deliveries) > 100
            or any(not isinstance(d, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", d) for d in deliveries)):
        raise ValueError("invalid acknowledgements")
    with connect(path) as db:
        db.executemany("UPDATE events SET applied=1 WHERE delivery=?", ((d,) for d in deliveries))
        # Keep deduplication tombstones for seven days, never discard unread data.
        _expire_acknowledged(db, time.time())


def seed_ship_index(path, repository_id, open_ship_prs, *, observed_at):
    """Seed one repository from the complete open ship list, timed before its first page."""
    if not _number(repository_id) or not _number(observed_at) or not isinstance(open_ship_prs, list):
        raise ValueError("invalid ship index origin")
    seen = set()
    for pr in open_ship_prs:
        if (not isinstance(pr, dict) or set(pr) != {"number", "head", "updated_at"}
                or not _number(pr["number"]) or not _sha(pr["head"]) or not _number(pr["updated_at"])
                or pr["number"] in seen):
            raise ValueError("invalid ship index inventory")
        seen.add(pr["number"])
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM ship_index_seed WHERE repository_id=?", (repository_id,)).fetchone():
            return {"state": "already_seeded"}
        # The inventory supersedes hints older than the start of pagination.
        # Keep new events received during the read, including closes and removals.
        db.execute("""DELETE FROM ship_head_aliases WHERE repository_id=? AND number IN
            (SELECT number FROM ship_prs WHERE repository_id=? AND updated_at<?)""", (repository_id, repository_id, observed_at))
        db.execute("UPDATE ship_prs SET active=0 WHERE repository_id=? AND updated_at<?",
                   (repository_id, observed_at))
        for pr in open_ship_prs:
            stamp = max(pr["updated_at"], observed_at - 1)
            db.execute("""INSERT INTO ship_prs(repository_id,number,updated_at,active,head) VALUES(?,?,?,1,?)
                ON CONFLICT(repository_id,number) DO UPDATE SET active=1,head=excluded.head,updated_at=excluded.updated_at
                WHERE ship_prs.updated_at<? OR ship_prs.updated_at<excluded.updated_at""",
                       (repository_id, pr["number"], stamp, pr["head"], observed_at))
        db.execute("INSERT INTO ship_index_seed VALUES(?,?)", (repository_id, observed_at))
    return {"state": "seeded", "open_ship": len(seen)}


def _track_pr(db, hint, signal, seed):
    repo, number, head = hint["repository_id"], hint["number"], hint["head"]
    row = db.execute("SELECT updated_at,active,head FROM ship_prs WHERE repository_id=? AND number=?",
                     (repo, number)).fetchone()
    at, active = signal["updated_at"], signal["active"]
    if at and (at < (seed[0] if seed else 0) or (row and at < row["updated_at"])):
        return False
    wake = active or signal["ship_change"] or bool(row and row["active"])
    if not at and not active:
        return wake  # An undated negative cannot supersede known membership.
    if row and (not at or at == row["updated_at"]):
        # GitHub timestamps have one-second resolution. Keep the actual heads
        # that could still be shipped until a later, dated observation settles it.
        at = row["updated_at"]
        if row["active"]:
            if active and head and row["head"] and head != row["head"]:
                db.execute("INSERT OR IGNORE INTO ship_head_aliases VALUES(?,?,?)", (repo, number, row["head"]))
            if not active or not head:
                head = row["head"]
            active = True
    else:
        db.execute("DELETE FROM ship_head_aliases WHERE repository_id=? AND number=?", (repo, number))
    db.execute("INSERT OR REPLACE INTO ship_prs(repository_id,number,updated_at,active,head) VALUES(?,?,?,?,?)",
               (repo, number, at, int(active), head))
    return wake


def _check_affects_ship(db, repo, signal, seeded):
    unknown = not seeded and not signal["prs"]
    superseded = set()
    for number, head in signal["prs"]:
        row = db.execute("SELECT active,head FROM ship_prs WHERE repository_id=? AND number=?",
                         (repo, number)).fetchone()
        if row is None:
            unknown |= not seeded
        elif row["active"]:
            if not head or not row["head"] or head == row["head"] or db.execute(
                "SELECT 1 FROM ship_head_aliases WHERE repository_id=? AND number=? AND head=?", (repo, number, head)
            ).fetchone():
                return True
            superseded.add(number)
    # Checks are commit-scoped. A workflow can list one PR but also publish a
    # check for another shipped PR at that same precise commit.
    for head in signal["heads"]:
        matches = db.execute("""SELECT number FROM ship_prs WHERE repository_id=? AND active=1 AND head=?
            UNION ALL SELECT a.number FROM ship_head_aliases a JOIN ship_prs p USING (repository_id,number)
            WHERE a.repository_id=? AND p.active=1 AND a.head=?""", (repo, head, repo, head))
        if any(number not in superseded for number, in matches):
            return True
    return unknown


def _merge_wake(hint, db):
    if "merge" not in hint:
        return True  # A legacy relay row has no PR label or check association.
    signal = hint["merge"] or {}
    kind = signal.get("kind")
    if kind == "ignore":
        return False
    repo = hint["repository_id"]
    if db is None:
        return signal.get("active", True) or signal.get("ship_change", False)
    seed = db.execute("SELECT observed_at FROM ship_index_seed WHERE repository_id=?", (repo,)).fetchone()
    if kind == "pr":
        return _track_pr(db, hint, signal, seed)
    if kind == "check" and (signal["prs"] or signal["heads"]):
        return _check_affects_ship(db, repo, signal, seed is not None)
    if not kind and hint["event"] == "pull_request":
        return True  # A partial PR event could itself be the first ship label.
    return seed is None or bool(db.execute("SELECT 1 FROM ship_prs WHERE repository_id=? AND active=1 LIMIT 1",
                                          (repo,)).fetchone())


def plan_wakes(hint, routes, *, db=None):
    validate_hint(hint)
    # Delivery-first ordering; these are hints to ordinary preflights only.
    names = ("review", "merge", "owner", "fix")
    if hint["event"] in {"issues", "issue_comment"}:
        names = ("owner", "fix", "triage")
    if hint["event"] in {"ping", "release"}:
        names = ()
    if "merge" in names and not _merge_wake(hint, db):
        names = tuple(name for name in names if name != "merge")
    return list(dict.fromkeys(routes[name] for name in names if name in routes))


def apply_outbox(path, invalidate, wake, *, paused, repository, repository_id, routes):
    """Invalidate once per pulled group and wake each affected series once.

    Native actions are at-least-once across process death. The Mac inbox is
    independently writable while a group runs, including during a Native call.
    """
    report = {"state": "observed", "applied": 0, "invalidations": 0, "requested_series": [],
              "mutation_authorized": False}
    if paused():
        return {**report, "state": "paused"}
    # This separate, empty SQLite file is an OS-released mutex for consumers.
    # It never locks the inbox or the Native database while calling a service.
    with closing(sqlite3.connect(str(Path(path).resolve()) + ".apply-lock", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if str(exc) != "database is locked":
                raise
            return {**report, "state": "busy"}
        with connect(path) as db:
            # Finish any interrupted group first. The same flags and wake rows
            # recover a partially applied delivery from the original outbox.
            batch = db.execute("SELECT seq,body,delivery,invalidated FROM events WHERE applied=0 "
                               "ORDER BY invalidated DESC,seq LIMIT 100").fetchall()
            if not batch:
                return report
            resumed = batch[0]["invalidated"]
            batch = [row for row in batch if row["invalidated"] == resumed]
            last = batch[-1]["seq"]
            report.update(first_seq=batch[0]["seq"], last_seq=last)
            hints = [validate_hint(json.loads(row["body"])) for row in batch]
            if any(h["repository"] != repository or h["repository_id"] != repository_id for h in hints):
                raise ValueError("foreign event in inbox")
            if paused():
                return {**report, "state": "paused"}
            if not resumed:
                invalidate()
                report["invalidations"] = 1
                db.execute("BEGIN IMMEDIATE")
                for row, hint in zip(batch, hints):
                    db.executemany("INSERT OR IGNORE INTO wakes(delivery,series) VALUES(?,?)",
                                   [(row["delivery"], series) for series in plan_wakes(hint, routes, db=db)])
                db.executemany("UPDATE events SET invalidated=1 WHERE seq=?", [(row["seq"],) for row in batch])
                db.commit()

            members = "SELECT delivery FROM events WHERE invalidated=1 AND applied=0 AND seq<=?"
            pending = db.execute(f"SELECT series FROM wakes WHERE done=0 AND delivery IN ({members}) "
                                 "GROUP BY series ORDER BY MIN(rowid)", (last,)).fetchall()
            for row in pending:
                if paused():
                    return {**report, "state": "paused"}
                series = row["series"]
                outcome = wake(series)
                if not isinstance(outcome, dict) or "accepted" not in outcome:
                    raise ValueError("wake was not acknowledged")
                # Paused/ended series and hard backoffs are terminal for this hint.
                db.execute(f"UPDATE wakes SET done=1 WHERE series=? AND done=0 AND delivery IN ({members})",
                           (series, last))
                db.commit()
                report["requested_series"].append(series)
            report["applied"] = db.execute("UPDATE events SET applied=1 WHERE invalidated=1 AND applied=0 AND seq<=?",
                                           (last,)).rowcount
            return report


def request_json(url, token, data=None):
    request = Request(url, data=None if data is None else json.dumps(data).encode(),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urlopen(request, timeout=15) as response:
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError("relay response too large")
        return json.loads(raw)


def pull_once(config):
    rows = request_json(config["relay_url"].rstrip("/") + "/events", config["relay_token"])
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("invalid relay batch")
    deliveries = []
    for item in rows:
        hint = validate_hint(item["hint"])
        if hint["repository"] != config["repository"] or hint["repository_id"] != config["repository_id"]:
            raise ValueError("foreign relay event")
        store(config["database"], item["delivery"], hint)
        deliveries.append(item["delivery"])
    if deliveries:
        request_json(config["relay_url"].rstrip("/") + "/ack", config["relay_token"], deliveries)
    return len(deliveries)


def handler(config):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_args):
            pass  # No tokens, payloads or untrusted text in logs.

        def reply(self, status, value):
            raw = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def authorized(self):
            return hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + config["relay_token"])

        def do_GET(self):
            if self.path == "/health":
                self.reply(200, {"ok": True, "mutation_authorized": False})
            elif self.path == "/events" and self.authorized():
                self.reply(200, queued(config["database"]))
            else:
                self.reply(403, {"error": "forbidden"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    self.reply(413, {"error": "body size"})
                    return
                self.connection.settimeout(10)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("incomplete request")
                if self.path == "/github":
                    delivery, hint, payload = _signed_delivery(raw, self.headers, config)
                    seq, fresh = store(config["database"], delivery, hint,
                                       progress_key=_workflow_progress_key(hint, payload))
                    self.reply(202, {"seq": seq, "new": fresh})
                elif self.path == "/ack" and self.authorized():
                    acknowledge(config["database"], json.loads(raw))
                    self.reply(200, {"ok": True})
                else:
                    self.reply(403, {"error": "forbidden"})
            except PermissionError:
                self.reply(403, {"error": "forbidden"})
            except (ValueError, TypeError, KeyError, UnicodeError):
                self.reply(400, {"error": "invalid delivery"})
            except Exception:
                self.reply(503, {"error": "durable inbox unavailable"})
    return Handler


def seed_open_ship_prs(config):
    """Bootstrap the Mac's wake routing from all open, labelled PRs."""
    if not config.get("relay_url"):
        raise ValueError("seed the consumer database using its relay configuration")
    owner, name = config["repository"].split("/")
    query = """query($owner:String!, $name:String!, $endCursor:String) {
      repository(owner:$owner, name:$name) {
        databaseId nameWithOwner
        pullRequests(first:100, after:$endCursor, states:OPEN, labels:["ship"]) {
          nodes { number headRefOid updatedAt }
          pageInfo { hasNextPage endCursor }
        }
      }
    }"""
    observed_at = int(time.time())
    result = subprocess.run(
        ["gh", "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
         "-f", "query=" + query, "-f", "owner=" + owner, "-f", "name=" + name],
        check=True, capture_output=True, timeout=120,
    )
    pages = json.loads(result.stdout)
    if not isinstance(pages, list) or not pages:
        raise ValueError("missing ship membership response")
    prs = []
    for i, page in enumerate(pages):
        repo = page["data"]["repository"]
        if (page.get("errors") or (repo["nameWithOwner"], repo["databaseId"]) !=
                (config["repository"], config["repository_id"])):
            raise ValueError("ship membership query failed or repository identity changed")
        connection = repo["pullRequests"]
        if connection["pageInfo"]["hasNextPage"] is not (i + 1 < len(pages)):
            raise ValueError("incomplete ship membership pagination")
        for pr in connection["nodes"]:
            updated = datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00"))
            if updated.tzinfo is None:
                raise ValueError("missing UTC offset in ship membership")
            prs.append({"number": pr["number"], "head": pr["headRefOid"], "updated_at": int(updated.timestamp())})
    seeded = seed_ship_index(config["database"], config["repository_id"], prs, observed_at=observed_at)
    return {"state": seeded["state"], "open_ship_prs": len(prs), "mutation_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "pull", "seed-ship"))
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_bytes())
    if args.command == "serve":
        connect_path = Path(config["database"])
        connect_path.parent.mkdir(parents=True, exist_ok=True)
        # Single request at a time; nginx bounds clients and request duration.
        with HTTPServer(("127.0.0.1", config.get("port", 8809)), handler(config)) as server:
            server.serve_forever()
    elif args.command == "seed-ship":
        print(json.dumps(seed_open_ship_prs(config)))
    else:
        try:
            print(json.dumps({"persisted": pull_once(config)}))
        except (HTTPError, OSError, ValueError):
            print(json.dumps({"state": "relay-unavailable", "periodic_reconciliation_required": True}))
            return 75
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
