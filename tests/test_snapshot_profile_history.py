"""Trend history must select exactly the same observations as the legacy filter."""

from datetime import datetime, timedelta, timezone

import pytest


@pytest.mark.parametrize("limit", [1, 3, 4, 10000])
def test_trend_history_filters_after_window_and_limit(isolated_db, limit):
    db = isolated_db
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i, label in enumerate(["current", "old", "current", None, "current", "old"]):
        db.add_pipeline_snapshot("a", "owner/repo", {"profile_hash": label, "seq": i},
                                 captured_at=start + timedelta(minutes=i))
    db.add_pipeline_snapshot("b", "other/repo", {"profile_hash": "current"}, captured_at=start)
    since = start + timedelta(minutes=1)
    original = db.list_pipeline_snapshots("a", since, limit)
    expected = [row for row in original if row["payload"]["profile_hash"] == "current"]
    assert db.list_pipeline_snapshots("a", since, limit, profile_hash="current") == expected
