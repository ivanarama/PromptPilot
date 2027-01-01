"""Owner-side repair for one internal content REVIEW blocked only by CHANGELOG.

No checkout, fork execution, force push, merge, label or review operations.
"""
import base64
import json
import re
import subprocess
import time

from promptpilot import merge_done_proof as proof

REPO = "ivanarama/onebase"
OWNER = "ivanarama"
OID = re.compile(r"[0-9a-f]{40}")
FILE = "CHANGELOG.md"
HEADING = "## Не выпущено\n\n"
MARKERS = re.compile(r"(?m)^[ \t]*(?:<{7,}|>{7,}|={7,}|\|{7,})(?:[ \t].*)?$")


class Stop(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Stop(reason)


def section(raw):
    text = raw.decode("utf-8")
    require(text.endswith("\n") and "\r" not in text and "\0" not in text
            and not MARKERS.search(text) and text.splitlines().count(HEADING.strip()) == 1,
            "ambiguous changelog")
    prefix, heading, rest = text.partition(HEADING)
    body, separator, suffix = rest.partition("\n\n## ")
    require(heading and prefix.endswith("\n") and separator
            and re.match(r"v\d+\.\d+\.\d+ — \d{4}-\d\d-\d\d\n", suffix),
            "unrecognized release boundary")
    return prefix + heading, body, separator + suffix


def plain(entry):
    for i, line in enumerate(entry.split("\n")):
        prefix = "  " if i else "- "
        if not line.startswith(prefix) or not re.fullmatch(r"(?!(?:#|- |~~~|\x60{3}))\S.*", line[2:]):
            return False
    return True


def relocate(base, source, main):
    """Relocate only the PR's own bullet after the first unchanged common bullet."""
    start, before, end = section(base)
    left, ours, tail = section(source)
    right, current, rest = section(main)
    require(left == start and tail == end and ours.endswith("\n\n" + before)
            and end.splitlines()[2] == rest.splitlines()[2], "not a single insertion in one release")
    item = ours[:-len(before)-2]
    first, sep, following = before.partition("\n\n")
    require(sep and following.startswith("- ") and plain(first) and plain(item)
            and item not in before and item not in main.decode("utf-8"), "ambiguous entry")
    anchor = "\n\n" + first + "\n\n"
    require(current.startswith("- ") and current.count(anchor) == 1
            and before.count(first) == current.count(first) == 1, "anchor changed")
    added, _, after = current.partition(anchor)
    require(added and after.startswith("- "), "no competing insertion")
    new = start + first + sep + item + sep + following + end
    predicted = right + added + anchor + item + sep + after + rest
    union = right + item + sep + current + rest
    return new.encode(), predicted.encode(), union.encode()


def run(args, *, cwd, data=None, codes=(0,)):
    result = subprocess.run(args, cwd=cwd, input=data, capture_output=True, timeout=100,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    require(result.returncode in codes, "command failed: " + " ".join(args[:2]))
    return result.returncode, result.stdout


def git(repo, *args, data=None, codes=(0,)):
    return run(["git", "--no-replace-objects", "-c", "maintenance.auto=false", *args],
               cwd=repo, data=data, codes=codes)


def object_id(raw):
    oid = raw.strip().decode("ascii")
    require(OID.fullmatch(oid), "ambiguous object")
    return oid


def dispatch(items, main, *, repo, receipts, read, health, idle, log, apply=False):
    """Reuse the owner's existing conflict previews. They never authorize a write."""
    shortlisted = set()
    require(OID.fullmatch(main), "invalid main")
    for item in items:
        n, h = item["number"], item["headRefOid"]
        if (type(n) is not int or not OID.fullmatch(h) or item["isDraft"] or item["isCrossRepository"]
                or item["mergeStateStatus"] != "DIRTY" or item["labels"]["pageInfo"]["hasNextPage"]
                or any(not re.fullmatch(r"queue:(?:auto:)?p[012]", x["name"]) for x in item["labels"]["nodes"])):
            continue
        receipt = receipts / f"review-changelog-{n}-{h}.json"
        preview = receipts / f"{n}-{main}-{h}.json"
        if receipt.exists() or not preview.is_file():
            continue
        entry = json.loads(preview.read_bytes())
        if entry.get("files") == [FILE] and entry.get("preview"):
            shortlisted.add((n, h))
    if not shortlisted:
        return
    snapshot = health()
    for n, h in candidates(snapshot):
        if (n, h) not in shortlisted:
            continue
        def checked_read(number):
            pr = read(number)
            require(pr["main"] == main, "stale preview")
            return pr

        initial = [snapshot]

        def current_health():
            return initial.pop() if initial else health()

        try:
            result = repair(n, h, repo=repo, receipts=receipts, read=checked_read,
                            health=current_health, idle=idle, apply=apply)
        except Stop as exc:
            log(changelog_wait=n, reason=str(exc))
        else:
            log(changelog_updated=n if apply else None, preview_for=n, source=h, result=result)
        return


def prepare(repo, source, main):
    require(OID.fullmatch(source) and OID.fullmatch(main) and source != main, "invalid parents")

    def read(*args, **kw):
        return git(repo, *args, **kw)[1]

    def listing(tree):
        entries = read("ls-tree", "-z", tree).split(b"\0")
        found = [x for x in entries if x.endswith(b"\tCHANGELOG.md")]
        require(len(found) == 1 and found[0].startswith(b"100644 blob "), "changelog mode")
        return entries, found[0], object_id(found[0].split(b"\t")[0][12:])

    def blob(data):
        return object_id(read("hash-object", "-w", "--stdin", data=data))

    base = object_id(read("merge-base", "--all", source, main))
    status, raw = git(repo, "merge-tree", "--write-tree", "--name-only", "-z", source, main, codes=(0, 1))
    tree, *paths = raw.split(b"\0\0", 1)[0].split(b"\0")
    require(status == 1 and paths == [b"CHANGELOG.md"], "not a sole changelog conflict")
    conflicted, conflict_entry, _ = listing(object_id(tree))
    entries, original, _ = listing(source)
    stages = [listing(commit)[2] for commit in (base, source, main)]
    docs = [read("cat-file", "blob", oid) for oid in stages]
    require(all(len(d) <= 2_000_000 for d in docs), "large changelog")
    revised, expected, union = relocate(*docs)
    checker = proof._bounded_checker({}, repo, main)
    proof._check_document({}, repo, stages, blob(union), checker, ("entries",))
    revised_oid = blob(revised)
    entries[entries.index(original)] = b"100644 blob " + revised_oid.encode() + b"\tCHANGELOG.md"
    tree = object_id(read("mktree", "-z", data=b"\0".join(entries)))
    trial = object_id(read("-c", "user.name=PromptPilot", "-c", "user.email=pilot@localhost",
                           "commit-tree", tree, "-p", source, "-m", "local changelog verification"))
    require(read("diff", "--name-only", "-z", source, trial) == b"CHANGELOG.md\0", "unexpected changes")
    merged = object_id(read("merge-tree", "--write-tree", trial, main))
    require(object_id(read("merge-tree", "--write-tree", main, trial)) == merged, "asymmetric merge")
    final, resolved, resolved_oid = listing(merged)
    conflicted[conflicted.index(conflict_entry)] = resolved
    require(final == conflicted and read("cat-file", "blob", resolved_oid) == expected,
            "merged tree differs from expected union")
    proof._check_document({}, repo, [stages[0], revised_oid, stages[2]], resolved_oid, checker, ("entries",))
    return tree, revised


def eligible(pr, number, head):
    require(type(number) is int and number > 0 and pr["number"] == number
            and pr["state"] == "OPEN" and pr["isDraft"] is False
            and pr["author"] == {"login": OWNER} and pr["isCrossRepository"] is False
            and pr["headRepository"] == {"nameWithOwner": REPO}
            and pr["baseRefName"] == "main" and pr["headRefOid"] == head
            and OID.fullmatch(head) and OID.fullmatch(pr["main"])
            and re.fullmatch(r"(?:fix|experiment|feature)/[a-zA-Z0-9_][a-zA-Z0-9_.-]*", pr["headRefName"])
            and pr["mergeStateStatus"] == "DIRTY", "ineligible branch")
    for key in ("labels", "comments", "timelineItems"):
        require(len(pr[key]["nodes"]) == pr[key]["totalCount"], "partial history")
    require(not pr["reviews"]["totalCount"] and not pr["reviewThreads"]["totalCount"]
            and all(re.fullmatch(r"queue:(?:auto:)?p[012]", x["name"]) for x in pr["labels"]["nodes"]),
            "manual review or protected labels")
    comments = pr["comments"]["nodes"]
    timeline = pr["timelineItems"]["nodes"]
    require(comments and all(x["author"] == {"login": OWNER} and x["lastEditedAt"] is None
                             for x in comments) and pr["lastEditedAt"] is None,
            "manual or edited history")
    require([e["databaseId"] for e in timeline if e["__typename"] == "IssueComment"]
            == [c["databaseId"] for c in comments]
            and [e["__typename"] for e in timeline[-3:]] ==
            ["PullRequestCommit", "IssueComment", "UnlabeledEvent"]
            and timeline[-3]["commit"]["oid"] == head
            and timeline[-1]["label"] == {"name": "changes-requested"}
            and timeline[-1]["actor"] == {"login": OWNER}
            and re.fullmatch(r"<!-- pp:fix-pushed from=[0-9a-f]{40} head=" + head
                             + r" review-comment=\d+ claim=\d+ epoch-sha256=[0-9a-f]{64} -->",
                             comments[-1]["body"].splitlines()[-1]), "not a completed FIX")
    require(all(e["__typename"] in {"PullRequestCommit", "IssueComment", "LabeledEvent",
                "UnlabeledEvent", "ReadyForReviewEvent", "ReferencedEvent", "CrossReferencedEvent"}
                and ("actor" not in e or e["actor"] == {"login": OWNER}) for e in timeline)
            and not any("pp:base-sync-" in x["body"] for x in comments), "manual handoff")


def candidates(health):
    require(health["state"] in ("green", "yellow") and health["scope"] ==
            "complete GraphQL queue snapshot; mutation gates remain independent GraphQL proofs",
            "no fresh queue")
    excluded = {r["number"] for r in health["human_waiting"]}
    excluded.add((health.get("integration_owner") or {}).get("number"))
    return [(x["number"], x["head"]) for x in health["content_review_candidates"]
            if x["stage"] == "review" and x["number"] not in excluded
            and type(x.get("review_depth")) is int and x["review_depth"] >= 2]


def publish(pr, tree, revised, directory):
    """GitHub performs the compare-and-set. Never retry an ambiguous mutation."""
    receipt = directory / ("review-changelog-%d-%s.json" % (pr["number"], pr["headRefOid"]))
    payload = {
        "branch": {"repositoryNameWithOwner": REPO, "branchName": pr["headRefName"]},
        "expectedHeadOid": pr["headRefOid"],
        "fileChanges": {"additions": [{"path": FILE, "contents": base64.b64encode(revised).decode()}]},
        "message": {
            "headline": f"docs(changelog): развести записи #{pr['number']} и main в разделе «Не выпущено»",
            "body": "Сохранён полный текст записи. Требуются новое REVIEW и CI.\n\nGenerated-with: Codex",
        },
    }
    query = """mutation($input: CreateCommitOnBranchInput!) {
      createCommitOnBranch(input:$input) { commit { oid tree { oid } parents(first:2){ nodes{oid} } } }
    }"""
    with receipt.open("x", encoding="utf-8") as f:
        json.dump(dict(main=pr["main"], source=pr["headRefOid"], tree=tree), f)
    _, output = run(["gh", "api", "--hostname", "github.com", "graphql", "--input", "-"],
                    cwd=directory, data=json.dumps({"query": query, "variables": {"input": payload}}).encode())
    response = json.loads(output)
    require(not response.get("errors"), "check mutation manually")
    commit = response["data"]["createCommitOnBranch"]["commit"]
    require(commit["parents"]["nodes"] == [{"oid": pr["headRefOid"]}] and commit["tree"]["oid"] == tree
            and OID.fullmatch(commit["oid"]), "check commit manually")
    return commit["oid"]


def repair(number, head, *, repo, receipts, read, health, idle, apply=False):
    """Called under an owner lock with fresh queue, PR and pool readers."""
    require((number, head) in candidates(health()), "not in content review")
    pr = read(number)
    eligible(pr, number, head)
    require(idle(number), "active worker")
    require(git(repo, "rev-parse", "--is-bare-repository")[1].strip() == b"true", "bare cache required")
    git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
        "https://github.com/" + REPO + ".git", "refs/heads/main", f"refs/pull/{number}/head")
    tree, revised = prepare(repo, head, pr["main"])
    if not apply:
        return tree
    require((number, head) in candidates(health()) and idle(number), "queue changed")
    identity = json.loads(run(["gh", "api", "--hostname", "github.com", "user"], cwd=repo)[1])
    require(identity["login"] == OWNER and identity["id"] == 83814559, "owner identity")
    require(read(number) == pr, "PR or base changed")
    oid = publish(pr, tree, revised, receipts)
    # The ref write can precede the PR projection. Only re-read the old snapshot.
    for delay in (0, 2, 5):
        if delay:
            time.sleep(delay)
        after = read(number)
        if after["headRefOid"] != head or after["id"] != pr["id"] or after["labels"] != pr["labels"]:
            break
    require(after["id"] == pr["id"] and after["headRefOid"] == oid and after["state"] == "OPEN"
            and after["headRefName"] == pr["headRefName"] and after["baseRefName"] == "main"
            and after["labels"] == pr["labels"], "check branch manually")
    return oid
