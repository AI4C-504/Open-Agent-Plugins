"""Exercise the Codex → GitHub plugin handoff offline, without any real publication."""
import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parent.parent / "plugins/ai4c-daily"


class TestDelivery(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        # Import only after replacing the home directory, including for hook discovery.
        stack.enter_context(patch.dict(os.environ, {"HOME": str(root), "USERPROFILE": str(root)}))
        stack.enter_context(patch.object(Path, "home", return_value=root))
        spec = importlib.util.spec_from_file_location("report", PLUGIN / "scripts/report.py")
        self.report = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.report)
        self.home = root / "data"
        self.home.mkdir()
        self.project = root / "project"
        self.project.mkdir()
        stack.enter_context(patch.object(self.report, "require_single_job"))
        self.db = stack.enter_context(contextlib.closing(sqlite3.connect(self.home / "events.db")))
        self.db.executescript(self.report.snap.SCHEMA)
        self.cfg = dict(name="测试甲", folder="测试甲", workspace=str(self.project),
                        repository="example-lab/reports", repository_id="12345", branch="trunk",
                        visibility="private", allow_public=False, exclude=[], paused=False,
                        consent=True, auto_publish=False)
        self.morning = dt.datetime(2026, 12, 14, 8, tzinfo=self.report.snap.TZ).timestamp()
        self.report.snap.scan(self.db, self.cfg, self.morning - 3600)

    def invoke(self, action="prepare", text="", day="2026-12-14", sha="", offset=0):
        args = argparse.Namespace(action=action, date=day, sha=sha)
        with patch.object(sys, "stdin", io.StringIO(text)):
            return self.report.run(args, self.db, self.cfg, self.home, self.morning + offset)

    def assert_target(self, result, date):
        self.assertEqual(result["repository"], "example-lab/reports")
        self.assertEqual(result["repository_id"], "12345")
        self.assertEqual(result["branch"], "trunk")
        self.assertEqual(result["visibility"], "private")
        self.assertEqual(result["name"], "测试甲")
        self.assertEqual(result["date"], date)
        self.assertEqual(result["path"], f"daily-reports/测试甲/{date}.md")

    def test_snapshot_draft_retry_mismatch_and_remote_confirmation(self):
        (self.project / "secret-name.md").write_text("private project content")
        self.assertEqual(self.invoke(offset=-1)["state"], "waiting")
        due = self.invoke()
        self.assertEqual(due["state"], "due")
        self.assertNotIn("secret-name", repr(due))
        self.assert_target(due, "2026-12-14")
        with self.assertRaises(ValueError):
            self.invoke("draft", "不应提交的内容 user@example.test")
        draft = self.invoke("draft", "## 进展\n整理资料，仍待复核。")
        self.assert_target(draft, "2026-12-14")
        self.assertEqual(self.invoke(offset=100), draft)
        self.assertEqual(self.invoke("draft","不覆盖已有草稿"), draft)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM scans").fetchone(),(2,))
        with self.assertRaises(ValueError):
            self.invoke("ack", sha="0"*40)
        self.assertEqual(self.invoke(), draft)
        content = (self.home / "reports/2026-12-14.md").read_bytes()
        self.assertEqual(content, draft["content"].encode())
        blob = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\x00" + content).hexdigest()
        sent = self.invoke("ack", sha=blob)
        self.assertEqual(sent["state"], "sent")
        self.assert_target(sent, "2026-12-14")
        self.assertEqual(self.invoke()["state"], "waiting")

    def test_empty_day_does_not_block_later_work(self):
        self.assertEqual(self.invoke()["state"], "waiting")
        (self.project / "new").write_text("second day")
        self.assertEqual(self.invoke(offset=86400)["date"], "2026-12-15")

    def test_draft_survives_another_day(self):
        (self.project / "new").write_text("first")
        self.invoke()
        draft = self.invoke("draft", "第一天摘要")
        (self.project / "new").write_text("second")
        self.assertEqual(self.invoke(offset=86400), draft)
        self.invoke("ack", offset=86400, sha=draft["blob_sha"])
        self.assertEqual(self.invoke(offset=86400)["date"], "2026-12-15")

    def test_pending_draft_precedes_next_report_after_several_offline_days(self):
        (self.project / "notes").write_text("first", encoding="utf-8")
        self.invoke()
        original = self.invoke("draft", "先前未确认的摘要")
        with self.assertRaises(ValueError):
            self.invoke("ack", sha="0" * 40)
        (self.project / "notes").write_text("updated", encoding="utf-8")
        later = 3 * 86400 + 120
        self.assertEqual(self.invoke(offset=later), original)
        # Even a valid hash belongs to a specific pending date.
        with self.assertRaises(ValueError):
            self.invoke("ack", day="2026-12-17", sha=original["blob_sha"], offset=later)
        self.assertEqual(self.invoke("status", offset=later)["pending"], "2026-12-14")
        self.invoke("ack", sha=original["blob_sha"], offset=later)
        with patch.object(self.report.snap, "compare", side_effect=AssertionError("duplicate scan")):
            latest = self.invoke(offset=later + 1)
        self.assertEqual(latest["state"], "due")
        self.assert_target(latest, "2026-12-17")
        self.assertEqual(latest["facts"]["变更次数"], {"修改": 1})
        self.assertEqual(self.db.execute("SELECT day FROM periods ORDER BY day").fetchall(),
                         [("2026-12-14",), ("2026-12-17",)])

    def test_no_activity_when_only_the_reports_directory_changes(self):
        inbox = self.project / "daily-reports" / "测试甲"
        inbox.mkdir(parents=True)
        (inbox / "2026-12-13.md").write_text("existing", encoding="utf-8")
        self.assertEqual(self.invoke()["state"], "waiting")
        (inbox / "2026-12-13.md").write_text("modified", encoding="utf-8")
        self.assertEqual(self.invoke(offset=86400)["state"], "waiting")
        self.assertIsNone(self.invoke("status", offset=86400)["pending"])

    def test_draft_cannot_be_replayed_against_another_destination(self):
        (self.project / "notes").write_text("private work", encoding="utf-8")
        self.invoke()
        original = self.invoke("draft", "仅用于原目标的工作摘要")
        for changes in ({"repository_id": "45678"}, {"repository": "example-lab/other"},
                        {"branch": "alt"}, {"visibility": "public", "allow_public": True},
                        {"name": "测试乙", "folder": "测试乙"}):
            with self.subTest(fields=changes), patch.dict(self.cfg, changes):
                with self.assertRaises(ValueError):
                    self.invoke(offset=1)
                with self.assertRaises(ValueError):
                    self.invoke("ack", sha=original["blob_sha"], offset=2)
        self.assertEqual(self.invoke(offset=3), original)

    def test_switch_requires_explicit_pending_archive_and_fresh_authorization(self):
        (self.project / "notes").write_text("old work", encoding="utf-8")
        self.cfg["auto_publish"] = True
        prepared = self.report.run(argparse.Namespace(action="prepare", scheduled=True),
                                   self.db, self.cfg, self.home, self.morning)
        change = argparse.Namespace(action="set-target", name="测试乙", consent=True,
                                    repo="example-lab/new-reports", repo_id="67890", branch="main",
                                    visibility="private", allow_public=False, archive_pending=True)
        with self.assertRaises(ValueError):
            self.report.run(change, self.db, self.cfg, self.home, self.morning + 1)
        self.report.run(argparse.Namespace(action="release", lease=prepared["lease"]),
                        self.db, self.cfg, self.home, self.morning + 2)
        old = self.invoke("draft", "原仓库草稿", offset=3)
        change.archive_pending = False
        with self.assertRaises(ValueError):
            self.report.run(change, self.db, self.cfg, self.home, self.morning + 4)
        self.assertEqual(self.invoke(offset=5), old)
        (self.project / "before-switch").write_text("earlier work", encoding="utf-8")
        change.archive_pending = True
        state = self.report.run(change, self.db, self.cfg, self.home, self.morning + 6)
        self.assertFalse(state["auto_publish"])
        self.assertIsNone(state["pending"])
        self.assertEqual(state["repository"], change.repo)
        self.assertEqual((self.home / "reports/2026-12-14.md").read_bytes(), old["content"].encode())
        self.assertEqual(self.invoke(offset=7)["state"], "waiting")
        (self.project / "after-switch").write_text("new work", encoding="utf-8")
        due = self.invoke(offset=86400)
        self.assertEqual(due["path"], "daily-reports/测试乙/2026-12-15.md")
        self.assertEqual(due["repository_id"], change.repo_id)
        self.assertEqual(due["branch"], change.branch)
        self.assertEqual(due["facts"]["变更次数"], {"新增": 1})
