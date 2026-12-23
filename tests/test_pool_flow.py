import pytest
from promptpilot import pool_flow as flow
from tools.plan_slices import prepare, split_plan


def test_history_counts_merges_not_updates():
    events = [dict(number=17, mergedAt="2026-12-10T12:00:00Z", updatedAt="2026-12-15T12:00:00Z"),
              dict(number=19, mergedAt="2026-12-14T13:00:00Z", updatedAt="2026-12-14T13:00:00Z")]
    result = flow.merged_history(dict(nodes=events, pageInfo=dict(hasNextPage=True)))
    assert result["events"][0][1] == 19
    assert result["cutoff"] == result["events"][0][0]
    assert flow.merged_history(None) is None


def test_no_hint_on_stale_or_conflicted_pr():
    r = dict(number=1, head="a"*40, draft=False, pr=True, ci="SUCCESS",
             merge_state="CLEAN", labels=["reviewed","ship"])
    c = dict(generation=1,scanned=1,mode="app",captured=10,rows={"1":r})
    assert flow.candidates(c, 15)
    assert not flow.candidates(c, 910)
    assert not flow.candidates(dict(c,generation=2), 15)
    for changes in [dict(draft=True),dict(ci="FAILURE"),dict(merge_state="DIRTY"),dict(labels=["ship"])]:
        assert not flow.candidates(dict(c,rows={"1":dict(r,**changes)}),15)


def test_slice_drafts_require_ordered_steps():
    text = "### Срез A — один\nтесты A\n### Срез B — два\nтесты B\n## Итог\nостальное"
    a,b = prepare("org/repo","a"*40,"Plans/3-example.md",[1,2],text)
    assert not a["hold"] and b["hold"] and b["after"] == "A"
    assert "Refs #1, Refs #2" in a["body"] and "Blocked-by: #{A}" in b["body"]
    assert "остальное" not in b["body"]
    with pytest.raises(ValueError):
        split_plan(text.replace("Срез B","Срез C"))
    assert len(split_plan("| A | a | x | t |\n| B | b | y | t |")) == 2
