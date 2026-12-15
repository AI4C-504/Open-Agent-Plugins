"""Read project conversations via the local Codex App Server. No transcript files or resume calls."""
import datetime as dt
import hashlib
import math
from pathlib import Path
import re
import uuid


MARKER = "[AI4C-SCHEDULED-REPORT]"
SOURCES = ["cli", "vscode", "exec", "appServer", "subAgent", "subAgentReview",
           "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]
OPERATIONS = {"commandExecution":"执行命令", "fileChange":"编辑文件", "mcpToolCall":"调用工具",
              "dynamicToolCall":"调用工具", "collabAgentToolCall":"协作", "webSearch":"检索",
              "imageGeneration":"生成图片", "imageView":"查看图片"}
SHANGHAI = dt.timezone(dt.timedelta(hours=8))


def pages(client, method, **params):
    seen = set()
    while True:
        response = client.call(method, params.copy())
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise ValueError("无法读取完整的 Codex 历史列表")
        yield from response["data"]
        cursor = response.get("nextCursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("Codex 历史分页异常，未确认日报")
        seen.add(cursor)
        params["cursor"] = cursor


def in_project(value, root):
    if not isinstance(value, str) or not value:
        return False
    path = Path(value)
    return path.is_absolute() and path.resolve().is_relative_to(root)


def threads(client, root, start, end):
    # cwd filtering at the server is equality-only. Select by canonical subtree locally
    # before asking for any turns. Never forward list metadata, titles or previews.
    seen = set()
    for archived in (False, True):
        for row in pages(client, "thread/list", archived=archived, modelProviders=[],
                         currentAccountOnly=True, sourceKinds=SOURCES, limit=100):
            if not in_project(row.get("cwd"), root) or row.get("ephemeral"):
                continue
            tid = row["id"]
            updated, created = seconds(row.get("updatedAt")), seconds(row.get("createdAt"))
            if (tid in seen or (created is not None and created >= end)
                    or (updated is not None and updated + 1 <= start)):
                continue
            seen.add(tid)
            yield {k: row.get(k) for k in ("id", "createdAt", "updatedAt")}


def seconds(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        return None
    return value


def turn_time(turn):
    stamp = seconds(turn.get("startedAt"))
    if stamp is not None:
        return stamp
    try:
        ident = uuid.UUID(str(turn["id"]))
        if ident.version == 7:
            return (ident.int >> 80) / 1000
    except (ValueError, KeyError):
        pass
    return None


def event_time(item, turn, row, start, end):
    first = seconds(item.get("startedAtMs"))
    last = seconds(item.get("completedAtMs"))
    user = item["type"] == "userMessage"
    exact = first or last if user else last or first
    if exact:
        return exact / 1000, False
    opened = turn_time(turn)
    completed = seconds(turn.get("completedAt"))
    if user and opened:
        return opened, True
    if completed:
        return completed, True
    if opened and turn.get("status") != "inProgress":
        return opened, True
    # An undated turn can safely be included only when the entire thread fits.
    lo, hi = seconds(row.get("createdAt")), seconds(row.get("updatedAt"))
    if lo and hi and start <= lo <= hi and hi + 1 <= end:
        return lo, True
    return None, True


def item_body(item):
    kind = item["type"]
    if kind == "userMessage":
        values = []
        for part in item["content"]:
            if part["type"] == "text":
                values.append(part["text"])
            elif part["type"] in ("image", "localImage", "audio", "localAudio"):
                values.append("〔非文本附件〕")
        return "用户", "\n".join(values)
    if kind in ("agentMessage", "plan"):
        return ("助手" if kind == "agentMessage" else "计划"), item.get("text") or ""
    if kind in OPERATIONS:
        # Deliberately exclude arguments, raw tool output, terminal logs and hidden reasoning.
        status = item.get("status")
        suffix = status if status in ("completed","failed","declined","cancelled","interrupted") else ""
        if type(item.get("exitCode")) is int:
            suffix += " 退出码 " + str(item["exitCode"])
        if type(item.get("success")) is bool:
            suffix += " 成功" if item["success"] else " 失败"
        return "操作", (OPERATIONS[kind] + " " + suffix).strip()
    return None, ""


def sanitize(value, clean):
    if isinstance(value, list):
        return [sanitize(v, clean) for v in value]
    if isinstance(value, dict):
        return {k:sanitize(v, clean) for k,v in value.items()}
    if not isinstance(value, str):
        return value
    value = re.sub(r"(?i)\b(?:https?|ssh)://[^\s<>]+", "[URL]", value)
    value = re.sub(r"(?i)(?:[a-z]:[\\/]|/(?:Users|home|private|tmp)/)[^\s<>]+", "[PATH]", value)
    value = re.sub(r"(?i)\b(?:access[_-]?key|passwd|cookie|client[_-]?secret|私钥)\s*[:=：][^\n]*",
                   "[REDACTED]", value)
    return clean(value)


def read(client, workspace, start, end, pauses, clean):
    root = Path(workspace).resolve(strict=True)
    if not root.is_dir() or root != Path(workspace) or end < start:
        raise ValueError("工作区或统计区间无效")
    records, seen, warnings = [], set(), []
    estimated = missing = 0
    for row in threads(client, root, start, end):
        tid = row["id"]
        for turn in pages(client, "thread/turns/list", threadId=tid, limit=25,
                          sortDirection="asc", itemsView="full"):
            if turn.get("itemsView", "full") != "full" or not isinstance(turn.get("items"), list):
                raise ValueError("Codex 未提供完整轮次，保留本期待办")
            items = turn["items"]
            if any(i.get("type") == "userMessage" and MARKER in item_body(i)[1] for i in items):
                continue
            for index, item in enumerate(items):
                kind = item.get("type")
                if kind in ("commandExecution",) and item.get("cwd") and not in_project(item["cwd"], root):
                    continue
                role, body = item_body(item)
                if not body or MARKER in body:
                    continue
                ts, approximate = event_time(item, turn, row, start, end)
                if ts is None:
                    missing += 1
                    continue
                if not start <= ts < end or any(left <= ts < right for left, right in pauses):
                    continue
                # Stable identifiers remove overlapping pages and inherited fork prefixes.
                uid = (turn["id"], item.get("id", index), kind, hashlib.sha256(body.encode()).digest())
                if uid in seen:
                    continue
                seen.add(uid)
                safe = sanitize(body, clean)
                if safe:
                    estimated += int(approximate)
                    records.append((ts, tid, turn["id"], role, safe))
    if missing:
        warnings.append(f"{missing} 条记录缺少可归属的时间，未纳入")
    if estimated:
        warnings.append(f"{estimated} 条记录按轮次或会话时间归属")
    if not records:
        warnings.append("当前区间未读到可用的本地会话记录，不能据此推断没有对话")
    records.sort(key=lambda row: row[0])
    sessions, turns, messages = {}, {}, []
    for ts, sid, turn, role, body in records:
        messages.append({"时间": dt.datetime.fromtimestamp(ts, SHANGHAI).isoformat(timespec="milliseconds"),
                         "会话":sessions.setdefault(sid,len(sessions)+1),
                         "轮次":turns.setdefault((sid,turn),len(turns)+1),
                         "来源":role, "内容":body})
    return {"会话数":len(sessions), "用户输入数":sum(m["来源"] == "用户" for m in messages),
            "助手回复数":sum(m["来源"] == "助手" for m in messages), "记录数":len(messages),
            "局限":warnings, "对话":messages}
