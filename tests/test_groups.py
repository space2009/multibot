# -*- coding: utf-8 -*-
"""群聊自测：群存储、@ 定人、顺序发言、上下文接续、忙则跳过。

跑法：py -3.12 tests\\test_groups.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.agent_groups import GroupChatService, GroupStore, group_prompt  # noqa: E402
from core.handoff import find_targets  # noqa: E402

BOTS = [
    {"id": "bot-a", "name": "架构师", "cliId": "claude", "enabled": True, "level": "act"},
    {"id": "bot-b", "name": "质检", "cliId": "doubao", "enabled": True, "level": "read"},
    {"id": "bot-c", "name": "助手", "cliId": "codebuddy", "enabled": True, "level": "act"},
]


class FakeChat:
    """假的 AgentChatService：按 bot 给固定回答，并把收到的 prompt 记下来。"""

    def __init__(self, answers: dict[str, str], busy: set[str] | None = None) -> None:
        self.answers = answers
        self.busy = busy or set()
        self.prompts: dict[str, str] = {}
        self.starts: list[str] = []
        self.aborted: list[str] = []
        self._seq = 0

    def is_running(self, bot_id: str) -> bool:
        return bot_id in self.busy

    def start(self, *, bot_id, cli_id, message, **_kw) -> str:
        self._seq += 1
        chat_id = f"c{self._seq}"
        self.prompts[chat_id] = message
        self.starts.append(bot_id)
        self._ids = getattr(self, "_ids", {})
        self._ids[chat_id] = bot_id
        return chat_id

    async def read(self, chat_id: str, **_kw):
        bot_id = self._ids[chat_id]
        text = self.answers.get(bot_id, "")
        for ch in (text[:6], text[6:]):
            if ch:
                yield {"type": "delta", "text": ch}
        yield {"type": "done", "text": text, "finalText": text, "ok": True}

    def abort(self, bot_id: str) -> bool:
        self.aborted.append(bot_id)
        return True


def drain(coro) -> list[dict]:
    async def run():
        return [ev async for ev in coro]

    return asyncio.run(run())


def make(tmp: Path, members=None) -> tuple[GroupStore, dict]:
    store = GroupStore(tmp / "groups.json")
    group = store.create("评审组", members or ["bot-a", "bot-b"])
    return store, group


def test_store() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, group = make(Path(tmp))
        assert group["id"].startswith("grp-")
        assert store.list()[0]["name"] == "评审组"
        store.append(group["id"], {"role": "user", "author": "主人", "text": "在吗"})
        assert len(store.messages(group["id"])) == 1
        assert store.list()[0]["count"] == 1
        store.update(group["id"], name="改名后", members=["bot-a", "bot-b", "bot-c"])
        assert store.get(group["id"])["name"] == "改名后"
        assert store.get(group["id"])["members"] == ["bot-a", "bot-b", "bot-c"]
        assert store.delete(group["id"]) is True
        assert store.get(group["id"]) is None
        assert store.messages(group["id"]) == []
    print("ok 群存储：建/改/删/消息")


def test_mentions() -> None:
    hits = find_targets("帮我看看 @架构师 和 @质检，分别说下", BOTS)
    assert [h.bot_id for h in hits] == ["bot-a", "bot-b"], hits
    assert find_targets("没有提到任何人", BOTS) == []
    # 不是成员的名字不算数
    assert find_targets("问问 @助手 呢", BOTS[:2]) == []
    print("ok @ 定人：可以多个")


def test_prompt_carries_context() -> None:
    turns = [
        {"role": "user", "author": "主人", "text": "这版代码能上吗"},
        {"role": "assistant", "author": "架构师", "text": "可以上，但缺一个回滚脚本。"},
    ]
    prompt = group_prompt(
        {"name": "评审组"}, [{"name": "架构师"}, {"name": "质检"}],
        me="质检", text="你再看看", turns=turns,
    )
    assert "你是「质检」" in prompt
    assert "架构师：可以上，但缺一个回滚脚本。" in prompt
    assert "主人：你再看看" in prompt
    print("ok prompt：带上群上下文和发言人名字")


def test_stream_asks_everyone_in_order() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, group = make(Path(tmp))
        chat = FakeChat({"bot-a": "能上，补个回滚脚本。", "bot-b": "同意架构师，脚本我来写。"})
        svc = GroupChatService(chat=chat, store=store, bots=lambda: BOTS)
        events = drain(svc.stream(group["id"], "这版代码能上吗"))
        kinds = [ev["type"] for ev in events]
        assert kinds[0] == "group"
        assert chat.starts == ["bot-a", "bot-b"], chat.starts
        # 第二个人看到第一个人的回答
        second = chat.prompts["c2"]
        assert "能上，补个回滚脚本。" in second
        rows = store.messages(group["id"])
        assert [row.get("author") for row in rows] == ["主人", "架构师", "质检"], rows
        assert kinds[-1] == "end"
    print("ok 群聊：没 @ 时全员按顺序答，后者能接上前者")


def test_stream_mention_only_targets() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, group = make(Path(tmp), ["bot-a", "bot-b", "bot-c"])
        chat = FakeChat({"bot-a": "A", "bot-b": "B", "bot-c": "C"})
        svc = GroupChatService(chat=chat, store=store, bots=lambda: BOTS)
        drain(svc.stream(group["id"], "@质检 这版能上吗"))
        assert chat.starts == ["bot-b"], chat.starts
    print("ok 群聊：@ 了谁就只叫谁")


def test_stream_skips_busy() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, group = make(Path(tmp))
        chat = FakeChat({"bot-a": "A", "bot-b": "B"}, busy={"bot-a"})
        svc = GroupChatService(chat=chat, store=store, bots=lambda: BOTS)
        events = drain(svc.stream(group["id"], "都看看"))
        skips = [ev for ev in events if ev["type"] == "skip"]
        assert len(skips) == 1 and skips[0]["botId"] == "bot-a", skips
        assert chat.starts == ["bot-b"], chat.starts
    print("ok 群聊：成员正忙就跳过，不硬塞")


def test_members_filters_unusable() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, group = make(Path(tmp), ["bot-a", "bot-b", "gone"])
        svc = GroupChatService(chat=FakeChat({}), store=store, bots=lambda: BOTS)
        assert [r["id"] for r in svc.members(group["id"])] == ["bot-a", "bot-b"]
    print("ok 成员：删掉的 / 没绑 CLI 的不进群")


if __name__ == "__main__":
    test_store()
    test_mentions()
    test_prompt_carries_context()
    test_stream_asks_everyone_in_order()
    test_stream_mention_only_targets()
    test_stream_skips_busy()
    test_members_filters_unusable()
    print("\n全部通过")