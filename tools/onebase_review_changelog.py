"""Owner-side repair for verified internal content REVIEW with additive metadata conflicts.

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
        files = entry.get("files")
        # A legacy text preview exists only for CHANGELOG. The equivalent
        # machine preview must match all three identifiers and only known files.
        extended = (isinstance(files, list) and files and files != [FILE]
                    and all(x in (FILE, "docs/features.md", "internal/i18n/locales/en.json") for x in files)
                    and len(set(files)) == len(files) and entry.get("pr") == n
                    and entry.get("base") == main and entry.get("head") == h)
        if extended or (files == [FILE] and entry.get("preview")):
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


def translations(raw):
    def distinct(pairs):
        out = dict(pairs)
        require(len(out) == len(pairs), "duplicate translation key")
        return out
    data = json.loads(raw, object_pairs_hook=distinct)
    require(isinstance(data, dict) and all(type(k) is type(v) is str and k and v for k,v in data.items()),
            "non-string locale")
    return data


def relocate_metadata(path, base, source, main):
    """Only relocate a complete independent insertion, never blend two edits."""
    for raw in (base, source, main):
        require(0 < len(raw) <= 2_000_000 and raw.endswith(b"\n") and b"\r" not in raw
                and b"\0" not in raw and not MARKERS.search(raw.decode("utf8")), "invalid metadata")
    b, s, m = [v.splitlines(keepends=True) for v in (base, source, main)]
    k = next((i for i, (x, y) in enumerate(zip(b, s)) if x != y), len(b))
    size = len(s) - len(b)
    require(0 < k < len(b)-1 and 0 < size <= 120 and s[k+size:] == b[k:], "not one insertion")
    added = s[k:k+size]
    require(m[:k] == b[:k] and len(m) > len(b) and m[len(m)-len(b)+k:] == b[k:],
            "main changed outside insertion")
    peer = m[k:len(m)-len(b)+k]
    if path == "internal/i18n/locales/en.json":
        before, left, right = map(translations, (base,source,main))
        require(not (set(left)-set(before)) & (set(right)-set(before)), "same locale key")
        require(all(line.rstrip().endswith(b",") and len(translations(b"{"+line.rstrip()[:-1]+b"}")) == 1
                    for line in added + peer), "not simple translation lines")
        position = k+1
    else:
        require(path == "docs/features.md", "unsupported document")
        def heading(line):
            return line.startswith(b"## ") and len(line.strip()) > 3
        require(heading(b[k]) and b[k-1] == b"\n" and not any(
                x in b"".join(b[:k]+added+peer) for x in (b"\x60\x60\x60", b"~~~", b"<!--")), "ambiguous section")
        for group in (added,peer):
            require(heading(group[0]) and group[-1] == b"\n" and not any(
                ln.startswith(b"# ") for ln in group), "partial section")
        headings=[line.decode("utf8").strip().casefold() for line in added+peer+b if heading(line)]
        require(len(headings)==len(set(headings)), "duplicate heading")
        position = next((i for i in range(k+1,len(b)) if heading(b[i]) and b[i-1]==b"\n"),None)
        require(position, "missing common section")
        require(not any(x in b"".join(b[k:position]) for x in
                        (b"\x60\x60\x60", b"~~~", b"<!--")), "ambiguous common section")
    revised = b"".join(b[:position]+added+b[position:])
    expected = b"".join(b[:k]+peer+b[k:position]+added+b[position:])
    if path.endswith(".json"):
        require(translations(revised) == left and translations(expected) == {**left, **right},
                "locale union differs")
    return revised, expected


def metadata_tree(repo, source, main, base, conflict_tree, paths):
    def read(*args, **kw):
        return git(repo, *args, **kw)[1]

    def blob(tree, name):
        entry = read("ls-tree", "-z", tree, "--", name)
        require(entry.startswith(b"100644 blob ") and entry.endswith(b"\t"+name.encode()+b"\0"),
                "unsupported file mode")
        return object_id(entry.split(b"\t")[0][12:])

    def replace(tree, name, oid):
        directory, _, rest = name.partition("/")
        entries = read("ls-tree", "-z", tree).split(b"\0")
        matches = [i for i,e in enumerate(entries) if e.endswith(b"\t"+directory.encode())]
        require(len(matches)==1, "missing tree entry")
        i = matches[0]
        prefix = b"040000 tree " if rest else b"100644 blob "
        require(entries[i].startswith(prefix), "unexpected mode")
        if rest:
            oid = replace(object_id(entries[i][12:].split(b"\t")[0]),rest,oid)
        entries[i] = prefix+oid.encode()+b"\t"+directory.encode()
        return object_id(read("mktree","-z",data=b"\0".join(entries)))

    trial_tree, expected_tree = source, conflict_tree
    updates = {}
    for raw in paths:
        name = raw.decode("ascii")
        stages = [blob(t,name) for t in (base,source,main)]
        docs = [read("cat-file","blob",oid) for oid in stages]
        if name == FILE:
            require(all(len(v)<=2_000_000 for v in docs), "large changelog")
            revised, expected, union = relocate(*docs)
            checker = proof._bounded_checker({},repo,main)
            proof._check_document({},repo,stages,object_id(read("hash-object","-w","--stdin",data=union)),
                                  checker,("entries",))
        else:
            revised, expected = relocate_metadata(name,*docs)
        left, merged = [object_id(read("hash-object","-w","--stdin",data=v)) for v in (revised,expected)]
        if name == FILE:
            proof._check_document({},repo,[stages[0],left,stages[2]],merged,checker,("entries",))
        updates[name]=revised
        trial_tree=replace(trial_tree,name,left)
        expected_tree=replace(expected_tree,name,merged)
    trial=object_id(read("-c","user.name=PromptPilot","-c","user.email=pilot@localhost",
                         "commit-tree",trial_tree,"-p",source,"-m","local metadata verification"))
    require(set(read("diff","--name-only","-z",source,trial).rstrip(b"\0").split(b"\0"))==set(paths),
            "unexpected file changes")
    for a,b in ((trial,main),(main,trial)):
        require(object_id(read("merge-tree","--write-tree",a,b))==expected_tree,"unexpected merge")
    return trial_tree,updates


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
    if (status == 1 and paths and paths != [b"CHANGELOG.md"]
            and len(paths)==len(set(paths)) and set(paths) <= {
                b"CHANGELOG.md",b"docs/features.md",b"internal/i18n/locales/en.json"}):
        try:
            return metadata_tree(repo,source,main,base,object_id(tree),paths)
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise Stop("invalid metadata") from exc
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
    updates = revised if isinstance(revised,dict) else {FILE:revised}
    require(updates and set(updates) <= {FILE,"docs/features.md","internal/i18n/locales/en.json"},
            "unexpected path")
    payload = {
        "branch": {"repositoryNameWithOwner": REPO, "branchName": pr["headRefName"]},
        "expectedHeadOid": pr["headRefOid"],
        "fileChanges": {"additions": [{"path": name, "contents": base64.b64encode(value).decode()}
                                       for name,value in sorted(updates.items())]},
        "message": {
            "headline": f"chore: устранить конфликт добавлений в #{pr['number']} с main",
            "body": "Сохранён текст добавлений. Требуются новое REVIEW и CI.\n\nGenerated-with: Codex",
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
