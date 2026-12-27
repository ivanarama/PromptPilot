import os
import time
from types import SimpleNamespace

import pytest

from promptpilot import pool, pool_resources as resources


@pytest.mark.parametrize("stage", pool.STAGES)
def test_wait_before_claim(monkeypatch, stage):
    from promptpilot import pool_worker, pipeline_insights
    profile = {"repository": "org/project"}
    monkeypatch.setattr(pool_worker.Client, "local", lambda: SimpleNamespace(config=profile))
    monkeypatch.setattr(pipeline_insights, "_matching_queue", lambda _: ("test", profile, {"id": stage}))
    monkeypatch.setattr(resources, "snapshot", lambda _: {"ram_wait": True})
    assert pool_worker.acquire(SimpleNamespace()) == (None, "waiting for available RAM")


def test_pressure():
    assert resources.pressure(1900, 16384, False) == (True, 2048, 3072)
    assert resources.pressure(2500, 16384, True)[0]
    assert not resources.pressure(3072, 16384, True)[0]
    assert not resources.snapshot({})


def test_quiet_tree():
    assert resources.quiet_minutes({1: 2}, 0) == 0
    assert resources.quiet_minutes({1: 2}, 900) == 15
    assert resources.quiet_minutes({1: 2, 2: 1}, 901) == 0
    assert resources.quiet_minutes({}, 902) == 0


def test_cache(tmp_path):
    root = tmp_path.resolve()
    bucket = root / "ab"
    bucket.mkdir()
    old = bucket / ("ab" + "1"*62 + "-d")
    recent = bucket / ("ab" + "2"*62 + "-a")
    other = bucket / "unrelated"
    for p in (old, recent, other):
        p.write_bytes(b"test")
    for p in (old, other):
        os.utime(p, (100000, 100000))
    assert resources.trim(root, 1, time.time()) == {}
    assert old.is_file()
    (root / "trim.txt").touch()
    resources.trim(root, 1, time.time())
    assert not old.exists()
    assert recent.is_file() and other.is_file()


def test_sanitized():
    info = pool.fleet_info(dict(ram_wait=True, ram_total=16000, cpu_pct=101, quiet_min="x",
                                disk_mib=12000, disk_floor=5120), 0)
    assert info["disk_mib"] == 12000
    assert info["ram_wait"] and info["ram_total"] == 16000
    assert "cpu_pct" not in info and "quiet_min" not in info
