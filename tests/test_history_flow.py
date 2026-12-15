"""End-to-end scheduled and recovery tests using only in-memory synthetic Codex and GitHub."""
import argparse
import contextlib
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "plugins/ai4c-daily/hooks/catchup.py"


def prompt(turn, ts, text):
    return dict(id=turn, startedAt=ts, status="completed", items=[
        dict(id=turn+"-input", type="userMessage", content=[dict(type="text",text=text)])])


class HistoryFlow(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.project = root / "test project"
        self.project.mkdir()
        stack.enter_context(patch.dict(os.environ, {"HOME":str(root),"USERPROFILE":str(root)},clear=True))
        stack.enter_context(patch.object(Path, "home", return_value=root))
        stack.enter_context(patch("subprocess.Popen", side_effect=AssertionError("no real CLI")))
        spec = importlib.util.spec_from_file_location("catchup04",SCRIPT)
        self.hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hook)
        self.report = self.hook.report
        self.home = self.report.collector.HOME
        self.t = dt.datetime(2026,10,10,8,tzinfo=self.report.snap.TZ).timestamp()
        self.clock = stack.enter_context(patch.object(self.report.time,"time",return_value=self.t-3000))
        self.file = self.project/"notes.txt"
        self.file.write_text("original", encoding="utf-8")
        self.report.bind(argparse.Namespace(
            name="研究者",repo="example-lab/notes",repo_id="5678",branch="stable",visibility="private",
            consent=True, data_dir=None),self.home,self.project)
        self.clock.return_value = self.t-1000
        self.turns = [prompt("old",self.t-3600,"out-of-window"),
                      prompt("delta",self.t-2100,"in-window"),
                      prompt("next",self.t,"at-boundary")]
        self.api_error = False
        self.generated, self.uploads = [], []
        stack.enter_context(patch.object(self.hook.rpc, "Client",side_effect=lambda *_:contextlib.nullcontext(self)))
        stack.enter_context(patch.object(self.hook, "ask",side_effect=self.ask))

    def call(self,method,params):
        if self.api_error:
            raise RuntimeError("read interrupted")
        if method=="thread/list":
            self.assertTrue(params["currentAccountOnly"])
            return {"data":[] if params["archived"] else [dict(id="thread",cwd=str(self.project))]}
        self.assertEqual(method,"thread/turns/list")
        self.assertEqual(params["itemsView"],"full")
        return {"data":self.turns}

    def ask(self,home,workspace,data,probe=False,publish=False):
        self.assertEqual((home,workspace),(self.home,self.project))
        if probe:
            return dict(repository="example-lab/notes",repository_id="5678",branch="stable",
                        visibility="private",push=True,archived=False)
        if publish:
            self.assertEqual(data["content"],f"# 研究者 · {data['date']}\n\n完成了测试。\n")
            self.assertNotIn("in-window",repr(data))
            self.assertNotIn("对话", data)
            self.assertEqual(data["path"],f"daily-reports/研究者/{data['date']}.md")
            self.uploads.append(data)
            return dict(verified=True,blob_sha=self.report.sha(data["content"]),
                        repository_id="5678",branch="stable",path=data["path"])
        self.generated.append(data)
        return {"body":"完成了测试。"}

    def action(self,verb,**kw):
        return self.report.execute(argparse.Namespace(action=verb,**kw),self.home,self.project)

    def activate(self,details=False):
        self.action("history-on",consent=True,file_details=details)
        self.action("auto-on",consent=True)
        self.clock.return_value = self.t

    def dispatch(self,mode="scheduled"):
        return self.hook.dispatch(self.home,self.project,mode)

    def test_upgrade_consent_and_no_crossing_previous_cutoff(self):
        self.action("auto-on",consent=True)
        with self.assertRaises(ValueError):
            self.action("history-on",consent=False)
        self.assertFalse(self.action("status")["history_enabled"])
        self.assertFalse(self.action("history-on",consent=True)["auto_publish"])
        self.assertEqual(self.dispatch()["state"],"disabled")
        self.activate(details=True)
        self.file.write_text("changed text",encoding="utf-8")
        self.assertEqual(self.dispatch("inspect")["stats"]["会话数"],1)
        self.assertEqual(self.generated,[])
        self.assertEqual(self.dispatch("preview")["stats"]["文件差异数"],1)
        self.assertEqual(len(self.uploads),0)
        self.assertEqual(self.dispatch()["state"],"sent")
        facts=self.generated[-1]
        self.assertEqual([item["内容"] for item in facts["对话"]],["in-window"])
        self.assertIn("+changed text",str(facts["文件差异"]))
        self.assertNotIn("notes.txt",str(facts))
        self.assertEqual(self.dispatch()["state"],"waiting")
        self.clock.return_value += 86400
        self.assertEqual(self.dispatch()["state"],"sent")
        self.assertEqual([m["内容"] for m in self.generated[-1]["对话"]],["at-boundary"])
        self.assertEqual(self.generated[-1]["开始"],facts["截止"])
        self.assertEqual(len(self.uploads),2)
        self.assertFalse(self.action("history-off")["auto_publish"])

    def test_recovery_does_not_skip_a_period_when_history_query_fails(self):
        self.activate()
        self.file.write_text("changed",encoding="utf-8")
        self.api_error=True
        with self.assertRaises(self.hook.HistoryError):
            self.dispatch()
        self.assertEqual(self.uploads,[])
        state=self.action("status")
        self.assertEqual(state["pending"],"2026-10-10")
        self.assertIsNone(state["last_sent"])
        self.api_error=False
        self.clock.return_value+=500
        self.hook.attempt(dict(hook_event_name="SessionStart",source="resume",cwd=str(self.project)))
        self.assertEqual(len(self.uploads),1)
        self.assertNotIn("at-boundary",str(self.generated[0]))
        self.assertEqual(self.dispatch()["state"],"waiting")

    def test_pause_excludes_old_messages_and_revocation_cancels_delivery(self):
        self.activate()
        self.clock.return_value=self.t-80
        self.action("pause")
        self.turns.append(prompt("ignored",self.t-60,"ignore-while-paused"))
        self.clock.return_value=self.t-10
        self.action("resume")
        self.clock.return_value=self.t
        self.dispatch("preview")
        self.assertNotIn("ignore-while-paused",str(self.generated))
        def revoke(*args,**kwargs):
            result=self.ask(*args,**kwargs)
            self.action("history-off")
            return result
        with patch.object(self.hook,"ask",side_effect=revoke), self.assertRaises(ValueError):
            self.dispatch()
        self.assertFalse(self.uploads)

    def test_chunk_failure_reuses_notes_without_discarding_middle(self):
        self.activate()
        self.turns=[prompt("huge",self.t-1,"begin-part"+"材"*51000+"middle-part"+"料"*51000+"end-part")]
        def once(*args,**kwargs):
            if len(self.generated)==1:
                raise RuntimeError("offline")
            return self.ask(*args,**kwargs)
        with patch.object(self.hook,"ask",side_effect=once),self.assertRaises(RuntimeError):
            self.dispatch()
        self.assertEqual(self.uploads,[])
        self.assertEqual(self.dispatch()["state"],"sent")
        all_text=json.dumps(self.generated,ensure_ascii=False)
        for word in ("begin-part","middle-part","end-part"):
            self.assertEqual(all_text.count(word),1)
        self.assertEqual(self.generated[-1]["阶段"],"合并日报")
        self.assertEqual(len(self.uploads),1)
        with contextlib.closing(sqlite3.connect(self.home/"events.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM summary_cache").fetchone(),(0,))
            self.assertEqual(db.execute("SELECT count(*) FROM chat").fetchone(),(0,))

    def test_empty_scan_does_not_advance_confirmed_conversation_boundary(self):
        self.activate()
        self.turns=[]
        self.assertEqual(self.dispatch()["state"],"empty")
        self.assertEqual(self.uploads,[])
        self.clock.return_value+=86400
        self.turns.append(prompt("late-index",self.t-1,"delayed record"))
        self.assertEqual(self.dispatch()["state"],"sent")
        self.assertIn("delayed record",str(self.generated))
