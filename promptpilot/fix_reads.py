"""Read-only OneBase FIX and source REVIEW inputs. No authorization or GitHub writes."""
import argparse
import json
import re
import sys

from .project_pipeline import GitHub, PipelineError, epoch, proof, stable_timeline, validate_epoch_safety


REPOSITORY = "ivanarama/onebase"


def _integration_orphan(snapshot, previous, head, base):
    """Route one unambiguous positive orphan to the full recovery procedure.

    This is a read-only hint. Never turn a review of the new HEAD into carry
    evidence or authorize a claim, outcome label or completion here.
    """
    from . import base_sync_carry, project_pipeline as pp
    from .merge_ship_authorization import current_lineage_candidate, intent_line

    trusted = "ivanarama"
    info = epoch(snapshot, trusted)
    validate_epoch_safety(info, trusted)
    nodes = pp.comments(info, trusted)
    reviews = [(i, node) for i, _, node in nodes
               if (m := pp.REVIEW.search((node.get("body") or "").strip())) and m[1] == head]
    if not reviews:
        return None
    labels = set(snapshot["labels"])
    lineage = current_lineage_candidate(snapshot, trusted)
    if (len(reviews) != 1 or not lineage or len(lineage["hops"]) != 1
            or not {"ship", "reviewed"} <= labels
            or labels & {"hold", "manual", "changes-requested", "needs-decision"}):
        raise PipelineError("ambiguous or blocked integration review")
    link = lineage["hops"][0]
    index, review = reviews[0]
    review_id = pp.comment_id(review)
    body = review["body"].strip()
    offset = info["anchor_index"] + 1
    if ((link["source"], link["base"]) != (previous, base)
            or not info["anchor_index"] < link["done_index"] < offset + index
            or pp.REVIEW.search(body)[2] != "reviewed"
            or body.count("Reviewed-SHA:") != 1 or body.count("Outcome-Label:") != 1
            or body.count("<!-- pp:review ") != 1):
        raise PipelineError("invalid current integration conclusion or sync order")
    claim = None
    for i, _, node in nodes:
        text = (node.get("body") or "").strip()
        if "lastEditedAt" not in node or "pp:head-reviewed" in text:
            raise PipelineError("completed or incomplete integration history")
        if "pp:review-claim" in text:
            match = pp.CLAIM.fullmatch(text)
            if (not match or i <= index or claim is not None
                    or match.groups() != (head, str(review_id), info["hash"])):
                raise PipelineError("ambiguous integration claim")
            claim = pp.comment_id(node)
        if i != index and ("Reviewed-SHA:" in text or "pp:review " in text):
            raise PipelineError("ambiguous integration conclusion")
        if i + offset > link["done_index"] and pp.BASE_SYNC.search(text):
            raise PipelineError("later integration marker")
    # Check the source at the intent boundary, never as proof of the new HEAD.
    intents = [(i, node) for i, _, node in pp.comments(snapshot, trusted)
               if pp.comment_id(node) == link["intent_id"]]
    if len(intents) != 1 or intents[0][0] >= link["done_index"]:
        raise PipelineError("missing integration intent")
    cut, intent = intents[0]
    marker = intent_line(intent["body"])
    facts = base_sync_carry.timeline_facts(snapshot, trusted, previous, head, base, cut=cut)
    source = facts["from_proof"]
    if (not marker or marker.groups() != (previous, base, str(source["review_id"]),
            str(source["claim_id"]), str(source["completion_id"]), facts["ship_event"], "none")
            or facts["ship_event"] != link["ship_event_id"]):
        raise PipelineError("integration intent and source evidence differ")
    return dict(review=review_id, claim=claim, anchor=info["anchor_id"], epoch=info["hash"],
                intent=link["intent_id"], done=link["done_id"])


def source_review(gh, number, head, *, inspect_current=False):
    """Read the previous review's server evidence. Does not prove the sync tree or grant carry."""
    from . import base_sync_carry
    if type(number) is not int or number <= 0 or not re.fullmatch("[0-9a-f]{40}", head or ""):
        raise PipelineError("invalid review target")
    commit = gh.json("api", f"repos/{REPOSITORY}/commits/{head}")
    parents = [p["sha"] for p in commit["parents"]]
    if (commit["sha"] != head or len(parents) != 2 or len(set(parents)) != 2
            or not all(re.fullmatch("[0-9a-f]{40}", p) for p in parents)):
        raise PipelineError("expected the pinned two-parent sync commit")
    previous, base = parents
    snapshot = stable_timeline(gh, {"repository": REPOSITORY}, number)
    if (snapshot["headRefOid"] != head or not snapshot["labelsComplete"]
            or snapshot["baseRefName"] != "main" or snapshot["isDraft"] is not False
            or snapshot["state"] != "OPEN"):
        raise PipelineError("review target no longer matches")
    try:
        if inspect_current:
            pending = _integration_orphan(snapshot, previous, head, base)
            if pending:
                return dict(repository=REPOSITORY, number=number, head=head, previous=previous,
                            base=base, scope="current-review-recovery-only", pending=pending,
                            mutation_authorized=False)
        facts = base_sync_carry.timeline_facts(snapshot, "ivanarama", previous, head, base)
    except base_sync_carry._Refused as exc:
        raise PipelineError("source proof unavailable: " + str(exc)) from exc
    info = facts["from_info"]
    return dict(repository=REPOSITORY, number=number, head=head, previous=previous, base=base,
                epoch=info["hash"], anchor=info["anchor_id"], proof=facts["from_proof"],
                mutation_authorized=False, scope="source-review-timeline-only")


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
    parser.add_argument("kind", choices=("pr", "timeline", "related", "source-review"))
    parser.add_argument("number", type=int)
    parser.add_argument("--head")
    parser.add_argument("--inspect-current", action="store_true")
    args = parser.parse_args()
    try:
        result = (source_review(GitHub(), args.number, args.head, inspect_current=args.inspect_current)
                  if args.kind == "source-review"
                  else read(GitHub(), args.number, args.kind))
    except (PipelineError, KeyError, TypeError, ValueError, OSError) as exc:
        print(json.dumps({"mutation_authorized": False, "error": str(exc)}))
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
