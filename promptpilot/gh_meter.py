"""Local CLI launch counts only. Never persist arguments, paths, outputs or credentials."""
import os
from pathlib import Path
import re
import sqlite3
import sys
import time


def observe(event, args):
    if event != "subprocess.Popen":
        return
    try:
        executable, argv = args[:2]
        if executable is None and isinstance(argv, str):
            # Windows passes a command line and often no explicit executable.
            match = re.match(r'(?:"([^"]+)"|([^\s]+))', argv)
            if not match:
                return
            executable = match[1] or match[2]
        if Path(os.fsdecode(executable)).name.lower() not in ("gh", "gh.exe"):
            return
        root = Path(os.environ["PP_DATA_DIR"])
        if not root.is_absolute() or not (root / "gh-meter.enabled").is_file():
            return
        cmd = argv if isinstance(argv, str) else " ".join(map(str, argv))
        kind = ("graphql" if re.search(r"\bapi\s+graphql\b", cmd) else
                "quota" if re.search(r"\bapi\s+(-i\s+)?(rate_limit|user)\b", cmd) else
                "rest" if re.search(r"\bapi\s", cmd) else "other")
        minute = int(time.time()) // 60
        db = sqlite3.connect(root / "gh-meter.db", timeout=.05)
        try:
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS launches (
                    minute INTEGER, pid INTEGER, parent INTEGER, kind TEXT, total INTEGER,
                    PRIMARY KEY(minute,pid,parent,kind))""")
                db.execute("DELETE FROM launches WHERE minute<?", (minute-10080,))
                db.execute("""INSERT INTO launches VALUES(?,?,?,?,1)
                    ON CONFLICT(minute,pid,parent,kind) DO UPDATE SET total=total+1""",
                           (minute, os.getpid(), os.getppid(), kind))
        finally:
            db.close()
    except Exception:
        # Diagnostic logging must never change eligibility or abort a command.
        return


def recent():
    """Aggregate recorded launches for the last 60 minute buckets on this machine."""
    try:
        path = Path(os.environ["PP_DATA_DIR"]) / "gh-meter.db"
        if path.is_file():
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.05)
            try:
                return dict(db.execute("SELECT kind,sum(total) FROM launches WHERE minute BETWEEN ? AND ? "
                                       "GROUP BY kind", (int(time.time())//60-59, int(time.time())//60)))
            finally:
                db.close()
    except (OSError, ValueError, KeyError, sqlite3.Error):
        pass
    return None


def window():
    """Only aggregate operation classes leave the node. Resend on reconnect."""
    try:
        path = Path(os.environ["PP_DATA_DIR"]) / "gh-meter.db"
        if path.is_file():
            end = int(time.time())//60
            db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.05)
            try:
                rows = {}
                for minute, kind, count in db.execute("""SELECT minute,kind,sum(total) FROM launches
                        WHERE minute BETWEEN ? AND ? GROUP BY minute,kind""", (end-14, end)):
                    if kind in {"graphql", "rest", "quota", "other"}:
                        rows.setdefault(minute, {})[kind] = count
                return list(rows.items())
            finally:
                db.close()
    except (OSError, ValueError, KeyError, sqlite3.Error):
        pass
    return []


if os.environ.get("PP_POOL_CONFIG"):
    sys.addaudithook(observe)
