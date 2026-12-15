"""Bounded, exhaustive map/reduce. No chunk depends on another chat's context."""
import hashlib
import json
import re


CHUNK = 36000


def checked(text, clean, workspace):
    if not isinstance(text, str):
        raise ValueError("Codex 未生成文字摘要")
    text = text.strip()
    if (not text or len(text)>4000 or clean(text)!=text or str(workspace) in text
            or re.search(r"(?i)https?://|@|\b[a-z]:[\\/]|/(?:Users|home|private|tmp)/|<[^>]+>|"
                         r"[\x00-\x08\x0b-\x1f\x7f]|" + r"\x60{3}", text)):
        raise ValueError("摘要为空、过长或疑似含敏感内容，请检查草稿")
    return text


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",",":"), sort_keys=True)


def pieces(facts):
    # Encode each entry with its source. Never discard the middle of long messages.
    for key in ("对话", "文件差异"):
        for item in facts.get(key, []):
            label = "内容" if key == "对话" else "差异"
            meta = {k:v for k,v in item.items() if k!=label}
            text = item.get(label, "")
            for pos in range(0, max(len(text),1), CHUNK//4):
                yield dict(meta, 来源类别=key, 片段起点=pos, **{label:text[pos:pos+CHUNK//4]})


def batches(items):
    group, used = [], 0
    for item in items:
        length = len(encode(item)) + 1
        if group and used + length > CHUNK:
            yield group
            group, used = [], 0
        group.append(item)
        used += length
    if group:
        yield group


def summarize(facts, generate, cache=None):
    if len(encode(facts)) <= CHUNK:
        return generate(facts)
    context = {k:v for k,v in facts.items() if k not in ("对话","文件差异")}
    groups = list(batches(pieces(facts)))
    level = 1
    while groups:
        notes = []
        for number, group in enumerate(groups, 1):
            task = dict(context, 阶段="分段提炼", 层级=level, 序号=number, 共几段=len(groups), 材料=group)
            digest = hashlib.sha256(encode(task).encode("utf8")).hexdigest()
            cached = cache(digest, None) if cache else None
            if cached:
                note = cached
            else:
                note = generate(task)
                if cache:
                    cache(digest, note)
            notes.append(note)
        final = dict(context, 阶段="合并日报", 分段摘要=notes)
        if len(encode(final)) <= CHUNK or len(notes)==1:
            return generate(final)
        groups = list(batches(notes))
        if len(groups) >= len(notes):
            raise ValueError("无法把过长的分段摘要合并到上下文，请缩短摘要后重试")
        level += 1
    raise ValueError("缺少可汇总的内容")
