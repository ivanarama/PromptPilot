"""SYNC is a negative admission filter for the ordinary lane, never a merge authorization."""
import json
import os
from pathlib import Path
import re
import time

SHA = re.compile('[0-9a-f]{40}')
STOP = {'hold','needs-decision','manual','changes-requested'}
TTL = 900


def plan(mirror, now):
    if (not mirror or mirror.get('mode')!='app' or mirror.get('failure')
            or (mirror.get('generation')!=mirror.get('scanned') and not isinstance(mirror.get('changed'),list))
            or not 0<=now-mirror.get('captured',0)<TTL):
        return None
    rows=[]
    for p in mirror['rows'].values():
        labels=set(p['labels'])
        if (not p['pr'] or p['number'] in mirror.get('changed',()) or p.get('draft') is not False or labels & STOP
                or not {'reviewed','ship'}<=labels or not SHA.fullmatch(p.get('head') or '')
                or p.get('merge_state') not in ('CLEAN','BEHIND','DIRTY')):
            continue
        rows.append([p['number'],p['head'],p.get('updated'),p['merge_state']])
    return dict(repo=mirror['repo'],captured=mirror['captured'],rows=rows)


def save(directory, snapshot):
    target=Path(directory)/'pool-sync.json'
    raw=json.dumps(snapshot,sort_keys=True).encode()
    if target.exists() and target.read_bytes()==raw:
        return
    tmp=target.with_suffix(f'.{os.getpid()}.tmp')
    tmp.write_bytes(raw)
    tmp.replace(target)


def resume_green_bench(repo, snapshot, now):
    """Wake a paused MERGE schedule only. The ordinary worker still proves every gate."""
    from . import db, pipeline_insights as pi
    if (db.is_paused() or not isinstance(snapshot,dict) or snapshot.get('repo')!=repo
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repo)
            or type(snapshot.get('captured')) is not int or not 0<=now-snapshot['captured']<300):
        return False
    for series in db.list_series():
        if (not series['paused'] or series['ended'] or series.get('next_status')
                or series.get('last_verdict')!='НЕ СМОГ'):
            continue
        reason=series.get('auto_pause_reason') or ''
        match=re.fullmatch(r'#([1-9][0-9]*) — UNSTABLE из-за bench(?: без |, отсутствует )merge-cleanup-intent',
                           reason)
        if not match:
            continue
        number=int(match[1])
        sid,tid=series['id'],series['last_task_id']
        task=db.get_task(tid)
        queue=pi._matching_queue(task) if task else None
        if (not queue or queue[2]['id']!='merge' or queue[1]['repository'].lower()!=repo
                or task.series_id!=sid or not task.completed_at
                or task.completed_at.timestamp()>=snapshot['captured']):
            continue
        held=[item['record'] for item in db.list_pipeline_item_holds(sid)['holds']
              if item['number']==number]
        if len(held)!=1 or held[0].get('stage')!='merge':
            continue
        sha=held[0].get('head')
        rows=[r for r in snapshot['rows'] if r[0]==number]
        if (not SHA.fullmatch(sha or '') or len(rows)!=1 or len(rows[0])!=4
                or rows[0][1]!=sha or rows[0][3]!='CLEAN'):
            continue
        # SYNC only filters candidates. Prove the passing job against GitHub,
        # then re-read the open PR. Never retry a job, edit holds or issue a merge.
        prefix=f'repos/{repo}'
        data=pi._gh_api_json([f'{prefix}/commits/{sha}/check-runs?check_name=bench&filter=latest&per_page=100'])
        if data['total_count']!=1 or len(data['check_runs'])!=1:
            return False
        run=data['check_runs'][0]
        if (run['name']!='bench' or run['head_sha']!=sha or run['app']['id']!=15368
                or run['app']['slug']!='github-actions' or run['status']!='completed'
                or run['conclusion']!='success'):
            return False
        pr=pi._gh_api_json([f'{prefix}/pulls/{number}'])
        labels={label['name'] for label in pr['labels']}
        if (pr['number']!=number or pr['state']!='open' or pr['draft'] is not False
                or pr['base']['repo']['full_name'].lower()!=repo or pr['base']['ref']!='main'
                or pr['head']['repo']['full_name'].lower()!=repo or pr['head']['sha']!=sha
                or pr['mergeable'] is not True or pr['mergeable_state']!='clean'
                or pr['updated_at']!=rows[0][2] or labels & STOP
                or not {'ship','reviewed'}<=labels or db.is_paused()):
            return False
        return db.resume_resolved_pipeline_blocker(sid,tid)
    return False


def eligible(health):
    """Keep priority order, postponing a confirmed DIRTY prefix only for a measured alternative."""
    items=health.get('merge_executable') or []
    if (len(items)<2 or health.get('integration_owner') or health.get('state')=='red'
            or any(r.get('stage')!='merge' for r in items)
            or any(x.get('code')=='single_flight_barrier' for x in health.get('findings',[]))
            or not os.environ.get('PP_DATA_DIR')):
        return items
    try:
        root=Path(os.environ['PP_DATA_DIR'])
        if not (root/'pool-sync.enabled').is_file():
            return items
        data=json.loads((root/'pool-sync.json').read_bytes())
        if not data or not 0<=time.time()-data['captured']<TTL:
            return items
        states={(n,sha,updated):state for n,sha,updated,state in data['rows']}
        if len(states)!=len(data['rows']):
            return items
        for idx,row in enumerate(items):
            if (row['url']!=f"https://github.com/{data['repo']}/pull/{row['number']}"
                    or not SHA.fullmatch(row['head']) or not row.get('updated_at')):
                return items
            state=states.get((row['number'],row['head'],row['updated_at']))
            if state in ('CLEAN','BEHIND'):
                return items[idx:]
            if state!='DIRTY':
                return items
    except (OSError,TypeError,ValueError,KeyError,AttributeError):
        pass
    return items


def elected_base(health,target):
    rows=[x for x in health['merge_executable']
          if all(x.get(key)==target.get(key) for key in ('number','head','stage'))]
    if len(rows)!=1:
        raise ValueError('MERGE target missing or ambiguous')
    return rows[0].get('base_ref_oid')
