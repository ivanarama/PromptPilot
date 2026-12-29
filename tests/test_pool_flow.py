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


def test_delivery_outcomes_not_task_verdicts():
    def fetch(path, body):
        if path == "graphql":
            assert "week_merged:search" in body["query"]
            return {"data": {**{k: {"issueCount": n} for n, k in enumerate(
                ["issues_in", "issues_out", "prs_in", "prs_out","week_in","week_out","week_merged","pr_open"])},
                "merged": {"issueCount": 1, "nodes": [
                    dict(createdAt="2026-12-01T00:00:00Z", mergedAt="2026-12-01T02:30:00Z")]}}}
        return dict(total_count=2, workflow_runs=[dict(status="completed", conclusion=c,
                    created_at="2026-12-01T00:00:00Z") for c in ("success", "failure")])
    result = flow.delivery("org/repo", 1796086800, fetch)
    assert result["median_h"] == 2.5 and result["prs_out"] == 3
    assert result["week_merged"] == 6 and result["pr_open"] == 7
    assert result["releases"] == 2 and result["successful"] == 1
    with pytest.raises(ValueError):
        flow.delivery("org/repo", 1796086800, lambda *_: {"errors": ["unavailable"]})


def test_utilization_clips_at_day_and_does_not_count_active_or_failed_as_done():
    run=dict(node='pc',started=0,finished=13700,status='completed',phase='done',result='ГОТОВО')
    runs=[run,dict(run,started=13700,finished=13800,result='Ограничение приёма задач'),
          dict(run,started=99900,seen=99925,finished=None,phase='running')]
    assert flow.utilization(runs,100000,60)=={'pc':dict(busy=225,done=100,intake=100)}


def test_blocked_ship_is_not_ready():
    base = dict(pr=True, draft=False, labels=["reviewed"], merge_state="CLEAN", ci="SUCCESS")
    assert flow.bottlenecks({"rows": {"1": base, "2": dict(base, draft=True),
        "3": dict(base, labels=["ship", "needs-decision"]), "4": dict(base, ci="FAILURE")}}) == {
        "waiting": 2, "clean": 1, "blocked": 1}
