# -*- coding: utf-8 -*-
"""插话：它正干着，我中途补一句 —— 立刻改变方向，不是排队等它说完。

这个能力成立的前提只有一条：**它做到一半的东西，下一轮还看得见**。所以这里查四件事：

1) 打断后日志标 aborted，历史里留一条「被打断」的助手记录，正文是它已经说出的那段；
2) 下一轮拼 prompt 时这条记录真的进去了（不是只留在日志里给人看）；
3) 打断后能马上开新轮，不撞 bot_busy（进程树被杀到状态落库之间那个窗口）；
4) 任务回合（record=False）被打断不写进主人的对话历史。
"""
import asyncio
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core.agent_chat as ac  # noqa: E402
from core.agent_chat import AgentChatService  # noqa: E402
from core.chat_journal import ChatJournal  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def fake_cli(dirpath: Path) -> str:
    """一个吐一段就磨蹭的假 CLI：给我们留出「打断它」的时间。"""
    p = dirpath / "slow-cli.cmd"
    p.write_text(
        "@echo off\r\necho SEG-ONE\r\nping -n 6 127.0.0.1 >nul\r\necho SEG-TWO\r\n",
        encoding="utf-8",
    )
    return str(p)


async def wait_text(svc: AgentChatService, chat_id: str, want: str, timeout: float = 6.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if want in str(svc.journal.text_tail(chat_id).get("assistant") or ""):
                return True
        except Exception:  # noqa: BLE001 - 日志还没建好就再等一拍
            pass
        await asyncio.sleep(0.05)
    return False


async def wait_idle(svc: AgentChatService, bot_id: str, timeout: float = 6.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not svc.is_running(bot_id):
            return True
        await asyncio.sleep(0.05)
    return False


def make_svc(tmp: Path) -> AgentChatService:
    journal = ChatJournal(tmp / "journal.db")
    svc = AgentChatService(tmp, tmp / "sessions.json", scanner=None, journal=journal)
    exe = fake_cli(tmp)
    svc.resolve_path = lambda cli_id: exe  # type: ignore[method-assign]
    ac._adapter_args = lambda *a, **k: [exe]  # type: ignore[assignment]
    return svc


async def steer_case() -> None:
    tmp = Path(tempfile.mkdtemp())
    svc = make_svc(tmp)

    chat_id = svc.start(bot_id="bot-s", cli_id="fake", message="把这三个文件改一下")
    check("开一轮拿到 chatId", bool(chat_id), str(chat_id))
    check("它已经说出一段", await wait_text(svc, chat_id, "SEG-ONE"), "")
    check("跑着的时候是 running", svc.is_running("bot-s"), "")

    # 假 CLI 不动工具，手工把「它动过什么」写进日志：一条改完的、一条刚调下去没返回的。
    for row in (
        {"type": "tool", "name": "write_file", "summary": "改 core/x.py", "status": "running"},
        {"type": "tool", "name": "write_file", "summary": "改 core/x.py", "status": "ok", "ms": 12},
        {"type": "tool", "name": "run_cmd", "summary": "pytest -q", "status": "running"},
    ):
        svc.journal.append(chat_id, "tool", row)

    check("中断返回成功", svc.abort("bot-s"), "")
    check("中断后真的不再 running", await wait_idle(svc, "bot-s"), "")

    st = svc.journal.state(chat_id) or {}
    check("日志里落成 aborted", st.get("status") == "aborted", str(st.get("status")))

    turns = svc.history("bot-s")
    last = turns[-1] if turns else {}
    check(
        "历史里留了一条被打断的助手记录",
        last.get("role") == "assistant" and last.get("aborted") is True,
        str(last)[:200],
    )
    body = str(last.get("text") or "")
    check("这条记录的正文就是它已经说出来的那段", "SEG-ONE" in body, body[:120])
    check("没说完的部分没有凭空补进来", "SEG-TWO" not in body, body[:120])
    check("正文里写明这一轮没做完", "打断" in body, body[:120])
    check("带着它动过的工具", "write_file" in body and "run_cmd" in body, body[-400:])
    check("停在半路的那个动作单独标出来", "没返回" in body, body[-400:])
    check("工具条数记在记录里", last.get("toolCount") == 2, str(last.get("toolCount")))

    prompt = svc._build_prompt("bot-s", "先别动第二个文件，把它换成新接口", with_history=True)
    check("下一轮 prompt 带上了它做到哪", "SEG-ONE" in prompt, prompt[-400:])
    check("下一轮 prompt 标出上一轮被打断", "打断" in prompt, prompt[-400:])
    check("下一轮 prompt 带着工具轨迹", "run_cmd" in prompt, prompt[-400:])
    check("接续指令没有被截断掉", "不要从头重做" in prompt, prompt[-400:])
    check("本轮的新话也在 prompt 里", "先别动第二个文件" in prompt, prompt[-200:])

    # 打断完立刻接手：这就是「插一句话它接着改」，不许吃到 bot_busy。
    busy = False
    second = ""
    try:
        second = svc.start(bot_id="bot-s", cli_id="fake", message="先别动第二个文件")
    except ac.BotBusy:
        busy = True
    check("打断后能立刻开新轮", bool(second) and not busy, "吃了 bot_busy")
    svc.abort("bot-s")
    await wait_idle(svc, "bot-s")


async def no_history_case() -> None:
    """任务回合（record=False）被打断：进程照杀，但不往主人的对话历史里塞东西。"""
    tmp = Path(tempfile.mkdtemp())
    svc = make_svc(tmp)

    chat_id = svc.start(bot_id="bot-t", cli_id="fake", message="后台任务", record=False)
    check("任务回合也跑起来了", await wait_text(svc, chat_id, "SEG-ONE"), "")
    svc.abort("bot-t")
    check("任务回合也能被打断", await wait_idle(svc, "bot-t"), "")
    check("任务回合不写进对话历史", svc.history("bot-t") == [], str(svc.history("bot-t"))[:200])


async def main() -> None:
    await steer_case()
    await no_history_case()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 条：{FAILS}")
        sys.exit(1)
    print("全部通过")


asyncio.run(main())
