"""Process entry point with a DB-free fast path for the project adapter."""

import multiprocessing
import sys


def main():
    """Dispatch ``pipelinectl`` before importing the queue-backed CLI.

    Frozen workers spawn this adapter for capabilities probes and queue
    elections.  Importing :mod:`promptpilot.cli` first imports ``db`` and runs
    schema initialisation, turning a repository-only helper into a competing
    SQLite writer.  All ordinary commands retain their historical Click path.
    """
    multiprocessing.freeze_support()
    args = sys.argv[1:]
    if len(args) == 3 and args[0] == "review-source-mcp":
        from pathlib import Path
        from .review_context import serve
        return serve(Path(args[1]), Path(args[2]))
    if len(args) >= 2 and args[0] == "pipelinectl" and args[1] in ("source-refresh", "budget-refresh"):
        from .pipeline_source_refresh import run

        raise SystemExit(run(args[2:], budget_only=args[1] == "budget-refresh"))
    if args[:1] == ["pipelinectl"]:
        from .project_pipeline import run

        raise SystemExit(run(args[1:]))

    if args[:2] == ["workflow", "verify-external"]:
        from .native_external_gate import main as verify_external

        raise SystemExit(verify_external(args[2:]))

    from .cli import cli

    cli()
