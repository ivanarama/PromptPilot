"""Optional commit-pinned evidence and a bounded read-only stdio MCP tool."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys


MAX_READS = 3
MAX_BYTES = 16_000


def plan_for(data, target):
    path = data / "prepared-review-context.json"
    if not path.is_file():
        return None
    config = json.loads(path.read_bytes())
    if config["repository"] != target["repository"]:
        return None
    entry = config["targets"].get(target["head"])
    if not entry or entry["number"] != target["number"]:
        return None
    ranges = entry["ranges"]
    if not re.fullmatch("[0-9a-f]{40}", target["head"]) or not 1 <= len(ranges) <= 16 or not any(ranges.values()):
        raise ValueError("Invalid source plan")
    normalized = {name: sorted(spans) for name, spans in ranges.items()}
    history = entry.get("history_prs", {})
    if not isinstance(history, dict) or len(history) > 2:
        raise ValueError("Invalid history plan")
    for number, paths in history.items():
        if (not re.fullmatch("[1-9][0-9]{0,8}", number) or int(number) == target["number"]
                or not isinstance(paths, list) or not paths or len(paths) > 4
                or not set(paths) <= ranges.keys() or len(set(paths)) != len(paths)):
            raise ValueError("Invalid history source")
    # Keep the original claim IDs when history is disabled.
    identity = [normalized, history] if history else normalized
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return Path(config["repository_dir"]), normalized, f"context-{fingerprint}.jsonl", history


def _github(endpoint):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", endpoint],
                            capture_output=True, timeout=30, check=False)
    if result.returncode or len(result.stdout) > 4_000_000:
        raise ValueError("Historical PR unavailable or too large")
    return json.loads(result.stdout)


def _history(repository, number, paths, diff):
    # The diff can only confirm a trusted plan. It never supplies an endpoint.
    if not any(line.startswith("+") and not line.startswith("+++")
               and re.search(r"(?<![\w/])#" + number + r"\b", line) for line in diff.splitlines()):
        raise ValueError("Historical PR is not referenced by the added lines")
    prefix = f"repos/{repository}"
    pr = _github(f"{prefix}/pulls/{number}")
    sha = pr.get("merge_commit_sha")
    if (pr.get("number") != int(number) or pr.get("merged") is not True
            or pr["base"]["repo"]["full_name"] != repository
            or not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha)):
        raise ValueError("Unverified historical PR")
    commit = _github(f"{prefix}/commits/{sha}?per_page=100")
    parents = commit["parents"]
    if (commit.get("sha") != sha or len(parents) not in (1, 2)
            or not re.fullmatch("[a-f0-9]{40}", parents[0]["sha"])
            or (len(parents) == 2 and parents[1]["sha"] != pr["head"]["sha"])
            or (len(parents) == 1 and pr.get("commits") != 1)):
        raise ValueError("Ambiguous historical commit")
    files = {row["filename"]: row for row in commit["files"]}
    for path in paths:
        row = files.get(path) or {}
        patch = row.get("patch")
        if (row.get("status") != "modified" or not isinstance(patch, str)
                or not patch.startswith("@@ ") or len(patch.encode()) > 10_000
                or any(sum(line.startswith(marker) for line in patch.split("\n")) != row.get(field)
                       for marker, field in (("+", "additions"), ("-", "deletions")))):
            raise ValueError("Missing or incomplete historical patch")
        yield f"PR #{number} {path}", patch, {"merge": sha, "before": parents[0]["sha"],
                                               "sha256": hashlib.sha256(patch.encode()).hexdigest()}


def _load(repo, head, name):
    if not re.fullmatch(r"[\w./-]+", name) or any(p in ("", ".", "..") for p in name.split("/")):
        raise ValueError("Invalid source path")

    def git(*args):
        result = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args],
                                capture_output=True, timeout=12, check=False)
        if result.returncode:
            raise ValueError("Missing source")
        return result.stdout

    meta, sep, path = git("ls-tree", "-lz", head, "--", name).partition(b"\t")
    if not sep or path != name.encode() + b"\0":
        raise ValueError("Source path mismatch")
    mode, kind, oid, size = meta.decode().split()
    if mode not in ("100644", "100755") or kind != "blob" or int(size) > 2_000_000:
        raise ValueError("Unsupported source")
    raw = git("cat-file", "blob", oid)
    if b"\0" in raw:
        raise ValueError("Binary source")
    return oid, raw.decode("utf-8").splitlines()


def _excerpt(lines, start, count, limit):
    if type(start) is not int or type(count) is not int or not 1 <= start <= len(lines) or count < 1:
        raise ValueError("Invalid range")
    result = []
    for i, line in enumerate(lines[start-1:start-1+count], start):
        row = f"{i} {line}\n"
        limit -= len(row.encode())
        if limit < 0:
            break
        result.append(row)
    if not result:
        raise ValueError("Range exceeds budget")
    return "".join(result)


def record(journal, event, *, create=False):
    with journal.open("x" if create else "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), **event}) + "\n")


def next_journal(reports, key):
    """Allow one new election only after a confirmed failure before analysis."""
    first = reports / key
    retry = first.with_suffix(".retry.jsonl")
    if retry.exists():
        return None
    if not first.exists():
        return first
    try:
        rows = first.read_bytes().splitlines()
        if len(rows) == 2 and [json.loads(row)["event"] for row in rows] == ["prepared", "not_started"]:
            return retry
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return None


def prepare(plan, target, reports, directory, diff=""):
    repo, ranges, key, *history = plan
    journal = next_journal(reports, key)
    if journal is None:
        raise FileExistsError(key)
    snippets, sources, blobs = {}, {}, {}
    remaining = MAX_BYTES
    for name, spans in ranges.items():
        blobs[name], lines = _load(repo, target["head"], name)
        sources[name] = lines
        snippets[name] = []
        for start, end in spans:
            text = _excerpt(lines, start, end-start+1, remaining)
            if text.count("\n") != end-start+1:
                raise ValueError("Incomplete initial range")
            snippets[name].append(text)
            remaining -= len(text.encode())
    historical = {}
    for number, paths in (history[0] if history else {}).items():
        for name, patch, proof in _history(target["repository"], number, paths, diff):
            historical[name] = proof
            sources[name] = patch.split("\n")
            snippets[name] = []
            if len(patch.encode()) <= remaining:
                snippets[name].append(patch)
                remaining -= len(patch.encode())
    snapshot = directory / "sources.json"
    snapshot.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    server = "review-source-mcp" if getattr(sys, "frozen", False) else Path(__file__).resolve().as_posix()
    args = [server, snapshot.as_posix(), journal.as_posix()]
    config = ("mcp_servers.review_source={command=" + json.dumps(Path(sys.executable).as_posix())
              + ",args=" + json.dumps(args) + ",required=true}")
    record(journal, {"event": "prepared", **target, "blobs": blobs, "ranges": ranges,
                     "history": historical, "bytes": MAX_BYTES-remaining}, create=True)
    return snippets, config, journal


def read_source(sources, journal, path, start=1, count=20, needle=""):
    if path not in sources or type(count) is not int or not 1 <= count <= 35:
        raise ValueError("Invalid path or count")
    if type(start) is not int or start < 1 or not isinstance(needle, str) or len(needle) > 120:
        raise ValueError("Invalid start or needle")
    lines = sources[path]
    if needle:
        match = next((i for i in range(start-1, len(lines)) if needle in lines[i]), None)
        if match is None:
            return "No match"
        start = max(1, match+1-count//3)
    text = _excerpt(lines, start, count, 4000)
    record(journal, {"event": "read", "path": path, "start": start,
                     "lines": text.count("\n"), "bytes": len(text.encode())})
    return text


def serve(snapshot, journal):
    sources = json.loads(snapshot.read_bytes())
    tool = {"name": "read_source", "description": "Read HEAD lines or a named PR patch from start or around literal needle.",
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "inputSchema": {"type": "object", "additionalProperties": False, "required": ["path"],
                            "properties": {"path": {"type": "string", "enum": list(sources)},
                                           "start": {"type": "integer", "minimum": 1},
                                           "count": {"type": "integer", "minimum": 1, "maximum": 35},
                                           "needle": {"type": "string", "maxLength": 120}}}}
    attempts = sum(json.loads(line).get("event") == "request" for line in journal.read_bytes().splitlines())
    for line in sys.stdin.buffer:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        params = request.get("params", {})
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            response["result"] = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                                  "serverInfo": {"name": "review-source", "version": "1"}}
        elif method == "ping":
            response["result"] = {}
        elif method == "tools/list":
            response["result"] = {"tools": [tool]}
        elif method == "tools/call" and params.get("name") == "read_source":
            failed = True
            text = "Read budget exhausted"
            if attempts < MAX_READS:
                attempts += 1
                record(journal, {"event": "request", "attempt": attempts})
                try:
                    text = read_source(sources, journal, **params["arguments"])
                    failed = False
                except (KeyError, ValueError, TypeError):
                    text = "Invalid source request"
            response["result"] = {"content": [{"type": "text", "text": text}], "isError": failed}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path(sys.argv[2]))
