"""Repository discovery hints only. No GitHub requests or Native admission writes."""
import json
import os
from pathlib import Path
import time


def entries(queues):
    result = {}
    for stage, queue in queues.items():
        ids = {}
        for item in queue["items"]:
            n, kind = item["number"], item["kind"]
            if type(n) is not int or not 0 < n < 10**9 or kind not in ("issue", "pr"):
                raise ValueError("bad catalog entry")
            ids.setdefault(n, n if kind == "pr" else -n)
            if len(ids) == 150:
                break
        result[stage] = list(ids.values())
    return result


def sync(client):
    from . import pipeline_insights as pi
    root = Path(pi.DB_DIR)
    config = root / "pool-observer.json"
    if not config.is_file():
        return
    settings = json.loads(config.read_bytes())
    if settings.get("enabled") is not True:
        return
    key = settings["profile"]
    profile = pi._profiles()[key]
    repo = client.config["repository"]
    if profile["repository"].lower() != repo:
        return
    row = pi.db.latest_pipeline_snapshot(key, pi._profile_fingerprint(profile), allow_legacy=False)
    outgoing = {}
    if row and row["repository"].lower() == repo:
        captured = int(pi._parse_time(row["captured_at"]).timestamp())
        if 0 <= time.time()-captured < 280:
            outgoing = dict(captured=captured, entries=entries(row["payload"]["queues"]))
    result = client.call("catalog", **outgoing)["catalog"]
    if result and result["repo"] != repo:
        raise ValueError("catalog repository mismatch")
    dest = root / "pool-catalog.json"
    raw = json.dumps(result, sort_keys=True).encode()
    if not dest.exists() or dest.read_bytes() != raw:
        temp = dest.with_suffix(f".{os.getpid()}.tmp")
        temp.write_bytes(raw)
        os.replace(temp, dest)
    return result


if __name__ == "__main__":
    from .pool_worker import Client
    result = sync(Client.local())
    if result:
        print(result["producer"], result["captured"], {k: len(v) for k, v in result["entries"].items()})
    else:
        print("No recent queue data")
