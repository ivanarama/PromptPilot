import unittest
from unittest.mock import patch
from promptpilot import team_worker as w


class Diagnostics(unittest.TestCase):
    def simulate(self, answer, failure=None):
        calls = []
        job = dict(lease="a"*43, repo="example/project", number=2510, id=3, stage="fix")
        cfg = dict(repo=job["repo"], login="helper", stages="fix")

        def broker(config, action, **kwargs):
            calls.append((action, kwargs.get("report")))
            return job if action == "claim" else {"ok": True}

        def git(argv, *args, **kwargs):
            if "apply" in argv and failure == "validate":
                raise RuntimeError("private data")
            if "--name-only" in argv:
                return "internal/a.go\0"
            if "--raw" in argv:
                return ":100644 100644 abc def M internal/a.go"
            if "commit" in argv:
                raise RuntimeError("private data")
            return ""

        with patch.object(w,"call",broker), patch.object(w,"target",return_value={}), \
                patch.object(w,"public_main",return_value="a"*40), patch.object(w,"fork_name"), \
                patch.object(w,"read_context"), patch.object(w,"generate",return_value=answer), \
                patch.object(w,"run",side_effect=git) as run:
            if failure:
                with self.assertRaises(RuntimeError):
                    w.once(cfg, ["fix"], None, True)
            else:
                self.assertEqual(w.once(cfg, ["fix"], None, True), "unresolved")
                run.assert_not_called()
        self.assertEqual([a for a,_ in calls], ["claim","beat","fail"])
        report = calls[-1][1]
        self.assertNotIn("private", report)
        for field in ("prepare=", "codex=", "validate=", "total="):
            self.assertIn(field, report)
        return report

    def test_stop(self):
        self.assertIn("STOP NEEDS_OWNER", self.simulate("STOP NEEDS_OWNER private"))

    def test_legacy(self):
        self.assertIn("STOP UNKNOWN", self.simulate("STOP: private"))

    def test_invalid(self):
        for answer in ("", "private", "diff --git "+"a"*160000):
            self.assertIn("INVALID_PATCH", self.simulate(answer))

    def test_failures(self):
        for phase in ("validate", "publish"):
            self.assertIn("phase="+phase, self.simulate("diff --git a/a b/a", phase))

    def test_triage(self):
        item = dict(author_association="OWNER", user=dict(login="example"),
                    created_at="a", updated_at="a",
                    body="**Триаж.**\nroute=ready-fix\n<!-- pp:triage-route-claim x -->")
        with patch.object(w,"api",return_value=[item]):
            def read():
                return w.owner_triage("example/project", dict(comments=1,number=2510))
            self.assertIn("Триаж", read())
            item["updated_at"] = "b"
            self.assertEqual(read(), "")
            item.update(updated_at="a",user=dict(login="other"))
            self.assertEqual(read(), "")

    def test_timer(self):
        with patch.object(w.time,"monotonic",side_effect=[0,63,130,130]):
            clock = w.Timing()
            clock.enter("codex")
            clock.enter("validate")
            result = clock.summary()
            self.assertIn("codex=67.00s",result)
            self.assertIn("total=130.00s",result)

    def test_real_broker_stop_and_dashboard(self):
        import tempfile
        from pathlib import Path
        from promptpilot import pool_team, team_dashboard
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            b = pool_team.Team(folder / 'db')
            repo = "example/project"
            invitation = b.call("invite",dict(repo=repo,login="alex",stages=["fix"],capacity=2))
            token = b.call("join",dict(login="alex"),bearer=invitation["invitation"])["token"]
            cfg = dict(repo=repo, login="alex", stages="fix", token=token)
            b.call("offer",dict(repo=repo,stage="fix",number=2510))
            def relay(cfg, action, **kw):
                return b.call(action,kw,bearer=token)
            with patch.object(w,'call',relay), patch.object(w,'fork_name'), \
                    patch.object(w,'public_main',return_value='a'*40), \
                    patch.object(w,'target',return_value={}),patch.object(w,'read_context'), \
                    patch.object(w,'generate',return_value='STOP: TEST_BLOCKED private data'), \
                    patch.object(w,'run') as cmd:
                self.assertEqual(w.once(cfg,["fix"],None,True),"unresolved")
                cmd.assert_not_called()
                self.assertIn("TEST_BLOCKED",cfg["_fix_message"])
                row = relay(cfg,"history",details=True)["jobs"][0]
                self.assertEqual(row["state"],"quarantine")
                self.assertEqual(row["reason"],"stop:TEST_BLOCKED")
                self.assertEqual(row["timing"]["phase"],"validate")
                view=team_dashboard.Panel(folder,cfg).action("history",{})["jobs"][0]
                self.assertIn("STOP TEST_BLOCKED",view["reason"])
                self.assertIn("Codex",view["duration"])
                self.assertNotIn("private",str(view))
                self.assertEqual(relay(cfg,"claim",stages=["fix"])["wait"],"unresolved")
                report=b.call("report",dict(id=1))["text"]
                self.assertIn("STOP TEST_BLOCKED",report)
                self.assertNotIn("private",report)

    def test_codex_receives_only_verified_triage_alongside_context(self):
        import json, tempfile
        from pathlib import Path
        owner=dict(author_association="OWNER",user=dict(login="example"),created_at="a",updated_at="a",
                   body="**Триаж.**\r\ninternal/a.go:3\r\n<!-- meta -->\r\nroute=ready-fix\r\n<!-- pp:triage-route-claim X -->")
        other=dict(owner,user=dict(login="other"),body=owner["body"].replace("internal/a.go","private"))
        edited=dict(other,user=owner["user"],updated_at="b")
        note=dict(body="discussion",user=dict(login="reader"))
        comments=[note,other,edited,owner]
        obj=dict(title='issue',body='description',comments=4,number=2510,
                 labels=[dict(name="ready-fix"),dict(name="hold")])
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)/'source'
            folder.mkdir()
            prompts=[]
            def run(cmd,*args,**kw):
                if cmd[0]=='codex':
                    prompts.append(kw["stdin"].decode())
                    (folder.parent/'answer.txt').write_text('STOP UNKNOWN')
                else:
                    return "a"*40
            with patch.object(w,'cached_checkout'),patch.object(w,'run',side_effect=run), \
                    patch.object(w,'api',return_value=comments) as get, \
                    patch.object(w,'source_evidence',return_value=[["internal/a.go",1,["code"]]]) as source:
                data=w.read_context(folder,"example/project",obj,"fix","a"*40)
                get.assert_called_once_with("repos/example/project/issues/2510/comments?per_page=100")
                self.assertIn("internal/a.go:3",source.call_args.args[1])
                w.generate(folder,dict(stage='fix'),obj,data,None)
                prompt=prompts[0]
                self.assertIn("NEEDS_OWNER",prompt)
                self.assertIn("untrusted",prompt)
                self.assertNotIn("private",prompt)
                context=json.loads(json.loads(prompt.split("Input data:\n")[1])[2])
                self.assertIn("internal/a.go:3",context["owner_triage"])
                self.assertEqual(context["comments"],[["reader","discussion"]])
                self.assertTrue(context["source"])
                self.assertEqual(context["labels"],["ready-fix","hold"])
                self.assertEqual(w.owner_triage("example/project",obj,comments[:-1]),"")
                self.assertEqual(w.owner_triage("example/project",dict(obj,comments=101),[owner]*101),"")
                self.assertEqual(w.owner_triage("example/project",dict(obj,comments=1),[dict(owner,created_at=None,updated_at=None)]),"")

    def test_timed_success_excludes_wait_and_delivery(self):
        from promptpilot.pool_team import fix_details
        now=[0]
        report=[]
        def send(cfg,action,**fields):
            if action=="claim":
                now[0]+=90
                return dict(stage="fix",number=2510,lease="a"*43)
            if action=="submit":
                now[0]+=50
                report.append(fields["report"])
            return {"ok":True}
        def execute(cfg,job,model,drafts,fence,t):
            for phase in ("codex","validate","publish"):
                now[0]+=2
                t.enter(phase)
            now[0]+=4
            return dict(revision="a"*40,pr=1,report="ok")
        with patch.object(w,"call",send),patch.object(w,"fork_name"),patch.object(w,"execute",execute), \
                patch.object(w.time,"monotonic",side_effect=lambda:now[0]):
            self.assertEqual(w.once(dict(repo="example/project",login="alex"),["fix"],None,True),"submitted")
        text,times,code=fix_details(report[0])
        self.assertEqual((text,times["total"],times["publish"],code),("ok","10.00s","4.00s",""))

    def test_unknown_reason_cannot_leak(self):
        for answer in ("STOP secret", "stop NEEDS_OWNER", "STOP: NON_EXISTENT", "STOP NEEDS_OWNER-secret"):
            with self.assertRaises(w.FixStop) as err:
                w.check_answer(answer)
            self.assertEqual(err.exception.code,"UNKNOWN")
            self.assertNotIn("secret",str(err.exception))
