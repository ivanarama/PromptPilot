"""Bounded revalidation of owner-authorized Draft updates. Never execute a fork."""
import json
import os
from pathlib import Path
import re
import subprocess
import time

OID = re.compile(r'[0-9a-f]{40}')
ROOT = Path(__file__).resolve().parent


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def budget(pin):
    """A missing policy entry preserves the original single update."""
    value = (pin or {}).get('resync_limit', 0)
    require(type(value) is int and 0 <= value <= 2, 'invalid resync limit')
    return 1 + value


def enabled(pin):
    """Zero explicitly opts into quiet-window checks without any repeat writes."""
    if not pin or 'resync_limit' not in pin:
        return False
    budget(pin)
    return True


def history():
    return json.loads((ROOT / 'team_delivery.status.json').read_bytes())


def lineage(row, pin, head, api, *, binding=False):
    """Prove every prior transition back to the exact pinned user commit."""
    saved = history()
    depth = 0
    seen = set()
    current = head
    while current != pin['source']:
        require(depth < budget(pin) and current not in seen and OID.fullmatch(current),
                'documented sync limit')
        seen.add(current)
        commit = api('commits/' + current)
        require(commit['sha'] == current and len(commit['parents']) == 2, 'sync parents')
        previous, base = (p['sha'] for p in commit['parents'])
        require(OID.fullmatch(previous) and OID.fullmatch(base), 'sync parents')
        if depth == 0 and binding:
            require(row['revision'] == previous, 'sync receipt')
        elif depth == int(binding):
            require(row['revision'] == current and row['sync_previous'] == previous
                    and row['sync_base'] == base, 'sync receipt')
        record = saved.get(f"{row['pr']}-{previous}", {})
        require(record.get('job') == row['job'] and record.get('sync_requested')
                and record.get('previous') == previous and record.get('base') == base,
                'missing sync history')
        plan = record.get('document_plan')
        if plan is None:
            # One pre-upgrade receipt can be anchored by its original owner policy.
            require(previous == pin['source'] and base == pin.get('main'), 'missing tree proof')
            tree = pin.get('tree')
        else:
            require(plan['origin'] == pin['source'] and plan['digest'] == pin['digest']
                    and plan['hold_event'] == row['hold_event'] and plan['base'] == base
                    and plan['previous'] == previous, 'wrong tree proof')
            tree = plan['tree']
        require(tree and OID.fullmatch(tree) and commit['commit']['tree']['sha'] == tree,
                'unexpected merge tree')
        depth += 1
        current = previous
    if depth == int(binding):
        require(row['revision'] == pin['source'] and not row.get('sync_previous'), 'sync receipt')
    return depth


def merged_in_main(gh, numbers):
    """The open-PR projection cannot distinguish a completed merge from a missing row."""
    if not numbers or len(numbers) > 50 or not all(type(n) is int and n > 0 for n in numbers):
        return set()
    fields = ' '.join(f'p{n}:pullRequest(number:{n}){{number state merged baseRefName}}'
                      for n in sorted(numbers))
    query = '{repository(owner:"ivanarama",name:"onebase"){databaseId ' + fields + '}}'
    try:
        reply = gh('graphql', '-f', 'query=' + query)
        repo = reply['data']['repository']
        if reply.get('errors') or repo['databaseId'] != 1219160058:
            return set()
        return {n for n in numbers if repo.get(f'p{n}') == dict(
            number=n, state='MERGED', merged=True, baseRefName='main')}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RuntimeError):
        # Unknown status cannot free capacity. Retry at the next ordinary poll.
        return set()


def merge_pending(gh):
    """An actionable ship can obsolete an imminent sync. Ignore parked work."""
    query = '''{repository(owner:"ivanarama",name:"onebase"){
      pullRequests(first:100,states:OPEN,baseRefName:"main",labels:["ship"]){
        totalCount nodes{isDraft mergeStateStatus labels(first:50){totalCount nodes{name}}}
      }}}'''
    data = gh('graphql', '-f', 'query=' + query)
    require(not data.get('errors'), 'incomplete merge queue')
    queue = data['data']['repository']['pullRequests']
    require(len(queue['nodes']) == queue['totalCount'], 'incomplete merge queue')
    for item in queue['nodes']:
        labels = item['labels']
        require(len(labels['nodes']) == labels['totalCount'], 'incomplete merge queue')
        if item['isDraft'] or {v['name'] for v in labels['nodes']} & {'hold', 'needs-decision'}:
            continue
        if item['mergeStateStatus'] != 'DIRTY':
            return True
    return False


def stable(entry, main, depth, previous_at, now=None):
    now = int(time.time()) if now is None else now
    if entry.get('quiet_main') != main or not 0 < entry.get('quiet_since', 0) <= now:
        entry.update(quiet_main=main, quiet_since=now)
    require(not depth or 0 < previous_at <= now, 'missing prior update time')
    return now - entry['quiet_since'] >= 1800 and (not depth or now - previous_at >= 7200)


def fingerprint(diff):
    # Only object ids and line positions can differ. Include file modes, paths,
    # hunk sizes, headers, context, additions, removals and final newlines.
    diff = re.sub(rb'(?m)^index [0-9a-f]{40}\.\.[0-9a-f]{40}(?= |$)', b'index', diff)
    return re.sub(rb'(?m)^@@ -\d+(,\d+)? \+\d+(,\d+)? @@', rb'@@ -\1 +\2 @@', diff)


def predict(row, pin, main, repo, *, fetch=True):
    """Independently predict the full result in a dedicated bare Git cache."""
    head, origin, n = row['revision'], pin['source'], row['pr']
    require(type(n) is int and n > 0 and all(OID.fullmatch(x) for x in (head, origin, main)),
            'invalid sync coordinates')

    def git(*args):
        proc = subprocess.run(['git', '--no-replace-objects', '-c', 'maintenance.auto=false',
                               '-c', 'core.hooksPath=' + os.devnull, *args],
                              cwd=repo, capture_output=True, timeout=100,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        require(proc.returncode == 0, 'unverified merge tree')
        return proc.stdout

    require(git('rev-parse', '--is-bare-repository').strip() == b'true', 'bare cache required')
    if fetch:
        git('fetch', '--no-tags', '--no-write-fetch-head', '--no-recurse-submodules',
            'https://github.com/ivanarama/onebase.git', 'refs/heads/main', f'refs/pull/{n}/head')
    if row.get('sync_base'):
        require(OID.fullmatch(row['sync_base']) and row['sync_base'] != main, 'invalid prior base')
        git('merge-base', '--is-ancestor', row['sync_base'], main)
    tree = git('merge-tree', '--write-tree', head, main).strip().decode('ascii')
    require(OID.fullmatch(tree), 'noncanonical merge tree')
    def delta(start, end):
        return fingerprint(git('diff', '--no-ext-diff', '--no-textconv', '--no-renames',
                               '--full-index', '--no-color', start, end, '--'))
    original = delta(git('merge-base', '--all', origin, main).strip().decode('ascii'), origin)
    require(original and original == delta(main, tree), 'predicted edits changed')
    return dict(origin=origin, digest=pin['digest'], previous=head, base=main,
                hold_event=row['hold_event'], tree=tree)
