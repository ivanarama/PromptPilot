"""Local negative admission evidence for versioned work, never a mutation gate."""
import os
import platform
import re
import subprocess
import time
from pathlib import Path


def _probe(args, deadline, *, go_version=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return ""
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    if go_version:
        # A cached pinned toolchain can differ from the repository default.
        # Never download tools, load workspace settings or run project code.
        env.update(GOTOOLCHAIN="go" + go_version, GOPROXY="off", GOWORK="off",
                   GOENV="off", GOFLAGS="", GOTELEMETRY="off")
    try:
        result = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=min(4, remaining), check=False, text=True, errors="replace",
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{40}", value):
        raise ValueError("expected a full Git SHA")
    return value.lower()


def check_write_scope(queue, candidates):
    """Only exclude PRs. Base-repo permission never grants access to a fork."""
    if not queue or queue.get("membership_complete") is not True:
        raise ValueError("нет полного снимка прав")
    observed = {}
    for member in queue.get("admission_items") or []:
        if not isinstance(member, dict) or member.get("kind") != "pr":
            continue
        number = member.get("number")
        if type(number) is not int or number in observed:
            raise ValueError("неоднозначный снимок прав")
        observed[number] = member.get("write_scope")
    blocked = {}
    for candidate in candidates:
        if candidate.get("stage") == "fix-issue" and not candidate.get("head"):
            continue
        number = candidate["number"]
        info = observed.get(number)
        if (not isinstance(info, dict) or not candidate.get("head")
                or info.get("head") != _sha(candidate["head"])
                or type(info.get("fork")) is not bool):
            blocked[number] = ["нет данных о правах на этом HEAD"]
        elif info["fork"]:
            blocked[number] = ["форк вне разрешённого репозитория"]
        elif info.get("permission") not in ("ADMIN", "MAINTAIN", "WRITE"):
            blocked[number] = ["нет подтверждения прав записи"]
    return blocked


def unavailable(config, candidates, *, queue=None):
    """Evaluate trusted profile rules only. Never interpret GitHub text as commands."""
    if (not isinstance(config, dict) or set(config) - {"repository_dir", "rules", "require_same_repo_write"}
            or type(config.get("require_same_repo_write", False)) is not bool
            or not isinstance(config.get("rules"), list) or not isinstance(candidates, list)):
        raise ValueError("invalid environment rules or candidate list")
    repo = config.get("repository_dir")
    current = {}
    issues = {}
    for item in candidates:
        if not isinstance(item, dict) or type(item.get("number")) is not int or item["number"] <= 0:
            raise ValueError("invalid candidate")
        if item["number"] in current:
            raise ValueError("ambiguous candidate")
        current[item["number"]] = item.get("head")
        if item.get("stage") == "fix-issue" and not item.get("head"):
            issues[item["number"]] = item.get("eligibility_digest")

    system = platform.system().lower()
    arch = platform.machine().lower()
    host = system + "/" + {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    deadline = time.monotonic() + 12
    results = {}
    blocked = check_write_scope(queue, candidates) if config.get("require_same_repo_write") else {}

    def probe(*args):
        if args not in results:
            results[args] = _probe(args, deadline)
        return results[args]

    for rule in config["rules"]:
        if isinstance(rule, dict) and "eligibility_digest" in rule:
            number = rule.get("number")
            if (set(rule) != {"number", "eligibility_digest", "external_handoff"}
                    or type(number) is not int or number <= 0 or rule["external_handoff"] is not True):
                raise ValueError("invalid issue handoff")
            digest = _sha(rule["eligibility_digest"])
            if number in issues and _sha(issues[number]) == digest:
                blocked.setdefault(number, []).append("issue requires a separate FIX environment")
            continue
        if (not isinstance(rule, dict) or type(rule.get("number")) is not int or rule["number"] <= 0
                or set(rule) - {"number", "head", "host", "git_tree", "linux_docker", "go_version", "external_handoff"}
                or not ({"host", "git_tree", "linux_docker", "go_version", "external_handoff"} & rule.keys())):
            raise ValueError("invalid environment rule")
        number, head = rule["number"], _sha(rule.get("head"))
        if "host" in rule and (not isinstance(rule["host"], str)
                               or not re.fullmatch("[a-z0-9_]+/[a-z0-9_]+", rule["host"])):
            raise ValueError("expected os/architecture")
        if "git_tree" in rule:
            tree = _sha(rule["git_tree"])
            if not isinstance(repo, str) or not Path(repo).is_absolute() or "\0" in repo:
                raise ValueError("expected absolute repository_dir")
        if "linux_docker" in rule and rule["linux_docker"] is not True:
            raise ValueError("expected linux_docker=true")
        if "go_version" in rule and (not isinstance(rule["go_version"], str)
                                     or not re.fullmatch(r"1\.[0-9]{1,3}\.[0-9]{1,3}", rule["go_version"])):
            raise ValueError("expected Go version 1.x.y")
        if "external_handoff" in rule and rule["external_handoff"] is not True:
            raise ValueError("invalid external handoff flag")
        if number not in current or _sha(current[number]) != head:
            continue

        if rule.get("external_handoff"):
            blocked.setdefault(number, []).append("reserved for another FIX installation")
            continue
        missing = []
        if "host" in rule and rule["host"] != host:
            missing.append(rule["host"])
        if "go_version" in rule:
            version = rule["go_version"]
            key = ("go_version", version)
            if key not in results:
                results[key] = _probe(("go", "env", "GOVERSION"), deadline, go_version=version)
            if results[key] != "go" + version:
                missing.append("Go " + version)
        if "git_tree" in rule and probe(
                "git", "--no-replace-objects", "-C", repo, "cat-file", "-t", tree) != "tree":
            missing.append("Git tree " + tree[:8])
        if rule.get("linux_docker"):
            contexts = ("default", "desktop-linux") if system == "windows" else ("default",)
            if not any(probe("docker", "--context", ctx, "info", "--format", "{{.OSType}}") == "linux"
                       for ctx in contexts):
                missing.append("Docker Linux")
        if missing:
            blocked.setdefault(number, []).extend(missing)
    return blocked
