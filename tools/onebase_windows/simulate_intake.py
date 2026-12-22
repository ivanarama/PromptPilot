"""Offline OneBase intake preview. No election, lease, GitHub API or agent execution."""
import argparse
from collections import Counter
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import time


def preview(profile, state, priorities=None):
    from promptpilot import fix_handoff, fix_source_wait, pipeline_insights as pi
    from promptpilot.pool_worker import current

    if current.get() is not None:
        raise RuntimeError("Run this preview outside an active pool task")
    diagnostics = state["diagnostics"]
    result = {"health": diagnostics["state"],
              "warnings": dict(Counter(row["code"] for row in diagnostics["findings"])),
              "waiting_ship": len(diagnostics["reviewed_waiting_ship"]),
              "human": len(diagnostics["human_waiting"]),
              "handoff_wait": fix_source_wait.unlisted_handoff_wait(diagnostics, [])}
    limits = state.get("github_rate_limit") or {}
    budget = pi._github_budget_policy(profile)
    for queue in profile["queues"]:
        stage = queue["id"]
        if stage not in ("fix", "plan"):
            continue
        costs = {}
        pool_floor = {}
        priority = (priorities or {}).get(stage)
        if budget and budget.get("costs") and priority:
            # Dedicated pool with exact FIX election; no concurrent tickets assumed.
            initial = budget["costs"]["tool_preflight"] if stage == "fix" else {
                k: max(row[k] for row in budget["costs"].values()) for k in budget["minimum_remaining"]}
            pool_floor = {k: initial[k]+v for k, v in budget["minimum_remaining"].items()}
            base = pi._with_shared_budget_floor(budget, {"onebase": profile})
            routes = ("skill",) if stage == "plan" else ("tool_preflight", "fallback_targeted", "skill")
            for route in routes:
                policy = pi._budget_policy_for_route(base, route)
                policy = pi._budget_policy_for_admission_priority(policy, priority)
                policy = pi._with_execution_snapshot_floor(policy)
                cost = policy["requested_cost"]
                needed = {k: cost[k]+v for k, v in policy["minimum_remaining"].items()}
                costs[route] = {"required": needed, "short_at_snapshot": {
                    k: v-limits[k]["remaining"] for k, v in needed.items()
                    if k in limits and v > limits[k]["remaining"]}}
        config = queue["dispatch_gate"]
        policy = config["backpressure"]
        candidates = diagnostics[policy["candidate_field"]]
        if stage == "fix":
            candidates = fix_handoff.ordered_health_candidates(diagnostics)
        scenarios = {}
        for case in ("current", "at_limit"):
            data = deepcopy(state)
            if case == "at_limit":
                data["diagnostics"][policy["active_fields"][0]] = [
                    {"number": -(i+1), "head": "a"*40} for i in range(policy["max_active"])]
            decision = pi._backpressure_gate(config, data, queue_id=stage) or {}
            allowed = set(decision.get("allowed_numbers", []))
            rows = [x for x in candidates if not decision or x["number"] in allowed]
            scenarios[case] = {"action": decision.get("action", "pass"),
                               "eligible": len(rows), "first": [x["number"] for x in rows[:10]],
                               "blocked_environment": decision.get("environment_waits", {})}
            if decision.get("action") == "defer":
                scenarios[case]["reason"] = decision["reason"]
        result[stage] = {"total": len(candidates), "pool_floor_exact_fix": pool_floor,
                         "local_budget": costs, **scenarios}
    return result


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
