if __package__:
    from . import team_accept as t
else:
    import team_accept as t
import json,time,inspect,sqlite3,subprocess,os,re
from pathlib import Path
root=Path(__file__).resolve().parent

def select_job(db,decision=None,triage=False):
    db.row_factory=sqlite3.Row
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS team_second_pass(job INTEGER PRIMARY KEY,
             attempts INTEGER NOT NULL, result TEXT, checked INTEGER NOT NULL)""")
        row=db.execute("""SELECT j.id,j.number,j.repo,j.stage,j.report,j.revision,j.member,a.reason,a.checked,
            coalesce(s.attempts,0) AS attempts,0 AS accepted,0 AS rejected
            FROM jobs j JOIN assessments a ON a.job=j.id JOIN members m ON m.id=j.member AND j.repo=m.repo
            LEFT JOIN team_second_pass s ON s.job=j.id
            WHERE j.repo='ivanarama/onebase' AND j.state='submitted' AND (j.stage IN ('review','plan') OR (? AND j.stage='triage'))
            AND j.pr IS NULL AND NOT m.revoked AND a.reason IN ('manual','disagree')
            AND (s.job IS NULL OR (s.result='error' AND s.attempts<2 AND s.checked<strftime('%s','now')-900))
            ORDER BY j.stage='triage',j.id LIMIT 1""",(triage,)).fetchone()
        if decision is None:return dict(row) if row else None
        if not row or dict(row)!=decision['job']:return False
        result=decision['result']
        if result not in ('manual','stale','double','disagree','error'):raise ValueError()
        now=int(time.time())
        db.execute('INSERT OR REPLACE INTO team_second_pass VALUES(?,?,?,?)',(row['id'],row['attempts']+1,result,now))
        if result in ('double','stale'):
            db.execute('UPDATE assessments SET reason=?,checked=? WHERE job=?',(result,now,row['id']))
            if result=='double':db.execute("UPDATE jobs SET state='accepted' WHERE id=? AND state='submitted'",(row['id'],))
        return True
def relay(host,decision=None,triage=False):
    src='import sqlite3,json,time\n'+inspect.getsource(select_job)+"\nwith sqlite3.connect('file:/var/lib/promptpilot-team/team.sqlite?mode=rw',uri=True) as db:\n print(json.dumps(select_job(db,json.loads("+repr(json.dumps(decision))+"),"+str(bool(triage))+")))"
    return json.loads(subprocess.check_output(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8',host,'python3 -B -'],input=src.encode(),timeout=25,creationflags=t.NO_WINDOW))
def main():
    os.environ['PATH']+=os.pathsep+str(Path.home()/'AppData/Roaming/npm')
    parser=t.argparse.ArgumentParser()
    parser.add_argument('--host',required=True)
    parser.add_argument('--model',default='gpt-6.3-astra')
    parser.add_argument('--triage',action='store_true',help='Include unresolved TRIAGE once, using Luna')
    host_args=parser.parse_args()
    host=host_args.host
    if not re.fullmatch(r"[\w][\w.@-]*",host):parser.error('invalid host')
    job=relay(host,triage=host_args.triage)
    if not job:
        if host_args.triage and (root/'team_recheck.policy.json').is_file():
            if __package__:
                from . import team_recheck
            else:
                import team_recheck
            team_recheck.run(host)
        return
    try:
        result=t.evaluate(job,host_args.model,deep=True)
    except Exception as exc:
        print(type(exc).__name__,flush=True)
        result='error'
    ok=relay(host,dict(job=job,result=result),triage=host_args.triage)
    with (root/'second.log').open('a',encoding='utf8') as f:
        print(time.strftime('%F %T') if os.name!='nt' else time.strftime('%Y-%m-%d %H:%M:%S'),job['id'],result,ok,file=f)
    print(job['id'],result,ok)
if __name__=='__main__':main()
