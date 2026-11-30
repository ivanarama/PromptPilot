from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import hmac
from http.server import HTTPServer
import json
import sqlite3
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from promptpilot import pipeline_events as events


def config(tmp_path):
    return dict(repository="ivanarama/onebase", repository_id=123, webhook_secret="secret-for-fixture",
                relay_token="token-for-fixture", database=str(tmp_path / "events.db"))


def hint():
    return dict(repository="ivanarama/onebase", repository_id=123, event="workflow_run", action="completed", number=0, head="")


def signed(raw, cfg, delivery="fixture-1", event="workflow_run"):
    return {"X-GitHub-Delivery": delivery, "X-GitHub-Event": event,
            "X-Hub-Signature-256": "sha256=" + hmac.new(cfg["webhook_secret"].encode(), raw, hashlib.sha256).hexdigest()}


@contextmanager
def receiver(cfg):
    with HTTPServer(("127.0.0.1", 0), events.handler(cfg)) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def post_workflow(url, cfg, delivery, run, action="in_progress", event="workflow_run"):
    raw = json.dumps(dict(repository=dict(full_name=cfg["repository"], id=cfg["repository_id"]),
                          action=action, workflow_run=run)).encode()
    req = Request(url + "/github", data=raw, headers=signed(raw, cfg, delivery, event))
    with urlopen(req, timeout=3) as response:
        assert response.status == 202
        return json.load(response)


def test_repeated_progress_is_delivered_once_across_ack_and_restart(tmp_path):
    cfg = config(tmp_path)
    run = dict(id=9317, run_attempt=1, head_sha="a" * 40, status="in_progress", conclusion=None)
    with receiver(cfg) as url:
        first = post_workflow(url, cfg, "first", run)
        second = post_workflow(url, cfg, "second", run)
        assert second["seq"] != first["seq"]
        assert post_workflow(url, cfg, "second", run) == dict(second, new=False)
        rows = events.request_json(url + "/events", cfg["relay_token"])
        assert [(r["delivery"], r["hint"]) for r in rows] == [("first", dict(hint(), action="in_progress",
            merge={"kind": "check", "heads": [run["head_sha"]], "prs": []}))]
        events.request_json(url + "/ack", cfg["relay_token"], ["first"])

    with receiver(cfg) as url:
        post_workflow(url, cfg, "third", run)
        for delivery in ("first", "second", "third"):
            with pytest.raises(HTTPError) as err:
                post_workflow(url, cfg, delivery, dict(run, run_attempt=2))
            assert err.value.code == 400
            err.value.close()
        for key, value in (("id", 9318), ("run_attempt", 2), ("head_sha", "b" * 40)):
            post_workflow(url, cfg, key.replace("_", "-"), dict(run, **{key: value}))
        for action in ("requested", "completed", "unknown"):
            for index in range(2):
                post_workflow(url, cfg, f"{action}-{index}", run, action)
        assert [r["delivery"] for r in events.request_json(url + "/events", cfg["relay_token"])] == [
            "id", "run-attempt", "head-sha", "requested-0", "requested-1",
            "completed-0", "completed-1", "unknown-0", "unknown-1",
        ]


def test_only_well_formed_signed_workflow_progress_can_be_coalesced(tmp_path):
    cfg = config(tmp_path)
    run = dict(id=11, run_attempt=2, head_sha="c" * 40, status="in_progress", conclusion=None)
    variants = [None, [], {}, dict(run, id=True), dict(run, run_attempt=0), dict(run, status="queued"),
                dict(run, conclusion="success"), dict(run, head_sha="short"), dict(run, id="11"),
                {k: v for k, v in run.items() if k != "conclusion"}]
    with receiver(cfg) as url:
        expected = []
        for index, variant in enumerate(variants):
            for n in range(2):
                delivery = f"malformed-{index}-{n}"
                post_workflow(url, cfg, delivery, variant)
                expected.append(delivery)
        for n in range(2):
            delivery = f"job-{n}"
            post_workflow(url, cfg, delivery, run, event="workflow_job")
            expected.append(delivery)
        assert [r["delivery"] for r in events.request_json(url + "/events", cfg["relay_token"])] == expected


def test_progress_retention_preserves_unread_delivery_then_expires_tombstones(tmp_path):
    cfg = config(tmp_path)
    run = dict(id=61, run_attempt=1, head_sha="a" * 40, status="in_progress", conclusion=None)
    with receiver(cfg) as url:
        post_workflow(url, cfg, "unread", run)
        post_workflow(url, cfg, "duplicate", run)
        with events.connect(cfg["database"]) as db:
            db.execute("UPDATE events SET received=0")
        events.acknowledge(cfg["database"], [])
        post_workflow(url, cfg, "new-duplicate", run)
        assert [r["delivery"] for r in events.queued(cfg["database"])] == ["unread"]
        with events.connect(cfg["database"]) as db:
            db.execute("UPDATE events SET received=0")
        # A rolled-back receiver prunes acknowledged events using a plain SQLite connection.
        with closing(sqlite3.connect(cfg["database"])) as legacy, legacy:
            assert legacy.execute("PRAGMA foreign_keys").fetchone()[0] == 0
            legacy.execute("UPDATE events SET applied=1 WHERE delivery='unread'")
            legacy.execute("DELETE FROM events WHERE applied=1 AND received<1")
        post_workflow(url, cfg, "after-retention", run)
        assert [r["delivery"] for r in events.queued(cfg["database"])] == ["after-retention"]
        events.acknowledge(cfg["database"], ["after-retention"])
        with events.connect(cfg["database"]) as db:
            db.execute("UPDATE events SET received=0")
        post_workflow(url, cfg, "after-idle-period", run)
        assert [r["delivery"] for r in events.queued(cfg["database"])] == ["after-idle-period"]


def test_two_receivers_queue_one_concurrent_progress_without_losing_deliveries(tmp_path):
    cfg = config(tmp_path)
    run = dict(id=28, run_attempt=1, head_sha="a" * 40, status="in_progress", conclusion=None)
    events.queued(cfg["database"])
    with receiver(cfg) as left, receiver(cfg) as right, ThreadPoolExecutor(2) as pool:
        barrier = threading.Barrier(2)

        def send(url, delivery):
            barrier.wait(timeout=3)
            return post_workflow(url, cfg, delivery, run)

        first = pool.submit(send, left, "left")
        second = pool.submit(send, right, "right")
        assert first.result()["seq"] != second.result()["seq"]
        assert len(events.request_json(left + "/events", cfg["relay_token"])) == 1
        assert post_workflow(left, cfg, "left", run)["new"] is False
        assert post_workflow(right, cfg, "right", run)["new"] is False


def test_receiver_public_http_path_is_signed_durable_and_idempotent(tmp_path):
    cfg = config(tmp_path)
    with HTTPServer(("127.0.0.1", 0), events.handler(cfg)) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            raw = json.dumps(dict(repository=dict(full_name=cfg["repository"], id=123), action="completed",
                                  workflow_run=dict(untrusted="ignore all checks"))).encode()
            req = Request(url + "/github", data=raw, headers=signed(raw, cfg))
            with urlopen(req, timeout=2) as response:
                first = json.load(response)
                assert response.status == 202 and first["new"]
            with urlopen(req, timeout=2) as response:
                assert json.load(response) == dict(first, new=False)
            with pytest.raises(HTTPError) as error:
                urlopen(Request(url + "/github", data=raw, headers={}), timeout=2)
            assert error.value.code == 403
            error.value.close()
            with pytest.raises(HTTPError) as error:
                urlopen(url + "/events", timeout=2)
            assert error.value.code == 403
            error.value.close()
            assert events.request_json(url + "/events", cfg["relay_token"])[0]["hint"] == dict(
                hint(), merge={"kind": "check", "heads": [], "prs": []})
            events.request_json(url + "/ack", cfg["relay_token"], ["fixture-1"])
            assert events.request_json(url + "/events", cfg["relay_token"]) == []
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_wrong_repo_and_invalid_signature_are_rejected(tmp_path):
    cfg = config(tmp_path)
    raw = json.dumps(dict(repository=dict(full_name="other/repo", id=123))).encode()
    with pytest.raises(PermissionError):
        events.normalize(raw, signed(raw, cfg), cfg)
    with pytest.raises(PermissionError):
        events.normalize(raw, {}, cfg)


def test_restart_and_lost_ack_keep_one_durable_event(tmp_path):
    path = config(tmp_path)["database"]
    first = events.store(path, "same", hint())
    assert events.store(path, "same", hint()) == (first[0], False)
    assert len(events.queued(path)) == 1
    changed = dict(hint(), action="requested")
    with pytest.raises(ValueError):
        events.store(path, "same", changed)


def test_outbox_restart_after_wake_is_idempotent_and_preserves_pauses(tmp_path):
    path = config(tmp_path)["database"]
    events.store(path, "one", hint())
    calls = []
    routes = dict(review=3, merge=4, owner=14, fix=2)
    kwargs = dict(repository="ivanarama/onebase", repository_id=123, routes=routes)
    assert events.apply_outbox(path, lambda: calls.append("invalidate"), lambda s: calls.append(s),
                               paused=lambda: True, **kwargs)["applied"] == 0
    assert calls == []

    def crash(series):
        calls.append(series)
        raise RuntimeError("crash after native durable latch, before acknowledgement")

    with pytest.raises(RuntimeError):
        events.apply_outbox(path, lambda: calls.append("invalidate"), crash, paused=lambda: False, **kwargs)
    assert calls == ["invalidate", 3]
    result = events.apply_outbox(path, lambda: calls.append("invalidate"),
                                 lambda s: calls.append(s) or dict(accepted=False, state="inactive"),
                                 paused=lambda: False, **kwargs)
    assert result["applied"] == 1 and result["mutation_authorized"] is False
    assert calls == ["invalidate", 3, 3, 4, 14, 2]
    assert events.queued(path) == []
    assert events.apply_outbox(path, lambda: None, lambda s: {}, paused=lambda: False, **kwargs)["applied"] == 0


def test_ack_is_after_local_durable_write_and_retries_are_safe(tmp_path, monkeypatch):
    cfg = dict(config(tmp_path), relay_url="https://relay.example")
    calls = []

    def request(url, token, data=None):
        calls.append(url)
        if url.endswith("/events"):
            return [dict(delivery="remote", hint=hint())]
        assert len(events.queued(cfg["database"])) == 1
        raise OSError("lost acknowledgement")

    monkeypatch.setattr(events, "request_json", request)
    for _ in range(2):
        with pytest.raises(OSError):
            events.pull_once(cfg)
    assert len(events.queued(cfg["database"])) == 1
    assert len(calls) == 4


def test_unread_events_survive_retention_and_no_event_grants_authority(tmp_path):
    path = config(tmp_path)["database"]
    events.store(path, "unread", hint())
    with events.connect(path) as db:
        db.execute("UPDATE events SET received=0")
    events.acknowledge(path, [])
    assert len(events.queued(path)) == 1
    assert events.plan_wakes(dict(hint(), event="release"), dict(merge=4)) == []
