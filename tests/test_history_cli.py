"""Optional offline integration test. Set AI4C_TEST_CLI=1 to use an installed Codex CLI."""
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID


SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/ai4c-daily/scripts"
BASE = int(dt.datetime(2026, 1, 5, tzinfo=dt.timezone.utc).timestamp())


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def timestamp(second):
    return dt.datetime.fromtimestamp(second, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def uuid7(second):
    return str(UUID(int=((second * 1000) << 80) | (7 << 76) | (2 << 62) | 42))


def synthetic_session(home, cwd, name, offset, source="cli", archived=False, legacy=False, count=2):
    """Write Codex rollout events 100 seconds apart, each with a three-second turn."""
    start = BASE + offset
    stamp = timestamp(start)
    directory = home / "archived_sessions" if archived else home / "sessions" / stamp[:10].replace("-", "/")
    directory.mkdir(parents=True, exist_ok=True)
    filename = "rollout-" + stamp[:19].replace(":", "-") + "-" + uuid7(start) + ".jsonl"
    path = directory / filename
    with path.open("w", encoding="utf-8") as stream:
        def add(second, kind, **payload):
            row = dict(timestamp=timestamp(second), type=kind, payload=payload)
            stream.write(json.dumps(row) + "\n")

        add(start, "session_meta", id=uuid7(start), timestamp=stamp, cwd=str(cwd),
            originator="codex_cli_rs", cli_version="0.177.4", source=source,
            model_provider="openai", base_instructions={"text": "Synthetic fixture."})
        for i in range(count):
            begin = start + 10 + 100 * i
            turn = uuid7(begin)
            reply = f"{name} reply {i}"
            add(begin, "event_msg", type="task_started", turn_id=turn,
                model_context_window=100000, collaboration_mode_kind="default",
                **({} if legacy else {"started_at": begin}))
            add(begin, "event_msg", type="user_message", message=f"{name} text {i}",
                images=[], local_images=[], text_elements=[])
            add(begin + 3, "event_msg", type="agent_message", message=reply, phase="final_answer")
            add(begin + 3, "event_msg", type="task_complete", turn_id=turn,
                last_agent_message=reply, **({} if legacy else {"completed_at": begin + 3}))
    os.utime(path, (begin + 3, begin + 3))


@unittest.skipUnless(os.environ.get("AI4C_TEST_CLI") == "1", "Set AI4C_TEST_CLI=1 to run locally")
class TestHistoryCLI(unittest.TestCase):
    def test_saved_turns_across_projects_and_time_windows(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        home = root / ".codex"
        project = root / "test project"
        other = root / "test project-other"
        (project / "sub").mkdir(parents=True)
        other.mkdir()
        home.mkdir()
        (home / "config.toml").write_text(
            'cli_auth_credentials_store = "file"\ncheck_for_update_on_startup = false\n',
            encoding="utf-8")
        synthetic_session(home, project, "root", 0)
        synthetic_session(home, project, "legacy", 20, source="vscode", legacy=True)
        synthetic_session(home, project, "archived", 40, source="vscode", archived=True)
        synthetic_session(home, project / "sub", "sub", 60)
        synthetic_session(home, other, "other", 80)
        synthetic_session(home, project, "[AI4C-SCHEDULED-REPORT]", 90)
        synthetic_session(home, project, "exec", 95, source="exec")
        synthetic_session(home, project, "pages", 1110, count=32)

        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT")
               if key in os.environ}
        env.update(HOME=str(root), USERPROFILE=str(root), CODEX_HOME=str(home), APPDATA=str(root),
                   LOCALAPPDATA=str(root), XDG_CONFIG_HOME=str(root), XDG_DATA_HOME=str(root),
                   TMPDIR=str(root), TEMP=str(root), TMP=str(root), GIT_TERMINAL_PROMPT="0",
                   GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file",
                   HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                   ALL_PROXY="http://127.0.0.1:1")
        with patch.dict(os.environ, env, clear=True):
            rpc, history = load("codex_rpc"), load("history")
            with rpc.Client(root, project) as client:
                def texts(left, right, pauses=()):
                    facts = history.read(client, project, BASE + left, BASE + right,
                                         [(BASE + a, BASE + b) for a, b in pauses], lambda s: s)
                    return [m["内容"] for m in facts["对话"]]

                turns = [("exec", 0), ("root", 1), ("legacy", 1), ("archived", 1), ("sub", 1), ("exec", 1)]
                expected = [f"{name} {role} {i}" for name, i in turns for role in ("text", "reply")]
                self.assertEqual(texts(100, 215), expected)
                self.assertEqual(texts(110, 113), ["root text 1"])
                self.assertEqual(texts(113, 115), ["root reply 1"])
                self.assertEqual(texts(100, 215, [(110, 160)]), expected[:2] + expected[8:])
                self.assertEqual(texts(214, 215), [])
                self.assertEqual(texts(1000, 5000),
                                 [f"pages {role} {i}" for i in range(32) for role in ("text", "reply")])


if __name__ == "__main__":
    unittest.main()
