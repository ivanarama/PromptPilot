"""Run one named Go test and require a pass event for that exact test."""

import json
import re
import subprocess
import sys


PACKAGE = re.compile(r"\./internal/\w+(?:/[a-zA-Z0-9_]+)*")
TEST = re.compile(r"Test[A-Z][a-zA-Z0-9_]*")


def main():
    package, name = sys.argv[1:]
    if not PACKAGE.fullmatch(package) or not TEST.fullmatch(name):
        raise SystemExit("Expected a local Go package and one named test")
    result = subprocess.run(
        ["go", "test", "-json", "-run", f"^{name}$", "-count=1", "-timeout=90s", package],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, timeout=300,
    )
    passed = False
    sys.stdout.buffer.write(result.stdout)
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("Test") == name and event.get("Action") == "pass":
            passed = True
    if result.returncode or not passed:
        raise SystemExit(f"Test did not pass: {package} {name}")


if __name__ == "__main__":
    main()
