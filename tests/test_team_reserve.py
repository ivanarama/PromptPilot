import sqlite3

import pytest

from promptpilot.pool_team import Team
from tools import team_fix_board as board
from tools.team_fix_board import reserve_issues


def test_replace_only_missing_slots():
    rows={1:dict(phase='taken'),2:dict(phase='open',valid=120)}
    policy=dict(target=2,reserve=[1,2,3,4,4,5])
    assert reserve_issues(rows,policy,{'3':110},100)==[4]
    assert reserve_issues(rows,policy,{},130)==[3,4]
    assert reserve_issues(rows,{}, {},100)==[]


def ui_case():
    issue = dict(number=7, title="List", body="", comments=2, state="open", assignees=[],
                 labels=[dict(name="ready-fix"),dict(name="bug")],updated_at="now")
    owner = dict(author_association="OWNER",user=dict(login="ivanarama"),created_at="now",updated_at="now")
    claim = dict(owner,id=9,body="**Триаж.**\ninternal/ui/list.go:12\nclass=bug\nroute=ready-fix\nmanual=false\n"
                 +"<!-- pp:triage-route-claim fingerprint-sha256="+"a"*64+" owner="+"b"*36+" -->")
    done = dict(owner,id=10,body="<!-- pp:triage-route-done claim=9 fingerprint-sha256="+"a"*64+" -->")
    return issue, [claim,done]


@pytest.mark.parametrize("case", [
    "eligible","disabled","full","private","manual","already-listed","retry","stale","branch","auth",
    "other-path","hold","forged","edited","wrong-fingerprint","partial","linked","assignee","conflict","later",
])
def test_ui_discovery_requires_complete_evidence_and_fresh_issue(monkeypatch,case):
    issue, comments = ui_case()
    if case=="auth":
        issue["title"]="password"
    if case=="other-path":
        issue["body"]="internal/auth/foo.go"
    if case=="hold":
        issue["labels"].append(dict(name="hold"))
    if case=="assignee":
        issue["assignees"]=[dict(login="someone")]
    if case=="forged":
        comments[0]["user"]=dict(login="other")
    if case=="edited":
        comments[0]["updated_at"]="later"
    if case=="later":
        issue["updated_at"]="after-triage"
    if case=="wrong-fingerprint":
        comments[1]["body"]=comments[1]["body"].replace("a"*64,"c"*64)
    if case=="partial":
        comments.pop()
    def read(path):
        if path.startswith("issues?"):
            return [issue]
        if path.startswith("git/"):
            return [dict(ref="refs/heads/fix/7")] if case=="branch" else []
        if path.startswith("issues/7/comments"):
            return comments
        assert path=="issues/7"
        return dict(issue,updated_at="later") if case=="stale" else issue
    monkeypatch.setattr(board,"api",read)
    monkeypatch.setattr(board,"gh",lambda path: dict(private=case=="private",full_name=board.REPO)
                        if path.startswith("repos/") else dict(incomplete_results=False,total_count=int(case=="linked")))
    def call(action,slot):
        assert action=="list" and case in ("eligible","conflict")
        assert slot["auto_target"]==1 and slot["number"]==7
        return case!="conflict"
    rows = {7 if case=="already-listed" else 6:dict(phase="open" if case=="full" else "taken",valid=200)}
    policy = dict(target=1,discover_ui=case!="disabled")
    result=board.discover_ui(call,rows,policy,{7} if case=="manual" else set(),
                             {"7":120} if case=="retry" else {},100)
    assert result==({"7":"now"} if case=="eligible" else {})


def test_ui_discovery_atomic_capacity_and_prior_work(tmp_path):
    team=Team(tmp_path/"team.db")
    with sqlite3.connect(team.path) as db:
        def add(n):
            return board.transact(db,board.REPO,"list",dict(number=n,title="ui",stamp="s",auto_target=1))
        db.execute("INSERT INTO jobs(repo,stage,number,state,created) VALUES(?,'fix',7,'cancelled',1)",(board.REPO,))
        db.commit()
        assert not add(7)
        assert add(8)
        assert not add(8)
        assert not add(9)


def test_automatic_offer_cannot_renew_after_issue_edit(monkeypatch):
    row=dict(number=7,phase="open",valid=1,stamp="original")
    monkeypatch.setattr(board,"eligible",lambda n:dict(stamp="changed"))
    actions=[]
    board.handle(lambda a,d:actions.append(a),row,True,automatic=True)
    assert actions==["close"]
