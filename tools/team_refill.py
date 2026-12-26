"""Opt-in, read-only OneBase bug verification. Only the owner scheduler runs this."""
import inspect
import json
import re
import subprocess
import time
import sqlite3

REPO = "ivanarama/onebase"


def manage(db, candidates=None):
    repo = "ivanarama/onebase"
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS team_prechecks(job INTEGER PRIMARY KEY)")
        now = int(time.time())
        # Discard only old, unclaimed supplemental offers. No changes to ordinary queues.
        db.execute("""UPDATE jobs SET state='cancelled',finished=? WHERE repo=? AND state='queued'
            AND member IS NULL AND id IN (SELECT job FROM team_prechecks)
            AND (created<? OR NOT EXISTS(SELECT 1 FROM feeds WHERE repo=? AND stage='triage'))""",
            (now,repo,now-1800,repo))
        if not db.execute("SELECT 1 FROM feeds WHERE repo=? AND stage='triage'",(repo,)).fetchone():
            return {}
        if not db.execute("""SELECT 1 FROM members WHERE repo=? AND revoked=0 AND expires>?
             AND seen>? AND credential IS NOT NULL AND ','||stages||',' LIKE '%,triage,%'""",
             (repo,now,now-3600)).fetchone():
            return {}
        if db.execute("""SELECT 1 FROM jobs j WHERE repo=? AND state='queued' AND stage!='fix'
             AND (automatic=0 OR created>?) AND NOT EXISTS (SELECT 1 FROM team_exclusions x
             WHERE x.repo=j.repo AND x.number=j.number AND x.stage=j.stage)""",(repo,now-300)).fetchone():
            return {}
        active = db.execute("""SELECT count(*) FROM jobs WHERE id IN (SELECT job FROM team_prechecks)
                            AND state IN ('running','submitted','quarantine')""").fetchone()[0]
        if active >= 2:
            return {}
        skip = {r[0] for r in db.execute("""SELECT number FROM jobs WHERE repo=? AND
                    (state!='cancelled' OR (member IS NOT NULL AND finished>?))
                    UNION SELECT number FROM team_exclusions WHERE repo=?""",(repo,now-86400,repo))}
        if candidates is None:
            return dict(skip=sorted(skip))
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
            if len(added)+active>=2:
                break
        return dict(added=added)


def eligible(issue):
    labels={v["name"] for v in issue["labels"]}
    return (issue["state"]=="open" and not issue.get("pull_request") and not issue["assignees"]
            and {"bug","ready-fix"} <= labels and labels <= {"bug","ready-fix","enhancement","approved"}
            and not re.search(r"парол|токен|авториза|уязвим|безопасн|секрет|сесси|\bCI\b|аудит|deploy|skills|скил|DSN",
                              issue["title"],re.I))


def refill(host, github):
    def send(candidates=None):
        code=("import sqlite3,time,json\n"+inspect.getsource(manage)+
              "\nwith sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True) as db:\n"+
              " print(json.dumps(manage(db,"+repr(candidates)+")))")
        return json.loads(subprocess.check_output(
            ["ssh","-o","BatchMode=yes","-o","ConnectTimeout=8",host,"python3 -B -"],
            input=code.encode(),timeout=25,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)))
    state=send()
    if "skip" not in state:
        return []
    base="repos/"+REPO
    if github(base)["private"] is not False:
        return []
    offers=[]
    items=github(base+"/issues?state=open&labels=bug,ready-fix&per_page=100")
    budget=8
    for item in items:
        n=item["number"]
        if n in state["skip"] or not eligible(item):
            continue
        if not budget:
            break
        budget -= 1
        linked=github("search/issues?q=repo:"+REPO+"+is:pr+is:open+in:body+%23"+str(n))
        if linked["incomplete_results"] or linked["total_count"]:
            continue
        if github(base+"/git/matching-refs/heads/fix/"+str(n)):
            continue
        comments=github(base+"/issues/"+str(n)+"/comments?per_page=30")
        if not any(re.search(r"(?:internal|cmd)/[\w./-]+\.go:\d+",c["body"] or "") for c in comments):
            continue
        if eligible(github(base+"/issues/"+str(n))):
            offers.append(n)
        if len(offers)==2:
            break
    return send(offers).get("added",[]) if offers else []
