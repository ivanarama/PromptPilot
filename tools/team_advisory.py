"""Owner-side checks for waiting devices and unresolved advisory reports."""
import argparse
import inspect
import json
import re
import time
from pathlib import Path

if __package__:
    from .team_fix_board import api, gh, output, REPO
else:
    from team_fix_board import api, gh, output, REPO


def transaction(db, repo, changes=None):
    now=int(time.time())
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS team_superseded(
            job INTEGER PRIMARY KEY, previous TEXT, assessed INTEGER, replacement TEXT, checked INTEGER)""")
        pending=db.execute("""SELECT j.id,j.stage,j.number,j.revision,a.reason,a.checked
            FROM jobs j JOIN assessments a ON j.id=a.job
            WHERE j.repo=? AND j.state='submitted' AND j.pr IS NULL
            AND j.stage IN ('triage','plan','review') AND a.reason IN ('manual','disagree')""",(repo,)).fetchall()
        requested=set()
        for stages,allowed in db.execute("""SELECT d.requested,m.stages FROM members m
            JOIN team_demand d ON d.member=m.id WHERE m.repo=? AND m.revoked=0 AND m.expires>?
            AND d.checked>? AND d.result='empty' AND m.credential IS NOT NULL""",(repo,now,now-180)):
            requested.update(set(stages.split(',')) & set(allowed.split(',')))
        feeds={s for s, in db.execute("SELECT stage FROM feeds WHERE repo=?",(repo,))}
        requested &= feeds & {'review','plan'}
        skip={n for n, in db.execute("""SELECT number FROM jobs WHERE repo=?
            AND (state!='cancelled' OR (member IS NOT NULL AND finished>?))
            AND NOT (state='queued' AND automatic=1 AND created<=?)
            UNION SELECT number FROM team_exclusions WHERE repo=?""",(repo,now-86400,now-300,repo))}
        if changes is None:
            return dict(pending=pending,requested=sorted(requested),skip=sorted(skip))
        stale=[]
        for row,sha in changes['obsolete']:
            if (tuple(row) not in pending or row[3]==sha or not re.fullmatch('[a-f0-9]{40}',sha)
                    or not re.fullmatch('[a-f0-9]{40}',row[3] or '')):
                continue
            db.execute("INSERT INTO team_superseded VALUES(?,?,?,?,?)",(row[0],row[4],row[5],sha,now))
            db.execute("UPDATE assessments SET reason='stale',checked=? WHERE job=?",(now,row[0]))
            stale.append(row[0])
        offers=[]
        for stage,n,captured in changes['offers']:
            if stage not in requested or n in skip or not -5<=now-captured<120 or type(n)!=int or n<=0:
                continue
            db.execute("""UPDATE jobs SET state='cancelled',finished=? WHERE repo=? AND number=?
                AND state='queued' AND member IS NULL AND automatic=1 AND created<=?""",(now,repo,n,now-300))
            if db.execute("""INSERT OR IGNORE INTO jobs(repo,stage,number,state,created,automatic)
                VALUES(?,?,?,'queued',?,1)""",(repo,stage,n,captured)).rowcount:
                offers.append([stage,n])
                skip.add(n)
        return dict(superseded=stale,added=offers)


def relay(host, changes=None):
    src='import sqlite3,json,time,re\n'+inspect.getsource(transaction)
    src+=f"""\ndb=sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True)
print(json.dumps(transaction(db,{REPO!r},{changes!r})))"""
    return output(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8',host,'python3 -B -'],src.encode())


def allowed(item,stage):
    labels={l['name'] for l in item['labels']}
    if item['state']!='open' or item['assignees'] or item.get('locked'):
        return False
    labels={s for s in labels if not re.fullmatch(r'queue:(auto:)?p[012]',s)}
    if stage=='plan':
        return ('pull_request' not in item and {'approved','plan-needed'}<=labels
                and labels<={'approved','plan-needed','enhancement','bug'})
    return (stage=='review' and not labels and item.get('draft') is False
            and item.get('mergeable') is not False and item.get('mergeable_state')!='dirty'
            and item['base']['ref']=='main' and item['base']['repo']['full_name'].lower()==REPO
            and (item['head']['repo'] or {}).get('full_name','').lower()==REPO
            and 0<item['changed_files']<=25 and item['additions']+item['deletions']<=600)


def collect(state):
    obsolete=[]
    offers=[]
    heads={}
    for row in state['pending']:
        key=row[2] if row[1]=='review' else 0
        if key not in heads:
            heads[key]=api(f'pulls/{key}')['head']['sha'] if key else api('git/ref/heads/main')['object']['sha']
        if heads[key]!=row[3]:
            obsolete.append((row,heads[key]))
    for stage in state['requested']:
        review=stage=='review'
        query=('is:pr+draft:false+-label:reviewed+-label:changes-requested+-label:needs-decision+-label:hold'
               if review else 'is:issue+label:approved+label:plan-needed+-label:plan-in-review')
        found=gh(f'search/issues?q=repo:{REPO}+is:open+{query}&per_page=100')
        if found['incomplete_results']:
            continue
        for candidate in found['items']:
            n=candidate['number']
            if n in state['skip'] or any(x['name'].startswith('pilot:') for x in candidate['labels']):
                continue
            captured=int(time.time())
            item=api(('pulls/' if review else 'issues/')+str(n))
            if item['number']!=n or not allowed(item,stage) or not re.fullmatch(r'[a-zA-Z0-9-]+',item['user']['login']):
                continue
            if review:
                if item['user']['login'].lower()!='ivanarama':
                    continue
                files=api(f'pulls/{n}/files?per_page=100')
                if len(files)!=item['changed_files'] or any(not x['filename'].startswith(
                        ('internal/','cmd/','tests/','docs/','examples/','pkg/','Plans/','CHANGELOG.md')) for x in files):
                    continue
                if api(f'pulls/{n}')['head']['sha']!=item['head']['sha']:
                    continue
            else:
                linked=gh(f'search/issues?q=repo:{REPO}+is:open+is:pr+in:body+%23{n}')
                if linked['incomplete_results'] or linked['total_count'] or api(f'git/matching-refs/heads/plan/{n}'):
                    continue
            offers.append((stage,n,captured))
            break
    return dict(obsolete=obsolete,offers=offers)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--host',required=True)
    args=parser.parse_args()
    if not re.fullmatch(r'[\w][\w.@-]*',args.host):
        parser.error('invalid host')
    state=relay(args.host)
    result=dict(at=int(time.time()),requested=state['requested'],pending=len(state['pending']))
    if state['pending'] or state['requested']:
        if gh('repos/'+REPO)['private'] is not False:
            raise ValueError('private project')
        changes=collect(state)
        if any(changes.values()):
            result.update(relay(args.host,changes))
    path=Path(__file__).with_suffix('.status.json')
    path.write_text(json.dumps(result))
    print(result)


if __name__=='__main__':
    main()

