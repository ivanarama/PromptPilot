"""Invitation-only external queue. The public listener has no pool or GitHub API."""
import argparse
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

STAGES = ("triage", "plan", "review", "fix")
LOGIN = r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}"
SCHEMA = """
CREATE TABLE IF NOT EXISTS members(
 id INTEGER PRIMARY KEY,repo TEXT NOT NULL,login TEXT NOT NULL,stages TEXT NOT NULL,
 invitation TEXT UNIQUE,until INTEGER,credential TEXT UNIQUE,expires INTEGER,
 seen INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0,capacity INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS trusted_capacity(
 member INTEGER PRIMARY KEY REFERENCES members(id), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)));
CREATE TABLE IF NOT EXISTS pairing(
 member INTEGER PRIMARY KEY, link TEXT UNIQUE, device TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY,repo TEXT NOT NULL,stage TEXT NOT NULL,number INTEGER NOT NULL,
 state TEXT NOT NULL,created INTEGER,member INTEGER,started INTEGER,until INTEGER,
 lease TEXT UNIQUE,finished INTEGER,report TEXT,revision TEXT,pr INTEGER,automatic INTEGER DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS once_per_item ON jobs(repo,stage,number) WHERE state!='cancelled';
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON jobs(member) WHERE state='running';
CREATE TABLE IF NOT EXISTS team_exclusions(
 repo TEXT,stage TEXT,number INTEGER,reason TEXT,PRIMARY KEY(repo,stage,number));
CREATE TABLE IF NOT EXISTS assessments(
 job INTEGER PRIMARY KEY, reason TEXT NOT NULL, checked INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_delivery(
 job INTEGER PRIMARY KEY,pr INTEGER,revision TEXT,phase TEXT,checked INTEGER);
CREATE TABLE IF NOT EXISTS team_acceptance(
 job INTEGER,pr INTEGER,revision TEXT,decision TEXT,note TEXT,checked INTEGER,
 PRIMARY KEY(job,pr,revision));
CREATE TABLE IF NOT EXISTS fix_board(
 repo TEXT NOT NULL, number INTEGER NOT NULL, title TEXT NOT NULL, stamp TEXT NOT NULL,
 valid INTEGER NOT NULL, phase TEXT NOT NULL DEFAULT 'open', member INTEGER,
 requested INTEGER, claim_by INTEGER, hold_event INTEGER, held_stamp TEXT, job INTEGER,
 PRIMARY KEY(repo,number));
CREATE UNIQUE INDEX IF NOT EXISTS fix_pending_device ON fix_board(member)
 WHERE phase IN ('requested','preparing','ready');
CREATE TABLE IF NOT EXISTS team_demand(
 member INTEGER PRIMARY KEY, requested TEXT NOT NULL, checked INTEGER NOT NULL,
 result TEXT NOT NULL, waiting_since INTEGER, attempts INTEGER NOT NULL, issued INTEGER);
CREATE TABLE IF NOT EXISTS team_directions(
 member INTEGER PRIMARY KEY REFERENCES members(id), repo TEXT NOT NULL,
 title TEXT NOT NULL, version TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS direction_issues(
 repo TEXT NOT NULL, number INTEGER NOT NULL, member INTEGER NOT NULL,
 PRIMARY KEY(repo,number));
CREATE TABLE IF NOT EXISTS feeds(repo TEXT,stage TEXT,PRIMARY KEY(repo,stage));
"""


def require(ok):
    if not ok:
        raise ValueError("invalid team operation")


def digest(value):
    if not isinstance(value, str) or not re.fullmatch("[A-Za-z0-9_-]{43}", value):
        raise PermissionError
    return hashlib.sha256(value.encode()).hexdigest()


def reputation(db, member):
    rows = db.execute("""SELECT j.stage, sum(j.state='accepted') AS accepted,
        sum(j.state='rejected') AS rejected, sum(a.reason='double' AND j.state='accepted') AS double_checked
        FROM jobs j LEFT JOIN assessments a ON a.job=j.id
        WHERE j.member=? AND j.state IN ('accepted','rejected') GROUP BY j.stage ORDER BY j.stage""",
        (member,))
    result = []
    for stage, accepted, rejected, double_checked in rows:
        n = accepted + rejected
        result.append(dict(stage=stage, accepted=accepted, rejected=rejected, double_checked=double_checked or 0,
                           percent=accepted*100//n if n >= 10 else None))
    return result


STOP_REASONS = {
    "INSUFFICIENT_CONTEXT": "Недостаточно данных для исправления",
    "CONFLICTING_REQUIREMENTS": "Требования противоречат друг другу",
    "NEEDS_OWNER": "Нужно решение владельца",
    "TEST_BLOCKED": "Невозможно подготовить регрессионный тест",
    "OUT_OF_SCOPE": "Нужно изменение за пределами задачи",
    "UNSAFE": "Небезопасное изменение",
    "ALREADY_FIXED": "Дефект уже устранён по оценке модели",
    "UNKNOWN": "Причина не указана или не распознана",
}


def fix_details(report):
    """Parse only bounded machine fields. Never expose the raw worker report."""
    text, sep, summary = (report or "").rpartition("\n")
    times = {}
    if sep and re.fullmatch(
            r"phase=(?:prepare|codex|validate|publish) prepare=\d{1,6}\.\d{2}s"
            r"(?: codex=\d{1,6}\.\d{2}s)?(?: validate=\d{1,6}\.\d{2}s)?"
            r"(?: publish=\d{1,6}\.\d{2}s)? total=\d{1,6}\.\d{2}s", summary, re.ASCII):
        times = dict(pair.split("=", 1) for pair in summary.split())
    else:
        text = report or ""
    if text.startswith("Execution stopped: STOP "):
        code = text.removeprefix("Execution stopped: STOP ")
        return text, times, "stop:" + (code if code in STOP_REASONS else "UNKNOWN")
    return text.removesuffix(" INVALID_PATCH"), times, ""


def command_failure(report):
    match = re.fullmatch(r"Execution stopped: (command:(?:git clone|git fetch|gh api|codex exec|local command):-?[0-9]{1,10}:(?:rate|auth|network|disk|version|exit))", report or "")
    return match[1] if match else ""


def direction(db, member):
    row=db.execute("SELECT title,version FROM team_directions WHERE member=?", (member,)).fetchone()
    if row:
        return dict(title=row[0],version=row[1],numbers=[r[0] for r in db.execute(
            "SELECT number FROM direction_issues WHERE member=? ORDER BY number", (member,))])


def assign_direction(db, data, now):
    """A control-plane assignment is not permission to acquire an issue on GitHub."""
    repo,member,title,numbers=data["repo"],data["id"],data["title"],data["numbers"]
    require(type(member) is int and isinstance(repo,str) and isinstance(title,str)
            and isinstance(numbers,list) and len(numbers)<=20
            and all(type(n) is int and 0<n<10**9 for n in numbers)
            and len(set(numbers))==len(numbers))
    title=title.strip()
    require((not title and not numbers) or (1<=len(title)<=90 and title.isprintable()
            and not any(c in title for c in '<>')))
    m=db.execute("""SELECT stages FROM members WHERE id=? AND repo=? AND expires>?
        AND revoked=0 AND credential IS NOT NULL""", (member,repo,now)).fetchone()
    require(m and (not numbers or 'fix' in m[0].split(',')))
    old=direction(db,member)
    require(data["version"]==(old["version"] if old else None))
    # Reclaim stale reservations on an edit. Reads also check expiry on every poll.
    db.execute("""DELETE FROM direction_issues WHERE repo=? AND (member=? OR NOT EXISTS
        (SELECT 1 FROM members WHERE id=direction_issues.member AND repo=direction_issues.repo
        AND expires>? AND revoked=0 AND credential IS NOT NULL))""", (repo,member,now))
    db.execute("DELETE FROM team_directions WHERE member=?", (member,))
    if title:
        for n in numbers:
            require(not db.execute("SELECT 1 FROM direction_issues WHERE repo=? AND number=?",
                                   (repo,n)).fetchone())
            require(not db.execute("""SELECT 1 FROM fix_board WHERE repo=? AND number=?
                AND phase!='open' AND (member IS NULL OR member!=?)""", (repo,n,member)).fetchone())
            require(not db.execute("""SELECT 1 FROM jobs WHERE repo=? AND number=? AND stage='fix'
                AND state!='cancelled' AND (member IS NULL OR member!=?)""", (repo,n,member)).fetchone())
            db.execute("INSERT INTO direction_issues VALUES (?,?,?)",(repo,n,member))
        db.execute("INSERT INTO team_directions VALUES (?,?,?,?)",
                   (member,repo,title,secrets.token_hex(12)))
    return {"ok":True}


def reserved_elsewhere(db,repo,who,now):
    return {r[0] for r in db.execute("""SELECT i.number FROM direction_issues i
        JOIN members m ON m.id=i.member AND m.repo=i.repo WHERE i.repo=? AND i.member!=?
        AND m.revoked=0 AND m.expires>? AND m.credential IS NOT NULL""",(repo,who,now))}


def evidence_progress(db, now):
    """Aggregate only. The worker's report and source evidence stay private."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_evidence'").fetchone():
        return {}
    data = {}
    for repo, result, count in db.execute("""SELECT j.repo,
            CASE WHEN e.finished IS NULL AND e.started>=? THEN 'running'
            WHEN e.finished IS NULL OR e.result='error' THEN 'error'
            WHEN e.result='double' AND j.state='accepted' THEN 'verified'
            WHEN e.result='changed' THEN 'changed' ELSE 'manual' END AS outcome,count(*)
            FROM team_evidence e JOIN jobs j ON j.id=e.job AND j.revision=e.original
            WHERE j.stage='triage' AND j.repo NOT LIKE 'example/%' GROUP BY j.repo,outcome""",
            (now-1200,)):
        data.setdefault(repo, {})[result]=count
    return data


def leaderboard(db):
    """One entry per GitHub identity and project. Never rank cancelled attempts."""
    result = {}
    rows = db.execute("""SELECT j.repo, lower(m.login) AS login,
        sum(j.state='accepted') AS accepted, sum(j.state='rejected') AS rejected,
        sum(j.stage!='fix') AS reports,
        sum(j.stage='fix' AND j.pr>0) AS drafts,
        sum(j.state='submitted' AND j.stage!='fix' AND a.reason='stale') AS stale,
        sum(j.state='submitted') AS pending
        FROM jobs j JOIN members m ON j.member=m.id AND j.repo=m.repo
        LEFT JOIN assessments a ON a.job=j.id
        WHERE j.state IN ('accepted','submitted','rejected')
          AND j.repo NOT LIKE 'example/%' AND m.login!=''
          AND (j.stage!='fix' OR j.pr>0)
        GROUP BY j.repo,lower(m.login) ORDER BY j.repo,accepted DESC,min(j.id)""")
    for row in rows:
        if re.fullmatch(r"(?:historyprobe|probe)[0-9]+", row["login"]):
            continue
        table = result.setdefault(row["repo"], [])
        rank = (table[-1]["rank"] if table and table[-1]["accepted"] == row["accepted"]
                else len(table) + 1)
        table.append(dict(row, rank=rank if row["accepted"] else None))
    return result


def supply(db, now):
    """Owner-only counts. Poll gaps are not evidence that a person was waiting."""
    rows = {}
    for (repo,) in db.execute("SELECT DISTINCT repo FROM members WHERE revoked=0 AND expires>?", (now,)):
        ready = dict(db.execute("""SELECT stage,count(*) FROM jobs j WHERE repo=? AND state='queued'
            AND (automatic=0 OR created>?) AND NOT EXISTS (SELECT 1 FROM team_exclusions x
            WHERE x.repo=j.repo AND x.stage=j.stage AND x.number=j.number) GROUP BY stage""",(repo,now-300)))
        ready["fix"] = db.execute("""SELECT count(*) FROM fix_board b WHERE repo=? AND phase='open'
            AND valid>? AND NOT EXISTS (SELECT 1 FROM team_exclusions WHERE repo=b.repo AND number=b.number)
            AND NOT EXISTS (SELECT 1 FROM jobs WHERE repo=b.repo AND number=b.number
              AND (state IN ('running','quarantine','queued') OR (stage='fix' AND state!='cancelled')))""",
            (repo,now)).fetchone()[0]
        waits = []
        blocked = 0
        for requested,checked,since,attempts,result,busy in db.execute("""SELECT d.requested,d.checked,
            d.waiting_since,d.attempts,d.result,EXISTS(SELECT 1 FROM jobs WHERE member=m.id
            AND state IN ('running','quarantine')) FROM members m JOIN team_demand d ON m.id=d.member
            WHERE m.repo=? AND m.revoked=0 AND m.expires>? AND d.checked>?""", (repo,now,now-150)):
            if busy:
                blocked += int(result == 'unresolved')
            elif result == 'empty' and since and attempts >= 2 and not any(
                    ready.get(k) for k in requested.split(',')):
                waits.append(max(0,checked-since))
        rows[repo] = dict(ready=ready,waiting=len(waits),longest=max(waits,default=0),blocked=blocked)
    return rows


class Team:
    def __init__(self, path, *, public_repo=None, public_unlimited=False, advisory=False):
        if public_repo is not None:
            require(re.fullmatch(LOGIN + "/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", public_repo))
        self.public_repo = public_repo
        self.public_stages = "review,plan,triage" if advisory is True else "review"
        self.public_unlimited = public_unlimited is True
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(SCHEMA)
        self.path.chmod(0o600)

    def call(self, action, data, *, bearer=None):
        # Only the local administrator can omit bearer. HTTP always supplies it.
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            db.execute("""UPDATE jobs SET state=CASE WHEN stage IN ('review','plan','triage')
                AND until<=? AND member IN (SELECT id FROM members WHERE revoked=0 AND expires>?)
                THEN 'cancelled' ELSE 'quarantine' END,finished=? WHERE state='running'
                AND (until<=? OR member IN (SELECT id FROM members WHERE expires<=? OR revoked))""",
                       (now, now, now, now, now))
            if bearer is None:
                return self.control(db, action, data, now)
            key = digest(bearer)
            if action == "pair":
                code, login = data.get("code"), data.get("login")
                require(isinstance(login, str) and re.fullmatch(LOGIN, login))
                if "code" in data and code is None:
                    if not self.public_repo or data.get("repo") != self.public_repo:
                        raise PermissionError
                    return self._apply(db, now, key, login.lower())
                row = db.execute("""SELECT m.*,p.device FROM members m JOIN pairing p ON m.id=p.member
                    WHERE p.link=? AND m.revoked=0 AND m.repo=?""",
                    (digest(code), data["repo"])).fetchone()
                if not row or row["expires"] <= now or row["device"] not in (None, key):
                    raise PermissionError
                if row["device"] and row["login"] != login.lower():
                    raise PermissionError
                if not row["credential"] and row["until"] <= now:
                    raise PermissionError
                if not row["device"]:
                    db.execute("UPDATE pairing SET device=? WHERE member=?", (key, row["id"]))
                    db.execute("UPDATE members SET login=?,seen=? WHERE id=?", (login.lower(),now,row["id"]))
                return dict(approved=row["credential"] == key, stages=row["stages"])
            if action == "join":
                token = secrets.token_urlsafe(32)
                require(isinstance(data.get("login"), str))
                member = db.execute("""SELECT * FROM members WHERE invitation=? AND until>?
                    AND revoked=0 AND login=?""", (key, now, data["login"].lower())).fetchone()
                if not member:
                    raise PermissionError
                db.execute("UPDATE members SET credential=?,invitation=NULL,seen=? WHERE id=?",
                           (digest(token), now, member["id"]))
                return dict(token=token, repo=member["repo"], stages=member["stages"])
            m = db.execute("SELECT * FROM members WHERE credential=? AND revoked=0 AND expires>?",
                           (key, now)).fetchone()
            if not m:
                raise PermissionError
            who = m["id"]
            db.execute("UPDATE members SET seen=? WHERE id=?", (now, who))
            unlimited = db.execute("SELECT 1 FROM trusted_capacity WHERE member=? AND enabled=1",
                                   (who,)).fetchone() if action in ("history", "claim") else None
            if action == "history":
                # Only recent jobs fit in the client response. Count the entire lifetime.
                total = db.execute("SELECT count(*) FROM jobs WHERE member=?", (who,)).fetchone()[0]
                jobs = db.execute("""SELECT id,number,stage,state,started,finished,revision,pr,report
                    FROM jobs WHERE member=? AND repo=? ORDER BY started DESC,id DESC LIMIT 100""",
                    (who, m["repo"])).fetchall()
                details = data.get("details") is True
                items = []
                for job in jobs:
                    item = dict(job)
                    report, ident = item.pop("report"), item.pop("id")
                    if details:
                        note = db.execute("SELECT reason FROM assessments WHERE job=?", (ident,)).fetchone()
                        reason = note[0] if note else ""
                        stop_code = ""
                        if job["stage"] == "fix":
                            report, timer, stop_code = fix_details(report)
                            if timer:
                                item["timing"] = timer
                        if not reason and job["state"] in ("quarantine","cancelled"):
                            reason = "timeout" if (report or "").startswith("Execution stopped: TimeoutExpired") else (
                                "outdated" if report == "Execution stopped: Outdated" else "interrupted")
                            match = re.fullmatch(r"Execution stopped: TimeoutExpired [(](git clone|git fetch|gh api|codex exec|local command|claude|opencode), ([0-9]{1,5})s[)]", report or "")
                            if match:
                                reason += ":" + match[1] + ":" + match[2]
                            if report == "Execution stopped: RuntimeError":
                                reason = "runtime"
                            reason = command_failure(report) or reason
                        if job["stage"] == "fix" and not note:
                            match = re.fullmatch(r"Execution stopped: (fix:[a-z]{2,16})",report or "")
                            if match:
                                reason = match[1]
                            elif report == "Execution stopped: ValueError":
                                reason = "fix:legacy"
                            if stop_code:
                                reason = stop_code
                        item["reason"] = reason
                        if job["stage"]=="fix" and job["state"]=="submitted" and job["pr"]:
                            delivery=db.execute("""SELECT phase FROM team_delivery WHERE job=? AND pr=?
                                 AND revision=? AND checked BETWEEN ? AND ?""",
                                 (ident,job["pr"],job["revision"],now-1800,now)).fetchone()
                            if delivery:
                                item["delivery"]=delivery[0]
                                if delivery[0]=="revision":
                                    finding=db.execute("""SELECT note FROM team_acceptance WHERE job=?
                                        AND pr=? AND revision=? AND decision IN ('revision','ci_fix')""",
                                        (ident,job["pr"],job["revision"])).fetchone()
                                    if finding:
                                        item["acceptance"]=finding[0]
                    items.append(item)
                owned=direction(db,who)
                reserved=reserved_elsewhere(db,m["repo"],who,now)
                return dict(direction=owned,repo=m["repo"], reputation=reputation(db, who), stages=m["stages"], capacity=None if unlimited else m["capacity"],
                            used=total, jobs=items, fixes=[
                                dict(x) for x in db.execute("""SELECT number,title FROM fix_board b
                                WHERE repo=? AND phase='open' AND valid>? AND NOT EXISTS
                                (SELECT 1 FROM team_exclusions WHERE repo=b.repo AND number=b.number)
                                AND NOT EXISTS (SELECT 1 FROM jobs WHERE repo=b.repo AND number=b.number
                                    AND (state IN ('running','quarantine','queued') OR (stage='fix' AND state!='cancelled')))
                                ORDER BY EXISTS(SELECT 1 FROM direction_issues i WHERE i.repo=b.repo
                                    AND i.number=b.number AND i.member=?) DESC, number DESC""", (m["repo"], now,who))
                                if x["number"] not in reserved
                            ][:20] if "fix" in m["stages"].split(",") else [])
            if action == "claim":
                allowed = m["stages"].split(",")
                requested = data.get("stages")
                require(isinstance(requested, list) and requested and all(s in allowed for s in requested))
                def demand(result):
                    stages = ",".join(sorted(set(requested)))
                    db.execute('''INSERT INTO team_demand VALUES(?,?,?,?,?,1,?)
                        ON CONFLICT(member) DO UPDATE SET
                        waiting_since=CASE WHEN team_demand.result=excluded.result
                           AND team_demand.requested=excluded.requested AND team_demand.checked>=excluded.checked-300
                           THEN team_demand.waiting_since ELSE excluded.waiting_since END,
                        attempts=CASE WHEN team_demand.result=excluded.result
                           AND team_demand.requested=excluded.requested AND team_demand.checked>=excluded.checked-300
                           THEN team_demand.attempts+1 ELSE 1 END,
                        requested=excluded.requested, checked=excluded.checked, result=excluded.result,
                        issued=coalesce(excluded.issued,team_demand.issued)''',
                        (who, stages, now, result, None if result=="issued" else now,
                         now if result=="issued" else None))
                if db.execute("SELECT 1 FROM jobs WHERE member=? AND state IN ('running','quarantine')",
                              (who,)).fetchone():
                    demand("unresolved")
                    return {"wait": "unresolved"}
                used = db.execute("SELECT count(*) FROM jobs WHERE member=?", (who,)).fetchone()[0]
                if not unlimited and used >= m["capacity"]:
                    demand("limit")
                    return {"wait": "limit", "used": used, "capacity": m["capacity"]}
                number = data.get("fix_number")
                if number is not None:
                    require(requested == ["fix"] and type(number) is int and 0 < number < 10**9)
                    repo = m["repo"]
                    if number in reserved_elsewhere(db,repo,who,now):
                        demand("unavailable")
                        return {"wait":"unavailable"}
                    slot = db.execute("""SELECT * FROM fix_board b WHERE repo=? AND number=?
                        AND NOT EXISTS (SELECT 1 FROM team_exclusions WHERE repo=b.repo AND number=b.number)
                        AND NOT EXISTS (SELECT 1 FROM jobs WHERE repo=b.repo AND number=b.number
                            AND (state IN ('running','quarantine','queued') OR (stage='fix' AND state!='cancelled')))""",
                        (repo, number)).fetchone()
                    if slot and slot["phase"] == "open" and slot["valid"] > now:
                        if db.execute("""SELECT 1 FROM fix_board WHERE member=?
                                AND phase IN ('requested','preparing','ready')""",(who,)).fetchone():
                            return {"wait":"reserved"}
                        db.execute("""UPDATE fix_board SET phase='requested',member=?,requested=?,claim_by=?
                            WHERE repo=? AND number=?""",(who,now,now+240,repo,number))
                        demand("preparing")
                        return {"wait":"preparing"}
                    if not slot or slot["member"]!=who or not slot["claim_by"] or slot["claim_by"]<=now:
                        demand("unavailable")
                        return {"wait":"unavailable"}
                    if slot["phase"] in ("requested","preparing"):
                        return {"wait":"preparing"}
                    if slot["phase"]!="ready" or not slot["hold_event"]:
                        return {"wait":"unavailable"}
                    new = db.execute("""INSERT INTO jobs(repo,stage,number,state,created)
                        VALUES(?,'fix',?,'queued',?)""",(repo,number,now))
                    db.execute("UPDATE fix_board SET phase='taken',job=? WHERE repo=? AND number=?",
                               (new.lastrowid,repo,number))
                    job = db.execute("SELECT * FROM jobs WHERE id=?",(new.lastrowid,)).fetchone()
                else:
                    placeholders = ",".join("?" for _ in requested)
                    job = db.execute(f"""SELECT * FROM jobs WHERE repo=? AND state='queued'
                        AND stage IN ({placeholders}) AND (automatic=0 OR created>?)
                        AND NOT EXISTS (SELECT 1 FROM team_exclusions x WHERE x.repo=jobs.repo
                            AND x.stage=jobs.stage AND x.number=jobs.number)
                        ORDER BY automatic,id LIMIT 1""", (m["repo"], *requested, now-300)).fetchone()
                if not job:
                    demand("empty")
                    return {"wait": "empty"}
                lease = secrets.token_urlsafe(32)
                db.execute("UPDATE jobs SET member=?,started=?,until=?,lease=?,state='running' WHERE id=?",
                           (who, now, min(now+180, m["expires"]), digest(lease), job["id"]))
                demand("issued")
                return dict(lease=lease, repo=m["repo"], id=job["id"], stage=job["stage"], number=job["number"])
            if action not in ("beat", "submit", "fail"):
                raise PermissionError
            job = db.execute("SELECT * FROM jobs WHERE member=? AND lease=?",
                             (who, digest(data.get("lease")))).fetchone()
            if not job:
                raise PermissionError
            if job["state"] != "running":
                if (action == "submit" and job["state"] == "submitted" and
                        (job["report"], job["revision"], job["pr"]) ==
                        (data.get("report"), data.get("revision"), data.get("pr"))):
                    return {"ok": True}
                raise PermissionError
            if action == "beat":
                db.execute("UPDATE jobs SET until=? WHERE id=?",
                           (min(m["expires"], now+180, job["started"]+7200), job["id"]))
                return {"ok": True}
            report = data.get("report")
            require(isinstance(report, str) and 0 < len(report.strip()) <= 6000)
            rev, pr = data.get("revision"), data.get("pr")
            if action == "submit":
                require(isinstance(rev, str) and re.fullmatch("[a-f0-9]{40}", rev))
                require((type(pr) is int and 0 < pr < 10**9) if job["stage"] == "fix" else pr is None)
            else:
                rev = pr = None
            db.execute("UPDATE jobs SET state=?,finished=?,report=?,revision=?,pr=? WHERE id=?",
                       ("submitted" if action == "submit" else
                        "cancelled" if job["stage"] != "fix" and (report in ("Execution stopped: Outdated", "Execution stopped: RuntimeError")
                        or report.startswith("Execution stopped: TimeoutExpired") or command_failure(report))
                        else "quarantine", now, report, rev, pr, job["id"]))
            return {"ok": True}

    def _apply(self, db, now, key, login):
        # BEGIN IMMEDIATE serializes registration. NULL links mark public applications.
        row = db.execute("""SELECT m.*, p.link FROM pairing p JOIN members m
            ON m.id=p.member WHERE p.device=?""", (key,)).fetchone()
        if row:
            if (row["link"] is not None or row["repo"] != self.public_repo
                    or row["login"] != login or row["revoked"] or row["expires"] <= now
                    or (not row["credential"] and row["until"] <= now)):
                raise PermissionError
            return dict(approved=row["credential"] == key, stages=row["stages"])
        if db.execute("SELECT 1 FROM members WHERE credential=?", (key,)).fetchone():
            raise PermissionError
        pending = db.execute("""SELECT m.id,m.until FROM members m JOIN pairing p
            ON m.id=p.member WHERE p.link IS NULL AND m.credential IS NULL
            AND m.revoked=0 AND m.repo=?""", (self.public_repo,)).fetchall()
        expired = [(r["id"],) for r in pending if r["until"] <= now]
        if len(pending) - len(expired) >= 32:
            raise PermissionError
        member = db.execute("""INSERT INTO members(repo,login,stages,until,expires,seen,capacity)
            VALUES(?,?,?,?,?,?,1)""",
            (self.public_repo, login, self.public_stages, now+86400, now+30*86400, now)).lastrowid
        db.execute("INSERT INTO pairing(member,device) VALUES(?,?)", (member,key))
        # An operator opt-in, never a request field. No credential until approval.
        if self.public_unlimited:
            db.execute("INSERT INTO trusted_capacity(member,enabled) VALUES(?,1)", (member,))
        db.executemany("DELETE FROM trusted_capacity WHERE member=?", expired)
        db.executemany("DELETE FROM pairing WHERE member=?", expired)
        db.executemany("DELETE FROM members WHERE id=?", expired)
        return dict(approved=False, stages=self.public_stages)

    def control(self, db, action, data, now):
        if action == "direction":
            return assign_direction(db,data,now)
        if action == "status":
            return dict(members=[dict(r,direction=direction(db,r["id"]),reputation=reputation(db,r["id"])) for r in db.execute("""SELECT m.id,repo,login,stages,expires,seen,
                revoked,capacity,credential IS NOT NULL AS joined,until,
                EXISTS(SELECT 1 FROM trusted_capacity WHERE member=m.id) AS trusted_capacity,
                EXISTS(SELECT 1 FROM trusted_capacity WHERE member=m.id AND enabled=1) AS unlimited,
                (SELECT substr(device,1,12) FROM pairing WHERE member=m.id) AS fingerprint,
                (SELECT count(*) FROM jobs WHERE member=m.id) AS used,
                (SELECT count(*) FROM jobs WHERE member=m.id AND state='accepted') AS accepted,
                (SELECT count(*) FROM jobs WHERE member=m.id AND state='rejected') AS rejected,
                (SELECT coalesce(sum(finished-started),0) FROM jobs WHERE member=m.id
                    AND state='accepted') AS seconds FROM members m ORDER BY id DESC""")],
                supply=supply(db,now),leaderboard=leaderboard(db),evidence=evidence_progress(db,now),
                feeds=[dict(r) for r in db.execute("SELECT * FROM feeds")],
                jobs=[dict(r) for r in db.execute("""SELECT id,repo,stage,number,state,member,started,finished,
                    (SELECT reason FROM assessments WHERE job=jobs.id) AS assessment,
                    revision,pr,automatic FROM jobs ORDER BY id DESC LIMIT 100""")])
        if action in ("unlimited", "toggle-limit"):
            member, enabled = data.get("id"), data.get("enabled")
            require(type(member) is int and type(enabled) is bool and isinstance(data.get("repo"), str))
            require(db.execute("""SELECT 1 FROM members WHERE id=? AND repo=? AND revoked=0
                AND credential IS NOT NULL AND expires>?""", (member, data["repo"], now)).fetchone())
            if action == "toggle-limit":
                # The web control key can only toggle an existing local authorization.
                require(db.execute("UPDATE trusted_capacity SET enabled=? WHERE member=?",
                                   (int(enabled), member)).rowcount)
            elif enabled:
                db.execute("INSERT OR REPLACE INTO trusted_capacity(member,enabled) VALUES(?,1)", (member,))
            else:
                db.execute("DELETE FROM trusted_capacity WHERE member=?", (member,))
            return {"ok": True}
        if action == "report":
            row = db.execute("SELECT report FROM jobs WHERE id=?", (data["id"],)).fetchone()
            require(row)
            return {"text": row[0] or ""}
        if action == "approve":
            require(isinstance(data.get("fingerprint"), str) and len(data["fingerprint"]) == 12)
            require(db.execute("""UPDATE members SET credential=(SELECT device FROM pairing WHERE member=members.id)
                WHERE id=? AND revoked=0 AND until>? AND credential IS NULL AND EXISTS
                (SELECT 1 FROM pairing WHERE member=members.id AND substr(device,1,12)=?)""",
                (data["id"], now, data["fingerprint"])).rowcount)
            return {"ok": True}
        if action == "revoke":
            require(db.execute("UPDATE members SET revoked=1,invitation=NULL,credential=NULL WHERE id=?",
                               (data["id"],)).rowcount)
            db.execute("UPDATE jobs SET state='quarantine',finished=? WHERE member=? AND state='running'",
                       (now, data["id"]))
            return {"ok": True}
        if action == "decision":
            state = data["state"]
            require(state in ("accepted", "rejected", "cancelled"))
            row = db.execute("SELECT * FROM jobs WHERE id=?", (data["id"],)).fetchone()
            require(row and (row["state"] == "submitted" if state != "cancelled"
                             else row["state"] in ("quarantine", "queued")))
            db.execute("UPDATE jobs SET state=? WHERE id=?", (state, row["id"]))
            return {"ok": True}
        repo = data["repo"]
        require(isinstance(repo, str) and re.fullmatch(LOGIN + "/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", repo))
        if action in ("invite", "link"):
            stages = data["stages"]
            require(isinstance(stages, list) and stages and all(s in STAGES for s in stages))
            login, cap = ("unpaired" if action == "link" else data["login"]), data["capacity"]
            require(isinstance(login, str) and re.fullmatch(LOGIN, login) and type(cap) is int and 1<=cap<=100)
            token = secrets.token_urlsafe(32)
            member = db.execute("""INSERT INTO members(repo,login,stages,invitation,until,expires,capacity)
                VALUES(?,?,?,?,?,?,?)""", (repo, login.lower(), ",".join(sorted(set(stages))),
                                           None if action == "link" else digest(token), now+(86400 if action == "link" else 1800), now+30*86400, cap))
            if action == "link":
                db.execute("INSERT INTO pairing(member,link) VALUES(?,?)", (member.lastrowid, digest(token)))
                return {"path": f"/join/{repo}/{token}"}
            return {"invitation": token}
        stage = data["stage"]
        require(stage in STAGES)
        if action == "feed":
            require(stage != "fix" and type(data["enabled"]) is bool)
            if data["enabled"]:
                db.execute("INSERT OR IGNORE INTO feeds VALUES(?,?)", (repo, stage))
            else:
                db.execute("DELETE FROM feeds WHERE repo=? AND stage=?", (repo, stage))
                db.execute("DELETE FROM jobs WHERE repo=? AND stage=? AND automatic AND state='queued'",
                           (repo, stage))
            return {"ok": True}
        if action == "sync":
            require(stage != "fix")
            if not db.execute("SELECT 1 FROM feeds WHERE repo=? AND stage=?", (repo,stage)).fetchone():
                return {}
            ids = data["items"]
            require(isinstance(ids, list) and len(ids)<=150 and all(type(i) is int and 0<i<10**9 for i in ids))
            db.execute("DELETE FROM jobs WHERE automatic AND repo=? AND stage=? AND state='queued'", (repo,stage))
            db.executemany("""INSERT OR IGNORE INTO jobs(repo,stage,number,state,created,automatic)
                SELECT ?,?,?,'queued',?,1 WHERE NOT EXISTS (
                    SELECT 1 FROM team_exclusions WHERE repo=? AND stage=? AND number=?)""",
                [(repo,stage,i,data["captured"],repo,stage,i) for i in ids])
            return {}
        require(action == "offer" and type(data["number"]) is int and 0 < data["number"] < 10**9)
        require(db.execute("""INSERT OR IGNORE INTO jobs(repo,stage,number,state,created)
            VALUES(?,?,?,'queued',?)""", (repo,stage,data["number"],now)).rowcount)
        return {"ok": True}

def client_bundle():
    import io
    import zipfile

    stream = io.BytesIO()
    folder = Path(__file__).parent
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
        def add(name, data):
            z.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), data,
                       compress_type=zipfile.ZIP_DEFLATED)
        add("__main__.py", "from promptpilot.team_worker import main\nmain()\n")
        add("promptpilot/__init__.py", "")
        for module in ("team_worker.py", "pool_team.py", "team_limits.py", "team_dashboard.py", "team_providers.py"):
            add("promptpilot/" + module, (folder/module).read_bytes().replace(b"\r\n", b"\n"))
        kit = folder.parent / "tools" / "team-isolated"
        if not kit.is_dir():
            kit = folder / "team-isolated"
        if kit.is_dir():
            for name in ("Dockerfile","team","README.md"):
                add("isolated/"+name,(kit/name).read_text(encoding="utf8"))
    return stream.getvalue()


def landing(url, path, bundle, *, unlimited=False, stages="review"):
    import html
    require(re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?", url))
    link = html.escape(url + path)
    checksum = hashlib.sha256(bundle).hexdigest()
    isolated = ""
    if path == "/join/ivanarama/onebase" and b"isolated/Dockerfile" in bundle:
        isolated = """<details><summary>Отдельный VPS или Docker · Codex</summary>
<p>Для ручного участия без рабочих папок используйте отдельный Linux VPS с Docker.
Скачайте и проверьте файл по SHA-256 ниже. В новой папке извлеките инструкции из клиента.</p>
<pre>unzip pp-team.pyz 'isolated/*'
cat isolated/README.md
sh isolated/team build
sh isolated/team check</pre>
<p>Вход и запуск заданий выполняются отдельно. На сервере остаются данные авторизации.
Не используйте общий VPS с чужими администраторами.</p></details>"""
    intro = ""
    if path.count("/") == 3:
        terms = ("После одобрения вы сами выбираете число заданий. Общего лимита нет. "
                 if unlimited else "После одобрения доступно одно ревью. ")
        intro = (f"<h2>{html.escape(path[6:])} · {html.escape(stages.upper())}</h2>"
                 "<p>Общую ссылку можно пересылать. Каждый компьютер требует отдельного одобрения. "
                 "Сверьте 12 символов кода устройства с владельцем в личной переписке. "
                 "Заявка действует 24 часа. " + terms +
                 "Задания запускаете вы сами.</p>")
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PromptPilot · Подключение к команде</title>
<style>body{{max-width:740px;margin:7vh auto;padding:0 22px;color:#183148;font:17px/1.55 system-ui}}
b,a{{color:#08665c}}pre,code{{overflow-wrap:anywhere;white-space:pre-wrap}}
pre{{padding:18px;background:#edf6f4;border-radius:12px}}</style>
<b>PromptPilot / Команда</b>
<h1>Подключение исполнителя</h1>{intro}
<p>Передайте ссылку на эту страницу своему агенту с просьбой подключить компьютер.
Она не даёт доступа до подтверждения владельцем. Открытие страницы не расходует приглашение.</p>
{isolated}
<h2>Инструкция для агента</h2>
<p>Подключите устройство без запуска задач. Не включайте автозапуск. Используйте отдельную
рабочую среду с Python 3.10+, Git, GitHub CLI и одним из клиентов Codex, Claude Code или OpenCode. Проверьте gh auth status и вход в выбранный клиент.
Не устанавливайте Codex, если участник выбрал другую программу.
Не передавайте пароли, токены и ключи координатору. Не меняйте настройки доступа.</p>
<p>Скачайте <a href="/download/pp-team.pyz">pp-team.pyz</a> из доверенного источника в новую папку.
Проверьте SHA-256 файла по контрольной сумме и запустите команду в этой папке.
В Linux или macOS вместо python можно использовать python3.</p>
<pre>curl -fsS {url}/download/pp-team.pyz -o pp-team.pyz
python -c "import hashlib,pathlib,sys;sys.exit(hashlib.sha256(pathlib.Path('pp-team.pyz').read_bytes()).hexdigest() != '{checksum}')"
python pp-team.pyz --connect {link}</pre>
<p>При ошибке проверки остановитесь. Передайте владельцу только код устройства из терминала.
Дождитесь подтверждения. Клиент покажет путь к профилю и завершится. Не отправляйте файл профиля.</p>
<h2>Как ограничить расход</h2>
<p>Файл <code>~/.promptpilot-team/limits.json</code> хранится у вас. По умолчанию разрешено
до трёх заданий в сутки с 00:00 до 08:00 по часам компьютера. Для Codex по умолчанию нужно больше
50% пятичасового и 70% недельного лимита. Если остаток неизвестен, работа ждёт.
Уже начатая задача может выйти за эти границы. Проверить настройки без получения задач
можно командой <code>python pp-team.pyz --limits</code>.</p>
<h2>Личный кабинет участника</h2>
<p>Если сейчас вне рабочего времени, участник может выбрать «Один раз сейчас» без изменения
расписания. Постоянные часы редактируются в «Настроить часы и лимиты». Агент не должен
самостоятельно расширять разрешённое время или менять резервы.</p>
<p>В кабинете выберите Codex, Claude Code или OpenCode. Для OpenCode укажите provider/model.
Для Claude Code и OpenCode доступно одно ручное задание REVIEW, PLAN или TRIAGE.
По умолчанию без данных о лимитах работа не начнётся. Участник может сам разрешить один
запуск без проверки неизвестного остатка. Не подтверждайте это за него. Отчёт, описание задачи
и публичный код обрабатывает выбранный провайдер. Возможна оплата по его тарифу.</p>
<p>Для подключённого профиля запустите <code>python pp-team.pyz --config "ПУТЬ" --dashboard</code>.
Откройте локальную ссылку из терминала. Не пересылайте её. Задания не запускаются при открытии.
В кабинете доступны история, остатки лимитов, ручной запуск и уведомления через своего бота Telegram.
Для обновления клиента скачайте новый файл по инструкции выше. Сохраните прежний профиль.</p>
<p>Чтобы получать данные о лимитах Claude Code, можно подключить команду
<code>python "ПУТЬ/pp-team.pyz" --claude-statusline</code> к строке состояния Claude Code.
Не перезаписывайте существующую команду участника. Сохраняются только проценты,
сроки сброса и время показания. Снимок годен три минуты и на одно задание.
При отсутствии данных не обещайте автоматическую защиту резерва.</p>
<p>В кабинете доступны разрешённые владельцем предварительные этапы. Для выбора конкретного этапа
укажите <code>--stages review</code>, <code>--stages plan</code> или <code>--stages triage</code>.
FIX не запускается из кабинета. Для него нужны отдельный допуск, собственный форк и согласие на Draft PR.</p>
<p>История этого профиля и остаток заданий без запуска Codex:
<code>python pp-team.pyz --config "ПУТЬ" --history</code>.</p>
<p>Только по просьбе участника подставьте путь к профилю и выполните
<code>python pp-team.pyz --config "ПУТЬ" --once</code> для одного опроса.
Для ручного запуска максимум двух заданий используйте <code>--batch 2</code> вместо <code>--once</code>.
При пустой очереди или недоступном лимите этот режим завершается без ожидания.
Для регулярной работы через Codex участник сам выбирает <code>--auto</code> вместо <code>--once</code>.
Для полной паузы задайте <code>"daily": 0</code>. Не меняйте ограничения без согласия участника.</p>
<p>По умолчанию отправляются только предварительные отчёты. Для FIX необходимо отдельное согласие
пользователя на публикацию Draft PR из его форка и флаг <code>--publish-drafts</code>.
Не добавляйте флаг автоматически. Остановить исполнителя можно через Ctrl+C.</p>
</html>""".encode()


class Gateway(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        pass

    def do_GET(self):
        url = getattr(self.server, "public_url", None)
        if not url:
            self.send_error(404)
            return
        if self.path == "/download/pp-team.pyz":
            mime, body = "application/octet-stream", self.server.bundle
        elif self.server.team.public_repo and self.path in (
                "/join/" + self.server.team.public_repo,
                "/join/" + self.server.team.public_repo.split("/")[1]):
            path = "/join/" + self.server.team.public_repo
            mime, body = "text/html; charset=utf-8", landing(
                url, path, self.server.bundle, unlimited=self.server.team.public_unlimited,
                stages=self.server.team.public_stages)
        elif re.fullmatch("/join/" + LOGIN + r"/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_-]{43}", self.path):
            mime, body = "text/html; charset=utf-8", landing(url, self.path, self.server.bundle)
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        auth = self.headers.get("Authorization", "")
        if (self.path not in ("/team/v1/pair", "/team/v1/join", "/team/v1/claim", "/team/v1/beat",
                              "/team/v1/submit", "/team/v1/fail", "/team/v1/history")
                or not auth.startswith("Bearer ") or self.headers.get("Transfer-Encoding")):
            self.send_error(403)
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            require(0 < n <= 32768)
            data = json.loads(self.rfile.read(n))
            require(isinstance(data, dict))
            result = self.server.team.call(self.path.split("/")[-1], data, bearer=auth[7:])
            body = json.dumps(result).encode()
        except PermissionError:
            self.send_error(403)
            return
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError, sqlite3.Error):
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description="External team API behind an HTTPS reverse proxy")
    parser.add_argument("--data", type=Path, default=Path.home()/".promptpilot-team"/"team.sqlite")
    parser.add_argument("--port", type=int, default=8742)
    parser.add_argument("--public-url", default=os.environ.get("PP_TEAM_PUBLIC_URL"))
    parser.add_argument("--wireguard", action="store_true", help="Only accept 10.0.0.1 on 10.0.0.2")
    args = parser.parse_args()
    if os.name == "posix":
        os.umask(0o077)
    class Listener(ThreadingHTTPServer):
        def verify_request(self, request, client_address):
            return client_address[0] == ("10.0.0.1" if args.wireguard else "127.0.0.1")

    with Listener(("10.0.0.2" if args.wireguard else "127.0.0.1", args.port), Gateway) as server:
        if args.public_url:
            server.public_url = args.public_url.rstrip("/")
            require(re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?", server.public_url))
            server.bundle = client_bundle()
        server.team = Team(args.data, public_repo=os.environ.get("PP_TEAM_PUBLIC_REPO") or None,
                           public_unlimited=os.environ.get("PP_TEAM_PUBLIC_UNLIMITED") == "1",
                           advisory=os.environ.get("PP_TEAM_PUBLIC_ADVISORY") == "1")
        server.serve_forever()


if __name__ == "__main__":
    main()
