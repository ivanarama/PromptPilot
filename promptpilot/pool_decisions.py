"""Read-only owner report. No scheduling or GitHub writes."""
import json
import re
import time
from pathlib import Path


def evidence(item, owners, repo):
    comments = item["comments"]
    facts = {"title": item["title"][:220]}
    if comments["totalCount"] > len(comments["nodes"]):
        facts["incomplete"] = True
    for c in comments["nodes"]:
        if (c.get("author") or {}).get("login", "").lower() not in owners:
            continue
        body = c["body"].strip()
        if not c.get("databaseId") or c.get("lastEditedAt"):
            facts.update(uncertain=True)
            continue
        ref = c["databaseId"]
        triage = re.search(r"<!-- pp:options=([\d,]+) pp:recommend=(\d+) -->", body)
        if triage and "<!-- pp:triage -->" in body:
            facts = {"title": facts["title"], "source": ref, "recommend": triage[2],
                     "options": triage[1].split(",")}
            if "\nroute=needs-decision" in body and "\nmanual=false" in body:
                facts["choice"] = True
            part = body.split("**Развилка.**")[-1].split("<!--")[0]
            facts["choices"] = [s[:260] for s in part.splitlines()
                                if re.match(r"^\d+[.)]\s", s)][:8]
            continue
        if re.fullmatch(r"<!-- pp:triage-route-(?:labels|done)\b[^\n]* -->", body):
            continue
        deps = re.findall(r"(?im)^Blocked-by:\s*#([1-9]\d{0,8})\b", body)
        if body.startswith("Откладываем "):
            facts.update(result="deferred", source=ref, deps=[], uncertain=False)
        elif body.startswith(("Решение сопровождающего", "Решение по маршруту поставки", "Blocked-by: #")):
            facts.update(result="recorded", source=ref, deps=list(map(int, deps)), uncertain=False)
            children = re.findall(r"(?:^|Дочерние задачи:|[,\n])\s*(?:- )?(?:[A-ZА-Я]|\d+):\s*"
                                  r"(?:#|https://github.com/"+re.escape(repo)+r"/issues/)([1-9]\d{0,8})\b", body)
            if body.startswith("Решение по маршруту поставки"):
                child = re.search(r"закрывает дочернюю заявку через Fixes #([1-9]\d{0,8})\b", body)
                if child:
                    children.append(child[1])
            if children:
                facts["children"] = list(dict.fromkeys(map(int, children)))
        elif body and not body.startswith("<!-- pp:"):
            facts.update(uncertain=True, source=ref)
    return facts


def classify(row, facts, rows):
    labels = set(row["labels"])
    approved = "approved" in labels
    hold = "hold" in labels
    selected = sorted(s[9:] for s in labels if re.fullmatch(r"decision:\d+", s))
    result = facts.get("result")
    state = "unknown"
    if not row["pr"]:
        if len(selected) > 1 or (selected and facts.get("options") and selected[0] not in facts["options"]):
            state = "check"
        elif facts.get("uncertain") and not (approved or selected):
            state = "check"
        elif result == "deferred":
            state = result
        elif approved or selected or result:
            state = "recorded"
        elif facts.get("choice") and "needs-decision" in labels and "manual" not in labels:
            state = "choice"
    phase = next((k for k in ("changes-requested", "in-work", "plan-in-review", "plan-needed",
                              "manual", "reviewed") if k in labels), "review" if row["pr"] else "waiting")
    lane = "technical" if row["pr"] or "manual" in labels else state
    if lane == "recorded" and facts.get("deps"):
        lane = "blocked"
    if phase == "changes-requested":
        lane = "fix"
    if facts.get("children"):
        lane = "plan"
    if lane == "unknown":
        lane = "paused" if hold and "needs-decision" not in labels else "check"
    def link(n):
        child = rows.get(str(n))
        if not child:
            return dict(number=n, phase="absent")
        tags = child["labels"]
        status = next((k for k in ("hold", "changes-requested", "in-work", "plan-in-review",
                                   "plan-needed", "reviewed", "approved") if k in tags),
                      "review" if child["pr"] else "waiting")
        return dict(number=n, phase=status)
    return dict(number=row["number"], pr=row["pr"], lane=lane, state=state, phase=phase,
                approved=approved, hold=hold, ship="ship" in labels, selected=selected,
                **{k: facts[k] for k in ("title", "source", "recommend", "choices", "incomplete") if k in facts},
                dependencies=[link(n) for n in facts.get("deps", [])],
                slices=[link(n) for n in facts.get("children", [])])


def query(repo, numbers):
    owner, name = repo.split("/")
    fields = "title comments(last:20){totalCount nodes{databaseId lastEditedAt author{login} body}}"
    items = " ".join(f"n{n}:issueOrPullRequest(number:{n})"
                     f"{{...on Issue{{{fields}}} ...on PullRequest{{{fields}}}}}" for n in numbers)
    return f'{{repository(owner:"{owner}",name:"{name}"){{{items}}}}}'


def refresh(root, cache, fetch):
    rules = json.loads((root/"decision-rules.json").read_text(encoding="utf8"))
    repo = cache["repo"]
    if rules["repo"] != repo or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("repository mismatch")
    owners = {v.lower() for v in rules["owners"]}
    policy = rules.get("policy", {})
    path = root/"decisions.json"
    old = {}
    try:
        previous = json.loads(path.read_text(encoding="utf8"))
        if previous.get("version") == 1 and previous["rules"] == rules:
            old = previous["facts"]
    except (OSError, KeyError, ValueError):
        pass
    now = int(time.time())
    facts, pending = {}, []
    for key, row in cache["rows"].items():
        labels = set(row["labels"])
        if not (labels & {"needs-decision", "hold", "changes-requested", "plan-in-review",
                          "plan-needed", "manual", "reviewed"} or key in policy
                or any(s.startswith("decision:") for s in labels)):
            continue
        stamp = [row["updated"], row["comments"], sorted(labels)]
        entry = old.get(key, {})
        if entry.get("stamp") == stamp and 0 <= now-entry["when"] < 21600:
            facts[key] = entry
        else:
            pending.append(int(key))
            facts[key] = dict(stamp=stamp, when=now)
    for start in range(0, len(pending), 16):
        batch = pending[start:start+16]
        response = fetch(query(repo, batch))
        if response.get("errors"):
            raise ValueError("incomplete decision query")
        for n in batch:
            item = response["data"]["repository"][f"n{n}"]
            facts[str(n)].update(evidence(item, owners, repo))
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf8") as f:
        tmp.chmod(0o600)
        json.dump(dict(version=1, rules=rules, facts=facts, captured=cache["captured"], scanned=cache["scanned"]), f,
                  ensure_ascii=False)
    tmp.replace(path)


def report(path, cache):
    if not cache:
        return {"status": "offline"}
    root = Path(path).parent
    try:
        rules = json.loads((root/"decision-rules.json").read_text(encoding="utf8"))
    except FileNotFoundError:
        return {"status": "disabled"}
    except (OSError, ValueError):
        return {"status": "pending"}
    try:
        src = json.loads((root/"decisions.json").read_text(encoding="utf8"))
        if (src.get("version") != 1 or rules != src["rules"] or rules["repo"] != cache["repo"] or src["captured"] != cache["captured"]
                or src["scanned"] != cache["scanned"] or cache["generation"] != cache["scanned"]):
            return {"status": "pending"}
        rows = cache["rows"]
        items = [classify(rows[k], f, rows) for k, f in src["facts"].items()]
        return dict(status="ok", repo=cache["repo"], captured=src["captured"], items=items,
                    policy={k: v for k, v in rules.get("policy", {}).items() if k in rows})
    except (OSError, KeyError, ValueError, TypeError):
        return {"status": "pending"}
