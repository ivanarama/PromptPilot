import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.onebase_windows.runtime import bounded_codex as bc, community_text as z, fix_delivery as fd
from tools.onebase_windows import install

GO = "internal/example/test.go"
BEFORE = {GO: "package example\nvar A = 0\n"}
AFTER = {GO: "package example\nvar A = 1\n"}


def test_installer(tmp_path):
    for file in install.FILES:
        assert (install.KIT / "runtime" / file).exists()
    s = install.prompt("fix", "fix-approved", tmp_path, tmp_path / "python.exe")
    assert all(x in s for x in ("fix_delivery.py", "stage_scout.py", "delegate_fix.py", "never retry"))
    assert "fix_delivery.py" not in install.prompt("review", "review", tmp_path, "python")


def test_bounded_context(monkeypatch, tmp_path):
    def call(cmd, **kw):
        assert "read-only" in cmd and "--ephemeral" in cmd and "--ignore-user-config" in cmd
        assert "features.shell_tool=false" in cmd and "PP_TASK_ID" not in kw["env"]
        answer = json.dumps({"edits": [{"file": GO, "old": "= 0", "new": "= 1"}]})
        event = dict(type="item.completed", item=dict(type="agent_message", text=answer))
        done = dict(type="turn.completed", usage=dict(input_tokens=7, cached_input_tokens=5, output_tokens=4))
        return SimpleNamespace(returncode=0, stdout="\n".join(map(json.dumps, [event, done])).encode())

    monkeypatch.setenv("PP_TASK_ID", "77")
    monkeypatch.setattr(bc.subprocess, "run", call)
    receipt = {}
    assert bc.edited(BEFORE, bc.suggest("codex", bc.TERRA, BEFORE, tmp_path, receipt)) == AFTER
    assert receipt["usage"]["cached_input_tokens"] == 5 and receipt["attempts"] == 1
    for data in ("a" * 48001, "github_pat_test", "-----BEGIN RSA PRIVATE KEY-----"):
        with pytest.raises(ValueError):
            bc.suggest("codex", bc.TERRA, data, tmp_path, {})
    for file, old in ((GO, "e"), ("other", "A"), (GO, "")):
        with pytest.raises(ValueError):
            bc.edited(BEFORE, [dict(file=file, old=old, new="x")])


@pytest.mark.parametrize("bad", ["unreviewed", "model", "bytes", "missing", "ok"])
def test_community_text_only(tmp_path, monkeypatch, bad):
    calls = []
    monkeypatch.setattr(z, "preflight", lambda exe: tmp_path / "gofmt.exe")
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", "hidden")

    def run(cmd, **kw):
        calls.append(cmd[1])
        assert "GITHUB_TOKEN" not in kw["env"] and cmd[1] in ("patch", "init")
        wd = Path(cmd[-1])
        if len(calls) == 1:
            assert kw["input"].startswith(b"*** Begin Patch")
            argv = ["go" if bad == "unreviewed" else "gofmt", "-l", GO]
            data = dict(ok=False, project=str(wd), approval="f" * 64, place="consent",
                        calls=0, isolation="none", state="unchanged",
                        review=[dict(profile="ob-text", check="syntax", argv=argv, timeoutMs=15000)])
        elif len(calls) == 2:
            data = dict(ok=True, project=str(wd), state="approved")
        else:
            if bad != "bytes":
                (wd / GO).write_bytes(AFTER[GO].encode())
            data = dict(ok=True, state="changed", route="direct", isolation="none",
                        spent=dict(calls=int(bad == "model")), files=[dict(path=GO)],
                        checks=[] if bad == "missing" else ["syntax"], not_run=[])
        return SimpleNamespace(returncode=int(not data["ok"]), stdout=json.dumps(data).encode())

    monkeypatch.setattr(z.subprocess, "run", run)
    receipt = {}
    if bad == "ok":
        z.check("exe", tmp_path, BEFORE, AFTER, receipt)
        assert receipt["verified"] and receipt["tests_pending"]
    else:
        with pytest.raises(ValueError):
            z.check("exe", tmp_path, BEFORE, AFTER, receipt)
        assert not receipt["verified"]
    assert len(calls) == (1 if bad == "unreviewed" else 3)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("path", ["../x", "internal/x/a_test.go", "internal/../../a.go", "-x.go"])
def test_reject_other_paths(path):
    with pytest.raises(ValueError):
        z.encode({path: "a\n"}, {path: "b\n"})


BASE, HEAD = "a" * 40, "b" * 40


class Fake:
    status = 201
    edits = 0
    changed = False
    duplicate = False
    late_hold = False
    remote = HEAD

    def json(self, api, path, *args):
        repo = dict(full_name=fd.REPO)
        if path.endswith("heads/main"):
            return dict(ref="refs/heads/main", object=dict(sha=BASE))
        if path.endswith("heads/fix/8"):
            return dict(ref="refs/heads/fix/8", object=dict(sha=self.remote, type="commit"))
        if "commits/" in path:
            return dict(sha=HEAD, parents=[dict(sha=BASE)],
                        commit=dict(message="fix(example): пример\n\nGenerated-with: Codex"))
        if path.endswith("issues/8"):
            return dict(state="open", number=8, title="Title", body="body", id=99,
                        comments=1, assignees=[], repository_url="https://api.github.com/repos/" + fd.REPO,
                        labels=[dict(name="approved"), dict(name="hold" if self.late_hold else "queue:p0")])
        assert args == ("--paginate", "--slurp")
        if "comments?" in path:
            return [[dict(id=1, updated_at="now", user=dict(login="ivanarama"), body=str(self.changed))]]
        assert "pulls?" in path
        pr = dict(id=2, state="open", number=11, title="title", body="Fixes #8",
                  head=dict(ref="other"), base=dict(repo=repo))
        return [[], [pr]] if self.duplicate else [[]]

    def run(self, *args, input_value):
        self.edits += 1
        if args[4].endswith("git/refs"):
            result = dict(ref=input_value["ref"], object=dict(sha=BASE, type="commit"))
        else:
            assert input_value["head"] == "fix/8" and input_value["base"] == "main"
            repo = dict(full_name=fd.REPO)
            result = dict(number=33, state="open", user=dict(login="ivanarama"),
                          base=dict(ref="main", repo=repo), head=dict(ref="fix/8", repo=repo, sha=HEAD))
        return f"HTTP/2.0 {self.status} Created\r\n\r\n" + json.dumps(result)


@pytest.mark.parametrize("case", ["changed", "late_hold", "duplicate", "remote", "identity", "ok", "unknown"])
def test_no_repeat_or_takeover(tmp_path, monkeypatch, case):
    monkeypatch.setattr(fd.pp, "pipeline_lease_key", lambda **kw: b"test-key")
    gh = Fake()
    assert fd.deliver(gh, tmp_path, "same", 8, BASE)["action"] == "claimed"
    if case in ("changed", "late_hold", "duplicate"):
        setattr(gh, case, True)
    if case == "remote":
        gh.remote = "c" * 40
    if case == "unknown":
        gh.status = 202

    def publish():
        return fd.deliver(gh, tmp_path, "alien" if case == "identity" else "same",
                          8, BASE, HEAD, "Body\nFixes #8")

    if case == "ok":
        assert publish()["number"] == 33
    else:
        with pytest.raises(ValueError):
            publish()
    with pytest.raises((ValueError, FileExistsError)):
        publish()
    assert fd.recover(gh, 8, BASE, HEAD)["mutation_authorized"] is False
    assert gh.edits == (2 if case in ("ok", "unknown") else 1)


def test_claim_rejected(tmp_path):
    gh = Fake()
    gh.status = 200
    with pytest.raises(ValueError):
        fd.deliver(gh, tmp_path, "x", 8, BASE)
    with pytest.raises(FileExistsError):
        fd.deliver(gh, tmp_path, "x", 8, BASE)
    assert gh.edits == 1 and not (tmp_path / "claim.receipt").exists()
