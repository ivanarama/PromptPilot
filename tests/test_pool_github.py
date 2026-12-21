import hashlib
import hmac
import json
import time

import pytest

from promptpilot import pool_github as gw, pool_meter as meter, pool


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    gw.dump(tmp_path/"config.json", dict(repo="sample/test", url="https://example.org",
                                       secret="only-a-test", name="test"))
    g = gw.Gateway(tmp_path)
    monkeypatch.setenv("PP_GITHUB_CACHE", str(g.public))
    (tmp_path/"alive").touch()
    return g


def send(g, repo="sample/test"):
    raw = json.dumps(dict(repository=dict(full_name=repo), issue=dict(number=7))).encode()
    g.receive(raw, "sha256="+hmac.new(b"only-a-test", raw, hashlib.sha256).hexdigest())


def test_event_cache(gateway, monkeypatch):
    g = gateway
    with pytest.raises(ValueError):
        g.receive(b"{}", "sha256=wrong")
    with pytest.raises(ValueError):
        send(g, "other/test")
    send(g)
    send(g)
    assert g.cache["events"] == 1 and g.cache["changed"] == [7]
    def api(path, token="", etag=""):
        if "/pulls?" in path:
            return [dict(number=7, head=dict(sha="a"*40))], {}
        assert path.startswith("repos/sample/test/issues?") and token == ""
        row = dict(number=7, pull_request={}, labels=[], updated_at="now", comments=4,
                   body="must not persist")
        return (None if etag else [row]), {"ETag": "xyz"}
    monkeypatch.setattr(gw, "api", api)
    g.sync()
    g.sync()
    now = int(time.time())
    assert "must not persist" not in g.public.read_text()
    assert meter.overview(now)["hits"] == 1
    assert g.cache["rows"]["7"]["head"] == "a"*40
    assert meter.cache(now, "other/test") is None and meter.cache(now+100) is None
    assert 0 < meter.observer_delay(None, dict(repo=g.repo, expires=0, captured=now-100), now) <= 5
    assert meter.observer_delay(None, dict(repo=g.repo, expires=0, captured=now-100), now+6) == 0
    g.cache["last_event"] = now-200
    gw.dump(g.public, g.cache)
    assert meter.observer_delay(None, dict(repo=g.repo, expires=0, captured=now-100), now) == 500


def test_registration_once(gateway, monkeypatch):
    g = gateway
    gw.dump(g.root/"registration.json", dict(nonce="nonce", state="state", until=time.time()+100))
    assert "settings/apps/new?state=state" in g.setup("nonce")
    with pytest.raises(ValueError):
        g.convert("a"*24, "wrong")
    def api(path, **kwargs):
        return dict(id=12, owner=dict(login="sample"), name="test", slug="test", pem="private",
                    client_secret="unused", webhook_secret="key", permissions=gw.PERMS), {}
    monkeypatch.setattr(gw, "api", api)
    assert g.convert("a"*24, "state").endswith("/test/installations/new")
    assert "client_secret" not in gw.read(g.root/"app.json")
    with pytest.raises(ValueError):
        g.convert("a"*24, "state")


def test_app_permissions_and_ci(gateway, monkeypatch):
    g = gateway
    g.app = dict(id=1, pem="key")
    monkeypatch.setattr(gw, "jwt", lambda app: "jwt")
    def api(path, token, body=None, **kwargs):
        if path.endswith("/installation"):
            assert token == "jwt"
            return dict(id=9), {}
        if path == "app/installations/9/access_tokens":
            assert body["repositories"] == ["test"]
            assert set(body["permissions"].values()) == {"read"}
            return dict(token="install", permissions=gw.PERMS), {}
        assert token == "install"
        if path == "graphql":
            pr = dict(number=2, headRefOid="f"*40, reviewDecision="APPROVED",
                      commits=dict(nodes=[dict(commit=dict(statusCheckRollup=dict(state="SUCCESS")))]))
            prs = dict(nodes=[pr], pageInfo=dict(hasNextPage=False))
            return dict(data=dict(repository=dict(pullRequests=prs))), {}
        return [dict(number=2, pull_request={}, comments=4, labels=[], updated_at="now")], {}
    monkeypatch.setattr(gw, "api", api)
    g.sync()
    assert g.cache["mode"] == "app" and g.cache["rows"]["2"]["ci"] == "SUCCESS"


def test_adaptive_admission(gateway, tmp_path):
    g = gateway
    now = int(time.time())
    g.cache.update(last_event=now-90, captured=now)
    gw.dump(g.public, g.cache)
    c = pool.Coordinator(tmp_path/"pool")
    a = c.add("a", g.repo, ["fix"])
    admin = c.key.read_text()
    def call(action, **data):
        return c.call(action, a["token"], {**a, **data})
    def vec(n):
        return dict(core=n, graphql=0, search=0)
    for stage in ("fix", "merge"):
        c.call("schedule", admin, dict(repo=g.repo, stage=stage, enabled=True, cooldown=0))
    call("catalog", entries={"merge": []}, captured=now-40)
    def claim():
        return call("claim", stage="fix", exact=True, model="demo", attempt="a", core_reset=now+900,
                    cost=vec(1000), remaining=vec(2200), reserve=vec(250))["ticket"]
    t = claim()
    result = call("forecast", ticket=t)
    assert result["retention"] == 50 and result["estimate"] is None
    policy = dict(priority_one_headroom=vec(1200), requested_cost=vec(1000), minimum_remaining=vec(250))
    assert meter.adapt(policy, result, now)["priority_one_headroom"]["core"] == 600
    assert meter.adapt(policy, result, now+1000) == policy
    assert meter.adapt(policy, dict(result, estimate=150), now)["requested_cost"]["core"] == 800
    c.call("enqueue", admin, dict(repo=g.repo, stage="merge"))
    assert call("forecast", ticket=t)["retention"] == 100
    call("finish", ticket=t, status="pending", core_end=dict(remaining=2100, reset=now+900))
    assert c.call("status", admin, {})["usage"][0]["spent"] == 100
    t = claim()
    call("finish", ticket=t, status="pending", core_end=dict(remaining=2100, reset=now+901))
    assert c.call("status", admin, {})["usage"][0]["spent"] is None
