# -*- coding: utf-8 -*-
"""接力链路的接线自测：用假的 start/read 跑一遍 _relay，不碰真 CLI。"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.agent_chat import AgentChatService  # noqa: E402
from core.messages import MessageStore  # noqa: E402

BOTS = [
    {"id": "b1", "name": "架构师", "enabled": True, "cliId": "claude"},
    {"id": "b2", "name": "质检", "enabled": True, "cliId": "codex"},
]


class Fake:
    """只提供 _relay 用到的那几样东西。"""

    def __init__(self, events, *, busy=False, messages=None):
        self.bot_provider = lambda: BOTS
        self.is_running = lambda bot_id: busy and bot_id == "b2"
        self.home_resolver = lambda bot_id: None
        self.abort = lambda bot_id: None
        self.messages = messages
        self.appended = []
        self.started = None
        self.events = events

    def append(self, bot_id, message):
        self.appended.append((bot_id, message))

    def start(self, **kwargs):
        self.started = kwargs
        return "chat-relay"

    async def read(self, chat_id):
        for event in self.events:
            yield event


class FakeCancelled(Fake):
    async def read(self, chat_id):
        yield {"type": "delta", "text": "半截"}
        raise asyncio.CancelledError()


async def run(events, *, busy=False, user_text="@质检 审核这段代码", answer="写好了", messages=None):
    fake = Fake(events, busy=busy, messages=messages)
    out = [ev async for ev in AgentChatService._relay(fake, "b1", user_text, answer)]
    return fake, out


async def main() -> int:
    fails = 0

    # 1) 正常转：handoff → 两个 delta（带 botId）→ done
    fake, out = await run([
        {"type": "start"},
        {"type": "delta", "text": "我看了，"},
        {"type": "delta", "text": "有两个问题。"},
        {"type": "done", "text": "我看了，有两个问题。", "finalText": "我看了，有两个问题。"},
    ])
    kinds = [e["type"] for e in out]
    ok = (
        kinds == ["handoff", "delta", "delta"]
        and out[0]["botId"] == "b2" and out[0]["ok"] is True
        and all(e.get("botId") == "b2" for e in out[1:])
        and fake.started["bot_id"] == "b2"
        and fake.started["record"] is False
        and fake.started["with_history"] is False
        and "写好代码" not in fake.started["message"]  # 用的是主人原话
        and fake.appended and fake.appended[0][0] == "b1"
        and fake.appended[0][1]["author"] == "质检"
    )
    print(("  ok  " if ok else " FAIL ") + f"正常转 kinds={kinds} startedBot={fake.started['bot_id']}")
    fails += 0 if ok else 1

    # 2) 对方正忙：只发一条 handoff，不启动
    fake, out = await run([{"type": "done", "finalText": "x"}], busy=True)
    ok = len(out) == 1 and out[0]["type"] == "handoff" and out[0]["ok"] is False and fake.started is None
    print(("  ok  " if ok else " FAIL ") + f"正忙 out={out}")
    fails += 0 if ok else 1

    # 3) 没 @：整段静默，不启动任何东西
    fake, out = await run([{"type": "done", "finalText": "x"}], user_text="你好", answer="你也好")
    ok = out == [] and fake.started is None
    print(("  ok  " if ok else " FAIL ") + f"没@ out={out}")
    fails += 0 if ok else 1

    # 4) 接力那一轮空输出：报错，不落历史
    fake, out = await run([{"type": "done", "finalText": "   "}])
    ok = out[-1]["type"] == "error" and not fake.appended
    print(("  ok  " if ok else " FAIL ") + f"空输出 out={out[-1]}")
    fails += 0 if ok else 1

    # 5) 接力要留下回信地址：handoff 消息 + B 的 prompt 里带 msg id 与回复方式
    with tempfile.TemporaryDirectory() as tmp:
        store = MessageStore(Path(tmp) / "messages.json")
        fake, out = await run(
            [{"type": "done", "finalText": "看过了"}], messages=store
        )
        handoffs = store.unread("b2")
        ok = (
            len(handoffs) == 1
            and handoffs[0]["type"] == "handoff"
            and handoffs[0]["from_bot"] == "b1"
            and str(handoffs[0]["id"]) in fake.started["message"]
            and "multibot reply" in fake.started["message"]
        )
        print(("  ok  " if ok else " FAIL ") + f"交接留地址 handoffs={len(handoffs)}")
        fails += 0 if ok else 1

        # 6) 收工：appended 挂 msgId，台账里补一条已读回执
        receipts = store.thread(handoffs[0]["thread_id"])
        ok = (
            fake.appended
            and fake.appended[0][1].get("msgId") == handoffs[0]["id"]
            and len(receipts) == 2
            and receipts[1]["type"] == "reply"
            and receipts[1]["read_at"] > 0
        )
        print(("  ok  " if ok else " FAIL ") + f"收工回执 receipts={len(receipts)}")
        fails += 0 if ok else 1

    # 7) 对方正忙：交接消息不能留在它收件箱里假装有人交给它活
    with tempfile.TemporaryDirectory() as tmp:
        store = MessageStore(Path(tmp) / "messages.json")
        fake, out = await run([{"type": "done", "finalText": "x"}], busy=True, messages=store)
        ok = store.count() == 0
        print(("  ok  " if ok else " FAIL ") + f"正忙不留残件 count={store.count()}")
        fails += 0 if ok else 1

    # 8) 接力被中断：留一条未读，A 下次进来知道"干到一半被掐了"
    with tempfile.TemporaryDirectory() as tmp:
        store = MessageStore(Path(tmp) / "messages.json")
        fake = FakeCancelled([], messages=store)
        try:
            [ev async for ev in AgentChatService._relay(fake, "b1", "@质检 看看", "写好了")]
        except asyncio.CancelledError:
            pass
        unread = store.unread("b1")
        ok = (
            len(unread) == 1
            and unread[0]["type"] == "status"
            and "中断" in unread[0]["subject"]
            and not fake.appended
        )
        print(("  ok  " if ok else " FAIL ") + f"中断留痕 unread={len(unread)}")
        fails += 0 if ok else 1

    print("\n失败", fails, "条")
    return 1 if fails else 0


sys.exit(asyncio.run(main()))