"""Optional pool observations. Only a signed local election may consume a hint."""
import json
import re

from . import pool_worker
from .pool import portable_merge

FIELDS = ("number", "intent", "from", "base", "to", "tree")
OUTBOX = "pool_merge_handoff:v1:"


def publish(action, checkpoint):
    attempt = pool_worker.current.get()
    if attempt is None or attempt.stage != "merge" or not getattr(attempt, "sharing", False):
        return
    if checkpoint["repository"] != attempt.client.config["repository"]:
        raise ValueError("pool checkpoint repository changed")
    facts = {k: checkpoint[k] for k in FIELDS}
    portable_merge(facts)
    try:
        reply = attempt.client.call(action, ticket=attempt.ticket, facts=facts)
    except Exception as exc:
        raise ValueError("shared MERGE receipt unavailable") from exc
    if reply.get("ok") is not True:
        raise ValueError("shared MERGE publication already attempted or lease lost")


def notify(action, checkpoint):
    try:
        publish(action, checkpoint)
    except Exception as exc:
        print(f"Pool MERGE observation unavailable ({type(exc).__name__})", flush=True)


def export(task):
    from . import db, merge_checkpoint as mc

    raw = db.get_setting(OUTBOX + str(task.series_id))
    if not raw:
        return
    item = json.loads(raw)
    if item["task"] != task.id or item["started"] != task.started_at.isoformat():
        return
    cp = item["checkpoint"]
    with db._connect() as conn:
        if mc._load(conn, cp["profile"], cp, cp["number"], cp["to"]) != cp:
            return
    publish("merge-share", cp)


def active_hint():
    attempt = pool_worker.current.get()
    if attempt is not None and getattr(attempt, "sharing", False):
        return attempt.merge_hint


def elected_hint(profile_id, lease, source):
    from . import merge_checkpoint as mc

    facts = active_hint()
    if not facts or lease.get("target_reservation"):
        return
    target = lease["target"]
    portable_merge(facts)
    if (target["stage"] != mc.RECOVERY or target["number"] != facts["number"]
            or target["head"] != facts["to"] or lease["repository"] != pool_worker.current.get().client.config["repository"]):
        return
    cp = mc._facts(profile_id, lease, facts["number"], facts["from"], facts["base"],
                   facts["to"], facts["tree"], facts["intent"])
    if mc.agrees_with_source(source, lease, cp):
        pool_worker.current.get().elected_checkpoint = cp
        return cp


QUERY = """query($owner:String!,$repo:String!,$n:Int!) {
  rateLimit {remaining}
  repository(owner:$owner,name:$repo) {
    pullRequest(number:$n) {
      state isDraft headRefOid baseRefName
      labels(first:100){totalCount nodes{name}}
      commits(last:1){nodes{commit{oid statusCheckRollup{
        contexts(first:100){totalCount nodes{... on CheckRun{name conclusion status}}}
      }}}}
    }
  }
}"""


def ci_state(data, head, required):
    if data.get("errors") or data["data"]["rateLimit"]["remaining"] < 100:
        return "backoff"
    pr = data["data"]["repository"]["pullRequest"]
    if pr["state"] != "OPEN" or pr["headRefOid"] != head:
        return "stop"
    labels = {n["name"] for n in pr["labels"]["nodes"]}
    if (pr["isDraft"] or pr["baseRefName"] != "main" or "ship" not in labels
            or labels & {"manual", "hold", "needs-decision", "changes-requested"}
            or len(labels) != pr["labels"]["totalCount"]):
        return "stop"
    commit = pr["commits"]["nodes"][0]["commit"]
    if commit["oid"] != head or not commit["statusCheckRollup"]:
        return "wait"
    checks = commit["statusCheckRollup"]["contexts"]
    if not required or len(checks["nodes"]) != checks["totalCount"]:
        return "backoff"
    passed = {c["name"] for c in checks["nodes"] if c.get("status") == "COMPLETED"
              and c.get("conclusion") == "SUCCESS"}
    names = [c.get("name") for c in checks["nodes"]]
    if any(names.count(k) > 1 for k in required):
        return "backoff"
    if any(c.get("name") in required and c.get("status") == "COMPLETED"
           and c.get("conclusion") != "SUCCESS" for c in checks["nodes"]):
        return "backoff"
    return "green" if set(required) <= passed else "wait"


def probe(client, request, queue):
    from . import project_pipeline as pp

    owner, repo = client.config["repository"].split("/")
    n = request["number"]
    if type(n) is not int or n <= 0 or not re.fullmatch("[0-9a-f]{40}", request["head"]):
        return
    state = "backoff"
    try:
        cmd = queue["execution"]["command"]
        cfg = pp.load_config(cmd[cmd.index("--config") + 1])
        if cfg["repository"] == client.config["repository"]:
            data = pp.GitHub(timeout_seconds=15).json(
                "api", "graphql", "-f", "query=" + QUERY, "-f", "owner=" + owner,
                "-f", "repo=" + repo, "-F", "n=" + str(n))
            state = ci_state(data, request["head"], cfg["required_checks"])
    except Exception as exc:
        print(f"Pool CI probe unavailable ({type(exc).__name__})", flush=True)
    client.call("merge-ci", number=n, head=request["head"], generation=request["generation"], state=state)
