from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from promptpilot.pool_team import Team
from promptpilot.team_dashboard import Panel
from promptpilot import team_worker
from tools import team_fix_board as board


@pytest.fixture
def fleet(tmp_path):
    team=Team(tmp_path/'team.db')

    def join(login,stage='fix',repo=board.REPO):
        invite=team.call('invite',dict(repo=repo,login=login,stages=[stage],capacity=1))
        token=team.call('join',dict(login=login),bearer=invite['invitation'])['token']
        return next(m['id'] for m in team.call('status',{})['members'] if m['login']==login),token
    with sqlite3.connect(team.path) as db:
        for n in (12,15):
            board.transact(db,board.REPO,'list',dict(number=n,title='Test',stamp='initial'))
    return team,join('first'),join('second'),join('analyst','plan'),join('other','fix','another/project')


def focus(uid,**changes):
    return dict(dict(repo=board.REPO,id=uid,title='Система типов',numbers=[12],version=None),**changes)


def test_only_device_can_reserve_no_implicit_claim(fleet,monkeypatch,tmp_path):
    team,(a,one),(_,two),_,_=fleet
    team.call('direction',focus(a))
    history=team.call('history',{},bearer=one)
    assert history['direction']['title']=='Система типов'
    assert not history['jobs'] and history['used']==0 and history['capacity']==1
    assert [x['number'] for x in history['fixes']]==[12,15]
    other=team.call('history',{},bearer=two)
    assert not other['direction'] and [x['number'] for x in other['fixes']]==[15]
    claim=dict(stages=['fix'],fix_number=12)
    assert team.call('claim',claim,bearer=two)['wait']=='unavailable'
    assert team.call('claim',claim,bearer=one)['wait']=='preparing'
    assert all(m['used']==0 for m in team.call('status',{})['members'])
    monkeypatch.setattr(team_worker,'call',lambda cfg,action,**data:team.call(action,data,bearer=one))
    panel=Panel(tmp_path,dict(repo=board.REPO,login='first',stages='fix',token=one))
    assert panel.action('history',{})['direction']==history['direction']


def test_conflicts_and_old_clients(fleet):
    team,(a,one),(b,two),(c,_),(d,_)=fleet
    with pytest.raises((ValueError,PermissionError,KeyError)):
        team.call('direction',focus(a),bearer=two)
    for payload in (focus(c),focus(d),focus(a,numbers=[True]),focus(a,numbers=[1]*21),
                    focus(a,title='<script>'),focus(a,title=''),focus(a,numbers=[0])):
        with pytest.raises(ValueError):
            team.call('direction',payload)
    team.call('direction',focus(c,numbers=[]))
    team.call('direction',focus(a))
    team.call('direction',focus(b,numbers=[15]))
    saved=team.call('history',{},bearer=one)['direction']
    with pytest.raises(ValueError):
        team.call('direction',focus(a,numbers=[15],version=saved['version']))
    assert team.call('history',{},bearer=one)['direction']==saved
    with pytest.raises(ValueError):
        team.call('direction',focus(a))
    team.call('direction',focus(a,title='',numbers=[],version=saved['version']))
    assert not team.call('history',{},bearer=one)['direction']
    assert len(team.call('history',{},bearer=two)['fixes'])==2


@pytest.mark.parametrize('expired',[True,False])
def test_no_permanent_reservation(fleet,expired):
    team,(a,_),(b,two),_,_=fleet
    team.call('direction',focus(a))
    if expired:
        with sqlite3.connect(team.path) as db:
            db.execute('UPDATE members SET expires=1 WHERE id=?',(a,))
    else:
        team.call('revoke',dict(id=a))
    assert len(team.call('history',{},bearer=two)['fixes'])==2
    team.call('direction',focus(b))


def test_no_stealing_live_or_concurrent_reservations(fleet):
    team,(a,one),(b,two),_,_=fleet
    def attempt(member):
        try:
            return team.call('direction',focus(member))['ok']
        except ValueError:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(attempt,[a,b]))==1
    team.call('claim',dict(stages=['fix'],fix_number=15),bearer=two)
    old=team.call('history',{},bearer=one)['direction']
    with pytest.raises(ValueError):
        team.call('direction',focus(a,numbers=[15],version=old and old['version']))


def test_rank_counts_the_whole_project_without_devices_or_retries(tmp_path):
    team = Team(tmp_path/"ranks.db")
    repo = board.REPO
    team.call("status", {})
    with sqlite3.connect(team.path) as db:
        for login,project in [("X",repo),("x",repo),("y",repo),("x","other/project"),("z","example/demo")]:
            db.execute("INSERT INTO members(login,repo,stages,capacity) VALUES(?,?,'review',1)",(login,project))
        def add(member, number, state, stage="review", pr=None):
            return db.execute("""INSERT INTO jobs(repo,member,number,state,stage,pr)
             SELECT repo,id,?,?,?,? FROM members WHERE id=?""",(number,state,stage,pr,member)).lastrowid
        for n in range(1,122):
            add(1,n,"accepted")
        add(2,130,"accepted")
        add(2,131,"cancelled")
        add(2,132,"quarantine")
        add(3,133,"submitted","fix",137)
        stale=add(3,134,"submitted")
        db.execute("INSERT INTO assessments VALUES(?,'stale',1)",(stale,))
        add(4,140,"accepted")
        add(5,141,"accepted")
    data=team.call("status",{})
    assert len(data["jobs"]) == 100
    scores=data["leaderboard"]
    assert set(scores)=={repo,"other/project"}
    first,second=scores[repo]
    assert (first["accepted"],first["reports"],first["rank"])==(122,122,1)
    assert second["rank"] is None and second["pending"]==2
    assert second["stale"]==1 and second["drafts"]==1
