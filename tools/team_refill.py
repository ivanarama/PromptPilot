"""Opt-in, read-only OneBase bug verification. Only the owner scheduler runs this."""
import inspect
import json
import re
import subprocess
import time

REPO = "ivanarama/onebase"


def manage(db, candidates=None, *, coordinator=False):
    repo = "ivanarama/onebase"
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS team_prechecks(job INTEGER PRIMARY KEY)")
        now = int(time.time())
        db.execute("CREATE TABLE IF NOT EXISTS team_precheck_service(repo TEXT PRIMARY KEY, seen INTEGER)")
        if coordinator:
            db.execute("INSERT OR REPLACE INTO team_precheck_service VALUES(?,?)",(repo,now))
        elif candidates is None and db.execute("""SELECT 1 FROM team_precheck_service
                WHERE repo=? AND seen BETWEEN ? AND ?""",(repo,now-360,now)).fetchone():
            return {}
        # Expired and excluded automatic snapshots are never eligible to claim.
        db.execute("""UPDATE jobs SET state='cancelled',finished=? WHERE repo=? AND state='queued'
            AND member IS NULL AND automatic=1 AND (created<=? OR EXISTS
            (SELECT 1 FROM team_exclusions x WHERE x.repo=jobs.repo AND x.stage=jobs.stage AND x.number=jobs.number))""",
            (now,repo,now-300))
        db.execute("""UPDATE jobs SET state='cancelled',finished=? WHERE repo=? AND state='queued'
            AND member IS NULL AND id IN (SELECT job FROM team_prechecks)
            AND (created<? OR NOT EXISTS(SELECT 1 FROM feeds WHERE repo=? AND stage='triage'))""",
            (now,repo,now-1800,repo))
        if not db.execute("SELECT 1 FROM feeds WHERE repo=? AND stage='triage'",(repo,)).fetchone():
            return {}
        # Keep a small buffer for returning contributors. No volunteers in a
        # day means no background GitHub reads for this feed.
        # Size the quiet buffer for the last week's distinct volunteers, but only
        # poll when someone checked in during the last day. Devices share a login.
        people,recent,weekly=db.execute("""SELECT count(CASE WHEN last_seen>? THEN 1 END),
             count(CASE WHEN last_seen>? THEN 1 END),count(*) FROM
             (SELECT max(seen) AS last_seen FROM members
              WHERE repo=? AND revoked=0 AND expires>? AND seen>?
              AND credential IS NOT NULL AND ','||stages||',' LIKE '%,triage,%'
              GROUP BY lower(login))""",(now-86400,now-3600,repo,now,now-7*86400)).fetchone()
        if not people:
            return {}
        active=db.execute("""SELECT count(*) FROM jobs j WHERE repo=? AND stage='triage' AND state='queued'
             AND NOT EXISTS (SELECT 1 FROM team_exclusions x WHERE x.repo=j.repo AND x.stage=j.stage AND x.number=j.number)""",(repo,)).fetchone()[0]
        target=min(20,max(3,weekly,5*recent))
        if active >= target:
            return {}
        if candidates is None and not recent:
            db.execute("CREATE TABLE IF NOT EXISTS team_precheck_polls(repo TEXT PRIMARY KEY, checked INTEGER)")
            if not db.execute("""INSERT INTO team_precheck_polls VALUES(?,?)
                       ON CONFLICT(repo) DO UPDATE SET checked=excluded.checked
                       WHERE checked<=? OR checked>?""",(repo,now,now-900,now)).rowcount:
                return {}
        skip = {r[0] for r in db.execute("""SELECT number FROM jobs WHERE repo=? AND
                    (state!='cancelled' OR (member IS NOT NULL AND finished>?))
                    UNION SELECT number FROM team_exclusions WHERE repo=?""",(repo,now-86400,repo))}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fix_board'").fetchone():
            skip.update(r[0] for r in db.execute("SELECT number FROM fix_board WHERE repo=?", (repo,)))
        if candidates is None:
            return dict(skip=sorted(skip),needed=target-active)
        added=[]
        for n in candidates:
            if type(n) is not int or n<=0 or n in skip:
                continue
            job=db.execute("""INSERT OR IGNORE INTO jobs(repo,stage,number,state,created)
                              VALUES(?,'triage',?,'queued',?)""",(repo,n,now))
            if job.rowcount:
                db.execute("INSERT INTO team_prechecks VALUES(?)",(job.lastrowid,))
                added.append(n)
                skip.add(n)
            if len(added)+active>=target:
                break
        return dict(added=added)


def eligible(issue):
    labels={v["name"] for v in issue["labels"]}
    return (issue["state"]=="open" and not issue.get("pull_request") and not issue["assignees"]
            and {"bug","ready-fix"} <= labels and labels <= {"bug","ready-fix","enhancement","approved","queue:p0","queue:p1","queue:p2"}
            and not re.search(r"парол|токен|авториза|уязвим|безопасн|секрет|сесси|\bCI\b|аудит|deploy|skills|скил|DSN",
                              issue["title"],re.I))


def has_source(item, comments):
    # The client reads both the issue and selected discussion, including UI code.
    selected = comments if len(comments) <= 5 else comments[:3] + comments[-2:]
    texts = [(item.get("body") or "")[:15000]] + [(c.get("body") or "")[:3000] for c in selected]
    return any(re.search(r"\b(?:internal|cmd)/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(?:go|js):[1-9]\d{0,5}\b", t) for t in texts)


def review_buffer(db, checked=None, *, coordinator=False, advisory=None, conflicts=()):
    """A catalog nominates PRs. Only a fresh public GitHub read renews an offer."""
    repo = 'ivanarama/onebase'
    now = int(time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM feeds WHERE repo=? AND stage='review'", (repo,)).fetchone():
            return []
        if coordinator:
            # The timer attaches the coordinator's catalog read-only.
            occupied = {r[0] for r in db.execute(
                "SELECT number FROM pool.runs WHERE repo=? AND finished IS NULL", (repo,))}
            # An automatic offer can outlive a base change. Leave assigned work,
            # manual offers and the internal maintenance catalog untouched.
            occupied.update(conflicts)
            db.executemany("""UPDATE jobs SET state='cancelled',finished=?
                WHERE repo=? AND number=? AND stage='review' AND automatic=1
                  AND state='queued' AND member IS NULL""", [(now,repo,n) for n in conflicts])
            # A signed reviewer may have bound since the previous refresh.
            # Withdraw only unclaimed automatic offers. Never interrupt a contributor.
            db.execute("""UPDATE jobs SET state='cancelled', finished=?
                WHERE repo=? AND stage='review' AND state='queued' AND automatic=1
                AND member IS NULL AND number IN (SELECT number FROM pool.runs
                    WHERE repo=? AND finished IS NULL AND number IS NOT NULL)""", (now,repo,repo))
        else:
            occupied = set()
            if (checked is None and db.execute("""SELECT 1 FROM sqlite_master
                    WHERE type='table' AND name='team_review_service'""").fetchone()
                    and db.execute("SELECT 1 FROM team_review_service WHERE repo=? AND seen BETWEEN ? AND ?",
                                   (repo,now-360,now)).fetchone()):
                return []
        row = db.execute("SELECT captured,entries FROM catalog WHERE repo=?", (repo,)).fetchone()
        if not row or not now-21600 < row[0] <= now:
            return []
        catalog = json.loads(row[1])
        candidates = catalog.get('review') or []
        if coordinator and advisory and catalog.get('review') == [] and now-row[0] < 900:
            # The integration lane can have no executable work even though
            # independent PRs are available for advisory, read-only reports.
            # Never use a different node's diagnostics or an earlier scan.
            intake = db.execute("""SELECT i.report FROM pool.catalog c JOIN pool.intake i
                ON c.producer=i.name AND c.captured=i.captured
                WHERE c.repo=? AND c.captured=?""", (repo, row[0])).fetchone()
            if intake:
                stages = json.loads(intake[0])['stages']
                occupied.update(abs(item[0]) for stage in ('human','ship','merge')
                                for item in stages.get(stage, {}).get('items', []))
                candidates = [item[0] for item in stages.get('review', {}).get('items', [])
                              if item[0] in advisory]
        result = []
        for n in candidates:
            if type(n) is not int or not 0 < n < 10**9 or n in occupied:
                continue
            if db.execute("""SELECT 1 FROM team_exclusions WHERE repo=? AND number=?
                UNION ALL SELECT 1 FROM jobs WHERE repo=? AND number=? AND state!='cancelled'
                AND NOT(stage='review' AND automatic=1 AND state='queued' AND member IS NULL AND created<=?)
                UNION ALL SELECT 1 FROM jobs WHERE repo=? AND number=? AND member IS NOT NULL
                AND state='cancelled' AND finished>?""",(repo,n,repo,n,now-135,repo,n,now-86400)).fetchone():
                continue
            if checked is None:
                result.append(n)
            elif n in checked[1] and now-90 < checked[0] <= now:
                updated = db.execute("""UPDATE jobs SET created=? WHERE repo=? AND number=? AND stage='review'
                    AND state='queued' AND automatic=1 AND member IS NULL""",(checked[0],repo,n)).rowcount
                if not updated:
                    db.execute("""INSERT INTO jobs(repo,stage,number,state,created,automatic)
                        VALUES(?,'review',?,'queued',?,1)""",(repo,n,checked[0]))
                result.append(n)
        return result[:12]


def renew_reviews(host, github):
    def send(checked=None):
        code = ("import sqlite3,time,json\n" + inspect.getsource(review_buffer) +
                "\ndb=sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True)\n"
                "db.execute(\"ATTACH DATABASE 'file:/home/orangepi/.promptpilot-pool/pool.sqlite?mode=ro' AS pool\")\n"
                "print(json.dumps(review_buffer(db,"+repr(checked)+")))\n")
        return json.loads(subprocess.check_output(
            ["ssh","-o","BatchMode=yes","-o","ConnectTimeout=8",host,"python3 -B -"],
            input=code.encode(),timeout=20,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)))
    return offer_reviews(send,github)


def offer_reviews(send, github, *, advisory=None):
    wanted = set(send())
    if not wanted:
        return []
    stamp = int(time.time())
    pulls = []
    for page in range(1, 6):
        rows = github("repos/"+REPO+"/pulls?state=open&per_page=100&page="+str(page))
        pulls.extend(rows)
        if len(rows)<100 or wanted <= {p['number'] for p in pulls}:
            break
    if len({p['number'] for p in pulls}) != len(pulls):
        return []
    verified = [p['number'] for p in pulls if p['number'] in wanted and p['state']=='open'
                and p['draft'] is False and p['base']['ref']=='main'
                and p['base']['repo']['full_name']==REPO and p['base']['repo']['private'] is False
                and p['head']['repo'] and p['head']['repo']['full_name']==REPO
                and p['user']['login']==REPO.split('/')[0] and p['labels']==[]
                and (not advisory or p['number'] not in advisory or
                     (p['head'].get('sha')==advisory[p['number']] and p.get('assignees')==[]
                      and p.get('locked') is False))]
    return send((stamp,verified)) if verified else []


def advisory_heads(mirror, now):
    if (not mirror or mirror.get('repo') != REPO or mirror.get('mode') != 'app'
            or mirror.get('failure') or not 0 <= now - mirror.get('captured', 0) < 900
            or mirror.get('scanned') is None or mirror['scanned'] != mirror.get('generation')):
        return {}
    return {row['number']: row['head'] for row in mirror['rows'].values()
            if row.get('pr') and row.get('draft') is False and row.get('labels') == []
            and not row.get('review') and row.get('ci') == 'SUCCESS'
            and row.get('merge_state') in ('CLEAN', 'BEHIND')
            and re.fullmatch('[a-f0-9]{40}', row.get('head') or '')}


def coordinator_reviews(db, github, pool_path, mirror=None):
    if __package__:
        from promptpilot import pool_routing
    else:
        import pool_routing
    db.execute("ATTACH DATABASE ? AS pool", (pool_path.resolve().as_uri()+"?mode=ro",))
    try:
        now=int(time.time())
        advisory=advisory_heads(mirror, now)
        conflicts = pool_routing.external_review_conflicts(mirror,REPO,now)
        def send(checked=None):
            return review_buffer(db,checked,coordinator=True,advisory=advisory,conflicts=conflicts)
        result=offer_reviews(send,github,advisory=advisory)
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS team_review_service(repo TEXT PRIMARY KEY,seen INTEGER)")
            db.execute("INSERT OR REPLACE INTO team_review_service VALUES(?,?)",(REPO,int(time.time())))
        return result
    finally:
        db.execute("DETACH DATABASE pool")


def refill(host, github):
    def send(candidates=None):
        code=("import sqlite3,time,json\n"+inspect.getsource(manage)+
              "\nwith sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True) as db:\n"+
              " print(json.dumps(manage(db,"+repr(candidates)+")))")
        return json.loads(subprocess.check_output(
            ["ssh","-o","BatchMode=yes","-o","ConnectTimeout=8",host,"python3 -B -"],
            input=code.encode(),timeout=25,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)))
    from pathlib import Path
    cursor=Path(__file__).with_name('offer_cursor.txt')
    policy=cursor.with_name("team_fix_board.policy.json")
    reserve=json.loads(policy.read_text(encoding="utf-8-sig")).get("reserve", []) if policy.is_file() else []
    return offer_prechecks(send, github, cursor, reserve)


def approved_precheck(item, number, updated):
    """Explicit, revision-pinned nominations for independent, read-only TRIAGE."""
    labels = {x["name"] for x in item["labels"]}
    return (item["number"] == number and item["state"] == "open"
            and item.get("updated_at") == updated and not item.get("pull_request")
            and item.get("assignees") == [] and item.get("locked") is False
            and "approved" in labels and len(labels & {"bug", "enhancement"}) == 1
            and len(labels & {"decision:1", "decision:2"}) == 1
            and labels <= {"bug", "enhancement", "approved", "decision:1", "decision:2",
                           "queue:p1", "queue:p2", "queue:p3"}
            and not re.search(r"парол|токен|авториза|уязвим|безопасн|секрет|сесси|аудит|deploy|skills|скил|DSN|\bCI\b",
                              item["title"], re.I))


def nominated_checks(send, github, state, cursor, nominated, budget):
    if not nominated or budget < 2:
        return [], budget
    if (not isinstance(nominated, dict) or len(nominated) > 100 or
            not all(re.fullmatch(r"[1-9]\d{0,8}", n) and isinstance(t, str)
                    and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", t)
                    for n, t in nominated.items())):
        raise ValueError("invalid precheck nominations")
    base = "repos/" + REPO
    eligible_ids = [int(k) for k in nominated if int(k) not in state["skip"]]
    if not eligible_ids:
        return [], budget
    marker = cursor.with_name(cursor.name + ".approved")
    previous = int(marker.read_text()) if marker.exists() else 0
    ordered = sorted(eligible_ids, key=lambda n: (n >= previous, -n))
    added = []
    for n in ordered[:budget-1]:  # Keep at least one slot for regular discovery.
        marker.write_text(str(n))
        budget -= 1
        path = base + "/issues/" + str(n)
        stamp = nominated[str(n)]
        item = github(path)
        if not approved_precheck(item, n, stamp):
            continue
        linked = github("search/issues?q=repo:" + REPO + "+is:pr+is:open+in:body+%23" + str(n))
        if (linked["incomplete_results"] or linked["total_count"]
                or any(github(base+"/git/matching-refs/heads/"+s+"/"+str(n)) for s in ("fix", "plan"))):
            continue
        comments = github(path+"/comments?per_page=30")
        if (len(comments) == item.get("comments") and has_source(item, comments)
                and approved_precheck(github(path), n, stamp)):
            added.extend(send([n]).get("added", []))
            if len(added) >= state["needed"]:
                break
    return added, budget


def offer_prechecks(send, github, cursor, reserve, budget=14, *, nominated=None):
    state=send()
    if "skip" not in state:
        return []
    base="repos/"+REPO
    if github(base)["private"] is not False:
        return []
    state["skip"].extend(reserve)
    offers, budget = nominated_checks(send, github, state, cursor, nominated, budget)
    if len(offers) >= state["needed"]:
        return offers
    last=int(cursor.read_text()) if cursor.exists() else 0
    items=[]
    for page in range(1,6):
        rows=github(base+"/issues?state=open&labels=bug,ready-fix&per_page=100&page="+str(page))
        items.extend(rows)
        if len(rows)<100:break
    items.sort(key=lambda i:(i['number']>=last,-i['number']))
    for item in items:
        n=item["number"]
        if n in state["skip"] or not eligible(item):
            continue
        if not budget:
            break
        budget -= 1
        cursor.write_text(str(n))
        linked=github("search/issues?q=repo:"+REPO+"+is:pr+is:open+in:body+%23"+str(n))
        if linked["incomplete_results"] or linked["total_count"]:
            continue
        if github(base+"/git/matching-refs/heads/fix/"+str(n)):
            continue
        comments=github(base+"/issues/"+str(n)+"/comments?per_page=30")
        if not has_source(item, comments):
            continue
        if eligible(github(base+"/issues/"+str(n))):
            offers.extend(send([n]).get('added',[]))
        if len(offers)>=state['needed']:
            break
    return offers

if __name__ == "__main__":
    import argparse
    from pathlib import Path
    from team_accept import github
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[\w][\w.@-]*", args.host):
        parser.error("invalid host")
    if Path(__file__).with_name("enable-prechecks").is_file():
        try:
            outcome = refill(args.host, github)
        except Exception as exc:
            outcome = type(exc).__name__
            raise
        finally:
            with Path(__file__).with_name("refill.log").open("a", encoding="utf8") as log:
                print(time.strftime("%Y-%m-%d %H:%M:%S"), outcome, file=log)
