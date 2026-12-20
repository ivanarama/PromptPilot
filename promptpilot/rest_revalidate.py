"""Optional local HTTP validators. A cached value is never an offline answer."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from contextlib import closing

from .pipeline_errors import PipelineError

ETAG = re.compile(r'"[a-fA-F0-9]{32,128}"')
READ = re.compile(
    r"repos/[\w.-]+/[\w.-]+/(?:pulls/[1-9]\d*|issues/(?:comments/\d+|\d+/comments|comments)"
    r"|git/commits/[0-9a-f]{40}|commits/[0-9a-f]{40}/check-runs|actions/runs/\d+(?:/attempts/\d+/jobs|/jobs)?)"
    r"(?:\?(?:page|per_page|filter|sort|direction|since)=[a-zA-Z0-9_:%.-]+"
    r"(?:&(?:page|per_page|filter|sort|direction|since)=[a-zA-Z0-9_:%.-]+)*)?", re.ASCII)


def enabled():
    root = os.environ.get("PP_DATA_DIR")
    return bool(root and Path(root).is_absolute() and (Path(root) / "rest-revalidate.enabled").is_file()
                and os.environ.get("GH_HOST", "github.com") == "github.com")


def validator(lines):
    values = [v.strip() for line in lines for k, _, v in [line.partition(":")] if k.lower() == "etag"]
    # GitHub prefixes a 200 JSON validator with W/ but returns the same
    # opaque tag without that prefix on 304. If-None-Match uses weak comparison.
    tag = values[0].removeprefix("W/") if len(values) == 1 else ""
    return tag if ETAG.fullmatch(tag) else None


def _mac(key, path, tag, body):
    return hmac.digest(key, (path + "\0" + tag + "\0" + body).encode(), "sha256")


def _db():
    return closing(sqlite3.connect(Path(os.environ["PP_DATA_DIR"]) / "rest-revalidate.db", timeout=0.3))


def _lookup(path, key):
    try:
        with _db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS pages(
                path TEXT PRIMARY KEY, tag TEXT, body TEXT, mac BLOB, stored INTEGER, hits INTEGER)""")
            row = db.execute("SELECT tag,body,mac FROM pages WHERE path=? AND stored BETWEEN ? AND ?",
                             (path, int(time.time()) - 86400, int(time.time()))).fetchone()
            if row and ETAG.fullmatch(row[0]) and hmac.compare_digest(row[2], _mac(key, path, *row[:2])):
                return row[:2]
    except (sqlite3.Error, OSError, TypeError, UnicodeError):
        pass
    return None, None


def _store(path, key, tag, body, hit):
    try:
        with _db() as db, db:
            if hit:
                db.execute("UPDATE pages SET hits=hits+1 WHERE path=? AND tag=?", (path, tag))
            elif tag and len(body.encode()) <= 512 * 1024:
                now = int(time.time())
                db.execute("INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,0)",
                           (path, tag, body, _mac(key, path, tag, body), now))
                db.execute("""DELETE FROM pages WHERE stored<? OR rowid IN
                            (SELECT rowid FROM pages ORDER BY stored DESC,rowid DESC LIMIT -1 OFFSET 128)""",
                           (now-86400,))
    except (sqlite3.Error, OSError):
        pass


def read(gh, path, secret):
    key = hmac.digest(secret, b"promptpilot/rest-revalidate/v1", "sha256")
    previous, cached = _lookup(path, key)
    args = ["api", "--hostname", "github.com", "--include", path]
    if previous:
        args += ["-H", "If-None-Match: " + previous]
    # gh treats a successful HTTP 304 as exit 1. Preserve the actual exit
    # status for 200 responses and never accept stdout from a failed transfer.
    code, raw = gh.run(*args, allow=(0, 1), return_status=True)
    header, sep, body = raw.replace("\r\n", "\n").partition("\n\n")
    lines = header.splitlines()
    match = lines and re.fullmatch(r"HTTP/[0-9.]+ (200|304)(?: [^\n]*)?", lines[0])
    if not sep or not match:
        raise PipelineError("GitHub REST read failed or returned unexpected headers")
    tag = validator(lines[1:])
    hit = match[1] == "304"
    if hit:
        if body.strip() or not previous or tag != previous:
            raise PipelineError("GitHub REST validator mismatch")
        body = cached
    elif code:
        raise PipelineError("GitHub REST transfer failed")
    try:
        value = json.loads(body)
    except ValueError as exc:
        raise PipelineError("Invalid GitHub REST response") from exc
    _store(path, key, tag, body, hit)
    return value
