"""Same-attempt branch capture and PR creation, plus read-only recovery.

Only for the canonical owner after its per-write checks. This helper cannot push,
adopt, delete, reclaim, edit labels or retry a write with an uncertain outcome.
"""
import argparse
import json
import os
from pathlib import Path
import re

from promptpilot import fix_handoff, project_pipeline as pp

ROOT = Path(__file__).resolve().parent
REPO = "ivanarama/onebase"
PREFIX = "repos/" + REPO + "/"
SHA = re.compile("[0-9a-f]{40}")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def pages(gh, route):
    parts = gh.json("api", PREFIX + route, "--paginate", "--slurp")
    require(isinstance(parts, list) and parts and all(isinstance(p, list) for p in parts),
            "Incomplete pagination")
    rows = [x for page in parts for x in page]
    require(len({x["id"] for x in rows}) == len(rows), "Changing pagination")
    return rows


def related(gh, issue):
    matches = []
    for pr in pages(gh, "pulls?state=open&per_page=100"):
        require(pr["state"] == "open" and pr["base"]["repo"]["full_name"] == REPO,
                "PR identity changed")
        if (re.search(rf"#{issue}(?!\d)", pr["title"] + "\n" + (pr["body"] or ""))
                or pr["head"]["ref"] == f"fix/{issue}"):
            matches.append(pr["number"])
    return sorted(matches)


def snapshot(gh, issue):
    path = f"issues/{issue}"
    item = gh.json("api", PREFIX + path)
    labels = sorted(x["name"] for x in item["labels"])
    require(item["state"] == "open" and item["number"] == issue and "pull_request" not in item
            and item["repository_url"] == "https://api.github.com/repos/" + REPO
            and not {"hold", "manual", "in-work"}.intersection(labels)
            and ("approved" in labels or ("ready-fix" in labels and "needs-decision" not in labels)),
            "Issue is no longer eligible")
    comments = pages(gh, path + "/comments?per_page=100")
    require(len(comments) == item["comments"], "Incomplete issue comments")
    return pp.digest(dict(id=item["id"], title=item["title"], body=item["body"], labels=labels,
                          assignees=sorted(x["login"] for x in item["assignees"]),
                          comments=[(x["id"], x["updated_at"], x["user"]["login"], x["body"])
                                    for x in comments]))


def post(gh, route, data):
    # Never infer a successful claim from a pre-existing matching branch.
    raw = gh.run("api", "--include", "-X", "POST", PREFIX + route, "--input", "-", input_value=data)
    headers, _, body = raw.replace("\r\n", "\n").partition("\n\n")
    require(re.match(r"HTTP/[\d.]+ 201(?: |$)", headers.splitlines()[0]), "Missing HTTP 201")
    return json.loads(body)


def ref(gh, issue):
    branch = f"heads/fix/{issue}"
    value = gh.json("api", PREFIX + "git/ref/" + branch)
    require(value["ref"] == "refs/" + branch and value["object"]["type"] == "commit"
            and SHA.fullmatch(value["object"]["sha"]), "Invalid branch")
    return value["object"]["sha"]


def recover(gh, issue, base, head):
    current = ref(gh, issue)
    linked = related(gh, issue)
    action = ("inspect-existing-pr" if linked else "review-pushed-head" if current == head
              else "original-claim-required" if current == base else "diverged")
    return dict(action=action, branch=current, related=linked, mutation_authorized=False)


def guard(gh, config_path, token, issue):
    cfg = pp.load_config(str(config_path))
    require(cfg["repository"] == REPO and cfg["trusted_account"] == "ivanarama",
            "Unexpected repository or actor")
    result = fix_handoff.gate(gh, cfg, token, config_path=str(config_path), ownership_only=True)
    require(result["action"] == "validated" and result["phase"] == "ownership"
            and result["repository"] == REPO and result["target"]["stage"] == "fix-issue"
            and result["target"]["number"] == issue, "Wrong election")
    lease = pp.decode_signed_lease(token)
    require(int(lease["target_reservation"]["task_id"]) == int(os.environ["PP_TASK_ID"]),
            "Wrong task")
    return pp.digest(token)


def deliver(gh, directory, identity, issue, base, head=None, body=None):
    branch = f"fix/{issue}"
    require(SHA.fullmatch(base) and issue > 0, "Invalid issue/base")
    directory.mkdir(parents=True, exist_ok=True)
    proof = directory / "claim.receipt"
    if head is None:
        main = gh.json("api", PREFIX + "git/ref/heads/main")
        require(main["ref"] == "refs/heads/main" and main["object"]["sha"] == base,
                "Base changed before claim")
        require(not related(gh, issue), "Existing PR")
        fingerprint = snapshot(gh, issue)
        (directory / "claim.intent").touch(exist_ok=False)
        request = dict(ref="refs/heads/" + branch, sha=base)
        created = post(gh, "git/refs", request)
        require(created["ref"] == request["ref"] and created["object"]["sha"] == base
                and created["object"]["type"] == "commit", "Claim not confirmed")
        with proof.open("x", encoding="ascii") as f:
            f.write(pp.encode_signed_lease(dict(version=1, purpose="fix-branch-201", issue=issue, base=base,
                                               owner=identity, snapshot=fingerprint)))
        return dict(action="claimed", base=base, issue=issue)
    require(SHA.fullmatch(head) and head != base, "Invalid head")
    saved = pp.decode_signed_lease(proof.read_text(encoding="ascii"))
    require(saved == dict(version=1, purpose="fix-branch-201", issue=issue, base=base, owner=identity,
                          snapshot=saved["snapshot"]), "Claim belongs to another attempt")
    commit = gh.json("api", PREFIX + "commits/" + head)
    message = commit["commit"]["message"]
    title = message.splitlines()[0]
    require(commit["sha"] == head and [p["sha"] for p in commit["parents"]] == [base]
            and "Generated-with: Codex" in message.splitlines()
            and 0 < len(title) <= 256, "Expected one Codex commit on claimed base")
    require(body and body.splitlines().count(f"Fixes #{issue}") == 1 and
            len(re.findall(r"(?i)\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+(?:[\w./-]+)?#\d+", body)) == 1,
            "Require one exact Fixes line")
    require(snapshot(gh, issue) == saved["snapshot"], "Issue or comments changed since claim")
    require(not related(gh, issue), "Existing PR")
    require(ref(gh, issue) == head, "Branch moved")
    (directory / "publish.intent").touch(exist_ok=False)
    pr = post(gh, "pulls", dict(title=title, body=body, base="main", head=branch))
    number = pr["number"]
    require(type(number) is int and number > 0 and pr["state"] == "open"
            and pr["head"]["ref"] == branch and pr["head"]["sha"] == head
            and pr["base"]["ref"] == "main" and pr["user"]["login"] == "ivanarama"
            and pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == REPO,
            "Unconfirmed PR, inspect before continuing")
    result = dict(action="created", issue=issue, number=number, head=head)
    (directory / "pr.json").write_text(json.dumps(result), encoding="ascii")
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("operation", choices=["recover", "claim", "publish"])
    cli.add_argument("issue", type=int)
    cli.add_argument("base")
    cli.add_argument("--head")
    cli.add_argument("--body-file", type=Path)
    cli.add_argument("--lease-file", type=Path)
    cli.add_argument("--config", type=Path)
    args = cli.parse_args()
    require(args.issue > 0 and SHA.fullmatch(args.base), "Invalid issue or base")
    if args.operation != "claim":
        require(SHA.fullmatch(args.head or "") and args.head != args.base, "Missing candidate")
    gh = pp.GitHub()
    if args.operation == "recover":
        return recover(gh, args.issue, args.base, args.head)
    require(args.config and args.config.is_absolute() and args.lease_file and
            args.lease_file.is_absolute() and args.lease_file.stat().st_size <= 131072,
            "Use the signed FIX configuration and owner lease")
    token = args.lease_file.read_text(encoding="ascii").strip()
    body = None
    if args.operation == "publish":
        require(args.body_file and args.body_file.is_absolute(), "PR body required")
        body = args.body_file.read_text(encoding="utf-8-sig")
    else:
        require(not args.head and not args.body_file, "Unexpected claim parameters")
    identity = guard(gh, args.config, token, args.issue)
    folder = ROOT / "data/pipelinectl-state/delivery" / identity
    return deliver(gh, folder, identity, args.issue, args.base, args.head, body)


if __name__ == "__main__":
    print(json.dumps(main()))
