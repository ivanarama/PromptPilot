"""Probe SQLite and Git using the OneBase maintenance worker's Windows account."""
import os
import subprocess
import sys
import uuid
from pathlib import Path

from launch_codex import (
    CHECKOUT,
    FULL_ACCESS_SERIES,
    ROOT,
    WORKTREES,
    check_database,
    worker_env,
)
from launch_codex import EXECUTOR_CHECKOUT as REPO

ORIGIN = "https://github.com/ivanarama/onebase.git"
CONFIG = ROOT / "data/onebase-merge-pipelinectl.json"


def git(*args):
    return subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-c", "core.hooksPath=NUL",
         "-C", str(REPO), *args], check=True, capture_output=True, text=True,
        timeout=65, stdin=subprocess.DEVNULL).stdout.strip()


def check(stage):
    check_database()
    from promptpilot import project_pipeline as pp
    if REPO.resolve() != WORKTREES.resolve() / REPO.name or REPO.is_junction():
        raise RuntimeError("unexpected checkout path")
    if not REPO.exists():
        REPO.mkdir()
        git("init", "--quiet", "-b", "main")
        git("remote", "add", "origin", ORIGIN)
        git("fetch", "--no-tags", str(CHECKOUT), "refs/heads/main:refs/remotes/origin/main")
    meta = REPO / ".git"
    if (not meta.is_dir() or meta.is_junction() or meta.is_symlink()
            or Path(git("rev-parse", "--absolute-git-dir")).resolve() != meta.resolve()
            or git("remote", "get-url", "origin") != ORIGIN
            or git("remote", "get-url", "--push", "origin") != ORIGIN):
        raise RuntimeError("unexpected Git directory or remote")
    config = pp.load_config(str(CONFIG))
    if (config["repository"] != "ivanarama/onebase" or config["base_branch"] != "main"
            or not config.get("sync_base_before_health")):
        raise RuntimeError("unexpected health configuration")
    pp.sync_base_before_health(config, working_dir=str(REPO))
    # Successful fetch alone does not prove refs, worktrees and index are writable.
    for directory in (REPO, meta, meta / "refs/heads", meta / "objects"):
        path = directory / ("pp-probe-" + uuid.uuid4().hex)
        with path.open("xb"):
            pass
        path.unlink()
    with (meta / "FETCH_HEAD").open("r+b"):
        pass
    if stage in ("merge", "review"):
        # The scheduled native election will fast-forward a clean, lagging
        # shared checkout. Only the later signed fallback requires equality.
        def shared(*args):
            return git("-C", str(CHECKOUT), "--no-optional-locks", *args)
        if (shared("branch", "--show-current") != "main"
                or shared("status", "--porcelain", "--untracked-files=no")
                or shared("remote", "get-url", "origin") != ORIGIN
                or shared("ls-remote", "--exit-code", "--refs", "origin", "refs/heads/main")
                != git("rev-parse", "HEAD") + "\trefs/heads/main"):
            raise RuntimeError("cannot verify the election checkout or remote")
        if stage == "review":
            shared_meta = CHECKOUT / ".git"
            if (not shared_meta.is_dir() or shared_meta.is_symlink() or shared_meta.is_junction()
                    or Path(shared("rev-parse", "--absolute-git-dir")).resolve() != shared_meta.resolve()):
                raise RuntimeError("unexpected shared Git metadata directory")
            # A fresh clone may not have fetched since it was created.
            with (shared_meta / "FETCH_HEAD").open("a+b"):
                pass
    print("OK", stage, git("rev-parse", "HEAD"))


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in FULL_ACCESS_SERIES.values():
        return 2
    if os.environ.get("PP_ONEBASE_FULL_ACCESS") != "1":
        return 3
    env = worker_env()
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
               PYTHONPATH=str(ROOT / "source"))
    command = [str(ROOT / "native-runtime/Scripts/python.exe"),
               str(ROOT / "executor_check.py"), "--inside", sys.argv[1]]
    return subprocess.run(command, env=env, cwd=CHECKOUT, stdin=subprocess.DEVNULL,
                          timeout=145, check=False).returncode


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--inside" and sys.argv[2] in FULL_ACCESS_SERIES.values():
        check(sys.argv[2])
    else:
        raise SystemExit(main())
