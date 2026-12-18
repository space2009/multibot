# -*- coding: utf-8 -*-
"""对话里的 @ 接力：一个 Bot 说完，把结果交给另一个 Bot 接着看。

只有这一条链路，没有房间、没有消息总线：

    主人 → A 跑一轮 →（主人 @ 了 B，或 A 的回复里 @ 了 B）→ B 跑一轮 → 回答贴回同一个对话流

解析口径：
- 只认"能干活"的 Bot：enabled 且有 cliId；
- 名字大小写不敏感、最长优先、后面必须是非词字符（空白/标点/行尾）；
- 代码块、行内代码、引用行里的 @ 不算（否则 Bot 举例就会误触发）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(frozen=True)
class Target:
    bot_id: str
    name: str
    start: int  # '@' 在原文本里的下标，用于截图上下文


_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_INLINE = re.compile(r"`[^`\n]{1,400}`")


def _word(ch: str) -> bool:
    """与 \\p{L}\\p{N}_ 等价的判定：字母、数字、下划线。"""
    return ch.isalnum() or ch == "_"


def mask(text: str) -> str:
    """把"不该算提及"的区间换成等长空格（换行保留，下标不偏移）。"""
    chars = list(text)

    def blank(start: int, end: int) -> None:
        for i in range(max(0, start), min(len(chars), end)):
            if chars[i] != "\n":
                chars[i] = " "

    pos, fence = 0, ""
    for line in text.splitlines(keepends=True):
        m = _FENCE.match(line)
        if fence:
            blank(pos, pos + len(line))
            if m and m.group(1)[0] == fence:
                fence = ""
        elif m:
            fence = m.group(1)[0]
            blank(pos, pos + len(line))
        pos += len(line)

    for m in _INLINE.finditer(text):
        blank(m.start(), m.end())

    pos = 0
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith(">"):
            blank(pos, pos + len(line))
        pos += len(line)

    return "".join(chars)


def _tail_ok(text: str, j: int) -> bool:
    """名字后面那一位能不能收尾：行尾或任意非词字符（"，"、"。" 都算）。"""
    if j >= len(text):
        return True
    return not _word(text[j])


def _roster(bots: Iterable[Mapping[str, Any]], *, exclude: str = "") -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in bots:
        if not isinstance(row, Mapping):
            continue
        bot_id = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        if not bot_id or not name or bot_id == exclude:
            continue
        if not row.get("enabled", True) or not row.get("cliId"):
            continue
        out.append({"id": bot_id, "name": name})
    return out


def _scan_all(text: str, roster: list[dict[str, str]]) -> list[Target]:
    """按出现顺序列出所有命中的 Bot，同一个只算一次。

    并列等长（两个成员名字一样长且都命中）时不猜，跳过 —— 与单目标口径一致。
    """
    masked = mask(text)
    out: list[Target] = []
    seen: set[str] = set()
    i = 0
    while True:
        i = masked.find("@", i)
        if i < 0:
            return out
        prev = masked[i - 1] if i else ""
        if prev and (_word(prev) or prev in ".@"):
            i += 1
            continue
        window = masked[i + 1:]
        hits = [
            m for m in roster
            if window[: len(m["name"])].casefold() == m["name"].casefold()
            and _tail_ok(masked, i + 1 + len(m["name"]))
        ]
        if hits:
            longest = max(len(m["name"]) for m in hits)
            top = [m for m in hits if len(m["name"]) == longest]
            if len(top) == 1 and top[0]["id"] not in seen:
                seen.add(top[0]["id"])
                out.append(Target(bot_id=top[0]["id"], name=top[0]["name"], start=i))
        i += 1


def find_target(
    text: str, bots: Iterable[Mapping[str, Any]], *, exclude: str = ""
) -> Target | None:
    """找第一个被 @ 的 Bot。找不到返回 None（不报错——聊天里 @ 不存在的名字是常事）。"""
    hits = find_targets(text, bots, exclude=exclude)
    return hits[0] if hits else None


def find_targets(
    text: str, bots: Iterable[Mapping[str, Any]], *, exclude: str = ""
) -> list[Target]:
    """列出所有被 @ 的 Bot（群聊里 "问 @A 和 @B" 要全部叫上）。"""
    if not text or "@" not in text:
        return []
    roster = _roster(bots, exclude=exclude)
    if not roster:
        return []
    return _scan_all(text, roster)


def pick_target(
    *, user_text: str, answer: str, bots: Iterable[Mapping[str, Any]], self_id: str
) -> Target | None:
    """先看主人 @ 了谁（"交给 @质检 审核"），没有再退回 Bot 自己回复里的 @。"""
    rows = list(bots)
    hit = find_target(user_text, rows, exclude=self_id)
    if hit is not None:
        return hit
    return find_target(answer, rows, exclude=self_id)


def build_prompt(*, requester: str, user_text: str, answer: str,
                 max_answer: int = 8000, max_ask: int = 2000,
                 relay: Mapping[str, str] | None = None) -> str:
    """交给接手那个 Bot 的一轮 prompt：原任务 + 交付物 + 该干什么。

    ``relay`` 给了就附上这次交接的回信地址（msg / thread）：接手的人中途要改范围、
    要问一句、或者发现前提错了，可以回一条，而不是闷头干到底。
    """
    body = answer.strip()
    if len(body) > max_answer:
        body = body[:max_answer] + "\n…（后面还有，已截断）"
    asked = user_text.strip()
    if len(asked) > max_ask:
        asked = asked[:max_ask] + "…"
    text = (
        f"「{requester}」刚做完一件事，把结果交给你看。\n\n"
        f"主人对它说的是：\n{asked}\n\n"
        f"它的回复是：\n{body}\n\n"
        f"你是接手的人：按你自己的职责审一遍——指出问题、给出能直接照做的修改意见；"
        f"确实没问题就明确说通过。不要复述原文，不要整篇重写。"
    )
    if relay:
        msg_id = str(relay.get("msg_id") or "")
        thread_id = str(relay.get("thread_id") or "")
        if msg_id:
            text += (
                f"\n\n[这次交接的地址]\n"
                f"- 消息 {msg_id}，线 {thread_id}\n"
                f"- 中途有变化（改了范围、卡住了、要先确认）就用 "
                f"`multibot reply --msg \"{msg_id}\" --body \"...\"` 回「{requester}」，它那边会收到。\n"
                f"- 收工的结论直接写在回答里（它就在这条流里看），不用再 reply 一遍。"
            )
    return text


__all__ = ["Target", "build_prompt", "find_target", "find_targets", "mask", "pick_target"]