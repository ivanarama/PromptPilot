"""Deterministic, executor-neutral helper for GitHub maintenance pipelines.

The helper supports the ordinary REVIEW transaction and an already-clean
ordinary MERGE, including durable post-merge cleanup recovery. Complicated
base-sync/carry states return ``fallback`` so the repository's full skill
remains the authority for them — except one mechanical base-sync proven by the
opt-in ``base_sync_carry`` (issue #42, see :mod:`promptpilot.base_sync_carry`).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from . import gh_meter  # noqa: F401 - optional pool CLI accounting
from .pipeline_errors import PipelineError
from .pipeline_markers import has_review_again

REVIEW = re.compile(r"(?m)^Reviewed-SHA: ([0-9a-f]{40})$.*^Outcome-Label: (reviewed|changes-requested|needs-decision)$.*^<!-- pp:review pp:tail=([0-9]+) -->$", re.S)
CLAIM_MESSAGE = "PromptPilot service marker: REVIEW result publication claimed."
COMPLETE_MESSAGE = "PromptPilot service marker: REVIEW result committed."
MERGE_INTENT_MESSAGE = "PromptPilot service marker: MERGE transaction reserved."
MERGE_DONE_MESSAGE = "PromptPilot service marker: MERGE cleanup completed."
CLAIM = re.compile(r"^(?:PromptPilot service marker: REVIEW result publication claimed\.\n)?<!-- pp:review-claim ([0-9a-f]{40}) review-comment=([0-9]+) epoch-sha256=([0-9a-f]{64}) -->$")
COMPLETE = re.compile(r"^(?:PromptPilot service marker: REVIEW result committed\.\n)?<!-- pp:head-reviewed ([0-9a-f]{40}) review-comment=([0-9]+) claim=([0-9]+) epoch-sha256=([0-9a-f]{64}) -->$")
OVERRIDE = re.compile(r"(?m)^pp:review-again$")
BASE_SYNC = re.compile(r"(?m)^<!-- pp:base-sync-(?:intent|done) ")
LINKED = re.compile(
    r"(?i)\b(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)"
    r"\s*:?\s+(?:([a-z0-9_.-]+)/([a-z0-9_.-]+))?#([1-9][0-9]*)\b"
)
PLAN_LINK = re.compile(r"(?m)^Plan-Issue: #([0-9]+)\r?\nPlan-Path: (Plans/[^/\r\n]+\.md)$")
MERGE_CLEANUP_INTENT = re.compile(
    r"^(?:PromptPilot service marker: MERGE transaction reserved\.\n)?"
    r"<!-- pp:merge-cleanup-intent head=([0-9a-f]{40}) "
    r"proof-sha256=([0-9a-f]{64}) body-sha256=([0-9a-f]{64}) "
    r"issues=(none|[1-9][0-9]*(?:,[1-9][0-9]*)*) -->$"
)
MERGE_CLEANUP_DONE = re.compile(
    r"^(?:PromptPilot service marker: MERGE cleanup completed\.\n)?"
    r"<!-- pp:merge-cleanup-done intent=([0-9]+) head=([0-9a-f]{40}) "
    r"merge=([0-9a-f]{40}) -->$"
)
ISSUE_URL_NUMBER = re.compile(r"/issues/([1-9][0-9]*)$")
MERGE_COMMENT_INDEX_VERSION = 1
MERGE_COMMENT_SCAN_OVERLAP_SECONDS = 300

TIMELINE_QUERY = r"""
query($owner:String!,$name:String!,$number:Int!,$cursor:String){
 repository(owner:$owner,name:$name){pullRequest(number:$number){
  headRefOid baseRefOid baseRefName state isDraft
  labels(first:100){nodes{name} pageInfo{hasNextPage}}
  timelineItems(first:100,after:$cursor,itemTypes:[PULL_REQUEST_COMMIT,HEAD_REF_FORCE_PUSHED_EVENT,HEAD_REF_DELETED_EVENT,HEAD_REF_RESTORED_EVENT,BASE_REF_CHANGED_EVENT,BASE_REF_FORCE_PUSHED_EVENT,BASE_REF_DELETED_EVENT,MERGED_EVENT,ISSUE_COMMENT,COMMENT_DELETED_EVENT,LABELED_EVENT,UNLABELED_EVENT]){
   updatedAt pageInfo{hasNextPage endCursor}
   edges{cursor node{__typename
    ... on PullRequestCommit{id commit{oid}}
    ... on HeadRefForcePushedEvent{id createdAt afterCommit{oid}}
    ... on HeadRefDeletedEvent{id createdAt}
    ... on HeadRefRestoredEvent{id createdAt}
    ... on BaseRefChangedEvent{id createdAt previousRefName currentRefName}
    ... on BaseRefForcePushedEvent{id createdAt beforeCommit{oid} afterCommit{oid}}
    ... on BaseRefDeletedEvent{id createdAt baseRefName}
    ... on MergedEvent{id createdAt commit{oid}}
    ... on IssueComment{id fullDatabaseId createdAt lastEditedAt author{login} body}
    ... on CommentDeletedEvent{id createdAt}
    ... on LabeledEvent{id createdAt actor{login} label{name}}
    ... on UnlabeledEvent{id createdAt actor{login} label{name}}
   }}
  }
 }}}
"""


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def content_review_digest(snapshot: dict) -> str:
    """Bind an audit to PR content without invalidating it on a normal base advance."""
    stable = dict(snapshot)
    stable.pop("baseRefOid", None)
    return digest(stable)


def encode_lease(value: dict) -> str:
    return base64.urlsafe_b64encode(canonical(value)).decode("ascii").rstrip("=")


def decode_lease(value: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        result = json.loads(raw)
    except Exception as exc:
        raise PipelineError(f"invalid lease: {exc}") from exc
    if not isinstance(result, dict) or result.get("version") != 1:
        raise PipelineError("unsupported lease")
    return result


def pipeline_lease_key(*, create: bool) -> bytes:
    configured = os.environ.get("PP_PIPELINE_LEASE_KEY_FILE")
    data_dir = Path(os.environ.get("PP_DATA_DIR", Path.home() / ".promptpilot"))
    path = Path(configured) if configured else data_dir / "pipeline-lease.key"
    try:
        value = path.read_bytes()
    except FileNotFoundError:
        value = None
    if value is not None:
        if len(value) != 32:
            raise PipelineError("pipeline lease signing key is invalid")
        return value
    if not create:
        raise PipelineError("pipeline lease signing key is missing")

    # Publish only a fully written key.  O_EXCL on the final path exposes a
    # zero-length file between create and write; a same-time reader can then
    # fail, and a crash leaves that invalid file permanently.  A hard link from
    # a flushed sibling temp file is an atomic create-if-absent on NTFS and
    # normal POSIX filesystems, so concurrent first use converges on one key.
    path.parent.mkdir(parents=True, exist_ok=True)
    candidate = secrets.token_bytes(32)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    )
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(candidate)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)
    try:
        value = path.read_bytes()
    except FileNotFoundError as exc:
        raise PipelineError("pipeline lease signing key was not published") from exc
    if len(value) != 32:
        raise PipelineError("pipeline lease signing key is invalid")
    return value


def encode_signed_lease(value: dict) -> str:
    payload = encode_lease(value)
    signature = hmac.new(
        pipeline_lease_key(create=True), payload.encode("ascii"), hashlib.sha256,
    ).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return f"{payload}.{encoded_signature}"


def decode_signed_lease(value: str) -> dict:
    try:
        payload, encoded_signature = value.split(".")
        signature = base64.urlsafe_b64decode(
            encoded_signature + "=" * (-len(encoded_signature) % 4)
        )
    except (ValueError, TypeError) as exc:
        raise PipelineError(f"invalid signed lease: {exc}") from exc
    canonical_signature = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    if encoded_signature != canonical_signature:
        raise PipelineError("invalid pipeline lease signature encoding")
    expected = hmac.new(
        pipeline_lease_key(create=False), payload.encode("ascii"), hashlib.sha256,
    ).digest()
    if len(signature) != hashlib.sha256().digest_size or not hmac.compare_digest(signature, expected):
        raise PipelineError("invalid pipeline lease signature")
    return decode_lease(payload)


def validate_review_lease(lease: dict, config: dict) -> None:
    if lease.get("stage") != "review" or lease.get("repository") != config["repository"]:
        raise PipelineError("lease belongs to another stage or repository")
    if (not isinstance(lease.get("number"), int) or isinstance(lease.get("number"), bool)
            or lease["number"] <= 0):
        raise PipelineError("review lease has an invalid PR number")
    if not isinstance(lease.get("head"), str) or not re.fullmatch(r"[0-9a-f]{40}", lease["head"]):
        raise PipelineError("review lease has an invalid HEAD")
    for field in ("snapshot", "epoch"):
        if not isinstance(lease.get(field), str) or not re.fullmatch(r"[0-9a-f]{64}", lease[field]):
            raise PipelineError(f"review lease has an invalid {field}")
    if not isinstance(lease.get("anchor"), str) or not lease["anchor"]:
        raise PipelineError("review lease has an invalid epoch anchor")
    explicit = lease.get("explicit_full_current_review")
    if explicit is not None:
        expected = {"version": 1, "head": lease["head"], "epoch": lease["epoch"],
                    "anchor": lease["anchor"], "depth": lease.get("depth"),
                    "prior_proof": explicit.get("prior_proof") if isinstance(explicit, dict) else None}
        if (lease.get("completion_gate") != "target-v1" or not isinstance(explicit, dict)
                or explicit != expected or type(explicit.get("version")) is not int
                or not isinstance(explicit.get("prior_proof"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", explicit["prior_proof"])):
            raise PipelineError("invalid explicit full current review grant")
    if (not isinstance(lease.get("depth"), int) or isinstance(lease.get("depth"), bool)
            or lease["depth"] < 0 or (lease["depth"] not in (0, 1) and explicit is None)):
        raise PipelineError("review lease depth requires human escalation")
    completion_gate = lease.get("completion_gate", "health")
    if completion_gate not in {"health", "target-v1"}:
        raise PipelineError("review lease has an unsupported completion gate")
    if completion_gate == "target-v1":
        issued_at, expires_at = lease.get("issued_at"), lease.get("expires_at")
        nonce = lease.get("nonce")
        if (not isinstance(issued_at, int) or isinstance(issued_at, bool) or
                not isinstance(expires_at, int) or isinstance(expires_at, bool)):
            raise PipelineError("signed review lease has an invalid validity window")
        now = int(time.time())
        ttl = int(config.get("review_lease_seconds", 7200))
        if issued_at > now + 60 or expires_at <= now or expires_at <= issued_at:
            raise PipelineError("signed review lease is expired or not yet valid")
        if expires_at - issued_at > ttl:
            raise PipelineError("signed review lease validity exceeds configured limit")
        if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce):
            raise PipelineError("signed review lease has an invalid nonce")
    _validate_lease_reservation(lease, config)


class GitHub:
    def __init__(self, executable: str | None = None, *, timeout_seconds: int = 120):
        self.executable = executable or os.environ.get("GH_EXE") or os.environ.get("PP_GH_EXE")
        self.executable = self.executable or shutil.which("gh") or shutil.which("gh.exe")
        if not self.executable:
            standard = Path(r"C:\Program Files\GitHub CLI\gh.exe")
            if standard.exists():
                self.executable = str(standard)
        if not self.executable:
            raise PipelineError("GitHub CLI not found")
        self.timeout_seconds = timeout_seconds

    def run(self, *args: str, input_value=None, allow=(0,),
            timeout_seconds: int | None = None, graphql_errors: bool = False, return_status=False) -> str | tuple[int, str]:
        data = None
        if input_value is not None:
            data = json.dumps(input_value, ensure_ascii=False)
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        try:
            result = subprocess.run(
                [self.executable, *args], input=data, capture_output=True, text=True,
                encoding="utf-8", errors="strict", timeout=timeout,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}),
            )
        except subprocess.TimeoutExpired as exc:
            operation = args[0] if args else "command"
            raise PipelineError(
                f"GitHub CLI {operation} timed out after {timeout}s") from exc
        if result.returncode not in allow:
            # gh exits 1 on a GraphQL error even when stdout holds partial
            # data, including the authoritative rate-limit receipt.
            if graphql_errors and result.returncode == 1:
                try:
                    payload = json.loads(result.stdout)
                except json.JSONDecodeError:
                    payload = None
                if (isinstance(payload, dict) and isinstance(payload.get("errors"), list)
                        and payload["errors"] and all(isinstance(e, dict) and isinstance(e.get("message"), str)
                                                      for e in payload["errors"])):
                    return result.stdout
            message = (result.stderr or result.stdout or f"gh exited {result.returncode}").strip()
            raise PipelineError(message)
        return (result.returncode, result.stdout) if return_status else result.stdout

    def json(self, *args: str, input_value=None, graphql_errors: bool = False):
        if len(args) == 2 and args[0] == "api" and input_value is None and not graphql_errors:
            from . import rest_revalidate as rr
            if rr.READ.fullmatch(args[1]) and rr.enabled():
                try:
                    secret = pipeline_lease_key(create=False)
                except (PipelineError, OSError):
                    pass
                else:
                    return rr.read(self, args[1], secret)
        raw = self.run(*args, input_value=input_value, graphql_errors=graphql_errors)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PipelineError(f"gh returned invalid JSON: {exc}") from exc

    def graphql_page(self, owner: str, name: str, number: int, cursor: str | None):
        args = ["api", "graphql", "-f", f"query={TIMELINE_QUERY}", "-F", f"owner={owner}",
                "-F", f"name={name}", "-F", f"number={number}"]
        if cursor:
            args += ["-F", f"cursor={cursor}"]
        return self.json(*args)


def load_config(path: str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    required = ("repository", "trusted_account", "health_command")
    if not isinstance(data, dict) or any(not data.get(key) for key in required):
        raise PipelineError(f"config must define {', '.join(required)}")
    if "/" not in data["repository"] or not isinstance(data["health_command"], list):
        raise PipelineError("invalid repository or health_command")
    data.setdefault("base_branch", "main")
    # Opt in per scheduler queue, including after sync reloads pipelinectl.json.
    # An explicit repository policy always wins over the local default.
    if os.environ.get("PP_PIPELINE_READY_OWNER_REPO") == data["repository"]:
        data.setdefault("ready_owner_merge", True)
    if type(data.get("tail_durable_drain", False)) is not bool:
        raise PipelineError("tail_durable_drain must be a boolean")
    data.setdefault("merge_method", "merge")
    data.setdefault("review_completion_gate", "health")
    data.setdefault("review_lease_seconds", 7200)
    data.setdefault("target_reservation_ttl_seconds", data["review_lease_seconds"])
    data.setdefault("fallback_handoff", "legacy")
    data.setdefault("parallel_fix_enabled", False)
    if type(data["parallel_fix_enabled"]) is not bool:
        raise PipelineError("parallel_fix_enabled must be a boolean")
    # Do not add an absent default to the signed config: existing v1 digests
    # and frozen producers must remain byte-for-value compatible.
    migration = data.get("legacy_merge_progress_migration", False)
    if type(migration) is not bool:
        raise PipelineError("legacy_merge_progress_migration must be a boolean")
    if migration and data["fallback_handoff"] != "target-v1":
        raise PipelineError("legacy_merge_progress_migration requires target-v1")
    data.setdefault("parallel_content_review", False)
    if not isinstance(data["parallel_content_review"], bool):
        raise PipelineError("parallel_content_review must be a boolean")
    if data["parallel_content_review"] and (
            data["fallback_handoff"] != "target-v1"
            or data["review_completion_gate"] != "target-v1"):
        raise PipelineError("parallel_content_review requires both target-v1 gates")
    if not isinstance(data["fallback_handoff"], str) or data["fallback_handoff"] not in {"legacy", "target-v1"}:
        raise PipelineError("fallback_handoff must be legacy or target-v1")
    if not isinstance(data.get("sync_base_before_health", False), bool):
        raise PipelineError("sync_base_before_health must be a boolean")
    if type(data.get("verify_base_at_fallback", False)) is not bool:
        raise PipelineError("verify_base_at_fallback must be a boolean")
    if data.get("verify_base_at_fallback") and not data.get("sync_base_before_health"):
        raise PipelineError("verify_base_at_fallback requires sync_base_before_health")
    data.setdefault("base_sync_timeout_seconds", 60)
    if (not isinstance(data["base_sync_timeout_seconds"], int)
            or isinstance(data["base_sync_timeout_seconds"], bool)
            or not 5 <= data["base_sync_timeout_seconds"] <= 300):
        raise PipelineError(
            "base_sync_timeout_seconds must be an integer from 5 to 300")
    timeout_limits = {
        "github_timeout_seconds": (120, 5, 600),
        "health_timeout_seconds": (300, 5, 1800),
        "merge_comment_backfill_timeout_seconds": (900, 60, 3600),
    }
    for key, (default, minimum, maximum) in timeout_limits.items():
        data.setdefault(key, default)
        if (not isinstance(data[key], int) or isinstance(data[key], bool)
                or not minimum <= data[key] <= maximum):
            raise PipelineError(
                f"{key} must be an integer from {minimum} to {maximum}")
    if data["review_completion_gate"] not in {"health", "target-v1"}:
        raise PipelineError("review_completion_gate must be health or target-v1")
    if "base_sync_carry" in data:
        if not isinstance(data["base_sync_carry"], bool):
            raise PipelineError("base_sync_carry must be a boolean")
        # "All required CI on exact to" needs a definition of required: an
        # unreported check must count as missing, not as absent.
        if data["base_sync_carry"] and not data.get("required_checks"):
            raise PipelineError("base_sync_carry requires an explicit required_checks list")
    if (not isinstance(data["review_lease_seconds"], int) or
            isinstance(data["review_lease_seconds"], bool) or
            not 300 <= data["review_lease_seconds"] <= 28800):
        raise PipelineError("review_lease_seconds must be an integer from 300 to 28800")
    if (not isinstance(data["target_reservation_ttl_seconds"], int) or
            isinstance(data["target_reservation_ttl_seconds"], bool) or
            not 300 <= data["target_reservation_ttl_seconds"] <= 28800):
        raise PipelineError(
            "target_reservation_ttl_seconds must be an integer from 300 to 28800")
    from .fix_handoff import lease_seconds as fix_lease_seconds
    fix_lease_seconds(data)
    return data


def queue_priority(item: dict, config: dict, now: datetime | None = None) -> int:
    """Return P0..P3 as 0..3. Manual labels beat auto labels and classification."""
    settings = config.get("priority") or {}
    manual = settings.get("manual_labels") or {
        "p0": "queue:p0", "p1": "queue:p1", "p2": "queue:p2", "p3": "queue:p3",
    }
    automatic = settings.get("auto_labels") or {
        "p0": "queue:auto:p0", "p1": "queue:auto:p1",
        "p2": "queue:auto:p2", "p3": "queue:auto:p3",
    }
    labels = {value.get("name", "") if isinstance(value, dict) else str(value)
              for value in item.get("labels", [])}
    base = next((level for level in range(4) if manual.get(f"p{level}") in labels), None)
    if base is None:
        base = next((level for level in range(4)
                     if automatic.get(f"p{level}") in labels), None)
    if base is None:
        if labels & {"security", "severity:critical", "blocker", "data-loss"}:
            base = 0
        elif "bug" in labels:
            base = 1
        elif labels & {"enhancement", "documentation"}:
            base = 2
        elif "question" in labels:
            base = 3
        else:
            value = str(settings.get("default_level", "p2")).lower()
            base = int(value[1]) if re.fullmatch(r"p[0-3]", value) else 2
    created_raw = item.get("created_at") or item.get("createdAt")
    try:
        created = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        created = None
    aging_hours = max(1, int(settings.get("aging_hours", 168)))
    current = now or datetime.now(timezone.utc)
    boost = min(max(0, base - 1), int(max(0, (current - created).total_seconds()) // (aging_hours * 3600))) if created else 0
    return base - boost


def sync_base_before_health(config: dict, *, working_dir: str | None = None,
                            verify_only: bool = False) -> bool:
    """Fast-forward a clean base checkout before running repository health.

    Repository-owned health tools are versioned with the project. Running one
    from a stale automation checkout can make decisions using an obsolete queue
    contract, so opt-in profiles refresh that checkout and fail closed when it
    cannot be updated safely. Untracked review artifacts are intentionally
    allowed; tracked changes are not. Return whether the opt-in sync ran.
    """
    if verify_only and (not working_dir or not config.get("sync_base_before_health")):
        raise PipelineError("read-only base verification requires the election checkout")
    if not config.get("sync_base_before_health", False):
        return False

    base = str(config.get("base_branch") or "main")
    timeout = int(config.get("base_sync_timeout_seconds", 60))

    def git(*args: str):
        command = ["git", "-c", "maintenance.auto=false"]
        if verify_only:
            command.append("--no-optional-locks")
        command.extend(args)
        try:
            result = subprocess.run(
                command, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
                **({"cwd": working_dir} if working_dir is not None else {}),
            )
        except subprocess.TimeoutExpired as exc:
            raise PipelineError(
                f"cannot synchronize {base} before health: "
                f"git {args[0]} timed out after {timeout}s") from exc
        if result.returncode:
            detail = (result.stderr or result.stdout or "git command failed").strip()
            raise PipelineError(f"cannot synchronize {base} before health: {detail}")
        return result.stdout.strip()

    if verify_only:
        # Election already fast-forwarded this exact checkout. Recheck the
        # authoritative ref without fetching into the sandbox's protected .git.
        ref = f"refs/heads/{base}"
        live = git("ls-remote", "--exit-code", "--refs", "origin", ref)
        head = git("rev-parse", "--verify", "HEAD")
        if (not re.fullmatch("[0-9a-f]{40}", head) or live != f"{head}\t{ref}"
                or git("rev-parse", "--verify", f"refs/remotes/origin/{base}") != head):
            raise PipelineError("base differs from the remote or tracking ref; start a new election")

    branch = git("branch", "--show-current")
    if branch != base:
        raise PipelineError(
            f"cannot synchronize {base} before health: current branch is {branch or 'detached HEAD'}"
        )
    if git("status", "--porcelain", "--untracked-files=no"):
        raise PipelineError(
            f"cannot synchronize {base} before health: checkout has tracked changes"
        )
    if verify_only:
        if git("rev-parse", "--verify", "HEAD") != head:
            raise PipelineError("base moved during verification; start a new election")
        return True
    # The health contract only consumes the authoritative base branch. Fetching
    # and pruning every remote branch turns each gate into a repository-wide
    # ref scan, which is needlessly expensive on large/slow worktrees and can
    # make an otherwise healthy queue time out before the checker starts.
    git(
        "fetch", "--no-tags", "origin",
        f"+refs/heads/{base}:refs/remotes/origin/{base}",
    )
    git("merge", "--ff-only", f"origin/{base}")
    return True


def run_health(config: dict, *, config_path: str | None = None,
               working_dir: str | None = None, meter=None, verify_only=False) -> dict:
    synced_base = str(config.get("base_branch") or "main")
    synchronized = sync_base_before_health(config, working_dir=working_dir, verify_only=verify_only)
    if synchronized and config_path is not None:
        source_path = (str(Path(working_dir) / config_path)
                       if working_dir is not None and not Path(config_path).is_absolute()
                       else config_path)
        refreshed = load_config(source_path)
        refreshed_base = str(refreshed.get("base_branch") or "main")
        if refreshed_base != synced_base:
            raise PipelineError(
                "base branch changed while synchronizing pipeline config; rerun the command"
            )
        # The fast-forward can update pipelinectl.json itself. Keep the same
        # dictionary object so every decision after health (including lease
        # capabilities) observes the just-checked-out project contract.
        config.clear()
        config.update(refreshed)
    command = [str(value) for value in config["health_command"]]
    if meter is not None:
        command, working_dir = meter.health_command(command, working_dir)
    if command and command[0] in {"go", "go.exe"} and shutil.which(command[0]) is None:
        standard = Path(r"C:\Program Files\Go\bin\go.exe")
        if standard.exists():
            command[0] = str(standard)
    env = os.environ.copy()
    if env.get("PP_GH_EXE"):
        env.setdefault("GH_EXE", env["PP_GH_EXE"])
        gh_dir = str(Path(env["PP_GH_EXE"]).parent)
        path_parts = env.get("PATH", "").split(os.pathsep)
        if gh_dir and gh_dir not in path_parts:
            env["PATH"] = gh_dir + os.pathsep + env.get("PATH", "")
    timeout = int(config.get("health_timeout_seconds", 300))
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="strict", env=env, timeout=timeout,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}),
            **({"cwd": working_dir} if working_dir is not None else {}),
        )
    except subprocess.TimeoutExpired as exc:
        raise PipelineError(
            f"health command timed out after {timeout}s") from exc
    if result.returncode not in (0, 1):
        raise PipelineError((result.stderr or result.stdout or "health command failed").strip())
    try:
        if meter is not None:
            return meter.health_result(result.stdout)
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        # ``go run`` returns 1 when the wrapped health binary exits non-zero.
        # That overlaps with the checker's documented health-status exit code,
        # so JSON is still authoritative when present. If the wrapper instead
        # produced no usable JSON, preserve its diagnostic (notably GitHub 403
        # and rate-limit details) rather than hiding it behind a parser error.
        detail = (result.stderr or "").strip()
        if result.returncode and detail:
            raise PipelineError(detail) from exc
        raise PipelineError(f"health command returned invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise PipelineError("health command must return a JSON object")
    return value


def timeline_pass(gh: GitHub, config: dict, number: int) -> dict:
    owner, name = config["repository"].split("/", 1)
    cursor = None
    seen = set()
    edges = []
    header = None
    while True:
        payload = gh.graphql_page(owner, name, number, cursor)
        if not isinstance(payload, dict) or payload.get("errors"):
            raise PipelineError("timeline query returned errors or partial data")
        data = payload.get("data")
        repo = data.get("repository") if isinstance(data, dict) else None
        pr = repo.get("pullRequest") if isinstance(repo, dict) else None
        if not isinstance(pr, dict):
            raise PipelineError(f"PR #{number} not found")
        connection = pr.get("timelineItems")
        if (not isinstance(connection, dict) or not isinstance(connection.get("edges"), list)
                or not isinstance(connection.get("pageInfo"), dict)
                or type(connection["pageInfo"].get("hasNextPage")) is not bool):
            raise PipelineError("timeline pagination metadata is incomplete")
        current = {key: pr.get(key) for key in (
            "headRefOid", "baseRefOid", "baseRefName", "state", "isDraft",
        )}
        labels = pr.get("labels")
        if (not isinstance(labels, dict) or not isinstance(labels.get("nodes"), list)
                or not all(isinstance(node, dict) and isinstance(node.get("name"), str) for node in labels["nodes"])
                or not isinstance(labels.get("pageInfo"), dict)
                or type(labels["pageInfo"].get("hasNextPage")) is not bool):
            raise PipelineError("timeline label projection is incomplete")
        current["labels"] = sorted(node["name"] for node in labels["nodes"])
        current["labelsComplete"] = not labels["pageInfo"]["hasNextPage"]
        current["updatedAt"] = connection.get("updatedAt")
        if header is None:
            header = current
        elif header != current:
            raise PipelineError("PR changed while timeline was paginated")
        edges.extend(connection["edges"])
        if not connection["pageInfo"]["hasNextPage"]:
            return {**header, "edges": edges}
        cursor = connection["pageInfo"].get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen or not connection["edges"]:
            raise PipelineError("timeline pagination did not advance")
        seen.add(cursor)


def stable_timeline(gh: GitHub, config: dict, number: int) -> dict:
    first = timeline_pass(gh, config, number)
    second = timeline_pass(gh, config, number)
    if canonical(first) != canonical(second):
        raise PipelineError("timeline changed between stable reads")
    return first


def comment_id(node: dict) -> int | None:
    value = node.get("fullDatabaseId")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def epoch(snapshot: dict, trusted: str) -> dict:
    head = snapshot.get("headRefOid")
    candidates = []
    for index, edge in enumerate(snapshot["edges"]):
        node = edge.get("node") or {}
        kind = node.get("__typename")
        if kind == "PullRequestCommit" and (node.get("commit") or {}).get("oid") == head:
            candidates.append((index, edge))
        elif kind == "HeadRefForcePushedEvent" and (node.get("afterCommit") or {}).get("oid") == head:
            candidates.append((index, edge))
        elif kind == "HeadRefRestoredEvent" and head:
            candidates.append((index, edge))
    if not candidates:
        raise PipelineError("current HEAD has no server timeline anchor")
    anchor_index, anchor = candidates[-1]
    for index, edge in enumerate(snapshot["edges"][anchor_index + 1:], anchor_index + 1):
        node = edge.get("node") or {}
        if (node.get("__typename") == "IssueComment" and
                (node.get("author") or {}).get("login") == trusted and
                node.get("lastEditedAt") is None and has_review_again(node.get("body") or "")):
            anchor_index, anchor = index, edge
    node = anchor["node"]
    anchor_id = node.get("id")
    if not anchor_id:
        raise PipelineError("epoch anchor has no node id")
    epoch_hash = hashlib.sha256(
        f"pp-review-epoch-v1\nhead={head}\nanchor-node={anchor_id}\n".encode("ascii")
    ).hexdigest()
    return {"anchor_index": anchor_index, "anchor_id": anchor_id,
            "anchor_cursor": anchor["cursor"], "hash": epoch_hash,
            "edges": snapshot["edges"][anchor_index + 1:]}


def validate_common(snapshot: dict, config: dict, data: dict) -> None:
    if snapshot.get("state") != "OPEN" or snapshot.get("baseRefName") != config["base_branch"]:
        raise PipelineError("PR is not open against the configured base branch")
    if snapshot.get("isDraft") is not False:
        raise PipelineError("draft state is unknown or PR is still a draft")
    if not snapshot.get("labelsComplete"):
        raise PipelineError("more than 100 labels; cannot prove gate")
    if data and snapshot.get("headRefOid") != data.get("head"):
        raise PipelineError("PR HEAD changed")


def validate_epoch_safety(info: dict, trusted: str) -> None:
    dangerous = {"HeadRefForcePushedEvent", "HeadRefDeletedEvent", "HeadRefRestoredEvent",
                 "BaseRefChangedEvent", "BaseRefForcePushedEvent", "BaseRefDeletedEvent",
                 "CommentDeletedEvent", "MergedEvent", "PullRequestCommit"}
    for edge in info["edges"]:
        node = edge.get("node") or {}
        if node.get("__typename") in dangerous:
            raise PipelineError(f"unsupported epoch event: {node.get('__typename')}")
        if (node.get("__typename") == "IssueComment" and
                (node.get("author") or {}).get("login") == trusted and
                node.get("lastEditedAt") is not None):
            raise PipelineError("trusted comment was edited in current epoch")


def review_gate(snapshot: dict, config: dict, lease: dict, *, require_outcome: str | None = None) -> dict:
    validate_common(snapshot, config, lease)
    labels = set(snapshot["labels"])
    # ``ship`` is a sticky human intent: merge this exact HEAD if its review
    # succeeds.  It may be applied while REVIEW is still publishing its
    # claim/completion transaction, so it must not hide the PR from REVIEW.
    if labels & {"hold", "manual"}:
        raise PipelineError("review routing gate closed")
    info = epoch(snapshot, config["trusted_account"])
    validate_epoch_safety(info, config["trusted_account"])
    if info["hash"] != lease["epoch"] or info["anchor_id"] != lease["anchor"]:
        raise PipelineError("review epoch changed")
    explicit = validated_explicit_review_grant(snapshot, config, lease, info)
    if "needs-decision" in labels and not explicit:
        raise PipelineError("review routing gate closed")
    if require_outcome and require_outcome not in labels:
        raise PipelineError(f"outcome label {require_outcome} disappeared")
    return info


def committed_review_depth(snapshot: dict, trusted: str) -> int:
    """Count unique immutable claim-bound review completions in the full timeline."""
    review_ids = set()
    for edge in snapshot.get("edges", []):
        node = edge.get("node") or {}
        if (node.get("__typename") != "IssueComment" or
                (node.get("author") or {}).get("login") != trusted or
                node.get("lastEditedAt") is not None):
            continue
        match = COMPLETE.fullmatch((node.get("body") or "").strip())
        if match:
            review_ids.add(int(match.group(2)))
    return len(review_ids)


def explicit_full_current_review_grant(snapshot: dict, config: dict, info: dict) -> dict | None:
    """Bind one trusted immutable request to its actual prior current-HEAD proof.

    Lifetime depth is preserved. A request before the current HEAD, before its
    completed review, or without that review's claim-bound proof grants nothing.
    This fact only admits a new full audit; it supplies no positive review proof.
    """
    index = info["anchor_index"]
    node = snapshot["edges"][index].get("node") or {}
    trusted = config["trusted_account"]
    if (node.get("__typename") != "IssueComment"
            or (node.get("author") or {}).get("login") != trusted
            or node.get("lastEditedAt") is not None
            or not has_review_again(node.get("body") or "")):
        return None
    before = dict(snapshot, edges=snapshot["edges"][:index])
    previous = epoch(before, trusted)
    validate_epoch_safety(previous, trusted)
    established = proof(previous, snapshot["headRefOid"], trusted)
    if established is None:
        return None
    return {"version": 1, "head": snapshot["headRefOid"], "epoch": info["hash"],
            "anchor": info["anchor_id"], "depth": committed_review_depth(snapshot, trusted),
            "prior_proof": digest(established)}


def validated_explicit_review_grant(snapshot: dict, config: dict, lease: dict, info: dict) -> bool:
    explicit = lease.get("explicit_full_current_review")
    if explicit is None:
        return False
    if (lease.get("completion_gate") != "target-v1"
            or explicit != explicit_full_current_review_grant(snapshot, config, info)):
        raise PipelineError("explicit full current review grant changed")
    return True


def content_review_target_gate(snapshot: dict, config: dict, lease: dict) -> dict:
    """Prove a leased ordinary REVIEW locally, without rereading other PRs."""
    info = review_gate(snapshot, config, lease)
    labels = set(snapshot["labels"])
    explicit = validated_explicit_review_grant(snapshot, config, lease, info)
    if "changes-requested" in labels and not explicit:
        raise PipelineError("content REVIEW target entered the FIX route")
    depth = committed_review_depth(snapshot, config["trusted_account"])
    if depth != int(lease.get("depth", -1)) or (depth >= 2 and not explicit):
        raise PipelineError("review depth changed or requires human escalation")
    _require_clean_review_epoch(info, config)
    return info


def _require_clean_review_epoch(info, config):
    for _index, _edge, node in comments(info, config["trusted_account"]):
        body = (node.get("body") or "").strip()
        if (REVIEW.search(body) or CLAIM.fullmatch(body) or
                COMPLETE.fullmatch(body) or BASE_SYNC.search(body)):
            raise PipelineError("content REVIEW target contains recovery/protocol state")


def comments(info: dict, trusted: str):
    return [(index, edge, edge["node"]) for index, edge in enumerate(info["edges"])
            if (edge.get("node") or {}).get("__typename") == "IssueComment"
            and ((edge["node"].get("author") or {}).get("login") == trusted)
            and edge["node"].get("lastEditedAt") is None]


def proof(info: dict, head: str, trusted: str) -> dict | None:
    by_id = {comment_id(node): (index, node) for index, _edge, node in comments(info, trusted)}
    claims = []
    completions = []
    for index, _edge, node in comments(info, trusted):
        body = (node.get("body") or "").strip()
        match = CLAIM.fullmatch(body)
        if match and match.group(1) == head and match.group(3) == info["hash"]:
            claims.append((index, comment_id(node), int(match.group(2)), node))
        match = COMPLETE.fullmatch(body)
        if match and match.group(1) == head and match.group(4) == info["hash"]:
            completions.append((index, comment_id(node), int(match.group(2)), int(match.group(3)), node))
    if not claims:
        return None
    winner = min(claims, key=lambda item: (item[0], item[1] or 0))
    for item in completions:
        index, completion_id, review_id, claim_id, completion_node = item
        if claim_id != winner[1] or review_id != winner[2] or index <= winner[0]:
            continue
        review_item = by_id.get(review_id)
        if not review_item or review_item[0] >= winner[0]:
            continue
        match = REVIEW.search(review_item[1].get("body") or "")
        if not match or match.group(1) != head:
            continue
        return {"review_id": review_id, "review_node": review_item[1].get("id"),
                "claim_id": claim_id, "claim_node": winner[3].get("id"),
                "completion_id": completion_id, "completion_node": completion_node.get("id"),
                "outcome": match.group(2), "completion_index": index}
    return None


def trusted_ship_authorized(info: dict, trusted: str) -> bool:
    """Accept the latest trusted ship transition anywhere in this HEAD epoch.

    The canonical review proof is checked separately.  Requiring the label
    event to occur after the final completion comment created a UI race: a
    human could set ship after seeing the reviewed result but before the worker
    finished its bookkeeping.  The epoch anchor still binds this permission to
    the current HEAD, and a later unlabel or foreign label remains invalid.
    """
    transitions = []
    for index, edge in enumerate(info["edges"]):
        node = edge.get("node") or {}
        if (node.get("__typename") in {"LabeledEvent", "UnlabeledEvent"} and
                (node.get("label") or {}).get("name") == "ship"):
            transitions.append((index, node))
    if not transitions:
        return False
    latest = transitions[-1][1]
    return (latest.get("__typename") == "LabeledEvent" and
            (latest.get("actor") or {}).get("login") == trusted)


def current_ship_authorized(gh, config, number, snapshot, *, info=None, intent=None):
    """One live ship gate: current sticky event or full canonical provenance.

    This recovers only ship intent for an independently CURRENT reviewed HEAD.
    The ordinary proof dict/digest, route election, CI and mutation fences stay
    unchanged. Experimental old-review carry is neither consulted nor enabled.
    """
    from .merge_ship_authorization import (
        ShipAuthorizationError, current_lineage_candidate, resolve_current_ship_facts)
    trusted = config['trusted_account']
    info = epoch(snapshot, trusted) if info is None else info
    validate_epoch_safety(info, trusted)
    if ('ship' not in snapshot['labels']
            or set(snapshot['labels']) & {'hold','manual','needs-decision','changes-requested'}):
        return False
    if trusted_ship_authorized(info, trusted):
        return True
    candidate = current_lineage_candidate(snapshot, trusted)
    current = proof(info, snapshot['headRefOid'], trusted)
    if not candidate or not current or current['outcome'] != 'reviewed':
        return False
    repo = config['repository']
    pr = gh.json('api', f'repos/{repo}/pulls/{number}')
    if pr.get('number') != number:
        return False
    main = gh.json('api', f"repos/{repo}/git/ref/heads/{config['base_branch']}")
    main_head = (main.get('object') or {}).get('sha')
    if (not isinstance(main_head, str) or not re.fullmatch(r'[0-9a-f]{40}', main_head)
            or main.get('ref') != f"refs/heads/{config['base_branch']}"
            or (main.get('object') or {}).get('type') != 'commit'):
        return False
    commits = {hop['head']: gh.json('api', f"repos/{repo}/git/commits/{hop['head']}")
               for hop in candidate['hops']}
    ancestry = {base: gh.json('api', f"repos/{repo}/compare/{base}...{main_head}")
                for base in dict.fromkeys(hop['base'] for hop in candidate['hops'])
                if base != main_head}
    # These graph/identity reads can wait on the network. Re-observe the full
    # stable timeline after them; a new revocation/override must not be hidden
    # by the earlier snapshot while this provenance path was doing extra work.
    if digest(stable_timeline(gh, config, number)) != digest(snapshot):
        return False
    # PR baseRefOid is historical metadata, so a stable PR timeline alone
    # cannot reveal that protected main moved during these slow graph reads.
    if digest(gh.json('api', f"repos/{repo}/git/ref/heads/{config['base_branch']}")) != digest(main):
        return False
    try:
        resolve_current_ship_facts(sys.modules[__name__], config, snapshot, pr,
                                   commits[snapshot['headRefOid']], main,
                                   cleanup_intent=intent, commits=commits, ancestry=ancestry)
    except ShipAuthorizationError:
        return False
    return True


def post_comment(gh: GitHub, config: dict, number: int, body: str) -> dict:
    value = gh.json("api", f"repos/{config['repository']}/issues/{number}/comments",
                    "--method", "POST", "--input", "-", input_value={"body": body})
    if value.get("body") != body or (value.get("user") or {}).get("login") != config["trusted_account"]:
        raise PipelineError("posted comment failed exact UTF-8/author verification")
    return value


def add_label(gh: GitHub, config: dict, number: int, label: str) -> None:
    value = gh.json("api", f"repos/{config['repository']}/issues/{number}/labels",
                    "--method", "POST", "--input", "-", input_value={"labels": [label]})
    if label not in [item.get("name") for item in value]:
        raise PipelineError(f"label {label} was not confirmed")


def remove_label(gh: GitHub, config: dict, number: int, label: str) -> None:
    gh.run("api", "--method", "DELETE",
           f"repos/{config['repository']}/issues/{number}/labels/{label}", allow=(0, 1))


def same_repo_closing_issues(body: str, repository: str) -> list[int]:
    owner, name = repository.split("/", 1)
    result = set()
    for match in LINKED.finditer(body or ""):
        ref_owner, ref_name, number = match.groups()
        if ref_owner and (ref_owner.lower() != owner.lower() or ref_name.lower() != name.lower()):
            continue
        result.add(int(number))
    return sorted(result)


def repository_comments(
        gh: GitHub, config: dict, *, since: str | None = None) -> list[dict]:
    order = "created" if since is None else "updated"
    query = (
        f"repos/{config['repository']}/issues/comments"
        f"?per_page=100&sort={order}&direction=asc"
    )
    if since is not None:
        query += f"&since={quote(since, safe=':-TZ')}"
    arguments = ("api", "--paginate", query, "--jq", ".[]")
    if since is None:
        raw = gh.run(
            *arguments,
            timeout_seconds=int(config.get(
                "merge_comment_backfill_timeout_seconds", 900)),
        )
    else:
        raw = gh.run(*arguments)
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def parse_merge_intent(comment: dict, config: dict) -> dict | None:
    if (comment.get("user") or {}).get("login") != config["trusted_account"]:
        return None
    if comment.get("created_at") != comment.get("updated_at"):
        return None
    match = MERGE_CLEANUP_INTENT.fullmatch((comment.get("body") or "").strip())
    issue_match = ISSUE_URL_NUMBER.search(comment.get("issue_url") or "")
    if not match or not issue_match:
        return None
    issues = [] if match.group(4) == "none" else [int(value) for value in match.group(4).split(",")]
    return {
        "id": int(comment["id"]),
        "number": int(issue_match.group(1)),
        "head": match.group(1),
        "proof_sha256": match.group(2),
        "body_sha256": match.group(3),
        "issues": issues,
        "body": (comment.get("body") or "").strip(),
    }


def parse_merge_done(comment: dict, config: dict) -> dict | None:
    if (comment.get("user") or {}).get("login") != config["trusted_account"]:
        return None
    if comment.get("created_at") != comment.get("updated_at"):
        return None
    match = MERGE_CLEANUP_DONE.fullmatch((comment.get("body") or "").strip())
    issue_match = ISSUE_URL_NUMBER.search(comment.get("issue_url") or "")
    if not match or not issue_match:
        return None
    return {"id": int(comment["id"]), "intent": int(match.group(1)),
            "head": match.group(2), "merge": match.group(3),
            "number": int(issue_match.group(1))}


def _merge_comment_index_path(config: dict) -> Path:
    configured = os.environ.get("PP_PIPELINE_STATE_DIR")
    if configured:
        directory = Path(configured)
    else:
        data_dir = Path(os.environ.get("PP_DATA_DIR", Path.home() / ".promptpilot"))
        directory = data_dir / "pipelinectl-state"
    identity = canonical({
        "repository": config["repository"],
        "trusted_account": config["trusted_account"],
    })
    name = hashlib.sha256(identity).hexdigest()
    return directory / f"merge-comments-{name}.json"


@contextmanager
def _locked_merge_comment_index(config: dict):
    """Serialize the repository comment mirror without touching scheduler DB.

    The lock deliberately covers the authoritative GitHub read.  That makes
    two local pipelinectl processes converge on one ordered marker stream and,
    more importantly, prevents either one from publishing a second merge
    intent while the other is refreshing the single-flight barrier.
    """
    state_path = _merge_comment_index_path(config)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    with lock_path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield state_path
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield state_path
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _parse_github_timestamp(value, *, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise PipelineError(f"repository comment has invalid {field}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PipelineError(f"repository comment has invalid {field}") from exc
    if parsed.tzinfo is None:
        raise PipelineError(f"repository comment has invalid {field}")
    return parsed.astimezone(timezone.utc)


def _format_github_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_merge_comment_index(config: dict) -> dict:
    return {
        "version": MERGE_COMMENT_INDEX_VERSION,
        "repository": config["repository"],
        "trusted_account": config["trusted_account"],
        "initialized": False,
        "checkpoint": None,
        "intents": {},
        "done": {},
    }


def _validate_cached_intent(value: dict, key: str) -> None:
    if not isinstance(value, dict) or str(value.get("id")) != key:
        raise PipelineError("merge comment index contains an invalid intent")
    if (type(value.get("id")) is not int or type(value.get("number")) is not int
            or value["id"] <= 0 or value["number"] <= 0
            or not isinstance(value.get("body"), str)):
        raise PipelineError("merge comment index contains an invalid intent")
    match = MERGE_CLEANUP_INTENT.fullmatch(value["body"])
    issues = value.get("issues")
    if (not match or not isinstance(issues, list)
            or any(type(item) is not int or item <= 0 for item in issues)):
        raise PipelineError("merge comment index contains an invalid intent")
    parsed_issues = ([] if match.group(4) == "none"
                     else [int(item) for item in match.group(4).split(",")])
    if (value.get("head") != match.group(1)
            or value.get("proof_sha256") != match.group(2)
            or value.get("body_sha256") != match.group(3)
            or issues != parsed_issues):
        raise PipelineError("merge comment index contains an invalid intent")


def _validate_cached_done(value: dict, key: str) -> None:
    if (not isinstance(value, dict) or str(value.get("id")) != key
            or type(value.get("id")) is not int
            or type(value.get("intent")) is not int
            or type(value.get("number")) is not int
            or value["id"] <= 0 or value["intent"] <= 0 or value["number"] <= 0
            or not isinstance(value.get("head"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", value["head"])
            or not isinstance(value.get("merge"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", value["merge"])):
        raise PipelineError("merge comment index contains an invalid completion")


def _load_merge_comment_index(path: Path, config: dict) -> dict:
    if not path.exists():
        return _new_merge_comment_index(config)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PipelineError(f"merge comment index is unreadable: {exc}") from exc
    if (not isinstance(value, dict)
            or value.get("version") != MERGE_COMMENT_INDEX_VERSION
            or value.get("repository") != config["repository"]
            or value.get("trusted_account") != config["trusted_account"]
            or type(value.get("initialized")) is not bool
            or not isinstance(value.get("intents"), dict)
            or not isinstance(value.get("done"), dict)):
        raise PipelineError("merge comment index has an invalid identity or schema")
    checkpoint = value.get("checkpoint")
    if checkpoint is not None:
        _parse_github_timestamp(checkpoint, field="checkpoint")
    for key, intent in value["intents"].items():
        _validate_cached_intent(intent, key)
    for key, done in value["done"].items():
        _validate_cached_done(done, key)
    return value


def _write_merge_comment_index(path: Path, value: dict) -> None:
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(temporary, flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _merge_comment_scan_since(state: dict) -> str | None:
    checkpoint = state.get("checkpoint")
    if not state.get("initialized") or checkpoint is None:
        return None
    parsed = _parse_github_timestamp(checkpoint, field="checkpoint")
    return _format_github_timestamp(
        parsed - timedelta(seconds=MERGE_COMMENT_SCAN_OVERLAP_SECONDS))


def _apply_merge_comments(
        state: dict, comments_value: list[dict], config: dict) -> None:
    normalized = []
    for comment in comments_value:
        if not isinstance(comment, dict) or type(comment.get("id")) is not int:
            raise PipelineError("repository comment response is malformed")
        updated = _parse_github_timestamp(comment.get("updated_at"), field="updated_at")
        _parse_github_timestamp(comment.get("created_at"), field="created_at")
        normalized.append((updated, int(comment["id"]), comment))
    # A comment can move between REST pages when it is edited during a scan.
    # Sorting with an explicit scalar key keeps such duplicate IDs harmless;
    # comparing the response dictionaries themselves would raise TypeError
    # when both copies share the same second-resolution timestamp.
    for updated, comment_id, comment in sorted(
            normalized, key=lambda item: (item[0], item[1])):
        key = str(comment_id)
        # An edit is delivered again by the updated-time delta.  Remove the
        # previous interpretation first so an edited service marker can never
        # remain authoritative in the durable mirror.
        state["intents"].pop(key, None)
        state["done"].pop(key, None)
        intent = parse_merge_intent(comment, config)
        done = parse_merge_done(comment, config)
        if intent is not None:
            state["intents"][key] = intent
        if done is not None:
            state["done"][key] = done


def _pending_from_merge_comment_index(state: dict) -> list[dict]:
    completed = {
        (done["intent"], done["number"], done["head"])
        for done in state["done"].values()
    }
    return sorted(
        (intent for intent in state["intents"].values()
         if (intent["id"], intent["number"], intent["head"]) not in completed),
        key=lambda item: item["id"],
    )


def recent_quiet_merge_comment_index(config: dict, *, max_age_seconds: int) -> bool:
    """Back off polling only after a recent complete scan with no open intent."""
    path = _merge_comment_index_path(config)
    if not path.is_absolute():
        return False
    state = _load_merge_comment_index(path, config)
    if not state["initialized"] or state["checkpoint"] is None:
        return False
    checkpoint = _parse_github_timestamp(state["checkpoint"], field="checkpoint")
    return (0 <= (_utc_now() - checkpoint).total_seconds() < max_age_seconds
            and not _pending_from_merge_comment_index(state))


def _sync_merge_comment_index(gh: GitHub, config: dict, state: dict) -> None:
    # Capture the watermark before issuing the first page.  A full backfill can
    # take many minutes; advancing to max(updated_at) from its eventual result
    # could skip a marker that appeared early in pagination but was not part of
    # that page chain.  The next scan starts from this time minus the clock-skew
    # overlap, independently of how long the completed scan took.
    scan_started_at = _utc_now()
    since = _merge_comment_scan_since(state)
    comments_value = repository_comments(gh, config, since=since)
    _apply_merge_comments(state, comments_value, config)
    state["checkpoint"] = _format_github_timestamp(scan_started_at)
    state["initialized"] = True


def _record_merge_comment(gh: GitHub, config: dict, comment: dict) -> None:
    """Record a directly returned GitHub marker without advancing scan truth.

    A POST response is canonical for that one comment, but it does not prove
    that the repository listing has exposed every concurrent comment yet.  The
    checkpoint therefore advances only from a completed listing scan.
    """
    with _locked_merge_comment_index(config) as path:
        state = _load_merge_comment_index(path, config)
        _sync_merge_comment_index(gh, config, state)
        _apply_merge_comments(state, [comment], config)
        _write_merge_comment_index(path, state)


def pending_merge_intents(gh: GitHub, config: dict) -> list[dict]:
    with _locked_merge_comment_index(config) as path:
        state = _load_merge_comment_index(path, config)
        _sync_merge_comment_index(gh, config, state)
        _write_merge_comment_index(path, state)
        return _pending_from_merge_comment_index(state)


def reserve_merge_intent(gh: GitHub, config: dict, number: int,
                         marker: str, *, before_post=None) -> tuple[dict | None, list[dict]]:
    """Publish one intent under the same lock as the canonical delta scan.

    Returning ``None`` means an earlier intent already owns the integration
    lane.  Marker ordering is always the GitHub comment database id, matching
    the former full-history implementation.
    """
    with _locked_merge_comment_index(config) as path:
        state = _load_merge_comment_index(path, config)
        _sync_merge_comment_index(gh, config, state)
        pending = _pending_from_merge_comment_index(state)
        if pending:
            _write_merge_comment_index(path, state)
            return None, pending

        if before_post is not None:
            before_post()
        posted = post_comment(gh, config, number, marker)
        intent = parse_merge_intent(posted, config)
        if intent is None or intent["number"] != number:
            raise PipelineError("posted merge cleanup intent is not canonical")
        _apply_merge_comments(state, [posted], config)

        # Refresh once more while still holding the local publisher lock.  The
        # POST itself is inserted directly, while the unchanged checkpoint
        # keeps any not-yet-visible concurrent GitHub marker discoverable on a
        # later invocation instead of assuming eventual listing visibility.
        _sync_merge_comment_index(gh, config, state)
        pending = _pending_from_merge_comment_index(state)
        _write_merge_comment_index(path, state)
        if not pending or pending[0]["id"] != intent["id"]:
            return None, pending
        return intent, pending


def exact_merge_intent_index(snapshot: dict, config: dict, intent: dict) -> int:
    """Locate the immutable GitHub marker in a stable PR timeline."""
    if (not isinstance(intent, dict) or type(intent.get("id")) is not int
            or type(intent.get("number")) is not int
            or intent["id"] <= 0 or intent["number"] <= 0):
        raise PipelineError("invalid merge cleanup intent identity")
    matches = []
    for index, edge in enumerate(snapshot.get("edges") or []):
        node = edge.get("node") or {}
        if (node.get("__typename") == "IssueComment"
                and comment_id(node) == intent.get("id")
                and node.get("body") == intent.get("body")
                and (node.get("author") or {}).get("login") == config["trusted_account"]
                and node.get("lastEditedAt") is None):
            # A caller-supplied lease is not authority for the marker's fields.
            # Reconstruct them from the immutable server body, as for REST discovery.
            created = node.get("createdAt")
            if not isinstance(created, str) or not created:
                continue
            parsed = parse_merge_intent({
                "id": comment_id(node), "body": node["body"],
                "user": {"login": (node.get("author") or {}).get("login")},
                "created_at": created, "updated_at": created,
                "issue_url": f"https://api.github.com/repos/{config['repository']}/issues/{intent['number']}",
            }, config)
            if parsed is None or any(intent.get(key) != value for key, value in parsed.items()):
                continue
            matches.append(index)
    if len(matches) != 1:
        raise PipelineError(
            "merge cleanup intent is missing or edited in GraphQL timeline")
    return matches[0]


def remove_in_work_from_closed_issue(gh: GitHub, config: dict, number: int) -> bool:
    path = f"repos/{config['repository']}/issues/{number}"
    issue = gh.json("api", path)
    labels = {item.get("name") for item in issue.get("labels", [])}
    if issue.get("state") != "closed":
        raise PipelineError(f"closing issue #{number} is not closed after merge")
    if "in-work" not in labels:
        return False
    remove_label(gh, config, number, "in-work")
    confirmed = gh.json("api", path)
    if "in-work" in {item.get("name") for item in confirmed.get("labels", [])}:
        raise PipelineError(f"in-work removal was not confirmed for issue #{number}")
    return True


def finish_plan_handoff(gh: GitHub, config: dict, pr_number: int, body: str) -> dict | None:
    """Return an issue to FIX after its reviewed plan PR was merged."""
    match = PLAN_LINK.search(body or "")
    if not match:
        return None
    issue_number, plan_path = int(match.group(1)), match.group(2)
    issue = gh.json("api", f"repos/{config['repository']}/issues/{issue_number}")
    labels = {item.get("name") for item in issue.get("labels", [])}
    if issue.get("state") != "open" or "approved" not in labels:
        raise PipelineError(f"plan issue #{issue_number} is not open and approved")
    marker = (f"План `{plan_path}` влит через PR #{pr_number}; заявка возвращена в FIX.\n"
              f"<!-- pp:plan-ready issue={issue_number} pr={pr_number} path={plan_path} -->")
    raw = gh.run("api", "--paginate",
                 f"repos/{config['repository']}/issues/{issue_number}/comments?per_page=100",
                 "--jq", ".[]")
    issue_comments = [json.loads(line) for line in raw.splitlines() if line.strip()]
    marker_exists = any(
        (item.get("user") or {}).get("login") == config["trusted_account"]
        and item.get("created_at") == item.get("updated_at")
        and item.get("body") == marker
        for item in issue_comments
    )
    if not marker_exists:
        if "plan-in-review" not in labels:
            raise PipelineError(f"plan issue #{issue_number} has no recoverable plan-in-review marker")
        post_comment(gh, config, issue_number, marker)
    if "ready-fix" not in labels:
        add_label(gh, config, issue_number, "ready-fix")
    if "plan-in-review" in labels:
        remove_label(gh, config, issue_number, "plan-in-review")
    if "needs-decision" in labels:
        remove_label(gh, config, issue_number, "needs-decision")
    return {"issue": issue_number, "path": plan_path}


def validate_merged_intent(gh: GitHub, config: dict, intent: dict) -> tuple[dict, str]:
    pr = gh.json("api", f"repos/{config['repository']}/pulls/{intent['number']}")
    head = (pr.get("head") or {}).get("sha")
    base = (pr.get("base") or {}).get("ref")
    merge_sha = pr.get("merge_commit_sha")
    body = pr.get("body") or ""
    if (pr.get("state") != "closed" or pr.get("merged") is not True or
            head != intent["head"] or base != config["base_branch"] or
            not re.fullmatch(r"[0-9a-f]{40}", merge_sha or "")):
        raise PipelineError(f"PR #{intent['number']} is not the exact merged cleanup target")
    if hashlib.sha256(body.encode("utf-8")).hexdigest() != intent["body_sha256"]:
        raise PipelineError("merged PR body changed after cleanup intent")
    if same_repo_closing_issues(body, config["repository"]) != intent["issues"]:
        raise PipelineError("closing issue set no longer matches cleanup intent")

    snapshot = stable_timeline(gh, config, intent["number"])
    if (snapshot.get("state") != "MERGED" or snapshot.get("baseRefName") != config["base_branch"]
            or not snapshot.get("labelsComplete")):
        raise PipelineError("merged GraphQL snapshot does not match cleanup target")
    intent_index = exact_merge_intent_index(snapshot, config, intent)
    merged_events = []
    forbidden = {"PullRequestCommit", "HeadRefForcePushedEvent", "HeadRefRestoredEvent",
                 "BaseRefChangedEvent", "BaseRefForcePushedEvent", "BaseRefDeletedEvent",
                 "CommentDeletedEvent"}
    for index, edge in enumerate(snapshot["edges"]):
        node = edge.get("node") or {}
        if index > intent_index:
            if node.get("__typename") in forbidden:
                raise PipelineError(f"unsupported event after merge cleanup intent: {node.get('__typename')}")
            if node.get("__typename") == "MergedEvent":
                merged_events.append((index, (node.get("commit") or {}).get("oid")))
    matching = [value for index, value in merged_events if index > intent_index and value == merge_sha]
    if len(matching) != 1:
        raise PipelineError("cleanup intent is not followed by one matching merged event")

    proof_snapshot = dict(snapshot)
    proof_snapshot["headRefOid"] = intent["head"]
    established = merge_review_proof(gh, config, intent['number'], proof_snapshot, merged=True)
    if ((not established or digest(established) != intent["proof_sha256"])
            and not _carry_intent_matches(gh, config, snapshot, intent, intent_index)):
        raise PipelineError("review proof no longer matches merge cleanup intent")
    return pr, merge_sha


def recover_merge_cleanup(gh: GitHub, config: dict, intent: dict) -> dict:
    ensure_identity(gh, config)
    # REST can report a successful merge a fraction earlier than the GraphQL
    # timeline exposes its MergedEvent. Retry only that transient observation;
    # every actual invariant violation remains fail-closed on the first read.
    for attempt in range(3):
        try:
            pr, merge_sha = validate_merged_intent(gh, config, intent)
            break
        except PipelineError as exc:
            transient = (
                "matching merged event" in str(exc)
                or "merged GraphQL snapshot" in str(exc)
            )
            if not transient or attempt == 2:
                raise
            time.sleep(0.5 * (attempt + 1))
    removed = []
    for issue in intent["issues"]:
        if remove_in_work_from_closed_issue(gh, config, issue):
            removed.append(issue)
    plan_ready = finish_plan_handoff(gh, config, intent["number"], pr.get("body") or "")

    pr_issue_path = f"repos/{config['repository']}/issues/{intent['number']}"
    pr_issue = gh.json("api", pr_issue_path)
    if "ship" in {item.get("name") for item in pr_issue.get("labels", [])}:
        remove_label(gh, config, intent["number"], "ship")
        confirmed = gh.json("api", pr_issue_path)
        if "ship" in {item.get("name") for item in confirmed.get("labels", [])}:
            raise PipelineError("ship removal was not confirmed after merge")

    done_body = (f"{MERGE_DONE_MESSAGE}\n"
                 f"<!-- pp:merge-cleanup-done intent={intent['id']} "
                 f"head={intent['head']} merge={merge_sha} -->")
    raw = gh.run("api", "--paginate",
                 f"repos/{config['repository']}/issues/{intent['number']}/comments?per_page=100",
                 "--jq", ".[]")
    pr_comments = [json.loads(line) for line in raw.splitlines() if line.strip()]
    done_comment = next((
        item for item in pr_comments
        if (item.get("user") or {}).get("login") == config["trusted_account"]
        and item.get("created_at") == item.get("updated_at")
        and (item.get("body") or "").strip() == done_body
    ), None)
    if done_comment is None:
        done_comment = post_comment(gh, config, intent["number"], done_body)
    _record_merge_comment(gh, config, done_comment)
    return {"action": "completed", "stage": "merge-cleanup", "number": intent["number"],
            "head": intent["head"], "merge_sha": merge_sha,
            "in_work_removed": removed, "plan_ready": plan_ready}


def ensure_identity(gh: GitHub, config: dict) -> None:
    identity = gh.json("api", "user")
    if identity.get("login") != config["trusted_account"]:
        raise PipelineError(f"authenticated as {identity.get('login')}, expected {config['trusted_account']}")


def capabilities(config: dict) -> dict:
    return {"protocol": "promptpilot-pipelinectl-v1", "repository": config["repository"],
            "stages": {"review": "content-or-integration",
                       "merge": "clean-ordinary-with-cleanup-recovery",
                       "fix": "signed-target-repository-gates" if config.get(
                           "parallel_fix_enabled") else "off"},
            "review_completion_gate": config.get("review_completion_gate", "health"),
            "fallback_handoff": config.get("fallback_handoff", "legacy"),
            "target_reservations": "sqlite-task-lease-v1",
            "parallel_fix_election": "disabled-by-default" if not config.get(
                "parallel_fix_enabled") else "signed-target-v1",
            "merge_admission_progress": "promptpilot-merge-admission-progress-v1",
            "native_source_refresh": "existing-admitted-task-insights-v1",
            # Opt-in, not yet enabled in production (issue #42).
            "base_sync_merge": "experimental" if config.get("base_sync_merge") else "off",
            "base_sync_carry": "experimental" if config.get("base_sync_carry") else "off",
            "fallback": "repository skill"}


BASE_SYNC_EXPERIMENTAL_NOTE = (
    "base_sync_merge is EXPERIMENTAL (issue #42): update-branch publishes no "
    "pp:base-sync-intent/done, so the updated owner is routed to "
    "legacy-integration-review; only the opt-in base_sync_carry can merge it "
    "without a new REVIEW, and only when all four carry conditions are proven")


def _configured_replica_count() -> int:
    raw = os.environ.get("PP_PIPELINE_REPLICAS", "1")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise PipelineError("PP_PIPELINE_REPLICAS must be an integer") from exc
    if str(value) != str(raw).strip() or not 1 <= value <= 16:
        raise PipelineError("PP_PIPELINE_REPLICAS must be an integer from 1 to 16")
    return value


def _pipeline_task_id(*, required: bool) -> int | None:
    raw = os.environ.get("PP_TASK_ID")
    if raw is None and not required:
        return None
    try:
        value = int(raw or "")
    except (TypeError, ValueError) as exc:
        raise PipelineError("replicated pipeline election requires PP_TASK_ID") from exc
    if value <= 0 or str(value) != str(raw).strip():
        raise PipelineError("replicated pipeline election requires a positive PP_TASK_ID")
    return value


def _pipeline_task_started_at(*, required: bool) -> str | None:
    raw = os.environ.get("PP_TASK_STARTED_AT")
    if raw is None and not required:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw or "").strip())
    except (TypeError, ValueError) as exc:
        raise PipelineError(
            "replicated pipeline election requires PP_TASK_STARTED_AT") from exc
    if parsed.tzinfo is None:
        raise PipelineError(
            "replicated pipeline election requires an aware PP_TASK_STARTED_AT")
    return str(raw).strip()


def _provider_ownership_kind(*, required: bool) -> str | None:
    value = str(os.environ.get("PP_PROVIDER_OWNERSHIP_KIND") or "").strip().lower()
    if not value and not required:
        return None
    if value not in {"headless", "herdr"}:
        raise PipelineError(
            "replicated pipeline election requires "
            "PP_PROVIDER_OWNERSHIP_KIND=headless|herdr")
    return value


def _reservation_identity(value: dict) -> tuple[str, str, int, str, int, str]:
    if not isinstance(value, dict):
        raise PipelineError("pipeline target reservation is missing")
    repository = str(value.get("repository") or "").strip().lower()
    stage = str(value.get("stage") or "").strip().lower()
    number = value.get("number")
    head = str(value.get("head") or "").strip().lower()
    task_id = value.get("task_id")
    token = str(value.get("token") or "")
    if (not repository or "/" not in repository or not stage
            or type(number) is not int or number <= 0
            or not re.fullmatch(r"[0-9a-f]{40}", head)
            or type(task_id) is not int or task_id <= 0
            or not re.fullmatch(r"[0-9a-f]{32}", token)):
        raise PipelineError("pipeline target reservation is invalid")
    return repository, stage, number, head, task_id, token


def _validate_lease_reservation(lease: dict, config: dict) -> dict | None:
    lease_replicas = lease.get("pipeline_replicas", 1)
    if (type(lease_replicas) is not int or not 1 <= lease_replicas <= 16):
        raise PipelineError("pipeline lease has an invalid replica count")
    configured_replicas = _configured_replica_count()
    if configured_replicas > 1 and lease_replicas != configured_replicas:
        raise PipelineError("pipeline lease replica count changed; rerun next review")
    reservation = lease.get("target_reservation")
    if reservation is None:
        if lease_replicas > 1 or configured_replicas > 1:
            raise PipelineError(
                "replicated REVIEW lease has no target reservation")
        return None
    repository, stage, number, head, task_id, _token = _reservation_identity(
        reservation)
    if (repository != str(config["repository"]).lower()
            or stage != str(lease.get("target_stage") or lease.get("stage") or "").lower()
            or number != lease.get("number") or head != lease.get("head")):
        raise PipelineError("pipeline target reservation contradicts its lease")
    current_task_id = _pipeline_task_id(required=True)
    if current_task_id != task_id:
        raise PipelineError("pipeline target reservation belongs to another task")
    current_attempt = _pipeline_task_started_at(required=True)
    if reservation.get("task_started_at") != current_attempt:
        raise PipelineError("pipeline target reservation belongs to another task attempt")
    if reservation.get("ownership_kind") != _provider_ownership_kind(required=True):
        raise PipelineError("pipeline target reservation ownership kind changed")
    return reservation


def renew_lease_target_reservation(lease: dict, config: dict) -> dict | None:
    """Fence the first mutation with the still-live exact target lease."""
    if lease.get('protocol')=='review-routing-v1' and lease.get('stage')=='review':
        from .review_routing_request import renew_local
        return renew_local(lease,config)
    reservation = _validate_lease_reservation(lease, config)
    if reservation is None:
        return None
    # Keep the scheduler DB a lazy dependency. Plain pipelinectl capabilities,
    # health and merge operations historically work without opening it.
    from . import db as scheduler_db

    renewed = scheduler_db.renew_pipeline_target_reservation(
        reservation, int(config.get(
            "target_reservation_ttl_seconds",
            config.get("review_lease_seconds", 7200),
        )))
    if renewed is None:
        raise PipelineError(
            "pipeline target reservation expired or was released; rerun next review")
    return renewed


def _target_key(value: dict) -> tuple[str, int, str]:
    try:
        stage = str(value["stage"]).lower()
        raw_number = value["number"]
        if type(raw_number) is not int:
            raise ValueError("number must be an integer")
        number = raw_number
        head = str(value["head"]).lower()
    except (KeyError, TypeError, ValueError) as exc:
        raise PipelineError("pipeline health returned an invalid review candidate") from exc
    if (not stage or number <= 0 or not re.fullmatch(r"[0-9a-f]{40}", head)):
        raise PipelineError("pipeline health returned an invalid review candidate")
    return stage, number, head


def _review_health_without_targets(health: dict, unavailable: set[tuple]) -> dict:
    filtered = dict(health)
    for field in ("review_candidates", "content_review_candidates",
                  "parallel_review_candidates"):
        values = health.get(field)
        if isinstance(values, list):
            filtered[field] = [value for value in values
                               if _target_key(value) not in unavailable]
    return filtered


def _fix_candidate_key(candidate: dict) -> tuple[str, int, str]:
    """Normalize a FIX election candidate, without granting mutation authority.

    The health report currently calls PR-rework candidates ``review``. An
    issue has no commit HEAD: its 40-hex eligibility digest must be supplied
    by the versioned health contract, never inferred from display text or
    ``updated_at`` alone. The live GitHub state still needs a separate gate.
    """
    if not isinstance(candidate, dict):
        raise PipelineError("pipeline health returned an invalid FIX candidate")
    raw_stage = candidate.get("stage")
    if raw_stage in {"review", "fix-pr"}:
        stage = "fix-pr"
        revision = candidate.get("head")
    elif raw_stage == "fix-issue":
        stage = "fix-issue"
        revision = candidate.get("eligibility_digest")
    else:
        raise PipelineError("pipeline health returned an unknown FIX target kind")
    number = candidate.get("number")
    if (type(number) is not int or number <= 0
            or not isinstance(revision, str)
            or not re.fullmatch(r"[0-9a-f]{40}", revision)):
        raise PipelineError("pipeline health returned an unversioned FIX target")
    return stage, number, revision


def _ordered_fix_candidates(candidates: list[dict]) -> list[dict]:
    """Keep canonical FIX precedence and health's priority order within each kind."""
    if not isinstance(candidates, list):
        raise PipelineError("pipeline health returned invalid FIX candidates")
    keyed = [(_fix_candidate_key(item), item) for item in candidates]
    prs = [pair for pair in keyed if pair[0][0] == "fix-pr"]
    issues = [pair for pair in keyed if pair[0][0] == "fix-issue"]
    return [item for _key, item in (*prs, *issues)]


def _elect_fix_candidate(config: dict, candidates: list[dict]) -> tuple[dict | None, dict | None]:
    """Atomically reserve one exact FIX target for a claimed task attempt.

    The disabled-by-default route also requires its signed handoff, a paired
    repository consumer and live ownership/project gates before each write.
    """
    if config.get("parallel_fix_enabled") is not True:
        raise PipelineError("parallel FIX election is disabled")
    ordered = _ordered_fix_candidates(candidates)
    task_id = _pipeline_task_id(required=True)
    task_started_at = _pipeline_task_started_at(required=True)
    ownership_kind = _provider_ownership_kind(required=True)
    from . import db as scheduler_db

    keys = [_fix_candidate_key(item) for item in ordered]
    own = next((item for item in scheduler_db.list_pipeline_target_reservations(
        repository=config["repository"])
                if int(item["task_id"]) == task_id), None)
    if own is not None:
        own_key = (own["stage"], int(own["number"]), own["head"])
        if own_key not in keys:
            raise PipelineError(
                "existing FIX target reservation is no longer eligible; start a new task")
        ordered = [ordered[keys.index(own_key)]]
    for candidate in ordered:
        stage, number, revision = _fix_candidate_key(candidate)
        reservation = scheduler_db.reserve_pipeline_target(
            config["repository"], stage, number, revision, task_id,
            int(config.get("target_reservation_ttl_seconds", 7200)),
            task_started_at=task_started_at,
            ownership_kind=ownership_kind,
        )
        if reservation is not None:
            return candidate, reservation
        if own is not None:
            raise PipelineError(
                "existing FIX target reservation was lost; start a new task")
    return None, None


def next_fix(gh: GitHub, config: dict, *, config_path: str | None = None) -> dict:
    """Select one exact FIX target; never expose an untargeted skill fallback."""
    from .review_routing_policy import settings as routing_settings
    routing = routing_settings(config)
    if routing is not None and routing['enabled']:
        from .review_routing_fix import next_fix as next_claimed_fix
        health = run_health(config, config_path=config_path)
        from .review_routing_settlement import select as select_settlement
        settlement=select_settlement(gh,config,config_path=config_path,health=health)
        if settlement is not None and settlement['action']=='settlement':return settlement
        from .review_routing_pipeline_policy import settings as execution_settings
        execution=execution_settings(config)
        if execution is not None and execution['enabled']:
            from .review_routing_pipeline_fix import select as select_pipeline_fix
            selected=select_pipeline_fix(gh,config,config_path=config_path,health=health)
            if selected is not None:return selected
        selected=next_claimed_fix(gh, config, config_path=config_path, health=health)
        if settlement is not None and selected.get('action') in {'empty','wait'}:return settlement
        return selected
    if config.get("parallel_fix_enabled") is not True:
        raise PipelineError("parallel FIX route is disabled")
    if _configured_replica_count() < 2:
        raise PipelineError("parallel FIX route requires at least two replicas")
    from . import fix_handoff

    fix_handoff.lease_seconds(config)
    health = run_health(config, config_path=config_path)
    fix_handoff.consumer_digest(config, str(Path.cwd().resolve()))
    ordered = fix_handoff.ordered_health_candidates(
        health, excluded=admission_exclusions())
    if not ordered:
        return {"action": "empty", "stage": "fix", "verdict": "ПУСТО",
                "reason": "no executable FIX target"}
    candidate, reservation = _elect_fix_candidate(config, ordered)
    if candidate is None:
        return {"action": "wait", "stage": "fix", "verdict": "ПУСТО",
                "reason": "all current FIX targets are reserved by other replicas"}
    if _fix_candidate_key(candidate)[0] == 'fix-pr':
        from .review_routing_policy import off_fence
        fenced = off_fence(gh, config, candidate['number'])
        if fenced is not None:
            return fenced
    return fix_handoff.create(config, health, candidate, reservation)


def _elect_review_candidate(config: dict, health: dict, candidates: list[dict],
                            admissible=lambda _item: True) -> tuple[dict | None, dict | None, dict]:
    """Select the first admissible free target, preserving an existing task's election."""
    replicas = _configured_replica_count()
    typed_owned_task = (config.get('technical_handoff', {}).get('enabled') is True
                        and _pipeline_task_id(required=False) is not None)
    needs_reservation = replicas > 1 or typed_owned_task
    unavailable = set()
    busy_numbers = set()
    own = None
    if needs_reservation:
        if (config.get("review_completion_gate") != "target-v1"
                or config.get("fallback_handoff") != "target-v1"):
            raise PipelineError(
                "replicated REVIEW requires review_completion_gate and "
                "fallback_handoff to be target-v1")
        task_id = _pipeline_task_id(required=True)
        task_started_at = _pipeline_task_started_at(required=True)
        ownership_kind = _provider_ownership_kind(required=True)
        from . import db as scheduler_db

        candidate_keys = [_target_key(candidate) for candidate in candidates]
        reservations = scheduler_db.list_pipeline_target_reservations(repository=config["repository"])
        for row in reservations:
            if int(row["task_id"]) == task_id:
                own = row
            else:
                busy_numbers.add(row["number"])
        if own is not None:
            own_key = (own["stage"], int(own["number"]), own["head"])
            if own_key not in candidate_keys:
                raise PipelineError(
                    "existing pipeline target reservation is no longer eligible; start a new task")
            index = candidate_keys.index(own_key)
            unavailable.update(candidate_keys[:index])
            candidates = [candidates[index]]

    owner = health.get("integration_owner") or {}
    for candidate in candidates:
        number = candidate["number"]
        if number in busy_numbers:
            unavailable.add(_target_key(candidate))
            continue
        if not admissible(candidate):
            # Only fresh, independent content targets can yield to a later PR.
            if own is not None or candidate.get("stage") != "review" or number == owner.get("number"):
                break
            unavailable.add(_target_key(candidate))
            continue
        reservation = None
        if needs_reservation:
            stage, number, head = _target_key(candidate)
            reservation = scheduler_db.reserve_pipeline_target(
                config["repository"], stage, number, head, task_id,
                int(config.get("target_reservation_ttl_seconds",
                               config.get("review_lease_seconds", 7200))),
                task_started_at=task_started_at,
                ownership_kind=ownership_kind,
                **({'strict_lifetime': True} if typed_owned_task else {}),
            )
            if reservation is None:
                if own is not None:
                    raise PipelineError(
                        "existing pipeline target reservation was lost; start a new task")
                unavailable.add((stage, number, head))
                continue
        # Targeted fallback proves first position in this election. Later publication
        # gates still check the elected target against fresh authoritative state.
        view = _review_health_without_targets(health, unavailable) if unavailable else health
        return candidate, reservation, view
    return None, None, health


def fallback_target(config: dict, health: dict, stage: str, target: dict, reason: str,
                    *, reservation: dict | None = None) -> dict:
    if config.get("fallback_handoff") != "target-v1":
        return {"action": "fallback", "reason": reason}
    from .fallback_handoff import MERGE_STAGES, REVIEW_STAGES, create

    if stage == "review" and config.get("integration_only_handoff") is True:
        from .fallback_handoff import INTEGRATION_REVIEW_STAGES
        if not isinstance(target, dict) or target.get("stage") not in INTEGRATION_REVIEW_STAGES:
            return {"action": "fallback", "reason": reason}
    allowed = REVIEW_STAGES if stage == "review" else MERGE_STAGES
    if not isinstance(target, dict) or target.get("stage") not in allowed:
        return {"action": "fallback", "reason": reason}

    return create(config, health, stage, target, reason,
                  target_reservation=reservation)


def review_empty_reason(health: dict) -> str:
    owner = health.get("integration_owner")
    if isinstance(owner, dict) and owner.get("number"):
        return (f"содержательная очередь пуста; интеграционный владелец "
                f"#{owner['number']} находится на этапе {owner.get('stage', 'unknown')}")
    waiting = health.get("reviewed_waiting_ship") or []
    if waiting:
        numbers = ", ".join(f"#{item.get('number')}" for item in waiting[:5])
        return f"содержательная очередь пуста; ждут решения ship: {numbers}"
    return str(health.get("summary") or "содержательная очередь ревью пуста")


def admission_exclusions() -> set[int]:
    """Scheduler-owned opt-out only: never a proof or permission to mutate."""
    raw = json.loads(os.environ.get("PP_PIPELINE_EXCLUDED_NUMBERS", "[]"))
    if not isinstance(raw, list) or any(type(number) is not int or number <= 0 for number in raw):
        raise PipelineError("invalid local target admission exclusions")
    return set(raw)


def parallel_content_candidates(config: dict, health: dict) -> list[dict]:
    """Opt-in native-only REVIEW beside an exclusively owned integration REVIEW."""
    if not config.get("parallel_content_review", False):
        return []
    # Missing optional capacity disables only the parallel lane. The ordinary
    # queue and the integration owner's established fallback remain executable.
    if _configured_replica_count() < 2:
        return []
    if (config.get("review_completion_gate") != "target-v1"
            or config.get("fallback_handoff") != "target-v1"):
        raise PipelineError("parallel content REVIEW requires replicated target-v1 gates")
    from .fallback_handoff import INTEGRATION_REVIEW_STAGES

    owner = health.get("integration_owner") or {}
    if owner.get("stage") not in INTEGRATION_REVIEW_STAGES:
        return []
    # An older checker has no parallel allowlist: it grants no parallel target,
    # but must not prevent the integration owner from entering normal REVIEW.
    if "parallel_review_candidates" not in health:
        return []
    candidates = health["parallel_review_candidates"]
    if not isinstance(candidates, list):
        raise PipelineError("parallel content REVIEW requires a checker allowlist")
    return candidates


def _legacy_review_conflict(gh, config, candidate, owner):
    """Avoid launching the full third round on a known unpublishable revision."""
    if (not os.environ.get("PP_POOL_CONFIG") or candidate.get("stage") != "review"
            or candidate.get("number") == owner.get("number")
            or config.get("review_completion_gate") != "target-v1"
            or (config.get("fallback_handoff") == "target-v1"
                and config.get("integration_only_handoff") is not True)
            or type(candidate.get("review_depth")) is not int or candidate["review_depth"] < 2
            or type(candidate.get("number")) is not int or candidate["number"] <= 0
            or not re.fullmatch("[a-f0-9]{40}", str(candidate.get("head", "")))):
        return None
    number = candidate["number"]
    pr = gh.json("api", f"repos/{config['repository']}/pulls/{number}")
    if (pr["number"] == number and pr["state"] == "open" and pr["draft"] is False
            and pr["head"]["sha"] == candidate["head"]
            and pr["base"]["ref"] == config.get("base_branch", "main")
            and pr.get("mergeable") is False and pr.get("mergeable_state") == "dirty"):
        return {"action": "wait", "number": number,
                "reason": f"REVIEW #{number} needs conflict resolution before another full audit"}
    return None


def next_review(gh: GitHub, config: dict, *, config_path: str | None = None) -> dict:
    health = run_health(config, config_path=config_path)
    from .review_routing_policy import preflight as routing_preflight
    routing_policy = routing_preflight(config, health)
    if config.get("fallback_handoff") == "target-v1":
        from .fallback_handoff import validate_health

        validate_health(health)
    if health.get("state") == "red":
        return {"action": "fallback", "reason": "health check is red"}
    candidates = health.get("review_candidates") or []
    parallel = parallel_content_candidates(config, health)
    excluded = admission_exclusions()
    owner = health.get("integration_owner") or {}
    raw_pair = os.getenv("PP_POOL_REVIEW_PAIR")
    if raw_pair:
        # The two workers have separate local schedulers. Never impersonate
        # a local replica or elect any fallback from the second worker.
        from .fallback_handoff import INTEGRATION_REVIEW_STAGES
        pair = json.loads(raw_pair)
        if (not os.getenv("PP_POOL_CONFIG") or _configured_replica_count() != 1
                or not config.get("parallel_content_review") or routing_policy["enabled"]
                or config.get("review_completion_gate") != "target-v1"
                or config.get("fallback_handoff") != "target-v1"
                or owner.get("stage") not in INTEGRATION_REVIEW_STAGES
                or owner["number"] not in excluded or not isinstance(pair, dict)
                or pair.get("owner") != [owner["number"], owner["head"]]
                or not isinstance(pair.get("targets"), list)):
            return {"action": "wait", "reason": "parallel REVIEW owner unavailable"}
        candidates = []
        parallel = [p for p in health.get("parallel_review_candidates", [])
                    if p["number"] not in excluded and [p["number"], p["head"]] in pair["targets"]]
        if not parallel:
            return {"action": "wait", "reason": "no compatible parallel REVIEW target"}
    if (config.get("integration_ci_preflight") is True and candidates
            and owner.get("stage") in ("integration-review", "legacy-integration-review")
            and _target_key(candidates[0]) == _target_key(owner) and owner["number"] not in excluded):
        from .integration_ci import wait_for_ci
        try:
            delay = wait_for_ci(gh, config, owner)
        except (PipelineError, ValueError, KeyError, TypeError, OSError):
            delay = "integration CI unavailable"
        if delay:
            # Pool workers use signed target leases and central exclusion, not local replicas.
            if (not parallel and os.getenv("PP_POOL_CONFIG") and config.get("parallel_content_review")
                    and config.get("fallback_handoff") == "target-v1"
                    and config.get("review_completion_gate") == "target-v1"):
                parallel = [p for p in health.get("parallel_review_candidates", [])
                            if p.get("stage") == "review" and p.get("number") != owner["number"]]
            # Only independent targets authorized by the checker can proceed.
            if not any(p.get("number") not in excluded for p in parallel):
                return {"action": "wait", "reason": delay, "number": owner["number"]}
            candidates = []
    if candidates and candidates[0].get("stage") != "review" and candidates[0].get("number") in excluded:
        if not parallel:
            return {"action": "wait", "reason": "integration target has a local admission hold",
                    "number": candidates[0]["number"]}
        candidates = []
    # Ordinary content reviews are independent. Never skip an owner in order
    # to begin the next integration target behind its single-flight barrier.
    unavailable = {_target_key(item) for item in candidates
                   if item.get("stage") == "review" and item.get("number") in excluded
                   and item.get("number") != owner.get("number")}
    # The legacy escalation skill starts over from the unfiltered queue. Even
    # sole ownership cannot make a skipped queue head safe to re-elect.
    skipped_head = candidates[0] if unavailable and _target_key(candidates[0]) in unavailable else None
    if unavailable:
        health = _review_health_without_targets(health, unavailable)
        candidates = health.get("review_candidates") or []
        parallel = parallel_content_candidates(config, health)
    parallel = [item for item in parallel if item.get("number") not in excluded]
    candidates = candidates + parallel
    if not candidates:
        return {"action": "empty", "verdict": "ПУСТО", "reason": review_empty_reason(health)}
    from .review_routing_policy import off_fence

    first_fence = None

    def admissible(candidate):
        nonlocal first_fence
        if routing_policy["enabled"] and candidate.get("stage") == "review":
            return True
        fence = off_fence(gh, config, candidate["number"])
        if fence is None:
            fence = _legacy_review_conflict(gh, config, candidate, owner)
        if fence is None:
            return True
        if first_fence is None:
            first_fence = fence
        return False

    while True:
        item, reservation, election_health = _elect_review_candidate(
            config, health, candidates, admissible)
        if item is None:
            if first_fence is not None:
                return first_fence
            return {
                "action": "wait", "verdict": "ПУСТО",
                "reason": "all current REVIEW targets are reserved by other replicas",
            }
        parallel_selected = any(_target_key(item) == _target_key(selected) for selected in parallel)
        result = _dispatch_review(gh, config, item, reservation, election_health,
                                  config_path=config_path, typed=routing_policy["enabled"],
                                  parallel_selected=parallel_selected)
        if result["action"] != "fallback" or "handoff" in result:
            return result
        if skipped_head and first_fence is None:
            first_fence = {"action": "wait", "number": skipped_head["number"],
                           "reason": "unbound REVIEW would re-elect an excluded queue head"}
        if first_fence is None:
            return result
        # Only a confirmed, unbound third round may yield to independent
        # content. Never bypass a reservation, recovery or integration gate.
        from .fallback_handoff import INTEGRATION_MERGE_STAGES
        # A validated MERGE owner lives outside the executable content
        # queue. It does not reserve unrelated signed reviews.
        independent = (config.get("fallback_handoff") == "target-v1"
                       and owner.get("stage") in INTEGRATION_MERGE_STAGES)
        if (not os.getenv("PP_POOL_CONFIG") or routing_policy["enabled"] or (owner and not independent)
                or reservation is not None or parallel_selected or item.get("stage") != "review"
                or config.get("review_completion_gate") != "target-v1"
                or result != {"action": "fallback",
                              "reason": "third review round requires human-escalation rules"}):
            return first_fence
        candidates = candidates[candidates.index(item) + 1:]
        if not candidates or candidates[0].get("stage") != "review":
            return first_fence
        health = _review_health_without_targets(election_health, {_target_key(item)})


def _dispatch_review(gh, config, item, reservation, election_health, *,
                     config_path, typed, parallel_selected):
    replica_count = _configured_replica_count()
    if replica_count > 1 and reservation is None:
        raise PipelineError("replicated REVIEW election did not reserve its target")
    if item.get("stage") == "pre-review-validation":
        if config.get("fallback_handoff") != "target-v1":
            raise PipelineError(
                "pre-review validation requires the exact-target fallback protocol")
        return fallback_target(
            config, election_health, "review", item,
            "pre-review sync provenance requires validation and a full content review",
            reservation=reservation,
        )
    if item.get("stage") != "review":
        reason = "integration/base-sync state requires the full skill"
        carry = _owner_carry(gh, config, election_health, item)
        if carry and carry["verdict"] in {"proven", "pending"}:
            return {"action": "wait", "verdict": "ПУСТО", "number": item["number"],
                    "reason": "base-sync carry: MERGE merges this owner without a new "
                              f"REVIEW ({carry['verdict']}: {carry.get('reason', 'all four conditions hold')})"}
        if carry:
            reason += f" (carry refused: {carry['reason']})"
        return fallback_target(
            config, election_health, "review", item, reason,
            reservation=reservation,
        )
    if typed:
        from .review_routing_adapter import next_review as next_typed_review
        response = next_typed_review(gh, config, config_path=config_path, item=item,
                                  reservation=reservation, health=election_health)
        if response is not None:
            return response
    completion_gate = config.get("review_completion_gate", "health")
    if completion_gate == "target-v1" and not content_review_elected(
            election_health, item):
        if config.get("fallback_handoff") == "target-v1":
            raise PipelineError("health election did not prove the exact content target")
        return {"action": "fallback", "reason": "health election did not prove the exact content target"}
    if completion_gate != "target-v1" and int(item.get("review_depth", 0)) >= 2:
        if parallel_selected:
            raise PipelineError("parallel content REVIEW cannot use full-skill fallback")
        return fallback_target(
            config, election_health, "review", item,
            "third review round requires human-escalation rules",
            reservation=reservation,
        )
    snapshot = stable_timeline(gh, config, int(item["number"]))
    validate_common(snapshot, config, item)
    info = epoch(snapshot, config["trusted_account"])
    depth = committed_review_depth(snapshot, config["trusted_account"])
    if completion_gate == "target-v1" and depth != int(item.get("review_depth", 0)):
        if config.get("fallback_handoff") == "target-v1":
            raise PipelineError("review depth changed after health election")
        return {"action": "fallback", "reason": "review depth changed after health election", "target": item}
    explicit = (explicit_full_current_review_grant(snapshot, config, info)
                if completion_gate == "target-v1" else None)
    if depth >= 2 and explicit is None:
        if parallel_selected:
            raise PipelineError("parallel content REVIEW cannot use full-skill fallback")
        from . import fallback_handoff as fh
        if (not typed and replica_count == 1 and reservation is None
                and not election_health.get("integration_owner")
                and os.getenv("PP_POOL_CONFIG") and not os.getenv("PP_POOL_REVIEW_PAIR")
                and fh.escalation_enabled(config, item)):
            evidence = fh.escalation_evidence(snapshot, config, item, depth, info)
            return fh.create(config, election_health, "review", item, fh.REVIEW_ESCALATION,
                             escalation=evidence)
        return fallback_target(
            config, election_health, "review", item,
            fh.REVIEW_ESCALATION, reservation=reservation,
        )
    lease = {"version": 1, "stage": "review", "repository": config["repository"],
             "number": item["number"], "head": snapshot["headRefOid"],
             "snapshot": content_review_digest(snapshot), "epoch": info["hash"],
             "anchor": info["anchor_id"], "depth": depth,
             "completion_gate": completion_gate}
    if parallel_selected and replica_count == 1 and os.getenv("PP_POOL_REVIEW_PAIR"):
        owner = election_health["integration_owner"]
        lease["pool_review_owner"] = [owner["number"], owner["head"]]
    if explicit is not None:
        lease["explicit_full_current_review"] = explicit
    if reservation is not None:
        lease["target_stage"] = item["stage"]
        lease["target_reservation"] = reservation
        lease["pipeline_replicas"] = replica_count
    if completion_gate == "target-v1":
        issued_at = int(time.time())
        lease.update({
            "issued_at": issued_at,
            "expires_at": issued_at + int(config.get("review_lease_seconds", 7200)),
            "nonce": secrets.token_hex(16),
        })
    try:
        content_review_target_gate(snapshot, config, lease)
    except PipelineError as exc:
        if parallel_selected:
            return {"action": "wait", "reason": str(exc), "target": item}
        if config.get("fallback_handoff") == "target-v1":
            if (not typed and replica_count == 1 and config.get("recover_review_claim") is True
                    and str(exc) == "content REVIEW target contains recovery/protocol state"):
                from . import fallback_handoff as fh
                recovery = fh.pending_completion(snapshot, config, item)
                if recovery:
                    return fh.create(config, election_health, "review", item, fh.REVIEW_RECOVERY,
                                     target_reservation=reservation, recovery=recovery)
            return fallback_target(
                config, election_health, "review", item, str(exc),
                reservation=reservation,
            )
        return {"action": "fallback", "reason": str(exc), "target": item}
    lease_value = (encode_signed_lease(lease) if completion_gate == "target-v1"
                   else encode_lease(lease))
    return {"action": "audit", "target": item, "lease": lease_value,
            "inspect": [f"gh pr view {item['number']} --repo {config['repository']} --json title,body,headRefName,files,statusCheckRollup",
                        f"gh pr diff {item['number']} --repo {config['repository']}"],
            "complete": "write report JSON, then run the same command with: complete review --lease <lease> --report <file>",
            "report_schema": {"change": "string", "checks": ["string"], "blocking": ["string"],
                              "tail": [{"kind": "issue|discard", "text": "string", "title": "required for issue"}],
                              "human": "optional string"}}


def format_review(lease: dict, report: dict) -> tuple[str, str]:
    if isinstance(report, dict) and "routing_version" in report:
        raise PipelineError("versioned routing reports require a future compatible completion protocol")
    for key in ("change", "checks", "blocking", "tail"):
        if key not in report:
            raise PipelineError(f"report missing {key}")
    if not isinstance(report["change"], str) or not isinstance(report["checks"], list) or not isinstance(report["blocking"], list) or not isinstance(report["tail"], list):
        raise PipelineError("invalid report field types")
    if not report["checks"] or not all(isinstance(value, str) and value.strip() for value in report["checks"]):
        raise PipelineError("report must list the checks actually performed")
    clean = lambda value: str(value).replace("<!--", "< !--").replace("pp:", "pp :").strip()
    blocking = [clean(value) for value in report["blocking"] if clean(value)]
    outcome = "changes-requested" if blocking else "reviewed"
    tail_lines = []
    issue_count = 0
    for item in report["tail"][:10]:
        kind, value = item.get("kind"), clean(item.get("text", ""))
        if not value or kind not in ("issue", "discard"):
            raise PipelineError("tail entries require kind issue|discard and text")
        if kind == "issue":
            title = clean(item.get("title", ""))
            if not title or issue_count >= 3:
                raise PipelineError("issue tail requires title and at most three issue entries")
            issue_count += 1
            tail_lines.append(f"{len(tail_lines)+1}. [заявка] {value} → заголовок: «{title}»")
        else:
            tail_lines.append(f"{len(tail_lines)+1}. [выброс] {value}")
    body = [f"**Ревью.** (круг {lease['depth'] + 1})", f"Reviewed-SHA: {lease['head']}",
            f"Outcome-Label: {outcome}", f"Что меняется: {clean(report['change'])}.",
            "Проверено: " + ("; ".join(clean(value) for value in report["checks"]) or "проверки не запускались") + ".",
            "Блокирующее: " + ("; ".join(f"{i+1}) {value}" for i, value in enumerate(blocking)) or "нет") + ".",
            "Хвост:", *(tail_lines or ["—"]),
            "Вердикт: " + ("есть замечания." if blocking else "годится к мержу.")]
    if report.get("human"):
        body.append(f"Человеку: {clean(report['human'])}.")
    body.append(f"<!-- pp:review pp:tail={issue_count} -->")
    rendered = "\n".join(body)
    try:
        repaired = rendered.encode("cp1251").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        repaired = rendered
    if repaired != rendered and ("вЂ" in rendered or "В«" in rendered or "В»" in rendered
                                 or rendered.count("Р") + rendered.count("С") >= 3):
        raise PipelineError("review report appears to contain UTF-8/Windows-1251 mojibake")
    return rendered, outcome


def content_review_allowed(health: dict, number: int) -> bool:
    """Keep an ordinary lease valid across unrelated integration-lane moves."""
    candidates = health.get("content_review_candidates")
    if not isinstance(candidates, list):
        candidates = health.get("review_candidates") or []
    return any(int(item.get("number", 0)) == int(number)
               and item.get("stage") == "review" for item in candidates)


def content_review_elected(health: dict, selected: dict) -> bool:
    """Require the versioned target-gate election field, including exact state."""
    candidates = health.get("content_review_candidates")
    if not isinstance(candidates, list):
        return False
    expected_number = int(selected.get("number", 0))
    expected_depth = int(selected.get("review_depth", 0))
    return any(
        int(item.get("number", 0)) == expected_number
        and item.get("stage") == "review"
        and item.get("head") == selected.get("head")
        and int(item.get("review_depth", 0)) == expected_depth
        for item in candidates
    )


def complete_review(gh: GitHub, config: dict, lease_value: str, report_path: str | None,
                    *, config_path: str | None = None) -> dict:
    expected_gate = config.get("review_completion_gate", "health")
    lease = (decode_signed_lease(lease_value) if expected_gate == "target-v1"
             else decode_lease(lease_value))
    if lease.get('protocol') == 'review-routing-v1':
        from .review_routing_adapter import complete_review as complete_typed_review
        return complete_typed_review(gh, config, lease_value, report_path, config_path=config_path)
    if report_path is None:
        raise PipelineError("complete review requires --report")
    validate_review_lease(lease, config)
    report = json.loads(Path(report_path).read_text(encoding="utf-8-sig"))
    body, outcome = format_review(lease, report)
    identity_contract = (config["repository"], config["trusted_account"])
    ensure_identity(gh, config)
    completion_gate = lease.get("completion_gate", "health")
    if completion_gate != expected_gate:
        raise PipelineError("review completion gate changed; rerun next review")
    if completion_gate == "health":
        health = run_health(config, config_path=config_path)
        expected_gate = config.get("review_completion_gate", "health")
        if completion_gate != expected_gate:
            raise PipelineError("review completion gate changed; rerun next review")
        validate_review_lease(lease, config)
        if health.get("state") == "red":
            raise PipelineError("health check became red")
        if not content_review_allowed(health, int(lease["number"])):
            raise PipelineError("content REVIEW target left the allowlist; rerun next review")
        if (config["repository"], config["trusted_account"]) != identity_contract:
            ensure_identity(gh, config)
    snapshot = stable_timeline(gh, config, int(lease["number"]))
    validate_common(snapshot, config, lease)
    if content_review_digest(snapshot) != lease["snapshot"]:
        raise PipelineError("lease is stale; rerun next review")
    info = (content_review_target_gate(snapshot, config, lease)
            if completion_gate == "target-v1" else review_gate(snapshot, config, lease))
    if completion_gate == "target-v1":
        # Stable GraphQL reads can be slow.  A lease that expired during them
        # must not authorize the first externally visible mutation.
        validate_review_lease(lease, config)
    # The local election lease is independent from GitHub's state proof. It is
    # renewed only after all read-only gates and immediately before the first
    # comment/label mutation, preventing an expired replica from publishing a
    # second review after another task took over the same HEAD.
    renew_lease_target_reservation(lease, config)
    from .review_routing_policy import require_legacy
    require_legacy(gh,config,int(lease['number']))
    validate_review_lease(lease,config)
    review = post_comment(gh, config, lease["number"], body)

    snapshot = stable_timeline(gh, config, lease["number"])
    info = review_gate(snapshot, config, lease)
    if any(CLAIM.fullmatch((node.get("body") or "").strip())
           for _index, _edge, node in comments(info, config["trusted_account"])):
        raise PipelineError("another review claim appeared before claim publication")
    review_id = int(review["id"])
    claim_body = (f"{CLAIM_MESSAGE}\n<!-- pp:review-claim {lease['head']} "
                  f"review-comment={review_id} epoch-sha256={lease['epoch']} -->")
    require_legacy(gh,config,int(lease['number']),snapshot=snapshot)
    validate_review_lease(lease,config)
    claim = post_comment(gh, config, lease["number"], claim_body)

    snapshot = stable_timeline(gh, config, lease["number"])
    info = review_gate(snapshot, config, lease)
    claims = []
    for index, _edge, node in comments(info, config["trusted_account"]):
        match = CLAIM.fullmatch((node.get("body") or "").strip())
        if match and match.group(1) == lease["head"] and match.group(3) == lease["epoch"]:
            claims.append((index, comment_id(node), int(match.group(2))))
    winner = min(claims, key=lambda item: (item[0], item[1] or 0)) if claims else None
    if not winner or winner[1] != int(claim["id"]) or winner[2] != review_id:
        raise PipelineError("another review claim won; diagnostic comment was left without labels")
    require_legacy(gh,config,int(lease['number']),snapshot=snapshot)
    validate_review_lease(lease,config)
    add_label(gh, config, lease["number"], outcome)

    snapshot = stable_timeline(gh, config, lease["number"])
    info = review_gate(snapshot, config, lease, require_outcome=outcome)
    completion_body = (f"{COMPLETE_MESSAGE}\n"
                       f"<!-- pp:head-reviewed {lease['head']} review-comment={review_id} "
                       f"claim={int(claim['id'])} epoch-sha256={lease['epoch']} -->")
    require_legacy(gh,config,int(lease['number']),snapshot=snapshot)
    validate_review_lease(lease,config)
    completion = post_comment(gh, config, lease["number"], completion_body)
    final = stable_timeline(gh, config, lease["number"])
    final_info = epoch(final, config["trusted_account"])
    established = proof(final_info, lease["head"], config["trusted_account"])
    if not established or established["completion_id"] != int(completion["id"]):
        raise PipelineError("completion was posted but canonical proof was not established")
    return {"action": "completed", "stage": "review", "number": lease["number"],
            "head": lease["head"], "outcome": outcome, "review_comment": review_id,
            "claim": int(claim["id"]), "completion": int(completion["id"])}


def list_ship(gh: GitHub, config: dict) -> list[dict]:
    raw = gh.run("api", "--paginate", f"repos/{config['repository']}/pulls?state=open&per_page=100", "--jq", ".[]")
    values = [json.loads(line) for line in raw.splitlines() if line.strip()]
    result = []
    for item in values:
        labels = {label["name"] for label in item.get("labels", [])}
        if "ship" in labels and not labels & {"hold", "needs-decision"} and item.get("base", {}).get("ref") == config["base_branch"]:
            result.append(item)
    return sorted(result, key=lambda value: (queue_priority(value, config), value["number"]))


def app_ci_pending(config, number, head):
    """Skip an expensive election read only. Final gates always use GitHub."""
    if not os.environ.get("PP_POOL_CONFIG"):
        return False
    try:
        from .pool_worker import Client
        client = Client.local()
        if (client.config.get("adaptive_budget") is True
                and client.config["repository"] == config["repository"].lower()):
            return client.call("cached-pr", number=number, pending_head=head).get("wait") is True
    except Exception:
        pass
    return False


def pr_checks(gh: GitHub, config: dict, number: int) -> tuple[dict, list[dict]]:
    value = gh.json("pr", "view", str(number), "--repo", config["repository"], "--json",
                    "mergeStateStatus,mergeable,statusCheckRollup,body")
    checks = value.get("statusCheckRollup") or []
    return value, checks


def checks_ready(config: dict, checks: list[dict]) -> tuple[bool, str]:
    required = set(config.get("required_checks") or [])
    states = {}
    for item in checks:
        name = item.get("name") or item.get("context") or ""
        state = (item.get("conclusion") or item.get("state") or item.get("status") or "").upper()
        states[name] = state
    if required:
        missing = sorted(required - states.keys())
        if missing:
            return False, "required checks missing: " + ", ".join(missing)
        relevant = {name: states[name] for name in required}
    else:
        if not states and not config.get("allow_no_checks", False):
            return False, "no checks reported"
        relevant = states
    bad = {name: state for name, state in relevant.items() if state not in {"SUCCESS", "NEUTRAL", "SKIPPED"}}
    return (not bad, "checks are green" if not bad else "checks not green: " + ", ".join(f"{k}={v}" for k, v in bad.items()))


def checks_in_progress(config: dict, checks: list[dict]) -> bool:
    """Only a complete, explicitly pending CI set permits token-free waiting.

    Missing/unknown checks and terminal failures still need diagnosis. Optional
    checks (such as bench) cannot hold a required-check queue indefinitely.
    """
    states = {(item.get("name") or item.get("context") or ""):
              (item.get("conclusion") or item.get("state") or
               item.get("status") or "").upper() for item in checks}
    required = set(config.get("required_checks") or states)
    pending = {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED", "EXPECTED"}
    if not required or not required <= states.keys():
        return False
    relevant = [states[name] for name in required]
    return (any(state in pending for state in relevant)
            and all(state in pending | {"SUCCESS", "NEUTRAL", "SKIPPED"}
                    for state in relevant))


def intent_body(head: str, established: dict, body: str, issues: list[int]) -> str:
    issues_value = ",".join(str(value) for value in issues) or "none"
    return (f"{MERGE_INTENT_MESSAGE}\n"
            f"<!-- pp:merge-cleanup-intent head={head} proof-sha256={digest(established)} "
            f"body-sha256={hashlib.sha256(body.encode('utf-8')).hexdigest()} "
            f"issues={issues_value} -->")


def merge_review_proof(gh, config, number, snapshot, *, health=None, merged=False):
    """Keep typed source identity explicit in the shared merge transaction."""
    from .review_routing_positive import has_history, live
    if has_history(snapshot, config['trusted_account']):
        context = live(gh, config, number, purpose='cleanup' if merged else 'merge', health=health)
        typed = context['snapshot']
        if (typed['edges'] != snapshot['edges'] or any(typed[name] != snapshot[name]
                for name in ('headRefOid', 'baseRefOid', 'baseRefName', 'state', 'isDraft', 'labels', 'labelsComplete'))):
            raise PipelineError('typed/ordinary merge snapshots changed between independent reads')
        return context['source']
    return proof(epoch(snapshot, config['trusted_account']), snapshot['headRefOid'], config['trusted_account'])


def ordinary_merge_ready(gh, config, status, checks, snapshot, intent=None):
    ready, reason = checks_ready(config, checks)
    if not ready:
        return False, reason
    state, mergeable = status.get("mergeStateStatus"), status.get("mergeable")
    if mergeable == "MERGEABLE" and state == "CLEAN":
        return True, reason
    reason = f"mergeStateStatus={state}, mergeable={mergeable}"
    if mergeable == "MERGEABLE" and state == "UNSTABLE" and intent is not None:
        from .reserved_merge_checks import verify_optional_bench
        ok, detail = verify_optional_bench(gh, config, intent, snapshot, status.get("body") or "")
        return ok, f"{reason}: {detail}"
    return False, reason


def pending_merge_action(gh: GitHub, config: dict, intent: dict) -> dict:
    pr = gh.json("api", f"repos/{config['repository']}/pulls/{intent['number']}")
    if pr.get("merged") is True:
        lease = {"version": 1, "stage": "merge-cleanup", "repository": config["repository"],
                 "intent": intent}
        return {"action": "cleanup", "target": {"number": intent["number"], "head": intent["head"]},
                "lease": encode_lease(lease),
                "complete": "run the same command with: complete merge-cleanup --lease <lease>"}
    if (pr.get("state") != "open" or (pr.get("head") or {}).get("sha") != intent["head"] or
            (pr.get("base") or {}).get("ref") != config["base_branch"]):
        return {"action": "fallback", "reason": "merge cleanup intent target changed ambiguously"}

    snapshot = stable_timeline(gh, config, intent["number"])
    validate_common(snapshot, config, intent)
    try:
        exact_merge_intent_index(snapshot, config, intent)
    except PipelineError as exc:
        return {"action": "fallback", "reason": str(exc)}
    info = epoch(snapshot, config["trusted_account"])
    validate_epoch_safety(info, config["trusted_account"])
    established = merge_review_proof(gh, config, intent['number'], snapshot)
    if not established or digest(established) != intent["proof_sha256"]:
        carried = _pending_carry_action(gh, config, intent, snapshot)
        if carried is not None:
            return carried
        return {"action": "fallback", "reason": "merge cleanup intent review proof is stale"}
    if established.get('protocol') == 'review-routing-v1':
        return {'action': 'wait', 'stage': 'merge', 'number': intent['number'],
                'reason': 'typed merge intent has an unresolved send; observe the original outcome, never resend'}
    if not current_ship_authorized(gh, config, intent['number'], snapshot, info=info, intent=intent):
        return {"action": "fallback", "reason": "merge cleanup intent lost trusted ship"}
    status, checks = pr_checks(gh, config, intent["number"])
    body = status.get("body") or ""
    if (hashlib.sha256(body.encode("utf-8")).hexdigest() != intent["body_sha256"] or
            same_repo_closing_issues(body, config["repository"]) != intent["issues"]):
        return {"action": "fallback", "reason": "merge cleanup payload changed"}
    ready, reason = ordinary_merge_ready(gh, config, status, checks, snapshot, intent)
    if not ready:
        return {"action": "wait", "reason": reason, "number": intent["number"]}
    lease = {"version": 1, "stage": "merge", "repository": config["repository"],
             "number": intent["number"], "head": intent["head"],
             "snapshot": digest(snapshot), "proof": established, "intent": intent}
    result = {"action": "merge", "target": {"number": intent["number"], "head": intent["head"]},
              "lease": encode_lease(lease),
              "complete": "run the same command with: complete merge --lease <lease>"}
    if status.get("mergeStateStatus") == "UNSTABLE":
        result["warning"] = reason
    return result


def _base_sync_owner_action(gh: GitHub, config: dict, owner: dict) -> dict | None:
    """Deterministic MERGE handling for the base-sync owner (issue #42).

    The owner holds the single-flight barrier, so the ordinary merge path
    refuses it and the queue waits on a manual full-skill run. With the
    ``base_sync_merge`` opt-in a provably-ready owner is served directly:

    ``BEHIND`` — issue an update-branch lease. The update is the only
    mutation, guarded by GitHub's ``expected_head_sha`` compare-and-swap; no
    proof/epoch gates are needed because nothing is published until a later
    ``next merge`` re-runs every ordinary gate against the updated HEAD.

    ``CLEAN`` — the owner rides the ordinary ``intent → merge → done``
    machinery through the same gates as any ship PR, with the lease marked
    ``base_sync_owner`` so ``complete merge`` does not fail on the barrier it
    itself represents.

    Anything else keeps the full-skill fallback (return ``None``).

    EXPERIMENTAL — do not enable in production (issue #42). The update-branch
    lease publishes no ``pp:base-sync-intent/done`` markers, so after the
    update the old committed review does not cover the new two-parent HEAD:
    health routes it to ``legacy-integration-review``. Only the separate
    opt-in ``base_sync_carry`` can then merge it without a new REVIEW, when
    all four carry conditions are proven (:mod:`promptpilot.base_sync_carry`).
    tests/test_base_sync_public_path.py pins the behaviour without the carry,
    tests/test_base_sync_carry.py the carried path.
    """
    number, head = int(owner["number"]), str(owner["head"])
    snapshot = stable_timeline(gh, config, number)
    validate_common(snapshot, config, {"head": head})
    if snapshot["headRefOid"] != head:
        return None
    labels = set(snapshot["labels"])
    if "ship" not in labels or labels & {"hold", "needs-decision"}:
        return None
    status, checks = pr_checks(gh, config, number)
    if status.get("mergeable") != "MERGEABLE":
        return None
    state = status.get("mergeStateStatus")
    if state == "BEHIND":
        lease = {"version": 1, "stage": "merge", "mode": "update-branch",
                 "repository": config["repository"], "number": number,
                 "head": head, "base_sync_owner": True}
        print(BASE_SYNC_EXPERIMENTAL_NOTE, file=sys.stderr)
        return {"action": "merge", "target": {"number": number, "head": head},
                "lease": encode_lease(lease),
                "complete": "run the same command with: complete merge --lease <lease>"}
    if state != "CLEAN":
        return None
    info = epoch(snapshot, config["trusted_account"])
    validate_epoch_safety(info, config["trusted_account"])
    established = proof(info, head, config["trusted_account"])
    if not established or not current_ship_authorized(gh, config, number, snapshot, info=info):
        return None
    ready, reason = checks_ready(config, checks)
    if not ready:
        return {"action": "wait", "reason": reason, "number": number}
    body = status.get("body") or ""
    issues = same_repo_closing_issues(body, config["repository"])
    marker = intent_body(head, established, body, issues)
    intent, _pending = reserve_merge_intent(gh, config, number, marker)
    if intent is None:
        return {"action": "wait", "stage": "merge", "number": number,
                "reason": "another merge cleanup intent won"}
    lease = {"version": 1, "stage": "merge", "repository": config["repository"],
             "number": number, "head": head, "snapshot": digest(snapshot),
             "proof": established, "intent": intent, "base_sync_owner": True}
    print(BASE_SYNC_EXPERIMENTAL_NOTE, file=sys.stderr)
    return {"action": "merge", "target": {"number": number, "head": head},
            "lease": encode_lease(lease),
            "complete": "run the same command with: complete merge --lease <lease>"}


def _complete_base_sync_update(gh: GitHub, config: dict, lease: dict) -> dict:
    """BEHIND owner: fast-forward the branch, verify, publish nothing else.

    The branch update is the only mutation of this lease, and the
    update-branch response is verified before the command reports success —
    a 422 conflict raises with the intent/done markers never published
    (issue #42: done was once published after a 422). The merge itself and
    the done marker happen on a subsequent ``next merge`` / ``complete
    merge`` against the updated HEAD, through the ordinary machinery.

    EXPERIMENTAL (issue #42): that ordinary path does not happen yet — no
    base-sync markers are published here, so the next run finds the owner in
    legacy-integration-review (full skill), not ready to merge.
    """
    number, head = int(lease["number"]), str(lease["head"])
    pr = gh.json("api", f"repos/{config['repository']}/pulls/{number}")
    if pr.get("state") != "open" or (pr.get("head") or {}).get("sha") != head:
        raise PipelineError("base-sync owner changed; rerun next merge")
    payload = {"expected_head_sha": head}
    if config.get("merge_method") in ("merge", "rebase"):
        payload["update_method"] = config["merge_method"]
    gh.json("api", f"repos/{config['repository']}/pulls/{number}/update-branch",
            "--method", "PUT", "--input", "-", input_value=payload)
    timeout = int(config.get("base_sync_update_timeout_seconds", 300))
    deadline = time.monotonic() + timeout
    while True:
        pr = gh.json("api", f"repos/{config['repository']}/pulls/{number}")
        current = (pr.get("head") or {}).get("sha")
        if current and current != head:
            return {"action": "updated", "stage": "merge", "number": number,
                    "old_head": head, "new_head": current,
                    "next": "rerun next merge: the updated owner merges through the ordinary path"}
        if time.monotonic() >= deadline:
            raise PipelineError(
                f"branch update did not complete within {timeout}s; rerun next merge")
        time.sleep(2)


def _owner_carry(gh: GitHub, config: dict, health: dict, item: dict) -> dict | None:
    """Carry verdict for this exact integration owner, or None without the opt-in."""
    if not config.get("base_sync_carry"):
        return None
    owner = health.get("integration_owner") or {}
    if (owner.get("number"), owner.get("head")) != (item.get("number"), item.get("head")):
        return None
    from . import base_sync_carry
    return base_sync_carry.owner_carry(gh, config, health)


def _carry_merge_action(gh: GitHub, config: dict, health: dict) -> tuple[dict | None, str | None]:
    """A MERGE lease for a proven carry; else (wait-or-None, refusal reason)."""
    owner = health.get("integration_owner") or {}
    carry = _owner_carry(gh, config, health, owner)
    if carry is None:
        return None, None
    if carry["verdict"] == "pending":
        return {"action": "wait", "number": owner["number"],
                "reason": f"base-sync carry pending: {carry['reason']}"}, None
    if carry["verdict"] != "proven":
        return None, carry["reason"]
    lease = {"version": 1, "stage": "merge", "mode": "carry",
             "repository": config["repository"], "number": owner["number"],
             "head": owner["head"], "snapshot": carry["snapshot"],
             "carry": carry["evidence"]}
    return {"action": "merge", "carry": "proven",
            "target": {"number": owner["number"], "head": owner["head"],
                       "stage": owner["stage"]},
            "lease": encode_lease(lease),
            "complete": "run the same command with: complete merge --lease <lease>"}, None


def _pending_carry_action(gh: GitHub, config: dict, intent: dict, snapshot: dict) -> dict | None:
    """Resume a carry whose intent is published but whose merge did not happen."""
    if not config.get("base_sync_carry"):
        return None
    from . import base_sync_carry
    carry = base_sync_carry.verify(gh, config, int(intent["number"]), intent["head"],
                                   snapshot=snapshot)
    if carry["verdict"] == "pending":
        return {"action": "wait", "number": intent["number"],
                "reason": f"base-sync carry pending: {carry['reason']}"}
    if carry["verdict"] != "proven" or digest(carry["evidence"]) != intent["proof_sha256"]:
        return None
    lease = {"version": 1, "stage": "merge", "mode": "carry",
             "repository": config["repository"], "number": intent["number"],
             "head": intent["head"], "snapshot": carry["snapshot"],
             "carry": carry["evidence"], "intent": intent}
    return {"action": "merge", "carry": "proven",
            "target": {"number": intent["number"], "head": intent["head"]},
            "lease": encode_lease(lease),
            "complete": "run the same command with: complete merge --lease <lease>"}


def _carry_intent_matches(gh: GitHub, config: dict, snapshot: dict, intent: dict,
                          intent_index: int) -> bool:
    """Whether a merged intent bound a carry that the timeline still shows.

    Independent of the opt-in flag: switching base_sync_carry off must not
    strand the cleanup of a carry that was already merged.
    """
    from . import base_sync_carry
    try:
        evidence = base_sync_carry.evidence_after_merge(
            gh, config, snapshot, intent, intent_index)
    except PipelineError:
        return False
    return digest(evidence) == intent["proof_sha256"]


def _complete_carry_merge(gh: GitHub, config: dict, lease: dict,
                          *, config_path: str | None = None) -> dict:
    """Merge a carried owner: every condition re-proven before and after the intent."""
    from . import base_sync_carry
    from .fallback_handoff import validate_health

    ensure_identity(gh, config)
    number, head = int(lease["number"]), str(lease["head"])
    if not isinstance(lease.get("carry"), dict) or lease["carry"].get("to") != head:
        raise PipelineError("carry lease does not describe its own HEAD")

    def reprove() -> dict:
        health = run_health(config, config_path=config_path)
        validate_health(health)
        owner = health.get("integration_owner") or {}
        if (health.get("state") == "red" or owner.get("number") != number
                or owner.get("head") != head or owner.get("stage") not in base_sync_carry.STAGES
                or _barrier_blocks_merge(health, dict(lease, base_sync_owner=True))):
            raise PipelineError("integration owner changed; rerun next merge")
        carry = base_sync_carry.owner_carry(gh, config, health)
        if not carry or carry["verdict"] != "proven":
            reason = carry["reason"] if carry else "base_sync_carry is off"
            raise PipelineError(f"base-sync carry is no longer proven: {reason}")
        if carry["evidence"] != lease["carry"]:
            raise PipelineError("base-sync carry evidence changed; rerun next merge")
        return carry

    first = reprove()
    intent = lease.get("intent")
    if intent is None:
        if first["snapshot"] != lease["snapshot"]:
            raise PipelineError("merge lease is stale; rerun next merge")
        body = first["status"].get("body") or ""
        marker = intent_body(head, lease["carry"], body,
                             same_repo_closing_issues(body, config["repository"]))
        intent, _ = reserve_merge_intent(gh, config, number, marker)
        if intent is None:
            return {"action": "wait", "stage": "merge", "number": number,
                    "reason": "another merge cleanup intent won"}
    if (int(intent.get("number", 0)) != number or intent.get("head") != head
            or intent.get("proof_sha256") != digest(lease["carry"])):
        raise PipelineError("merge intent does not bind this carry")

    def verify_reservation():
        exact_merge_intent_index(stable_timeline(gh, config, number), config, intent)
        pending = pending_merge_intents(gh, config)
        if not pending or any(pending[0].get(key) != intent.get(key) for key in (
                "id", "number", "head", "proof_sha256", "body_sha256", "issues", "body")):
            raise PipelineError("carry intent no longer owns the pending merge lane")

    verify_reservation()
    second = reprove()
    body = second["status"].get("body") or ""
    if (hashlib.sha256(body.encode("utf-8")).hexdigest() != intent["body_sha256"] or
            same_repo_closing_issues(body, config["repository"]) != intent["issues"]):
        raise PipelineError("cleanup payload changed after intent")
    verify_reservation()
    result = gh.json("api", f"repos/{config['repository']}/pulls/{number}/merge",
                     "--method", "PUT", "--input", "-",
                     input_value={"merge_method": config["merge_method"], "sha": head})
    if result.get("merged") is not True:
        raise PipelineError(result.get("message") or "GitHub did not confirm merge")
    return recover_merge_cleanup(gh, config, intent)


def _barrier_blocks_merge(health: dict, lease: dict) -> bool:
    """Whether a single-flight barrier forbids completing this merge lease."""
    barriers = [item for item in health.get("findings", [])
                if item.get("code") == "single_flight_barrier"]
    if lease.get("ready_owner"):
        owner = health.get("integration_owner") or {}
        return not (owner.get("number") == lease.get("number")
                    and owner.get("head") == lease.get("head")
                    and owner.get("stage") == lease.get("owner_stage")
                    and any(item.get("number") == lease.get("number")
                            and item.get("head") == lease.get("head")
                            and item.get("stage") == lease.get("owner_stage")
                            for item in health.get("merge_executable") or [])
                    and all(item.get("pr") == lease.get("number") for item in barriers))
    if not barriers:
        return False
    # The base-sync owner merges through the owner lane itself (issue #42);
    # a barrier pointing at ANOTHER PR remains a fail-closed owner change.
    return not (lease.get("base_sync_owner")
                and all(item.get("pr") == lease.get("number") for item in barriers))


def _ready_owner_action(gh: GitHub, config: dict, health: dict, *, intent=None) -> dict | None:
    """No branch update and no inferred carry: exact-HEAD ready owner only.

    Require a current review and the canonical ship gate, including verification
    of the entire lineage for a ship that predates the synchronization.
    """
    from .fallback_handoff import validate_health
    validate_health(health)
    owner = health.get("integration_owner") or {}
    if owner.get("stage") not in {"integration-merge-ready", "legacy-integration-merge-ready"}:
        return None
    if not any(item == owner for item in health.get("merge_executable") or []):
        return None
    number, head = int(owner["number"]), owner["head"]
    if not intent and app_ci_pending(config, number, head):
        return {"action": "wait", "number": number, "reason": "GitHub App reports pending CI"}
    snapshot = stable_timeline(gh, config, number)
    validate_common(snapshot, config, owner)
    if "ship" not in snapshot["labels"] or set(snapshot["labels"]) & {"hold", "needs-decision", "changes-requested"}:
        return None
    status, checks = pr_checks(gh, config, number)
    if checks_in_progress(config, checks):
        return {"action": "wait", "number": number, "reason": "required CI checks are still running"}
    if intent is not None and (intent["head"] != head or intent["number"] != number):
        return None
    ready, reason = ordinary_merge_ready(gh, config, status, checks, snapshot, intent)
    if not ready:
        if intent is not None:
            return {"action": "wait", "number": number, "reason": reason}
        return None
    info = epoch(snapshot, config["trusted_account"])
    validate_epoch_safety(info, config["trusted_account"])
    established = proof(info, head, config["trusted_account"])
    if (not established or established.get("outcome") != "reviewed"
            or not current_ship_authorized(gh, config, number, snapshot, info=info)):
        return None
    lease = {"version": 1, "stage": "merge", "repository": config["repository"],
             "number": number, "head": head, "snapshot": digest(snapshot),
             "proof": established, "ready_owner": True, "owner_stage": owner["stage"]}
    result = {"action": "merge", "target": owner, "lease": encode_lease(lease)}
    if status.get("mergeStateStatus") == "UNSTABLE":
        result["warning"] = reason
    return result


def next_merge(gh: GitHub, config: dict, *, config_path: str | None = None) -> dict:
    pending = pending_merge_intents(gh, config)
    if pending:
        action = pending_merge_action(gh, config, pending[0])
        if action.get("action") == "merge" and config.get("ready_owner_merge") is True:
            health = run_health(config, config_path=config_path)
            owner = health.get("integration_owner") or {}
            if owner.get("number") == pending[0].get("number") and health.get("state") != "red":
                existing = None if action.get("carry") == "proven" else pending[0]
                ready = _ready_owner_action(gh, config, health, intent=existing)
                if ready and ready.get("action") == "wait":
                    return ready
                if ready and ready.get("action") == "merge":
                    lease = decode_lease(ready["lease"])
                    lease["intent"] = pending[0]
                    ready["lease"] = encode_lease(lease)
                    return ready
        return action
    health = run_health(config, config_path=config_path)
    if config.get("fallback_handoff") == "target-v1":
        from .fallback_handoff import rest_only_review_owner, validate_health

        if rest_only_review_owner(health):
            owner = health["integration_owner"]
            return {"action": "wait", "number": owner["number"],
                    "reason": "single-flight owner is waiting for integration REVIEW"}
        validate_health(health)
    if health.get("state") == "red":
        return {"action": "fallback", "reason": "health check is red"}
    if any(item.get("code") == "single_flight_barrier" for item in health.get("findings", [])):
        owner = health.get("integration_owner")
        if isinstance(owner, dict) and owner.get("number") in admission_exclusions():
            return {"action": "wait", "reason": "single-flight owner has a local admission hold",
                    "number": owner["number"]}
        # A validated REVIEW owner is not executable by MERGE. Launching the
        # full skill here only rediscovers the barrier and burns agent tokens.
        # Never skip this owner or select another PR behind its barrier.
        if (isinstance(owner, dict) and owner.get("stage") in {
                "integration-review", "legacy-integration-review"}):
            from .fallback_handoff import validate_health
            try:
                validate_health(dict(health, merge_executable=[])
                                if health.get("merge_executable") is None else health)
            except PipelineError:
                return fallback_target(config, health, "merge", owner,
                                       "incomplete integration REVIEW wait requires the full skill")
            carried, refusal = _carry_merge_action(gh, config, health)
            if carried is not None:
                return carried
            waiting = {"action": "wait", "number": owner["number"],
                       "reason": "single-flight owner is waiting for integration REVIEW"}
            if refusal:
                waiting["carry"] = f"refused: {refusal}"
            return waiting
        if config.get("ready_owner_merge") is True and isinstance(owner, dict) and owner.get("number"):
            action = _ready_owner_action(gh, config, health)
            if action is not None:
                return action
        if config.get("base_sync_merge") and isinstance(owner, dict) and owner.get("number"):
            action = _base_sync_owner_action(gh, config, owner)
            if action is not None:
                return action
        return fallback_target(config, health, "merge", health.get("integration_owner"),
                               "single-flight/base-sync owner requires the full skill")
    queue = list_ship(gh, config)
    excluded = admission_exclusions()
    if config.get("fallback_handoff") == "target-v1":
        # The health allowlist is the election authority. Independently
        # sorting all REST ship labels can select a PR that is not first in
        # merge_executable; the signed handoff then fails after an expensive
        # provider attempt (or loops on preflight). Keep the REST read as an
        # exact fresh-state cross-check, not a competing queue.
        from .pool_sync import eligible
        executable = eligible(health)
        if not executable:
            if not queue:
                return {"action": "empty", "verdict": "ПУСТО",
                        "reason": "merge queue is empty"}
            return {"action": "wait", "reason": "no executable MERGE target in health snapshot"}
        target = executable[0]
        if target.get("stage") != "merge":
            raise PipelineError("ordinary MERGE election contains an integration stage")
        if target.get("number") in excluded:
            return {"action": "wait", "number": target["number"],
                    "reason": "first executable MERGE target has a local admission hold"}
        item = next((value for value in queue
                     if value.get("number") == target.get("number")
                     and (value.get("head") or {}).get("sha") == target.get("head")), None)
        if item is None:
            return {"action": "wait", "number": target.get("number"),
                    "reason": "MERGE allowlist and fresh REST state disagree"}
    else:
        queue = [item for item in queue if item.get("number") not in excluded]
        if not queue:
            return {"action": "empty", "verdict": "ПУСТО", "reason": "merge queue is empty"}
        item = queue[0]
        target = {"number": item["number"], "head": item["head"]["sha"], "stage": "merge"}
    if app_ci_pending(config, item["number"], item["head"]["sha"]):
        return {"action": "wait", "number": item["number"], "reason": "GitHub App reports pending CI"}
    snapshot = stable_timeline(gh, config, item["number"])
    validate_common(snapshot, config, {"head": item["head"]["sha"]})
    info = epoch(snapshot, config["trusted_account"])
    validate_epoch_safety(info, config["trusted_account"])
    if any(BASE_SYNC.search(node.get("body") or "") for _index, _edge, node in comments(info, config["trusted_account"])):
        return fallback_target(config, health, "merge", target, "base-sync lineage requires the full skill")
    established = merge_review_proof(gh, config, item['number'], snapshot, health=health)
    if not established:
        return fallback_target(config, health, "merge", target, "ordinary canonical review proof not found")
    if not current_ship_authorized(gh, config, item['number'], snapshot, info=info):
        return fallback_target(config, health, "merge", target,
                               "ship authorization is not a trusted current-HEAD event")
    status, checks = pr_checks(gh, config, item["number"])
    if checks_in_progress(config, checks):
        return {"action": "wait", "number": item["number"],
                "reason": "required CI checks are still running"}
    typed_positive = established.get('protocol') == 'review-routing-v1'
    if typed_positive and status.get('mergeStateStatus') != 'CLEAN':
        return {'action': 'wait', 'stage': 'merge', 'number': item['number'],
                'reason': 'typed positive source requires a fresh-main content review; legacy base-sync cannot carry it'}
    if (status.get("mergeStateStatus") == "BEHIND" and status.get("mergeable") == "MERGEABLE"
            and config.get("base_sync_merge") is True and config.get("base_sync_carry") is True):
        from .ordinary_base_sync import offer
        return offer(gh, config, health, target, snapshot, established, config_path=config_path)
    if status.get("mergeStateStatus") != "CLEAN" or status.get("mergeable") != "MERGEABLE":
        return fallback_target(config, health, "merge", target,
                               f"merge state {status.get('mergeStateStatus')}/{status.get('mergeable')} requires the full skill")
    ready, reason = checks_ready(config, checks)
    if not ready:
        return fallback_target(config, health, "merge", target, reason)
    lease = {"version": 1, "stage": "merge", "repository": config["repository"],
             "number": item["number"], "head": snapshot["headRefOid"],
             "snapshot": digest(snapshot), "proof": established}
    if typed_positive:
        from .review_routing_merge import issue
        token = issue(gh, config, health, lease, config_path=config_path)
        return {'action': 'merge', 'protocol': 'positive-review-v1',
                'target': {'number': item['number'], 'title': item['title'], 'head': snapshot['headRefOid']},
                'lease': token, 'complete': 'complete merge with this unchanged signed lease'}
    return {"action": "merge", "target": {"number": item["number"], "title": item["title"], "head": snapshot["headRefOid"]},
            "lease": encode_lease(lease), "complete": "run the same command with: complete merge --lease <lease>"}


def complete_merge(gh: GitHub, config: dict, lease_value: str,
                   *, config_path: str | None = None) -> dict:
    if "." in lease_value:
        signed = decode_signed_lease(lease_value)
        if signed.get('protocol') == 'positive-review-v1':
            from .review_routing_merge import complete
            return complete(gh, config, lease_value, config_path=config_path)
        from .ordinary_base_sync import complete
        return complete(gh, config, lease_value, config_path=config_path)
    lease = decode_lease(lease_value)
    if "protocol" in lease or "purpose" in lease or lease.get("mode") == "ordinary-update":
        raise PipelineError("ordinary base-sync requires a signed purpose-bound ticket")
    if isinstance(lease.get('proof'), dict) and lease['proof'].get('protocol') == 'review-routing-v1':
        raise PipelineError('positive typed MERGE requires its signed purpose-bound request')
    return _complete_ordinary_merge(gh, config, lease, config_path=config_path)


def _complete_ordinary_merge(gh, config, lease, *, config_path=None, typed_guard=None):
    if lease.get("stage") != "merge" or lease.get("repository") != config["repository"]:
        raise PipelineError("lease belongs to another stage or repository")
    common_fields = {"version", "stage", "repository", "number", "head"}
    if lease.get("mode") == "update-branch":
        if (set(lease) != common_fields | {"mode", "base_sync_owner"}
                or lease["base_sync_owner"] is not True):
            raise PipelineError("unsupported legacy base-sync owner envelope")
        return _complete_base_sync_update(gh, config, lease)
    if lease.get("mode") == "carry":
        required = common_fields | {"mode", "snapshot", "carry"}
        if not required <= set(lease) <= required | {"intent"}:
            raise PipelineError("unsupported legacy carry envelope")
        return _complete_carry_merge(gh, config, lease, config_path=config_path)
    required = common_fields | {"snapshot", "proof"}
    allowed = required | {"intent", "base_sync_owner", "ready_owner", "owner_stage"}
    if not required <= set(lease) <= allowed:
        raise PipelineError("unsupported legacy ordinary merge envelope")
    identity_contract = (config["repository"], config["trusted_account"])
    ensure_identity(gh, config)
    health = run_health(config, config_path=config_path)
    if lease.get("ready_owner"):
        from .fallback_handoff import validate_health
        validate_health(health)
    if lease.get("stage") != "merge" or lease.get("repository") != config["repository"]:
        raise PipelineError("lease belongs to another stage or repository")
    if (config["repository"], config["trusted_account"]) != identity_contract:
        ensure_identity(gh, config)
    if health.get("state") == "red":
        raise PipelineError("health check became red")
    if _barrier_blocks_merge(health, lease):
        raise PipelineError("single-flight owner appeared; rerun next merge")
    snapshot = stable_timeline(gh, config, lease["number"])
    validate_common(snapshot, config, lease)
    if digest(snapshot) != lease["snapshot"]:
        raise PipelineError("merge lease is stale; rerun next merge")
    labels = set(snapshot["labels"])
    if "ship" not in labels or labels & {"hold", "needs-decision"}:
        raise PipelineError("merge label gate closed")
    info = epoch(snapshot, config["trusted_account"])
    validate_epoch_safety(info, config["trusted_account"])
    established = merge_review_proof(gh, config, lease['number'], snapshot, health=health)
    if not established or established != lease["proof"]:
        raise PipelineError("review proof changed")
    if lease.get('intent') is not None:
        exact_merge_intent_index(snapshot, config, lease['intent'])
    if not current_ship_authorized(gh, config, lease['number'], snapshot, info=info,
                                   intent=lease.get('intent')):
        raise PipelineError("trusted ship changed before cleanup intent")
    status, checks = pr_checks(gh, config, lease["number"])
    # Only an authenticated reservation already present when this request
    # started can resume through an isolated optional bench failure.
    existing_intent = lease.get("intent") if typed_guard is None else None
    ready, reason = ordinary_merge_ready(gh, config, status, checks, snapshot, existing_intent)
    if not ready:
        raise PipelineError(f"merge is no longer ready: {reason}")
    body = status.get("body") or ""

    def typed_boundary(phase, payload):
        # The durable send writer and its subsequent proof/CI reads may wait.
        # Recheck the ordinary cleanup payload after that work as well, so a
        # changed Fixes/Closes target cannot cross the final mutation boundary.
        typed_guard(phase)
        fresh_status, fresh_checks = pr_checks(gh, config, lease["number"])
        fresh_ready, fresh_reason = checks_ready(config, fresh_checks)
        if (fresh_status.get("mergeStateStatus") != "CLEAN"
                or fresh_status.get("mergeable") != "MERGEABLE" or not fresh_ready):
            raise PipelineError(f"merge is no longer ready at typed {phase} boundary: {fresh_reason}")
        fresh_body = fresh_status.get("body") or ""
        if (hashlib.sha256(fresh_body.encode("utf-8")).hexdigest() != payload["body_sha256"]
                or same_repo_closing_issues(fresh_body, config["repository"]) != payload["issues"]):
            raise PipelineError("cleanup payload changed at the final typed mutation boundary")

    intent = lease.get("intent")
    if intent is None:
        issues = same_repo_closing_issues(body, config["repository"])
        marker = intent_body(lease["head"], established, body, issues)
        expected_payload = dict(body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(), issues=issues)
        callback = (lambda: typed_boundary('intent', expected_payload)) if typed_guard is not None else None
        intent, _ = reserve_merge_intent(
            gh, config, lease["number"], marker, **({'before_post': callback} if callback else {}))
        if intent is None:
            return {"action": "wait", "stage": "merge", "number": lease["number"],
                    "reason": "another merge cleanup intent won"}
    elif int(intent.get("number", 0)) != int(lease["number"]):
        raise PipelineError("merge intent belongs to another PR")

    snapshot = stable_timeline(gh, config, lease["number"])
    validate_common(snapshot, config, lease)
    exact_merge_intent_index(snapshot, config, intent)
    labels = set(snapshot["labels"])
    if "ship" not in labels or labels & {"hold", "needs-decision"}:
        raise PipelineError("merge label gate closed after cleanup intent")
    info = epoch(snapshot, config["trusted_account"])
    validate_epoch_safety(info, config["trusted_account"])
    current_proof = merge_review_proof(gh, config, lease['number'], snapshot)
    if not current_proof or current_proof != lease["proof"] or digest(current_proof) != intent["proof_sha256"]:
        raise PipelineError("review proof changed after cleanup intent")
    if not current_ship_authorized(gh, config, lease['number'], snapshot, info=info, intent=intent):
        raise PipelineError("trusted ship changed after cleanup intent")
    if lease.get("ready_owner"):
        health = run_health(config, config_path=config_path)
        from .fallback_handoff import validate_health
        validate_health(health)
        if health.get("state") == "red" or _barrier_blocks_merge(health, lease):
            raise PipelineError("integration owner changed after cleanup intent")
    status, checks = pr_checks(gh, config, lease["number"])
    ready, reason = ordinary_merge_ready(gh, config, status, checks, snapshot, existing_intent)
    if not ready:
        raise PipelineError(f"merge is no longer ready after cleanup intent: {reason}")
    current_body = status.get("body") or ""
    if (hashlib.sha256(current_body.encode("utf-8")).hexdigest() != intent["body_sha256"] or
            same_repo_closing_issues(current_body, config["repository"]) != intent["issues"]):
        raise PipelineError("cleanup payload changed after intent")

    if typed_guard is not None:
        typed_boundary('put', intent)
    result = gh.json("api", f"repos/{config['repository']}/pulls/{lease['number']}/merge",
                     "--method", "PUT", "--input", "-",
                     input_value={"merge_method": config["merge_method"], "sha": lease["head"]})
    if result.get("merged") is not True:
        raise PipelineError(result.get("message") or "GitHub did not confirm merge")
    completed = recover_merge_cleanup(gh, config, intent)
    if status.get("mergeStateStatus") == "UNSTABLE":
        completed["warning"] = reason
    return completed


def _tail_command(args, config):
    import sqlite3
    from .tail_discovery import discover
    from .tail_store import backlog, record_drain_event

    command = args.command
    repository, base = config["repository"].lower(), config["base_branch"]

    try:
        if command == "tail-backlog":
            return backlog(repository, base=base, limit=args.limit, after=args.after)
        if command not in ("tail-discover", "tail-reconcile") and not config.get("tail_durable_drain", False):
            raise PipelineError("durable TAIL processing is disabled in this config")
        gh = GitHub(timeout_seconds=config["github_timeout_seconds"])
        if command == "tail-discover":
            return discover(gh, config, args.max_pages)
        from . import tail_drain
        try:
            if command == "tail-next":
                result = tail_drain.next_candidates(gh, config)
            elif command == "tail-gate":
                result = tail_drain.gate(gh, config, args.number, args.version)
            elif command == "tail-reconcile":
                result = tail_drain.reconcile(gh, config, args.number)
            elif command == "tail-restore":
                result = tail_drain.restore(gh, config, args.number, args.version, args.item, args.issue)
            else:
                result = tail_drain.create(gh, config, args.number, args.version, args.item, args.context_file)
        except PipelineError as exc:
            try:
                record_drain_event(repository, base, failure=str(exc))
            except sqlite3.Error:
                pass  # Report the original failure to the operator.
            raise
        _observe_tail_drain(repository, base, result)
        return result
    except sqlite3.Error as exc:
        raise PipelineError(f"TAIL local index: {exc}") from exc


def _observe_tail_drain(repository, base, result):
    import sqlite3
    from .tail_store import record_drain_event

    evidence = [result]
    for row in result.get("observations", ()):
        evidence.append(row)
        evidence.extend(row.get("recovery") or ())
    failure = next((row.get("reason") or row["state"] for row in evidence
                    if row.get("state") in ("invalid-source", "ambiguous-create")), None)
    if result.get("errors"):
        failure = result["errors"][0].get("reason") or "reconciliation incomplete"
    try:
        stamps = [
            row["completed_at"] for row in evidence
            if row.get("completed_at") and (
                row.get("state") == "item-done"
                or (row.get("state") == "resolved" and row.get("completion_kind") in ("legacy", "versioned"))
            )
        ]
        if stamps:
            latest = max(stamps, key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")))
            record_drain_event(repository, base, completed_at=latest)
        elif result["action"] == "tail-create" and result.get("state") == "item-done":
            record_drain_event(repository, base)
        if failure:
            record_drain_event(repository, base, failure=failure)
    except (sqlite3.Error, ValueError) as exc:
        # A local metrics failure cannot turn an observed issue into an
        # unknown external result or encourage retry of its creation.
        result["diagnostics_error"] = f"TAIL local index: {exc}"


def run(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict")
        sys.stderr.reconfigure(encoding="utf-8", errors="strict")
    parser = argparse.ArgumentParser(prog="pipelinectl")
    parser.add_argument("--config", default="pipelinectl.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("capabilities")
    tail_discover = sub.add_parser("tail-discover", help="index merged PRs in the local TAIL backlog")
    tail_discover.add_argument("--max-pages", type=int, default=5)
    tail_backlog = sub.add_parser("tail-backlog", help="read the local TAIL backlog without contacting GitHub")
    tail_backlog.add_argument("--json", action="store_true", help="emit JSON (the default)")
    tail_backlog.add_argument("--limit", type=int, default=100)
    tail_backlog.add_argument("--after", type=int, default=0, help="last PR number from the previous page")
    tail_reconcile = sub.add_parser("tail-reconcile", help="check prior TAIL writes without modifying GitHub")
    tail_reconcile.add_argument("--number", type=int, help="inspect a specific discovered PR")
    sub.add_parser("tail-next", help="classify due PRs for the canonical TAIL procedure")
    for name in ("tail-gate", "tail-create", "tail-restore"):
        target = sub.add_parser(name)
        target.add_argument("--number", type=int, required=True)
        target.add_argument("--version", required=True, help="source version returned by tail-next or tail-reconcile")
        if name in ("tail-create", "tail-restore"):
            target.add_argument("--item", type=int, required=True, help="verified issue item selected by the TAIL worker")
        if name == "tail-create":
            target.add_argument("--context-file", type=Path, help="UTF-8 explanation from checking the current base branch")
        if name == "tail-restore":
            target.add_argument("--issue", type=int, required=True, help="existing GitHub issue for the exact source")
    from . import merge_checkpoint, merge_ci_wait
    merge_checkpoint.add_arguments(sub.add_parser("merge-checkpoint"))
    merge_ci_wait.add_arguments(sub.add_parser("merge-ci-wait"))
    diagnose_parser = sub.add_parser("merge-ci-diagnose")
    diagnose_parser.add_argument("--number", type=int, required=True)
    diagnose_parser.add_argument("--head", required=True)
    source_refresh_parser = sub.add_parser("source-refresh")
    source_refresh_parser.add_argument("--profile", required=True)
    source_refresh_parser.add_argument("--final", action="store_true")
    source_refresh_parser.add_argument("--reuse-fix-cache-only", action="store_true")
    source_refresh_parser.add_argument("--allow-deferred-insights-read", action="store_true")
    budget_refresh_parser = sub.add_parser("budget-refresh")
    budget_refresh_parser.add_argument("--profile", required=True)
    from . import pipeline_budget_status
    pipeline_budget_status.add_arguments(sub.add_parser("budget-status", help="read the locally observed budget for an existing FIX skill"))
    routing_parser = sub.add_parser("validate-routing-report")
    routing_parser.add_argument("--report", required=True)
    routing_parser.add_argument("--head", required=True)
    positive_parser = sub.add_parser("inspect-routing-positive")
    positive_parser.add_argument("--number", required=True, type=int)
    positive_parser.add_argument("--stage", required=True, choices=("merge", "tail"))
    inventory_parser = sub.add_parser("inventory")
    inventory_parser.add_argument("--health-file", help="read an existing health JSON snapshot")
    progress_parser = sub.add_parser("inspect-merge-progress")
    progress_parser.add_argument("--number", required=True, type=int)
    progress_parser.add_argument("--head", required=True)
    prepared = sub.add_parser("inspect-prepared-merge", help="verify a conflicted merge index before publishing intent")
    prepared.add_argument("--number", type=int, required=True)
    prepared.add_argument("--source", required=True)
    prepared.add_argument("--base", required=True)
    prepared.add_argument("--tree", required=True)
    prepared.add_argument("--working-dir", type=Path, required=True)
    next_parser = sub.add_parser("next")
    next_parser.add_argument("stage", choices=("review", "merge", "fix"))
    gate_parser = sub.add_parser("gate-fallback")
    gate_parser.add_argument("stage", choices=("review", "merge", "fix"))
    gate_lease = gate_parser.add_mutually_exclusive_group(required=True)
    gate_lease.add_argument("--lease")
    gate_lease.add_argument("--lease-file")
    owner_parser = sub.add_parser("gate-fix-owner")
    owner_lease = owner_parser.add_mutually_exclusive_group(required=True)
    owner_lease.add_argument("--lease")
    owner_lease.add_argument("--lease-file")
    for name in ['prepare-fix-start','gate-fix-start','prepare-fix-heartbeat','renew-fix-heartbeat',
                 'prepare-fix-publication','publish-fix','complete-fix-settlement']:
        start_parser=sub.add_parser(name)
        start_parser.add_argument('stage',choices=('fix',))
        start_lease=start_parser.add_mutually_exclusive_group(required=True)
        start_lease.add_argument('--lease')
        start_lease.add_argument('--lease-file')
    complete_parser = sub.add_parser("complete")
    complete_parser.add_argument("stage", choices=("review", "merge", "merge-cleanup", "fix"))
    complete_lease = complete_parser.add_mutually_exclusive_group(required=True)
    complete_lease.add_argument("--lease")
    complete_lease.add_argument("--lease-file")
    complete_parser.add_argument("--report")
    args = parser.parse_args(argv)
    # Windows PowerShell pipes each stdout line to ConvertFrom-Json separately.
    # Keep gate replies (including admission and ownership errors) in one record.
    gate_output = args.command in ("gate-fallback", "gate-fix-owner")
    formatting = dict(ensure_ascii=gate_output, indent=None if gate_output else 2)
    if args.command == "budget-status":
        return pipeline_budget_status.execute(args)
    if args.command == "merge-checkpoint":
        return merge_checkpoint.execute(args)
    if args.command == "merge-ci-wait":
        return merge_ci_wait.execute(args)
    if args.command in ("source-refresh", "budget-refresh"):
        from .pipeline_source_refresh import run as source_refresh_run

        arguments = ["--profile", args.profile]
        if getattr(args, "final", False):
            arguments.append("--final")
        if getattr(args, "reuse_fix_cache_only", False):
            arguments.append("--reuse-fix-cache-only")
        if getattr(args, "allow_deferred_insights_read", False):
            arguments.append("--allow-deferred-insights-read")
        return source_refresh_run(arguments, budget_only=args.command == "budget-refresh")
    try:
        if getattr(args, "lease_file", None):
            path = Path(args.lease_file)
            if not path.is_absolute():
                raise PipelineError("lease file must be an absolute path")
            if path.stat().st_size > 131072:
                raise PipelineError("lease file is too large")
            args.lease = path.read_text(encoding="ascii").strip()
            if not args.lease:
                raise PipelineError("lease file is empty")
        config = None if args.command == "validate-routing-report" else load_config(args.config)
        if args.command == "validate-routing-report":
            from .review_routing import inspect_file

            value = inspect_file(args.report, args.head)
        elif args.command == "capabilities":
            value = capabilities(config)
        elif args.command in ("tail-backlog", "tail-discover", "tail-reconcile", "tail-next", "tail-gate",
                              "tail-create", "tail-restore"):
            value = _tail_command(args, config)
        else:
            gh = GitHub()
            if hasattr(gh, "timeout_seconds"):
                gh.timeout_seconds = int(config.get("github_timeout_seconds", 120))
            if args.command == "inventory":
                from .pr_identity import inventory

                if args.health_file:
                    health = json.loads(Path(args.health_file).read_text(encoding="utf-8", errors="strict"))
                else:
                    # Slice A is read-only: no base checkout fast-forward or config rewrite.
                    health = run_health(dict(config, sync_base_before_health=False))
                value = inventory(gh, config, health)
            elif args.command == "inspect-routing-positive":
                from .review_routing_positive import live
                value = live(gh, config, args.number, purpose=args.stage)
            elif args.command == "inspect-prepared-merge":
                from . import merge_done_proof
                try:
                    result = merge_done_proof.prepare_before_intent(
                        gh, config, number=args.number, source=args.source, base=args.base,
                        tree=args.tree, working_dir=args.working_dir)
                except merge_done_proof.UnsupportedProof as exc:
                    print(json.dumps({"state": "needs-resolution", "number": args.number,
                                      "reason": str(exc), "product_mutation_authorized": False}, ensure_ascii=False))
                    return 1
                value = dict(result, state="verified", product_mutation_authorized=False)
            elif args.command == "inspect-merge-progress":
                from .merge_admission_progress import observe
                value = observe(gh, config, args.config, args.number, args.head)
            elif args.command == "merge-ci-diagnose":
                value = merge_ci_wait.diagnose(gh, config, args.config, args.number, args.head)
            elif args.command == "next":
                if args.stage == "review":
                    value = next_review(gh, config, config_path=args.config)
                elif args.stage == "merge":
                    value = next_merge(gh, config, config_path=args.config)
                else:
                    value = next_fix(gh, config, config_path=args.config)
            elif args.command == 'prepare-fix-start':
                from .review_routing_pipeline_fix import issue
                value=issue(gh,config,args.lease,config_path=args.config)
            elif args.command == 'gate-fix-start':
                from .review_routing_start import gate
                value=gate(gh,args.config,args.lease)
            elif args.command == 'prepare-fix-heartbeat':
                from .review_routing_heartbeat import prepare
                value=prepare(gh,args.config,args.lease)
            elif args.command == 'renew-fix-heartbeat':
                from .review_routing_heartbeat import renew
                value=renew(gh,args.config,args.lease)
            elif args.command == 'prepare-fix-publication':
                from .review_routing_publish import prepare
                value=prepare(gh,args.config,args.lease)
            elif args.command == 'publish-fix':
                from .review_routing_publish import publish
                value=publish(gh,args.config,args.lease)
            elif args.command == 'complete-fix-settlement':
                from .review_routing_settlement import complete
                value=complete(gh,args.config,args.lease)
            elif args.command == "gate-fix-owner":
                from .fix_handoff import gate
                value = gate(gh, config, args.lease, config_path=args.config,
                             ownership_only=True)
            elif args.command == "gate-fallback":
                if args.stage == "fix":
                    from .fix_handoff import gate
                    value = gate(gh, config, args.lease, config_path=args.config)
                else:
                    from .fallback_handoff import gate
                    value = gate(gh, config, args.stage, args.lease,
                                 config_path=args.config)
            elif args.stage == "fix":
                from .review_routing_fix import complete_fix
                if args.report is not None:
                    raise PipelineError('author handoff cannot substitute a report for post-push proof')
                value = complete_fix(gh, config, args.lease, config_path=args.config)
            elif args.stage == "review":
                value = complete_review(
                    gh, config, args.lease, args.report, config_path=args.config,
                )
            elif args.stage == "merge":
                value = complete_merge(gh, config, args.lease, config_path=args.config)
            else:
                lease = decode_lease(args.lease)
                if (lease.get("stage") != "merge-cleanup" or
                        lease.get("repository") != config["repository"] or
                        not isinstance(lease.get("intent"), dict)):
                    raise PipelineError("lease belongs to another stage or repository")
                value = recover_merge_cleanup(gh, config, lease["intent"])
        print(json.dumps(value, **formatting))
        return 0
    except (PipelineError, OSError, ValueError, json.JSONDecodeError) as exc:
        error = str(exc)
        print(json.dumps({"action": "error", "error": error}, **formatting))
        # Keep stdout machine-readable, but do not let a shell assignment hide
        # the only copy of the diagnostic when it branches on the exit code.
        print(f"pipelinectl {args.command}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(run())
