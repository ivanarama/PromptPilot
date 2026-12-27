from tools.team_fix_board import reserve_issues


def test_replace_only_missing_slots():
    rows={1:dict(phase='taken'),2:dict(phase='open',valid=120)}
    policy=dict(target=2,reserve=[1,2,3,4,4,5])
    assert reserve_issues(rows,policy,{'3':110},100)==[4]
    assert reserve_issues(rows,policy,{},130)==[3,4]
    assert reserve_issues(rows,{}, {},100)==[]
