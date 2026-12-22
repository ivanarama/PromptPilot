"""Offline OneBase intake preview. No election, lease, GitHub API or agent execution."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time


from promptpilot.pool_intake import preview


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="PromptPilot data directory")
    parser.add_argument("--profiles", type=Path, help="Optional trusted local profile for comparison")
    args = parser.parse_args()
    folder = args.data.resolve()
    os.environ["PP_DATA_DIR"] = str(folder)
    profile = json.loads((args.profiles or folder/"pipeline_profiles.json").read_bytes())["profiles"]["onebase"]
    uri = (folder/"promptpilot.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT captured_at,payload_json FROM pipeline_snapshots "
                         "WHERE profile_id='onebase' AND repository=? ORDER BY id DESC LIMIT 1",
                         (profile["repository"],)).fetchone()
        if not row:
            parser.error("No saved OneBase snapshot")
        key = "pipeline_insights_cache:v1:onebase:" + json.loads(row[1])["profile_hash"]
        cached = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if not cached:
            parser.error("No matching diagnostic cache")
        priorities = {}
        for stage in ("fix", "plan"):
            rows = db.execute("SELECT priority FROM task_series WHERE title=? AND ended_at IS NULL",
                              ("OneBase - " + stage.upper(),)).fetchall()
            if len(rows) == 1:
                priorities[stage] = rows[0][0]
        raw = json.loads(cached[0])
        if raw["repository"] != profile["repository"]:
            parser.error("Repository mismatch")
    from promptpilot.pipeline_insights import _profile_fingerprint
    print(json.dumps({"snapshot": row[0], "cache_age_seconds": int(time.time()-raw["generated_at"]),
                      "profile_changed": _profile_fingerprint(profile) != raw["profile_hash"],
                      "scope": "Snapshot only. Budget excludes live reservations, adaptive discounts, holds and ownership.",
                      **preview(profile, raw["result"], priorities)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
