"""Prepare a bounded Go review for PromptPilot, without a model or publication."""

from argparse import ArgumentParser
from contextlib import contextmanager
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp


class CannotPrepare(Exception):
    pass


def capture(command, *, cwd=None, timeout=45):
    result = subprocess.run(command, cwd=cwd, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        raise CannotPrepare(f"Команда {command[0]} завершилась с кодом {result.returncode}")
    return result.stdout


def github(endpoint, *flags):
    return json.loads(capture(["gh", "api", *flags, endpoint]))


def exact_pr(config, target):
    repo = config["repository"]
    head = target["head"]
    prefix = f"repos/{repo}"
    pr = github(f"{prefix}/pulls/{target['number']}")
    if (pr["head"]["sha"] != head or pr["base"]["ref"] != config["base_branch"]
            or pr["state"] != "open" or pr["draft"]):
        raise CannotPrepare("GitHub больше не подтверждает открытую цель REVIEW")
    required = set(config["required_checks"])
    if not required:
        raise CannotPrepare("Оператор не настроил обязательные CI-проверки")
    pages = github(f"{prefix}/commits/{head}/check-runs?per_page=100", "--paginate", "--slurp")
    latest = {}
    for row in (run for page in pages for run in page["check_runs"]):
        name = row["name"]
        if (name in required and (row.get("app") or {}).get("slug") == "github-actions"
                and row["head_sha"] == head and row["id"] > latest.get(name, {}).get("id", -1)):
            latest[name] = row
    unavailable = sorted(name for name in required if latest.get(name, {}).get("conclusion") != "success")
    if unavailable:
        raise CannotPrepare("Обязательный CI точного HEAD ещё не зелёный: " + ", ".join(unavailable))
    return pr


@contextmanager
def checkout(args, config, target, pr, directory):
    repo = str(args.repository.resolve(strict=True))
    git = ["git", "-C", repo, "-c", "core.hooksPath=" + os.devnull]
    base = pr["base"]["sha"]
    remote = f"https://github.com/{config['repository']}.git"
    capture([*git, "fetch", "--no-tags", remote, f"refs/pull/{target['number']}/head",
             f"refs/heads/{config['base_branch']}"], timeout=120)
    root = directory / "checkout"
    if not root.resolve().is_relative_to(args.worktrees.resolve(strict=True)):
        raise CannotPrepare("Рабочая копия находится вне настроенного каталога")
    for sha in (base, target["head"]):
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise CannotPrepare("Некорректная версия кода")
        capture([*git, "cat-file", "-e", f"{sha}^{{commit}}"])
    merge_base = capture([*git, "merge-base", base, target["head"]]).decode("ascii").strip()
    capture([*git, "worktree", "add", "--detach", str(root), target["head"]], timeout=120)
    try:
        yield root, merge_base
    finally:
        capture([*git, "worktree", "remove", "--force", str(root)], timeout=120)


def diff_and_packages(root, base):
    git = ["git", "-C", str(root), "-c", "core.hooksPath=" + os.devnull]
    diff = capture([*git, "diff", "--no-ext-diff", "--no-textconv", base, "HEAD"])
    changed = capture([*git, "diff", "--no-renames", "--name-only", "-z", base, "HEAD"])
    names = [PurePosixPath(path) for path in changed.decode("utf-8").split("\0") if path]
    if not diff or len(diff) > 80_000 or not names or len(names) > 12:
        raise CannotPrepare("Изменение слишком велико для компактного REVIEW")
    if any(p.suffix not in (".go", ".md") or ".github" in p.parts or "vendor" in p.parts
           for p in names):
        raise CannotPrepare("Для изменения нужен отдельный профиль проверок")
    go_files = [p for p in names if p.suffix == ".go"]
    packages = sorted({"." if p.parent == PurePosixPath(".") else "./" + p.parent.as_posix()
                       for p in go_files})
    if any("/-" in p or not re.fullmatch(r"\.(?:/[a-zA-Z0-9_./-]+)?", p) for p in packages):
        raise CannotPrepare("Обнаружен неподдерживаемый путь Go-пакета")
    # A native run does not cover changes to platform-selected files.
    if (any(re.search(r"_(aix|android|darwin|dragonfly|freebsd|illumos|ios|js|linux|"
                      r"netbsd|openbsd|plan9|solaris|wasip1|windows|386|amd64|arm|arm64|"
                      r"loong64|mips(?:64)?(?:le)?|ppc64(?:le)?|riscv64|s390x|wasm)(?:_test)?\.go$",
                      path.name) for path in go_files)
            or re.search(rb"(?m)^[+-]//(?:go:build|\s+\+build)\b", diff)):
        raise CannotPrepare("Платформенные Go-файлы требуют отдельного профиля проверок")
    return diff.decode("utf-8"), packages


def checks(args, root, packages, artifacts):
    if not packages:
        return ["Локальный анализ diff: изменены только Markdown-файлы"]
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
           and not key.upper().startswith("GIT_CONFIG_")}
    env['GOFLAGS'] = (env.get('GOFLAGS', '') + ' -p=4').strip()
    runner = [word.replace("{cwd}", str(root)) for word in args.check_runner]

    def run(label, command, timeout):
        with (artifacts / f"{label}.log").open("wb") as log:
            result = subprocess.run([*runner, *command], cwd=root, env=env, timeout=timeout,
                                    stdout=log, stderr=subprocess.STDOUT, check=False)
        if result.returncode:
            raise CannotPrepare(f"{label} завершился с кодом {result.returncode}; артефакты: {artifacts}")

    # Package directories may contain spaces. A JSON stream avoids ambiguous parsing.
    run("dependencies", ["go", "list", "-json", "./..."], 120)
    text = (artifacts / "dependencies.log").read_text(encoding="utf-8").strip()
    decoder = json.JSONDecoder()
    parsed = []
    while text:
        item, end = decoder.raw_decode(text)
        parsed.append(item)
        text = text[end:].lstrip()
    selected = {(root / package).resolve() for package in packages}
    imports = {item["ImportPath"] for item in parsed if Path(item["Dir"]).resolve() in selected}
    if len(imports) != len(selected):
        raise CannotPrepare("Go не подтвердил все изменённые пакеты")
    for item in parsed:
        consumers = {dependency for key in ("Imports", "TestImports", "XTestImports")
                     for dependency in item.get(key, ())}
        if imports.intersection(consumers):
            relative = Path(item["Dir"]).resolve().relative_to(root.resolve()).as_posix()
            packages.append("." if relative == "." else "./" + relative)
    packages = sorted(set(packages))
    if len(packages) > 10:
        raise CannotPrepare("Слишком много потребителей для компактного REVIEW")
    runs = [
        ("build", ["go", "build", "./..."]),
        ("test", ["go", "test", "-count=1", "-timeout=5m", *packages]),
        ("vet", ["go", "vet", *packages]),
    ]
    for label, command in runs:
        run(label, command, 360)
    if capture(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"]).strip():
        raise CannotPrepare("Проверки изменили отслеживаемые файлы")
    return [" ".join(command) + " — успешно" for _, command in runs]


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--worktrees", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--check-runner", required=True, type=json.loads,
                        help="JSON-массив команды доверенной песочницы; {cwd} — копия PR")
    args = parser.parse_args()
    target = json.load(sys.stdin)
    try:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if (target["repository"] != config["repository"] or
                not re.fullmatch(r"[\w.-]+/[\w.-]+", config["repository"]) or
                any(part in (".", "..") for part in config["repository"].split("/")) or
                type(target["number"]) is not int or target["number"] <= 0 or
                not re.fullmatch(r"[0-9a-f]{40}", target["head"]) or
                not isinstance(args.check_runner, list) or not args.check_runner or
                not all(isinstance(word, str) and word for word in args.check_runner)):
            raise CannotPrepare("Некорректная цель или команда песочницы")
        pr = exact_pr(config, target)
        args.artifacts.mkdir(parents=True, exist_ok=True)
        artifacts = Path(mkdtemp(prefix=f"review-{target['number']}-", dir=args.artifacts.resolve()))
        with TemporaryDirectory(prefix="pp-review-", dir=args.worktrees.resolve(strict=True)) as temp:
            with checkout(args, config, target, pr, Path(temp)) as (root, base):
                diff, packages = diff_and_packages(root, base)
                results = checks(args, root, packages, artifacts)
                checked = capture(["git", "-C", str(root), "rev-parse", "HEAD"]).decode("ascii").strip()
                if checked != target["head"]:
                    raise CannotPrepare("HEAD changed while running checks")
        live_pr = github(f"repos/{target['repository']}/pulls/{target['number']}")
        if live_pr["head"]["sha"] != target["head"] or live_pr["state"] != "open" or live_pr["draft"]:
            raise CannotPrepare("PR changed while running checks")
        report = {"status": "ready", "target": target, "diff": diff,
                  "checks": ["GitHub Actions: обязательные проверки точного HEAD прошли", *results]}
        (artifacts / "receipt.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    except (CannotPrepare, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        report = {"status": "blocked", "target": target, "reason": str(exc)}
    sys.stdout.buffer.write(json.dumps(report, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
