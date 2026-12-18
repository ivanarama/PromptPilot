"""Generate or verify a local FIX candidate through Zodchi, without publishing."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent
TOOL = ROOT / "optional" / "zodchi"
FLASH = "opencode/deepseek-v4.1-flash-free"
MAX_FILE_BYTES = 256 * 1024
GIT = ["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=" + os.devnull]


def git(root, *args, data=None):
    return subprocess.run([*GIT, "-C", str(root), *args], input=data,
                          stdout=subprocess.PIPE, check=True).stdout


def sha(data):
    return hashlib.sha256(data).hexdigest()


def permitted(profile):
    files = set(profile["files"])
    if not files or len(files) > 8 or profile.get("create"):
        raise ValueError("This adapter requires one to eight existing files")
    for file in files:
        path = PurePosixPath(file)
        if not path.parts or path.is_absolute() or path.as_posix() != file or any(
            part in (".", "..", ".git") or ":" in part or "\\" in part for part in path.parts
        ):
            raise ValueError(f"Invalid allowed path: {file}")
    return files


def file_bytes(root, file):
    path = root / file
    if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError(f"Expected a regular file: {file}")
    data = path.read_bytes()
    if not data or len(data) > MAX_FILE_BYTES or b"\x00" in data:
        raise ValueError(f"File must be small UTF-8 text: {file}")
    return data


def lf(data):
    return data.decode("utf-8").replace("\r\n", "\n")


def changed_files(root, allowed):
    rows = git(root, "diff", "--no-renames", "--name-status", "-z", "HEAD").split(b"\0")[:-1]
    paths = {item.decode() for item in rows[1::2]}
    if not paths or not paths <= allowed or any(status != b"M" for status in rows[::2]):
        raise ValueError("Patch must modify only approved tracked files")
    if git(root, "ls-files", "--others", "--exclude-standard", "-z"):
        raise ValueError("Patch left untracked files")
    if git(root, "diff", "--summary", "HEAD"):
        raise ValueError("Patch changed file metadata")
    git(root, "diff", "--check", "HEAD")
    return sorted(paths)


def convert_flash(root, patch, allowed, output):
    git(root, "apply", "--index", "--whitespace=nowarn", "-", data=patch.read_bytes())
    edits = []
    for file in changed_files(root, allowed):
        before = lf(git(root, "show", f"HEAD:{file}"))
        after = lf(file_bytes(root, file))
        if before == after:
            raise ValueError(f"Patch only changed line endings: {file}")
        edits.append({"file": file, "old": before, "new": after})
    output.write_text(json.dumps({"edits": edits}, ensure_ascii=False), encoding="utf-8")
    git(root, "restore", "--source=HEAD", "--staged", "--worktree", "--", *allowed)


def candidate(root, patch, allowed, verified):
    hashes = {row["file"]: row["after"] for row in verified["files"]}
    for item in patch["edits"]:
        file = item["file"]
        if file not in allowed:
            raise ValueError("Zodchi patch exceeded its scope")
        data = file_bytes(root, file)
        text = lf(data)
        old = item["old"]
        if not old or text.count(old) != 1:
            raise ValueError(f"Edit does not match its base: {file}")
        result = text.replace(old, item["new"], 1)
        if b"\r\n" in data:
            result = result.replace("\n", "\r\n")
        (root / file).write_bytes(result.encode("utf-8"))
    paths = changed_files(root, allowed)
    if set(paths) != set(hashes) or any(sha(file_bytes(root, file)) != hashes[file] for file in paths):
        raise ValueError("Candidate bytes differ from the verified Zodchi receipt")
    return git(root, "diff", "--binary", "HEAD", "--", *paths)


def run(args):
    source = args.checkout.resolve(strict=True)
    base = git(source, "rev-parse", "HEAD").decode().strip()
    if base != args.base:
        raise ValueError("Selected base no longer matches the checkout")
    profile = json.loads(args.profile.read_text(encoding="utf-8-sig"))
    allowed = permitted(profile)
    stamp = datetime.now(timezone.utc).isoformat()
    if args.output:
        folder = args.output.resolve()
        folder.mkdir(parents=True, exist_ok=False)
    else:
        evidence = ROOT / "data" / "delegations"
        evidence.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=f"{args.issue}-zodchi-", dir=evidence))
    receipt = {"issue": args.issue, "at": stamp, "base": base, "executor": "zodchi",
               "mode": args.route, "model": args.model if args.route == "run" else FLASH,
               "effort": args.effort if args.route == "run" else None, "candidate_ready": False,
               "pilot": args.pilot}
    root = folder / "checkout"
    raw = folder / "zodchi-receipt.json"
    patch_file = folder / "zodchi-patch.json"
    try:
        subprocess.run([*GIT, "clone", "--quiet", "--shared", "--no-checkout", "--",
                        str(source), str(root)], check=True)
        git(root, "checkout", "--quiet", "--detach", base)
        git(root, "remote", "remove", "origin")
        if git(root, "status", "--porcelain"):
            raise ValueError("Adapter checkout is dirty")
        for file in allowed:
            file_bytes(root, file)
            git(root, "ls-files", "--error-unmatch", "--", file)
        profile_name = "promptpilot-zodchi-profile.json"
        if (root / profile_name).exists():
            raise ValueError("Adapter profile path already exists in the repository")
        (root / profile_name).write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
        git(root, "add", "--", profile_name)
        git(root, "-c", "user.name=PromptPilot", "-c", "user.email=local@example.invalid",
            "commit", "--quiet", "-m", "test: configure local Zodchi checks",
            "-m", "Generated-with: Codex")
        tool_base = git(root, "rev-parse", "HEAD").decode().strip()
        receipt["adapter_base"] = tool_base
        tool = args.tool.resolve(strict=True)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GH_", "GITHUB_", "PP_", "Z3_", "ZODCHI_"))}
        env.update(Z3_TRUSTED_ROOT=str(root), Z3_GATEWAY=str(tool / "bin" / "zodchi-gateway.exe"),
                   ZODCHI_ROLES=str(tool / "roles"), Z3_PROVIDER="codex",
                   Z3_MODEL=args.model, Z3_EFFORT=args.effort, ZODCHI_HOME=str(folder / "zodchi-home"))
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
        native = (ROOT / "data/codex-path.txt").read_text(encoding="utf-8").strip()
        if not Path(native).is_file():
            raise RuntimeError("Configured Codex CLI is unavailable")
        env["ZODCHI_CODEX_BIN"] = native
        command = ["node", str(tool / "scripts" / "cycle.mjs"), "project", args.route, profile_name]
        if args.route == "apply":
            convert_flash(root, args.input.resolve(strict=True), allowed, patch_file)
            command.append(str(patch_file))
        else:
            command.extend([str(args.input.resolve(strict=True)), "--save-patch", str(patch_file)])
        with raw.open("wb") as out, (folder / "zodchi.stderr").open("wb") as err:
            process = subprocess.run(command, cwd=root, env=env, stdout=out, stderr=err, timeout=900)
        receipt["exit_code"] = process.returncode
        verification = json.loads(raw.read_text(encoding="utf-8"))
        receipt.update(checks=verification.get("checks"), usage=verification.get("usage"),
                       phase=verification.get("phase"), zodchi_key=verification.get("key"))
        if process.returncode or verification.get("ok") is not True or verification["base"] != tool_base:
            raise ValueError("Zodchi did not verify a candidate")
        payload = patch_file.read_bytes()
        patch = json.loads(payload)
        if args.route == "run":
            if sha(payload) != verification["patchHash"]:
                raise ValueError("The saved patch fingerprint does not match")
            patch = patch["patch"]
        if git(source, "rev-parse", "HEAD").decode().strip() != base:
            raise ValueError("Selected checkout moved during verification")
        data = candidate(root, patch, allowed, verification)
        output = folder / "changes.patch"
        output.write_bytes(data)
        receipt.update(candidate_ready=True, sha256=sha(data))
        return output
    except Exception as exc:
        receipt["failure"] = str(exc)
        raise
    finally:
        temp = folder / "receipt.tmp"
        temp.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(folder / "receipt.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("route", choices=("run", "apply"))
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--checkout", required=True, type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh"), default="low")
    parser.add_argument("--tool", type=Path, default=TOOL)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pilot", action="store_true")
    print(run(parser.parse_args()))


if __name__ == "__main__":
    main()
