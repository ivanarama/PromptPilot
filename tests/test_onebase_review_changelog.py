"""Preserve both changelog blocks and require a new ordinary content review."""
import json
import subprocess

import pytest

from tools import onebase_review_changelog as c

A, B, C = [x*40 for x in "abc"]
P = "# History\n\n" + c.HEADING
S = "\n\n## v1.2.3 — 2026-01-01\n\nRelease\n"
OLD = "- First\n  with details\n\n- Second"
NEW = "- New\n  with details"
BASE = (P+OLD+S).encode()
SOURCE = (P+NEW+"\n\n"+OLD+S).encode()
MAIN = (P+"- Other\n  with details\n\n"+OLD+S).encode()
AUTH = dict(login="ivanarama")


def test_move_one_complete_multiline_entry():
    new, merged, union = c.relocate(BASE, SOURCE, MAIN)
    assert new == BASE.replace(b"- Second", NEW.encode()+b"\n\n- Second")
    assert merged == MAIN.replace(b"- Second", NEW.encode()+b"\n\n- Second")
    assert union == MAIN.replace(b"- Other", NEW.encode()+b"\n\n- Other")


@pytest.mark.parametrize("source,main", [
    (SOURCE.replace(b"Second",b"Edit"),MAIN), (SOURCE,MAIN.replace(b"First",b"Other")),
    (SOURCE.replace(b"New",b"New\n\n- Another"),MAIN), (SOURCE,MAIN.replace(b"Other",b"New")),
    (SOURCE,MAIN.replace(b"Other",b"First")), (SOURCE,MAIN.replace(b"1.2.3",b"1.3.0")),
    (SOURCE.replace(b"New",b"New\n  <<<<<<< text"),MAIN), (SOURCE,MAIN+b"## \0\n"),
    (SOURCE,BASE), (SOURCE.replace(b"New",b"New\r"),MAIN), (SOURCE,MAIN+c.HEADING.encode()),
    (SOURCE.replace(b"  with",b" with"),MAIN), (SOURCE.replace(b"History",b"Else"),MAIN),
])
def test_ambiguous_changes_stop(source, main):
    with pytest.raises(c.Stop):
        c.relocate(BASE,source,main)


def test_real_merge_tree(tmp_path,monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git",*args],cwd=repo).decode().strip()
    git("init","-q")
    git("config","core.autocrlf","false")
    git("config","user.name","owner")
    git("config","user.email","owner@localhost")
    git("config","commit.gpgsign","false")
    def commit(doc,code):
        (repo/c.FILE).write_bytes(doc)
        (repo/"file").write_bytes(code)
        git("add",".")
        git("commit","-qm","doc")
        return git("rev-parse","HEAD")
    original=commit(BASE,b"original\n")
    head=commit(SOURCE,b"pr\n")
    git("checkout","-q","--detach",original)
    main=commit(MAIN,b"original\n")
    monkeypatch.setattr(c.proof,"_bounded_checker",lambda *a:{})
    verified=[]
    monkeypatch.setattr(c.proof,"_check_document",lambda *a:verified.append(a[3]))
    tree,content=c.prepare(repo,head,main)
    assert len(verified)==2 and content==c.relocate(BASE,SOURCE,MAIN)[0]
    assert git("diff","--name-only",head,tree)==c.FILE
    assert git("status","--porcelain")==""
    other=commit(MAIN,b"main\n")
    with pytest.raises(c.Stop,match="sole changelog conflict"):
        c.prepare(repo,head,other)


def request():
    marker="<!-- pp:fix-pushed from="+C+" head="+A+" review-comment=1 claim=2 epoch-sha256="+"1"*64+" -->"
    return dict(id="PR",number=41,state="OPEN",isDraft=False,author=AUTH,isCrossRepository=False,
                headRepository=dict(nameWithOwner=c.REPO),baseRefName="main",headRefName="fix/41",
                headRefOid=A,main=B,mergeStateStatus="DIRTY",lastEditedAt=None,
                reviews=dict(totalCount=0),reviewThreads=dict(totalCount=0),labels=dict(totalCount=0,nodes=[]),
                comments=dict(totalCount=1,nodes=[dict(databaseId=1,author=AUTH,lastEditedAt=None,body=marker)]),
                timelineItems=dict(totalCount=3,nodes=[
                    dict(__typename="PullRequestCommit",commit=dict(oid=A)),
                    dict(__typename="IssueComment",databaseId=1),
                    dict(__typename="UnlabeledEvent",actor=AUTH,label=dict(name="changes-requested"))]))


@pytest.mark.parametrize("change",[
    dict(isDraft=True),dict(isCrossRepository=True),dict(headRefName="main"),dict(headRefOid=C),
    dict(headRepository=dict(nameWithOwner="other/onebase")),dict(author=dict(login="other")),
    dict(mergeStateStatus="CLEAN"),dict(comments=dict(totalCount=1,nodes=[])),
    *[dict(labels=dict(totalCount=1,nodes=[dict(name=x)]))
      for x in ("hold","needs-decision","reviewed","ship","changes-requested")],
])
def test_ineligible(change):
    with pytest.raises(c.Stop):
        c.eligible(dict(request(),**change),41,A)


def snapshot():
    return dict(state="yellow",scope="complete GraphQL queue snapshot; mutation gates remain independent GraphQL proofs",
                human_waiting=[],integration_owner=None,
                content_review_candidates=[dict(number=41,stage="review",head=A,review_depth=3)])


@pytest.mark.parametrize("case",["ok","human","worker","owner","changed_head","changed_main","dry","lost","lag","stuck"])
def test_publication_requires_fresh_head_and_exact_write(tmp_path,monkeypatch,case):
    pr=request()
    h=snapshot()
    if case=="human":h["human_waiting"]=[dict(number=41)]
    if case=="owner":h["integration_owner"]=dict(number=41)
    fresh=dict(pr)
    if case=="changed_main": fresh["main"]=C
    if case=="changed_head": fresh["headRefOid"]=C
    lag={"lag": [pr,pr], "stuck": [pr,pr,pr]}.get(case,[])
    reads=iter([pr,fresh,*lag,dict(pr,headRefOid=C)])
    monkeypatch.setattr(c.time,"sleep",lambda _:None)
    monkeypatch.setattr(c,"git",lambda *a:(0,b"true"))
    monkeypatch.setattr(c,"prepare",lambda *a:(B,b"content"))
    writes=[]
    def run(args,**kw):
        if args[-1]=="user":
            return 0,json.dumps(dict(login=c.OWNER,id=83814559))
        data=json.loads(kw["data"])["variables"]["input"]
        assert data["expectedHeadOid"]==A and data["branch"]["branchName"]=="fix/41"
        assert list(data["fileChanges"])==["additions"]
        assert data["fileChanges"]["additions"]==[dict(path=c.FILE,contents="Y29udGVudA==")]
        writes.append(data)
        if case=="lost":
            raise TimeoutError
        commit=dict(oid=C,tree=dict(oid=B),parents=dict(nodes=[dict(oid=A)]))
        return 0,json.dumps(dict(data=dict(createCommitOnBranch=dict(commit=commit))))
    monkeypatch.setattr(c,"run",run)
    def act():
        return c.repair(41,A,repo=tmp_path,receipts=tmp_path,read=lambda _:next(reads),health=lambda:h,
                        idle=lambda _:case!="worker",apply=case!="dry")
    if case in ("ok","lag"):
        assert act()==C and len(writes)==1
    elif case=="stuck":
        with pytest.raises(c.Stop,match="check branch manually"):
            act()
        assert len(writes)==1
    elif case=="lost":
        with pytest.raises(TimeoutError):
            act()
        with pytest.raises(FileExistsError):
            c.publish(pr,B,b"content",tmp_path)
        assert len(writes)==1
    elif case=="dry":
        assert act()==B and not writes
    else:
        with pytest.raises(c.Stop):
            act()
        assert not writes


@pytest.mark.parametrize("mode", ["ok","stale","pending","protected","missing","unavailable","partial","other","metadata","wrong_base"])
def test_one_live_dispatch_from_preview_only(tmp_path,monkeypatch,mode):
    pr=request()
    pr["labels"]["pageInfo"]=dict(hasNextPage=mode=="partial")
    log=[]
    writes=[]
    if mode=="stale":
        pr["main"]=C
    if mode=="protected":
        pr["labels"].update(totalCount=1,nodes=[dict(name="hold")])
    if mode=="pending":
        (tmp_path/f"review-changelog-41-{A}.json").touch()
    if mode!="missing":
        (tmp_path/f"41-{B}-{A}.json").write_text(json.dumps(
            dict(files=[c.FILE] if mode!="other" else ["other.md"],preview="preview.diff")))
    if mode in ("metadata","wrong_base"):
        (tmp_path/f"41-{B}-{A}.json").write_text(json.dumps(dict(pr=41,head=A,
            base=C if mode=="wrong_base" else B,files=["docs/features.md"],preview=None)))
    h=snapshot()
    if mode=="unavailable":
        h["content_review_candidates"]=[]
    def checked(n,head,**kw):
        assert kw["health"]()==h and kw["read"](n)==pr and kw["apply"]
        writes.append((n,head))
        return C
    monkeypatch.setattr(c,"repair",checked)
    c.dispatch([pr,pr],B,repo=tmp_path,receipts=tmp_path,read=lambda _:pr,health=lambda:h,
               idle=lambda _:True,log=lambda **kw:log.append(kw),apply=True)
    assert writes==([(41,A)] if mode in ("ok","metadata") else [])
    if mode=="stale":
        assert log==[dict(changelog_wait=41,reason="stale preview")]
