import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CHECKOUT = ROOT / "onebase"
WORKTREES = ROOT / "worktrees"
EXECUTOR_CHECKOUT = WORKTREES / "agent-main"
REVIEWS = ROOT / "data" / "reviews"
DELEGATIONS = ROOT / "data" / "delegations"
BUILD_CACHE = ROOT / "build-cache"
PIPELINE_STATE = ROOT / "data" / "pipelinectl-state"
WRITABLE_ROOTS = (WORKTREES, REVIEWS, DELEGATIONS, BUILD_CACHE, PIPELINE_STATE)
FULL_ACCESS_SERIES = {3: "fix", 4: "review", 5: "merge"}
DATABASE = ROOT / "data" / "promptpilot.db"


def check_database():
    """Check the same SQLite transaction and directory access used by checkpoints."""
    import uuid
    if Path(os.environ.get("PP_DATA_DIR", DATABASE.parent)).resolve() != DATABASE.parent:
        raise RuntimeError("unexpected PromptPilot data directory")
    with closing(sqlite3.connect(DATABASE.as_uri() + "?mode=rw", uri=True, timeout=5)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()
            conn.execute("UPDATE settings SET value=value WHERE 0")
        finally:
            conn.rollback()
    probe = DATABASE.parent / ("pp-sqlite-probe-" + uuid.uuid4().hex)
    with probe.open("xb"):
        pass
    probe.unlink()


def full_access_stage():
    """Only the integration route invokes this launcher for the REVIEW series."""
    task_id = os.environ.get("PP_TASK_ID", "")
    if not task_id.isdecimal():
        return None
    with closing(sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        row = conn.execute(
            "SELECT series_id, started_at, working_dir, rights, prompt, provider FROM tasks "
            "WHERE id=? AND status='running'", (task_id,)
        ).fetchone()
    if not row or row[0] not in FULL_ACCESS_SERIES or row[3] not in (None, "", "full"):
        return None
    stage = FULL_ACCESS_SERIES[row[0]]
    expected_provider = "onebase-codex-review" if stage == "review" else "onebase-codex"
    if row[5] != expected_provider or os.environ.get("PP_PREPARED_REVIEW"):
        return None
    if (not row[1] or row[1] != os.environ.get("PP_TASK_STARTED_AT")
            or not row[2] or Path(row[2]).resolve() != CHECKOUT or Path.cwd() != CHECKOUT
            or row[4].splitlines()[0] != "OneBase - " + stage.upper()):
        raise RuntimeError("OneBase worker identity mismatch")
    return stage


def sandbox_args():
    roots = ", ".join(f"{json.dumps(path.as_posix())}=true"
                      for path in WRITABLE_ROOTS)
    leases = json.dumps((PIPELINE_STATE / "leases").as_posix())
    profile = (
        'permissions.pp-onebase={extends=":workspace", '
        f'workspace_roots={{{roots}}}, '
        f'filesystem={{{leases}="read"}}, '
        'network={enabled=true}}'
    )
    return ["-c", 'default_permissions="pp-onebase"', "-c", "features.network_proxy=false", "-c", profile]


def worker_env():
    token = subprocess.check_output(
        ["gh", "auth", "token", "--hostname", "github.com"], encoding="utf-8", timeout=15,
    ).strip()
    if not token:
        raise SystemExit("GitHub CLI has no active github.com credential")
    for path in WRITABLE_ROOTS:
        path.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GH_TOKEN": token, "GOCACHE": str(BUILD_CACHE / "go")}
    env["PATH"] = str(ROOT / "native-runtime" / "Scripts") + os.pathsep + env.get("PATH", "")
    env.setdefault("PP_DATA_DIR", str(ROOT / "data"))
    env.setdefault("GOFLAGS", "-p=4")
    git_config = (
        ("safe.directory", CHECKOUT.as_posix()),
        ("safe.directory", EXECUTOR_CHECKOUT.as_posix()),
        ("credential.https://github.com.helper", "!gh auth git-credential"),
    )
    start = int(env.get("GIT_CONFIG_COUNT", 0))
    for index, (key, value) in enumerate(git_config, start):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    env["GIT_CONFIG_COUNT"] = str(start + len(git_config))
    return env


def check_lint_memory(parent, limit, psutil):
    """Only police linter descendants of this task, never other user processes."""
    try:
        children = parent.children(recursive=True)
    except psutil.Error:
        return
    for child in children:
        try:
            if child.name().lower() != "golangci-lint.exe":
                continue
            used = child.memory_info().private
            if used <= limit or "run" not in child.cmdline()[1:3]:
                continue
            # psutil checks for PID reuse before terminating. The command must fail
            # visibly so the executor cannot treat partial output as a clean lint.
            child.terminate()
            print(f"PromptPilot stopped golangci-lint pid={child.pid}: "
                  f"{used // 2**20} MiB private exceeds {limit // 2**20} MiB",
                  file=sys.stderr, flush=True)
        except psutil.Error:
            continue


def run_agent(command, env):
    # Opt in per Windows worker. Never change global Go settings.
    mib = int(env.get("PP_LINT_PRIVATE_MIB") or 0)
    if not mib:
        return subprocess.call(command, env=env)
    if os.name != "nt" or mib < 512:
        raise SystemExit("PP_LINT_PRIVATE_MIB requires Windows and at least 512 MiB")
    import psutil
    parent = psutil.Process()
    with subprocess.Popen(command, env=env) as agent:
        while True:
            try:
                return agent.wait(timeout=5)
            except subprocess.TimeoutExpired:
                check_lint_memory(parent, mib * 2**20, psutil)


def main():
    codex = (ROOT / "data/codex-path.txt").read_text(encoding="utf-8").strip()
    if not codex:
        raise SystemExit("Codex CLI is unavailable")
    stage = full_access_stage() if os.environ.get("PP_ONEBASE_FULL_ACCESS") == "1" else None
    if stage:
        check_database()
        permissions = ["--sandbox", "danger-full-access"]
    else:
        permissions = sandbox_args()
    # Credentials go to the child through its environment only.
    raise SystemExit(run_agent([codex, "exec", *permissions, *sys.argv[1:]], worker_env()))


if __name__ == "__main__":
    main()
