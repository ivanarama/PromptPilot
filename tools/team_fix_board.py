"""Owner-side one-shot scheduler. Only explicitly selected OneBase bugs qualify."""
import argparse
import inspect
import json
import re
import sqlite3
import subprocess
import time
from pathlib import Path

REPO = 'ivanarama/onebase'


def transact(db, repo, action, data):
    db.row_factory = sqlite3.Row
    now = int(time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action == 'read':
            return [dict(r) for r in db.execute("SELECT * FROM fix_board WHERE repo=?", (repo,))]
        n = data['number']
        args = (repo, n)
        if action == 'list':
            db.execute("""INSERT INTO fix_board(repo,number,title,stamp,valid) VALUES(?,?,?,?,?)
              ON CONFLICT(repo,number) DO UPDATE SET title=excluded.title,stamp=excluded.stamp,
              valid=excluded.valid WHERE phase='open'""", (*args,data['title'],data['stamp'],now+1800))
            return True
        row = db.execute("SELECT * FROM fix_board WHERE repo=? AND number=?",args).fetchone()
        if not row or (row['phase'],row['requested'],row['member']) != (
                data['phase'],data['requested'],data['member']):
            return False
        if action == 'prepare' and row['phase']=='requested':
            m = db.execute("""SELECT login FROM members WHERE id=? AND repo=? AND revoked=0
                AND expires>? AND credential IS NOT NULL AND ','||stages||',' LIKE '%,fix,%'""",
                (row['member'],repo,now)).fetchone()
            if not m or row['claim_by']<=now+60:
                return False
            db.execute("UPDATE fix_board SET phase='preparing' WHERE repo=? AND number=?",args)
            return m['login']
        if action == 'ready' and row['phase']=='preparing':
            db.execute("""UPDATE fix_board SET phase='ready',hold_event=?,held_stamp=?
                         WHERE repo=? AND number=?""",(data['event'],data['stamp_after'],*args))
        elif action == 'release' and row['phase']=='ready' and now>=row['claim_by']:
            db.execute("UPDATE fix_board SET phase='releasing' WHERE repo=? AND number=?",args)
        elif action == 'close' and row['phase'] in ('open','requested','releasing','preparing'):
            db.execute("DELETE FROM fix_board WHERE repo=? AND number=?",args)
        else:
            return False
        return True


def output(cmd, payload=None):
    return json.loads(subprocess.check_output(cmd,input=payload,timeout=22,stderr=subprocess.PIPE,
                      creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)))


def remote(host, action, data):
    source = 'import sqlite3,time,json\n'+inspect.getsource(transact)
    source += f"""\ndb=sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True)
print(json.dumps(transact(db,{REPO!r},{action!r},{data!r})))"""
    return output(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8',host,'python3 -B -'],source.encode())


def gh(path,*args):
    return output(['gh','api','--hostname','github.com',path,*args])


def api(path,*args):
    return gh(f'repos/{REPO}/{path}',*args)


def eligible(n, held=False):
    issue = api(f'issues/{n}')
    labels = {'bug','ready-fix'} | ({'hold'} if held else set())
    if (issue['state']!='open' or issue['assignees'] or 'pull_request' in issue
            or issue['number']!=n or {v['name'] for v in issue['labels']}!=labels):
        return None
    if any(r['ref']==f'refs/heads/fix/{n}' for r in api(f'git/matching-refs/heads/fix/{n}')):
        return None
    prs=gh(f'search/issues?q=repo:{REPO}+is:pr+is:open+in:body+%23{n}')
    if prs['incomplete_results'] or prs['total_count']:
        return None
    return dict(number=n,title=issue['title'],stamp=issue['updated_at'])


def event(n):
    rows=api(f'issues/{n}/events?per_page=100')
    if len(rows)>=100:
        raise RuntimeError('event history too long')
    changes=[r for r in rows if r['event'] in ('labeled','unlabeled') and r['label']['name']=='hold']
    return changes[-1] if changes else {}


def handle(call, row, allowed):
    n, phase = row['number'],row['phase']
    now=int(time.time())
    if phase=='taken':
        return
    if phase=='open':
        if not allowed:
            call('close',row)
        elif row['valid']<now+600:
            item=eligible(n)
            if item:
                call('list',item)
            else:
                call('close',row)
        return
    if phase=='requested':
        if not allowed or row['claim_by']<=now+60:
            call('close',row)
            return
        login=call('prepare',row)
        if not login:
            return
        row=dict(row,phase='preparing')
        approved=False
        try:
            if not re.fullmatch('[a-zA-Z0-9-]{1,39}',login):
                return
            fork=gh(f'repos/{login}/onebase')
            if (not fork['fork'] or fork['parent']['full_name'].lower()!=REPO
                    or fork['owner']['login'].lower()!=login.lower() or gh('user')['login'].lower()!='ivanarama'):
                return
            prev=event(n)
            item=eligible(n)
            if not item or item['stamp']!=row['stamp'] or time.time()+30>=row['claim_by']:
                return
            approved=True
        finally:
            if not approved:
                call('close',row)
        api(f'issues/{n}/labels','-X','POST','-f','labels[]=hold')
        item=eligible(n,True)
        ev=event(n)
        if (not item or ev.get('event')!='labeled' or ev['actor']['login'].lower()!='ivanarama'
                or ev['id']==prev.get('id') or ev['created_at']!=item['stamp']
                or not call('ready',dict(row,event=ev['id'],stamp_after=item['stamp']))):
            raise RuntimeError('verify hold')
    elif phase=='ready':
        if now<row['claim_by'] or not call('release',row):
            return
        item=eligible(n,True)
        ev=event(n)
        if (not item or item['stamp']!=row['held_stamp'] or ev.get('id')!=row['hold_event']
                or ev['event']!='labeled' or ev['actor']['login'].lower()!='ivanarama'
                or gh('user')['login'].lower()!='ivanarama'):
            raise RuntimeError('verify release')
        api(f'issues/{n}/labels/hold','-X','DELETE')
        call('close',dict(row,phase='releasing'))
    elif phase=='releasing' or now>=row['claim_by']:
        raise RuntimeError('manual hold check')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',required=True)
    parser.add_argument('--issues',type=int,nargs='+',required=True)
    args=parser.parse_args()
    def call(action,data):
        return remote(args.host,action,data)
    if not re.fullmatch(r"[\w][\w.@-]*",args.host) or any(n<=0 for n in args.issues):
        parser.error('invalid host or issue')
    status=Path(__file__).with_suffix('.status.json')
    retry=json.loads(status.read_text()).get('retry',{}) if status.exists() else {}
    rows={r['number']:r for r in call('read',{})}
    errors={}
    for n in sorted(set(args.issues)|set(rows),key=lambda k:rows.get(k,{}).get('phase','open')=='open'):
        try:
            if n in rows:
                handle(call,rows[n],n in args.issues)
            elif time.time()>=retry.get(str(n),0):
                item=eligible(n)
                if item:
                    call('list',item)
                    retry.pop(str(n),None)
                else:
                    retry[str(n)]=int(time.time())+1800
        except Exception as e:
            errors[n]=type(e).__name__
    result=dict(retry=retry,at=int(time.time()),errors=errors,board={r['number']:r['phase'] for r in call('read',{})})
    tmp=status.with_suffix('.tmp')
    tmp.write_text(json.dumps(result))
    tmp.replace(status)
    return bool(errors)


if __name__=='__main__':
    raise SystemExit(main())

