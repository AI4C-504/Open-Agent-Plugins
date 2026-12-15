"""Boundary, privacy and pagination checks with an in-memory history server."""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


spec = importlib.util.spec_from_file_location(
    "history", Path(__file__).resolve().parents[1]/"plugins/ai4c-daily/scripts/history.py")
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


class Reader(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.calls = []
        self.row = dict(id="active",cwd=str(self.root),createdAt=1,updatedAt=120,preview="omit-preview")
        self.turn = dict(id="turn1",startedAt=20,completedAt=103,itemsView="full",items=[
            dict(type="userMessage",id="one",startedAtMs=99999,content=[dict(type="text",text="omit-start")]),
            dict(type="agentMessage",id="two",completedAtMs=100000,text="included"),
            dict(type="agentMessage",id="three",completedAtMs=110000,text="omit-next"),
            dict(type="reasoning",id="four",completedAtMs=101000,content="omit-private"),
            dict(type="commandExecution",id="five",completedAtMs=107000,command="omit-command",exitCode=0),
            dict(type="userMessage",id="six",startedAtMs=109999,content=[
                dict(type="text",text="new question https://example.test/access?key=omit-url"),
                dict(type="localImage",path="omit-attachment")]),
            dict(type="agentMessage",id="seven",completedAtMs=105000,text="paused")])

    def call(self,method,params):
        self.calls.append((method,params))
        if method=="thread/list":
            if params["archived"]:
                return {"data":[self.row]}
            if "cursor" not in params:
                return {"data":[dict(self.row,id="foreign",cwd=str(self.root)+"-other")],"nextCursor":"more"}
            return {"data":[self.row]}
        self.assertEqual(params["threadId"],"active")
        return {"data":[self.turn]}

    def read(self):
        return history.read(self,self.root,100,110,[(104,106)],lambda s:s)

    def test_millisecond_window_redaction_and_overlapping_pages(self):
        facts=self.read()
        self.assertEqual(facts["会话数"],1)
        self.assertEqual(facts["记录数"],3)
        self.assertEqual(facts["用户输入数"],1)
        self.assertEqual(facts["助手回复数"],1)
        self.assertEqual(facts["对话"][0]["内容"],"included")
        self.assertIn("退出码 0",str(facts))
        self.assertNotIn("omit-",str(facts))
        self.assertNotIn("paused",str(facts))
        self.assertEqual(len([m for m,p in self.calls if m=="thread/turns/list"]),1)

    def test_undated_message_in_old_thread_is_not_guessed_from_update_time(self):
        self.turn=dict(id="timeless",items=[dict(type="agentMessage",id="m",text="unattributed")])
        facts=self.read()
        self.assertEqual(facts["记录数"],0)
        self.assertIn("时间",str(facts["局限"]))
        self.assertNotIn("unattributed",str(facts))

    def test_refuses_summarized_history_and_broken_pagination(self):
        self.turn["itemsView"]="summary"
        with self.assertRaises(ValueError):
            self.read()
        self.call=lambda *args:dict(data=[],nextCursor="stuck")
        with self.assertRaises(ValueError):
            self.read()
