import subprocess,time,json,inspect,sqlite3
from pathlib import Path
root=Path(__file__).resolve().parent
def sample(db):
    now=int(time.time())
    repo='ivanarama/onebase'
    with db:
        db.execute('BEGIN')
        ready=db.execute("""SELECT stage,number FROM jobs j WHERE repo=? AND state='queued'
            AND (automatic=0 OR created>?) AND NOT EXISTS (SELECT 1 FROM team_exclusions x
            WHERE x.repo=j.repo AND x.stage=j.stage AND x.number=j.number)""",(repo,now-300)).fetchall()
        checks=[]
        for mid,stages,checked,result,since,attempts,issued in db.execute("""SELECT d.member,d.requested,d.checked,
           d.result,d.waiting_since,d.attempts,d.issued FROM team_demand d JOIN members m ON m.id=d.member
           WHERE m.repo=? AND m.revoked=0 AND m.expires>? AND d.checked>?""",(repo,now,now-3600)):
            stages=stages.split(',')
            eligible=sum(s in stages for s,n in ready)
            checks.append(dict(device=mid,requested=stages,age=now-checked,last=result,
                wait=checked-since if since else 0,attempts=attempts,eligible=eligible))
        running=db.execute("select number,until-? from jobs where repo=? and state='running'",(now,repo)).fetchall()
        board=[]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fix_board'").fetchone():
            board=db.execute('''SELECT b.number,b.phase,b.claim_by,j.state FROM fix_board b
                LEFT JOIN jobs j ON j.id=b.job WHERE b.repo=? AND (b.phase!='open' OR b.valid>?)''',(repo,now)).fetchall()
        deadline=db.execute("""SELECT min(created)+300 FROM jobs WHERE repo=? AND stage='review'
            AND automatic=1 AND state='queued'""",(repo,)).fetchone()[0]
        return dict(captured=now,fix_board=board,ready=ready,running=running,requests=checks,
                    review_due=not deadline or deadline<=now+165)


def wake(state, host):
    empty={stage for d in state['requests'] if d['age']<150 and d['last']=='empty'
           and not d['eligible'] for stage in d['requested']}
    def start(task):
        return subprocess.run(['schtasks.exe','/run','/tn','PromptPilot-Team-'+task],
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),timeout=10,capture_output=True).returncode
    if 'fix' in empty and not any(row[1]=='open' for row in state['fix_board']):
        state['board_wake']=start('FixBoard')
    if not (root/'enable-prechecks').is_file():
        return
    log=root/'refill.log'
    if 'triage' in empty and (not log.exists() or time.time()-log.stat().st_mtime>75):
        state['refill']=start('Buffer')
    if state['review_due'] or 'review' in empty:
        try:
            from team_refill import renew_reviews
            from team_accept import github
            state['renewed']=renew_reviews(host,github)
        except Exception as exc:
            state['renew_error']=type(exc).__name__


if __name__=='__main__':
    import argparse,re
    parser=argparse.ArgumentParser()
    parser.add_argument('--host',required=True)
    parser.add_argument('--wake-windows-buffer',action='store_true')
    args=parser.parse_args()
    if not re.fullmatch(r"[\w][\w.@-]*",args.host):parser.error('invalid host')
    src='import sqlite3,time,json\n'+inspect.getsource(sample)+"\nprint(json.dumps(sample(sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=ro',uri=True))))"
    try:
        state=json.loads(subprocess.check_output(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=7',args.host,'python3 -B -'],input=src.encode(),creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),timeout=18))
        if args.wake_windows_buffer:
            wake(state,args.host)
    except Exception as ex:
        state=dict(captured=int(time.time()),error=type(ex).__name__)
    tmp=root/'demand.tmp'
    tmp.write_text(json.dumps(state),'utf8')
    tmp.replace(root/'demand.json')
    log=root/'demand.log'
    if log.exists() and log.stat().st_size>2000000:log.replace(root/'demand.previous')
    with log.open('a',encoding='utf8') as f:print(json.dumps(state),file=f)
