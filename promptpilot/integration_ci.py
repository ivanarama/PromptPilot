"""Cheap scheduling hint only. Never grant approval or change merge eligibility."""
import re


def wait_for_ci(gh, config, owner):
    repo = config["repository"]
    number, head = owner["number"], owner["head"]
    required = set(config["required_checks"])
    if not required or not re.fullmatch("[a-f0-9]{40}", head):
        return ""
    status = gh.json("pr", "view", str(number), "--repo", repo, "--json",
                     "headRefOid,isCrossRepository,state,statusCheckRollup")
    if status["headRefOid"] != head or status["state"] != "OPEN":
        return "integration target changed, refresh required"
    blocked = []
    for check in status.get("statusCheckRollup") or []:
        name = check.get("name") or check.get("context")
        state = check.get("conclusion") or check.get("state") or check.get("status")
        if name in required and state in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED",
                                           "IN_PROGRESS", "PENDING", "QUEUED", "WAITING"):
            blocked.append((name, state, check))
    if not blocked:
        return ""
    reason = "integration CI: " + ", ".join(n + " " + s for n,s,_ in blocked)
    if (len(blocked) != 1 or blocked[0][:2] != ("test-windows", "FAILURE")
            or status.get("isCrossRepository") is not False
            or config.get("retry_windows_once") is not True):
        return reason
    url = blocked[0][2].get("detailsUrl") or ""
    match = re.fullmatch(r"https://github\.com/" + re.escape(repo) +
                         r"/actions/runs/([0-9]+)/job/([0-9]+)", url)
    if not match:
        return reason
    run_id, job_id = match.groups()
    prefix = f"repos/{repo}/actions"
    run = gh.json("api", f"{prefix}/runs/{run_id}")
    if (run.get("run_attempt") != 1 or run.get("head_sha") != head
            or run.get("event") != "pull_request" or run.get("status") != "completed"
            or run.get("conclusion") != "failure" or run.get("head_repository", {}).get("full_name") != repo):
        return reason
    job = gh.json("api", f"{prefix}/jobs/{job_id}")
    if (job.get("name") == "test-windows" and job.get("run_id") == int(run_id)
            and job.get("head_sha") == head and job.get("conclusion") == "failure"
            and job.get("run_attempt") == 1):
        gh.run("api", "--method", "POST", f"{prefix}/jobs/{job_id}/rerun")
        return "test-windows retry requested"
    return reason
