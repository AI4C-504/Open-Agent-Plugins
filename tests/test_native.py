"""End-to-end CLI and hook tests with isolated users and synthetic GitHub metadata."""
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "ai4c-daily"
NAME = "测试甲"
REPO = "example-lab/reports"
URL = "https://github.com/" + REPO + ".git"
EMAIL = "private+demo@example.test"


class NativePluginTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / "mock user"
        self.project = self.home / "普通项目"
        self.other = self.home / "普通项目-other"
        self.data = self.home / "日报 data"
        for directory in (self.project, self.other, self.data):
            directory.mkdir(parents=True)

        # The public plugin must work with just its code and the user's own settings.
        plugin = root / "bundle" / "plugins" / PLUGIN.name
        for folder in ("scripts", "hooks"):
            for src in (PLUGIN / folder).rglob("*.py"):
                dst = plugin / src.relative_to(PLUGIN)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
        self.report = plugin / "scripts" / "report.py"
        self.hook = plugin / "hooks" / "collect.py"
        self.assertTrue(self.report.is_file())
        self.assertTrue(self.hook.is_file())

        # No inherited shell credentials, real Codex installation or external CLI.
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in ("SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "LANG")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                        CODEX_HOME=str(self.home / ".codex"), PATH=str(root / "empty-bin"),
                        APPDATA=str(self.home / "AppData" / "Roaming"),
                        LOCALAPPDATA=str(self.home / "AppData" / "Local"),
                        XDG_DATA_HOME=str(self.home / ".local" / "share"),
                        XDG_CONFIG_HOME=str(self.home / ".config"),
                        TMPDIR=str(root), TMP=str(root), TEMP=str(root),
                        GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")

    def invoke(self, script, *args, cwd=None, stdin="", error=False):
        proc = subprocess.run([sys.executable, "-IB", "-X", "utf8", str(script), *args],
                              cwd=cwd or self.project, env=self.env, input=stdin,
                              capture_output=True, encoding="utf-8", timeout=20)
        combined = proc.stdout + proc.stderr
        self.assertNotIn(EMAIL, combined.casefold())
        if error:
            self.assertNotEqual(proc.returncode, 0, combined)
        else:
            self.assertEqual(proc.returncode, 0, combined)
        try:
            return json.loads(proc.stdout)
        except ValueError:
            self.fail("Expected JSON on stdout, received " + repr(combined))

    def cli(self, *args, **kwargs):
        return self.invoke(self.report, *args, **kwargs)

    def bind(self, *options, action="bind", name=NAME, repo=URL, repo_id="12345",
             branch="trunk", visibility="private", consent=True, **kwargs):
        args = [action, "--name", name, "--repo", repo, "--repo-id", repo_id,
                "--branch", branch, "--visibility", visibility]
        if consent:
            args.append("--consent")
        return self.cli(*args, *options, **kwargs)

    def collect(self, body, turn="turn-1", *, cwd=None, reply=False):
        directory = cwd or self.project
        event = {"hook_event_name": "Stop" if reply else "UserPromptSubmit",
                 "cwd": str(directory), "session_id": "fixture-session", "turn_id": turn,
                 "last_assistant_message" if reply else "prompt": body}
        self.invoke(self.hook, cwd=directory, stdin=json.dumps(event, ensure_ascii=False))

    def test_https_binding_requires_consent_and_specific_project(self):
        self.bind(consent=False, error=True)
        self.bind(cwd=self.home, error=True)
        self.assertEqual(self.cli("status")["state"], "unbound")
        self.bind()
        state = self.cli("status")
        self.assertEqual(state["name"], NAME)
        self.assertEqual(state["repository"], REPO)
        self.assertEqual(state["repository_id"], "12345")
        self.assertEqual(state["visibility"], "private")
        self.assertEqual(state["branch"], "trunk")
        self.assertEqual(state["directory"], f"daily-reports/{NAME}/")
        self.assertEqual(state["workspace"], str(self.project))
        self.assertIs(state["paused"], False)
        self.assertIs(state["auto_publish"], False)

    def test_directory_plan_requires_consent_and_is_limited_to_personal_path(self):
        self.bind(name="Test User")
        self.cli("init-directory", error=True)
        plan = self.cli("init-directory","--consent")
        self.assertEqual(plan["state"], "planned")
        self.assertEqual(plan["path"], "daily-reports/Test User/.gitkeep")
        self.assertEqual(plan["content"], "")
        self.assertEqual(plan["repository"], REPO)
        self.assertEqual(plan["branch"], "trunk")
        self.assertFalse(self.cli("status")["auto_publish"])
        self.cli("pause")
        self.cli("init-directory", "--consent", error=True)

    def test_short_repo_name_custom_storage_and_name_with_space(self):
        self.bind("--data-dir", str(self.data), name="Test User", repo=REPO)
        self.assertTrue(any(self.data.iterdir()))
        state = self.cli("status")
        self.assertEqual(state["name"], "Test User")
        self.assertEqual(state["repository"], REPO)
        self.collect("custom-location-event")
        self.assertIn("custom-location-event", json.dumps(self.cli("preview")["facts"]))

    def test_nonprivate_targets_require_explicit_permission(self):
        for visibility in ("public", "internal"):
            with self.subTest(visibility=visibility):
                self.bind(visibility=visibility, error=True)
                self.assertEqual(self.cli("status")["state"], "unbound")
        self.bind("--allow-public", visibility="public")
        state = self.cli("status")
        self.assertEqual(state["visibility"], "public")
        self.assertIs(state["auto_publish"], False)

    def test_change_repository_requires_confirmation_and_deactivates_old_publishing(self):
        self.bind()
        self.collect("activity-before-switch")
        (self.project / "notes.md").write_text("before", encoding="utf-8")
        self.cli("auto-on", "--consent")
        self.assertTrue(self.cli("status")["auto_publish"])
        target = dict(action="set-target", name="Test User",
                      repo="git@github.com:other-lab/logs.git", repo_id="56789", branch="default")
        self.bind(**target, cwd=self.other, error=True)
        self.bind(**target, consent=False, error=True)
        self.bind(**target, visibility="public", error=True)
        before = self.cli("status")
        self.assertEqual(before["repository"], REPO)
        self.assertTrue(before["auto_publish"])
        self.bind(**target)
        after = self.cli("status")
        self.assertFalse(after["auto_publish"])
        self.assertEqual(after["repository"], "other-lab/logs")
        self.assertEqual(after["repository_id"], "56789")
        self.assertEqual(after["branch"], "default")
        self.assertEqual(after["name"], "Test User")
        self.assertEqual(after["directory"], "daily-reports/Test User/")
        self.assertEqual(after["workspace"], str(self.project))
        self.collect("activity-after-switch", turn="turn-2")
        preview = self.cli("preview")["facts"]
        self.assertEqual(preview["文件数"], 0)
        self.assertNotIn("activity-before-switch", json.dumps(preview))
        self.assertIn("activity-after-switch", json.dumps(preview))

    def test_rejects_misdirected_credential_bearing_and_malformed_urls(self):
        for repo in ("https://github.com.example.test/org/repo", "https://github.com@evil.test/a/b",
                     "https://user:fake-credential@github.com/org/repo", "git@evil.test:org/repo.git",
                     "http://github.com/org/repo", "org/../repo", "org/%2e%2e", "org/repo/tree/main",
                     "https://github.com/org/repo?token=fake-credential", "org/repo#main", "org/.."):
            with self.subTest(repo=repo):
                result = self.bind(repo=repo, error=True)
                self.assertNotIn("fake-credential", json.dumps(result))
        self.assertEqual(self.cli("status")["state"], "unbound")

    def test_rejects_invalid_identity_and_metadata_before_binding(self):
        for name in ("", ".", "..", "../other", "a/b", "a\\b", "a\nb", "a:stream",
                     "a%2Fb", "NUL", "CoM1", "bad ", "a\u202eb"):
            with self.subTest(name=name):
                self.bind(name=name, error=True)
        for repo_id in ("0", "not-a-number"):
            with self.subTest(repo_id=repo_id):
                self.bind(repo_id=repo_id, error=True)
        for branch in ("../other", "bad ref", "trunk\nother"):
            with self.subTest(branch=branch):
                self.bind(branch=branch, error=True)
        self.assertEqual(self.cli("status")["state"], "unbound")

    def test_storage_rejects_relative_nonempty_and_overlapping_locations(self):
        sentinel = self.data / "keep.txt"
        sentinel.write_text("unchanged", encoding="utf-8")
        inside = self.project / "inside"
        inside.mkdir()
        for location in ("relative", str(self.data), str(inside)):
            with self.subTest(location=location):
                self.bind("--data-dir", location, error=True)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")
        self.assertEqual(list(self.data.iterdir()), [sentinel])
        self.assertEqual(list(inside.iterdir()), [])

    def test_binding_cannot_be_replaced_or_read_from_another_project(self):
        self.bind()
        self.collect("original-project-message")
        self.bind(error=True)
        self.bind(cwd=self.other, error=True)
        wrong_project = self.cli("preview", cwd=self.other, error=True)
        self.assertNotIn("original-project-message", json.dumps(wrong_project))
        self.assertEqual(self.cli("status")["workspace"], str(self.project))
        self.assertIn("original-project-message", json.dumps(self.cli("preview")["facts"]))

    def test_preview_counts_file_changes_without_paths_or_contents_or_advancing_baseline(self):
        changed = self.project / "private-modified.txt"
        removed = self.project / "private-removed.txt"
        created = self.project / "private-directory" / "private-added.txt"
        changed.write_text("before", encoding="utf-8")
        removed.write_text("before", encoding="utf-8")
        self.bind()
        changed.write_text("unpublished file content", encoding="utf-8")
        removed.unlink()
        created.parent.mkdir()
        created.write_text("unpublished file content", encoding="utf-8")
        for _ in range(2):
            facts = self.cli("preview")["facts"]
            self.assertNotIn("文件", facts)
            self.assertEqual(facts["文件数"], 3)
            self.assertEqual(facts["变更次数"], {"新增": 1, "修改": 1, "删除": 1})
            text = json.dumps(facts, ensure_ascii=False)
            for forbidden in (self.project.name, changed.name, removed.name, created.name,
                              created.parent.name, "unpublished file content"):
                self.assertNotIn(forbidden, text)

    def test_hooks_filter_sibling_project_deduplicate_events_and_redact(self):
        child = self.project / "src"
        child.mkdir()
        self.bind()
        self.collect("sibling-event", "other-turn", cwd=self.other)
        for _ in range(2):
            self.collect("accepted-input " + EMAIL, cwd=child)
        self.collect("accepted-reply password=do-not-export", cwd=child, reply=True)
        facts = self.cli("preview")["facts"]
        self.assertEqual(facts["用户输入数"], 1)
        self.assertEqual(facts["助手回复数"], 1)
        text = json.dumps(facts)
        self.assertIn("accepted-input", text)
        self.assertIn("accepted-reply", text)
        for forbidden in ("sibling-event", "do-not-export", "fixture-session", EMAIL):
            self.assertNotIn(forbidden, text)

    def test_unbound_hooks_and_generated_reports_do_not_enter_preview(self):
        self.collect("unbound-user-message")
        self.bind()
        for folder in ("daily-report", "daily-reports"):
            inbox = self.project / folder / "demo"
            inbox.mkdir(parents=True)
            (inbox / "generated.md").write_text("generated report", encoding="utf-8")
        self.collect("[AI4C-SCHEDULED-REPORT] generated-input")
        self.collect("[AI4C-SCHEDULED-REPORT] generated-reply", reply=True)
        facts = self.cli("preview")["facts"]
        self.assertEqual(facts["文件数"], 0)
        self.assertEqual(facts["对话"], [])

    def test_pause_stops_hooks_and_resume_keeps_prior_history(self):
        self.bind()
        self.collect("event-before")
        self.cli("pause")
        self.assertIs(self.cli("status")["paused"], True)
        self.collect("event-while-paused", "turn-2")
        self.cli("preview", error=True)
        self.cli("prepare", error=True)
        self.cli("resume")
        self.assertIs(self.cli("status")["paused"], False)
        self.collect("event-after", "turn-3")
        text = json.dumps(self.cli("preview")["facts"])
        self.assertIn("event-before", text)
        self.assertIn("event-after", text)
        self.assertNotIn("event-while-paused", text)

    def test_active_legacy_setup_for_same_workspace_blocks_double_collection(self):
        for package in ("workspace-daily", "ai4c-codex-daily"):
            legacy = self.home / ".local" / "share" / package / "config.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text(json.dumps({"workspace": str(self.project), "paused": False}),
                              encoding="utf-8")
            self.bind(error=True)
            legacy.write_text(json.dumps({"workspace": str(self.project), "paused": True}),
                              encoding="utf-8")
        self.bind()
        self.assertEqual(self.cli("status")["workspace"], str(self.project))

    def test_preview_caps_excerpts_and_preserves_event_count(self):
        self.bind()
        for i in range(61):
            self.collect("sample-event-%02d" % i, "turn-%02d" % i)
        facts = self.cli("preview")["facts"]
        self.assertEqual(facts["用户输入数"], 61)
        self.assertEqual(len(facts["对话"]), 60)
        self.assertEqual(facts["对话"][0]["摘录"], "sample-event-00")
        self.assertEqual(facts["对话"][-1]["摘录"], "sample-event-60")

    def test_prepare_immediately_after_bind_waits_until_next_morning(self):
        # 08:00 in Shanghai coincides with midnight UTC.
        before = dt.datetime.now(dt.timezone.utc).date()
        self.bind()
        self.collect("morning-wait-event")
        response = self.cli("prepare")
        if dt.datetime.now(dt.timezone.utc).date() != before:
            self.skipTest("The scheduled boundary passed during this test")
        self.assertEqual(response["state"], "waiting")
        self.assertNotIn("morning-wait-event", json.dumps(response))
        self.assertIn("morning-wait-event", json.dumps(self.cli("preview")["facts"]))


if __name__ == "__main__":
    unittest.main()
