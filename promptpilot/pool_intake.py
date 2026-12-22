"""Local intake diagnostics. The pool only receives bounded numbers and reason codes."""
from collections import Counter
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
import time


def reason(messages):
    flags = 0
    for msg in messages:
        flags |= next((bit for text, bit in (("форк", 1), ("Docker", 2), ("Git tree", 4),
                      ("Go ", 8), ("darwin/", 16), ("linux/", 32), ("handoff", 64),
                      ("separate FIX", 64), ("another FIX", 64), ("прав", 128)) if text in msg), 256)
    return flags


def preview(profile, state, priorities=None, *, details=False):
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
        passes = {}
        for case in ("current", "at_limit"):
            data = deepcopy(state)
            if case == "at_limit":
                data["diagnostics"][policy["active_fields"][0]] = [
                    {"number": -(i+1), "head": "a"*40} for i in range(policy["max_active"])]
            decision = pi._backpressure_gate(config, data, queue_id=stage) or {}
            allowed = set(decision.get("allowed_numbers", []))
            rows = [x for x in candidates if not decision or x["number"] in allowed]
            passes[case] = {x["number"] for x in rows}
            scenarios[case] = {"action": decision.get("action", "pass"),
                               "eligible": len(rows), "first": [x["number"] for x in rows[:10]],
                               "blocked_environment": decision.get("environment_waits", {})}
            if decision.get("action") == "defer":
                scenarios[case]["reason"] = decision["reason"]
        result[stage] = {"total": len(candidates), "pool_floor_exact_fix": pool_floor,
                         "local_budget": costs, **scenarios}
        if details:
            blocked = scenarios["current"]["blocked_environment"]
            count = len({x["number"] for key in policy["active_fields"] for x in diagnostics[key]
                         if x.get("head")})
            result[stage]["active"] = count
            result[stage]["limit"] = policy["max_active"]
            result[stage]["items"] = [
                [x["number"] if x.get("head") else -x["number"], x.get("priority", 3),
                 int(x["number"] in passes["current"]) + 2*int(x["number"] in passes["at_limit"]),
                 reason(blocked.get(x["number"], []))] for x in candidates]
    return result


def snapshot(profile, db_path, key="onebase"):
    from . import pipeline_insights as pi
    with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        cache_key = "pipeline_insights_cache:v1:" + key + ":" + pi._profile_fingerprint(profile)
        row = conn.execute("SELECT value FROM settings WHERE key=?", (cache_key,)).fetchone()
        if not row:
            return None
        raw = json.loads(row[0])
        if raw["repository"] != profile["repository"] or time.time()-raw["generated_at"] > 86400:
            return None
        jobs = {}
        for stage in ("plan", "fix"):
            series = conn.execute("""SELECT id,priority,prompt,paused FROM task_series
                WHERE title=? AND ended_at IS NULL""", ("OneBase - "+stage.upper(),)).fetchall()
            if len(series) != 1:
                continue
            sid, priority, prompt, paused = series[0]
            task = conn.execute("""SELECT prompt FROM tasks WHERE series_id=? AND status='pending'
                                ORDER BY id LIMIT 1""", (sid,)).fetchone()
            prompts = [prompt] + ([task[0]] if task else [])
            conflict = any("Do not start ordinary new issues" in text for text in prompts)
            last = conn.execute("""SELECT result FROM tasks WHERE series_id=? AND status='completed'
                                 ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
            auth = last and "gh auth status" in (last[0] or "") and "НЕ СМОГ" in (last[0] or "")
            jobs[stage] = (priority, int(paused) + 2*int(conflict) + 4*int(bool(auth)))
    state = raw["result"]
    report = preview(profile, state, {k: v[0] for k, v in jobs.items()}, details=True)
    diag = state["diagnostics"]
    core = (state.get("github_rate_limit") or {}).get("core") or {}
    out = dict(captured=int(raw["generated_at"]), remaining=core.get("remaining", -1),
               reset=core.get("reset", 0), stages={})
    for stage in ("plan", "fix"):
        if stage not in report or stage not in jobs:
            continue
        r = report[stage]
        flags = jobs[stage][1]
        if stage == "fix" and report["handoff_wait"]:
            flags |= 8
        cost = r["local_budget"]
        def floor(route):
            return cost.get(route, {}).get("required", {}).get("core", 0)
        out["stages"][stage] = dict(items=r["items"], active=r["active"], limit=r["limit"],
                                    pool=r["pool_floor_exact_fix"].get("core", 0),
                                    local=floor("tool_preflight") or floor("skill"),
                                    full=floor("skill"), flags=flags)
    for stage, key in (("ship", "reviewed_waiting_ship"), ("human", "human_waiting"),
                       ("review", "review_backlog"), ("merge", "merge_candidates")):
        out["stages"][stage] = dict(items=[[x["number"], x.get("priority", 3), 0, 0]
                                           for x in diag.get(key, [])])
    return out


def publish(client):
    from . import pipeline_insights as pi
    profile = pi._profiles().get("onebase")
    if not profile or profile["repository"].lower() != client.config["repository"]:
        return
    report = snapshot(profile, pi.db.DB_PATH)
    if report:
        client.call("intake", report=report)


def validate(report, now):
    """Reject free-form text, nested extras and invalid timestamps at the trust boundary."""
    if not isinstance(report, dict) or set(report) != {"captured", "remaining", "reset", "stages"}:
        raise ValueError("invalid intake")
    if not all(type(report[k]) is int for k in ("captured", "remaining", "reset")) or not (
            now-86400 <= report["captured"] <= now+60 and -1 <= report["remaining"] <= 10**7
            and 0 <= report["reset"] <= now+86400):
        raise ValueError("invalid intake measurement")
    if not isinstance(report["stages"], dict):
        raise ValueError("invalid stages")
    for k, block in report["stages"].items():
        fields = {"active", "limit", "flags", "pool", "local", "full"} if k in ("fix", "plan") else set()
        if (k not in ("fix", "plan", "ship", "human", "review", "merge") or not isinstance(block, dict)
                or set(block) != fields | {"items"} or not isinstance(block["items"], list)
                or not all(type(block[f]) is int and 0 <= block[f] <= 10**7 for f in fields)):
            raise ValueError("invalid stage")
        for row in block["items"]:
            if (not isinstance(row, list) or len(row) != 4 or not all(type(v) is int for v in row)
                    or not 0 < abs(row[0]) < 10**9 or not 0 <= row[1] <= 3
                    or not 0 <= row[2] <= 3 or not 0 <= row[3] <= 511):
                raise ValueError("invalid intake item")
