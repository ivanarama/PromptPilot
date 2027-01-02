"""Zodchi Community 2.0.1 text-only adapter. Never executes repository code."""
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time

EXE_SHA = "ed47bbbb1344231e94027f759f1ba1e7291b18caeddb1b054ead511336ad93d7"
GO = re.compile(r"internal/(?:[a-zA-Z0-9_]+/)+[a-zA-Z0-9_]+\.go")


def preflight(exe):
    fmt = shutil.which("gofmt.exe")
    if (not fmt or not Path(fmt).is_absolute() or exe.is_symlink() or
            hashlib.sha256(exe.read_bytes()).hexdigest() != EXE_SHA):
        raise ValueError("Need the pinned Windows Community binary and gofmt")
    return Path(fmt).resolve(strict=True)


def encode(before, after):
    if not 1 <= len(before) <= 3 or before.keys() != after.keys():
        raise ValueError("Unexpected scope")
    rows = ["*** Begin Patch"]
    for file in sorted(before):
        a, b = before[file], after[file]
        if (not GO.fullmatch(file) or file.endswith("_test.go") or
                any(not x.endswith("\n") or "\r" in x or "\0" in x or
                    len(x.encode()) > 262144 for x in (a, b))):
            raise ValueError("Expected ordinary LF-terminated Go sources")
        if a == b:
            continue
        rows.append("*** Update File: " + file)
        diff = difflib.unified_diff(a.split("\n")[:-1], b.split("\n")[:-1], n=4, lineterm="")
        rows.extend("@@" if x.startswith("@@") else x for x in list(diff)[2:])
    if len(rows) < 2:
        raise ValueError("Empty patch")
    return ("\n".join(rows + ["*** End Patch", ""])).encode()


def check(exe, folder, before, after, receipt):
    patch = encode(before, after)
    fmt = preflight(exe)
    started = time.monotonic()
    receipt.update(verifier="community-2.0.1", verification="text-only", verified=False)
    with TemporaryDirectory(dir=folder) as scratch:
        base = Path(scratch).resolve()
        wd, home, tmp = base / "text", base / "home", base / "tmp"
        home.mkdir()
        tmp.mkdir()
        for file, text in before.items():
            dest = wd / file
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(text.encode())
        # The operator controls this single parser command. No repo profiles, build,
        # plugins or test hooks. A separate home discards consent with the mirror.
        argv = ["gofmt", "-l", *sorted(before)]
        spec = dict(name="syntax", argv=argv, timeoutMs=15000)
        config = wd / ".zodchi/profiles/ob-text.json"
        config.parent.mkdir(parents=True)
        config.write_bytes(json.dumps(dict(version=1, name="ob-text", files=sorted(before),
                                           checks=[spec])).encode())
        env = dict(SYSTEMROOT=os.environ["SYSTEMROOT"], PATH=str(fmt.parent),
                   USERPROFILE=str(home), LOCALAPPDATA=str(home), TEMP=str(tmp), TMP=str(tmp))

        def call(command, *args):
            run = subprocess.run([exe, command, *args, "--project", wd], cwd=base, env=env,
                                 input=patch if command == "patch" else b"", capture_output=True,
                                 timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            data = json.loads(run.stdout)
            if (run.returncode == 0) != (data["ok"] is True):
                raise ValueError("Inconsistent Community response")
            return data

        consent = call("patch")
        if (consent.get("place") != "consent" or consent.get("state") != "unchanged"
                or consent.get("ok") is not False or consent.get("calls") != 0
                or consent.get("isolation") != "none" or Path(consent["project"]).resolve() != wd
                or consent.get("review") != [dict(profile="ob-text", check="syntax", argv=argv,
                                                  timeoutMs=15000)]
                or not re.fullmatch("[0-9a-f]{64}", consent.get("approval", ""))):
            raise ValueError("Community did not present the exact text-only parser")
        approval = call("init", "--trust", consent["approval"])
        if not approval["ok"] or approval.get("state") != "approved" or Path(approval["project"]).resolve() != wd:
            raise ValueError("Text profile refused")
        result = call("patch")
        changed = sorted(f for f in before if before[f] != after[f])
        if (not result["ok"] or result.get("state") != "changed" or result.get("route") != "direct"
                or result.get("isolation") != "none" or result.get("spent", {}).get("calls") != 0
                or result.get("checks") != ["syntax"] or result.get("not_run") != []
                or sorted(f["path"] for f in result["files"]) != changed
                or any((wd / f).read_bytes() != after[f].encode() for f in before)):
            raise ValueError("Community could not confirm the exact text patch")
        receipt.update(verified=True, verification_seconds=round(time.monotonic() - started, 3),
                       verification_calls=0, isolation="none", tests_pending=True,
                       checks=[dict(name="gofmt -l (syntax only)", code=0)])
