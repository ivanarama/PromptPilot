"""Mac relay integration using the durable inbox and the ordinary wake callback."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from promptpilot import pipeline_events as events


ROUTES = dict(fix=2, review=3, merge=4, owner=14, triage=1)


def save(path, delivery, event="issues"):
    hint = dict(repository="owner/repo", repository_id=42, event=event, action="edited", number=12, head="")
    return events.store(path, delivery, hint)[0]


def apply(path, invalidate, wake, *, paused=lambda: False):
    return events.apply_outbox(path, invalidate, wake, paused=paused, repository="owner/repo", repository_id=42,
                               routes=ROUTES)


def test_one_update_per_batch_and_trailing_events_during_native_calls(tmp_path):
    path = tmp_path / "relay.sqlite"
    save(path, "first")
    last = save(path, "second", event="issue_comment")
    calls = []

    def invalidate():
        calls.append("refresh")
        save(path, "during-refresh")

    def wake(series):
        calls.append(series)
        save(path, "during-wake")
        return {"accepted": True}

    result = apply(path, invalidate, wake)
    assert result["applied"] == 2 and result["last_seq"] == last
    assert result["invalidations"] == 1 and result["mutation_authorized"] is False
    assert calls == ["refresh", 14, 2, 1]
    assert [item["delivery"] for item in events.queued(path)] == ["during-refresh", "during-wake"]
    calls.clear()
    assert apply(path, invalidate, wake)["applied"] == 2
    assert calls == ["refresh", 14, 2, 1]
    assert not events.queued(path)


def test_retry_wakes_only_unfinished_series_of_sealed_batch(tmp_path):
    path = tmp_path / "relay.sqlite"
    save(path, "first")
    save(path, "second")
    calls = []

    def wake(series):
        calls.append(series)
        if series == 2 and calls.count(2) == 1:
            save(path, "third")
            raise OSError("lost reply")
        return {"accepted": False, "state": "inactive"}

    with pytest.raises(OSError, match="lost reply"):
        apply(path, lambda: calls.append("refresh"), wake)
    result = apply(path, lambda: calls.append("refresh"), wake)
    assert result["applied"] == 2 and result["invalidations"] == 0 and result["requested_series"] == [2, 1]
    assert calls == ["refresh", 14, 2, 2, 1]
    assert [item["delivery"] for item in events.queued(path)] == ["third"]


def test_partial_old_delivery_and_new_data_remain_independent(tmp_path):
    path = tmp_path / "relay.sqlite"
    save(path, "historical")
    save(path, "new")
    with events.connect(path) as db:
        db.execute("UPDATE events SET invalidated=1 WHERE delivery='historical'")
        db.executemany("INSERT INTO wakes(delivery,series,done) VALUES('historical',?,?)", [(14, 1), (4, 0)])
    seen = []
    result = apply(path, lambda: seen.append("refresh"), lambda s: seen.append(s) or {"accepted": True})
    assert result["applied"] == 1 and seen == [4]
    assert [item["delivery"] for item in events.queued(path)] == ["new"]


def test_pause_after_invalidation_resumes_the_same_group(tmp_path):
    path = tmp_path / "relay.sqlite"
    save(path, "one")
    save(path, "two")
    was_paused = []
    result = apply(path, lambda: was_paused.append(True), lambda *_: pytest.fail("paused"),
                   paused=lambda: bool(was_paused))
    assert result["state"] == "paused" and result["applied"] == 0 and result["invalidations"] == 1
    save(path, "new")
    result = apply(path, lambda: pytest.fail("duplicate invalidate"), lambda *_: {"accepted": False})
    assert result["applied"] == 2
    assert [item["delivery"] for item in events.queued(path)] == ["new"]


def test_overlapping_consumers_do_not_reapply_or_block_incoming_delivery(tmp_path):
    path = tmp_path / "relay.sqlite"
    save(path, "one")
    started = threading.Event()
    resume = threading.Event()

    def invalidate():
        started.set()
        assert resume.wait(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(apply, path, invalidate, lambda *_: {"accepted": True})
        try:
            assert started.wait(5)
            save(path, "two")
            second = apply(path, lambda: pytest.fail("duplicate invalidate"), lambda *_: pytest.fail("duplicate wake"))
            assert second["state"] == "busy" and second["applied"] == 0
        finally:
            resume.set()
        assert first.result(5)["applied"] == 1
    assert [item["delivery"] for item in events.queued(path)] == ["two"]


def test_unrecorded_invalidation_retries_with_every_new_delivery(tmp_path):
    path = tmp_path / "relay.sqlite"
    save(path, "before")

    def crash():
        save(path, "arrived")
        raise RuntimeError("ambiguous invalidation")

    with pytest.raises(RuntimeError, match="ambiguous invalidation"):
        apply(path, crash, lambda *_: pytest.fail("premature wake"))
    with events.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM events WHERE invalidated=0 AND applied=0").fetchone()[0] == 2
    calls = []
    result = apply(path, lambda: calls.append("refresh"), lambda s: calls.append(s) or {"accepted": True})
    assert result["applied"] == 2 and calls == ["refresh", 14, 2, 1]
