"""SessionStart integration with a temporary profile, simulated CLI and in-memory GitHub."""
import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


HOOK = Path(__file__).resolve().parent.parent / "plugins/ai4c-daily/hooks/catchup.py"
DAY = "2026-12-14"
TARGET = f"daily-reports/测试甲/{DAY}.md"


class TestCatchup(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, {"HOME": str(root), "USERPROFILE": str(root)}, clear=True))
        stack.enter_context(patch.object(Path, "home", return_value=root))
        stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        stack.enter_context(patch("subprocess.Popen", side_effect=AssertionError("real process forbidden")))
        self.cli = stack.enter_context(patch("subprocess.run", side_effect=self.fake_run))
        spec = importlib.util.spec_from_file_location("catchup", HOOK)
        self.hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hook)
        self.resolve_cli = stack.enter_context(patch.object(self.hook, "cli_command", return_value=["fake-cli"]))
        self.report = self.hook.report
        self.home = self.report.collector.HOME
        self.assertTrue(self.home.is_relative_to(root))
        self.report.ROOT = root / "synthetic-plugin"
        self.hook.ROOT = self.report.ROOT
        self.target = dict(repository="example-lab/reports", repository_id="12345", branch="trunk", visibility="private")
        self.metadata = dict(self.target, push=True, archived=False)
        self.receipt_changes = {}
        self.project, self.other = root / "private-bound-project", root / "unrelated-project"
        self.project.mkdir()
        self.other.mkdir()
        clock = stack.enter_context(patch.object(self.report.time, "time"))
        morning = dt.datetime(2026, 12, 14, 8, tzinfo=self.report.snap.TZ).timestamp()
        clock.return_value = morning - 3600
        args = argparse.Namespace(name="测试甲", consent=True, data_dir=None, repo="https://github.com/example-lab/reports.git",
                                  repo_id="12345", branch="trunk", visibility="private")
        self.report.bind(args, self.home, self.project)
        self.action("auto-on", consent=True)
        clock.return_value = morning - 60
        (self.project / "hidden-filename.md").write_text("raw-file-content", encoding="utf-8")
        for path, prompt in [(self.project, "private-excerpt user@example.test token=secret_canary"),
                             (self.other, "unrelated-conversation")]:
            self.report.collector.collect(dict(hook_event_name="UserPromptSubmit", cwd=str(path),
                                               session_id="private-session", turn_id="private-turn",
                                               prompt=prompt))
        clock.return_value = morning + 9000
        self.event = dict(hook_event_name="SessionStart", source="startup", cwd=str(self.other),
                          session_id="unrelated-session", transcript_path="unrelated-transcript")
        self.summary = "已核对本轮变更，结果仍待复核。"
        self.facts, self.uploads, self.remote = [], [], {}
        self.bad_receipt = False

    def action(self, operation, **options):
        return self.report.execute(argparse.Namespace(action=operation, **options), self.home, self.project)

    def fake_run(self, cmd, **kwargs):
        self.assertEqual(cmd[:2], ["fake-cli", "exec"])
        self.assertEqual(cmd[-1], "-")
        self.assertIn("--ephemeral", cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertIn("shell_tool", cmd)
        self.assertEqual(kwargs["env"][self.hook.CHILD], "1")
        cwd = Path(kwargs["cwd"])
        self.assertEqual(cwd.parent, self.home)
        out = Path(cmd[cmd.index("--output-last-message") + 1])
        self.assertEqual(out.parent, cwd)
        schema = self.report.read(Path(cmd[cmd.index("--output-schema") + 1]))
        prompt = kwargs["input"].decode("utf-8")
        instructions, raw = prompt.rsplit("\n", 1)
        data = json.loads(raw)
        for canary in ("private-bound-project", "hidden-filename", "raw-file-content",
                       "user@example.test", "secret_canary", "private-session", "private-turn", "unrelated-"):
            self.assertNotIn(canary, prompt)
        if instructions == self.hook.CHECK:
            self.assertEqual(data, {"repository_id":"12345"})
            self.assertNotIn("private-excerpt", prompt)
            self.assertNotIn("测试甲", prompt)
            result = dict(self.metadata)
            self.assertEqual(set(schema["required"]),set(result))
        elif instructions == self.hook.SUMMARY:
            self.assertEqual(set(schema["required"]), {"body"})
            self.assertIn("--ignore-user-config", cmd)
            disabled = {cmd[i + 1] for i, flag in enumerate(cmd) if flag == "--disable"}
            self.assertTrue({"apps", "plugins", "shell_tool"} <= disabled)
            self.facts.append(data)
            result = {"body": self.summary}
        else:
            self.assertEqual(instructions, self.hook.DELIVER)
            self.assertEqual(set(schema["required"]), {"verified", "blob_sha", "repository_id", "branch", "path"})
            self.assertEqual(set(data), {"name", "date", "path", "content"} | self.target.keys())
            self.assertEqual({k:data[k] for k in self.target},self.target)
            self.assertEqual((data["name"], data["date"], data["path"]), ("测试甲", DAY, TARGET))
            self.assertNotIn("private-excerpt", prompt)
            self.assertNotIn("对话", data)
            self.uploads.append(data)
            # Create only. Simulate a readback from GitHub, retaining any existing bytes.
            stored = self.remote.setdefault(TARGET, data["content"].encode("utf-8"))
            blob = hashlib.sha1(b"blob " + str(len(stored)).encode() + b"\0" + stored).hexdigest()
            self.assertNotIn(blob, prompt)
            result = {"verified": stored == data["content"].encode("utf-8"),
                      "blob_sha": "0" * 40 if self.bad_receipt else blob, "repository_id":data["repository_id"],
                      "branch":data["branch"],"path":data["path"]}
            result.update(self.receipt_changes)
        out.write_text(json.dumps(result), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    def test_read_only_check_blocks_wrong_destination_without_sending_data(self):
        self.action("auto-off")
        with patch.object(Path, "cwd", return_value=self.project):
            self.assertEqual(self.hook.check_access()["repository"], self.target["repository"])
            self.metadata["repository_id"] = "11111"
            with self.assertRaises(ValueError):
                self.hook.check_access()
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.facts, [])
        self.assertFalse(self.action("status")["auto_publish"])
        self.assertIsNone(self.action("status")["pending"])

    def test_no_delivery_after_target_or_permission_changes(self):
        for field, value in (("repository_id","999"),("visibility","public"),("branch","main"),
                             ("repository","different-owner/reports"),("push",False),("archived",True)):
            with self.subTest(field=field), patch.dict(self.metadata, {field:value}):
                with self.assertRaises(ValueError):
                    self.hook.attempt(self.event)
                self.assertEqual(self.uploads, [])
                self.assertEqual(self.action("status")["pending"], DAY)
        self.assertEqual(len(self.facts),1)
        self.assertIn(DAY,self.hook.attempt(self.event)["systemMessage"])
        self.assertEqual(len(self.uploads),1)

    def test_receipt_for_another_path_branch_or_repo_is_rejected(self):
        for key, value in (("repository_id","999"),("branch","main"),("path","README.md")):
            with patch.dict(self.receipt_changes, {key:value}):
                with self.assertRaises(ValueError):
                    self.hook.attempt(self.event)
                self.assertEqual(self.action("status")["pending"],DAY)
        self.assertEqual(len(self.facts),1)
        self.assertEqual(len(self.remote),1)

    def test_changing_target_never_retargets_an_earlier_draft(self):
        self.bad_receipt = True
        with self.assertRaises(ValueError):
            self.hook.attempt(self.event)
        new = dict(repo="new-org/project", repo_id="111", branch="dev", name="测试乙",
                   visibility="private", consent=True)
        with self.assertRaises(ValueError):
            self.action("set-target",**new)
        self.assertEqual(self.action("status")["repository"], "example-lab/reports")
        with patch.object(self.report.time, "time", return_value=self.report.time.time()+1):
            state=self.action("set-target",archive_pending=True,**new)
        self.assertFalse(state["auto_publish"])
        self.assertIsNone(state["pending"])
        self.assertTrue((self.home / "reports" / f"{DAY}.md").exists())
        self.assertEqual(self.hook.attempt(self.event), {})
        self.assertEqual(len(self.uploads),1)
        self.assertEqual(self.action("status")["repository"], "new-org/project")

    def test_offline_or_blocked_write_keeps_draft_and_releases_lease(self):
        def blocked(cmd, **kwargs):
            if self.hook.DELIVER in kwargs["input"].decode("utf-8"):
                raise subprocess.CalledProcessError(1, cmd)
            return self.fake_run(cmd, **kwargs)
        self.cli.side_effect = blocked
        with self.assertRaises(subprocess.CalledProcessError):
            self.hook.attempt(self.event)
        self.assertEqual(self.action("status")["pending"], DAY)
        self.assertIsNone(self.action("status")["last_sent"])
        self.assertEqual(self.remote, {})
        self.cli.side_effect = self.fake_run
        self.hook.attempt(dict(self.event, source="resume"))
        self.assertEqual(self.action("status")["last_sent"], DAY)
        self.assertEqual(len(self.facts), 1)
        self.assertEqual(len(self.uploads), 1)

    def test_pausing_during_summary_prevents_write(self):
        def pause_after_summary(cmd, **kwargs):
            result = self.fake_run(cmd, **kwargs)
            self.action("auto-off")
            return result
        self.cli.side_effect = pause_after_summary
        with self.assertRaises(ValueError):
            self.hook.attempt(self.event)
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.action("status")["pending"], DAY)

    def test_other_project_only_triggers_submission_of_bound_project(self):
        message = self.hook.attempt(self.event)
        self.assertIn(DAY, message["systemMessage"])
        self.assertEqual(self.cli.call_count, 3)
        self.assertEqual(len(self.facts), 1)
        self.assertEqual(self.facts[0]["文件数"], 1)
        self.assertEqual(self.facts[0]["用户输入数"], 1)
        self.assertIn("private-excerpt", self.facts[0]["对话"][0]["摘录"])
        for call in self.resolve_cli.call_args_list:
            self.assertEqual(call.args, (self.project,))
        self.assertEqual(self.remote, {TARGET: f"# 测试甲 · {DAY}\n\n{self.summary}\n".encode("utf-8")})
        self.assertIsNone(self.action("status")["pending"])
        with contextlib.closing(sqlite3.connect(self.home / "events.db")) as db:
            self.assertEqual(db.execute("SELECT day,status FROM reports").fetchall(), [(DAY, "sent")])
        self.assertEqual(self.hook.attempt(dict(self.event, source="resume")), {})
        self.assertEqual(self.cli.call_count, 3)
        self.assertFalse(list(self.home.glob("ai4c-run-*")))

    def test_bad_blob_keeps_draft_and_retries_without_another_summary(self):
        self.bad_receipt = True
        with self.assertRaises(ValueError):
            self.hook.attempt(self.event)
        self.assertEqual(self.action("status")["pending"], DAY)
        self.assertEqual((self.home / "reports" / f"{DAY}.md").read_bytes(), self.remote[TARGET])
        self.bad_receipt = False
        self.assertIn(DAY, self.hook.attempt(dict(self.event, source="resume"))["systemMessage"])
        self.assertEqual(len(self.facts), 1)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(self.uploads[0], self.uploads[1])
        self.assertIsNone(self.action("status")["pending"])

    def test_conflict_and_unsafe_model_output_do_not_publish(self):
        self.summary = "请联系 user@example.test"
        with self.assertRaises(ValueError):
            self.hook.attempt(self.event)
        self.assertEqual(self.uploads, [])
        self.summary = "仅汇总确认过的变化。"
        self.remote[TARGET] = b"existing report"
        with self.assertRaises(ValueError):
            self.hook.attempt(self.event)
        self.assertEqual(self.remote[TARGET], b"existing report")
        self.assertEqual(self.action("status")["pending"], DAY)

    def test_child_sessions_other_events_and_disabled_hook_do_nothing(self):
        with patch.dict(os.environ, {self.hook.CHILD: "1"}):
            self.assertEqual(self.hook.attempt(self.event), {})
        for event in (dict(self.event, cwd=str(self.home / "ai4c-run-child")),
                      dict(self.event, source="compact"), dict(self.event, source="fork"),
                      dict(self.event, hook_event_name="Stop")):
            self.assertEqual(self.hook.attempt(event), {})
        self.action("pause")
        self.assertEqual(self.hook.attempt(self.event), {})
        self.action("resume")
        self.action("auto-off")
        self.assertEqual(self.hook.attempt(self.event), {})
        self.cli.assert_not_called()
        self.resolve_cli.assert_not_called()
        self.assertIsNone(self.action("status")["pending"])


if __name__ == "__main__":
    unittest.main()
