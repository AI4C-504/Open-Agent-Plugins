"""Read-only stdio client for the local Codex App Server. Python 3.9+."""
import contextlib
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading


_READS = frozenset(("thread/list", "thread/turns/list", "thread/items/list", "thread/read"))
_MAX_FRAME = 64 * 1024 * 1024


class RpcError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class FrameTooLarge(RpcError):
    pass


def _trusted(path, workspace):
    """Check both the lexical path and its target, including project-local symlinks."""
    if not path.is_absolute():
        return False
    cwd = Path.cwd().resolve()
    roots = [Path(workspace).resolve()]
    if cwd.parent != cwd and cwd != Path.home():
        roots.append(cwd)
    try:
        actual = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return not any(path.is_relative_to(root) or actual.is_relative_to(root) for root in roots)


def _path_dirs(workspace):
    return [Path(p) for p in os.get_exec_path() if p and _trusted(Path(p), workspace)]


def cli_command(workspace):
    """Use absolute executables only. Never run a project-supplied CLI or a .cmd shell."""
    bins = []
    if sys.platform == "darwin":
        for app in ("ChatGPT", "Codex"):
            resources = Path("/Applications") / (app + ".app") / "Contents/Resources"
            bins += [resources / "codex-cli/CodexCLI.app/Contents/MacOS", resources]
    bins.extend(_path_dirs(workspace))
    if os.name == "nt" and os.environ.get("APPDATA"):
        bins.append(Path(os.environ["APPDATA"]) / "npm")

    def safe(path):
        if _trusted(path, workspace) and path.is_file() and os.access(path, os.X_OK):
            return str(path.resolve(strict=True))
        return None

    for directory in bins:
        executable = safe(directory / ("codex.exe" if os.name == "nt" else "codex"))
        if executable:
            return [executable]
    if os.name == "nt":
        for directory in bins:
            script = directory / "node_modules/@openai/codex/bin/codex.js"
            if _trusted(script, workspace) and script.is_file():
                for prefix in bins:
                    node = safe(prefix / "node.exe")
                    if node:
                        return [node, str(script.resolve(strict=True))]
    raise FileNotFoundError("Codex CLI unavailable")


def _send(proc, message):
    # Binary pipes avoid Windows code pages and newline conversion.
    proc.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
    proc.stdin.flush()


def _receive(proc, seq):
    while True:
        line = proc.stdout.readline(_MAX_FRAME + 1)
        if not line:
            raise RpcError("Codex 历史连接已关闭")
        if len(line) > _MAX_FRAME:
            # Drain this frame before requesting a smaller page.
            while line and not line.endswith(b"\n"):
                line = proc.stdout.readline(65536)
            raise FrameTooLarge("Codex 历史单页过大，未跳过记录")
        message = json.loads(line)
        if not isinstance(message, dict):
            raise RpcError("Codex 历史协议无效")
        if "method" in message:
            if "id" in message:
                # This client cannot authorize actions or perform server requests.
                _send(proc, {"id": message["id"], "error": {"code": -32601, "message": "Unsupported"}})
            continue
        if type(message.get("id")) is not int or message["id"] != seq:
            raise RpcError("Codex 历史响应编号不符")
        if "error" in message:
            code = message["error"].get("code")
            # Raw errors can contain excerpts, user details or local paths.
            raise RpcError("Codex 历史查询失败", code if type(code) is int else None)
        if not isinstance(message.get("result"), dict):
            raise RpcError("Codex 历史响应不完整")
        return message["result"]


def _worker(proc, requests, replies):
    """One reader/writer on all platforms. The caller bounds both writes and reads."""
    with proc.stdin, proc.stdout:
        while True:
            request = requests.get()
            if request is None:
                return
            try:
                _send(proc, request)
                result = _receive(proc, request["id"])
                if request["method"] == "initialize":
                    _send(proc, {"method": "initialized", "params": {}})
                replies.put(result)
            except RpcError as error:
                replies.put(error.with_traceback(None))
            except Exception:
                replies.put(RpcError("无法解析 Codex 本地历史响应"))
                return


class Client:
    """Use as a context manager. Only one request may be in flight per client."""

    def __init__(self, home, workspace, timeout=30):
        self.home = Path(home)
        self.workspace = Path(workspace)
        self.timeout = timeout
        self._id = 0
        self._proc = self._thread = self._temp = None

    def __enter__(self):
        if self._proc is not None:
            raise RuntimeError("Client already started")
        cmd = cli_command(self.workspace) + [
            "app-server", "--listen", "stdio://", "--disable", "apps",
            "--disable", "plugins", "--disable", "shell_tool",
            "-c", "analytics.enabled=false"]
        env = dict(os.environ, AI4C_DAILY_CHILD="1",
                   PATH=os.pathsep.join(map(str, _path_dirs(self.workspace))))
        self._temp = tempfile.TemporaryDirectory(prefix="ai4c-history-", dir=self.home)
        try:
            self._proc = subprocess.Popen(
                cmd, cwd=self._temp.name, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self._requests = queue.Queue()
            self._replies = queue.Queue()
            self._thread = threading.Thread(
                target=_worker, args=(self._proc, self._requests, self._replies), daemon=True)
            self._thread.start()
            self._request("initialize", {
                "clientInfo": {"name": "ai4c_daily", "version": "0.4.0"},
                "capabilities": {"explicitGatewayOauth": True}})
            return self
        except BaseException:
            self.close()
            raise

    def _request(self, method, params):
        if self._proc is None or not self._thread.is_alive():
            raise RpcError("Codex 历史连接未就绪")
        self._id += 1
        self._requests.put({"id": self._id, "method": method, "params": params})
        try:
            result = self._replies.get(timeout=self.timeout)
        except queue.Empty:
            self.close()
            raise RpcError("Codex 历史查询超时") from None
        if isinstance(result, RpcError):
            raise result
        return result

    def call(self, method, params):
        if method not in _READS:
            raise ValueError("仅允许查询 Codex 本地会话")
        params = dict(params)
        if method == "thread/list":
            params["currentAccountOnly"] = True
        while True:
            try:
                return self._request(method, params)
            except FrameTooLarge:
                limit = params.get("limit")
                if type(limit) is not int or limit <= 1:
                    raise
                params["limit"] = max(1, limit // 2)

    def close(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            if self._thread and self._thread.is_alive():
                self._requests.put(None)
            else:
                proc.stdin.close()
                proc.stdout.close()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                proc.wait(timeout=3)
            if self._thread and self._thread.ident is not None:
                self._thread.join(timeout=1)
            self._thread = None
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None

    def __exit__(self, *_):
        self.close()
