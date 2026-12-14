"""Exercise the scheduled and catch-up paths with a private clock, home and database."""
import argparse
import contextlib
import datetime as dt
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


class TestSchedule(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        # The collector resolves its location on import. Keep even that lookup local.
        stack.enter_context(patch.dict(os.environ, {"HOME": str(root), "USERPROFILE": str(root)}))
        stack.enter_context(patch.object(Path, "home", return_value=root))
        spec = importlib.util.spec_from_file_location("report", PLUGIN / "scripts/report.py")
        self.report = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.report)
        stack.enter_context(patch.object(self.report, "require_single_job"))
        self.home = root / "data"
        self.home.mkdir()
        self.project = root / "project"
        self.project.mkdir()
        self.config = self.home / "config.json"
        self.database = self.home / "events.db"
        # Existing bindings have collection consent only.
        cfg = dict(name="测试甲", folder="测试甲", workspace=str(self.project),
                   repository="example-lab/reports", repository_id="12345", branch="trunk",
                   visibility="private", allow_public=False,
                   exclude=[], paused=False, consent=True)
        snap = self.report.snap
        snap.atomic(self.config, snap.encode(cfg))
        self.morning = dt.datetime(2026, 12, 14, 8, tzinfo=snap.TZ).timestamp()
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.executescript(snap.SCHEMA)
            snap.scan(db, cfg, self.morning - 3600)
        (self.project / "notes.md").write_text("first change", encoding="utf-8")

    def invoke(self, action="prepare", *, offset=0, scheduled=True, consent=False,
               lease=None, date="2026-12-14", text="", sha=""):
        args = argparse.Namespace(action=action, date=date, sha=sha, lease=lease,
                                  consent=consent, scheduled=scheduled and action == "prepare")
        # Each CLI invocation starts from persisted state, including the lease.
        cfg = self.report.read(self.config)
        with contextlib.closing(sqlite3.connect(self.database)) as db, \
                patch.object(sys, "stdin", io.StringIO(text)):
            return self.report.run(args, db, cfg, self.home, self.morning + offset)

    def enable(self):
        self.invoke("auto-on", consent=True, offset=-60)
        self.assertTrue(self.invoke("status", offset=-60)["auto_publish"])

    def test_collection_consent_never_enables_automatic_submission(self):
        self.assertFalse(self.invoke("status", offset=-180)["auto_publish"])
        with self.assertRaises(ValueError):
            self.invoke("auto-on", offset=-120)
        with patch.object(self.report.snap, "compare", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(self.invoke(offset=-90)["state"], "disabled")
            self.enable()
            self.assertEqual(self.invoke(offset=-1)["state"], "waiting")
            self.invoke("auto-off")
            self.assertFalse(self.invoke("status")["auto_publish"])
            self.assertEqual(self.invoke()["state"], "disabled")
        self.assertEqual(self.invoke(scheduled=False)["state"], "due")

    def test_disabling_mid_run_revokes_old_lease_and_preserves_work(self):
        self.enable()
        owner = self.invoke()["lease"]
        self.invoke("auto-off", offset=1)
        self.assertEqual(self.invoke(offset=2)["state"], "disabled")
        with self.assertRaises(ValueError):
            self.invoke("draft", offset=3, lease=owner, text="已停用的任务")
        self.invoke("auto-on", offset=4, consent=True)
        retry = self.invoke(offset=5)
        self.assertEqual(retry["state"], "due")
        self.assertNotEqual(retry["lease"], owner)
        self.assertEqual(retry["facts"]["文件数"], 1)
        self.invoke("pause", offset=6)
        self.assertEqual(self.invoke(offset=7)["state"], "disabled")
        with self.assertRaises(ValueError):
            self.invoke("auto-on", offset=8, consent=True)

    def test_revocation_after_drafting_blocks_confirmation_without_losing_the_draft(self):
        self.enable()
        owner = self.invoke()["lease"]
        draft = self.invoke("draft", lease=owner, text="待确认的工作摘要")
        self.invoke("auto-off", offset=1)
        with self.assertRaises(ValueError):
            self.invoke("ack", lease=owner, offset=2, sha=draft["blob_sha"])
        state = self.invoke("status", offset=3)
        self.assertFalse(state["auto_publish"])
        self.assertIsNone(state["last_sent"])
        self.assertEqual(state["pending"], "2026-12-14")
        self.assertEqual(self.invoke(offset=4)["state"], "disabled")
        self.invoke("auto-on", consent=True, offset=5)
        retry = self.invoke(offset=6)
        self.assertNotEqual(retry["lease"], owner)
        for field in ("path", "content", "blob_sha", "repository", "repository_id", "branch"):
            self.assertEqual(retry[field], draft[field])
        with self.assertRaises(ValueError):
            self.invoke("ack", offset=7, lease=owner, sha=draft["blob_sha"])
        self.invoke("ack", offset=8, lease=retry["lease"], sha=draft["blob_sha"])
        self.assertEqual(self.invoke("status", offset=9)["last_sent"], "2026-12-14")

    def test_racing_startup_and_timer_only_one_can_draft_and_ack(self):
        self.enable()
        due = self.invoke()
        self.assertEqual(due["state"], "due")
        lease = due["lease"]
        self.assertTrue(lease)
        for scheduled in (True, False):
            self.assertEqual(self.invoke(scheduled=scheduled)["state"], "busy")
        for wrong in (None, "0" * len(lease)):
            with self.assertRaises(ValueError):
                self.invoke("draft", lease=wrong, text="无效草稿")
            with self.assertRaises(ValueError):
                self.invoke("release", lease=wrong)
        draft = self.invoke("draft", lease=lease, text="已整理资料。")
        self.assertIn("已整理资料。", draft["content"])
        self.assertEqual(self.invoke(offset=1)["state"], "busy")
        for wrong in (None, "0" * len(lease)):
            with self.assertRaises(ValueError):
                self.invoke("ack", offset=2, lease=wrong, sha=draft["blob_sha"])
        result = self.invoke("ack", offset=3, lease=lease, sha=draft["blob_sha"])
        self.assertEqual(result["state"], "sent")
        self.assertEqual(self.invoke(offset=4)["state"], "waiting")

    def test_release_allows_immediate_retry_of_identical_draft(self):
        self.enable()
        owner = self.invoke()["lease"]
        draft = self.invoke("draft", lease=owner, text="已完成初步检查。")
        with self.assertRaises(ValueError):
            self.invoke("ack", lease=owner, sha="0" * 40)
        self.invoke("release", lease=owner, offset=1)
        retry = self.invoke(offset=2)
        self.assertEqual(retry["state"], "draft")
        self.assertNotEqual(retry["lease"], owner)
        self.assertEqual(retry["content"], draft["content"])
        self.assertEqual(retry["blob_sha"], draft["blob_sha"])
        with self.assertRaises(ValueError):
            self.invoke("ack", lease=owner, offset=3, sha=draft["blob_sha"])
        result = self.invoke("ack", lease=retry["lease"], offset=4, sha=retry["blob_sha"])
        self.assertEqual(result["state"], "sent")

    def test_interrupted_worker_expires_after_twelve_minutes(self):
        self.enable()
        owner = self.invoke()["lease"]
        self.assertEqual(self.invoke(offset=12 * 60 - 1)["state"], "busy")
        with patch.object(self.report.snap, "compare", side_effect=AssertionError("duplicate scan")):
            retry = self.invoke(offset=12 * 60 + 1)
        self.assertEqual(retry["state"], "due")
        self.assertNotEqual(retry["lease"], owner)
        with self.assertRaises(ValueError):
            self.invoke("draft", lease=owner, text="过期草稿", offset=12 * 60 + 2)

    def test_first_launch_at_ten_thirty_only_scans_and_sends_once(self):
        self.enable()
        reopen = 2 * 3600 + 1800
        due = self.invoke(offset=reopen)
        self.assertEqual(due["state"], "due")
        self.assertEqual(due["date"], "2026-12-14")
        draft = self.invoke("draft", offset=reopen + 1, lease=due["lease"], text="完成初步整理。")
        self.invoke("ack", offset=reopen + 2, lease=due["lease"], sha=draft["blob_sha"])
        (self.project / "later.md").write_text("later change", encoding="utf-8")
        with patch.object(self.report.snap, "compare", side_effect=AssertionError("duplicate scan")):
            for offset in (reopen + 3, 10 * 3600, 86399):
                self.assertEqual(self.invoke(offset=offset)["state"], "waiting")
        tomorrow = self.invoke(offset=86400)
        self.assertEqual(tomorrow["date"], "2026-12-15")
        self.assertEqual(tomorrow["facts"]["文件数"], 1)

    def test_catch_up_before_eight_keeps_today_available(self):
        self.enable()
        # The first launch since binding is Dec 15 at 07:30 Shanghai time.
        reopen = 86400 - 1800
        missed = self.invoke(offset=reopen)
        self.assertEqual(missed["state"], "due")
        self.assertEqual(missed["date"], "2026-12-14")
        self.assertEqual(missed["facts"]["日期"], missed["date"])
        self.assertEqual(missed["path"], "daily-reports/测试甲/2026-12-14.md")
        draft = self.invoke("draft", offset=reopen + 1, lease=missed["lease"], text="补报昨日进展。")
        self.invoke("ack", offset=reopen + 2, lease=missed["lease"], sha=draft["blob_sha"])
        (self.project / "new.md").write_text("next change", encoding="utf-8")
        self.assertEqual(self.invoke(offset=86399)["state"], "waiting")
        today = self.invoke(offset=86400)
        self.assertEqual(today["state"], "due")
        self.assertEqual(today["date"], "2026-12-15")
        self.assertEqual(today["path"], "daily-reports/测试甲/2026-12-15.md")
        self.assertEqual(today["facts"]["开始"], missed["facts"]["截止"])
        self.assertEqual(today["facts"]["文件数"], 1)

    def test_multi_day_gap_uses_one_real_snapshot_and_latest_due_date(self):
        self.enable()
        # Four mornings elapsed. The first new session is Dec 17 at 18:00.
        reopened = 3 * 86400 + 10 * 3600
        due = self.invoke(offset=reopened)
        self.assertEqual(due["date"], "2026-12-17")
        self.assertEqual(due["path"], "daily-reports/测试甲/2026-12-17.md")
        self.assertEqual(due["facts"]["开始"], "2026-12-14T07:00:00+08:00")
        self.assertEqual(due["facts"]["截止"], "2026-12-17T18:00:00+08:00")
        self.assertEqual(due["facts"]["变更次数"], {"新增": 1})
        self.assertTrue(any("净变化" in msg for msg in due["facts"]["局限"]))
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT day FROM periods").fetchall(), [("2026-12-17",)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM scans").fetchone(), (2,))
        draft = self.invoke("draft", offset=reopened + 1, date=due["date"],
                            lease=due["lease"], text="仅合并统计两次快照间的变化。")
        self.invoke("ack", offset=reopened + 2, date=due["date"],
                    lease=due["lease"], sha=draft["blob_sha"])
        self.assertEqual(self.invoke(offset=reopened + 3)["state"], "waiting")
        state = self.invoke("status", offset=reopened + 4)
        self.assertEqual(state["last_sent"], "2026-12-17")
        self.assertEqual(state["next_day"], "2026-12-18")
        self.assertIsNone(state["pending"])


if __name__ == "__main__":
    unittest.main()
