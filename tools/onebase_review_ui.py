"""Run the qualified OneBase UI suite with Go selected from its exact Git tree."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys


RUNNER = Path.home() / "PromptPilotBuild/onebase-ui-groups-20261123-v3/ui_groups.py"
RUNNER_SHA = "a93fd5ced955a0e6ebd1a39730d4efe71106d34ff4f151a5cd82ae798c286b83"


def parse_version(raw):
    if not re.fullmatch(rb"[1-9][0-9]*\.[0-9]+\.[0-9]+\r?\n?", raw):
        raise ValueError(".go-version must contain one Go release version")
    return "go" + raw.decode("ascii").strip()


def run(argv, *, runner=RUNNER):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--expect-tree", required=True)
    parser.add_argument("--expect-go")
    args, remaining = parser.parse_known_args(argv)
    if not re.fullmatch("[0-9a-f]{40}", args.expect_tree):
        raise ValueError("--expect-tree must be an exact Git tree SHA")
    root = Path.cwd()
    git = ["git", "--no-replace-objects"]
    entry = subprocess.check_output([*git, "ls-tree", args.expect_tree, "--", ".go-version"], timeout=15)
    if not re.fullmatch(rb"100644 blob [0-9a-f]{40}\t\.go-version\n", entry):
        raise ValueError("expected a regular .go-version in the candidate tree")
    version = parse_version(subprocess.check_output(
        [*git, "show", args.expect_tree + ":.go-version"], timeout=15,
    ))
    file = root / ".go-version"
    if file.is_symlink() or parse_version(file.read_bytes()) != version:
        raise ValueError("checkout .go-version differs from the candidate tree")
    if args.expect_go is not None and args.expect_go != version:
        raise ValueError("--expect-go differs from the candidate .go-version")
    if runner.is_symlink() or hashlib.sha256(runner.read_bytes()).hexdigest() != RUNNER_SHA:
        raise ValueError("qualified UI runner differs from its release pin")

    env = {**os.environ, "GOTOOLCHAIN": version}
    actual = subprocess.check_output(["go", "env", "GOVERSION"], env=env, timeout=90).strip()
    if actual != version.encode("ascii"):
        raise ValueError(f"Go did not select {version}")
    print(f"ONEBASE_UI_GO {version}", flush=True)
    return subprocess.call([
        sys.executable, "-IB", str(runner), "--expect-tree", args.expect_tree,
        "--expect-go", version, *remaining,
    ], env=env)


if __name__ == "__main__":
    try:
        sys.exit(run(sys.argv[1:]))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        sys.exit(f"OneBase UI preflight: {exc}")
