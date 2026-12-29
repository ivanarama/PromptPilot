import json, os, sqlite3, subprocess, time, urllib.request
from pathlib import Path

base = Path(os.environ.get("PP_MONITOR_DIR", Path.home() / ".promptpilot-pool"))
path = base / "monitor.json"
now = int(time.time())
repo = os.environ.get("PP_MONITOR_REPO", "ivanarama/onebase")
old = json.loads(path.read_text()) if path.exists() else {}
out = {"checked": now, "alerts": [], "actions": [], "restarts": old.get("restarts", {})}
workers = {"pc-main", "pc-mac", "pc-notebook"}


def service(name, action):
    return subprocess.run(
        ["systemctl", "--user", action, "promptpilot-" + name + ".service"],
        capture_output=True,
        text=True,
        timeout=25,
    ).stdout.strip()


def recover(name):
    if now - out["restarts"].get(name, 0) < 1800:
        return
    with sqlite3.connect(
        (base / "pool.sqlite").as_uri() + "?mode=ro", uri=True, timeout=3
    ) as db:
        if db.execute("SELECT 1 FROM runs WHERE finished IS NULL LIMIT 1").fetchone():
            return
    if service(name, "is-active") != "failed":
        return
    out["restarts"][name] = now
    service(name, "start")
    out["actions"].append(name + " start: " + service(name, "is-active"))


def check_dispatch():
    policy = base / "delivery-policy.json"
    if not policy.is_file() or repo != "ivanarama/onebase":
        return
    try:
        timer = "promptpilot-dispatch.timer"
        def unit(action):
            return subprocess.run(
                ["systemctl", "--user", action, timer], capture_output=True,
                text=True, timeout=8,
            ).stdout.strip()
        state = unit("is-active")
        if (state == "failed" and unit("is-enabled") == "enabled"
                and now - out["restarts"].get("dispatch.timer", 0) >= 1800):
            out["restarts"]["dispatch.timer"] = now
            unit("start")
            state = unit("is-active")
            out["actions"].append("dispatch timer start: " + state)
        if state != "active":
            out["alerts"].append("dispatch timer " + (state or "unknown"))
        status = json.loads((base / "dispatch.json").read_bytes())
        if status["repo"] != repo or not 0 <= now-status["at"] <= 360:
            out["alerts"].append("external queue status stale")
            return
        errors = [key for key in ("errors", "review_error", "precheck_error") if status.get(key)]
        out["dispatch"] = dict(at=status["at"], open=len(status["open"]), errors=errors)
        if errors:
            out["alerts"].append("dispatch error " + ", ".join(errors))
    except (OSError, TypeError, ValueError, KeyError, subprocess.TimeoutExpired):
        out["alerts"].append("external queue status unavailable")


try:
    check_dispatch()
    for name in ["coordinator", "github"]:
        if service(name, "is-active") == "failed":
            recover(name)
        if service(name, "is-active") != "active":
            out["alerts"].append(name + " unavailable")
    req = urllib.request.Request(
        "http://127.0.0.1:8741/v1/status",
        b"{}",
        headers={"Authorization": "Bearer " + (base / "admin.key").read_text().strip()},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        v = json.load(resp)
    if not v.get("github"):
        out["alerts"].append("GitHub snapshot unavailable")
    runs = [r for r in v["runs"] if r["repo"] == repo]
    live = [r for r in runs if not r["finished"]]
    out["running"] = [[r["node"], r["stage"], r["number"]] for r in live]
    out["isolated"] = [
        r["number"] for r in v.get("fix_cooldowns", []) if r["repo"] == repo
    ]
    for r in live:
        if now - r["seen"] > v["stale"]:
            out["alerts"].append("stale lease " + str(r["id"]))
    for node in v["nodes"]:
        if (
            node["repo"] != repo
            or node["central_paused"]
            or node["name"] not in workers
            or node.get("outside") or node["state"] == "paused"
        ):
            continue
        if now - node["seen"] > 300:
            out["alerts"].append(node["name"] + " offline")
        elif node["fleet"].get("disk_mib", 99999) < 5120:
            out["alerts"].append(node["name"] + " low disk")
    missing = {}
    enabled = {q["stage"] for q in v["queue"] if q["repo"] == repo and q["enabled"]}
    for node in v["nodes"]:
        name = node["name"]
        if (
            node["repo"] != repo
            or name not in workers
            or node.get("outside")
            or node["central_paused"]
            or node["state"] != "online"
            or now - node["seen"] > v["stale"]
            or node["fleet"].get("scheduled")
        ):
            continue
        active = {r["stage"] for r in live if r["node"] == name}
        known = (
            active
            | set((node.get("available") or "").split(","))
            | set(node["fleet"].get("schedule", {}))
        )
        for stage in enabled.intersection(node["stages"].split(",")) - known:
            key = name + "/" + stage
            missing[key] = old.get("missing", {}).get(key, now)
            if now - missing[key] >= 600:
                out["alerts"].append(
                    key + " enabled but not offered for 10+ min; check local pause"
                )
    out["missing"] = missing
    out["last_completed"] = {
        stage: next(
            (
                r["finished"]
                for r in runs
                if r["stage"] == stage and r["status"] == "completed"
            ),
            None,
        )
        for stage in sorted(enabled)
    }
    flow = next((x for x in v.get("throughput", []) if x["repo"] == repo), None)
    if flow:
        out["throughput"] = flow
        external = flow.get("external")
        if external and out.get("dispatch") and external["slots"] < 3:
            out["alerts"].append("external FIX reserve below 3")
        out["routing"] = v.get("routing", {}).get(repo, {})
        since = old.get("ready_since", {})
        out["ready_since"] = {str(n): since.get(str(n), now) for n in flow["ready"]}
        for n, started in out["ready_since"].items():
            if now - started >= 3600:
                out["alerts"].append("MERGE #" + n + " ready for over an hour")
        if flow["merged"] == 0 and flow["counts"].get("total", 0) > 0:
            out["alerts"].append("No main merges for 24h")
        if flow["idle"]["6"] >= 50 and flow["ready"] and not live:
            out["alerts"].append("High idle time with merge candidates")
        for stage in enabled:
            recent = [r for r in runs if r["stage"] == stage and r["finished"] and now-r["finished"] < 3600][:3]
            if len(recent) == 3 and all(
                    r["status"] == "failed" or r.get("result") in ("НЕ СМОГ", "НУЖЕН ЧЕЛОВЕК")
                    for r in recent):
                out["alerts"].append(stage.upper() + " failed or blocked 3 times within 1h")
        if flow["counts"].get("budget", 0) * 4 >= max(
            20, flow["counts"].get("total", 0)
        ):
            out["alerts"].append("GitHub budget defers at least 25% of attempts")
        trend = old.get("trend", [])
        if not trend or now - trend[-1][0] >= 1800:
            trend.append(
                [
                    now,
                    flow["merged"],
                    flow["idle"]["6"],
                    flow["counts"].get("budget", 0),
                ]
            )
        out["trend"] = trend[-336:]
    if (
        not live
        and runs
        and now - max(r["started"] for r in runs) > 3600
        and any(q["repo"] == repo and q["enabled"] and q["queued"] for q in v["queue"])
    ):
        out["alerts"].append("queued without progress for an hour")
except Exception as e:
    out["alerts"].append(type(e).__name__)
tmp = path.with_suffix(".tmp")
tmp.write_text(json.dumps(out))
tmp.replace(path)
print(json.dumps(out))
