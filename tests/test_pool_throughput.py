import json
import subprocess
from pathlib import Path

import pytest

from tools import onebase_review_changelog as repair
from promptpilot import pool_flow as flow


def test_efficiency_separates_deferral_from_results():
    sample = dict(node='mac',started=480,status='completed',stage='review',finished=500)
    rows = [dict(sample,result=r)for r in ('ГОТОВО','ПУСТО','Ограничение приёма задач','НЕ СМОГ')]
    now=600
    stats=flow.performance(rows+ [dict(sample,finished=None,result='')],[(510,1),(400,2),(300,3)],now,[1])
    assert stats['nodes']['mac']==stats['stages']['review']==dict(
        attempts=4,done=1,empty=1,deferred=1,other=1,wait_seconds=40)
    assert stats['eta']==615
    assert flow.performance(rows,[],now,[1])['eta']is None
    assert flow.performance(rows,[(560,1),(400,2),(300,3)],now,[])['eta']is None


FILE='internal/i18n/locales/en.json'
DOC='docs/features.md'
BASE=b'{\n  "a":"A",\n  "z":"Z"\n}\n'
PR=BASE.replace(b'{\n',b'{\n  "x":"X",\n')
MAIN=BASE.replace(b'{\n',b'{\n  "y":"Y",\n')
TEXT=b'# Index\n\n## A\n\nDetails\n\n## B\n\nMore\n'
def feature(marker):
    return TEXT.replace(b'## A',b'## '+marker+b'\n\nNew\n\n## A')


def test_ambiguous_metadata():
    for candidate in [MAIN, PR.replace(b'"a"',b'"y"'),PR.replace(b'"X"',b'23'),
                      PR.replace(b'"x"',b'"z"'),PR.replace(b':"A"',b':"B"')]:
        with pytest.raises(repair.Stop):
            repair.relocate_metadata(FILE,BASE,candidate,MAIN)
    with pytest.raises(repair.Stop):
        repair.relocate_metadata(DOC,TEXT,feature(b'A'),feature(b'Y'))
    with pytest.raises(repair.Stop):
        repair.relocate_metadata('instructions.md',TEXT,feature(b'X'),feature(b'Y'))


def test_git_independent_metadata_inserts(tmp_path):
    def git(*a):
        return subprocess.check_output(['git',*a],cwd=tmp_path).decode().strip()
    git('init','-q')
    for k,v in [('user.name','test'),('user.email','test@localhost'),('commit.gpgsign','false'),('core.autocrlf','false')]:
        git('config',k,v)
    def commit(locale,doc):
        for name,content in [(FILE,locale),(DOC,doc)]:
            p=Path(tmp_path)/name
            p.parent.mkdir(parents=True,exist_ok=True)
            p.write_bytes(content)
        git('add','.')
        git('commit','-qm','version')
        return git('rev-parse','HEAD')
    first=commit(BASE,TEXT)
    head=commit(PR,feature(b'X'))
    git('checkout','-q','--detach',first)
    main=commit(MAIN,feature(b'Y'))
    tree,updates=repair.prepare(tmp_path,head,main)
    assert set(updates)=={FILE,DOC}
    assert json.loads(git('show',tree+':'+FILE))==json.loads(PR)
    assert git('show',tree+':'+DOC).count('## X')==1
    assert git('rev-parse','HEAD')==main
