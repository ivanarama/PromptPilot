"""Owner-side scheduler for the explicit reserve and opt-in, triaged UI bugs."""
import argparse
import inspect
import json
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = 'ivanarama/onebase'
STOP_GRACE = 180  # The remote transaction also enforces this minimum independently.


def transact(db, repo, action, data):
    # This function is also sent to the coordinator by remote(). An early
    # STOP can release the worker, never the held issue or its board slot.
    import re

    def stoppable(report):
        if report == 'Execution stopped: fix:stop':
            return 1
        return int(bool(re.fullmatch(
            r'Execution stopped: STOP (?:INSUFFICIENT_CONTEXT|TEST_BLOCKED)\n'
            r'phase=validate prepare=[0-9]{1,6}\.[0-9]{2}s codex=[0-9]{1,6}\.[0-9]{2}s '
            r'validate=[0-9]{1,6}\.[0-9]{2}s total=[0-9]{1,6}\.[0-9]{2}s', report or '')))

    db.create_function('pp_stoppable', 1, stoppable)
    db.row_factory = sqlite3.Row
    now = int(time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS team_acceptance(
            job INTEGER,pr INTEGER,revision TEXT,decision TEXT,note TEXT,checked INTEGER,
            PRIMARY KEY(job,pr,revision))""")
        if action=='attention':
            db.execute("""CREATE TABLE IF NOT EXISTS team_attention(
                       job INTEGER PRIMARY KEY,revision TEXT,phase TEXT,checked INTEGER)""")
            if data['phase'] not in ('sync','audit'):
                return False
            return db.execute("""INSERT OR REPLACE INTO team_attention
                SELECT j.id,j.revision,d.phase,? FROM jobs j JOIN team_delivery d
                ON d.job=j.id AND d.revision=j.revision AND d.pr=j.pr AND d.phase=?
                WHERE j.repo=? AND j.stage='fix' AND j.state='submitted'
                AND j.id=? AND j.revision=? AND j.pr=? AND d.checked BETWEEN ? AND ?""",
                (now,data['phase'],repo,data['job'],data['revision'],data['pr'],now-1800,now)).rowcount==1
        if action=='phases':
            return [dict(r) for r in db.execute("""SELECT d.job,d.pr,d.revision,d.phase FROM team_delivery d
                     JOIN jobs j ON j.id=d.job AND j.revision=d.revision AND j.pr=d.pr
                     WHERE j.repo=? AND j.stage='fix' AND j.state='submitted' AND d.checked BETWEEN ? AND ?""",
                    (repo,now-1800,now))]
        if action == 'read':
            db.execute("""CREATE TABLE IF NOT EXISTS team_sync_history(
                       job INTEGER,previous TEXT,head TEXT,base TEXT,observed INTEGER,
                       PRIMARY KEY(job,previous))""")
            return [dict(r) for r in db.execute("""SELECT b.*,j.state AS job_state,j.started,m.login,j.pr,j.revision,
                j.finished,pp_stoppable(j.report) AS legacy_stop,
                s.previous AS sync_previous,s.base AS sync_base,a.decision AS acceptance
                FROM fix_board b LEFT JOIN jobs j ON j.id=b.job AND j.member=b.member
                AND j.repo=b.repo AND j.number=b.number AND j.stage='fix'
                LEFT JOIN team_sync_history s ON s.job=j.id AND s.head=j.revision
                LEFT JOIN team_acceptance a ON a.job=j.id AND a.revision=j.revision AND a.pr=j.pr
                LEFT JOIN members m ON m.id=j.member AND m.repo=b.repo AND m.revoked=0
                WHERE b.repo=?""", (repo,))]
        n = data['number']
        args = (repo, n)
        if action == 'list':
            if 'auto_target' in data:
                target = data['auto_target']
                if (type(target) is not int or not 1 <= target <= 10
                        or db.execute("""SELECT count(*) FROM fix_board WHERE repo=?
                                      AND phase='open' AND valid>?""", (repo,now)).fetchone()[0] >= target
                        or db.execute("""SELECT 1 FROM fix_board WHERE repo=? AND number=?
                              UNION ALL SELECT 1 FROM jobs WHERE repo=? AND number=? AND
                              (stage='fix' OR state IN ('running','quarantine','queued')) LIMIT 1""",
                                      (*args,*args)).fetchone()):
                    return False
            if db.execute("""SELECT 1 FROM team_exclusions WHERE repo=? AND number=?
                    UNION ALL SELECT 1 FROM jobs WHERE repo=? AND number=? AND stage='fix'
                    AND state!='cancelled' LIMIT 1""", (*args,*args)).fetchone():
                return False
            db.execute("""INSERT INTO fix_board(repo,number,title,stamp,valid) VALUES(?,?,?,?,?)
              ON CONFLICT(repo,number) DO UPDATE SET title=excluded.title,stamp=excluded.stamp,
              valid=excluded.valid WHERE phase='open'""", (*args,data['title'],data['stamp'],now+1800))
            return True
        row = db.execute("SELECT * FROM fix_board WHERE repo=? AND number=?",args).fetchone()
        if not row or (row['phase'],row['requested'],row['member']) != (
                data['phase'],data['requested'],data['member']):
            return False
        if action in ('acceptance','confirmed_revision') and row['phase']=='taken':
            decision,note=data['decision'],data['note']
            if (decision not in ('owner','revision','ci_fix') or not isinstance(note,str)
                    or not 0<len(note)<=320 or not note.isprintable()
                    or not row['hold_event'] or any(row[k]!=data[k] for k in ('job','hold_event','held_stamp'))):
                return False
            if action=='confirmed_revision':
                # Only the trusted owner process may replace its own technical
                # deferral. Never turn a dashboard report into approval.
                if decision!='revision' or data.get('acceptance')!='owner':
                    return False
                return db.execute("""UPDATE team_acceptance SET decision='revision',note=?,checked=?
                    WHERE job=? AND pr=? AND revision=? AND decision='owner'
                    AND note IN ('path or binary','independent review')
                    AND EXISTS(SELECT 1 FROM jobs j JOIN members m ON j.member=m.id AND m.repo=j.repo
                        JOIN team_delivery d ON d.job=j.id AND d.pr=j.pr AND d.revision=j.revision
                        WHERE j.repo=? AND j.number=? AND j.stage='fix' AND j.state='submitted'
                        AND j.id=team_acceptance.job AND j.pr=team_acceptance.pr
                        AND j.revision=team_acceptance.revision AND j.member=?
                        AND m.login=? AND m.revoked=0 AND m.expires>? AND ','||m.stages||',' LIKE '%,fix,%'
                        AND d.phase='owner' AND d.checked BETWEEN ? AND ?
                        AND NOT EXISTS(SELECT 1 FROM team_exclusions WHERE repo=j.repo AND number=j.number))""",
                    (note,now,row['job'],data['pr'],data['revision'],repo,n,row['member'],
                     data['login'],now,now-1800,now)).rowcount==1
            return db.execute("""INSERT INTO team_acceptance
                SELECT j.id,j.pr,j.revision,?,?,? FROM jobs j JOIN members m ON j.member=m.id
                WHERE j.repo=? AND j.number=? AND j.stage='fix' AND j.state='submitted'
                AND j.id=? AND j.pr=? AND j.revision=? AND j.member=?
                AND m.repo=j.repo AND m.login=? AND m.revoked=0 AND m.expires>?
                AND ','||m.stages||',' LIKE '%,fix,%'
                AND NOT EXISTS(SELECT 1 FROM team_exclusions WHERE repo=j.repo AND number=j.number)
                ON CONFLICT(job,pr,revision) DO UPDATE SET decision=excluded.decision,
                    note=excluded.note,checked=excluded.checked
                WHERE team_acceptance.decision='ci_fix' AND excluded.decision IN ('owner','revision')""",
                (decision,note,now,repo,n,row['job'],data['pr'],data['revision'],row['member'],
                 data['login'],now)).rowcount==1
        if action in ('sync_head','reply_head') and row['phase']=='taken':
            import re
            previous=data['revision']
            head=data['updated_head']
            if (not row['hold_event'] or any(row[k]!=data[k] for k in ('job','hold_event','held_stamp'))
                    or not all(re.fullmatch('[0-9a-f]{40}',s) for s in (head,previous,data['base']))
                    or head==previous or not data.get('pr') or not data.get('login')):
                return False
            if action=='reply_head' and not db.execute("""SELECT 1 FROM team_acceptance
                   WHERE job=? AND pr=? AND revision=? AND decision IN ('revision','ci_fix')""",
                   (row['job'],data['pr'],previous)).fetchone():
                return False
            # Never replace an assignment or erase the contributor's original SHA.
            changed=db.execute("""UPDATE jobs SET revision=? WHERE repo=? AND id=? AND stage='fix'
                AND number=? AND member=? AND state='submitted' AND revision=? AND pr=?
                AND EXISTS(SELECT 1 FROM members m WHERE m.id=jobs.member AND m.repo=jobs.repo
                   AND m.login=? AND m.revoked=0 AND m.expires>? AND ','||stages||',' LIKE '%,fix,%')
                AND NOT EXISTS(SELECT 1 FROM team_exclusions WHERE repo=? AND number=?)""",
                (head,repo,row['job'],n,row['member'],previous,data['pr'],data['login'],now,repo,n))
            if changed.rowcount!=1:
                return False
            if action=='reply_head':
                # A participant's push never establishes an owner-authored base sync.
                db.execute("""CREATE TABLE IF NOT EXISTS team_revisions(
                    job INTEGER,previous TEXT,head TEXT,observed INTEGER,PRIMARY KEY(job,previous))""")
                db.execute("INSERT INTO team_revisions VALUES (?,?,?,?)",(row['job'],previous,head,now))
            else:
                db.execute("INSERT INTO team_sync_history VALUES (?,?,?,?,?)",(row['job'],previous,head,data['base'],now))
            return True
        if action == 'cancel_unpublished' and row['phase']=='taken':
            # Keep the issue on hold and the board slot taken. Release only
            # the exact stopped attempt, never accept it or reoffer the fix.
            if not row['hold_event'] or any(row[k]!=data[k] for k in ('job','hold_event','held_stamp')):
                return False
            return db.execute("""UPDATE jobs SET state='cancelled' WHERE id=? AND repo=? AND number=?
                AND stage='fix' AND member=? AND started=? AND finished=? AND finished<=?
                AND state='quarantine' AND pr IS NULL AND revision IS NULL
                AND pp_stoppable(report)=1
                AND EXISTS(SELECT 1 FROM members m WHERE m.id=jobs.member AND m.repo=jobs.repo
                    AND m.login=? AND m.revoked=0)
                AND NOT EXISTS(SELECT 1 FROM team_exclusions WHERE repo=? AND number=?)""",
                (row['job'],repo,n,row['member'],data['started'],data['finished'],now-180,
                 data['login'],repo,n)).rowcount==1
        if action in ('recover','recover_released') and row['phase']=='taken':
            import re
            pr, sha = data['pr'], data['revision']
            released = action=='recover_released'
            if released and (data.get('job_state')!='cancelled' or not data.get('legacy_stop')
                             or not data.get('finished') or not now-86400<=data['finished']<=now-180):
                return False
            if (type(pr) is not int or not 0 < pr < 10**9 or not re.fullmatch('[0-9a-f]{40}',sha)
                    or not row['hold_event'] or any(row[k]!=data[k] for k in ('job','hold_event','held_stamp'))):
                return False
            note = f'\nOwner recovery: verified Draft PR https://github.com/{repo}/pull/{pr} for #{n} at {sha}. Pending review.'
            cursor=db.execute("""UPDATE jobs SET state='submitted',pr=?,revision=?,
                    report=substr(coalesce(report,''),1,5700)||?
                WHERE id=? AND repo=? AND number=? AND member=? AND started=? AND stage='fix'
                AND state=? AND pr IS NULL AND revision IS NULL
                AND (?=0 OR (finished=? AND pp_stoppable(report)=1))
                AND EXISTS(SELECT 1 FROM members WHERE id=? AND repo=? AND login=?
                    AND revoked=0 AND ','||stages||',' LIKE '%,fix,%')
                AND NOT EXISTS(SELECT 1 FROM jobs WHERE repo=? AND (pr=? OR
                    (stage='fix' AND number=? AND id<>? AND state!='cancelled')))
                AND NOT EXISTS(SELECT 1 FROM team_exclusions WHERE repo=? AND number=?)""",
                (pr,sha,note,row['job'],repo,n,row['member'],data['started'],
                 'cancelled' if released else 'quarantine',int(released),data.get('finished'),row['member'],repo,
                 data['login'],repo,pr,n,row['job'],repo,n))
            return cursor.rowcount == 1
        if action == 'prepare' and row['phase']=='requested':
            m = db.execute("""SELECT login FROM members WHERE id=? AND repo=? AND revoked=0
                AND expires>? AND credential IS NOT NULL AND ','||stages||',' LIKE '%,fix,%'""",
                (row['member'],repo,now)).fetchone()
            if not m or row['claim_by']<=now+60:
                return False
            db.execute("UPDATE fix_board SET phase='preparing' WHERE repo=? AND number=?",args)
            return m['login']
        if action == 'ready' and row['phase']=='preparing':
            db.execute("""UPDATE fix_board SET phase='ready',hold_event=?,held_stamp=?
                         WHERE repo=? AND number=?""",(data['event'],data['stamp_after'],*args))
        elif action == 'release' and row['phase']=='ready' and now>=row['claim_by']:
            db.execute("UPDATE fix_board SET phase='releasing' WHERE repo=? AND number=?",args)
        elif action == 'close' and row['phase'] in ('open','requested','releasing','preparing'):
            db.execute("DELETE FROM fix_board WHERE repo=? AND number=?",args)
        else:
            return False
        return True


def output(cmd, payload=None):
    flags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'NORMAL_PRIORITY_CLASS',0)
    return json.loads(subprocess.check_output(cmd,input=payload,timeout=50,stderr=subprocess.PIPE,
                      creationflags=flags))


def remote(host, action, data):
    source = 'import sqlite3,time,json\n'+inspect.getsource(transact)
    source += f"""\ndb=sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True)
print(json.dumps(transact(db,{REPO!r},{action!r},{data!r})))"""
    return output(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8',host,'python3 -B -'],source.encode())


def gh(path,*args):
    cmd=['gh','api','--hostname','github.com',path,*args]
    # Only a bare REST GET is replayable. gh infers POST from -f and -F.
    if args or not path.startswith(('repos/','search/')):
        return output(cmd)
    try:
        return output(cmd)
    except subprocess.CalledProcessError as exc:
        error=exc.stderr or b''
        if not any(marker in error for marker in (
                b'TLS handshake timeout',b'i/o timeout',b'connection reset by peer',
                b'context deadline exceeded',b'HTTP 502',b'HTTP 503',b'HTTP 504')):
            raise
    except subprocess.TimeoutExpired:
        pass
    time.sleep(2)
    return output(cmd)


def api(path,*args):
    return gh(f'repos/{REPO}/{path}',*args)


def eligible(n, held=False):
    issue = api(f'issues/{n}')
    labels = {'bug','ready-fix'} | ({'hold'} if held else set())
    if (issue['state']!='open' or issue['assignees'] or 'pull_request' in issue
            or issue['number']!=n or {v['name'] for v in issue['labels']}!=labels):
        return None
    if any(r['ref']==f'refs/heads/fix/{n}' for r in api(f'git/matching-refs/heads/fix/{n}')):
        return None
    prs=gh(f'search/issues?q=repo:{REPO}+is:pr+is:open+in:body+%23{n}')
    if prs['incomplete_results'] or prs['total_count']:
        return None
    return dict(number=n,title=issue['title'],stamp=issue['updated_at'])


def event(n):
    rows=api(f'issues/{n}/events?per_page=100')
    if len(rows)>=100:
        raise RuntimeError('event history too long')
    changes=[r for r in rows if r['event'] in ('labeled','unlabeled') and r['label']['name']=='hold']
    return changes[-1] if changes else {}


def candidate(row):
    """Scan newest first. Partial or ambiguous results never release a job."""
    n = row['number']
    matches = []
    for page in range(1, 6):
        pulls = api(f'pulls?state=open&sort=created&direction=desc&per_page=30&page={page}')
        if not isinstance(pulls, list):
            return None
        for p in pulls:
            if re.search(rf'(?im)^\s*(?:fixes|closes|resolves) +#{n}\s*$',p.get('body') or ''):
                matches.append(p)
        if len(pulls)<30 or datetime.fromisoformat(pulls[-1]['created_at'].replace('Z','+00:00')).timestamp()<row['started']:
            break
    else:
        return None
    if not matches:
        return False  # Complete history with no matching publication.
    return matches[0] if len(matches)==1 else None


def verify(row, p):
    n, login = row['number'], row['login'].lower()
    head, base = p['head'], p['base']
    fork = head.get('repo')
    return (p['state']=='open' and p['draft'] is True and p['user']['login'].lower()==login
            and base['ref']=='main' and base['repo']['full_name'].lower()==REPO
            and fork and fork['fork'] is True and fork['owner']['login'].lower()==login
            and fork['full_name'].lower()==login+'/onebase'
            and (head['ref']==f"pp-team/{n}-{row['job']}" or
                 re.fullmatch(rf'fix/{n}(?:-[a-zA-Z0-9._-]+)?',head['ref']))
            and re.fullmatch('[0-9a-f]{40}',head['sha'])
            and datetime.fromisoformat(p['created_at'].replace('Z','+00:00')).timestamp()>=row['started']
            and re.match(rf'(?i)^Fixes #{n}(?:\r?\n|$)',p.get('body') or ''))


def cancel_unpublished(call, row):
    if (not row.get('legacy_stop') or not row.get('finished') or row['finished']>time.time()-STOP_GRACE
            or row.get('pr') is not None or row.get('revision') is not None):
        return 'no_unique_draft'
    n,login=row['number'],row['login'].lower()
    slot=eligible(n, held=True)
    if not slot or not row.get('held_stamp') or slot['stamp']!=row['held_stamp']:
        return 'hold_changed'
    ev=event(n)
    if (ev.get('id')!=row['hold_event'] or ev.get('event')!='labeled'
            or ev['actor']['login'].lower()!=REPO.split('/')[0]):
        return 'hold_changed'
    lookup=gh(f'search/issues?q=repo:{REPO}+is:pr+in:body+%23{n}')
    if lookup['incomplete_results'] is not False or lookup['total_count']!=0:
        return 'possible_publication'
    path=f'repos/{login}/onebase'
    for prefix in (f'fix/{n}',f'pp-team/{n}-'):
        if gh(f'{path}/git/matching-refs/heads/{prefix}')!=[]:
            return 'fork_branch'
    fork=gh(path)
    if (fork['fork'] is not True or fork['owner']['login'].lower()!=login
            or fork['full_name'].lower()!=login+'/onebase' or fork['parent']['full_name'].lower()!=REPO
            or datetime.fromisoformat(fork['pushed_at'].replace('Z','+00:00')).timestamp()>=row['started']):
        return 'fork_changed'
    return 'cancelled_unpublished' if call('cancel_unpublished',row) else 'assignment_changed'


def released_stop(row, released_job, now):
    return bool(released_job and row.get('job')==released_job and row.get('job_state')=='cancelled'
                and row.get('legacy_stop') and row.get('finished') and now-86400<=row['finished']<=now-STOP_GRACE
                and row.get('pr') is None and row.get('revision') is None)


def recover(call, row, *, released_job=None):
    n = row['number']
    late=released_stop(row,released_job,time.time())
    if (row['phase']!='taken' or (row.get('job_state')!='quarantine' and not late)
            or not re.fullmatch('[a-zA-Z0-9-]{1,39}',row.get('login') or '')):
        return 'ineligible'
    p = candidate(row)
    if p is False:
        return 'awaiting_draft' if late else cancel_unpublished(call,row)
    if not p or not verify(row,p):
        return 'no_unique_draft'
    pr, sha = p['number'], p['head']['sha']
    issue, ev = api(f'issues/{n}'), event(n)
    if (issue['state']!='open' or issue['number']!=n or 'pull_request' in issue or issue['assignees']
            or {v['name'] for v in issue['labels']}!={'bug','ready-fix','hold'}
            or issue['updated_at']!=row['held_stamp'] or ev.get('id')!=row['hold_event']
            or ev.get('event')!='labeled' or ev['actor']['login'].lower()!=REPO.split('/')[0]):
        return 'hold_changed'
    fork=gh(f"repos/{row['login']}/onebase")
    if (fork['id']!=p['head']['repo']['id'] or fork['parent']['full_name'].lower()!=REPO
            or gh(f"repos/{row['login']}/onebase/git/ref/heads/{p['head']['ref']}")['object']['sha']!=sha):
        return 'fork_changed'
    fresh=api(f'pulls/{pr}')
    if (not verify(row,fresh) or fresh['number']!=pr or fresh['head']['sha']!=sha
            or fresh['head']['ref']!=p['head']['ref'] or fresh['head']['repo']['id']!=fork['id']):
        return 'draft_changed'
    action='recover_released' if late else 'recover'
    return 'submitted' if call(action,dict(row,pr=pr,revision=sha)) else 'assignment_changed'


def confirmed_stamp(row, item, ev):
    """On a one-second rollover, require independent evidence of the hold."""
    if ev.get('created_at')==item['stamp']:
        return True
    n=row['number']
    def epoch(value):
        return datetime.strptime(value,'%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
    if (not ev.get('id') or ev.get('label',{}).get('name')!='hold'
            or item['title']!=row['title'] or not ev.get('created_at')
            or epoch(item['stamp'])-epoch(ev['created_at'])!=1
            or not row['requested']<=epoch(ev['created_at'])<row['claim_by']):
        return False
    history=api(f'issues/{n}/timeline?per_page=100')
    if not history or len(history)>=100 or history[-1].get('id')!=ev['id']:
        return False
    for prior in history[:-1]:
        changed=max(prior.get('created_at') or '',prior.get('updated_at') or '')
        if not changed or epoch(changed)>=row['requested']:
            return False
    query=('query{repository(owner:"ivanarama",name:"onebase"){issue(number:%d)'
           '{number updatedAt lastEditedAt}}}' % n)
    issue=gh('graphql','-f','query='+query)['data']['repository']['issue']
    return (issue['number']==n and issue['updatedAt']==item['stamp']
            and (issue['lastEditedAt'] or '')<=row['stamp']
            and event(n)==ev and eligible(n,True)==item and time.time()<row['claim_by'])


def handle(call, row, allowed, *, automatic=False):
    n, phase = row['number'],row['phase']
    now=int(time.time())
    if phase=='taken':
        return
    if phase=='open':
        if not allowed:
            call('close',row)
        elif row['valid']<now+600:
            item=eligible(n)
            if item and (not automatic or item['stamp']==row['stamp']):
                call('list',item)
            else:
                call('close',row)
        return
    if phase=='requested':
        if not allowed or row['claim_by']<=now+60:
            call('close',row)
            return
        login=call('prepare',row)
        if not login:
            return
        row=dict(row,phase='preparing')
        approved=False
        try:
            if not re.fullmatch('[a-zA-Z0-9-]{1,39}',login):
                return
            fork=gh(f'repos/{login}/onebase')
            if (not fork['fork'] or fork['parent']['full_name'].lower()!=REPO
                    or fork['owner']['login'].lower()!=login.lower() or gh('user')['login'].lower()!='ivanarama'):
                return
            prev=event(n)
            item=eligible(n)
            if not item or item['stamp']!=row['stamp'] or time.time()+30>=row['claim_by']:
                return
            approved=True
        finally:
            if not approved:
                call('close',row)
        api(f'issues/{n}/labels','-X','POST','-f','labels[]=hold')
        item=eligible(n,True)
        ev=event(n)
        if (not item or ev.get('event')!='labeled' or ev['actor']['login'].lower()!='ivanarama'
                or ev['id']==prev.get('id') or not confirmed_stamp(row,item,ev)
                or not call('ready',dict(row,event=ev['id'],stamp_after=item['stamp']))):
            raise RuntimeError('verify hold')
    elif phase=='ready':
        if now<row['claim_by'] or not call('release',row):
            return
        item=eligible(n,True)
        ev=event(n)
        if (not item or item['stamp']!=row['held_stamp'] or ev.get('id')!=row['hold_event']
                or ev['event']!='labeled' or ev['actor']['login'].lower()!='ivanarama'
                or gh('user')['login'].lower()!='ivanarama'):
            raise RuntimeError('verify release')
        api(f'issues/{n}/labels/hold','-X','DELETE')
        call('close',dict(row,phase='releasing'))
    elif phase=='releasing' or now>=row['claim_by']:
        raise RuntimeError('manual hold check')


def reserve_issues(rows, policy, retry, now):
    reserve=policy.get('reserve',[])
    target=policy.get('target',0)
    if (type(target) is not int or not 0<=target<=10 or not isinstance(reserve,list)
            or any(type(n) is not int or n<=0 for n in reserve)):
        raise ValueError('invalid reserve')
    ready=sum(r['phase']=='open' and r['valid']>now for r in rows.values())
    return [n for n in dict.fromkeys(reserve) if n not in rows and now>=retry.get(str(n),0)][:max(0,target-ready)]


def triaged_ui(issue):
    """Read the owner's completed triage, never a routing claim in the issue body."""
    count = issue.get('comments')
    if type(count) is not int or not 2 <= count <= 100:
        return False
    comments = api(f"issues/{issue['number']}/comments?per_page=100")
    if not isinstance(comments,list) or len(comments)!=count:
        return False

    def trusted(c):
        return (c.get('author_association')=='OWNER' and (c.get('user') or {}).get('login')=='ivanarama'
                and c.get('created_at') and c['created_at']==c.get('updated_at'))

    last = comments[-1]
    done = re.fullmatch(r'<!-- pp:triage-route-done claim=([1-9]\d*) fingerprint-sha256=([0-9a-f]{64}) -->',
                        (last.get('body') or '').strip())
    if not done or not trusted(last) or issue.get('updated_at')!=last['created_at']:
        return False
    claim = next((c for c in comments[:-1] if c.get('id')==int(done[1])),None)
    if not claim or not trusted(claim):
        return False
    body = (claim.get('body') or '').replace('\r\n','\n')
    if (not body.startswith('**Триаж.') or '\nclass=bug\nroute=ready-fix\nmanual=false\n' not in body
            or not re.search(r'(?m)^<!-- pp:triage-route-claim fingerprint-sha256='+done[2]+
                             r' owner=[0-9a-f-]{36} -->$',body)):
        return False
    text = issue['title']+'\n'+(issue.get('body') or '')+'\n'+body
    paths = re.findall(r'\b(?:internal|cmd|tools|scripts|e2e)/[\w./-]+',text)
    return (any(re.fullmatch(r'internal/ui/(?:[\w-]+/)*[\w-]+\.(?:go|js)',p) for p in paths)
            and all(p.startswith('internal/ui/') and '..' not in p for p in paths)
            and not re.search(r'парол|токен|авториза|уязвим|безопасн|секрет|сесси|аудит|скилл|'
                              r'auth|password|token|secret|session|security|permission|credential|'
                              r'\b(?:CI|2FA|DSN|deploy|workflow|pipelinehealth)\b|\.github/',text,re.I))


def discover_ui(call, rows, policy, excluded, retry, now):
    """Fill gaps after the explicit reserve. Bound searches even when nothing qualifies."""
    target = policy.get('target',0)
    if (policy.get('discover_ui') is not True or not 1 <= target <= 10
            or sum(r['phase']=='open' and r['valid']>now for r in rows.values())>=target):
        return {}
    repo = gh('repos/'+REPO)
    if repo.get('private') is not False or repo.get('full_name')!=REPO:
        return {}
    items = api('issues?state=open&labels=bug,ready-fix&per_page=100&sort=updated&direction=desc')
    ready = sum(r['phase']=='open' and r['valid']>now for r in rows.values())
    batch = min(target-ready, 3 if ready < 2 else 1)
    # Explicitly selected work goes first. Budget the number of per-issue reads
    # even on a large public tracker, and never re-offer the same stale page.
    inspected, listed = 0, {}
    for issue in items:
        n = issue['number']
        if (type(n) is not int or n<=0 or str(n) in listed or n in rows or n in excluded or retry.get(str(n),0)>now
                or issue.get('state')!='open' or issue.get('assignees')!=[] or 'pull_request' in issue
                or {v['name'] for v in issue['labels']}!={'bug','ready-fix'}):
            continue
        inspected += 1
        retry[str(n)] = now+3600
        try:
            if triaged_ui(issue):
                slot = eligible(n)
                if (slot and slot['stamp']==issue['updated_at']
                        and call('list',dict(slot,auto_target=target))):
                    retry.pop(str(n),None)
                    listed[str(n)] = slot['stamp']
        except Exception:
            if not listed:
                raise
            # Persist receipts already returned, even if the next read failed.
            retry[str(n)] = now+180
            break
        if len(listed)>=batch or inspected>=(6 if ready<2 else 4):
            break
    return listed


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',required=True)
    parser.add_argument('--issues',type=int,nargs='+',required=True)
    args=parser.parse_args()
    def call(action,data):
        return remote(args.host,action,data)
    if not re.fullmatch(r"[\w][\w.@-]*",args.host) or any(n<=0 for n in args.issues):
        parser.error('invalid host or issue')
    status=Path(__file__).with_suffix('.status.json')
    previous=json.loads(status.read_text()) if status.exists() else {}
    retry=previous.get('retry',{})
    recovery=previous.get('recovery',{})
    rows={r['number']:r for r in call('read',{})}
    path=Path(__file__).with_suffix('.policy.json')
    policy=json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    allowed=set(args.issues)|set(policy.get('reserve',[]))
    extra=reserve_issues(rows,policy,retry,time.time())
    auto = {k:stamp for k,stamp in previous.get('auto_ui',{}).items()
            if policy.get('discover_ui') is True and int(k) in rows and int(k) not in allowed
            and rows[int(k)]['phase'] in ('open','requested') and rows[int(k)]['stamp']==stamp}
    next_scan = previous.get('next_ui_scan',0)
    errors={}
    for n in sorted(set(args.issues)|set(rows)|set(extra),key=lambda k:rows.get(k,{}).get('phase','open')=='open'):
        try:
            key=str(n)
            last=recovery.get(key,{})
            released=last.get('released_job')
            late=released_stop(rows.get(n,{}),released,time.time())
            if n in rows and (rows[n].get('job_state')=='quarantine' or late) and rows[n]['phase']=='taken':
                if last.get('job')!=rows[n]['job'] or time.time()>=last.get('next',0):
                    checked=int(time.time())
                    delay=1800 if late and checked-rows[n]['finished']>1800 else 300
                    entry=dict(job=rows[n]['job'],next=checked+delay,result='retry')
                    if late:
                        entry['released_job']=released
                    recovery[key]=entry
                    entry['result']=recover(call,rows[n],released_job=released)
                    # A Draft may appear shortly after an old client reports STOP.
                    # Recheck once at the end of the grace period, then back off.
                    finished=rows[n].get('finished')
                    if (entry['result']=='no_unique_draft' and rows[n].get('legacy_stop')
                            and finished and 0<=checked-finished<STOP_GRACE):
                        entry['next']=finished+STOP_GRACE
                    if entry['result']=='cancelled_unpublished':
                        entry['released_job']=rows[n]['job']
            elif n in rows:
                handle(call,rows[n],n in allowed or key in auto,automatic=key in auto)
            elif time.time()>=retry.get(str(n),0):
                item=eligible(n)
                if item and call('list',item):
                    retry.pop(str(n),None)
                else:
                    retry[str(n)]=int(time.time())+1800
        except Exception as e:
            errors[n]=type(e).__name__
    current = {r['number']:r for r in call('read',{})}
    auto = {k:stamp for k,stamp in auto.items() if int(k) in current
            and current[int(k)]['phase'] in ('open','requested') and current[int(k)]['stamp']==stamp}
    now = int(time.time())
    if policy.get('discover_ui') is True and now>=next_scan:
        short = sum(r['phase']=='open' and r['valid']>now for r in current.values()) < 2
        next_scan = now+600
        try:
            found = discover_ui(call,current,policy,allowed,retry,now)
            auto.update(found)
            if short and found:
                next_scan = now+180
        except Exception as exc:
            errors['discover_ui']=type(exc).__name__
    result=dict(retry={k:v for k,v in retry.items() if v>now},recovery=recovery,at=now,errors=errors,
                auto_ui=auto,next_ui_scan=next_scan,board={r['number']:r['phase'] for r in current.values()})
    result['board'].update({int(k):'open' for k in auto if int(k) not in current})
    tmp=status.with_suffix('.tmp')
    tmp.write_text(json.dumps(result))
    tmp.replace(status)
    return bool(errors)


if __name__=='__main__':
    raise SystemExit(main())

