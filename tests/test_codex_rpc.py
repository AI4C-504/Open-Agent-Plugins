"""Offline protocol tests use a scripted stdio child, with no real Codex profile."""
import contextlib
import importlib.util
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1] / "plugins/ai4c-daily/scripts/codex_rpc.py"
SPEC = importlib.util.spec_from_file_location("codex_rpc", MODULE)
rpc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rpc)

# Simulate an App Server on the far side of a real pair of OS pipes. No credentials,
# profile data or network calls. Only this fixed script is executed in the child.
FAKE = r'''
import json, os, sys, time
from pathlib import Path

assert os.environ["AI4C_DAILY_CHILD"] == "1"
assert Path.cwd().parent == Path(os.environ["EXPECTED_HOME"])
assert os.environ["PROJECT_BIN"] not in os.get_exec_path()
assert sys.argv[1:4] == ["app-server", "--listen", "stdio://"]


def send(**event):
    sys.stdout.buffer.write(json.dumps(event, ensure_ascii=False).encode("utf8") + b"\n")
    sys.stdout.buffer.flush()


def read():
    return json.loads(sys.stdin.buffer.readline())


init = read()
assert init["method"] == "initialize" and init["params"]["clientInfo"]["name"]
if os.environ.get("BROKEN"):
    send(id=init["id"], error={"code": -123, "message": "never-print-me"})
    sys.exit()
send(id=init["id"], result={})
assert read()["method"] == "initialized"
for line in sys.stdin.buffer:
    msg = json.loads(line)
    seq, method, params = msg["id"], msg["method"], msg["params"]
    if method == "thread/list":
        assert params["currentAccountOnly"] is True
    send(method="status/update", params={})
    mode = params.get("mode")
    if mode == "ask":
        send(id=seq, method="test/requestApproval", params={})
        denied = read()
        assert denied["id"] == seq and "error" in denied and "result" not in denied
    if mode == "timeout":
        time.sleep(30)
    if mode == "exit":
        sys.exit()
    if mode == "error":
        send(id=seq, error={"code": -32601, "message":"never-print-me"})
    elif mode == "bad":
        sys.stdout.buffer.write(b"never-print-me\n")
        sys.stdout.buffer.flush()
    elif mode == "mismatch":
        send(id=seq+1, result={})
    elif mode == "big":
        send(id=seq, result={"data": ["long" * 100000], "limit":params["limit"]})
    elif mode == "shrink" and params["limit"] > 1:
        send(id=seq, result={"data":["x" * 100000]})
    else:
        send(id=seq, result={"data":[params]})
'''


class TestReadOnlyRpc(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.home = self.root / "private data"
        self.project.mkdir()
        self.home.mkdir()
        env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "LANG")}
        env.update(HOME=str(self.root), USERPROFILE=str(self.root),
                   CODEX_HOME=str(self.root / ".codex"), EXPECTED_HOME=str(self.home),
                   PROJECT_BIN=str(self.project), PATH=str(self.project))
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        self.stub = [sys.executable, "-IB", "-X", "utf8", "-c", FAKE]

    def transport(self):
        return patch.object(rpc, "cli_command", return_value=self.stub)

    def test_disallow_project_executables(self):
        path = self.project / ("codex.exe" if os.name == "nt" else "codex")
        path.touch(mode=0o700)
        with patch.object(sys, "platform", "test"):
            with self.assertRaises(FileNotFoundError):
                rpc.cli_command(self.project)
            self.assertFalse(rpc._trusted(path, self.project))

    def test_approval_rejected_notifications_ignored_and_account_forced(self):
        with self.transport(), rpc.Client(self.home, self.project) as client:
            params = {"mode":"ask", "currentAccountOnly":False, "cwd":"本地项目"}
            reply = client.call("thread/list", params)
            self.assertEqual(reply["data"], [dict(params, currentAccountOnly=True)])
            self.assertFalse(params["currentAccountOnly"])
            for method in ("thread/items/list", "thread/turns/list", "thread/read"):
                self.assertEqual(client.call(method, {})["data"], [{}])
            for method in ("thread/resume", "thread/start", "turn/start", "initialize"):
                with self.assertRaises(ValueError):
                    client.call(method, {})
        self.assertFalse(list(self.home.iterdir()))

    def test_long_lines_and_retry_with_smaller_page(self):
        with self.transport(), rpc.Client(self.home, self.project) as client:
            reply = client.call("thread/turns/list", {"mode":"big","limit":10})
            self.assertEqual(len(reply["data"][0]),400000)
            with patch.object(rpc,"_MAX_FRAME",1024):
                reply = client.call("thread/turns/list", {"mode":"shrink","limit":4})
                self.assertEqual(reply["data"][0]["limit"],1)
                with self.assertRaises(rpc.FrameTooLarge):
                    client.call("thread/turns/list", {"mode":"big","limit":1})
                self.assertEqual(client.call("thread/read", {})["data"], [{}])

    def test_failed_handshake_and_corrupt_or_missing_replies_are_private(self):
        with self.transport(), patch.dict(os.environ, {"BROKEN":"1"}):
            with self.assertRaises(rpc.RpcError) as caught:
                with rpc.Client(self.home,self.project):
                    self.fail("failed handshake")
            self.assertEqual(caught.exception.code,-123)
            self.assertNotIn("never-print-me",str(caught.exception))
        for mode in ("error","bad","exit","mismatch"):
            with self.subTest(mode=mode), self.transport():
                with rpc.Client(self.home,self.project) as client:
                    with self.assertRaises(rpc.RpcError) as caught:
                        client.call("thread/read", {"mode":mode})
                    self.assertNotIn("never-print-me",str(caught.exception))
        self.assertFalse(list(self.home.iterdir()))

    def test_timeout_reaps_child(self):
        with self.transport(), rpc.Client(self.home,self.project) as client:
            proc = client._proc
            client.timeout = 0.1
            with self.assertRaises(rpc.RpcError):
                client.call("thread/list", {"mode":"timeout"})
            self.assertIsNotNone(proc.poll())
        self.assertFalse(list(self.home.iterdir()))


if __name__ == "__main__":
    unittest.main()
