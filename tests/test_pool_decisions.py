import json

import pytest

from promptpilot import pool_decisions as d

TRIAGE = """**Развилка.** Выберите
1. Первый
2. Второй
<!-- pp:options=1,2 pp:recommend=2 -->
<!-- pp:triage -->
route=needs-decision
manual=false
reply=none"""
REPO = "org/project"


def item(*comments):
    nodes = [dict(databaseId=n, author=dict(login=login), body=text)
             for n, (login, text) in enumerate(comments, 1)]
    return dict(title="<example>", comments=dict(totalCount=len(nodes), nodes=nodes))


def row(*labels):
    return dict(number=1, pr=False, labels=list(labels), updated="today", comments=2)


@pytest.mark.parametrize("labels,reply,expected", [
    ([], "", "choice"),
    (["approved"], "", "recorded"),
    (["decision:2"], "", "recorded"),
    (["decision:1", "decision:2"], "", "check"),
    (["manual"], "", "technical"),
    ([], "Откладываем работу", "deferred"),
    ([], "Blocked-by: #9", "blocked"),
    ([], "Решение сопровождающего. Дочерние задачи: A: #4, B: #5.", "plan"),
    ([], "Решение по маршруту поставки. PR закрывает дочернюю заявку через Fixes #3.", "plan"),
    ([], "Требуется пересмотр", "check"),
])
def test_held_decision(labels, reply, expected):
    src = item(("owner", TRIAGE), ("stranger", "Откладываем всё"), ("owner", reply))
    facts = d.evidence(src, {"owner"}, REPO)
    x = d.classify(row("needs-decision", "hold", *labels), facts, {})
    assert x["hold"] and x["lane"] == expected
    assert x["approved"] == ("approved" in labels)
    if expected == "plan":
        assert [r["number"] for r in x["slices"]] in ([4, 5], [3])
    if expected == "blocked":
        assert x["dependencies"] == [dict(number=9, phase="absent")]


def test_never_infer_choice_from_pr_or_untrusted_comment():
    facts = d.evidence(item(("stranger", TRIAGE)), {"owner"}, REPO)
    assert d.classify(row("needs-decision"), facts, {})["lane"] == "check"
    pr = dict(row("needs-decision", "ship"), pr=True)
    assert d.classify(pr, {"choice": True}, {})["lane"] == "technical"


def test_refresh_and_stale_snapshot(tmp_path):
    path = tmp_path/"cache.json"
    rules = tmp_path/"decision-rules.json"
    cache = dict(repo=REPO, rows={"1": row("needs-decision")}, captured=2, generation=3, scanned=3)
    assert d.report(path, cache)["status"] == "disabled"
    rules.write_text(json.dumps(dict(repo=REPO, owners=["owner"])))
    calls = []

    def fetch(q):
        calls.append(q)
        return {"data": {"repository": {"n1": item(("owner", TRIAGE), ("other", "private text"))}}}

    d.refresh(tmp_path, cache, fetch)
    d.refresh(tmp_path, cache, fetch)
    assert len(calls) == 1
    assert "private text" not in (tmp_path/"decisions.json").read_text(encoding="utf8")
    assert d.report(path, cache)["items"][0]["lane"] == "choice"
    cache["generation"] += 1
    assert d.report(path, cache)["status"] == "pending"
    cache["rows"]["1"]["comments"] += 1
    d.refresh(tmp_path, cache, fetch)
    assert len(calls) == 2
    assert d.report(path, None)["status"] == "offline"
