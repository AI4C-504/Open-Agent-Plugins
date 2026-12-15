"""Local snapshot and aggregate facts only. No publisher, CLI agent or network client."""
import collections
import datetime as dt
import difflib
import errno
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TZ_NAME = "Asia/Shanghai"

def shanghai_timezone():
    try:
        return ZoneInfo(TZ_NAME)
    except ZoneInfoNotFoundError:
        # Windows may lack the IANA database. Modern Shanghai time is UTC+08:00.
        return dt.timezone(dt.timedelta(hours=8), TZ_NAME)


TZ = shanghai_timezone()
MORNING = dt.time(8, 0)
DAY = dt.timedelta(days=1)
IGNORE = [".git", ".svn", ".hg", ".codex", ".env*", ".ssh", ".DS_Store",
          "node_modules", ".venv", "venv", "__pycache__", ".cache", "dist",
          "build", "target", "*.pem", "*.key", "*.p12", "id_rsa*", "credentials*",
          "secrets*", ".npmrc", ".netrc", ".pypirc"]
TEXT_FILE_LIMIT = 64 * 1024
TEXT_TOTAL_LIMIT = 8 * 1024 * 1024
DIFF_LIMIT = 48 * 1024
TEXT_TYPES = frozenset("""
    txt md markdown rst tex org adoc py pyw r jl m java kt scala js jsx ts tsx
    c h cc cpp cxx hpp rs go cs rb php swift html css scss less vue sql sh ps1 lua
""".split())
PRIVATE_PATH = re.compile(
    r"credential|password|passwd|secret|token|private|api[-_]?key|auth|keystore|"
    r"(?:^|[./_-])(?:key|keys|env|config|settings|id_rsa|id_ed25519|daily-reports?)(?:$|[./_-])",
    re.IGNORECASE)
PRIVATE_CONTENT = re.compile(
    r"-----BEGIN [^\n]*?PRIVATE KEY-----|"
    r"(?:bearer\s+|sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)[\w./+=-]{6,}|"
    r"(?:api[-_]?key|password|passwd|secret|authorization|token|密码|密钥)['\"]?\s*[:=：]|"
    r"\b\w{1,16}://[^\s/:]+:[^\s]+@|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",
    re.IGNORECASE)
PERIODS = """CREATE TABLE IF NOT EXISTS periods(
    day TEXT PRIMARY KEY, start REAL NOT NULL, end REAL NOT NULL CHECK(end>start));"""
SCHEMA = PERIODS + """
CREATE TABLE IF NOT EXISTS state(root TEXT, first_day TEXT, next_day TEXT);
CREATE TABLE IF NOT EXISTS chat(
    id TEXT PRIMARY KEY, ts REAL, session TEXT, turn TEXT, kind TEXT, excerpt TEXT);
CREATE INDEX IF NOT EXISTS chat_time ON chat(ts);
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, stamp TEXT, sha TEXT);
CREATE TABLE IF NOT EXISTS scans(ts REAL PRIMARY KEY);
CREATE TABLE IF NOT EXISTS changes(ts REAL, path TEXT, action TEXT);
CREATE INDEX IF NOT EXISTS changes_time ON changes(ts);
CREATE TABLE IF NOT EXISTS reports(
    day TEXT PRIMARY KEY, payload TEXT, target TEXT, status TEXT,
    attempts INTEGER DEFAULT 0, retry_at REAL DEFAULT 0);
"""


def local(ts):
    return dt.datetime.fromtimestamp(ts, TZ)


def lock_run(file):
    """Hold a non-blocking process lock until the open file is closed."""
    if os.name == "nt":
        import msvcrt
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise BlockingIOError("另一实例正在运行") from error
            raise
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def next_morning(ts):
    stamp = local(ts)
    return stamp.date() + DAY if stamp.time() >= MORNING else stamp.date()


def report_day(ts):
    """Date of the most recent 08:00 boundary, even for a pre-08:00 catch-up."""
    return next_morning(ts) - DAY



def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as f:
        f.write(text)
    os.replace(f.name, path)



def linked(st):
    # Junctions and other Windows reparse points may not be reported as symlinks.
    return (stat.S_ISLNK(st.st_mode) or
            bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def windows_handle_path(file):
    """Verify the opened handle before reading, including after a directory link swap."""
    import ctypes
    from ctypes import wintypes
    import msvcrt
    final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final_path.restype = wintypes.DWORD
    buf = ctypes.create_unicode_buffer(32768)
    size = final_path(msvcrt.get_osfhandle(file.fileno()), buf, len(buf), 0)
    if not 0 < size < len(buf):
        raise OSError("无法核实实际文件位置，保留旧快照")
    value = buf.value
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return PureWindowsPath(value)


def fingerprint(directory, name, before, capture=None):
    if directory is None:
        stream = open(name, "rb")
    else:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        stream = os.fdopen(os.open(name, flags, dir_fd=directory), "rb")
    with stream as f:
        if os.name == "nt" and windows_handle_path(f) != name:
            raise OSError("路径发生变化，保留旧快照")
        opened = os.fstat(f.fileno())
        # Windows fstat and lstat expose differing mode/device fields.
        if (not stat.S_ISREG(opened.st_mode) or
                (capture is not None and opened.st_nlink != 1) or
                (opened.st_size, opened.st_mtime_ns) != (before.st_size, before.st_mtime_ns) or
                (directory is not None and not os.path.samestat(opened, before))):
            raise OSError("文件已变动，请稍后重试")
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
            if capture is not None:
                if len(capture) + len(block) > before.st_size:
                    raise OSError("读取时文件发生变动，保留旧快照")
                capture.extend(block)
        after = os.fstat(f.fileno())
        if (opened.st_mtime_ns, opened.st_size, opened.st_ctime_ns) != (
                after.st_mtime_ns, after.st_size, after.st_ctime_ns):
            raise OSError("读取时文件发生变动，保留旧快照")
        return h.hexdigest()


def _has_text_tables(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='text_base'").fetchone()


class _TextCapture:
    """Use the same checked file descriptor as the fingerprint. Never run project code."""
    def __init__(self, db, reset=False):
        self.old = {} if reset or not _has_text_tables(db) else dict(db.execute("SELECT path,body FROM text_base"))
        self.new = {}
        self.left = TEXT_TOTAL_LIMIT
        self.reset = reset

    def eligible(self, rel, st):
        return (st.st_nlink == 1 and st.st_size <= min(TEXT_FILE_LIMIT, self.left)
                and not any(part.startswith(".") for part in rel.split("/"))
                and Path(rel).suffix[1:].lower() in TEXT_TYPES
                and not PRIVATE_PATH.search(rel))

    def keep(self, rel, st, raw=None):
        if raw is None:
            text = self.old.get(rel)
            if text is None:
                return
        else:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return
            if PRIVATE_CONTENT.search(text) or len(text.splitlines()) > 5000:
                return
        self.new[rel] = text
        self.left -= st.st_size

    def differences(self, events):
        # No file name, path or unchanged lines are included in the model input.
        details, warnings = [], []
        left = DIFF_LIMIT
        skipped = 0
        for rel, action in sorted(events):
            before = "" if action == "新增" else self.old.get(rel)
            after = "" if action == "删除" else self.new.get(rel)
            if before is None or after is None:
                skipped += 1
                continue
            lines = difflib.unified_diff(before.splitlines(), after.splitlines(), n=0, lineterm="")
            next(lines, None)
            next(lines, None)
            patch = "\n".join(lines)
            if not patch:
                skipped += 1
                continue
            size = len(patch.encode("utf-8"))
            if size > left:
                patch = patch.encode("utf-8")[:left].decode("utf-8", errors="ignore")
                warnings.append("文本差异已达本期总量上限，剩余内容已省略")
            if patch:
                details.append({"类型": Path(rel).suffix[1:].lower(), "变更": action, "差异": patch})
            left -= size
            if left < 0:
                break
        if skipped:
            warnings.append(f"{skipped} 个文件仅计数，可能因敏感、非文本、格式变化、缺少基线或超过大小限制")
        return {"文件差异": details, "差异局限": warnings}


def _save_text(db, capture, ts=None, events=None):
    if capture is None and not _has_text_tables(db):
        return
    db.execute("CREATE TABLE IF NOT EXISTS text_base(path TEXT PRIMARY KEY, body TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS text_delta(ts REAL PRIMARY KEY, payload TEXT NOT NULL)")
    if capture is None or capture.reset:
        db.execute("DELETE FROM text_base")
        db.execute("DELETE FROM text_delta")
        if capture is None:
            return
    db.executemany("DELETE FROM text_base WHERE path=?", ((p,) for p in capture.old.keys() - capture.new.keys()))
    db.executemany("INSERT OR REPLACE INTO text_base VALUES(?,?)",
                   ((p, t) for p, t in capture.new.items() if capture.old.get(p) != t))
    if ts is not None:
        db.execute("""DELETE FROM text_delta WHERE ts IN (
            SELECT p.end FROM periods p JOIN reports r ON r.day=p.day
            WHERE r.status IN ('sent','empty','archived'))""")
        db.execute("INSERT INTO text_delta VALUES(?,?)", (ts, encode(capture.differences(events))))


def reset_text_baseline(db, cfg):
    """Call inside the caller's transaction on opt-in, opt-out or destination change."""
    if cfg.get("file_details") is not True:
        _save_text(db, None)
        return None
    capture = _TextCapture(db, reset=True)
    _, files, _ = compare(db, cfg, capture)
    # Keep hashes aligned with consent. A file created before opt-in or during a
    # pause must not appear as a full addition when collecting the next interval.
    db.execute("DELETE FROM files")
    db.executemany("INSERT INTO files VALUES(?,?,?)", ((p, *v) for p, v in files.items()))
    _save_text(db, capture)
    return files


def text_facts(db, end_ts):
    """Retry only with the diff frozen at this period's cutoff, never from the live tree."""
    if _has_text_tables(db):
        row = db.execute("SELECT payload FROM text_delta WHERE ts=?", (end_ts,)).fetchone()
        if row:
            return json.loads(row[0])
    return {"文件差异": [], "差异局限": ["本期没有已授权的文本差异快照"]}


def preview_changes(db, cfg):
    capture = _TextCapture(db) if cfg.get("file_details") is True else None
    _, _, events = compare(db, cfg, capture)
    return events, capture.differences(events) if capture else {}


def preview_text(db, cfg):
    return preview_changes(db, cfg)[1]


def fail(error):
    raise error


def walk_paths(root):
    """Path-based fallback for Windows, where fwalk and dir_fd are unavailable."""
    for base, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        path = Path(base)
        if linked(path.lstat()) or path.resolve(strict=True) != path:
            raise OSError("工作区目录发生变化，保留旧快照")
        dirs[:] = [d for d in dirs if not linked((path / d).lstat())]
        yield path, dirs, files, None


def compare(db, cfg, capture=None):
    root = Path(cfg["workspace"])
    if linked(root.lstat()) or not root.is_dir() or root.resolve() != root:
        raise OSError("工作区不可用或路径改变，保留上一份快照")
    old = {p: (s, h) for p, s, h in db.execute("SELECT * FROM files")}
    new, events = {}, []
    patterns = IGNORE + cfg["exclude"]
    def skip(name):
        return any(fnmatch.fnmatchcase(name.lower(), x.lower()) for x in patterns)
    # Abort the entire scan on unreadable/changing files. Never turn I/O errors into deletions.
    tree = (walk_paths(root) if os.name == "nt"
            else os.fwalk(root, onerror=fail, follow_symlinks=False))
    for base, dirs, files, fd in tree:
        dirs[:] = [d for d in dirs if not skip(d)]
        if Path(base) == root:
            dirs[:] = [d for d in dirs if d.casefold() not in ("daily-reports", "daily-report")]
        if capture:
            dirs.sort()
            files.sort()
        for name in files:
            if skip(name):
                continue
            path = Path(base) / name
            st = path.lstat() if fd is None else os.stat(name, dir_fd=fd, follow_symlinks=False)
            if linked(st) or not stat.S_ISREG(st.st_mode):
                continue
            rel = path.relative_to(root).as_posix()
            stamp = f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
            prev = old.get(rel)
            reusable = prev and stamp == prev[0] and not (capture and capture.reset)
            detail = capture and capture.eligible(rel, st)
            raw = bytearray() if detail and not reusable else None
            sha = prev[1] if reusable else fingerprint(fd, path if fd is None else name, st, raw)
            if detail:
                capture.keep(rel, st, raw)
            new[rel] = (stamp, sha)
            if not prev or sha != prev[1]:
                events.append((rel, "修改" if prev else "新增"))
    removed = old.keys() - new.keys()
    # A pre-upgrade snapshot may include the team's inbox. Drop it without logging deletions.
    events.extend((p, "删除") for p in removed if not p.casefold().startswith(("daily-reports/", "daily-report/")))
    return old, new, events


def scan(db, cfg, now):
    # Only called for initialization and when the 08:00 snapshot is due.
    capture = _TextCapture(db) if cfg.get("file_details") is True else None
    old, new, events = compare(db, cfg, capture)
    last = db.execute("SELECT MAX(ts) FROM scans").fetchone()[0]
    day = str(local(now).date() if last is None else report_day(now))
    due = str(next_morning(now))
    with db:
        if last is None:
            db.execute("INSERT INTO state VALUES(?,?,?)", (cfg["workspace"], day, due))
            events.clear()
        else:
            # Commit snapshot, period and schedule together, before any model/network calls.
            db.execute("INSERT INTO periods VALUES(?,?,?)", (day, last, now))
            db.execute("UPDATE state SET next_day=?", (due,))
        ts = now
        removed = old.keys() - new.keys()
        db.executemany("DELETE FROM files WHERE path=?", ((p,) for p in removed))
        db.executemany("INSERT OR REPLACE INTO files VALUES(?,?,?)",
                       ((p, s, h) for p, (s, h) in new.items() if old.get(p) != (s, h)))
        db.execute("INSERT INTO scans VALUES(?)", (ts,))
        db.executemany("INSERT INTO changes VALUES(?,?,?)", ((ts, p, a) for p, a in events))
        _save_text(db, capture, ts if last is not None else None, events)
    return len(new), len(events)



def facts(db, start_ts, end_ts, preview_files=None):
    start, end = local(start_ts), local(end_ts)
    if end_ts < start_ts:
        raise ValueError("时间范围无效，请检查系统时钟")
    rows = list(db.execute("""SELECT ts,session,turn,kind,excerpt FROM chat
        WHERE ts>=? AND ts<? ORDER BY ts, rowid""", (start_ts, end_ts)))
    files = preview_files if preview_files is not None else list(db.execute(
        "SELECT path,action FROM changes WHERE ts=? ORDER BY path", (end_ts,)))
    sessions, turns = {}, {}
    messages = []
    for ts, s, t, event, text in rows:
        sid = sessions.setdefault(s, len(sessions) + 1)
        tid = turns.setdefault(t, len(turns) + 1)
        messages.append({"时间": local(ts).strftime("%m-%d %H:%M"), "会话": sid, "轮次": tid,
                         "来源": "用户" if event == "UserPromptSubmit" else "助手",
                         "摘录": text})
    by_path = collections.defaultdict(list)
    counts = collections.Counter()
    for path, action in files:
        counts[action] += 1
        by_path[path].append(action)
    warnings = []
    if end.date() - start.date() > DAY:
        warnings.append("期间有未运行的早报，文件只统计两次实际快照之间的净变化")
    if not rows:
        warnings.append("未采集到对话，无法区分无对话和采集未启用")
    elif not any(r[4] for r in rows):
        warnings.append("未保留对话正文，无法判断讨论内容")
    if len(rows) > 60:
        warnings.append("仅取首尾各 30 条对话事件")
    selected = messages if len(messages) <= 60 else messages[:30] + messages[-30:]
    return {"日期": str(end.date() if preview_files is not None else report_day(end_ts)),
            "时区": TZ_NAME, "会话数": len(sessions),
            "开始": start.isoformat(), "截止": end.isoformat(),
            "用户输入数": sum(r[3] == "UserPromptSubmit" for r in rows),
            "助手回复数": sum(r[3] == "Stop" for r in rows),
            "文件数": len(by_path), "变更次数": dict(counts),
            "局限": warnings, "对话": selected}
