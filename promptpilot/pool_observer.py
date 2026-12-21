"""Optional background-only coordination. Never import a peer snapshot into local gates."""
import hashlib
import json
import logging
import re
import subprocess
import time

from . import pipeline_insights as pi


def delivery(profile, hook):
    """Use only the latest authenticated delivery identifier, never its payload."""
    if type(hook) is not int or hook <= 0:
        return ""
    repo = profile["repository"]
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
        return ""
    policy = pi._github_budget_policy(profile)
    if not policy:
        return ""
    saved = pi.db.get_pipeline_github_rate_snapshot(policy["lease_scope"])
    if not saved:
        return ""
    core = saved["limits"]["core"]
    if core["reset"] <= time.time() or core["remaining"] <= policy["minimum_remaining"]["core"] + 1:
        return ""
    try:
        raw = subprocess.check_output(
            [pi._gh_executable(), "api", f"repos/{repo}/hooks/{hook}/deliveries?per_page=1",
             "--jq", ".[0].guid"], timeout=12, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL).strip()
        if re.fullmatch(rb"[0-9a-fA-F-]{36}", raw):
            return hashlib.sha256(raw).hexdigest()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def reserve(key, profile):
    path = pi.DB_DIR / "pool-observer.json"
    if not path.is_file():
        return None
    from .pool_worker import Client
    settings = json.loads(path.read_bytes())
    if settings.get("profile") != key or settings.get("enabled") is not True:
        return None
    config = json.loads((path.parent / "pool-node.json").read_bytes())
    if config["repository"] != profile["repository"].lower():
        return None
    client = Client(config)
    reply = client.call("observe")
    if "ticket" not in reply:
        return min(120, max(5, int(reply["wait"])))
    ticket = reply["ticket"]
    mark = "" if reply.get("events") else delivery(profile, settings.get("hook_id"))
    if mark and mark == reply.get("delivery") and 0 <= reply["age"] < 240:
        result = client.call("release", ticket=ticket, unchanged=True)
        return min(120, max(5, int(result["wait"])))
    return client, ticket, mark, pi._profile_fingerprint(profile)


def finish(key, claim, successful):
    client, ticket, mark, fingerprint = claim
    row = pi.db.latest_pipeline_snapshot(key, fingerprint, allow_legacy=False) if successful else None
    if row and row["repository"].lower() == client.config["repository"]:
        captured = int(pi._parse_time(row["captured_at"]).timestamp())
        queues = {k: v["backlog"] for k, v in row["payload"]["queues"].items()}
        if 0 <= time.time() - captured < 300:
            client.call("publish", ticket=ticket, captured=captured, queues=queues, delivery=mark)
            return
    client.call("release", ticket=ticket)


def sample(series, due, active):
    claims, delays = {}, {}
    for key in due:
        try:
            claim = reserve(key, active[key])
            if isinstance(claim, int):
                delays[key] = claim
            elif claim:
                claims[key] = claim
        except Exception as exc:
            logging.getLogger(__name__).warning("Observer unavailable, using local sampler (%s)", type(exc).__name__)
    local = set(due) - set(delays)
    outcomes = {}
    try:
        if local:
            outcomes = pi.sample_active_profiles(series, profile_ids=local)
    finally:
        for key, claim in claims.items():
            try:
                finish(key, claim, outcomes.get(key, "").startswith("ok"))
            except Exception as exc:
                logging.getLogger(__name__).warning("Observation not published (%s)", type(exc).__name__)
    return outcomes, delays
