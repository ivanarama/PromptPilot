"""Verify build reference edits made before a pull request first left Draft."""

from datetime import datetime, timezone
import re


QUERY = """query PreReadyEditHistory($owner:String!,$name:String!,$number:Int!,$cursor:String) {
  repository(owner:$owner,name:$name) {
    nameWithOwner
    pullRequest(number:$number) {
      id number createdAt state isDraft headRefOid
      timelineItems(first:100,after:$cursor) {
        totalCount pageInfo { hasNextPage endCursor }
        edges { cursor node {
          __typename
          ... on Node { id }
          ... on IssueComment {
            id fullDatabaseId createdAt lastEditedAt author { login } body
            userContentEdits(first:10) {
              totalCount pageInfo { hasNextPage }
              nodes { id editedAt editor { login } deletedAt diff }
            }
          }
          ... on ReadyForReviewEvent { id createdAt actor { login } }
          ... on ConvertToDraftEvent { id createdAt }
          ... on CommentDeletedEvent { id createdAt }
        } }
      }
    }
  }
}"""

_COMMENT = ("id", "fullDatabaseId", "createdAt", "lastEditedAt", "author", "body")
# Ordinary public lifecycle events. A deletion of comment history, a Draft
# transition or an unrecognized type cannot establish this narrow exception.
_EVENTS = {
    "IssueComment", "ReadyForReviewEvent", "PullRequestCommit", "PullRequestReview",
    "LabeledEvent", "UnlabeledEvent", "MergedEvent", "HeadRefDeletedEvent",
    "ReviewRequestedEvent", "ReviewRequestRemovedEvent", "CrossReferencedEvent",
}
_PROTOCOL = re.compile(r"<!--|\bpp[:\-]|\b(?:reviewed-sha|outcome-label):", re.I)


def _time(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value):
        raise ValueError("missing GitHub UTC timestamp")
    return datetime.fromisoformat(value[:-1]).replace(tzinfo=timezone.utc)


def _check(ok):
    if not ok:
        raise ValueError("incomplete first-Ready build comment history")


def _build_note(text, repository):
    """Compare every byte of text except the build and commit references."""
    host = r"https://github\.com/" + re.escape(repository) + "/"
    artifact = host + r"actions/runs/[1-9][0-9]*/artifacts/[1-9][0-9]*(?=\))"
    if not isinstance(text, str) or _PROTOCOL.search(text) or not re.search(artifact, text):
        return None
    tokens = re.compile(
        rf"(?P<artifact>{artifact})|(?P<run>{host}actions/runs/[1-9][0-9]*(?=\)))"
        rf"|(?P<blob>{host}blob/[a-f0-9]{{40}}/)|(?P<commit>\x60[a-f0-9]{{7,40}}\x60)"
    )
    parts = []
    end = 0
    for token in tokens.finditer(text):
        parts.append((text[end:token.start()], token.lastgroup))
        end = token.end()
    return parts, text[end:]


def _connection(gh, config, number, snapshot):
    """Read the lifecycle edges omitted from the ordinary REVIEW proof projection."""
    owner, name = config["repository"].split("/", 1)
    variables = dict(owner=owner, name=name, number=number, cursor=None)
    edges = []
    header = None
    cursors = set()
    ids = set()
    while True:
        result = gh.json("api", "graphql", "--input", "-", input_value={"query": QUERY, "variables": dict(variables)})
        _check(not result.get("errors"))
        repo = result["data"]["repository"]
        pr = repo["pullRequest"]
        items = pr["timelineItems"]
        total = items["totalCount"]
        _check(repo["nameWithOwner"] == config["repository"] and type(pr["number"]) is int
               and pr["number"] == number and isinstance(pr["id"], str) and pr["id"]
               and pr["isDraft"] is False and snapshot["isDraft"] is False
               and pr["state"] == snapshot["state"] and pr["state"] in ("OPEN", "CLOSED", "MERGED")
               and pr["headRefOid"] == snapshot["headRefOid"] and re.fullmatch("[0-9a-f]{40}", pr["headRefOid"])
               and type(total) is int and total > 0)
        current = pr["id"], _time(pr["createdAt"]), pr["headRefOid"], pr["state"], total
        _check(header is None or header == current)
        header = current
        page = items["edges"]
        info = items["pageInfo"]
        _check(isinstance(page, list) and 0 < len(page) <= 100 and type(info["hasNextPage"]) is bool)
        for edge in page:
            cursor, node_id = edge["cursor"], edge["node"]["id"]
            _check(isinstance(cursor, str) and cursor and cursor not in cursors
                   and isinstance(node_id, str) and node_id and node_id not in ids)
            cursors.add(cursor)
            ids.add(node_id)
        edges.extend(page)
        _check(info["endCursor"] == page[-1]["cursor"] and len(edges) <= total)
        if not info["hasNextPage"]:
            _check(len(edges) == total)
            return header, edges
        _check(len(edges) < total)
        variables["cursor"] = info["endCursor"]


def _check_versions(node, first_ready, repository, account):
    edits = node["userContentEdits"]
    versions = edits["nodes"]
    _check(isinstance(versions, list) and 2 <= len(versions) <= 10 and type(edits["totalCount"]) is int
           and edits["totalCount"] == len(versions) and edits["pageInfo"]["hasNextPage"] is False)
    template = _build_note(node["body"], repository)
    _check(template is not None and versions[0]["diff"] == node["body"]
           and versions[0]["editedAt"] == node["lastEditedAt"]
           and versions[-1]["editedAt"] == node["createdAt"])
    previous = first_ready
    ids = set()
    for version in versions:
        edited = _time(version["editedAt"])
        _check(edited < previous and version["deletedAt"] is None and version["editor"]["login"] == account
               and isinstance(version["id"], str) and version["id"] and version["id"] not in ids
               and _build_note(version["diff"], repository) == template)
        previous = edited
        ids.add(version["id"])


def verified_pre_ready_edits(gh, config, number, snapshot, edited_comments):
    """Drafts cannot enter typed REVIEW. Prove the lifetime boundary as well as the edits."""
    repo, account = config["repository"], config["trusted_account"]
    if not all(_build_note(node.get("body"), repo) is not None for node in edited_comments):
        return False
    try:
        first = _connection(gh, config, number, snapshot)
        header, edges = first
        nodes = [edge["node"] for edge in edges]
        ready = [node for node in nodes if node["__typename"] == "ReadyForReviewEvent"]
        # A first Ready with no conversion to Draft proves the original Draft.
        # A redraft, a comment deletion or an unknown event requires investigation.
        _check(len(ready) == 1 and ready[0]["actor"]["login"] == account
               and all(n["__typename"] in _EVENTS for n in nodes))
        first_ready = _time(ready[0]["createdAt"])
        _check(header[1] < first_ready)
        original = [e["node"] for e in snapshot["edges"] if e["node"]["__typename"] == "IssueComment"]
        observed = [n for n in nodes if n["__typename"] == "IssueComment"]
        _check(len(original) == len(observed) and all(
            all(a[field] == b[field] for field in _COMMENT) for a, b in zip(original, observed)
        ))
        affected = {node["id"] for node in edited_comments}
        ready_index = nodes.index(ready[0])
        for index, node in enumerate(nodes):
            if node["id"] in affected:
                _check(index < ready_index and header[1] <= _time(node["createdAt"]))
                _check_versions(node, first_ready, repo, account)
        return first == _connection(gh, config, number, snapshot)
    except (KeyError, TypeError, ValueError, AttributeError):
        # Partial/malformed data cannot grant admission. Transport/limit
        # PipelineErrors retain their original diagnostic.
        return False
