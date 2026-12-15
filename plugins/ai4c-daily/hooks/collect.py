"""Non-blocking local Codex event collector. No network calls or transcript access."""
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

def default_home():
    return (Path.home() / ".local" / "share" / "ai4c-open-daily").resolve()


def active_home(anchor=None):
    """Resolve data only. Never import code from a location supplied in JSON."""
    anchor = anchor or default_home()
    pointer = anchor / "location.json"
    if pointer.is_symlink():
        raise ValueError("Unexpected location link")
    try:
        raw = pointer.read_text(encoding="utf-8")
    except FileNotFoundError:
        return anchor
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("home"), str):
        raise ValueError("Invalid location")
    home = Path(data["home"])
    if home == anchor and data.get("id") == "default":
        return anchor
    if (not home.is_absolute() or home.resolve(strict=True) != home
            or not re.fullmatch("[0-9a-f]{32}", str(data.get("id", "")))):
        raise ValueError("Invalid location")
    marker = home / ".workspace-daily-id"
    if marker.is_symlink() or marker.read_text(encoding="ascii") != data["id"]:
        raise ValueError("Unavailable installation")
    return home


try:
    HOME = active_home()
except (OSError, ValueError, RuntimeError):
    HOME = None
FIELDS = {"UserPromptSubmit": "prompt", "Stop": "last_assistant_message"}


def clean(text):
    text = re.sub(r"(?is)-----BEGIN [^\n]*?PRIVATE KEY-----.*?(?:-----END [^\n]*?PRIVATE KEY-----|\Z)", "[KEY]", text)
    text = re.sub(r"(?i)(?:Bearer\s+|sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)[\w./+=-]{6,}", "[TOKEN]", text)
    text = re.sub(r"(?i)(?:api[_-]?key|password|secret|authorization|token|密码|密钥)['\"]?\s*[:=：]\s*[^\n]*", "[REDACTED]", text)
    text = re.sub(r"\b[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}\b", "[EMAIL]", text)
    return text.replace("\x00", "").strip()


def collect(event):
    if HOME is None:
        return
    conf = HOME / "config.json"
    kind = event.get("hook_event_name")
    if conf.is_symlink() or (HOME / "events.db").is_symlink() or not conf.is_file() or kind not in FIELDS or not event.get("cwd"):
        return
    cfg = json.loads(conf.read_text(encoding="utf-8"))
    if not cfg.get("consent") or cfg.get("paused", False) or cfg.get("history_enabled"):
        return
    root = Path(cfg["workspace"])
    cwd = Path(event["cwd"])
    if not cwd.is_absolute() or not cwd.resolve().is_relative_to(root):
        return
    body = event.get(FIELDS[kind]) or ""
    if not body:
        return
    if "[AI4C-SCHEDULED-REPORT]" in body:
        return
    safe = clean(body)[:min(2000, max(0, int(cfg["excerpt_chars"])))]
    # Hash session/turn identifiers. Keep separate input/output events across midnight.
    def digest(*parts):
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    session = digest(event["session_id"])
    turn = digest(session, event["turn_id"])
    key = digest(turn, kind, body)
    db = sqlite3.connect((HOME / "events.db").as_uri() + "?mode=rw", uri=True, timeout=2)
    try:
        with db:
            # A migration can pause collection while an earlier event waits on SQLite.
            db.execute("BEGIN IMMEDIATE")
            if conf.is_symlink() or (HOME / "events.db").is_symlink() or not conf.is_file():
                return
            active = json.loads(conf.read_text(encoding="utf-8"))
            if active.get("paused") or active.get("history_enabled") or not active.get("consent"):
                return
            if db.execute("SELECT root FROM state").fetchone() != (str(root),):
                return
            db.execute("INSERT OR IGNORE INTO chat VALUES(?,?,?,?,?,?)",
                       (key, time.time(), session, turn, kind, safe))
    finally:
        db.close()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        collect(json.load(sys.stdin.buffer))
    except Exception as exc:
        # Don't echo untrusted text, paths or secrets into the conversation.
        print("ai4c-daily: capture failed (" + type(exc).__name__ + ")", file=sys.stderr)
    print("{}")
