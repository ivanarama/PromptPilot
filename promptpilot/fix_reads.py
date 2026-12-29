"""Read-only OneBase FIX inputs. No scheduling, authorization or GitHub writes."""
import argparse
import json
import re
import sys

from .project_pipeline import GitHub, PipelineError, epoch, proof, stable_timeline, validate_epoch_safety


REPOSITORY = "ivanarama/onebase"


def read(gh, number, kind):
    if type(number) is not int or number <= 0:
        raise PipelineError("invalid PR number")
    if kind == "related":
        # Keep quoting and matching out of the worker's command shell.
        pages = gh.json("api", "--paginate", "--slurp",
                        f"repos/{REPOSITORY}/pulls?state=open&per_page=100")
        if not isinstance(pages, list) or not pages:
            raise PipelineError("missing open PR listing")
        seen, matches = set(), []
        reference = re.compile(rf"#{number}(?![0-9])")
        for page in pages:
            if not isinstance(page, list):
                raise PipelineError("invalid open PR page")
            for pr in page:
                if (not isinstance(pr, dict) or type(pr.get("number")) is not int or pr["number"] <= 0
                        or pr["number"] in seen or pr.get("state") != "open"
                        or not isinstance(pr.get("title"), str) or "body" not in pr
                        or (pr["body"] is not None and not isinstance(pr["body"], str))):
                    raise PipelineError("invalid or duplicate open PR")
                seen.add(pr["number"])
                if reference.search(pr["title"]) or reference.search(pr["body"] or ""):
                    matches.append(pr["number"])
        data = dict(openCount=len(seen), pages=len(pages), related=sorted(matches))
    elif kind == "timeline":
        snapshot = stable_timeline(gh, {"repository": REPOSITORY}, number)
        if not snapshot["labelsComplete"] or not snapshot["updatedAt"]:
            raise PipelineError("incomplete timeline")
        data = {"timeline": snapshot}
        # A current HEAD may itself carry a prior FIX trailer and report.
        # Never infer recovery or ownership from a fixed number of events.
        try:
            info = epoch(snapshot, "ivanarama")
            validate_epoch_safety(info, "ivanarama")
            data["current_epoch"] = {
                "anchor_index": info["anchor_index"], "hash": info["hash"],
                "completion": proof(info, snapshot["headRefOid"], "ivanarama"),
            }
        except PipelineError as exc:
            data["epoch_error"] = str(exc)
    elif kind == "pr":
        pr = gh.json("api", f"repos/{REPOSITORY}/pulls/{number}")
        head = pr["head"]
        if (pr["number"] != number or pr["base"]["repo"]["full_name"] != REPOSITORY
                or type(pr.get("maintainer_can_modify")) is not bool
                or not head["repo"]["full_name"] or not head["ref"]
                or not re.fullmatch("[0-9a-f]{40}", head["sha"])):
            raise PipelineError("incomplete or mismatched PR identity")
        data = dict(headRepository=head["repo"]["full_name"], headRefName=head["ref"],
                    headSha=head["sha"], maintainerCanModify=pr["maintainer_can_modify"],
                    state=pr["state"], baseRefName=pr["base"]["ref"])
    else:
        raise PipelineError("unexpected read kind")
    return dict(repository=REPOSITORY, number=number, mutation_authorized=False, **data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("pr", "timeline", "related"))
    parser.add_argument("number", type=int)
    args = parser.parse_args()
    try:
        result = read(GitHub(), args.number, args.kind)
    except (PipelineError, KeyError, TypeError, ValueError, OSError) as exc:
        print(json.dumps({"mutation_authorized": False, "error": str(exc)}))
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
