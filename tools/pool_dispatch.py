"""OneBase coordinator timer. GitHub access is read only. Never execute contributor code."""
import json
import sqlite3
import time
from pathlib import Path

if __package__:
    from . import team_fix_board as board
    from promptpilot import pool_github
else:
    import team_fix_board as board
    import pool_github

ROOT=Path.home()/'.promptpilot-pool'
GITHUB=Path.home()/'.promptpilot-github'
DB=Path('/var/lib/promptpilot-team/team.sqlite')
REPO=board.REPO


def status(p, sha):
    if not p or not p.get('pr'):
        return 'verify'
    if p.get('head')!=sha:
        return 'changed'
    if set(p.get('labels',[])) & {'manual','hold','needs-decision'}:
        return 'hold'
    if 'changes-requested' in p.get('labels',[]) or p.get('review')=='CHANGES_REQUESTED':
        return 'revision'
    if p.get('draft') is False:
        return 'review'
    if p.get('merge_state')=='DIRTY':
        return 'conflict'
    if p.get('ci') in ('FAILURE','ERROR'):
        return 'failure'
    if p.get('ci')=='SUCCESS':
        return 'sync' if p.get('merge_state')=='BEHIND' else 'audit'
    return 'ci' if p.get('ci') else 'approval'


def project(db, source, now):
    if (not source or source.get('repo')!=REPO or source.get('mode')!='app'
            or source.get('failure') or not 0<=now-source.get('captured',0)<1200):
        return {}
    result={}
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS team_delivery(
                   job INTEGER PRIMARY KEY,pr INTEGER,revision TEXT,phase TEXT,checked INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS team_attention(
                   job INTEGER PRIMARY KEY,revision TEXT,phase TEXT,checked INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS team_acceptance(
                   job INTEGER,pr INTEGER,revision TEXT,decision TEXT,note TEXT,checked INTEGER,
                   PRIMARY KEY(job,pr,revision))""")
        for job,pr,sha in db.execute("""SELECT id,pr,revision FROM jobs WHERE repo=? AND stage='fix'
                  AND state='submitted' AND pr IS NOT NULL""",(REPO,)).fetchall():
            if pr in source.get('changed',[]):
                continue
            phase=status(source['rows'].get(str(pr)),sha)
            decision=db.execute("""SELECT decision FROM team_acceptance WHERE job=? AND pr=?
                                AND revision=?""",(job,pr,sha)).fetchone()
            if decision and phase in ('sync','audit','failure'):
                if decision[0]=='revision' or (decision[0]=='ci_fix' and phase=='failure'):
                    phase='revision'
                elif decision[0]=='owner' and phase!='failure':
                    phase='owner'
            if phase in ('sync','audit') and db.execute("""SELECT 1 FROM team_attention
                    WHERE job=? AND revision=? AND phase=? AND checked BETWEEN ? AND ?""",
                    (job,sha,phase,now-3600,now)).fetchone():
                phase='owner'
            db.execute("INSERT OR REPLACE INTO team_delivery VALUES(?,?,?,?,?)",
                       (job,pr,sha,phase,source['captured']))
            result[pr]=phase
    return result


def refill(db, policy, now, lookup):
    def call(action,data):
        return board.transact(db,REPO,action,data)
    rows={r['number']:r for r in call('read',{})}
    retry=policy.get('retry',{})
    extra=board.reserve_issues(rows,policy,retry,now)
    errors=[]
    for n in list(extra)+[n for n,r in rows.items() if r['phase']=='open' and n in policy['reserve']
                          and r['valid']<now+600]:
        try:
            slot=lookup(n)
            if slot and call('list',slot):
                retry.pop(str(n),None)
            elif not slot:
                if n in rows:
                    call('close',rows[n])
                retry[str(n)]=now+1800
        except Exception:
            errors.append(n)
    return dict(errors=errors,retry=retry,open=[r['number'] for r in call('read',{})
                if r['phase']=='open' and r['valid']>now])


def main():
    now=int(time.time())
    policy=json.loads((ROOT/'delivery-policy.json').read_text(encoding='utf-8-sig'))
    out=ROOT/'dispatch.json'
    last=json.loads(out.read_bytes()) if out.exists() else {}
    gateway=pool_github.Gateway(GITHUB)
    if gateway.repo!=REPO or not gateway.app:
        raise ValueError('unbound GitHub App')
    def read(path,*args):
        if args or (path != 'repos/'+REPO and not path.startswith(
                ('repos/'+REPO+'/', 'search/issues?q=repo:'+REPO+'+'))):
            raise ValueError('unexpected endpoint')
        return pool_github.api(path,gateway.access())[0]
    board.gh=read
    with sqlite3.connect(DB.as_uri()+'?mode=rw',uri=True,timeout=6) as db:
        projections=project(db,gateway.cache,now)
        report=refill(db,dict(policy,retry=last.get('retry',{})),now,board.eligible)
        if policy.get('prechecks') is True:
            if __package__:
                from . import team_refill
            else:
                import team_refill
            try:
                report['reviews']=team_refill.coordinator_reviews(db,read,ROOT/'pool.sqlite',gateway.cache)
            except Exception as exc:
                report['review_error']=type(exc).__name__
            if policy.get('advisory_plans'):
                try:
                    report['plans']=team_refill.coordinator_plans(
                        db,read,ROOT/'pool.sqlite',policy['advisory_plans'])
                except Exception as exc:
                    report['plan_error']=type(exc).__name__
            try:
                def send(candidates=None):
                    return team_refill.manage(db,candidates,coordinator=True)
                report['prechecks']=team_refill.offer_prechecks(
                    send,read,ROOT/'precheck_cursor.txt',policy['reserve'],budget=4)
            except Exception as exc:
                # Keep the independent FIX board available. The next tick can retry.
                report['precheck_error']=type(exc).__name__
                with db:
                    for table in ('team_precheck_service', 'team_precheck_polls'):
                        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
                            db.execute("DELETE FROM "+table+" WHERE repo=?",(REPO,))
    report.update(at=now,repo=REPO,phases=projections)
    tmp=out.with_suffix('.tmp')
    tmp.write_text(json.dumps(report))
    tmp.replace(out)
    print('open',len(report['open']),'tracked',len(projections),'errors',report['errors'])
    return int(bool(report['errors']))


if __name__=='__main__':
    raise SystemExit(main())
