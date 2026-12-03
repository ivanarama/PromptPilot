"""Exact CHANGELOG entry union through both phases of the bounded confirmation."""

import hashlib
import os
import re
import shutil
import subprocess

import pytest
from promptpilot import merge_done_proof as full, merge_finish_proof as finish, project_pipeline as pp
from tests import test_merge_finish_proof as protocol
from tests.test_base_sync_carry import commit, git


# The offline CI fixture has its own protected, pinned checker. It knows exactly
# one fixture and demands an unresolved file plus the real entries -resolve flags.
CHECKER = r'''package main
import ("bytes"; "fmt"; "os")
func main() {
    result := os.Args[len(os.Args)-1]
    data, err := os.ReadFile(result)
    ours, e1 := os.ReadFile("ours")
    theirs, e2 := os.ReadFile("theirs")
    base, e3 := os.ReadFile("base")
    if err != nil || e1 != nil || e2 != nil || e3 != nil ||
        os.Args[1] != "-kind" || os.Args[2] != "entries" || os.Args[3] != "-resolve" ||
        !bytes.Contains(data, []byte("<<<<<<<")) ||
        string(ours) != "ours\n"+string(base) || string(theirs) != "theirs\n"+string(base) {
        fmt.Fprintln(os.Stderr, "mergecheck: not a fixture entries conflict")
        os.Exit(1)
    }
    if err := os.WriteFile(result, append([]byte("ours\ntheirs\n"), base...), 0600); err != nil { panic(err) }
}
'''
DOC = "CHANGELOG.md"
TAIL = "".join(f"original {i}\n" for i in range(12))


def history(directory, monkeypatch, case):
    git(directory, "init", "-q", "-b", "main")
    git(directory, "config", "core.autocrlf", "false")
    tools = directory / "tools/mergecheck"
    tools.mkdir(parents=True)
    tool = "tools/mergecheck/main.go"
    common = {tool: CHECKER, "safe": "safe\n"}
    if case != "no ancestor file":
        common["notes.md" if case == "rename" else DOC] = TAIL
    ancestor = commit(directory, "common", **common)
    oid = git(directory, "rev-parse", ancestor + ":" + tool)
    digest = hashlib.sha256(CHECKER.encode()).hexdigest()
    monkeypatch.setattr(full, "_PLACEHOLDER_CHECKER", {"main.go": (oid, digest if case != "digest" else "0" * 64)})
    git(directory, "checkout", "-qb", "feature/queue")
    source_doc, base_doc = "ours\n" + TAIL, "theirs\n" + TAIL
    feature, main = {}, {"other": "automatic from main\n"}
    if case == "second path":
        feature["safe"], main["safe"] = "feature\n", "main\n"
    if case == "two blocks":
        source_doc += "extra ours\n"
        base_doc += "extra theirs\n"
    if case == "replace":
        source_doc = source_doc.replace("original 0\n", "replacement\n")
    if case == "unknown pin":
        main[tool] = CHECKER + "// new protected revision\n"
    if case == "extra source":
        main["tools/mergecheck/extra.go"] = "package main\n"
    if case == "rename":
        git(directory, "mv", "notes.md", DOC)
    old = commit(directory, "old", **{DOC: source_doc, **feature})
    git(directory, "checkout", "-q", "main")
    if case != "clean":
        main["notes.md" if case == "rename" else DOC] = base_doc
    base = commit(directory, "protected", **main)
    git(directory, "checkout", "-q", "feature/queue")
    if case == "clean":
        git(directory, "merge", "--no-ff", "-m", "merge", base)
    else:
        with pytest.raises(AssertionError, match="CONFLICT"):
            git(directory, "merge", "--no-commit", "--no-ff", base)
        result = {"reverse": "theirs\nours\n", "omit": "ours\n"}.get(case, "ours\ntheirs\n") + TAIL
        if case == "delete":
            git(directory, "rm", "--force", DOC)
        else:
            (directory / DOC).write_bytes(result.encode())
        commit(directory, "merge", **({"safe": "unrelated\n"} if case == "extra edit" else {}))
    if case == "gitlink":
        git(directory, "config", "diff.ignoreSubmodules", "all")
        git(directory, "update-index", "--add", "--cacheinfo", f"160000,{old},vendor")
    elif case == "mode":
        git(directory, "update-index", "--chmod=+x", DOC)
    if case in {"gitlink", "mode"}:
        git(directory, "commit", "--amend", "--no-edit")
    return old, base, git(directory, "rev-parse", "HEAD"), git(directory, "rev-parse", "HEAD^{tree}")


def replay(directory, monkeypatch, revisions):
    old, base, head, tree = revisions
    intent, done = protocol.INTENT, protocol.DONE
    for name, oid in zip(("OLD", "BASE", "HEAD", "TREE"), revisions):
        template = getattr(protocol, name)
        intent, done = intent.replace(template, oid), done.replace(template, oid)
        monkeypatch.setattr(protocol, name, oid)
    monkeypatch.setattr(protocol, "INTENT", intent)
    monkeypatch.setattr(protocol, "DONE", done)
    checkpoint = dict(protocol.CHECKPOINT, **{"from": old, "base": base, "to": head, "tree": tree})
    monkeypatch.setattr(protocol, "CHECKPOINT", checkpoint)
    monkeypatch.setattr(finish, "REMOTE", str(directory))
    monkeypatch.chdir(directory)
    return protocol.Replay()


def transport_shape(directory, monkeypatch, revisions):
    double = replay(directory, monkeypatch, revisions)
    shape = []
    json, page, run = double.json, double.graphql_page, subprocess.run
    in_json = False

    def call(verb, path, *args, **kwargs):
        nonlocal in_json
        shape.append(re.sub(r"[0-9a-f]{40}", "<oid>", path))
        in_json = True
        try:
            return json(verb, path, *args, **kwargs)
        finally:
            in_json = False

    def timeline(*args):
        if not in_json:  # The double also uses its own page to synthesize an addressed response.
            shape.append(("timeline", args[-1]))
        return page(*args)

    def command(argv, **kwargs):
        if "--no-replace-objects" in argv:
            verb = argv[argv.index("maintenance.auto=false") + 1]
            if verb in {"ls-remote", "fetch"}:
                shape.append(verb)
            elif verb != "check-ref-format":
                assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1" and kwargs["env"]["GIT_ALLOW_PROTOCOL"] == ""
        return run(argv, **kwargs)

    monkeypatch.setattr(double, "json", call)
    monkeypatch.setattr(double, "graphql_page", timeline)
    monkeypatch.setattr(subprocess, "run", command)
    assert double.run()["published"]
    assert not double.run()["published"]
    assert double.posts == [{"body": protocol.DONE}] and double.gates == [True] and double.source_calls == 2
    return shape


def test_same_transport_and_one_send_as_clean(tmp_path, monkeypatch):
    shapes = []
    for case in ("clean", "entries"):
        directory = tmp_path / case
        directory.mkdir()
        with monkeypatch.context() as m:
            shapes.append(transport_shape(directory, m, history(directory, m, case)))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize(("case", "reason"), [
    ("reverse", "differs from canonical"), ("omit", "differs from canonical"),
    ("extra edit", "outside the exact conflict set"), ("gitlink", "outside the exact conflict set"),
    ("second path", "unsupported conflict"),
    ("two blocks", "one conflicting entries block"), ("mode", "changed file mode"),
    ("unknown pin", "unsupported protected mergecheck sources"), ("digest", "source differs"),
    ("extra source", "unsupported protected mergecheck sources"), ("no Go", "requires Go"),
    ("replace", "rejected the conflict resolution"), ("delete", "missing conflict result"),
    ("no ancestor file", "incomplete conflict stages"), ("rename", "regular file at parent path"),
])
def test_fallback_before_source_gate_or_send(tmp_path, monkeypatch, case, reason):
    double = replay(tmp_path, monkeypatch, history(tmp_path, monkeypatch, case))
    if case == "no Go":
        which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda name: None if name == "go" else which(name))
    with pytest.raises(finish.OutsideScope, match=reason):
        double.run()
    assert not double.source_calls and not double.posts and not double.gates and not double.past_send


@pytest.mark.parametrize(("old", "base", "head", "tree"), [
    ("82430c64b8a6dab16b259dc164ee16ff39c55dd9", "5cf0d15d76986f41582848262c5cd648472c1ff6",
     "f85c90292d037c51181da10f6bdf8db707017001", "b69b4228d75b53876f03de137a55bbd7597eb797"),
    ("7133eba0b10fb8a39f6f2568b79d1f24775529ac", "34a13a3ba07a9aae1c434a3181e66a903b595882",
     "f346051c194c79bcfb48244aef385ff13c913a4d", "2471c1f82b384ee9486c084e08194068fd0c8468"),
], ids=["onebase-2793", "onebase-2794"])
def test_frozen_onebase_entries(tmp_path, monkeypatch, old, base, head, tree):
    checkout = os.environ.get("PP_TEST_ONEBASE_BOUNDED_CHANGELOG_OBJECTS")
    if not checkout:
        pytest.skip("set PP_TEST_ONEBASE_BOUNDED_CHANGELOG_OBJECTS to the frozen OneBase objects")
    objects = git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    git(tmp_path, "init", "-b", "main")
    (tmp_path / ".git/objects/info/alternates").write_bytes((objects + "\n").encode())
    git(tmp_path, "update-ref", "refs/heads/feature/queue", head)
    double = replay(tmp_path, monkeypatch, (old, base, head, tree))
    double.drop_post = True
    with pytest.raises(pp.PipelineError, match="reply lost"):
        double.run()
    assert not double.run()["published"]
    assert double.posts == [{"body": protocol.DONE}] and double.gates == [True]
