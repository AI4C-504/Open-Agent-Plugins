"""Local, opt-in text delta checks. Never read real projects or call Git."""
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "plugins/ai4c-daily/scripts/snapshots.py"
spec = importlib.util.spec_from_file_location("test_snapshots", SCRIPT)
snap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snap)


class TextChanges(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "demo"
        self.root.mkdir()
        self.cfg = dict(workspace=str(self.root), file_details=True, exclude=[])
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(snap.SCHEMA)
        self.start = dt.datetime(2026, 2, 15, 8, tzinfo=snap.TZ).timestamp()
        self.end = self.start + 86400

    def write(self, name, text):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
        return p

    def scan(self, when):
        return snap.scan(self.db, self.cfg, when)

    def test_default_stores_hash_only_and_preview_has_no_content(self):
        del self.cfg["file_details"]
        self.write("demo.py", "a_unique_line")
        self.scan(self.start)
        self.write("demo.py", "another_unique_line")
        self.assertEqual(snap.preview_text(self.db, self.cfg), {})
        self.assertEqual(self.scan(self.end), (1, 1))
        self.assertNotIn("unique_line", "".join(self.db.iterdump()))
        self.assertFalse(snap.text_facts(self.db, self.end)["文件差异"])

    def test_only_modified_lines_are_sent_and_preview_is_read_only(self):
        self.write("sensitive-name.py", "unchanged\nold method\nother context")
        removed = self.write("old.txt", "removed")
        self.scan(self.start)
        self.write("sensitive-name.py", "unchanged\nnew method\nother context")
        self.write("more.md", "新增论点")
        removed.unlink()
        before = self.db.total_changes
        events, preview = snap.preview_changes(self.db, self.cfg)
        self.assertEqual(len(events), 3)
        self.assertEqual(before, self.db.total_changes)
        with patch.object(snap, "fingerprint", wraps=snap.fingerprint) as check:
            self.assertEqual(self.scan(self.end), (2, 3))
            self.assertEqual(check.call_count, 2)
        details = snap.text_facts(self.db, self.end)
        self.assertEqual(preview, details)
        self.assertEqual(details["差异局限"], [])
        delta = {row["变更"]:row["差异"] for row in details["文件差异"]}
        self.assertIn("+新增论点", delta["新增"])
        self.assertIn("-old method\n+new method", delta["修改"])
        self.assertIn("-removed", delta["删除"])
        for unwanted in ["sensitive-name", "unchanged", "other context", "old.txt", "more.md"]:
            self.assertNotIn(unwanted, json.dumps(details))

    def test_excluded_or_unsafe_bodies_have_no_text_baseline(self):
        self.scan(self.start)
        for name, content in [
                ("report.py", "password = 'demo'"),
                ("unreadable.txt", b"\xff"), ("fake-bin.md", b"start\x00end"),
                ("token.txt", "one"), ("config.txt", "two"), (".cloud/prefs.md", "three"),
                ("etc.api_key.txt", "four"), (".ignore.md", "five"), ("secret-data.py", "six"),
                ("secrets.txt", "seven"), ("large.txt", "x" * (snap.TEXT_FILE_LIMIT + 1)),
                ("daily-reports/sample/date.md", "eight"), ("data.txt", "-----BEGIN PRIVATE KEY-----"),
                ("nested/daily-reports/report.md", "nine"), (".git/config", "ten"),
                ("old.txt", "x\n" * 5001)]:
            self.write(name, content)
        count, events = self.scan(self.end)
        self.assertGreater(count, 0)
        self.assertEqual(count, events)
        self.assertEqual(self.db.execute("SELECT * FROM text_base").fetchall(), [])
        facts = snap.text_facts(self.db, self.end)
        self.assertTrue(facts["差异局限"])
        self.assertEqual(facts["文件差异"], [])

    @unittest.skipIf(os.name == "nt", "Symlink creation requires special permissions on Windows")
    def test_links_do_not_import_text_from_outside_workspace(self):
        self.scan(self.start)
        outside = self.root.parent / "outside.txt"
        outside.write_text("outside_canary", encoding="utf-8")
        os.link(outside, self.root / "hard-link.txt")
        (self.root / "file.txt").symlink_to(outside)
        (self.root / "directory").symlink_to(outside.parent, target_is_directory=True)
        self.scan(self.end)
        self.assertNotIn("outside_canary", "".join(self.db.iterdump()))

    def test_failed_scan_keeps_original_text_reference(self):
        self.write("daily.md", "original")
        self.scan(self.start)
        self.write("daily.md", "changed")
        with patch.object(snap, "fingerprint", side_effect=OSError("changed during scan")):
            with self.assertRaises(OSError):
                self.scan(self.end)
        self.assertEqual(self.db.execute("SELECT MAX(ts) FROM scans").fetchone(), (self.start,))
        self.scan(self.end)
        delta = snap.text_facts(self.db, self.end)["文件差异"][0]
        self.assertIn("-original\n+changed", delta["差异"])

    def test_diff_and_total_limits_are_explicit_and_utf8_safe(self):
        self.scan(self.start)
        self.write("a.md", "文" * 20)
        self.write("b.md", "b" * 20)
        with patch.object(snap, "TEXT_TOTAL_LIMIT", 65), patch.object(snap, "DIFF_LIMIT", 34):
            self.scan(self.end)
        self.assertEqual(self.db.execute("SELECT path FROM text_base").fetchall(), [("a.md",)])
        result = snap.text_facts(self.db, self.end)
        self.assertTrue(result["差异局限"])
        self.assertIn("总量上限", "".join(result["差异局限"]))
        text = result["文件差异"][0]["差异"]
        self.assertIn("文", text)
        self.assertNotIn("\ufffd", text)
        self.assertLessEqual(len(text.encode("utf-8")), 34)

    def test_retry_uses_frozen_period_and_switch_or_opt_out_clears_details(self):
        self.write("model.py", "first")
        self.scan(self.start)
        self.write("model.py", "second")
        self.scan(self.end)
        saved = snap.text_facts(self.db, self.end)
        self.write("model.py", "third")
        self.scan(self.end + 86400)
        self.assertEqual(saved, snap.text_facts(self.db, self.end))
        self.assertNotIn("third", str(saved))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM text_delta").fetchone(), (2,))
        periods = self.db.execute("SELECT day,start,end FROM periods ORDER BY day").fetchall()
        scans = self.db.execute("SELECT ts FROM scans ORDER BY ts").fetchall()
        with self.db:
            rebuilt = snap.reset_text_baseline(self.db, self.cfg)
        self.assertIn("model.py", rebuilt)
        self.assertEqual(self.db.execute("SELECT body FROM text_base").fetchall(), [("third",)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM text_delta").fetchone(), (0,))
        self.cfg["file_details"] = False
        with self.db:
            self.assertIsNone(snap.reset_text_baseline(self.db, self.cfg))
        self.assertEqual(self.db.execute("SELECT * FROM text_base").fetchall(), [])
        self.assertFalse(snap.text_facts(self.db, self.end)["文件差异"])
        self.assertEqual(periods, self.db.execute("SELECT day,start,end FROM periods ORDER BY day").fetchall())
        self.assertEqual(scans, self.db.execute("SELECT ts FROM scans ORDER BY ts").fetchall())

    def test_old_database_can_start_opt_in_without_reusing_unrelated_text(self):
        self.cfg["file_details"] = False
        self.write("model.md", "local")
        self.scan(self.start)
        self.write("notes.txt", "pre_opt_in")
        self.cfg["file_details"] = True
        with self.db:
            snap.reset_text_baseline(self.db, self.cfg)
        self.write("model.md", "further work")
        self.write("notes.txt", "pre_opt_in\nconfirmed")
        self.scan(self.end)
        changes = str(snap.text_facts(self.db, self.end))
        self.assertIn("+further work", changes)
        self.assertIn("+confirmed", changes)
        self.assertNotIn("pre_opt_in", changes)
        with self.db:
            self.db.execute("INSERT INTO reports(day,status) SELECT day,'sent' FROM periods")
        self.scan(self.end + 86400)
        self.assertFalse(snap.text_facts(self.db, self.end)["文件差异"])


if __name__ == "__main__":
    unittest.main()
