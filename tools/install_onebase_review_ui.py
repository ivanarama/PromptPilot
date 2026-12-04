"""Bind the qualified Go-selecting UI launcher to future OneBase REVIEW tasks."""

import argparse
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3

_INSTALLER = runpy.run_path(str(Path(__file__).resolve().with_name("install_onebase_merge_checks.py")))
ANCHOR_PREFIX = _INSTALLER["ANCHOR_PREFIX"]
ANCHOR_SHA = _INSTALLER["ANCHOR_SHA"]
bind = _INSTALLER["bind"]
qualify = _INSTALLER["qualify"]
sha = _INSTALLER["sha"]


SERIES = 3
TITLE = "OneBase - REVIEW - независимая проверка"
MARKER = "[OneBase REVIEW UI toolchain v1]"


def note(path, digest):
    return (
        f"{MARKER} For the ordinary full internal/ui package check, invoke the operator-pinned Python "
        f"with -IB and {path} (SHA256 {digest}). Use this launcher instead of invoking any earlier "
        "ui_groups.py directly in REVIEW. Supply the same tree, Node version, external artifacts "
        "directory, and all lane flags required by the qualified UI runner. The launcher selects Go "
        "from the exact candidate tree's .go-version and may receive --expect-go only if it agrees. "
        "For other local Go checks, select the version from the same .go-version and verify "
        "go env GOVERSION first. Keep any explicit owner-scoped acceptance instructions."
    )


def transform(prompt, binding, remove=False):
    anchors = [line for line in prompt.splitlines() if line.startswith(ANCHOR_PREFIX)]
    if len(anchors) != 1 or sha(anchors[0].encode()) != ANCHOR_SHA:
        raise ValueError("unrecognized qualified UI runner binding")
    anchor = anchors[0]
    installed = anchor + "\n\n" + binding
    if MARKER in prompt:
        if prompt.count(MARKER) != 1 or binding not in prompt.splitlines() or installed not in prompt:
            raise ValueError("existing REVIEW UI toolchain binding differs")
        return prompt.replace(installed, anchor, 1) if remove else prompt
    return prompt if remove else prompt.replace(anchor, installed, 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "apply", "verify", "rollback"))
    parser.add_argument("release_script", type=Path)
    parser.add_argument("sha256")
    args = parser.parse_args()
    if os.environ.get("PP_TASK_ID"):
        parser.error("run from the release operator session")
    if not re.fullmatch(r"[0-9a-f]{64}", args.sha256):
        parser.error("expected a full SHA-256")
    home = Path.home().resolve()
    path = home / "PromptPilotBuild" / ("onebase-review-ui-" + args.sha256[:16]) / "onebase_review_ui.py"
    available = qualify(path, args.release_script, args.sha256, args.action == "apply")
    if args.action == "verify" and not available:
        raise ValueError("installed launcher missing")
    mode = "rw" if args.action in {"apply", "rollback"} else "ro"
    database = (home / ".promptpilot/promptpilot.db").as_uri() + "?mode=" + mode
    with sqlite3.connect(database, uri=True, timeout=15) as db:
        result = bind(db, home / "Projects/onebase-automation/review", note(path, args.sha256), args.action,
                      series=SERIES, title=TITLE, transform_prompt=transform)
    print(json.dumps({**result, "launcher": str(path), "sha256": args.sha256}, sort_keys=True))


if __name__ == "__main__":
    main()
