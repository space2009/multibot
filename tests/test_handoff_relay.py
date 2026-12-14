# -*- coding: utf-8 -*-
"""接力链路的接线自测：用假的 start/read 跑一遍 _relay，不碰真 CLI。"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.agent_chat import AgentChatService  # noqa: E402

BOTS = [
    {"id": "b1", "name": "架构师", "enabled": True, "cliId": "claude"},
    {"id": "b2", "name": "质检", "enabled": True, "cliId": "codex"},
]


class Fake:
    """只提供 _relay 用到的那几样东西。"""

    def __init__(self, events, *, busy=False):
        self.bot_provider = lambda: BOTS
        self.is_running = lambda bot_id: busy and bot_id == "b2"
        self.home_resolver = lambda bot_id: None
        self.abort = lambda bot_id: None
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


async def run(events, *, busy=False, user_text="@质检 审核这段代码", answer="写好了"):
    fake = Fake(events, busy=busy)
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

    print("\n失败", fails, "条")
    return 1 if fails else 0


sys.exit(asyncio.run(main()))