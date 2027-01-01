# -*- coding: utf-8 -*-
"""首轮初始化自测：台账口径、提示词注入、建 Bot 回调、origin 透传。不启服务、不起真 CLI。

跑法（**别用 pytest**，这几个测试是带 sys.exit 的脚本）：
    py -3.12 tests/test_first_run.py
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.agent_bots import AgentBotStore, BOTS_PATH, attach_bot_routes  # noqa: E402
from core.agent_chat import (  # noqa: E402
    FIRST_RUN_KICKOFF,
    AgentChatService,
    first_run_brief,
    first_run_finishes,
)

FAILS = 0


def check(title: str, ok: bool, detail: str = "") -> None:
    global FAILS
    if not ok:
        FAILS += 1
    print(("  ok  " if ok else " FAIL ") + title + (f"  [{detail}]" if detail and not ok else ""))


# ---------------- 台账：firstRun 口径 ----------------
print("台账：firstRun 口径")
with tempfile.TemporaryDirectory() as tmp:
    store = AgentBotStore(Path(tmp) / "bots.json", home_base=Path(tmp) / "homes")
    made = store.upsert({"name": "质检", "task": "管质量", "cliId": "claude"})
    check("新建带 CLI → true", made.get("firstRun") is True)
    home = Path(str(made.get("home") or ""))
    check("家目录落盘", (home / "SOUL.md").is_file() and (home / "AGENTS.md").is_file(), str(home))

    kept = store.upsert({"id": made["id"], "name": "质检", "cliId": "claude"})
    check("编辑沿用 true", kept.get("firstRun") is True)

    store.end_first_run(made["id"])
    check("end 后置 false", (store.get(made["id"]) or {}).get("firstRun") is False)
    store.end_first_run(made["id"])
    check("end 幂等", (store.get(made["id"]) or {}).get("firstRun") is False)

    after = store.upsert({"id": made["id"], "name": "质检"})
    check("收尾后再编辑仍 false", after.get("firstRun") is False)

    plain = store.upsert({"name": "没绑 CLI"})
    check("新建没绑 CLI → false", plain.get("firstRun") is False)
    bound = store.upsert({"id": plain["id"], "name": "没绑 CLI", "cliId": "claude"})
    check("后绑 CLI 不补首轮", bound.get("firstRun") is False)

    legacy_off = store.upsert({"name": "老字段停用", "cliId": "claude", "enabled": False})
    check(
        "存量 enabled=false 不再拦首轮、且不再写回该字段 → true",
        legacy_off.get("firstRun") is True and "enabled" not in legacy_off,
    )

# 老行的 JSON 里没有这个字段：等于已经初始化过，升级不能让它自己冒出一句问候。
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "bots.json"
    path.write_text(
        json.dumps(
            {
                "bots": {
                    "bot-legacy": {
                        "id": "bot-legacy",
                        "name": "老 Bot",
                        "task": "老的",
                        "enabled": True,
                        "level": "act",
                        "cliId": "claude",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    legacy = AgentBotStore(path)
    check("老行缺失字段 → 不补跑", not (legacy.get("bot-legacy") or {}).get("firstRun"))

# ---------------- 首轮什么时候算结束 ----------------
print("首轮收尾判据")
check(
    "主人第一句答完 → 结束",
    first_run_finishes(first_run=True, record=True, origin="chat", ok=True),
)
check(
    "报错/限流不算",
    not first_run_finishes(first_run=True, record=True, origin="chat", ok=False),
)
check(
    "系统开场自己不算",
    not first_run_finishes(first_run=True, record=True, origin="kickoff", ok=True),
)
check(
    "接力/群聊/worker 回合不算",
    not first_run_finishes(first_run=True, record=False, origin="chat", ok=True),
)

# ---------------- 提示词：首轮引导 ----------------
print("提示词：首轮引导")
brief = first_run_brief()
check("含 ## 首轮", "## 首轮" in brief)
check("提派活用 multibot 命令", "multibot spawn" in brief)
check("开场句是中文", FIRST_RUN_KICKOFF.startswith("（系统）"), FIRST_RUN_KICKOFF)

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    chat = AgentChatService(Path(tmp), Path(tmp) / "sessions.json")
    base = chat._build_prompt("bot-x", "你好", with_history=False, level="act")
    fr = chat._build_prompt("bot-x", "你好", with_history=False, level="act", first_run=True)
    check("默认不带首轮", "## 首轮" not in base)
    check("first_run=True 带首轮", "## 首轮" in fr)
    check("引导在人格之后、问题之前", fr.index("## 首轮") < fr.index("用户：你好"))
    pre = chat._build_prompt(
        "bot-x", "你好", with_history=False, level="act", persona="你是 worker", first_run=True
    )
    check("临时人格不给首轮", "## 首轮" not in pre)
    # 工具面按 depth 收：bot 看得见 spawn/reply，worker 只看得见 note/ask。
    chat.tools_bin = str(Path(tmp) / "bin")
    env0 = chat._env_for("bot-x", "chat-x", 0)
    check("身份无条件注入（不再看有没有 MCP 配置）", env0.get("MULTIBOT_WORKER_BOT") == "bot-x")
    check("PATH 里带上工具目录", env0.get("PATH", "").startswith(chat.tools_bin))
    bot_prompt = chat._build_prompt("bot-x", "你好", with_history=False, level="act", depth=0)
    worker_prompt = chat._build_prompt(
        "bot-x~worker-ab12", "干活", with_history=False, level="act", persona="你是 worker", depth=1
    )
    check("bot 的工具清单里有 spawn", "multibot spawn" in bot_prompt)
    check("worker 的工具清单里没有 spawn", "multibot spawn" not in worker_prompt)
    check("worker 的工具清单里有 note/ask", "multibot note" in worker_prompt and "multibot ask" in worker_prompt)

# ---------------- 路由：建 Bot 后回调一次 ----------------
print("路由：建 Bot 后回调一次")


class _FakeApp:
    """只收路由，不启服务。"""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], object] = {}

    def _add(self, method: str, path: str):
        def deco(fn):
            self.routes[(method, path)] = fn
            return fn

        return deco

    def get(self, path: str, name: str | None = None):
        return self._add("GET", path)

    def post(self, path: str, name: str | None = None):
        return self._add("POST", path)


async def _route_case() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = AgentBotStore(Path(tmp) / "bots.json")
        seen: list[dict] = []

        async def on_created(bot: dict) -> None:
            seen.append(bot)

        app = _FakeApp()
        attach_bot_routes(app, store=store, running=lambda: [], on_created=on_created)
        save = app.routes[("POST", BOTS_PATH)]
        check("建 Bot 路由是 async（同步 def 在线程池里起不了后台任务）", inspect.iscoroutinefunction(save))

        first = await save({"name": "甲", "cliId": "claude"})
        check("新建后回调一次", bool(first.get("ok")) and len(seen) == 1, str(seen))
        check("回调拿到的是刚建的 Bot", bool(seen) and seen[0].get("id") == first["bot"]["id"])

        again = await save({"id": first["bot"]["id"], "name": "甲", "cliId": "claude"})
        check("编辑不再回调", bool(again.get("ok")) and len(seen) == 1, str(len(seen)))

        plain = await save({"name": "乙"})
        check("没绑 CLI 不回调", bool(plain.get("ok")) and len(seen) == 1, str(len(seen)))


asyncio.run(_route_case())

# ---------------- origin：透传到驱动层 ----------------
print("origin：透传到驱动层")


async def _drive_case() -> None:
    # sqlite 日志句柄会活到进程结束，目录别跟着删（Windows 上删不掉）。
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        chat = AgentChatService(Path(tmp), Path(tmp) / "sessions.json")
        got: dict[str, str] = {}

        async def fake_drive(chat_id, *, origin="chat", **kwargs):
            got["origin"] = origin

        chat._drive = fake_drive  # type: ignore[method-assign]
        chat.start(bot_id="b1", cli_id="claude", message="hi", record=False, origin="kickoff")
        await asyncio.sleep(0.05)
        check("kickoff 透传到 _drive", got.get("origin") == "kickoff", str(got))


asyncio.run(_drive_case())

print("")
if FAILS:
    print(f"{FAILS} 项失败")
    sys.exit(1)
print("全部通过")
