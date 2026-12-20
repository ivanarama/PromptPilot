import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from promptpilot import project_pipeline as pp, pipeline_insights as pi

URL = "repos/a/b/issues/9/comments?per_page=100"
TAG = '"' + "a"*64 + '"'


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("PP_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("PP_PIPELINE_LEASE_KEY_FILE", raising=False)
    monkeypatch.delenv("GH_HOST", raising=False)
    (tmp_path / "rest-revalidate.enabled").touch()
    (tmp_path / "pipeline-lease.key").write_bytes(b"a"*32)
    calls, replies = [], []

    def run(args, **kwargs):
        calls.append(args)
        return replies.pop(0)
    monkeypatch.setattr(pp.subprocess, "run", run)
    return pp.GitHub("gh"), calls, replies


def reply(status=200, body="[]", tag=TAG, remaining=4000, rc=None):
    headers = (f"HTTP/2.0 {status} result\r\nEtag: {tag}\r\nX-RateLimit-Resource: core\r\n"
               f"X-RateLimit-Remaining: {remaining}\r\nX-RateLimit-Limit: 5000\r\n"
               f"X-RateLimit-Used: {5000-remaining}\r\nX-RateLimit-Reset: {int(time.time())+600}")
    return SimpleNamespace(stdout=headers+"\r\n\r\n"+body, stderr="", returncode=int(status != 200) if rc is None else rc)


@pytest.mark.parametrize("url", [URL, "repos/a/b/commits/"+("7"*40)+"/check-runs?per_page=100",
                                 "repos/a/b/actions/runs/1", "repos/a/b/actions/runs/1/attempts/1/jobs?per_page=100"])
def test_unchanged_then_updated(fixture, url):
    gh, calls, replies = fixture
    replies.extend([reply(tag="W/"+TAG), reply(304, ""), reply(body="[1]", tag='"'+'b'*64+'"')])
    assert gh.json("api", url) == []
    assert pp.GitHub("gh").json("api", url) == []
    assert gh.json("api", url) == [1]
    assert len(calls) == 3 and "-H" not in calls[0]
    assert calls[1][-1] == "If-None-Match: " + TAG


@pytest.mark.parametrize("response", [reply(304, "data"), reply(304, "", tag="bogus"),
                                      reply(403), reply(500), reply(rc=1), reply(body="{")])
def test_no_stale_fallback(fixture, response):
    gh, _, replies = fixture
    replies.extend([reply(), response])
    gh.json("api", URL)
    with pytest.raises(pp.PipelineError):
        gh.json("api", URL)


def test_corrupt_or_wrong_key_never_reused(fixture, tmp_path):
    gh, calls, replies = fixture
    replies.extend([reply(), reply(), reply(304, "")])
    gh.json("api", URL)
    (tmp_path / "pipeline-lease.key").write_bytes(b"b"*32)
    gh.json("api", URL)
    db = sqlite3.connect(tmp_path / "rest-revalidate.db")
    db.execute("UPDATE pages SET body='[42]'")
    db.commit()
    db.close()
    with pytest.raises(pp.PipelineError):
        gh.json("api", URL)
    assert all("-H" not in c for c in calls)


def test_no_write_graphql_or_custom_options(fixture):
    gh, calls, replies = fixture
    for args, data in [(("api", URL), {"body":"private"}), (("api", "graphql"), None),
                       (("api", URL, "-X", "DELETE"), None)]:
        replies.append(SimpleNamespace(stdout="{}", returncode=0))
        assert gh.json(*args, input_value=data) == {}
    assert all("--include" not in c for c in calls)


def test_core_uses_new_headers_even_on_304(fixture, monkeypatch):
    _, calls, replies = fixture
    monkeypatch.setattr(pi, "_user_validator", None)
    monkeypatch.setattr(pi, "_gh_executable", lambda: "gh")
    replies.extend([reply(body=json.dumps({"login":"test"})), reply(304, "", remaining=3830), reply(304, "")])
    assert pi._live_rest_core("test")["remaining"] == 4000
    assert pi._live_rest_core("test")["remaining"] == 3830
    assert calls[1][-1] == "If-None-Match: " + TAG
    with pytest.raises(pi._GitHubRateLimitUnavailable):
        pi._live_rest_core("other")
    assert "-H" not in calls[2]
