"""OneBase owner job. Only approve a pinned read-only fork workflow, never merge."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import time

if __package__:
    from . import team_fix_board as board
else:
    import team_fix_board as board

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
    check_files(pr,board.api(path+'/files?per_page=100'))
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
    run_path=f"actions/runs/{int(run['id'])}"
    check_run(row,fresh,board.api(run_path),trusted)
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
