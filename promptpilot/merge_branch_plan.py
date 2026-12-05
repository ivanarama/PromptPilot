"""Check the explicit object and ref for a legacy base-sync send."""

from datetime import datetime
import re
from pathlib import Path

from . import base_sync_carry, merge_finish_proof as narrow, merge_ship_authorization as lineage
from .merge_done_proof import _REMOTE_NAME


def read_intent(gh, config, number, intent, old, base):
    """Bind the requested observation to a current, unedited trusted comment."""
    repo = config["repository"]
    if repo != narrow.REPOSITORY or config["trusted_account"] != narrow.TRUSTED or not 0 < intent < 2**63:
        raise ValueError("base-sync requires the trusted OneBase intent")
    comment = gh.json("api", f"repos/{repo}/issues/comments/{intent}")
    marker = lineage.intent_line(comment["body"])
    stamp = datetime.fromisoformat(comment["created_at"])
    if (
        comment["id"] != intent
        or comment["issue_url"] != f"https://api.github.com/repos/{repo}/issues/{number}"
        or comment["user"]["login"] != config["trusted_account"]
        or comment["created_at"] != comment["updated_at"]
        or stamp.tzinfo is None
        or not marker or marker.groups()[:2] != (old, base)
    ):
        raise ValueError("base-sync intent identity, source or base differs")
    return stamp


def prepare(gh, config, args):
    """Return a checked argv. Canonical proof, gate and send-once rules still apply."""
    old, base, head, tree = args.old, args.base, args.to, args.tree
    if (not all(re.fullmatch(r"[0-9a-f]{40}", oid) for oid in (old, base, head, tree))
            or len({old, base, head}) != 3
            or not Path(args.working_dir).is_absolute()
            or config["base_branch"] != "main"):
        raise ValueError("base-sync requires exact source, base, prepared commit and tree")
    stamp = read_intent(gh, config, args.number, args.intent, old, base)
    repo = config["repository"]
    pr = gh.json("api", f"repos/{repo}/pulls/{args.number}")
    head_repo = (pr["head"]["repo"] or {}).get("full_name", "")
    same_repo = head_repo == repo
    branch = pr["head"]["ref"]
    labels = {item["name"] for item in pr["labels"]}
    if (
        pr["number"] != args.number or pr["state"] != "open" or pr["draft"]
        or not _REMOTE_NAME.fullmatch(head_repo)
        or head_repo.rsplit("/", 1)[-1] in (".", "..")
        or (not same_repo and pr.get("maintainer_can_modify") is not True)
        or pr["head"]["sha"] != old
        or pr["base"]["repo"]["full_name"] != repo or pr["base"]["ref"] != "main"
        or (same_repo and branch == "main")
        or "ship" not in labels or labels & {"hold", "manual", "needs-decision"}
    ):
        raise ValueError("base-sync PR, ref or publication labels changed")
    working_dir = str(Path(args.working_dir).resolve(strict=True))
    git = lambda *argv: narrow._git(config, working_dir, *argv, local_only=True)
    ref = "refs/heads/" + branch
    git("check-ref-format", ref)
    if (git("rev-list", "-n", "1", "--parents", head).split() != [head, old, base]
            or git("rev-parse", head + "^{tree}") != tree):
        raise ValueError("prepared commit parents or tree differ")
    if min(map(int, git("show", "-s", "--format=%at%n%ct", head).split())) <= stamp.timestamp():
        raise ValueError("prepared commit predates its intent")
    base_remote = f"https://github.com/{repo}.git"
    head_remote = f"https://github.com/{head_repo}.git"
    # An open conflicted PR can retain its historical REST base SHA. This ref
    # read checks the protected branch itself together with the feature branch.
    base_ref = "refs/heads/main"
    public_head = ref if same_repo else f"refs/pull/{args.number}/head"
    refs = narrow._git(config, working_dir, "ls-remote", "--refs", base_remote, base_ref, public_head).splitlines()
    if sorted(refs) != sorted([base + "\t" + base_ref, old + "\t" + public_head]):
        raise ValueError("remote base or branch changed before the planned send")
    if not same_repo and narrow._git(config, working_dir, "ls-remote", "--refs", head_remote, ref) != old + "\t" + ref:
        raise ValueError("fork branch changed before the planned send")
    return {
        "state": "planned", "number": args.number, "intent": args.intent,
        "head": head, "base": base, "tree": tree,
        "push_command": [base_sync_carry.git_bin(config), "--no-replace-objects", "-C", working_dir,
                         "push", "--force-with-lease=" + ref + ":" + old, head_remote, head + ":" + ref],
        "product_mutation_authorized": False,
    }
