import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from promptpilot.pool_team import Team
from tools import team_fix_board as board


@pytest.fixture
def setup(tmp_path,monkeypatch):
    team=Team(tmp_path/'team.sqlite')
    def join(login,stage='fix'):
        invite=team.call('invite',dict(repo=board.REPO,login=login,stages=[stage],capacity=2))
        return team.call('join',dict(login=login),bearer=invite['invitation'])['token']
    def call(action,data=None):
        with sqlite3.connect(team.path) as db:
            return board.transact(db,board.REPO,action,data or {})
    def claim(token):
        return team.call('claim',dict(stages=['fix'],fix_number=12),bearer=token)
    call('list',dict(number=12,title='Bug',stamp='before'))
    reader=join('reader','plan')
    assert not team.call('history',{},bearer=reader)['fixes']
    with pytest.raises(ValueError):
        claim(reader)
    tokens=[join('one'),join('two')]
    assert team.call('history',{},bearer=tokens[0])['fixes'][0]['number']==12
    with ThreadPoolExecutor(2) as pool:
        results=[r['wait'] for r in pool.map(claim,tokens)]
    assert sorted(results)==['preparing','unavailable']
    winner=tokens[results.index('preparing')]
    operations=[]
    monkeypatch.setattr(board,'gh',lambda url:dict(login='ivanarama',fork=True,
        parent=dict(full_name=board.REPO),owner=dict(login=url.split('/')[-2] if '/' in url else 'ivanarama')))
    monkeypatch.setattr(board,'api',lambda *args:operations.append(args))
    monkeypatch.setattr(board,'eligible',lambda n,held=False:dict(stamp='after' if held else 'before'))
    monkeypatch.setattr(board,'event',lambda n:dict(event='labeled',id=len(operations),
        actor=dict(login='ivanarama'),created_at='after'))
    board.handle(call,call('read')[0],True)
    assert call('read')[0]['phase']=='ready'
    assert len(operations)==1
    return team,call,lambda:claim(winner),operations


def test_delivery(setup):
    team,call,claim,ops=setup
    old=call('read')[0]
    assert claim()['number']==12
    assert not call('release',old)
    assert call('read')[0]['phase']=='taken'
    assert claim()['wait']=='unresolved'


@pytest.mark.parametrize('changed',[True,False])
def test_release(setup,monkeypatch,changed):
    team,call,claim,ops=setup
    with sqlite3.connect(team.path) as db:
        db.execute('UPDATE fix_board SET claim_by=1')
    assert claim()['wait']=='unavailable'
    if changed:
        monkeypatch.setattr(board,'event',lambda n:dict(id=99))
        with pytest.raises(RuntimeError):
            board.handle(call,call('read')[0],True)
        assert len(ops)==1
    else:
        board.handle(call,call('read')[0],True)
        assert ops[-1][-1]=='DELETE'
        assert not call('read')

