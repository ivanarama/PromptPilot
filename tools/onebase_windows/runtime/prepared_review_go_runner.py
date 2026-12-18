"""Execute the Go checker in a local Windows sandbox without a model."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
WORKTREES = ROOT / "worktrees"
CACHE = ROOT / "data" / "review-go-cache"


def main():
    codex, directory, executable, *args = sys.argv[1:]
    checkout = Path(directory).resolve(strict=True)
    if Path.cwd().resolve() != checkout or not checkout.is_relative_to(WORKTREES):
        raise SystemExit("Review checkout is outside the dedicated worktree directory")
    if executable != "go" or not args or args[0] not in {"version", "list", "build", "test", "vet", "run"}:
        raise SystemExit("Expected a Go preparation command")
    if args[0] == "run" and args != ["run", "./cmd/onebase", "check", "--project", "examples/trade"]:
        raise SystemExit("Unexpected OneBase validation command")
    go = shutil.which(executable)
    if not go:
        raise SystemExit("Go is unavailable")
    cache_path = json.dumps(CACHE.resolve(strict=True).as_posix())
    profile = ('permissions.pp-review={extends=":workspace", '
               f'workspace_roots={{{cache_path}=true}}, network={{enabled=false}}}}')
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR",
                                  "OPENAI_API_KEY", "SSH_AUTH_SOCK", "PP_PIPELINE_LEASE_KEY_FILE"}
           and not key.upper().startswith("GIT_CONFIG_")}
    env["GOCACHE"] = str(CACHE)
    env["GOPROXY"] = "off"
    command = [codex, "sandbox", "-C", str(checkout), "--permission-profile", "pp-review",
               "-c", profile, "--", go, *args]
    return subprocess.call(command, cwd=checkout, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
