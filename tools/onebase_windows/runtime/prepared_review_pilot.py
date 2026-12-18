"""Keep the first local rollout scoped to preselected ordinary documentation PRs."""

import json
import os
from pathlib import Path
import subprocess
import sys

from promptpilot.review_context import next_journal, plan_for


def waiting_for_context(report_root, number, head):
    directory = report_root / str(number) / head
    plan = plan_for(report_root.parents[2], {"repository": "ivanarama/onebase",
                                            "number": int(number), "head": head})
    if plan:
        return next_journal(directory, plan[2]) is None
    for path in directory.glob("report-*.json"):
        try:
            report = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(report, dict) and isinstance(report.get("human"), str) and report["human"].strip():
            return True
    return False


def main():
    args = sys.argv[1:]
    pipeline = [sys.executable, "-m", "promptpilot.project_pipeline", *args]
    if args[-2:] != ["next", "review"]:
        return subprocess.call(pipeline)

    scope = json.loads(Path(__file__).with_name("prepared_review_pilot_scope.json").read_text(encoding="utf-8"))
    env = os.environ.copy()
    exclusions = set(json.loads(env.get("PP_PIPELINE_EXCLUDED_NUMBERS", "[]")))
    reports = Path(env["PP_DATA_DIR"]).resolve() / "prepared-reviews" / "ivanarama" / "onebase"
    awaiting = {int(number) for number, head in scope["allowed"].items()
                if waiting_for_context(reports, number, head)}
    env["PP_PIPELINE_EXCLUDED_NUMBERS"] = json.dumps(sorted(exclusions | set(scope["excluded"]) | awaiting))
    result = subprocess.run(pipeline, env=env, stdout=subprocess.PIPE, check=False)
    if result.returncode:
        return result.returncode
    decision = json.loads(result.stdout)
    target = decision.get("target") or {}
    if decision.get("action") == "audit":
        number, head = target.get("number"), target.get("head")
        if not head or scope["allowed"].get(str(number)) != head:
            decision = {"action": "wait", "reason": "Экономный пилот REVIEW ограничен выбранными HEAD документации"}
        elif waiting_for_context(reports, number, head):
            decision = {"action": "wait", "reason": f"Для PR #{number} уже сохранён запрос контекста по этому HEAD"}
    sys.stdout.buffer.write(json.dumps(decision, ensure_ascii=False).encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
