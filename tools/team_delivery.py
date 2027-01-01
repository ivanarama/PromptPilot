"""Owner runner for a single verified contributor draft. No checkout, test execution or merge."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

if __package__:
    from . import team_ci as ci, team_audit, team_audit_windows
else:
    import team_ci as ci
    import team_audit
    import team_audit_windows

b=ci.board
check=ci.check
sync=ci.sync
ROOT=Path(__file__).resolve().parent
REQUIRED={'build','lint','postgres-integration','vuln','smoke','e2e','test-windows','launcher-webview-build'}


def audit_memory(held):
    """Apply the pool thresholds before launching a separate Codex process on Windows."""
    if os.name!='nt':
        return True
    import ctypes
    from ctypes import wintypes
    if __package__:
        from promptpilot.pool_resources import pressure
    else:
        from pool_resources import pressure
    class Memory(ctypes.Structure):
        _fields_=[('length',wintypes.DWORD),('load',wintypes.DWORD),
                  ('total',ctypes.c_ulonglong),('free',ctypes.c_ulonglong),
                  ('other',ctypes.c_ulonglong*5)]
    mem=Memory()
    mem.length=ctypes.sizeof(mem)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
        return False
    return not pressure(mem.free//1048576,mem.total//1048576,held)[0]


def green(data,sha):
    rows=data['check_runs']
    valid=[r for r in rows if r['name'] in REQUIRED]
    return (len(rows)==data['total_count']<100 and len(valid)==len(REQUIRED)
            and {r['name'] for r in valid}==REQUIRED
            and all(r.get('head_sha')==sha and r.get('app',{}).get('id')==15368
                    and r.get('app',{}).get('slug')=='github-actions'
                    and r.get('status')=='completed' and r.get('conclusion')=='success' for r in valid)
            and all(r.get('conclusion') in ('success','skipped','neutral') for r in rows))


def check_draft(row,trusted,pr,sha):
    check(row['member']==trusted['member'] and row['login']==trusted['login']
          and row['job_state']=='submitted' and row['phase']=='taken' and row['hold_event'],'assignment')
    ci.check_pr(dict(row,revision=sha),pr,trusted)
    check(pr.get('maintainer_can_modify') is True and not pr.get('locked'),'author control')


def split_documents(pr,files):
    check(len(files)==pr['changed_files'] and len({f['filename'] for f in files})==len(files),'partial diff')
    code=[]
    for f in files:
        if f['filename'] not in ('docs/features.md','docs/forms.md'):
            code.append(f)
            continue
        patch=f.get('patch')
        check(f.get('status')=='modified' and not f.get('previous_filename')
              and patch and patch.startswith('@@ ') and '\x00' not in patch
              and sum(line.startswith('+') for line in patch.splitlines())==f['additions']
              and sum(line.startswith('-') for line in patch.splitlines())==f['deletions'],
              'invalid documentation patch')
    check(code,'no code')
    return code


def returned_files(pr, files):
    """Validate a documented correction for a receipt or read-only report, never CI or Ready."""
    code=split_documents(pr,files)
    ci.check_files(dict(changed_files=len(code)),code)
    return code


DOC_PATH=re.compile(r'(?:README|QUICKSTART|docs/(?!(?i:agents|claude)\.)[a-zA-Z0-9_-]+)\.md')


def documentation_delta(relation):
    """Recognize one documentation commit following a verified linear comparison."""
    changes=relation.get('files') or []
    if relation.get('total_commits')!=1 or not 0<len(changes)<=8:
        return None
    delta={}
    for f in changes:
        name=f['filename']
        patch=f.get('patch')
        if (not DOC_PATH.fullmatch(name)
                or name in delta or f.get('status')!='modified' or f.get('previous_filename')
                or not re.fullmatch('[0-9a-f]{40}',f.get('sha') or '')
                or not patch or not patch.startswith('@@ ') or '\x00' in patch
                or sum(line.startswith('+') for line in patch.splitlines())!=f.get('additions')
                or sum(line.startswith('-') for line in patch.splitlines())!=f.get('deletions')):
            return None
        delta[name]=f['sha']
    return delta


def inspect(row,trusted,pr,sha,tests=True,*,advisory=False,receipt=False,feedback_only=False,docs=None,
            documented_source=False,binding=False):
    check_draft(row,trusted,pr,sha)
    issue=b.api(f"issues/{row['number']}")
    event=b.event(row['number'])
    check(issue['state']=='open' and not issue['assignees'] and issue['updated_at']==row['held_stamp']
          and {l['name'] for l in issue['labels']}=={'hold','bug','ready-fix'}
          and event.get('id')==row['hold_event'] and event['event']=='labeled'
          and event['actor']['login'].lower()=='ivanarama','issue changed')
    path=f"pulls/{row['pr']}"
    files=b.api(path+'/files?per_page=100')
    if docs is not None:
        # This is a receipt, never an audit, CI approval or Ready decision.
        check(not (tests or advisory or receipt or feedback_only) and docs
              and trusted.get('technical_followup') is True and row.get('acceptance') in ('ci_fix','revision')
              and sha!=row['revision'] and len(files)==pr['changed_files']==len({f['filename'] for f in files})
              and docs.items()<={f['filename']:f.get('sha') for f in files}.items(),'documentation receipt')
        check(all(f['status'] in ('modified','added') and not f.get('previous_filename')
                  and (DOC_PATH.fullmatch(f['filename']) or ci.PATH.fullmatch(f['filename'])
                       or re.fullmatch(r'internal/(?:[a-zA-Z0-9_-]+/)+[a-zA-Z0-9_-]+\.go',f['filename']))
                  and f.get('patch') and f['patch'].startswith('@@ ')
                  and sum(line.startswith('+') for line in f['patch'].splitlines())==f['additions']
                  and sum(line.startswith('-') for line in f['patch'].splitlines())==f['deletions']
                  for f in files),'unsupported documentation correction')
    elif receipt:
        check(not advisory and not tests,'receipt scope')
        returned_files(pr,files)
    elif advisory or feedback_only:
        # This input can never authorize CI, branch writes or Ready.
        # Keep the full patch in the report. A documented correction must pass
        # the receipt policy and the existing completeness checks on the code.
        if feedback_only:
            code=split_documents(pr,files)
            check(all(re.fullmatch(r'internal/(?:ui(?:/static)?|widget|configfmt|configcheck|cli|query|dsl/interpreter)/[a-zA-Z0-9_-]+\.(?:go|js)',
                                   f['filename']) for f in code),'manual feedback scope')
        else:
            code=returned_files(pr,files) if any(f['filename'].startswith('docs/') for f in files) else files
        check(len(files)==pr['changed_files'] and all(
            f['status'] in ('modified','added') and not f.get('previous_filename')
            and re.fullmatch(r'(?:internal|tools|e2e)/(?:[a-zA-Z0-9_-]+/)+[a-zA-Z0-9_.-]+\.(?:go|js|json)',f['filename'])
            and f.get('patch') and sum(line.startswith('+') for line in f['patch'].splitlines())==f['additions']
            and sum(line.startswith('-') for line in f['patch'].splitlines())==f['deletions']
            for f in code),'unsupported advisory diff')
    else:
        ci.checked_changes(row,trusted,pr,files,source=documented_source,binding=binding)
    check(all('\x00' not in x['patch'] for x in files)
          and any(x['filename'].endswith(('_test.go','_test.js','.spec.js') if advisory or feedback_only else '_test.go')
                  and x['additions']>0 for x in files),'tests required')
    if tests:
        check(green(b.api(f'commits/{sha}/check-runs?filter=latest&per_page=100'),sha),'ci pending or failed')
    return issue,files


def review_payload(issue,pr,files,main):
    """Bounded snippets from the upstream repository only. Never check out or run a fork."""
    data=dict(issue=issue['body'],description=pr['body'],
              files=[dict(filename=f['filename'],patch=f['patch']) for f in files])
    check(re.fullmatch('[0-9a-f]{40}',main),'invalid main')
    refs=[]
    if any(f['filename']=='internal/cli/schema_navigation.go' for f in files):
        refs.append(('internal/metadata/homepage.go',r'const DefaultMessageSeconds|case "", MessagesPanel|if hp\.MessageSeconds|if h == nil \|\| h\.MessageSeconds'))
    for f in files:
        name=f['filename']
        if (f['status']!='modified' or name.endswith(('_test.go','_test.js','.spec.js'))
                or not re.fullmatch(r'internal/(?:[a-zA-Z0-9_-]+/)+[a-zA-Z0-9_-]+\.(?:go|js)',name)):
            continue
        ranges=re.findall(r'(?m)^@@ -(\d+)(?:,\d+)? \+\d+',f['patch'])
        if ranges:
            refs.append((name,int(ranges[0])))
    for name,anchor in refs[:2]:
        if len(json.dumps(data,ensure_ascii=False))>37000:
            break
        obj=b.api(f'contents/{name}?ref={main}')
        if (obj.get('type')!='file' or obj.get('path')!=name or obj.get('encoding')!='base64'
                or obj.get('size',0)>750000):
            continue
        raw=base64.b64decode(''.join(obj['content'].split()),validate=True)
        check(len(raw)==obj['size'],'incomplete base excerpt')
        lines=raw.decode('utf-8').splitlines()
        anchors=[anchor-1] if isinstance(anchor,int) else [
            i for i,line in enumerate(lines) if re.search(anchor,line)]
        radius=12 if isinstance(anchor,int) else 3
        selected=sorted({j for i in anchors[:10] for j in range(max(0,i-radius),min(len(lines),i+radius+1))})
        text='\n'.join(f'{j+1}: {lines[j][:260]}' for j in selected)[:2400]
        if text:
            data.setdefault('upstream',{})[name]=text
    return data


def windows_worker():
    path = ROOT/'team_audit.windows.json'
    if not path.exists():
        return None
    cfg = json.loads(path.read_bytes())
    for field in ('host','coordinator'):
        check(re.fullmatch(r'(?:[a-zA-Z0-9][a-zA-Z0-9_-]*@)?[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}',
                           cfg[field]),'worker address')
    check(re.fullmatch(r'[a-zA-Z0-9_-]{1,40}',cfg['node']),'worker node')
    return cfg


SSH_OPTIONS=['ssh','-T','-o','BatchMode=yes','-o','ConnectTimeout=5','-o','ForwardAgent=no',
             '-o','StrictHostKeyChecking=yes','-o','ClearAllForwardings=yes']


def idle_worker(cfg):
    # Only the coordinator has the control key. Do not copy it to either worker.
    source="""import json,urllib.request,pathlib
key=(pathlib.Path.home()/'.promptpilot-pool/control.key').read_text().strip()
req=urllib.request.Request('http://10.0.0.2:8744/v1/status',data=b'{}',
    headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
s=json.load(urllib.request.urlopen(req,timeout=5))
name,repo=PARAMS
node=next(x for x in s['nodes'] if x['name']==name and x['repo']==repo)
if (0<=s['now']-node['seen']<90 and not node['central_paused'] and not node['outside']
        and 'review' in (node['available'] or '').split(',')
        and any(q['repo']==repo and q['stage']=='review' and q['enabled'] for q in s['queue'])
        and not any(r['node']==name and not r['finished'] for r in s['runs'])):
    print('idle')
"""
    proc=subprocess.run([*SSH_OPTIONS,cfg['coordinator'],'python3 -I -B -'],
                        input=source.replace('PARAMS',repr((cfg['node'],b.REPO))).encode(),
                        capture_output=True,check=True,timeout=14,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    return proc.stdout.strip()==b'idle'


def remote_audit(host, mode, raw=b''):
    if host=='windows-worker':
        cfg=windows_worker()
        check(cfg and mode in ('probe','run') and idle_worker(cfg),'worker unavailable')
        command=[*SSH_OPTIONS,cfg['host'],
                 'py -3.12 -I -B .promptpilot-audit/team_audit_windows.py '
                 +team_audit_windows.fingerprint()+' '+team_audit.fingerprint()+' '+mode]
    else:
        check(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}',host) and mode in ('probe','run','ship'),'audit host')
        command=[*SSH_OPTIONS,host,
                 'python3 -I -B ~/.promptpilot-pool/team_audit.py '+team_audit.fingerprint()+' '+mode]
    proc=subprocess.run(command,input=raw,check=True,timeout=330 if mode=='run' else 18,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                        capture_output=True)
    check(len(proc.stdout)<=32768,'audit response too large')
    return proc.stdout.strip()


def audit_target(held):
    if (ROOT/'team_audit.windows.json').is_file():
        try:
            if remote_audit('windows-worker','probe')==b'ready':
                return 'windows-worker'
        except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError):
            pass
    path=ROOT/'team_audit.host'
    if path.exists():
        host=path.read_text(encoding='ascii').strip()
        try:
            if remote_audit(host,'probe')==b'ready':
                return host
        except (OSError,subprocess.SubprocessError,ValueError):
            pass
    return 'local' if audit_memory(held) else None


def verdict(payload,host='local'):
    if host=='local':
        return team_audit.verdict(payload)
    raw=json.dumps(payload,ensure_ascii=False).encode()
    check(len(raw)<=200000,'review too large')
    reply=json.loads(remote_audit(host,'run',raw))
    check(reply['digest']==hashlib.sha256(raw).hexdigest(),'remote input changed')
    result=reply['result']
    check(isinstance(result,dict) and set(result)<={'outcome','quote','reason','file','usage'}
          and result.get('outcome') in ('ready','manual','revise')
          and all(isinstance(result.get(k),str) for k in ('quote','reason','file')),'invalid audit')
    return result


def supported(answer,files,outcome='ready'):
    quote=answer.get('quote','')
    return (answer.get('outcome')==outcome and isinstance(quote,str) and quote.startswith('+')
            and not quote.startswith('+++ ')
            and len(quote.strip())>=12 and bool(answer.get('reason','').strip())
            and any(answer.get('file')==f['filename'] and quote in f['patch'].splitlines() for f in files))


def revision_note(answer,files):
    if not supported(answer,files,'revise'):
        return None
    reason=' '.join(answer['reason'].split())
    if not reason.isprintable() or re.search(
            r'(?i)https?://|www\.|@|[<>\x60]|gh[pousr]_|github_pat_|bearer |token=|[a-z0-9_/-]{48}',reason):
        return None
    return f"{answer['file']} — {reason}"[:320]


def correction(old,head,relation):
    commits=relation.get('commits',[])
    if (relation.get('status')!='ahead' or relation.get('behind_by')!=0
            or relation['base_commit']['sha']!=old or relation['merge_base_commit']['sha']!=old
            or not 1<=len(commits)<=20 or relation['ahead_by']!=len(commits)
            or relation['total_commits']!=len(commits)):
        return False
    for commit in commits:
        if [p['sha'] for p in commit['parents']]!=[old]:
            return False
        old=commit['sha']
    return old==head


def verify_parents(commit,sha,previous,base):
    return commit['sha']==sha and [p['sha'] for p in commit['parents']]==[previous,base]


def sync_required(pr,main,sha):
    # A pull request's base.sha may still name the previous comparison base.
    relation=b.api(f'compare/{main}...{sha}?per_page=1')
    behind=pr['mergeable_state']=='behind'
    check(relation['base_commit']['sha']==main and relation['ahead_by']>0,'base changed')
    if behind:
        check(relation['status']=='diverged' and relation['behind_by']>0,'unexpected history')
    else:
        check(pr['base']['sha']==main and relation['status']=='ahead' and not relation['behind_by'],
              'base changed')
    return behind


def failed_leaf(data,run):
    jobs=data['jobs']
    check(len(jobs)==data['total_count']<100 and all(j.get('run_attempt')==run.get('run_attempt',1)
          and j.get('status')=='completed' and j.get('run_id')==run['id']
          and j.get('head_sha')==run['head_sha'] for j in jobs),'ambiguous jobs')
    failed=[j for j in jobs if j['conclusion'] not in ('skipped','success','neutral')]
    check(len(failed)==1 and failed[0]['name'] in REQUIRED and type(failed[0]['id']) is int
          and failed[0]['id']>0,'non-leaf or multiple failures')
    return failed[0]


def classify_failure(job,notes,files):
    # Only an unassigned hosted runner can prove this infrastructure failure.
    # A string printed by a test, or a benchmark regression, cannot authorize a retry.
    if (job.get('runner_id')==0 and job.get('runner_name')=='' and job.get('steps')==[]
            and job.get('labels') in (['ubuntu-latest'],['windows-latest'],['macos-latest'])
            and job.get('conclusion') in ('cancelled','failure') and any(
                a.get('message')=='The job was not acquired by Runner of type hosted even after multiple attempts'
                for a in notes)):
        return 'runner'
    if job['conclusion']=='failure' and job['name'] in ('lint','build','test-windows'):
        for a in notes:
            if (a.get('annotation_level')=='failure' and type(a.get('start_line')) is int
                    and 0<a['start_line']<10**7 and a.get('path') in {f['filename'] for f in files}):
                return f"CI · {job['name']} · {a['path']}:{a['start_line']} · Проверьте замечание в Checks"
    return None


def retry_once(job,sha):
    # Atomic before the POST. On interrupted/ambiguous writes require inspection.
    path=ROOT/f"job-{job['id']}-{sha}.intent"
    try:
        with path.open('x') as f:
            f.write(str(int(time.time())))
    except FileExistsError:
        return 'retry already requested'
    subprocess.run(['gh','api','--hostname','github.com','--silent','-X','POST',
                    f"repos/{b.REPO}/actions/jobs/{job['id']}/rerun"],
                   check=True,timeout=35,stderr=subprocess.DEVNULL,
                   creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    return 'runner retry'


def diagnose(row,trusted,call,read,apply):
    sha=row['revision']
    check(re.fullmatch('[0-9a-f]{40}',sha),'sha')
    path=f"pulls/{row['pr']}"
    pr=b.api(path)
    _,files=inspect(row,trusted,pr,sha,False)
    runs=b.api(f'actions/workflows/{ci.WORKFLOW_ID}/runs?event=pull_request&head_sha={sha}')
    check(runs['total_count']==len(runs['workflow_runs'])==1,'ambiguous run')
    run=runs['workflow_runs'][0]
    url=f"actions/runs/{int(run['id'])}"
    approval=b.api(url+'/attempts/1') if run['run_attempt']==2 else None
    ci.check_run(row,pr,run,trusted,failed=True,approval=approval)
    jobs=('/attempts/2/jobs?per_page=100' if approval else '/jobs?filter=all&per_page=100')
    job=failed_leaf(b.api(url+jobs),run)
    notes=b.api(f"check-runs/{job['id']}/annotations?per_page=100")
    kind=classify_failure(job,notes,files)
    if not kind or (approval and kind=='runner'):
        return 'CI needs inspection'
    if not apply:
        return 'eligible retry' if kind=='runner' else 'eligible CI feedback'
    check(b.gh('user')['login'].lower()=='ivanarama','identity')
    ci.check_workflows(row,pr)
    fresh=b.api(path)
    check(inspect(row,trusted,fresh,sha,False)[1]==files and fresh['base']['sha']==pr['base']['sha']
          and fresh['updated_at']==pr['updated_at'] and fresh['head']['ref']==pr['head']['ref'],'target changed')
    again=b.api(url)
    ci.check_run(row,fresh,again,trusted,failed=True,approval=approval)
    check(again['id']==run['id'] and read()==row,'assignment changed')
    if kind=='runner':
        return retry_once(job,sha)
    check(call('acceptance',dict(row,decision='ci_fix',note=kind)),'assignment changed')
    return 'revision'


def citation_retry(row,trusted,entry):
    """Only a completed, uncitable report can be proposed for one fresh remote read."""
    return (trusted.get('retry_unverified') is True and trusted.get('remote_reports_only') is True
            and entry.get('advice_state')=='unverified advice' and entry.get('advice_started')
            and row.get('job') and entry.get('advice_job')==row['job']
            and not any(k in entry for k in ('prior_advice','advice','confirmation','followup_state',
                                             'ready_requested','sync_requested')))


def owner_report(row,trusted,read,save,entry,apply,*,second_for=None):
    """Only local evidence. Never clear owner decisions or grant write access."""
    check(trusted.get('owner_report') is True and row.get('acceptance')=='owner','not opted in')
    retry=citation_retry(row,trusted,entry)
    check(not entry.get('advice_started') or retry,'already attempted')
    n,sha=row['pr'],row['revision']
    path=f'pulls/{n}'
    pr=b.api(path)
    issue,files=inspect(row,trusted,pr,sha,advisory=True)
    check(pr.get('mergeable') is True and pr['mergeable_state'] in ('behind','clean','blocked'),'conflict or unknown')
    main=b.api('commits/main')['sha']
    if second_for is not None:
        outcome=second_for.get('outcome')
        check(outcome in ('ready','revise') and second_for.get('updated')==pr['updated_at']
              and second_for.get('head')==sha and supported(second_for,files,outcome),'stale report')
    if not apply:
        return 'eligible_report'
    host='windows-worker' if second_for is not None else audit_target(entry.get('advice_state')=='memory_wait')
    if not host or (trusted.get('remote_reports_only') is True and host=='local'):
        return 'memory_wait'
    payload=review_payload(issue,pr,files,main)
    check(read()==row,'assignment changed')
    if retry:
        entry['prior_advice']={k:v for k,v in entry.items() if k.startswith('advice_')}
        entry['advice_state']='retry started'
    entry.update(advice_host=host,advice_started=int(time.time()),advice_job=row['job'])
    save()
    answer=verdict(payload) if host=='local' else verdict(payload,host)
    fresh=b.api(path)
    issue2,files2=inspect(row,trusted,fresh,sha,advisory=True)
    check(pr['updated_at']==fresh['updated_at'] and pr['base']['sha']==fresh['base']['sha']
          and issue['updated_at']==issue2['updated_at'] and files==files2 and read()==row
          and b.api('commits/main')['sha']==main,'report target changed')
    outcome=answer.get('outcome')
    check(outcome in ('ready','revise','manual') and supported(answer,files,outcome),'unverified advice')
    check(revision_note(dict(answer,outcome='revise'),files),'unsafe advice')
    entry['advice']=dict(answer,base=main,head=sha,updated=pr['updated_at'],
                         reason=' '.join(answer['reason'].split())[:320])
    return 'reported'


def resync_wait(row,entry,main,now,previous_at):
    """Wait out active changes to main only on a subsequent owner sync."""
    if not row.get('sync_previous'):
        return 0
    if entry.get('quiet_main')!=main or not 0<entry.get('quiet_since',0)<=now:
        entry.update(quiet_main=main,quiet_since=now)
    return max(0,entry['quiet_since']+1800-now,previous_at+7200-now if previous_at else 0)


def followup_kind(row,trusted,entry):
    """An owner report may nominate a draft for a second, blind review only."""
    a=entry.get('advice',{})
    if (trusted.get('technical_followup') is not True or trusted.get('owner_report') is not True
            or row.get('acceptance')!='owner' or entry.get('advice_state')!='reported'
            or not row.get('job') or entry.get('advice_job')!=row['job']
            or a.get('head')!=row['revision'] or not a.get('updated')
            or entry.get('sync_requested') or entry.get('ready_requested')):
        return None
    if entry.get('state')=='independent review' and a.get('outcome')=='ready':
        return 'ready'
    if entry.get('state')=='path or binary' and a.get('outcome')=='ready':
        pin=ci.document_pin(row,trusted)
        if pin and pin['source']==row['revision']:
            return 'ready'
    if entry.get('state') in ('path or binary','independent review') and a.get('outcome')=='revise':
        return 'revise'
    return None


def followup_due(row,trusted,stage,entry,saved,now):
    if (stage!='owner' or not followup_kind(row,trusted,entry)
            or entry.get('followup_next',0)>now):
        return False
    if entry.get('followup_done') and not (
            entry.get('followup_state')=='stale confirmation'
            and sync.enabled(ci.document_pin(row,trusted))
            and entry.get('confirmation',{}).get('audit',{}).get('outcome')=='ready'
            and not entry.get('retired_checks')):
        return False
    if entry.get('confirmation',{}).get('audit_started'):
        return bool(entry['confirmation'].get('audit'))
    return report_slot(trusted,saved,now)


def interrupted_read(row,trusted,entry,now):
    """One locally pinned retry of a lost read, never a write or a completed vote."""
    retries=trusted.get('retry_interrupted_audit')
    grant=retries.get(str(row['pr'])) if isinstance(retries,dict) else None
    started=entry.get('audit_started')
    return (isinstance(grant,dict) and type(started) is int and started>0 and now-started>=21600
            and type(grant.get('started')) is int and grant['started']==started
            and grant.get('head')==row['revision'] and grant.get('job')==row['job']
            and trusted.get('remote_reports_only') is True and row.get('acceptance') is None
            and entry.get('audit_host') in ('promptpilot-mac','windows-worker')
            and entry.get('phase') in ('audit','sync')
            and not any(k in entry for k in ('audit','audit_input','ready_requested','sync_requested',
                                              'confirmation','interrupted_read','advice_started'))
            and sync.enabled(ci.document_pin(row,trusted)))


def operate(row,trusted,call,read,save,entry,apply,*,capacity,previous_at=0,followup=False):
    n,sha=row['pr'],row['revision']
    path=f'pulls/{n}'
    pr=b.api(path)
    if pr['state']!='open' or not pr['draft']:
        return 'in_review' if pr['state']=='open' else 'closed'
    head=pr['head']['sha']
    check(re.fullmatch('[0-9a-f]{40}',head) and re.fullmatch('[0-9a-f]{40}',sha),'sha')
    kind=None
    if followup:
        kind=followup_kind(row,trusted,entry)
        check(kind and head==sha and entry['advice']['updated']==pr['updated_at'],'stale nomination')
    elif row.get('acceptance')=='owner' and head==sha:
        return 'owner'
    if head!=sha:
        reply=row.get('acceptance') in ('revision','ci_fix') and not entry.get('sync_requested')
        docs=None
        if reply:
            check(not entry.get('ready_requested'),'nonlinear correction')
            relation=b.api(f'compare/{sha}...{head}?per_page=21')
            check(correction(sha,head,relation),'nonlinear correction')
            if trusted.get('technical_followup') is True:
                docs=documentation_delta(relation)
        else:
            check(entry.get('sync_requested') and entry.get('previous')==sha and entry.get('job')==row['job']
                  and verify_parents(b.api('commits/'+head),head,sha,entry['base']),'author updated')
        confirmed_reply=(reply and row.get('acceptance')=='revision'
                         and entry.get('followup_state')=='revision'
                         and entry.get('advice_job')==row['job'] and trusted.get('technical_followup') is True)
        receipt={'feedback_only':True} if confirmed_reply else {'receipt':True}
        if docs and not confirmed_reply:
            receipt={'docs':docs}
        _,files=inspect(row,trusted,pr,head,False,**(receipt if reply else {'binding':True}))
        fresh=b.api(path)
        check_draft(row,trusted,fresh,head)
        if reply:
            check(inspect(row,trusted,fresh,head,False,**receipt)[1]==files,'correction changed')
        check(fresh['base']['sha']==pr['base']['sha'] and fresh['head']['ref']==pr['head']['ref']
              and fresh['updated_at']==pr['updated_at'] and read()==row,'head changed')
        if not apply:
            return 'rebind'
        check(call('reply_head' if reply else 'sync_head',
                   dict(row,updated_head=head,base=pr['base']['sha'] if reply else entry['base'])),'assignment changed')
        return 'rebound'
    check(pr.get('mergeable') is True and pr['mergeable_state'] in ('behind','clean','blocked','unstable'),'conflict or unknown')
    if entry.get('sync_requested') or entry.get('ready_requested'):
        return 'verify_previous_request'
    pin=ci.document_pin(row,trusted)
    bounded=sync.enabled(pin)
    if apply and bounded and pr['mergeable_state']=='behind':
        # Cheap negative checks first. Only the full reads below can allow a write.
        check_draft(row,trusted,pr,sha)
        observed=b.api('commits/main')['sha']
        if not sync.stable(entry,observed,bool(row.get('sync_previous')),previous_at):
            return 'wait_stable_main'
        if not capacity():
            return 'sync_capacity'
        if sync.merge_pending(b.gh):
            return 'wait_merge'
    scope={'feedback_only':True} if kind=='revise' else {}
    if kind=='ready' and entry.get('state')=='path or binary':
        scope={'documented_source':True}
    issue,files=inspect(row,trusted,pr,sha,**scope)
    if followup:
        check(supported(entry['advice'],files,kind) and
              revision_note(dict(entry['advice'],outcome='revise'),files),'invalid nomination')
    main=b.api('commits/main')['sha']
    behind=sync_required(pr,main,sha)
    if scope.get('documented_source'):
        check(behind and not row.get('sync_previous'),'initial sync only')
    if behind and pin and not bounded and row.get('sync_previous')==pin['source']:
        raise ValueError('documented sync limit')
    check(b.api('contents/'+ci.WORKFLOW+'?ref='+main)['sha']==ci.WORKFLOW_BLOB,'workflow changed')
    related=b.gh(f"search/issues?q=repo:{b.REPO}+is:pr+is:open+in:body+%23{row['number']}")
    check(not related['incomplete_results'] and related['total_count']==1
          and related['items'][0]['number']==n,'competing PR')
    check(not b.api("git/matching-refs/heads/fix/"+str(row['number'])),'competing branch')
    reviews=b.api(path+'/reviews?per_page=100')
    check(len(reviews)<100 and not any(r['state']=='CHANGES_REQUESTED' for r in reviews),'review requested')
    if bounded and behind:
        depth=sync.lineage(row,pin,sha,b.api)
        check(depth<sync.budget(pin),'documented sync limit')
    if not apply:
        if followup:
            return 'eligible_confirmation'
        return 'eligible_sync' if behind else 'eligible_audit'
    check(b.gh('user')['login'].lower()=='ivanarama','identity')
    proof=hashlib.sha256(json.dumps([row['job'],sha,issue['updated_at'],pr['body'],files],
                                  sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    # Keep previous reports and the original audit immutable. The second
    # reviewer receives upstream excerpts and the patch, never the first vote.
    review=entry.setdefault('confirmation',{}) if followup else entry
    if bounded and behind:
        if not sync.stable(entry,main,depth,previous_at):
            return 'wait_stable_main'
    if bounded and review.get('audit') and review.get('base')!=main:
        check(review.get('job')==row['job'] and review.get('audit_input')==proof
              and review.get('description')==pr['updated_at']
              and supported(review['audit'],files),'stale audit')
        retired=entry.setdefault('retired_checks',[])
        check(len(retired)<2,'fresh review limit')
        fields=('job','audit','audit_host','audit_started','description','audit_input','base')
        retired.append({k:review.pop(k) for k in fields if k in review})
        return 'fresh_review'
    if (kind=='ready' and behind and row.get('sync_previous')
            and entry.get('followup_state') in ('wait_stable_main','sync_capacity')
            and review.get('audit',{}).get('outcome')=='ready' and review.get('base')!=main
            and review.get('job')==row['job'] and review.get('audit_input')==proof
            and review.get('description')==pr['updated_at'] and not entry.get('superseded_confirmation')):
        # A new main invalidates the vote. Wait for it to settle before spending
        # one more review, then let the normal interval guard admit that review.
        if not resync_wait(row,entry,main,int(time.time()),previous_at):
            entry['superseded_confirmation']=entry.pop('confirmation')
        return 'wait_stable_main'
    if not review.get('audit'):
        retry=bool(review.get('audit_started'))
        if retry:
            check(not followup and bounded and interrupted_read(row,trusted,entry,int(time.time())),
                  'audit interrupted')
        host=audit_target(entry.get('followup_state' if followup else 'state')=='memory_wait')
        if not host or ((followup or bounded) and trusted.get('remote_reports_only') is True and host=='local'):
            return 'memory_wait'
        payload=review_payload(issue,pr,files,main)
        if followup or retry:
            check(read()==row,'assignment changed')
        if retry:
            entry['interrupted_read']=dict(host=entry['audit_host'],started=entry['audit_started'],
                                           head=sha,job=row['job'])
        review['audit_host']=host
        review['audit_started']=int(time.time())
        save()
        answer=verdict(payload) if host=='local' else verdict(payload,host)
        review.update(audit=answer,base=main,job=row['job'],description=pr['updated_at'],audit_input=proof)
        save()
    answer=review.get('audit',{})
    check(review.get('job')==row['job'] and review.get('audit_input')==proof,'stale audit')
    note=revision_note(answer,files)
    if followup:
        check(review['base']==main and review['description']==pr['updated_at'],'stale confirmation')
        check(supported(answer,files,kind) and revision_note(dict(answer,outcome='revise'),files),
              'reviewers disagree')
        if kind=='revise':
            check(note and all(answer[k]==entry['advice'][k] for k in ('file','quote'))
                  and answer['file']+' — '+' '.join(answer['reason'].split())==note,
                  'finding mismatch')
    if not note:
        check(supported(answer,files),'independent review')
        if not behind:
            check(review['base']==main and review['description']==pr['updated_at'],'stale audit')
        elif not bounded and resync_wait(row,entry,main,int(time.time()),previous_at):
            return 'wait_stable_main'
    plan=None
    if bounded and behind and not note:
        check(review['base']==main and review['description']==pr['updated_at'],'stale audit')
        plan=sync.predict(row,pin,main,ROOT/'document-sync.git')
    fresh=b.api(path)
    issue2,files2=inspect(row,trusted,fresh,sha,**scope)
    check(issue2['updated_at']==issue['updated_at'] and fresh['updated_at']==pr['updated_at']
          and fresh['mergeable'] is True and fresh['mergeable_state']==pr['mergeable_state']
          and fresh['base']['sha']==pr['base']['sha'] and files2==files,'target changed')
    check(read()==row,'assignment changed')
    if plan and sync.merge_pending(b.gh):
        return 'wait_merge'
    check(b.api('commits/main')['sha']==main,'main changed')
    if note:
        check(call('confirmed_revision' if followup else 'acceptance',
                   dict(row,decision='revision',note=note)),'assignment changed')
        return 'revision'
    check(not scope.get('feedback_only'),'feedback cannot authorize publication')
    if behind:
        if not capacity():
            return 'sync_capacity'
        if plan:
            entry['document_plan']=plan
        entry.update(sync_requested=int(time.time()),job=row['job'],base=main,previous=sha)
        save()
        b.api(path+'/update-branch','-X','PUT','-f','expected_head_sha='+sha)
        return 'sync_requested'
    entry['ready_requested']=int(time.time())
    save()
    result=b.gh('graphql','-f','query=mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{number headRefOid isDraft}}}',
                '-f','id='+pr['node_id'])
    check(result['data']['markPullRequestReadyForReview']['pullRequest']==dict(number=n,headRefOid=sha,isDraft=False),
          'readback required')
    return 'ready'


def sync_capacity(saved,jobs,phase,now,*,single=False):
    """Do not fill Actions with new syncs when previous ones still wait for runners."""
    waiting=set()
    for key,entry in saved.items():
        at=entry.get('sync_requested')
        if not at:
            continue
        if at>now-900:
            return False
        if not single and at<=now-7200:
            continue
        n=int(key.split('-',1)[0])
        if single and at<=now-7200:
            current=jobs.get(n,{})
            if key.split('-',1)[1] not in (current.get('revision'),current.get('sync_previous')):
                continue
        if jobs.get(n,{}).get('job')==entry.get('job') and phase(n) in (
                None,'ci','approval','changed','verify'):
            waiting.add(n)
    if single and waiting:
        # A submitted job can outlive its CI while Team verifies its result.
        # Neither a missing projection nor a changed revision proves completion.
        if any(phase(n) in ('ci','approval') for n in waiting):
            return False
        waiting-=sync.merged_in_main(b.gh,waiting)
    return len(waiting)<(1 if single else 2)


def report_slot(trusted,saved,now):
    # Only an opt-in remote lane may shorten the gap. Never catch up on restart.
    remote = trusted.get('remote_reports_only') is True
    gap = trusted.get('remote_interval',900) if remote else 900
    if type(gap) is not int or not 300 <= gap <= 900:
        gap = 900
    return not any(v.get('advice_started',0)>now-gap or v.get('confirmation',{}).get('audit_started',0)>now-gap
                   or v.get('private_check',{}).get('advice_started',0)>now-gap
                   for v in saved.values())


def report_due(row,trusted,stage,entry,saved,now):
    remote=trusted.get('remote_reports_only') is True if trusted else False
    if (not trusted or trusted.get('owner_report') is not True or stage!='owner'
            or row.get('acceptance')!='owner' or (entry.get('advice_started') and not citation_retry(row,trusted,entry))
            or entry.get('advice_next',0)>now or not report_slot(trusted,saved,now)):
        return False
    if entry.get('advice_state')=='memory_wait':
        host=audit_target(True)
        return bool(host and (not remote or host!='local'))
    return True


def sync_time(saved,row):
    prev=row.get('sync_previous')
    old=saved.get(f"{row['pr']}-{prev}",{}) if prev else {}
    return old.get('sync_requested',0) if old.get('job')==row['job'] else 0


def owner_route(row,entry):
    """Read-only grouping. Never use a private assessment as a delivery receipt."""
    a=entry.get('advice',{})
    if (row.get('acceptance')!='owner' or not a or entry.get('advice_state')!='reported'
            or entry.get('advice_job')!=row.get('job') or a.get('head')!=row['revision']):
        return 'Нет подтверждённого заключения'
    if entry.get('followup_state') in ('reviewers disagree','finding mismatch'):
        return 'Расхождение оценок'
    if entry.get('followup_state') in ('memory_wait','wait_stable_main','sync_capacity',
                                        'wait_merge','fresh_review','sync_requested','ready'):
        return 'В работе у планировщика'
    if a.get('outcome')=='manual':
        return 'Требуется разбор'
    second=entry.get('private_check',{})
    if second.get('advice_job')==row['job'] and second.get('advice_started'):
        other=second.get('advice',{})
        if (second.get('state')!='reported' or other.get('head')!=row['revision']
                or other.get('updated')!=a.get('updated')):
            return 'Повторная проверка без подтверждения'
        if other.get('outcome')!=a.get('outcome'):
            return 'Расхождение оценок'
        if other.get('outcome')=='revise':
            if any(other[k]!=a[k] for k in ('file','quote')):
                return 'Расхождение оценок'
            return 'Дважды отмечена одна строка'
        return 'Две положительные оценки, нужен допуск'
    return ('Проверить замечание' if a.get('outcome')=='revise' else 'Проверить границы допуска')


def private_due(row,trusted,entry,saved,now):
    if (not trusted or trusted.get('windows_second_opinion') is not True
            or trusted.get('owner_report') is not True or trusted.get('remote_reports_only') is not True
            or entry.get('confirmation') or entry.get('ready_requested') or entry.get('sync_requested')
            or entry.get('advice_host')=='windows-worker'
            or entry.get('private_check',{}).get('advice_started')
            or entry.get('private_check',{}).get('next',0)>now
            or entry.get('state') not in ('path or binary','manual inspection')
            or not entry.get('advice',{}).get('updated') or not row.get('job')
            or owner_route(row,entry) not in ('Проверить замечание','Проверить границы допуска')
            or followup_kind(row,trusted,entry) and not entry.get('followup_done')):
        return False
    # All members share the rolling counter. Only the private Windows lane is configurable.
    limit=trusted.get('private_daily_limit',4)
    if type(limit) is not int or not 1<=limit<=12:
        return False
    starts=[v.get('private_check',{}).get('advice_started',0) for v in saved.values()]
    return (sum(stamp>now-86400 for stamp in starts)<limit and report_slot(trusted,saved,now))


def private_pass(jobs,phase,policy,saved,save,rows,now):
    """Called only on an otherwise idle tick. This function has no publication callback."""
    if not (ROOT/'team_audit.windows.json').is_file():
        return
    for n,row in sorted(jobs.items()):
        if phase(n)!='owner':
            continue
        entry=saved.get(f"{n}-{row['revision']}",{})
        trusted=policy.get(str(row['member']))
        if not private_due(row,trusted,entry,saved,now):
            continue
        try:
            if remote_audit('windows-worker','probe')!=b'ready':
                return
        except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError):
            return
        private=entry.setdefault('private_check',{})
        try:
            state=owner_report(row,trusted,lambda:rows().get(n),save,private,True,
                               second_for=entry['advice'])
        except Exception as exc:
            state=type(exc).__name__
        private.update(state=state,next=now+21600)
        save()
        print(n,'independent owner check',state,flush=True)
        return


def report_text(jobs,phase,saved,now):
    """Private owner view. Suppress detached results, code snippets and model instructions."""
    lines=[time.strftime('%Y-%m-%d %H:%M UTC',time.gmtime(now)),
           'Предварительная проверка Draft PR. Публикация и приёмка требуют отдельных проверок.']
    groups={}
    for n,row in sorted(jobs.items()):
        if phase(n)=='owner':
            key=owner_route(row,saved.get(f"{n}-{row['revision']}",{}))
            groups.setdefault(key,[]).append(f'#{n}')
    for key,items in sorted(groups.items()):
        lines.append(f"{key} ({len(items)}) · {', '.join(items)}")
    labels={'ready':'К проверке сопровождающим','revise':'Есть замечание','manual':'Нужен разбор'}
    reasons={'path or binary':'Путь вне списка автоматической приёмки или нет текстового патча',
             'manual inspection':'Изменения требуют проверки кода сопровождающим',
             'independent review':'Первой проверке не хватило оснований для решения',
             'memory_wait':'Ожидает освобождения памяти',
             'tests required':'Не найдены новые проверки',
             'unsupported advisory diff':'Нужна ручная проверка состава изменений',
             'report target changed':'Во время проверки изменились исходные данные',
             'review too large':'Изменения превышают размер автоматической проверки',
             'unverified advice':'Проверяющий не подтвердил вывод ссылкой на код',
             'unsafe advice':'Предварительный вывод скрыт до ручной проверки',
             'ci pending or failed':'Ожидает успешного CI'}
    for n,row in sorted(jobs.items()):
        if phase(n)!='owner':
            continue
        sha=row['revision']
        entry=saved.get(f'{n}-{sha}',{})
        advice=entry.get('advice',{})
        line=f'#{n} · {sha[:10]} · https://github.com/{b.REPO}/pull/{n}'
        if (advice and entry.get('advice_job')==row['job'] and advice.get('head')==sha
                and row.get('acceptance')=='owner'):
            detail=f"{labels[advice['outcome']]} · {advice['file']} · {advice['reason'][:320]}"
        else:
            state=entry.get('advice_state') or entry.get('state')
            detail=reasons.get(state,'Без автоматической рекомендации')
            if entry.get('advice_started') and not advice:
                detail+=' · Проверить журнал запуска'
            elif row.get('acceptance')=='owner' and not entry.get('advice_started'):
                detail+=' · Нет заключения'
        state=entry.get('followup_state')
        if state and entry.get('advice_job')==row['job']:
            detail+=' · '+{'revision':'Замечание доставлено в кабинет','ready':'Передано в REVIEW',
                            'sync_requested':'Запрошено обновление ветки','sync_capacity':'Ожидает CI',
                            'memory_wait':'Ожидает свободного исполнителя',
                            'wait_stable_main':'Ожидает стабильного main',
                            'reviewers disagree':'Оценки не совпали','finding mismatch':'Замечания различаются'
                            }.get(state,'Требуется разбор')
        extra=entry.get('private_check',{})
        if extra and extra.get('advice_job')==row['job']:
            detail+=' · '+owner_route(row,entry)
        lines.extend(('',line,detail))
    return '\n'.join(lines)+'\n'


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--host',required=True)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--pr',type=int)
    args=parser.parse_args()
    check(re.fullmatch(r'[\w][\w.@-]*',args.host),'host')
    def call(action,data):
        return b.remote(args.host,action,data)
    def rows():
        return {r['pr']:r for r in call('read',{}) if r.get('pr') and r.get('job_state')=='submitted'}
    policy=json.loads((ROOT/'team_delivery.policy.json').read_text(encoding='utf-8-sig'))
    path=ROOT/'team_delivery.status.json'
    original=path.read_bytes() if path.exists() else None
    saved=json.loads(original) if original is not None else {}
    def save():
        nonlocal original
        if args.apply:
            updated=json.dumps(saved).encode()
            with tempfile.NamedTemporaryFile(dir=ROOT,delete=False) as f:
                tmp=Path(f.name)
                f.write(updated)
            try:
                if (path.read_bytes() if path.exists() else None)!=original:
                    raise RuntimeError('concurrent delivery state update')
                tmp.replace(path)
                original=updated
            finally:
                tmp.unlink(missing_ok=True)
    now=int(time.time())
    jobs=rows()
    phases={(d['job'],d['revision']):d['phase'] for d in call('phases',{})}
    def phase(n):
        row=jobs[n]
        return phases.get((row['job'],row['revision']))
    def order(n):
        e=saved.get(str(n)+'-'+jobs[n]['revision'],{})
        trusted=policy.get(str(jobs[n]['member']))
        if trusted and followup_due(jobs[n],trusted,phase(n),e,saved,now):
            return (1 if e['advice']['outcome']=='ready' else 3,e.get('followup_next',0),n)
        return (0 if phase(n)=='changed' else 6 if phase(n)=='owner' and e.get('advice_started')
                else 4 if phase(n)=='owner' and e.get('state')=='independent review'
                else 5 if phase(n)=='owner' else 1 if phase(n)=='audit' or e.get('audit') else
                2 if phase(n)=='failure' else 3,
                e.get('at',0),n)
    receipts=0
    for n in sorted(jobs,key=order):
        row=jobs[n]
        trusted=policy.get(str(row['member']))
        if args.pr and args.pr!=n:
            continue
        if not trusted:
            if args.apply and phase(n) in ('audit','sync'):
                call('attention',dict(row,phase=phase(n)))
            continue
        entry=saved.setdefault(str(n)+'-'+row['revision'],{})
        def capacity():
            return sync_capacity(saved,jobs,phase,int(time.time()),
                                 single=sync.enabled(ci.document_pin(row,trusted)))
        if followup_due(row,trusted,phase(n),entry,saved,now):
            try:
                state=operate(row,trusted,call,lambda:rows().get(n),save,entry,args.apply,
                              capacity=capacity,
                              previous_at=sync_time(saved,row),followup=True)
            except Exception as exc:
                state=str(exc)[:65] if type(exc) is ValueError else type(exc).__name__
            retry=state in ('memory_wait','wait_stable_main','sync_capacity','wait_merge','fresh_review',
                            'CalledProcessError','TimeoutExpired','ci pending or failed','conflict or unknown')
            entry.update(followup_state=state,followup_next=int(time.time())+600,followup_done=not retry)
            save()
            print(n,'confirmation',state,flush=True)
            break
        if report_due(row,trusted,phase(n),entry,saved,now):
            try:
                state=owner_report(row,trusted,lambda:rows().get(n),save,entry,args.apply)
            except Exception as exc:
                state=str(exc)[:65] if type(exc) is ValueError else type(exc).__name__
            if state=='memory_wait' and citation_retry(row,trusted,entry):
                entry['advice_next']=now+300
            else:
                entry.update(advice_state=state,advice_next=now+(300 if state=='memory_wait' else 21600))
            save()
            print(n,'owner report',state,flush=True)
            break
        if not args.pr and phase(n) not in ('sync','audit','failure') and not (
                phase(n)=='changed' and (entry.get('sync_requested') or row.get('acceptance') in ('revision','ci_fix'))):
            continue
        if row.get('acceptance') in ('revision','owner') and phase(n)!='changed':
            continue
        if row.get('acceptance')=='ci_fix' and phase(n)=='failure':
            continue
        if (not args.pr and phase(n) in ('audit','sync') and entry.get('state')=='memory_wait'
                and not audit_target(True)):
            continue
        retry_diagnosis=(phase(n)=='failure' and entry.get('state')=='run changed'
                         and not entry.get('checked_approval'))
        retry_docs=(phase(n)=='changed' and row.get('acceptance') in ('revision','ci_fix')
                    and entry.get('state')=='path or binary' and not entry.get('receipt_checked'))
        if (not args.pr and entry.get('phase')==phase(n) and entry.get('next',0)>now
                and not retry_diagnosis and not retry_docs):
            continue
        try:
            if retry_docs:
                entry['receipt_checked']=True
            if phase(n)=='failure':
                entry['checked_approval']=True
                state=diagnose(row,trusted,call,lambda:rows().get(n),args.apply)
            else:
                state=operate(row,trusted,call,lambda:rows().get(n),save,entry,args.apply,
                              capacity=capacity,
                              previous_at=sync_time(saved,row))
        except Exception as exc:
            state=str(exc)[:65] if type(exc) is ValueError else type(exc).__name__
        delay=120 if state in ('sync_requested','verify_previous_request','memory_wait') else 1800
        if state in ('wait_stable_main','sync_capacity','wait_merge','fresh_review'):
            delay=600
        if phase(n)=='failure' and state not in ('runner retry','CalledProcessError','TimeoutExpired'):
            delay=21600
        entry.update(state=state,at=now,next=now+delay,phase=phase(n))
        save()
        if args.apply and phase(n) in ('audit','sync') and state in {
                'path or binary','manual inspection','independent review','scope','tests required','review too large'}:
            call('acceptance',dict(row,decision='owner',note=state))
        elif args.apply and phase(n) in ('audit','sync') and state in {
                'assignment','issue changed','audit interrupted','author control','stale audit',
                'review requested','competing PR','competing branch','workflow changed'}:
            call('attention',dict(row,phase=phase(n)))
        print(n,state,flush=True)
        # Batch only completed assignments to new revisions. Never batch GitHub mutations.
        if (not args.pr and phase(n)=='changed' and state=='rebound'
                and row.get('acceptance') in ('revision','ci_fix') and not entry.get('sync_requested')):
            receipts+=1
            if receipts<3 and int(time.time())-now<180:
                continue
        break
    else:
        if args.apply and not args.pr:
            private_pass(jobs,phase,policy,saved,save,rows,int(time.time()))
    if args.apply and any(t.get('owner_report') is True for t in policy.values()):
        report=ROOT/'team_owner_report.txt'
        tmp=report.with_suffix('.tmp')
        tmp.write_text(report_text(jobs,phase,saved,int(time.time())),encoding='utf-8')
        tmp.replace(report)


if __name__=='__main__':
    main()
