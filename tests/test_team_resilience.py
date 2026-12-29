import sqlite3
import subprocess
import pytest
from promptpilot import team_worker as w, pool_team as t, integration_ci as ci
from tools import team_accept as qa


def test_cached_checkout(tmp_path,monkeypatch):
    monkeypatch.delenv("PP_TEAM_NO_CACHE",raising=False)
    def git(*args):
        return subprocess.check_output(["git",*args],cwd=tmp_path,text=True).strip()
    git("init","-b","main")
    cache=tmp_path/"cache"/"mirror"
    for n in range(3):
        if n != 1:
            (tmp_path/"file").write_text(str(n))
            git("add","file")
            git("-c","user.name=Test","-c","user.email=t@example.org","commit","-m","test")
        base=git("rev-parse","HEAD")
        dest=tmp_path/str(n)
        dest.mkdir()
        url=tmp_path.as_uri() if n!=1 else (tmp_path/"offline").as_uri()
        w.cached_checkout(dest,url,base,cache)
        assert (dest/"file").read_text()==str(0 if n==1 else n)
        assert not (dest/".git/objects/info/alternates").exists()
        (dest/"file").write_text("dirty")
    with pytest.raises(ValueError):
        w.cached_checkout(dest,tmp_path.as_uri(),"a"*40,cache)


@pytest.mark.parametrize("stage,expected",[("fix","quarantine"),("review","cancelled"),("plan","cancelled"),("triage","cancelled")])
def test_expiry(tmp_path,monkeypatch,stage,expected):
    b=t.Team(tmp_path/"db")
    repo="a/repo"
    inv=b.call("invite",dict(repo=repo,login="alex",stages=[stage],capacity=3))
    token=b.call("join",dict(login="alex"),bearer=inv["invitation"])["token"]
    for n in (3,4):
        b.call("offer",dict(repo=repo,stage=stage,number=n))
    old=b.call("claim",dict(stages=[stage]),bearer=token)
    now=t.time.time()
    monkeypatch.setattr(t.time,"time",lambda:now+185)
    assert b.call("history",{},bearer=token)["jobs"][0]["state"]==expected
    with pytest.raises(PermissionError):
        b.call("beat",old,bearer=token)
    again=b.call("claim",dict(stages=[stage]),bearer=token)
    if stage=="fix":
        assert again["wait"]=="unresolved"
    else:
        assert again["number"]==4


def test_ci_preflight():
    head="a"*40
    repo="example/demo"
    config=dict(repository=repo,required_checks=["test-windows"],retry_windows_once=True)
    owner=dict(number=12,head=head)
    check=dict(name="test-windows",conclusion="FAILURE",detailsUrl=f"https://github.com/{repo}/actions/runs/4/job/5")
    run=dict(run_attempt=1,head_sha=head,event="pull_request",status="completed",conclusion="failure",head_repository={"full_name":repo})
    calls=[]
    class GH:
        def json(self,*args):
            if args[0]=="pr":
                return dict(headRefOid=head,state="OPEN",isCrossRepository=False,statusCheckRollup=[check])
            if "jobs" in args[-1]:
                return dict(run,run_id=4,name=check["name"])
            return run
        def run(self,*args):
            calls.append(args)
    assert "retry" in ci.wait_for_ci(GH(),config,owner)
    run.update(run_attempt=2)
    assert "FAILURE" in ci.wait_for_ci(GH(),config,owner)
    check.update(conclusion="SUCCESS")
    assert not ci.wait_for_ci(GH(),config,owner)
    assert len(calls)==1


def test_assessment_retry_bounded(tmp_path):
    b=t.Team(tmp_path/"db")
    with sqlite3.connect(b.path) as db:
        db.execute("insert into members(id,login,repo,stages,capacity,revoked,expires) values(1,'a','a/b','plan',1,0,9999999999)")
        db.execute("insert into jobs(id,repo,stage,state,member,number) values(1,'a/b','plan','submitted',1,42)")
        db.commit()
        for _ in range(3):
            job=qa.queue(db,"a/b")
            assert job and qa.queue(db,"a/b",dict(job=job,reason="error"))
            assert qa.queue(db,"a/b") is None
            db.execute("update assessments set checked=1")
            db.commit()
        assert qa.queue(db,"a/b") is None
        assert db.execute("select state from jobs").fetchone()[0]=="submitted"



def test_pool_delay_only_uses_checker_allowlist(monkeypatch):
    from promptpilot import project_pipeline as p, review_routing_policy as routing
    owner=dict(number=10,head="a"*40,stage="integration-review")
    independent=dict(number=11,head="b"*40,stage="review",review_depth=0)
    health=dict(state="yellow",findings=[dict(code="single_flight_barrier",severity="yellow",pr=10)],
                integration_owner=owner,review_candidates=[owner],merge_executable=[],
                content_review_candidates=[independent],parallel_review_candidates=[])
    cfg=dict(repository="a/b",review_completion_gate="target-v1",fallback_handoff="target-v1",
             parallel_content_review=True,integration_ci_preflight=True)
    monkeypatch.setenv("PP_POOL_CONFIG","pool")
    monkeypatch.setenv("PP_PIPELINE_REPLICAS","1")
    monkeypatch.setattr(p,"run_health",lambda *a,**kw:health)
    monkeypatch.setattr(routing,"preflight",lambda *a:dict(enabled=False))
    monkeypatch.setattr(routing,"off_fence",lambda *a:None)
    monkeypatch.setattr(ci,"wait_for_ci",lambda *a:"CI failure")
    monkeypatch.setattr(p,"_dispatch_review",lambda gh,c,item,*args,**kw:dict(
        action="audit",number=item["number"],parallel=kw["parallel_selected"]))
    assert p.next_review(None,cfg)["action"]=="wait"
    health["parallel_review_candidates"]=[independent]
    assert p.next_review(None,cfg)==dict(action="audit",number=11,parallel=True)
    assert health["review_candidates"]==[owner] and not health["merge_executable"]
