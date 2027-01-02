import pytest

from promptpilot import pipeline_execution_profiles as profiles
from promptpilot.models import TaskCreate


@pytest.fixture
def configured(isolated_db, monkeypatch):
    project = {"queues": [{"id": name, "title": name, "series_contains": "Example - " + name}
                          for name in ("fix", "review")],
               "execution_providers": ["local"],
               "fix_delegation": {"profile": "flash", "issues": [42]}}
    monkeypatch.setattr(profiles.pipeline_insights, "_profiles", lambda: {"example": project})
    monkeypatch.setattr(profiles, "load_providers", lambda: {"local": {"supports_effort": True}})
    for name in ("fix", "review"):
        isolated_db.create_task(TaskCreate(prompt="Example - " + name, recurrence="2h"))
    return {name: profiles.ExecutionRole(provider="local", model="small") for name in ("fix", "review")}


def test_execution_profiles_validate_and_apply(configured):
    role = profiles.ExecutionRole(provider="other")
    with pytest.raises(ValueError, match="not enabled"):
        profiles.save("example", "bad", {**configured, "fix": role})
    with pytest.raises(ValueError, match="cover every"):
        profiles.save("example", "bad", {"review": configured["review"]})
    with pytest.raises(ValueError):
        profiles.save("example", "bad", configured, fix_route=profiles.FixRoute(mode="flash", issues=[43]))
    saved = profiles.save("example", "basic", configured)
    assert saved["active"] is None
    result = profiles.save("example", "basic", None, activate=True)
    assert result["active"] == "basic" and len(result["history"]) == 1
    for queue in result["queues"].values():
        assert queue["series"][0]["model"] == "small"
    assert profiles.active_fix_route("example")["mode"] == "off"
    with pytest.raises(ValueError, match="Apply"):
        profiles.save("example", "basic", configured, fix_route=profiles.FixRoute(mode="flash", issues=[42]))


def test_profile_apply_is_atomic(configured, monkeypatch):
    original = profiles.db.update_series
    before = profiles.read("example")
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(args[0])
        return len(calls) == 1 and original(*args, **kwargs)

    monkeypatch.setattr(profiles.db, "update_series", fail_second)
    with pytest.raises(ValueError, match="changed"):
        profiles.save("example", "basic", configured, activate=True)
    assert len(calls) == 2
    assert profiles.read("example") == before

@pytest.mark.parametrize("mode", ["flash-community", "terra-community"])
def test_community_is_opt_in(configured, mode):
    with pytest.raises(ValueError, match="простые"):
        profiles.save("example", "pilot", configured, fix_route=profiles.FixRoute(mode=mode))
    route = profiles.FixRoute(mode=mode, scope="simple", scouts=["review", "review"])
    saved = profiles.save("example", "pilot", configured, fix_route=route)
    assert saved["active"] is None and saved["fix_routes"]["pilot"]["scouts"] == ["review"]
    profiles.save("example", "pilot", None, activate=True)
    assert profiles.active_fix_route("example")["mode"] == mode
