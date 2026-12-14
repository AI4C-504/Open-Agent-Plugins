"""Codex local report bridge. GitHub I/O is performed only by the connected app."""
import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
LEASE_SECONDS = 12 * 60


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


collector = load("collector", "hooks/collect.py")
snap = load("snapshots", "scripts/snapshots.py")
dest = load("destination", "scripts/destination.py")


def read(path):
    if path.is_symlink():
        raise ValueError("不使用链接配置")
    return json.loads(path.read_text(encoding="utf-8"))


def require_single_job(workspace):
    for previous_dir in ("workspace-daily", "ai4c-codex-daily"):
        old = collector.active_home(Path.home() / ".local/share" / previous_dir)
        if (old / "config.json").exists():
            previous = read(old / "config.json")
            if not previous.get("paused") and Path(previous["workspace"]).resolve() == workspace:
                raise ValueError("同一项目的旧版仍在运行。请先暂停旧版采集及定时任务，避免重复发送。")


def overlap(x, y):
    return x.is_relative_to(y) or y.is_relative_to(x)


def bind(args, anchor, workspace):
    if not args.consent:
        raise ValueError("绑定前须由本人确认工作范围及采集对话和本地文件快照")
    if any((anchor / f).exists() for f in ("config.json", "events.db", "location.json")):
        raise ValueError("已有绑定，未覆盖。请在原项目中查看 status。")
    target = dest.from_args(args)
    chosen = Path(args.data_dir).expanduser() if args.data_dir else anchor
    if not chosen.is_absolute() or chosen.is_symlink():
        raise ValueError("数据目录须为本机绝对路径")
    home = chosen.resolve()
    if (workspace in (Path(workspace.anchor), Path.home().resolve())
            or overlap(workspace, ROOT) or overlap(workspace, anchor)
            or overlap(workspace, home) or overlap(home, ROOT)
            or (home != anchor and overlap(home, anchor))
            or home in (Path.home().resolve(), Path(home.anchor))
            or overlap(home, (Path.home() / ".local/share/workspace-daily").resolve())):
        raise ValueError("请在具体项目根目录中运行。项目、数据和插件目录需彼此分开。")
    if home != anchor and home.exists() and any(home.iterdir()):
        raise ValueError("自定义数据目录必须为空")
    require_single_job(workspace)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg = dict(**target, workspace=str(workspace),
               consent=True, paused=False, auto_publish=False, excerpt_chars=600, exclude=[])
    # Reserve an empty database under the data directory. Publishing config activates hooks.
    with tempfile.TemporaryDirectory(dir=home) as staging:
        db_file = Path(staging) / "events.db"
        with contextlib.closing(sqlite3.connect(db_file)) as db:
            db.executescript(snap.SCHEMA)
            count, _ = snap.scan(db, cfg, time.time())
        db_file.replace(home / "events.db")
    if home != anchor:
        key = secrets.token_hex(16)
        snap.atomic(home / ".workspace-daily-id", key)
        snap.atomic(anchor / "location.json", json.dumps({"home":str(home), "id":key}))
    snap.atomic(home / "config.json", snap.encode(cfg))
    return dict(state="bound", **dest.fields(cfg), workspace=str(workspace),
                directory=f"daily-reports/{cfg['name']}/", auto_publish=False,
                data_dir=str(home), files=count, scheduled=False)


def change_target(args, db, cfg, home, now):
    """Keep old activity local. Start a new interval before switching the destination."""
    if not args.consent:
        raise ValueError("切换前需要本人确认新目标和新的统计起点")
    target = dest.from_args(args)
    if dest.validate(cfg) == target:
        return
    if db.execute("SELECT 1 FROM delivery_lease WHERE expires>?", (now,)).fetchone():
        raise ValueError("仍有日报正在提交，请稍后重试")
    if pending(db) and not getattr(args, "archive_pending", False):
        raise ValueError("还有旧目标的待交日报，请先完成提交，或确认仅保留在本机后用 --archive-pending")
    require_single_job(Path(cfg["workspace"]))
    _, files, _ = snap.compare(db, cfg)
    # A crash during migration must not allow the old automation to send to the new target.
    cfg["auto_publish"] = False
    snap.atomic(home / "config.json", snap.encode(cfg))
    with db:
        db.execute("DELETE FROM delivery_lease")
        db.execute("UPDATE reports SET status='archived' WHERE status='draft'")
        db.execute("""INSERT INTO reports(day,status)
                    SELECT day,'archived' FROM periods WHERE day NOT IN (SELECT day FROM reports)""")
        db.execute("DELETE FROM files")
        db.executemany("INSERT INTO files VALUES(?,?,?)", ((p,*v) for p,v in files.items()))
        db.execute("INSERT INTO scans VALUES(?)", (now,))
        db.execute("UPDATE state SET next_day=MAX(next_day,?)", (str(snap.next_morning(now)),))
    cfg.update(target)
    cfg["target_since"] = now
    snap.atomic(home / "config.json", snap.encode(cfg))


def pending(db):
    return db.execute("""SELECT p.day,p.start,p.end,r.status,r.payload FROM periods p
         LEFT JOIN reports r ON p.day=r.day WHERE r.status IS NULL OR r.status='draft'
         ORDER BY p.day LIMIT 1""").fetchone()


def sha(text):
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\x00" + data).hexdigest()


def run(args, db, cfg, home, now):
    """Called under run.lock. A short lease also covers the remote steps between commands."""
    state = db.execute("SELECT root, next_day FROM state").fetchone()
    if not state or state[0] != cfg["workspace"] or not cfg.get("consent"):
        raise ValueError("配置与数据库不符")
    dest.validate(cfg)
    action = args.action
    db.execute("""CREATE TABLE IF NOT EXISTS delivery_lease(
        slot INTEGER PRIMARY KEY CHECK(slot=1), token TEXT, expires REAL, automatic INTEGER)""")
    if action == "set-target":
        change_target(args, db, cfg, home, now)
        state = db.execute("SELECT root,next_day FROM state").fetchone()
    if action in ("pause", "resume", "auto-on", "auto-off"):
        if action in ("resume", "auto-on"):
            require_single_job(Path(cfg["workspace"]))
        if action == "auto-on" and (not args.consent or cfg["paused"]):
            raise ValueError("请先恢复采集并单独同意定时上报和会话补报")
        if action in ("pause", "resume"):
            cfg["paused"] = action == "pause"
        else:
            cfg["auto_publish"] = action == "auto-on"
        snap.atomic(home / "config.json", snap.encode(cfg))
        if action in ("pause", "auto-off"):
            with db:
                db.execute("DELETE FROM delivery_lease WHERE automatic=1 OR ?", (int(cfg["paused"]),))
    if action in ("status", "pause", "resume", "auto-on", "auto-off", "set-target"):
        row = pending(db)
        return dict(state="bound", **dest.fields(cfg), workspace=cfg["workspace"], paused=cfg["paused"],
                    directory=f"daily-reports/{cfg['name']}/",
                    auto_publish=cfg.get("auto_publish") is True,
                    data_dir=str(home), next_day=state[1], pending=row[0] if row else None,
                    last_sent=db.execute("SELECT MAX(r.day) FROM reports r JOIN periods p ON r.day=p.day "
                                         "WHERE r.status='sent' AND p.end>?", (cfg.get("target_since", 0),)).fetchone()[0],
                    events=db.execute("SELECT COUNT(*) FROM chat").fetchone()[0])
    automatic = getattr(args, "scheduled", False)
    if automatic and (cfg.get("auto_publish") is not True or cfg["paused"]):
        return dict(state="disabled")
    if cfg["paused"]:
        raise ValueError("此项目已暂停，未扫描或提交")
    require_single_job(Path(cfg["workspace"]))
    if action == "init-directory":
        if not args.consent:
            raise ValueError("创建远端目录前需要本人确认")
        directory = f"daily-reports/{cfg['name']}/"
        return dict(state="planned", **dest.fields(cfg), directory=directory,
                    path=directory + ".gitkeep", content="")
    if action == "preview":
        start = db.execute("SELECT MAX(ts) FROM scans").fetchone()[0]
        return dict(state="preview", facts=snap.facts(db, start, now, snap.compare(db, cfg)[2]))
    lease = db.execute("SELECT token,automatic FROM delivery_lease WHERE expires>?", (now,)).fetchone()
    token = getattr(args, "lease", None)
    if action == "prepare" and lease:
        return dict(state="busy")
    if (lease or token) and (not lease or not token or not secrets.compare_digest(lease[0], token)):
        raise ValueError("投递凭据不符或已过期，请重新检查到期日报")
    if lease and lease[1] and cfg.get("auto_publish") is not True:
        raise ValueError("自动发布已停用")
    if action == "release":
        if not lease:
            raise ValueError("没有进行中的投递")
        with db:
            db.execute("DELETE FROM delivery_lease WHERE token=?", (token,))
        return dict(state="released")
    if action == "prepare" and snap.report_day(now) >= dt.date.fromisoformat(state[1]):
        snap.scan(db, cfg, now)
    row = pending(db)
    while row and row[3] is None and action == "prepare":
        day, start, end = row[:3]
        data = snap.facts(db, start, end)
        if data["用户输入数"] or data["助手回复数"] or data["文件数"]:
            break
        with db:
            db.execute("INSERT INTO reports(day,status) VALUES(?,'empty')", (day,))
        row = pending(db)
    if not row:
        if action != "prepare":
            raise ValueError("没有待处理的日报")
        return dict(state="waiting", next_day=db.execute("SELECT next_day FROM state").fetchone()[0])
    day, start, end, status, body = row
    if day != str(snap.report_day(end)) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("快照日期不一致")
    path = f"daily-reports/{cfg['folder']}/{day}.md"
    fields = dict(**dest.fields(cfg), date=day, path=path)
    target = snap.encode({key: fields[key] for key in ("repository", "repository_id", "branch", "visibility", "path")})
    if status == "draft" and db.execute("SELECT target FROM reports WHERE day=?", (day,)).fetchone() != (target,):
        raise ValueError("待交草稿属于其他目标，未提交")
    if action == "prepare" and (automatic or getattr(args, "claim", False)):
        token = secrets.token_hex(16)
        with db:
            db.execute("INSERT OR REPLACE INTO delivery_lease VALUES(1,?,?,?)",
                       (token, now + LEASE_SECONDS, int(automatic)))
        fields["lease"] = token
    if action != "prepare" and args.date != day:
        raise ValueError("请先处理最早一份未完成的快照")
    if action == "ack":
        if status != "draft" or not secrets.compare_digest(sha(body), args.sha):
            raise ValueError("远端文件校验失败，已保留草稿")
        with db:
            db.execute("UPDATE reports SET status='sent' WHERE day=?", (day,))
            db.execute("DELETE FROM delivery_lease")
        return dict(state="sent", **fields)
    if not status and action == "prepare":
        return dict(state="due", facts=snap.facts(db, start, end), **fields)
    if not status:
        content = (args.text if hasattr(args, "text") else sys.stdin.read(4100)).strip()
        if (not content or len(content) > 4000 or collector.clean(content) != content
                or re.search(r"(?i)https?://|@|\b[a-z]:[\\/]|/(?:Users|home|private|tmp)/|<[^>]+>|" +
                             r"\x1b|\x00|\x08|\x7f", content)
                or cfg["workspace"] in content):
            raise ValueError("摘要为空、过长或疑似含敏感内容，请在本机重新检查")
        body = f"# {cfg['name']} · {day}\n\n{content}\n"
        with db:
            db.execute("INSERT INTO reports(day,payload,target,status) VALUES(?,?,?,'draft')",
                       (day, body, target))
    snap.atomic(home / "reports" / (day + ".md"), body)
    return dict(state="draft", content=body, blob_sha=sha(body), **fields)


def execute(args, home, workspace=None):
    """Use the bound root only. An automatic hook never adopts the triggering chat's cwd."""
    with (home / "run.lock").open("a+b") as lock:
        snap.lock_run(lock)
        cfg = read(home / "config.json")
        if workspace is not None and workspace != Path(cfg["workspace"]):
            raise ValueError("当前目录与所绑定项目不符，请切回原 Codex 项目")
        db_path = home / "events.db"
        if db_path.is_symlink():
            raise ValueError("拒绝链接数据库")
        with contextlib.closing(sqlite3.connect(db_path.as_uri()+"?mode=rw", uri=True)) as db:
            return run(args, db, cfg, home, time.time())


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    cmd = parser.add_subparsers(dest="action", required=True)
    for action in ("status","pause","resume","preview","auto-off"):
        cmd.add_parser(action)
    cmd.add_parser("auto-on").add_argument("--consent", action="store_true")
    cmd.add_parser("init-directory").add_argument("--consent", action="store_true")
    cmd.add_parser("release").add_argument("--lease", required=True)
    prepare = cmd.add_parser("prepare")
    how = prepare.add_mutually_exclusive_group()
    how.add_argument("--scheduled", action="store_true")
    how.add_argument("--claim", action="store_true")
    for action in ("bind","set-target"):
        new = cmd.add_parser(action)
        new.add_argument("--name", required=True)
        new.add_argument("--repo", required=True)
        new.add_argument("--repo-id", required=True)
        new.add_argument("--branch", required=True)
        new.add_argument("--visibility", choices=("private","public","internal"), required=True)
        new.add_argument("--allow-public", action="store_true")
        new.add_argument("--consent", action="store_true")
        if action == "bind":
            new.add_argument("--data-dir")
        else:
            new.add_argument("--archive-pending", action="store_true")
    for action in ("draft", "ack"):
        q = cmd.add_parser(action)
        q.add_argument("--date", required=True)
        q.add_argument("--lease")
        if action == "ack":
            q.add_argument("--sha", required=True)
    args = parser.parse_args()
    workspace = Path.cwd().resolve(strict=True)
    anchor = collector.default_home()
    if collector.HOME is None:
        raise ValueError("找不到自选数据目录，请检查原磁盘")
    if args.action == "bind":
        if not args.consent:
            raise ValueError("需要用户确认采集范围")
        if overlap(anchor, workspace):
            raise ValueError("请选择具体项目目录")
        anchor.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (anchor / "bind.lock").open("a+b") as lock:
            snap.lock_run(lock)
            return bind(args, anchor, workspace)
    home = collector.HOME
    if not (home / "config.json").is_file():
        if args.action == "status":
            return dict(state="unbound")
        raise ValueError("未绑定项目")
    return execute(args, home, workspace)


if __name__ == "__main__":
    try:
        print(snap.encode(main()))
    except Exception as error:
        print(snap.encode({"error": str(error) if isinstance(error, ValueError) else type(error).__name__}))
        sys.exit(1)
