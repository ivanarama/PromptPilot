"""OneBase owner gate for reviewed Team forks. Read-only evidence and a separate delegate.

The scheduler owns the single ship slot, rules pin, full diff, final reread,
exclusive intent journal and label. This module never writes to GitHub.
"""
from datetime import datetime
import hashlib
import json
import re

if __package__:
    from . import team_delivery as delivery
else:
    import team_delivery as delivery

b=delivery.b
ci=delivery.ci
check=ci.check
OWNER=83814559


def load(name):
    return json.loads((delivery.ROOT/name).read_text(encoding='utf-8-sig'))


def members():
    policy=delivery.ROOT/'team_delivery.policy.json'
    if not policy.exists():
        return {}
    result={}
    for key,t in load(policy.name).items():
        if t.get('technical_ship') is not True or t.get('technical_followup') is not True:
            continue
        if (not all(type(t.get(k)) is int and t[k]>0 for k in ('member','user','fork'))
                or str(t['member'])!=key or not re.fullmatch('[a-z0-9-]{1,39}',t.get('login',''))):
            continue
        other=load('team_ci.policy.json').get(key,{})
        if all(other.get(k)==t[k] for k in ('member','login','user','fork')):
            result[t['member']]=t
    return result


def candidate(item):
    login=(item.get('author') or {}).get('login','').lower()
    fork=(item.get('headRepository') or {}).get('nameWithOwner','').lower()
    return (item.get('isCrossRepository') is True and fork==login+'/onebase'
            and any(t['login']==login for t in members().values()))


def timestamp(value):
    dt=datetime.fromisoformat(value.replace('Z','+00:00'))
    check(dt.tzinfo is not None,'missing timezone')
    return dt.timestamp()


def history(p,proof):
    check(p.get('isCrossRepository') is True and p['state']=='OPEN' and p['isDraft'] is False
          and p['baseRefName']=='main' and p['mergeStateStatus'] in ('CLEAN','BEHIND')
          and not p['reviews']['totalCount'] and not p['reviewThreads']['totalCount'],'manual history')
    for key in ('timelineItems','comments','labels'):
        check(len(p[key]['nodes'])==p[key]['totalCount'],'partial '+key)
    check(p['labels']['nodes']==[{'name':'reviewed'}],'unexpected labels')
    comments=p['comments']['nodes']
    check(len(comments)==3 and all(c['author']=={'login':'ivanarama'} and c['lastEditedAt'] is None
                                  for c in comments),'review comments')
    trail=[e for e in p['timelineItems']['nodes']
           if e['__typename'] not in ('CrossReferencedEvent','ReferencedEvent','ConnectedEvent')]
    check(len(trail)>=6 and all(e['__typename']=='PullRequestCommit' for e in trail[:-5])
          and trail[-6]['commit']['oid']==p['headRefOid']
          and [e['__typename'] for e in trail[-5:]]==[
              'ReadyForReviewEvent','IssueComment','IssueComment','LabeledEvent','IssueComment'],
          'fork history')
    ready=trail[-5]
    check(ready['actor']=={'login':'ivanarama'} and trail[-2]['actor']==ready['actor']
          and trail[-2]['label']['name']=='reviewed'
          and [trail[i]['databaseId'] for i in (-4,-3,-1)]==[c['databaseId'] for c in comments]
          and ready['createdAt']<comments[0]['createdAt']<comments[1]['createdAt']
          <=trail[-2]['createdAt']<=comments[2]['createdAt'],'publication order')
    body,_=proof(comments,p['headRefOid'],'reviewed',1)
    check(body.count('Блокирующее:')==body.count('Вердикт:')==1
          and '\nБлокирующее: нет.\n' in body and '\nВердикт: годится к мержу.\n' in body,
          'not approved')
    return ready['createdAt']


def assignment(host,p):
    n,h=p['number'],p['headRefOid']
    rows=[r for r in b.remote(host,'read',{}) if r.get('pr')==n]
    check(len(rows)==1,'assignment count')
    r=rows[0]
    t=members().get(r['member'])
    check(t and r['repo']==b.REPO and r['job'] and r['phase']=='taken'
          and r['job_state']=='submitted' and r['revision']==h and r['hold_event']
          and r['login']==t['login'] and r['acceptance'] in (None,'owner'),'assignment')
    phases=[x for x in b.remote(host,'phases',{}) if x['pr']==n]
    check(phases==[dict(job=r['job'],pr=n,revision=h,phase='review')],'not in review')
    entry=load('team_delivery.status.json').get(f'{n}-{h}',{})
    check(entry.get('state')=='ready' or entry.get('followup_state')=='ready','missing Ready receipt')
    review=entry.get('confirmation',{}) if entry.get('followup_state')=='ready' else entry
    check(review.get('job')==r['job'] and entry.get('ready_requested'),'unbound Ready')
    return r,t,entry,review


def identity(p,pr,r,t,review):
    head,base=pr['head'],pr['base']
    login=t['login']
    check(pr['number']==r['pr']==p['number'] and pr['node_id']==p['id']
          and pr['state']=='open' and pr['draft'] is False and pr['maintainer_can_modify'] is True
          and not pr['locked'] and pr['mergeable'] is True and pr['mergeable_state'].upper()==p['mergeStateStatus']
          and pr['updated_at']==p['updatedAt'] and pr['body']==p['body'] and pr['title']==p['title']
          and [l['name'] for l in pr['labels']]==['reviewed'],'PR changed')
    check(base['repo']['id']==ci.BASE_ID and base['repo']['full_name'].lower()==b.REPO
          and base['ref']=='main' and head['sha']==r['revision']==p['headRefOid']
          and head['ref']==p['headRefName'] and head['repo']['fork'] is True
          and head['repo']['id']==t['fork'] and head['repo']['owner']['id']==pr['user']['id']==t['user']
          and head['repo']['owner']['login'].lower()==pr['user']['login'].lower()==p['author']['login'].lower()==login
          and head['repo']['full_name'].lower()==p['headRepository']['nameWithOwner'].lower()==login+'/onebase',
          'fork binding')
    # REST may retain the last synchronized base on a BEHIND fork. Validate
    # both ends of that history. Only MERGE may update the branch.
    old=review['base']
    check(re.fullmatch('[a-f0-9]{40}',old) and base['sha'] in (old,p['main']),'unexpected base')
    if p['main']!=old:
        check(p['mergeStateStatus']=='BEHIND','base moved')
        relation=b.api(f"compare/{old}...{p['main']}?per_page=1")
        check(relation['status']=='ahead' and relation['behind_by']==0 and relation['ahead_by']>0
              and relation['base_commit']['sha']==relation['merge_base_commit']['sha']==old,
              'diverged main')
    issue=r['number']
    check((head['ref']==f"pp-team/{issue}-{r['job']}" or re.fullmatch(rf'fix/{issue}(?:-[a-zA-Z0-9._-]+)?',head['ref']))
          and re.match(rf'(?i)^Fixes #{issue}(?:\r?\n|$)',pr['body'])
          and timestamp(pr['created_at'])>=r['started'],'issue link')


def ready_touch(issue,r,ready,scope):
    if issue['updated_at'] in (r['held_stamp'],ready):
        return True
    # GitHub can refresh the linked issue one second after the Ready event.
    # Only a separately authorized HEAD can use this exception. Prove that
    # the intervening history consists of the original PR link alone.
    if not scope or timestamp(issue['updated_at'])-timestamp(ready)!=1:
        return False
    n=r['number']
    query=('query{repository(owner:"ivanarama",name:"onebase"){issue(number:'+str(n)+
           '){id updatedAt lastEditedAt comments(first:100){totalCount nodes{createdAt lastEditedAt}}}}}')
    answer=b.gh('graphql','-f','query='+query)
    check(not answer.get('errors'),'partial linked issue')
    view=answer['data']['repository']['issue']
    comments=view['comments']
    check(view['id']==issue['node_id'] and view['updatedAt']==issue['updated_at']
          and view['lastEditedAt'] is None and comments['totalCount']==len(comments['nodes'])==issue['comments']
          and all(c['lastEditedAt'] is None and timestamp(c['createdAt'])<timestamp(r['held_stamp'])
                  for c in comments['nodes']),'linked issue edited')
    events=b.api(f'issues/{n}/timeline?per_page=100')
    check(2<=len(events)<100 and events[-2].get('id')==r['hold_event']
          and events[-2]['event']=='labeled' and events[-2]['created_at']==r['held_stamp'],
          'issue timeline changed')
    link=events[-1]
    return (link['event']=='cross-referenced' and link['source']['issue']['html_url']==
            f"https://github.com/{b.REPO}/pull/{r['pr']}"
            and timestamp(r['held_stamp'])<=timestamp(link['created_at'])<timestamp(ready))


def receipt(p,r,entry,review,files,ready,scope=None):
    # GitHub can touch the linked issue at the exact Ready event. The original
    # audit digest must still bind its pre-Ready hold, job, SHA, body and files.
    issue=b.api(f"issues/{r['number']}")
    hold=b.event(r['number'])
    check(issue['state']=='open' and not issue['assignees'] and not issue.get('locked')
          and {l['name'] for l in issue['labels']}=={'hold','bug','ready-fix'}
          and hold.get('id')==r['hold_event'] and hold['event']=='labeled'
          and hold['actor']['id']==OWNER and hold['label']['name']=='hold'
          and ready_touch(issue,r,ready,scope),'issue changed')
    check(0<=timestamp(ready)-entry['ready_requested']<=120
          and review['audit_started']<=entry['ready_requested']
          and (p['lastEditedAt'] is None or timestamp(p['lastEditedAt'])<=timestamp(review['description'])),
          'Ready timing')
    data=[r['job'],r['revision'],r['held_stamp'],p['body'],files]
    digest=hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    check(review['audit_input']==digest and delivery.supported(review['audit'],files),'audit changed')
    return digest


def results(r,t,pr):
    h=r['revision']
    runs=b.api(f'actions/workflows/{ci.WORKFLOW_ID}/runs?event=pull_request&head_sha={h}')
    check(runs['total_count']==len(runs['workflow_runs'])==1,'ambiguous CI')
    run=runs['workflow_runs'][0]
    check(run['repository']['id']==ci.BASE_ID and run['head_repository']['id']==t['fork']
          and run['head_sha']==h and run['head_branch']==pr['head']['ref']
          and run['workflow_id']==ci.WORKFLOW_ID and run['path']==ci.WORKFLOW
          and run['event']=='pull_request' and run['status']=='completed' and run['conclusion']=='success'
          and run['actor']['id'] in (OWNER,t['user']) and run['triggering_actor']['id'] in (OWNER,t['user'])
          and [p['number'] for p in run['pull_requests']] in ([],[r['pr']]),'CI source')
    ci.check_workflows(r,pr)
    checks=b.api(f'commits/{h}/check-runs?per_page=100')
    check(delivery.green(checks,h) and all(
          j['head_sha']==h and j['check_suite']['id']==run['check_suite_id']
          and j['app']['id']==15368 and j['app']['slug']=='github-actions'
          and j['status']=='completed' and j['conclusion'] in ('success','skipped')
          for j in checks['check_runs']),'CI changed')
    return run['id'],run['run_attempt'],sorted((j['id'],j['name']) for j in checks['check_runs'])


def file_proof(row,trusted,pr,files):
    """Updating a draft does not authorize a ship decision on that draft."""
    key=str(row['pr'])
    grants=trusted.get('documented_ship',{})
    check(isinstance(grants,dict),'invalid ship policy')
    if key not in grants and not any(f['filename']=='docs/features.md' for f in files):
        return ci.check_files(pr,files)
    head=grants.get(key)
    check(isinstance(head,str) and re.fullmatch('[a-f0-9]{40}',head)
          and head==row['revision']==pr['head']['sha'],'missing ship authorization')
    pin=ci.document_pin(row,trusted)
    peer=load('team_ci.policy.json').get(str(row['member']),{})
    check(pin and ci.sync.enabled(pin) and pin==ci.document_pin(row,peer),'ship source mismatch')
    checked=ci.checked_changes(row,trusted,pr,files,source=head==pin['source'])
    check(checked==pin,'missing documented diff')
    return head,json.dumps(pin,sort_keys=True)


def evidence(p,files,host,proof):
    ready=history(p,proof)
    r,t,entry,review=assignment(host,p)
    pr=b.api(f"pulls/{p['number']}")
    identity(p,pr,r,t,review)
    check(0<len(files)==pr['changed_files']<=8 and pr['additions']+pr['deletions']<=400
          and any(f['filename'].endswith('_test.go') and f['additions']>0 for f in files),'scope')
    scope=file_proof(r,t,pr,files)
    digest=receipt(p,r,entry,review,files,ready,scope)
    runs=results(r,t,pr)
    return (r['member'],r['job'],r['hold_event'],t['user'],t['fork'],digest,scope,runs)


def same_diff(first,second):
    """Called after identical HEAD, main, file receipts and CI have been verified twice."""
    if first==second:
        return True
    left,right=first.split('\n'),second.split('\n')
    if len(left)!=len(right):
        return False
    index=re.compile(r'index ([0-9a-f]{9,40})\.\.([0-9a-f]{9,40})( 100644)?')
    for i,(a,b) in enumerate(zip(left,right)):
        if a==b:
            continue
        # Only Git metadata, never a context line or text in a hunk.
        if not i or not (left[i-1].startswith('diff --git a/') or
                         i>=2 and left[i-1]=='new file mode 100644'
                         and left[i-2].startswith('diff --git a/')):
            return False
        x,y=index.fullmatch(a),index.fullmatch(b)
        if not x or not y or x[3]!=y[3]:
            return False
        if not all(x[j].startswith(y[j]) or y[j].startswith(x[j]) for j in (1,2)):
            return False
    return True


def judge(p,diff):
    """Use the configured off-machine restricted profile, without local fallback."""
    host=(delivery.ROOT/'team_audit.host').read_text(encoding='ascii').strip()
    raw=json.dumps(dict(pr=p,diff=diff),ensure_ascii=False).encode()
    check(len(raw)<=200000,'ship input too large')
    reply=json.loads(delivery.remote_audit(host,'ship',raw))
    check(reply['digest']==hashlib.sha256(raw).hexdigest(),'remote input changed')
    result=reply['result']
    reason=' '.join(result['reason'].split())
    check(result['decision'] in ('SHIP','SKIP') and result['head']==p['headRefOid']
          and reason.isprintable() and 15<=len(reason)<=600,'invalid delegate response')
    return f"{result['decision']} {result['head']} {reason}"
