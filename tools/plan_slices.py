"""Generate local handoff drafts from an accepted Git plan without publishing."""
import argparse
import json
from pathlib import Path
import re
import subprocess


def split_plan(text):
    sections = re.findall(r"^### Срез ([A-Z]) — ([^\n]+)\n(.*?)(?=^#{1,3} |\Z)", text, re.M | re.S)
    rows = re.findall(r"^\| ([A-Z]) \| ([^|\n]+) \| ([^|\n]+) \| [^|\n]+ \|$", text, re.M)
    if bool(sections) == bool(rows):
        raise ValueError("ambiguous or unsupported slice format")
    steps = sections or rows
    if len(steps) < 2 or [x[0] for x in steps] != list("ABCDEFGHIJKLMNOPQRSTUVWXYZ"[:len(steps)]):
        raise ValueError("expected unique consecutive slices starting at A")
    return steps


def prepare(repo, sha, path, parents, text):
    if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[a-f0-9]{40}", sha)
            or not re.fullmatch(r"Plans/\d+-[\w.-]+\.md", path) or not parents or min(parents) < 1):
        raise ValueError("invalid source")
    number = path.split("/")[1].split("-")[0]
    steps = split_plan(text)
    refs = ", ".join(f"Refs #{n}" for n in parents)
    result = []
    for i, (letter, scope, acceptance) in enumerate(steps):
        previous = steps[i-1][0] if i else None
        title = f"План {number}, срез {letter} — {scope.split(' (примерно')[0][:88]}"
        body = (f"Родительские заявки — {refs}.\n\n"
                f"[Принятый план {number}](https://github.com/{repo}/blob/{sha}/{path}). "
                "Один PR на срез. Соблюдать общие инварианты и полную матрицу приёмки плана.\n\n"
                f"### Срез {letter}\n\n{scope}\n\n{acceptance.strip()}\n\n"
                "PR закрывает эту дочернюю заявку через Fixes с её номером. ")
        if i == len(steps)-1:
            body += "Закрытие родительских заявок допустимо только после общей приёмки по плану."
        else:
            body += f"Для родительских заявок использовать только {refs}."
        if previous:
            body += (f"\n\nНачинать только после merge и приёмки среза {previous} на свежем main."
                     f"\n\nBlocked-by: #{{{previous}}}")
        result.append(dict(step=letter, title=title, body=body, after=previous, hold=bool(previous)))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout", type=Path)
    parser.add_argument("repo")
    parser.add_argument("plan", type=int)
    parser.add_argument("parents", type=int, nargs="+")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    def git(*a):
        return subprocess.check_output(["git", "-C", str(args.checkout), *a]).decode("utf8").strip()

    sha = git("rev-parse", "origin/main^{commit}")
    names = git("ls-tree", "--name-only", sha, "Plans/").splitlines()
    path, = [n for n in names if n.startswith(f"Plans/{args.plan}-") and n.endswith(".md")]
    text = git("show", sha+":"+path)
    drafts = prepare(args.repo, sha, path, args.parents, text)
    with args.out.open("x", encoding="utf8") as stream:
        json.dump(dict(sha=sha, path=path, parents=args.parents, drafts=drafts), stream,
                  ensure_ascii=False, indent=2)
    print(len(drafts), sha)


if __name__ == "__main__":
    main()
