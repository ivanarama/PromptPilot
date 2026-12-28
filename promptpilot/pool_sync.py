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
