"""OneBase owner job. Only approve a pinned read-only fork workflow, never merge."""
import argparse
import hashlib
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import time

if __package__:
    from . import team_fix_board as board
    from . import team_sync as sync
else:
    import team_fix_board as board
    import team_sync as sync

WORKFLOW = '.github/workflows/ci.yml'
WORKFLOW_ID = 265454103
WORKFLOW_BLOB = 'bc23f28b22e43d3ab1ae8843ed61807be5468c96'
# Before #2763 the same read-only CI ran without a separate pipelinehealth
# shard. Only the contributor's fork can lag, never main or the live PR base.
PREVIOUS_FORK_BLOB = '71b450d9f2735c0b3b5ebd003abd04f010f80fad'
BASE_ID = 1219160058
PATH = re.compile(r'internal/(?:query|dsl/interpreter|widget|ui|cli)/[a-zA-Z0-9_]+\.go|internal/i18n/locales/(?:ru|en)\.json')


def check(ok, why):
    if not ok:
        raise ValueError(why)


def check_pr(row, pr, trusted):
    check(board.verify(row, pr) and pr['number']==row['pr'] and pr['head']['sha']==row['revision'],
          'draft changed')
    check(pr['base']['repo']['id']==BASE_ID and pr['user']['id']==trusted['user']
          and pr['head']['repo']['id']==trusted['fork'] and not pr['labels'], 'identity or labels')
    check(0 < pr['changed_files'] <= 8 and pr['additions']+pr['deletions']<=400, 'scope')


def check_files(pr, files):
    check(len(files)==pr['changed_files'], 'partial diff')
    for f in files:
        check(f['status'] in ('modified','added') and PATH.fullmatch(f['filename'])
              and not f.get('previous_filename') and f.get('patch'), 'path or binary')
        added=[line[1:] for line in f['patch'].splitlines() if line.startswith('+')]
        check(len(added)==f['additions'], 'truncated diff')
        check(not re.search(r'os/exec|syscall|unsafe|net/http|go:generate|go:linkname|import "C"|'
                            r'os\.(?:Getenv|Environ|StartProcess)|func\s+(?:init|TestMain)\s*\(',
                            '\n'.join(added)), 'manual inspection')


def document_pin(row,trusted):
    """Explicit assignment only. A Team member or a filename alone never grants an exception."""
    pins=trusted.get('documented_sync')
    pin=pins.get(str(row.get('pr'))) if isinstance(pins,dict) else None
    if not isinstance(pin,dict) or not row.get('login') or not row.get('job') or not row.get('hold_event'):
        return None
    if (any(type(pin.get(k)) is not int or pin[k]<=0 for k in ('job','member','number','hold_event','user','fork'))
            or any(pin[k]!=row.get(k) for k in ('job','member','number','hold_event'))
            or row.get('member')!=trusted.get('member') or row.get('login')!=trusted.get('login')
            or pin.get('user')!=trusted.get('user') or pin.get('fork')!=trusted.get('fork')
            or not all(isinstance(pin.get(k),str) for k in ('source','digest'))
            or not re.fullmatch('[0-9a-f]{40}',pin.get('source',''))
            or not re.fullmatch('[0-9a-f]{64}',pin.get('digest',''))):
        return None
    return pin


def document_digest(files):
    # Exclude only URLs that embed the commit id. Keep blob IDs, context,
    # hunk coordinates and all file changes, including the tests.
    keys=('filename','status','sha','additions','deletions','patch')
    data=sorted([[f[k] for k in keys] for f in files])
    return hashlib.sha256(json.dumps(data,ensure_ascii=False).encode()).hexdigest()


def exact_merge(pin,sha,files):
    """Only an owner-predicted tree can explain shifted context after a base update."""
    base,tree=pin.get('main'),pin.get('tree')
    check(all(isinstance(x,str) and re.fullmatch('[0-9a-f]{40}',x) for x in (base,tree)),
          'documented diff changed')
    old=pin['source']
    commit=board.api('commits/'+sha)
    check(commit['sha']==sha and [p['sha'] for p in commit['parents']]==[old,base]
          and commit['commit']['tree']['sha']==tree,'unexpected merge tree')
    same_edits(pin,files)


def same_edits(pin,files):
    base,old=pin['main'],pin['source']
    check(re.fullmatch('[0-9a-f]{40}',base),'original base')
    original=board.api(f'compare/{base}...{old}')['files']
    check(document_digest(original)==pin['digest'],'original diff changed')
    def edits(items):
        # Ignore only start positions, never lengths, hunk labels or context lines.
        return sorted((f['filename'],f['status'],f['additions'],f['deletions'],
                       re.sub(r'(?m)^@@ -\d+(,\d+)? \+\d+(,\d+)? @@',r'@@ -\1 +\2 @@',f['patch']))
                      for f in items)
    check(edits(original)==edits(files),'documented edits changed')


def checked_changes(row,trusted,pr,files,*,source=False,binding=False):
    docs=[f for f in files if f['filename']=='docs/features.md']
    pin=document_pin(row,trusted)
    if not docs:
        check(not (source or pin and (sync.enabled(pin) or row.get('revision')==pin['source']
                  or row.get('sync_previous')==pin['source'])),'documented diff changed')
        return check_files(pr,files)
    check(pin and len(docs)==1 and len(files)==pr['changed_files']==len({x['filename'] for x in files})
          and 1<len(files)<=8 and pr['additions']+pr['deletions']<=400,'path or binary')
    old=pin['source']
    sha=pr['head']['sha']
    bounded=sync.enabled(pin)
    if bounded and sha!=old:
        sync.lineage(row,pin,sha,board.api,binding=binding)
    elif binding:
        # Caller has already verified both parents against the recorded sync intent.
        check(row['revision']==old and sha!=old and not row.get('sync_previous'),'sync receipt')
    elif sha==old:
        check(source and row['revision']==old,'no original approval')
    else:
        check(row['revision']==sha and row.get('sync_previous')==old and row.get('sync_base'),'sync receipt')
        commit=board.api('commits/'+sha)
        check(commit['sha']==sha and [p['sha'] for p in commit['parents']]==[old,row['sync_base']],
              'sync parents')
    doc=docs[0]
    patch=doc.get('patch') or ''
    check(doc['status']=='modified' and not doc.get('previous_filename') and patch.startswith('@@ ')
          and '\x00' not in patch and sum(l.startswith('+') for l in patch.splitlines())==doc['additions']
          and sum(l.startswith('-') for l in patch.splitlines())==doc['deletions'],'documentation patch')
    code=[f for f in files if f['filename']!='docs/features.md']
    check_files(dict(changed_files=len(code)),code)
    check(any(f['filename'].endswith('_test.go') and f['additions'] for f in code),'documented diff changed')
    if document_digest(files)!=pin['digest']:
        check(sha!=old,'documented diff changed')
        if bounded:
            same_edits(pin,files)
        else:
            exact_merge(pin,sha,files)
    return pin


def check_run(row, pr, run, trusted, *, failed=False, approval=None):
    # A fork approval may consume attempt 1 without executing any checks.
    # Accept that lineage for failure diagnosis only, never to approve a rerun.
    if approval is not None:
        check(failed and type(run.get('id')) is int and run['id']>0
              and approval.get('id')==run['id'] and approval['actor']['id']==run['actor']['id'],
              'approval mismatch')
        check_run(row,pr,approval,trusted)
    actor=run['actor']
    owner_sync=(actor.get('login','').lower()=='ivanarama' and actor['id']==83814559
                and row.get('sync_previous') and row.get('sync_base'))
    if owner_sync:
        commit=board.api('commits/'+row['revision'])
        check(commit['sha']==row['revision'] and [p['sha'] for p in commit['parents']]==
              [row['sync_previous'],row['sync_base']], 'sync parents')
    check(run['event']=='pull_request' and run['path']==WORKFLOW and run['workflow_id']==WORKFLOW_ID
          and run['run_attempt']==(2 if approval is not None else 1) and run['status']=='completed'
          and (run['conclusion'] in ('failure','cancelled') if failed else run['conclusion']=='action_required')
          and run['repository']['id']==BASE_ID and run['head_sha']==row['revision']
          and run['head_repository']['id']==trusted['fork'] and (actor['id']==trusted['user'] or owner_sync)
          and run['head_branch']==pr['head']['ref']
          and [p['number'] for p in run['pull_requests']] in ([],[row['pr']])
          and datetime.fromisoformat(run['created_at'].replace('Z','+00:00')).timestamp()>=row['started'],
          'run changed')


def check_workflows(row, pr):
    for repo, ref in [(board.REPO,'main'),(board.REPO,pr['base']['sha']),
                      (row['login']+'/onebase',row['revision'])]:
        obj=board.gh(f'repos/{repo}/contents/{WORKFLOW}?ref={ref}')
        allowed=(WORKFLOW_BLOB,) if repo==board.REPO else (WORKFLOW_BLOB,PREVIOUS_FORK_BLOB)
        check(obj['type']=='file' and obj['sha'] in allowed, 'workflow changed')


def inspect(row, trusted, reread, apply=False):
    check(row['phase']=='taken' and row['job_state']=='submitted' and row['login']==trusted['login']
          and row['member']==trusted['member'] and row['job'] and type(row['pr']) is int
          and re.fullmatch('[a-f0-9]{40}',row['revision']), 'assignment')
    sha=row['revision']
    runs=board.api(f'actions/workflows/{WORKFLOW_ID}/runs?event=pull_request&head_sha={sha}')
    if runs['total_count']==0 and runs['workflow_runs']==[]:
        return 'awaiting run'
    check(runs['total_count']==len(runs['workflow_runs'])==1, 'ambiguous run')
    run=runs['workflow_runs'][0]
    if run['conclusion']!='action_required':
        return 'no approval needed'
    path=f"pulls/{row['pr']}"
    pr=board.api(path)
    check_pr(row,pr,trusted)
    check_run(row,pr,run,trusted)
    files=board.api(path+'/files?per_page=100')
    pin=checked_changes(row,trusted,pr,files)
    check_workflows(row,pr)
    issue=board.api(f"issues/{row['number']}")
    ev=board.event(row['number'])
    check(issue['state']=='open' and {l['name'] for l in issue['labels']}=={'bug','ready-fix','hold'}
          and ev.get('id')==row['hold_event'] and ev['event']=='labeled'
          and ev['actor']['login'].lower()=='ivanarama', 'hold changed')
    check(reread()==row, 'assignment changed')
    fresh=board.api(path)
    check_pr(row,fresh,trusted)
    check(fresh['base']['sha']==pr['base']['sha'], 'base changed')
    if pin:
        check(run['actor']['id']==83814559 and run['actor']['login'].lower()=='ivanarama'
              and checked_changes(row,trusted,fresh,board.api(path+'/files?per_page=100'))==pin,
              'documented sync changed')
    run_path=f"actions/runs/{int(run['id'])}"
    current=board.api(run_path)
    check_run(row,fresh,current,trusted)
    if pin:
        recent=board.api(f'actions/workflows/{WORKFLOW_ID}/runs?event=pull_request&head_sha={sha}')
        check(recent['total_count']==len(recent['workflow_runs'])==1
              and recent['workflow_runs'][0]['id']==current['id']==run['id']
              and current['actor']['id']==run['actor']['id'],'documented run changed')
    if apply:
        board.api(run_path+'/approve','-X','POST')
    return 'approved' if apply else 'eligible'


def past_approval(host):
    """A fresh projection can suppress redundant reads, never authorize a run."""
    try:
        phases=board.remote(host,'phases',{})
        seen=set()
        skip=set()
        for item in phases:
            key=(item['job'],item['pr'],item['revision'])
            if key not in seen and item['phase'] in (
                    'owner','sync','audit','review','revision','changed','failure'):
                skip.add(key)
            else:
                skip.discard(key)
            seen.add(key)
        return skip
    except (KeyError,TypeError,ValueError,OSError,subprocess.SubprocessError):
        return set()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--host',required=True)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    check(re.fullmatch(r'[\w][\w.@-]*',args.host), 'host')
    policy=json.loads(Path(__file__).with_suffix('.policy.json').read_text(encoding='utf-8-sig'))
    def rows():
        return {x['number']:x for x in board.remote(args.host,'read',{})}
    status=Path(__file__).with_suffix('.status.json')
    saved=json.loads(status.read_text()) if status.exists() else {}
    results=saved.get('results',{})
    skip=None
    for n,row in rows().items():
        if not row['pr'] or row['job_state']!='submitted' or not row['login']:
            continue
        trusted=policy.get(str(row['member']))
        if not trusted:
            continue
        key=str(row['pr'])+'-'+str(row['revision'])
        last=results.get(key,{})
        if last.get('next',0)>time.time() and not (args.apply and last.get('result')=='eligible'):
            continue
        if last.get('result') in ('ambiguous run','no approval needed','approved'):
            if skip is None:
                skip=past_approval(args.host)
            if (row['job'],row['pr'],row['revision']) in skip:
                continue
        try:
            result=inspect(row,trusted,lambda:rows().get(n),args.apply)
        except Exception as exc:
            result=str(exc)[:60] if type(exc) is ValueError else type(exc).__name__
        delay=86400 if result in ('approved','no approval needed') else 90 if result=='awaiting run' else 900
        results[key]=dict(result=result,next=int(time.time())+delay)
        print(row['pr'],result,flush=True)
    tmp=status.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(at=int(time.time()),results=results)))
    tmp.replace(status)


if __name__=='__main__':
    main()
