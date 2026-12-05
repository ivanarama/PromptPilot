from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from promptpilot import merge_branch_plan
from tests.test_base_sync_carry import commit, git


REPO = "ivanarama/onebase"
INTENT = 51
NUMBER = 42


class PublicGitHubReadback:
    def __init__(self, args, published):
        self.comment = {
            "id": INTENT, "issue_url": f"https://api.github.com/repos/{REPO}/issues/{NUMBER}",
            "user": {"login": "ivanarama"}, "created_at": published, "updated_at": published,
            "body": (
                f"<!-- pp:base-sync-intent from={args.old} base={args.base} "
                "review-comment=12 claim=13 completion=14 ship-event=LE_abcdef previous=none -->"
            ),
        }
        self.pr = {
            "number": NUMBER, "state": "open", "draft": False,
            "head": {"repo": {"full_name": REPO}, "sha": args.old, "ref": "feature"},
            "base": {"repo": {"full_name": REPO}, "sha": "a" * 40, "ref": "main"},
            "labels": [{"name": "ship"}, {"name": "reviewed"}],
        }

    def json(self, command, endpoint):
        assert command == "api"
        return {
            f"repos/{REPO}/issues/comments/{INTENT}": self.comment,
            f"repos/{REPO}/pulls/{NUMBER}": self.pr,
        }[endpoint]


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    work = tmp_path / "ordinary"
    external = tmp_path / "external.git"
    work.mkdir()
    git(work, "init", "-qb", "main")
    commit(work, "common", common="same")
    git(work, "checkout", "-qb", "feature")
    old = commit(work, "feature", observed="keep this")
    git(work, "checkout", "-q", "main")
    base = commit(work, "main", upstream="keep this too")
    git(tmp_path, "clone", "--bare", str(work), str(external))
    candidate = tmp_path / "candidate"
    git(work, "worktree", "add", "--detach", str(candidate), old)
    git(candidate, "merge", "--no-ff", "--no-commit", base)
    tree = git(candidate, "write-tree")
    anchor = (datetime.now(timezone.utc) - timedelta(seconds=10)).replace(microsecond=0)
    commit_time = (anchor + timedelta(seconds=1)).isoformat()
    head = git(candidate, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
               "commit-tree", tree, "-p", old, "-p", base, "-m", "integration",
               env={"GIT_AUTHOR_DATE": commit_time, "GIT_COMMITTER_DATE": commit_time})
    global_config = tmp_path / "fixture.gitconfig"
    git(work, "config", "--file", str(global_config),
        f"url.{external.as_uri()}.insteadOf", f"https://github.com/{REPO}.git")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    config = {"repository": REPO, "trusted_account": "ivanarama", "base_branch": "main"}
    args = SimpleNamespace(old=old, base=base, to=head, tree=tree, working_dir=str(candidate),
                           number=NUMBER, intent=INTENT)
    return work, external, config, args, PublicGitHubReadback(args, anchor.isoformat())


def test_checked_refspec_uses_commit_not_wrong_checkout_head(prepared):
    wrong_checkout, external, config, args, gh = prepared
    plan = merge_branch_plan.prepare(gh, config, args)
    assert git(wrong_checkout, "rev-parse", "HEAD") == args.base
    assert plan["product_mutation_authorized"] is False
    assert plan["push_command"][-1] == args.to + ":refs/heads/feature"
    assert str(Path(args.working_dir).resolve()) in plan["push_command"]
    # Transport is redirected to the test's isolated bare repository.
    subprocess.run(plan["push_command"], cwd=wrong_checkout, check=True, capture_output=True)
    assert git(external, "rev-parse", "refs/heads/feature") == args.to
    assert git(external, "rev-parse", "refs/heads/main") == args.base


@pytest.mark.parametrize("allowed", [True, False])
def test_fork_needs_permission_and_uses_its_explicit_remote(prepared, allowed):
    work, remote, config, args, gh = prepared
    gh.pr["head"]["repo"]["full_name"] = "contributor/onebase"
    gh.pr["maintainer_can_modify"] = allowed
    git(remote, "update-ref", f"refs/pull/{NUMBER}/head", args.old)
    fork = "https://github.com/contributor/onebase.git"
    git(work, "config", "--file", os.environ["GIT_CONFIG_GLOBAL"], "--add",
        f"url.{remote.as_uri()}.insteadOf", fork)
    if not allowed:
        with pytest.raises(ValueError, match="publication labels changed"):
            merge_branch_plan.prepare(gh, config, args)
        return
    plan = merge_branch_plan.prepare(gh, config, args)
    assert plan["push_command"][-2] == fork


@pytest.mark.parametrize("case", ["head-token", "main-commit", "wrong-tree", "edited-intent",
                                  "wrong-pr", "closed", "changed-main", "changed-remote"])
def test_refuses_uncertain_send_before_building_argv(prepared, case):
    _work, remote, config, args, gh = prepared
    if case == "head-token":
        args.to = "HEAD"
    elif case == "main-commit":
        args.to = args.base
    elif case == "wrong-tree":
        args.tree = "d" * 40
    elif case == "edited-intent":
        gh.comment["updated_at"] = "edited"
    elif case == "wrong-pr":
        gh.comment["issue_url"] += "0"
    elif case == "closed":
        gh.pr["state"] = "closed"
    elif case == "changed-main":
        git(remote, "update-ref", "refs/heads/main", args.old)
    else:
        git(remote, "update-ref", "refs/heads/feature", args.base)
    with pytest.raises(ValueError):
        merge_branch_plan.prepare(gh, config, args)
