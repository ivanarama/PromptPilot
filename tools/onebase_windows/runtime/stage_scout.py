"""Read-only, explicitly enabled selection of context for the current stage."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import mkdtemp

from promptpilot import pipeline_execution_profiles as profiles
import bounded_codex

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / "delegations"


def client():
    path = Path((ROOT / "data/codex-path.txt").read_text(encoding="utf-8-sig").strip())
    if not path.is_absolute() or path.name.lower() != "codex.exe" or not path.is_file():
        raise ValueError("Install a native Codex client")
    return path


def reserve(stage, route, kind):
    task_id = int(os.environ["PP_TASK_ID"])
    start = datetime.fromisoformat(os.environ["PP_TASK_STARTED_AT"])
    with profiles.db._connect() as conn:
        task = profiles.db.get_task(task_id, conn=conn)
        project = profiles._project("onebase")
        queues = profiles._queues(conn, project)
        state = profiles._state(conn, "onebase")
        if (task is None or task.status != "running" or task.started_at != start
                or not any(s["id"] == task.series_id for s in queues[stage]["series"])
                or route != profiles._fix_route(project, state, state["active"])):
            raise ValueError("Profile or task changed")
    locks = DATA / ".attempts"
    locks.mkdir(exist_ok=True, parents=True)
    (locks / f"{task_id}-{int(start.timestamp()*1000000)}-{kind}").touch(exist_ok=False)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage")
    cli.add_argument("issue", type=int, nargs="?")
    cli.add_argument("input", type=Path, nargs="?")
    cli.add_argument("--policy", action="store_true")
    args = cli.parse_args()
    route = profiles.active_fix_route("onebase")
    enabled = args.stage in route.get("scouts", [])
    if args.policy:
        print(json.dumps({"enabled": enabled, "model": bounded_codex.LUNA}))
        return
    if not enabled or not args.issue or args.issue < 1 or not args.input:
        cli.error("Luna is disabled or no issue/context supplied")
    data = json.loads(args.input.read_text(encoding="utf-8-sig"))
    if (not isinstance(data, dict) or set(data) != {"question", "excerpts"} or
            not all(isinstance(v, str) and v.strip() for v in data.values())):
        cli.error("Use two public text fields, question and excerpts")
    reserve(args.stage, route, "scout")
    folder = Path(mkdtemp(prefix=f"{args.issue}-scout-", dir=DATA))
    receipt = dict(issue=args.issue, at=datetime.now(timezone.utc).isoformat(), mode="scout",
                   stage=args.stage.upper(), model=bounded_codex.LUNA, decision="fallback")
    try:
        advice = bounded_codex.suggest(client(), bounded_codex.LUNA, data, folder, receipt, scout=True)
        receipt["decision"] = "advice"
        print(json.dumps({"untrusted_excerpts_summary": advice}, ensure_ascii=False))
    finally:
        (folder / "receipt.json").write_bytes(json.dumps(receipt).encode())


if __name__ == "__main__":
    main()
