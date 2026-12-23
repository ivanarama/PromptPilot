import json, os, sqlite3, subprocess, time, urllib.request
from pathlib import Path

base = Path(os.environ.get("PP_MONITOR_DIR", Path.home() / ".promptpilot-pool"))
path = base / "monitor.json"
now = int(time.time())
repo = os.environ.get("PP_MONITOR_REPO", "ivanarama/onebase")
old = json.loads(path.read_text()) if path.exists() else {}
out = {"checked": now, "alerts": [], "actions": [], "restarts": old.get("restarts", {})}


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


try:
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
            or node["name"] not in ("pc-mac", "pc-main")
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
            or name not in ("pc-main", "pc-mac")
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
        since = old.get("ready_since", {})
        out["ready_since"] = {str(n): since.get(str(n), now) for n in flow["ready"]}
        for n, started in out["ready_since"].items():
            if now - started >= 3600:
                out["alerts"].append("MERGE #" + n + " ready for over an hour")
        if flow["merged"] == 0 and flow["counts"].get("total", 0) > 0:
            out["alerts"].append("No main merges for 24h")
        if flow["idle"]["6"] >= 50 and flow["ready"]:
            out["alerts"].append("High idle time with merge candidates")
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
