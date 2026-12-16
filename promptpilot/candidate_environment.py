"""Local negative admission evidence for versioned work, never a mutation gate."""
import os
import platform
import re
import subprocess
import time
from pathlib import Path


def _probe(args, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return ""
    try:
        result = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=min(4, remaining), check=False, text=True, errors="replace",
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{40}", value):
        raise ValueError("expected a full Git SHA")
    return value.lower()


def unavailable(config, candidates):
    """Evaluate trusted profile rules only. Never interpret GitHub text as commands."""
    if (not isinstance(config, dict) or set(config) - {"repository_dir", "rules"}
            or not isinstance(config.get("rules"), list) or not isinstance(candidates, list)):
        raise ValueError("invalid environment rules or candidate list")
    repo = config.get("repository_dir")
    current = {}
    for item in candidates:
        if not isinstance(item, dict) or type(item.get("number")) is not int or item["number"] <= 0:
            raise ValueError("invalid candidate")
        if item["number"] in current:
            raise ValueError("ambiguous candidate")
        current[item["number"]] = item.get("head")

    system = platform.system().lower()
    arch = platform.machine().lower()
    host = system + "/" + {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    deadline = time.monotonic() + 12
    results = {}
    blocked = {}

    def probe(*args):
        if args not in results:
            results[args] = _probe(args, deadline)
        return results[args]

    for rule in config["rules"]:
        if (not isinstance(rule, dict) or type(rule.get("number")) is not int or rule["number"] <= 0
                or set(rule) - {"number", "head", "host", "git_tree", "linux_docker"}
                or not ({"host", "git_tree", "linux_docker"} & rule.keys())):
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
        if number not in current or _sha(current[number]) != head:
            continue

        missing = []
        if "host" in rule and rule["host"] != host:
            missing.append(rule["host"])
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
