"""Opt-in second opinion on the quality of TRIAGE, isolated from FIX and PR approvals."""
from datetime import datetime
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

if __package__:
    from . import team_accept as t, team_evidence as worker
else:
    import team_accept as t
    import team_evidence as worker

ROOT = Path(__file__).resolve().parent
REPO = 'ivanarama/onebase'
SHA = re.compile('[0-9a-f]{40}')
SOURCE = r'((?:internal|cmd|tools|examples|docs|e2e|Plans)/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(?:go|js|ts|yaml|md))'


def transact(db, request):
    """One outstanding run per project. The job SHA and old ruling are never rewritten."""
    db.row_factory = sqlite3.Row
    now = int(time.time())
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS team_evidence(
            job INTEGER PRIMARY KEY, original TEXT, base TEXT, token TEXT, started INTEGER,
            finished INTEGER, result TEXT, proof TEXT)""")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_superseded'").fetchone():
            return None
        row = """SELECT j.id,j.number,j.stage,j.repo,j.report,j.revision,j.member,j.started,a.checked,
            s.previous,b.hold_event,b.held_stamp,f.pr
            FROM jobs j JOIN members m ON m.id=j.member AND m.repo=j.repo
            JOIN assessments a ON a.job=j.id JOIN team_superseded s ON s.job=j.id
            LEFT JOIN fix_board b ON b.repo=j.repo AND b.number=j.number
            LEFT JOIN jobs f ON f.id=b.job AND f.repo=j.repo AND f.number=j.number AND f.stage='fix'
            WHERE j.state='submitted' AND j.repo='ivanarama/onebase' AND j.stage='triage'
            AND j.pr IS NULL AND j.report IS NOT NULL AND a.reason='stale' AND a.checked=s.checked
            AND s.previous IN ('manual','disagree') AND NOT m.revoked
            AND NOT EXISTS(SELECT 1 FROM team_exclusions x WHERE x.repo=j.repo AND x.number=j.number)"""
        # A skipped input did not start a model. It should not consume a review slot.
        def busy():
            return db.execute("""SELECT 1 FROM team_evidence WHERE
                (started>? AND result NOT IN ('changed','insufficient'))
                OR (finished IS NULL AND started>?)""",(now-240,now-1200)).fetchone()
        if request and request['action']=='inspect_error':
            failed=db.execute(row+''' AND j.id=? AND EXISTS (SELECT 1 FROM team_evidence e
                WHERE e.job=j.id AND e.result='error' AND e.original=j.revision AND e.base=?)''',
                              (request['id'],request['base'])).fetchone()
            return dict(failed) if failed else None
        if request is None:
            if busy():
                return None
            r=db.execute(row+""" AND NOT EXISTS(SELECT 1 FROM team_evidence e WHERE e.job=j.id)
                             ORDER BY f.pr IS NULL,j.id LIMIT 1""").fetchone()
            return dict(r) if r else None
        job=request['job']
        current=db.execute(row+" AND j.id=?",(job['id'],)).fetchone()
        if not current or dict(current)!=job:
            return False
        token=request['token']
        if request['action']=='skip':
            if request['result'] not in ('changed','insufficient') or busy():
                return False
            return db.execute('''INSERT OR IGNORE INTO team_evidence
                    (job,original,base,token,started,finished,result,proof) VALUES(?,?,?,?,?,?,?,?)''',
                    (job['id'],job['revision'],request['base'],token,now,now,request['result'],'{}')).rowcount==1
        if request['action']=='claim':
            if busy():
                return False
            return db.execute("""INSERT OR IGNORE INTO team_evidence(job,original,base,token,started)
                VALUES(?,?,?,?,?)""",(job['id'],job['revision'],request['base'],token,now)).rowcount==1
        if request['action']=='retry':
            db.execute('''CREATE TABLE IF NOT EXISTS team_evidence_error(
                job INTEGER PRIMARY KEY,base TEXT,proof TEXT,started INTEGER,finished INTEGER)''')
            if not db.execute('''INSERT OR IGNORE INTO team_evidence_error
                    SELECT job,base,proof,started,finished FROM team_evidence WHERE job=? AND result='error'
                    AND original=? AND base=? AND finished IS NOT NULL''',
                    (job['id'],job['revision'],request['base'])).rowcount:
                return False
            db.execute('''UPDATE team_evidence SET token=?,started=?,finished=NULL,result=NULL,proof=NULL
                       WHERE job=?''',(token,now,job['id']))
            return True
        if request['action']!='finish' or request['result'] not in (
                'changed','manual','disagree','double','error','insufficient'):
            raise ValueError('invalid result')
        proof=request['proof']
        if request['result']=='double' and (len(proof.get('opinions',[]))!=2
                or not all(o.get('result')=='checked' and o.get('quote_digest')
                           for o in proof['opinions']) or not proof.get('input')):
            raise ValueError('missing independent evidence')
        if not db.execute("""UPDATE team_evidence SET finished=?,result=?,proof=? WHERE job=? AND
            token=? AND original=? AND base=? AND finished IS NULL AND started BETWEEN ? AND ?""",
            (now,request['result'],json.dumps(proof),job['id'],token,job['revision'],
             request['base'],now-1200,now)).rowcount:
            return False
        if request['result']=='double':
            db.execute("UPDATE assessments SET reason='double',checked=? WHERE job=?",(now,job['id']))
            db.execute("UPDATE jobs SET state='accepted' WHERE id=? AND state='submitted'",(job['id'],))
        return True


def relay(host, request=None):
    src = ('import sqlite3,json,time\n'+inspect.getsource(transact)
           +"\nwith sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True,timeout=8) as db:\n"
           +" print(json.dumps(transact(db,json.loads("+repr(json.dumps(request))+"))))")
    return json.loads(subprocess.check_output(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=7',host,
                      'python3 -B -'],input=src.encode(),timeout=30,creationflags=t.NO_WINDOW))


def remote(host, mode, raw=b''):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.@_-]{1,100}',host) or mode not in ('probe','run'):
        raise ValueError('invalid worker')
    cmd='py -3.12 -I -B D:/Projects/PP/team_evidence.py '+worker.fingerprint()+' '+mode
    result=subprocess.check_output(['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
               '-o','ConnectTimeout=7','-o','ForwardAgent=no','-o','ClearAllForwardings=yes',host,cmd],
               input=raw,timeout=600 if mode=='run' else 50,creationflags=t.NO_WINDOW)
    if len(result)>32000:
        raise ValueError('large response')
    return result.strip()


def git(repo,*args):
    return subprocess.check_output(['git','--no-replace-objects','-C',str(repo),*args],
                                   timeout=25,creationflags=t.NO_WINDOW,stderr=subprocess.DEVNULL)


def excerpts(repo, job, base):
    old=job['revision']
    if not SHA.fullmatch(old or '') or not SHA.fullmatch(base):
        return 'insufficient',[]
    try:
        git(repo,'cat-file','-e',base+'^{commit}')
    except subprocess.CalledProcessError:
        # No checkout, branch, tracking ref or FETCH_HEAD changes in the owner's worktree.
        git(repo,'fetch','--quiet','--no-write-fetch-head','--no-tags','--no-recurse-submodules',
            'https://github.com/ivanarama/onebase.git','refs/heads/main')
    git(repo,'merge-base','--is-ancestor',old,base)
    paths=sorted(set(re.findall(r'\b'+SOURCE+r'\b',job['report'])))
    if not 1<=len(paths)<=10:
        return 'insufficient',[]
    if git(repo,'diff','--no-ext-diff','--no-textconv','--name-only',old,base,'--',*paths):
        return 'changed',[]
    blocks=[]
    for path in paths:
        locs=re.findall(re.escape(path)+r'[:#]L?([1-9]\d{0,5})(?:[-–]L?([1-9]\d{0,5}))?', job['report'])
        if not locs:
            continue
        spec=old+':'+path
        if int(git(repo,'cat-file','-s',spec))>2000000:
            return 'insufficient',[]
        lines=git(repo,'cat-file','blob',spec).decode('utf8').splitlines()
        spans=[]
        for a,b in sorted((int(a),int(b or a)) for a,b in locs):
            if not 1<=a<=b<=len(lines) or b-a>160:
                return 'insufficient',[]
            lo,hi=max(a-20,1),min(b+20,len(lines))
            if spans and lo<=spans[-1][1]+1:
                spans[-1][1]=max(hi,spans[-1][1])
            else:
                spans.append([lo,hi])
        for lo,hi in spans:
            blocks.append([path,lo,'\n'.join(lines[lo-1:hi])])
    if not blocks or len(json.dumps(blocks,ensure_ascii=False))>51000:
        return 'insufficient',[]
    return 'ok',blocks


def snapshot(job):
    issue=t.github(f"repos/{REPO}/issues/{job['number']}")
    labels=sorted(x['name'] for x in issue['labels'])
    if (issue['number']!=job['number'] or issue['state']!='open' or issue.get('pull_request')
            or issue['assignees'] or issue['locked'] or set(labels)-{'bug','ready-fix','hold'}
            or not {'bug','ready-fix'}<=set(labels)):
        return None
    # On a reserved issue evaluate only the prior report. Never touch the assignment or its PR.
    if 'hold' in labels and (not job['pr'] or not job['hold_event'] or job['held_stamp']!=issue['updated_at']):
        return None
    comments=t.github(f"repos/{REPO}/issues/{job['number']}/comments?per_page=100")
    if len(comments)!=issue['comments'] or len(comments)>=100 or len(issue['body'] or '')>15000:
        return None
    triage=[c['body'] for c in comments if c['user']['login']=='ivanarama'
            and c['author_association']=='OWNER' and c['created_at']==c['updated_at']
            and datetime.fromisoformat(c['created_at'].replace('Z','+00:00')).timestamp()<=job['started']
            and c['body'].startswith('**Триаж.') and '<!-- pp:triage -->' in c['body'].splitlines()]
    if len(triage)!=1 or len(triage[0])>7500:
        return None
    return dict(title=issue['title'],body=issue['body'] or '',updated=issue['updated_at'],
                original_triage=triage[0],labels=labels)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def decide(raw, blocks, reply):
    if reply.get('digest')!=digest(raw) or len(reply.get('answers',[])) not in (1,2):
        raise ValueError("invalid evidence response")
    proof=dict(input=digest(raw),opinions=[])
    for answer in reply["answers"]:
        quote=answer["quote"].strip()
        usage={k:v for k,v in answer.get("usage",{}).items() if k in
               ("input_tokens","cached_input_tokens","output_tokens") and type(v) is int}
        good=(answer["result"]=="checked" and 20<=len(quote)<=200
              and len(answer["reason"].strip())>=12 and any(quote in text for _,_,text in blocks))
        proof["opinions"].append(dict(result='checked' if good else 'manual',
                quote_digest=digest(quote.encode()),usage=usage,reason=answer["reason"][:380]))
        if not good:
            return ('manual' if len(proof['opinions'])==1 else 'disagree'),proof
    if len(proof['opinions'])!=2:
        raise ValueError("missing second opinion")
    return 'double',proof


def encode(job,issue,blocks):
    return json.dumps(dict(repo=REPO,stage='triage',issue=issue,report=job['report'],
                           excerpts=blocks),ensure_ascii=False).encode()


def recover(host,checkout,record):
    """Recover a completed, owner-held response after a transport error. No model call."""
    base=record['base']
    job=relay(host,dict(action='inspect_error',id=record['job'],base=base))
    if not job or t.github('repos/'+REPO+'/git/ref/heads/main')['object']['sha']!=base:
        return False
    status,blocks=excerpts(checkout,job,base)
    issue=snapshot(job)
    if not issue or status!='ok':
        return False
    result,proof=decide(encode(job,issue,blocks),blocks,record['reply'])
    if snapshot(job)!=issue or t.github('repos/'+REPO+'/git/ref/heads/main')['object']['sha']!=base:
        return False
    req=dict(job=job,base=base,token=os.urandom(16).hex())
    return relay(host,dict(req,action='retry')) and relay(host,dict(req,action='finish',result=result,proof=proof))


def run(host):
    cfg=ROOT/'team_recheck.policy.json'
    if not cfg.is_file():
        return
    settings=json.loads(cfg.read_text(encoding='utf8'))
    job=relay(host)
    if not job:
        return
    node=settings['worker']
    checkout=Path(settings['checkout'])
    if job["repo"]!=REPO or job['stage']!='triage' or remote(node,'probe')!=b'ready':
        return
    def main_head():
        return t.github('repos/'+REPO+'/git/ref/heads/main')['object']['sha']
    base=main_head()
    try:
        result,blocks=excerpts(checkout,job,base)
    except (subprocess.CalledProcessError, UnicodeError):
        result,blocks='insufficient',[]
    issue=snapshot(job) if result=='ok' else None
    if result=='ok' and not issue:
        result='insufficient'
    req=dict(action='claim',job=job,base=base,token=os.urandom(16).hex())
    if result!='ok':
        # An SSH failure must not leave a job running if no worker was needed.
        relay(host,dict(req,action='skip',result=result))
        return
    if not relay(host,req):
        return
    proof={}
    step='prepare'
    try:
        if result=='ok':
            raw=encode(job,issue,blocks)
            if len(raw)>175000:
                result='insufficient'
            else:
                step='worker'
                reply=json.loads(remote(node,'run',raw))
                step='verify'
                result,proof=decide(raw,blocks,reply)
                step='readback'
                latest=main_head()
                if snapshot(job)!=issue:
                    result='changed'
                elif latest!=base:
                    proof['verified_base']=latest
                    if excerpts(checkout,job,latest)!=('ok',blocks) or main_head()!=latest:
                        result='changed'
    except Exception as exc:
        result='error'
        proof={"error":type(exc).__name__,"step":step,"code":getattr(exc,"returncode",None)}
    decision=dict(req,action='finish',result=result,proof=proof)
    try:
        ok=relay(host,decision)
    except (OSError,subprocess.SubprocessError):
        # Same job, token and proof. Never repeat model execution after a lost reply.
        ok=relay(host,decision)
    with (ROOT/'team_recheck.log').open('a',encoding='utf8') as out:
        print(int(time.time()),job["id"],job["number"],result if ok else 'assignment changed',file=out)
    print(job["id"],job["number"],result,ok,flush=True)
