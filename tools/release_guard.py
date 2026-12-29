"""Resume an interrupted OneBase prerelease on the verified current main. Never mint a tag."""
import json
import os
from pathlib import Path
import re
import time

if __package__:
    from .team_fix_board import api, gh, REPO
else:
    from team_fix_board import api, gh, REPO

CI=265454103
RELEASE=265454105
WORKFLOW='af14bf56c4872525ccc908be4fcf7b8f2b855a93'
LINUX_CROSS_BUILD='78d96e2e94fdeb7ba478ad981e88a791ede984a7'  # OneBase #3077
GATE='Require green CI for this commit'
BUILDS={'Build '+p for p in ('linux/amd64','linux/arm64','windows/amd64','windows/arm64',
                           'darwin/amd64','darwin/arm64')}


def current(sha, workflow):
    data=api(f'actions/workflows/{workflow}/runs?event=push&branch=main&head_sha={sha}&per_page=10')
    if data['total_count']!=1 or len(data['workflow_runs'])!=1:
        raise ValueError('ambiguous main push')
    r=data['workflow_runs'][0]
    name='ci' if workflow==CI else 'release'
    if (r['repository']['full_name'].lower()!=REPO or r['head_sha']!=sha or r['head_branch']!='main'
            or r['event']!='push' or r['workflow_id']!=workflow or r['path']!=f'.github/workflows/{name}.yml'):
        raise ValueError('wrong workflow')
    return r


def recoverable(jobs):
    by_name={x['name']:x['conclusion'] for x in jobs}
    return (len(jobs)==len(by_name) and set(by_name)==BUILDS|{GATE,'Dev Pre-Release','Create GitHub Release'}
            and by_name[GATE]=='failure' and by_name['Dev Pre-Release']=='skipped'
            and by_name['Create GitHub Release']=='skipped'
            and all(by_name[b] in ('success','cancelled') for b in BUILDS))


def macos_capacity(jobs, run):
    """Distinguish never-assigned hosted Macs from manual cancellations and failed steps."""
    by_name={j['name']:j for j in jobs}
    if (len(jobs)!=len(by_name) or set(by_name)!=BUILDS|{GATE,'Dev Pre-Release','Create GitHub Release'}
            or by_name[GATE]['conclusion']!='success'
            or any(by_name[n]['conclusion']!='skipped' for n in ('Dev Pre-Release','Create GitHub Release'))):
        return False
    missing=[by_name[n] for n in BUILDS if by_name[n]['conclusion']!='success']
    if not missing:
        return False
    for j in missing:
        if (j['name'] not in ('Build darwin/amd64','Build darwin/arm64')
                or j['conclusion']!='cancelled' or j.get('steps')!=[] or j.get('runner_id')!=0
                or j.get('runner_name')!='' or j.get('labels')!=['macos-latest']
                or j.get('run_id')!=run or j.get('run_attempt')!=1 or type(j.get('id')) is not int):
            return False
        notes=api(f"check-runs/{j['id']}/annotations")
        messages={a.get('message') for a in notes}
        if not {'The job was not acquired by Runner of type hosted even after multiple attempts',
                'Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times.'} <= messages:
            return False
    return True


def decide(sha):
    release=current(sha,RELEASE)
    if release['status']!='completed' or release['conclusion']=='success':
        return release['conclusion'] or release['status'],release
    if release['run_attempt']!=1 or release['conclusion']!='failure':
        return 'inspect',release
    ci=current(sha,CI)
    if ci['status']!='completed' or ci['conclusion']!='success':
        return 'ci_failed' if ci['status']=='completed' else 'ci_pending',release
    jobs=api(f"actions/runs/{release['id']}/jobs?per_page=100")
    if jobs['total_count']!=len(jobs['jobs']):
        return 'inspect',release
    # Either interruption must pass the same pinned workflow, unpublished tag
    # and current main checks before the single full rerun can be requested.
    ci_interrupted=recoverable(jobs['jobs'])
    if not ci_interrupted and not macos_capacity(jobs['jobs'],release['id']):
        return 'inspect',release
    workflow=api(f'contents/.github/workflows/release.yml?ref={sha}')['sha']
    if workflow not in (WORKFLOW,LINUX_CROSS_BUILD):
        return 'workflow_changed',release
    if workflow==LINUX_CROSS_BUILD and not ci_interrupted:
        return 'inspect',release
    tag=f"build-{int(release['run_number'])}"
    if api('git/matching-refs/tags/'+tag)!=[]:
        return 'tag_exists',release
    return 'retry',release


def check(root, apply=False):
    sha=api('commits/main')['sha']
    if not re.fullmatch('[0-9a-f]{40}',sha):
        raise ValueError('invalid main')
    state,run=decide(sha)
    rid=int(run['id'])
    if state=='retry' and apply:
        if gh('user')['login'].lower()!='ivanarama':
            raise ValueError('owner mismatch')
        phase,again=decide(sha)
        if phase!='retry' or again['id']!=rid or api('commits/main')['sha']!=sha:
            raise ValueError('changed')
        intent=root/f'release-{rid}.intent'
        if intent.exists():
            state='verify_previous_request'
        else:
            with intent.open('x') as out:
                out.write(sha)
                out.flush()
                os.fsync(out.fileno())
            # All build artifacts must belong to this attempt, including cancelled jobs.
            api(f'actions/runs/{rid}/rerun','-X','POST')
            state='requested'
    return dict(at=int(time.time()),sha=sha,run=rid,state=state)


def main():
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    path=Path(__file__).with_suffix('.status.json')
    try:
        result=check(path.parent,args.apply)
    except Exception as exc:
        result=dict(at=int(time.time()),state='error',reason=type(exc).__name__)
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(result))
    tmp.replace(path)
    print(result)
    return int(result['state']=='error')


if __name__=='__main__':
    raise SystemExit(main())
