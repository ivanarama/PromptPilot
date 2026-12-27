"""Private admission policy for the standalone contributor client."""
from contextlib import contextmanager
from datetime import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time


DEFAULTS = {"daily": 3, "hours": "00:00-08:00", "reserve_5h": 50, "reserve_week": 70}


def settings(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "limits.json"
    if not path.exists():
        with path.open("x", encoding="utf8") as f:
            json.dump(DEFAULTS, f, indent=2)
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return validate(data)


def validate(data):
    if (not isinstance(data, dict) or data.keys() != DEFAULTS.keys()
            or type(data["reserve_week"]) is not int or not 0 <= data["reserve_week"] <= 100
            or (data["daily"] != "unlimited" and
                (type(data["daily"]) is not int or not 0 <= data["daily"] <= 100))
            or (data["reserve_5h"] is not None and
                (type(data["reserve_5h"]) is not int or not 0 <= data["reserve_5h"] <= 100))
            or not isinstance(data["hours"], str)
            or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)", data["hours"])):
        raise ValueError("Invalid limits.json. No job requested.")
    return data


def in_hours(hours, now):
    start, end = hours.split("-")
    current = now.strftime("%H:%M")
    return start <= current < end if start <= end else current >= start or current < end


def read_quota():
    """No model call. Keep stdin open until the local CLI replies."""
    messages = [
        dict(id=1, method="initialize", params=dict(clientInfo=dict(name="pp-team", version="1"))),
        dict(method="initialized"),
        dict(id=2, method="account/rateLimits/read", params={}),
    ]
    result = {}
    with subprocess.Popen([shutil.which("codex") or "codex", "app-server"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        def read():
            try:
                for msg in messages:
                    proc.stdin.write(json.dumps(msg).encode() + b"\n")
                proc.stdin.flush()
                for line in proc.stdout:
                    response = json.loads(line)
                    if response.get("id") == 2:
                        result.update(response["result"]["rateLimits"])
                        return
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                return

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(timeout=12)
        try:
            proc.stdin.close()
        except OSError:
            proc.kill()
            return {}
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        if reader.is_alive():
            return {}
    return result


def quota_status(policy, limits):
    reason = quota_reason(policy, limits)
    # Suggest a change only when a single valid weekly window explains the block.
    # Never use the hypothetical policy to authorize a claim.
    if (reason == "quota unknown" and policy["reserve_5h"] is not None
            and quota_reason(dict(policy, reserve_5h=None), limits) in ("", "reserve_week")):
        return "weekly only"
    return reason


def quota_reason(policy, limits):
    if not isinstance(limits, dict) or limits.get("limitId") not in (None, "codex"):
        return "quota unknown"
    if limits.get("spendControlReached") or limits.get("rateLimitReachedType"):
        return "quota exhausted"
    slots = [limits.get(k) for k in ("primary", "secondary") if limits.get(k) is not None]
    for minutes, reserve in ((300, "reserve_5h"), (10080, "reserve_week")):
        matches = [s for s in slots if isinstance(s, dict) and s.get("windowDurationMins") == minutes]
        if not matches and policy[reserve] is None and len(slots) == 1:
            continue
        if len(matches) != 1:
            return "quota unknown"
        slot = matches[0]
        if (not isinstance(slot, dict) or slot.get("windowDurationMins") != minutes
                or type(slot.get("resetsAt")) is not int or slot["resetsAt"] <= time.time()
                or type(slot.get("usedPercent")) is not int or not 0 <= slot["usedPercent"] <= 100):
            return "quota unknown"
        if 100 - slot["usedPercent"] <= (policy[reserve] or 0):
            return reserve
    return ""


class WorkerBusy(SystemExit):
    """The local budget lock is held by another invocation."""


@contextmanager
def single_worker(root):
    # One local budget for all invitations, even across concurrent processes.
    with (root / "worker.lock").open("a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise WorkerBusy("Another external worker is active") from None
        yield


def save_settings(root, policy, previous):
    import tempfile
    validate(policy)
    if len(set(policy["hours"].split("-"))) < 2:
        raise ValueError("Empty schedule")
    try:
        with single_worker(root):
            if settings(root) != previous:
                raise ValueError("Settings have changed")
            with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as f:
                json.dump(policy, f, indent=2)
            os.replace(f.name, root / "limits.json")
    except SystemExit as exc:
        raise ValueError("Worker busy") from exc


def guarded(root, poll, provider="codex", confirmed=False, outside_once=False):
    with single_worker(root):
        policy = settings(root)
        db = sqlite3.connect(root / "usage.sqlite")
        try:
            db.execute("CREATE TABLE IF NOT EXISTS usage(day TEXT PRIMARY KEY, started INTEGER NOT NULL)")
            def check():
                now = datetime.now()
                if not outside_once and not in_hours(policy["hours"], now):
                    return "outside local hours"
                row = db.execute("SELECT started FROM usage WHERE day=?", (now.date().isoformat(),)).fetchone()
                if policy["daily"] != "unlimited" and (row[0] if row else 0) >= policy["daily"]:
                    return "daily limit"
                return ""

            def charge():
                if provider == "claude":
                    (root/"claude-limits.json").unlink(missing_ok=True)
                # Commit before invoking the selected CLI. Failed attempts also consume a slot.
                with db:
                    db.execute("INSERT INTO usage VALUES(?,1) ON CONFLICT(day) DO UPDATE SET started=started+1",
                               (datetime.now().date().isoformat(),))

            reason = check()
            if reason:
                return reason
            if provider != "codex":
                from .team_providers import check_reserves
                return check_reserves(root, provider, policy, confirmed) or check() or poll(charge)
            try:
                limits = read_quota()
            except (OSError, subprocess.SubprocessError):
                return "quota unknown"
            return quota_status(policy, limits) or check() or poll(charge)
        finally:
            db.close()
