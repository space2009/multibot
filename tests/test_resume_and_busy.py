"""切页面/刷新回来要接得上：三处边界各一条。

1) 快照要带成员归属：接力过来的 Bot 说的话不能和主人的正文糊成一段。
2) 收尾事件必达：重连撞上收尾时，done/error 不能被两次查询之间的空隙吞掉。
3) 开新轮是原子判断：上一轮还活着就拒绝，不能先把旧轮判死、进程还在跑。
"""
import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.agent_chat import AgentChatService, BotBusy  # noqa: E402
from core.chat_journal import ChatJournal  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def make_service(journal=None) -> AgentChatService:
    tmp = Path(tempfile.mkdtemp())
    return AgentChatService(tmp, tmp / "sessions.json", scanner=None, journal=journal)


async def collect(svc, chat_id, after=0):
    return [ev async for ev in svc.read(chat_id, after=after)]


async def snapshot_case() -> None:
    svc = make_service()
    cid = svc.journal.begin(bot_id="bot-a", cli_id="fake", prompt="问一句")
    svc.journal.append(cid, "delta", {"type": "delta", "text": "我的结论："})
    svc.journal.append(
        cid, "delta", {"type": "delta", "text": "我补充一句。", "botId": "bot-b", "botName": "质检"}
    )
    svc.journal.append(cid, "delta", {"type": "delta", "text": "没了。"})
    svc.journal.append(cid, "done", {"type": "done", "text": "我的结论：我补充一句。没了。", "ok": True})
    svc.journal.finish(cid, status="done")

    events = await collect(svc, cid, after=0)
    snap = next((ev for ev in events if ev.get("type") == "snapshot"), None)
    check("重连先给一条快照", snap is not None, str(events)[:200])
    segs = (snap or {}).get("segments") or []
    check("快照按「谁说」分段", len(segs) == 3, str(segs))
    check("第一段是主人自己的", segs and segs[0].get("botId") == "", str(segs))
    check("第二段带接力者 botId", len(segs) > 1 and segs[1].get("botId") == "bot-b", str(segs))
    check(
        "整段正文顺序没乱",
        (snap or {}).get("text") == "我的结论：我补充一句。没了。",
        str((snap or {}).get("text")),
    )
    check("快照之后不再逐条重放 delta", not [e for e in events if e.get("type") == "delta"], "")

    tail = svc.journal.text_tail(cid)
    check(
        "正文和 lastSeq 是一起取出来的",
        tail.get("lastSeq") == (svc.journal.state(cid) or {}).get("last_seq"),
        f"{tail.get('lastSeq')} vs {(svc.journal.state(cid) or {}).get('last_seq')}",
    )


async def race_case() -> None:
    """done 恰好落在「查事件」和「查状态」之间：补读必须把它带出来。"""
    tmp = Path(tempfile.mkdtemp())
    journal = ChatJournal(tmp / "journal.db")
    svc = make_service(journal)
    cid = journal.begin(bot_id="bot-r", cli_id="fake", prompt="跑一半")
    journal.append(cid, "delta", {"type": "delta", "text": "说到一半"})

    real_state = journal.state
    calls = {"n": 0}

    def state_with_finish(chat_id):
        calls["n"] += 1
        if calls["n"] == 1 and chat_id == cid:
            # 模拟另一个线程在这一瞬间收尾
            journal.append(cid, "done", {"type": "done", "text": "说到一半。", "ok": True})
            journal.finish(cid, status="done")
        return real_state(chat_id)

    journal.state = state_with_finish  # type: ignore[method-assign]
    events = await collect(svc, cid, after=1)
    check(
        "收尾那一刻写下的 done 没有丢",
        any(e.get("type") == "done" for e in events),
        str([e.get("type") for e in events]),
    )


async def busy_case() -> None:
    svc = make_service()
    running_id = svc.journal.begin(bot_id="bot-a", cli_id="fake", prompt="上一轮")

    async def forever():
        await asyncio.sleep(3600)

    task = asyncio.ensure_future(forever())
    svc._tasks[running_id] = task
    busy = False
    try:
        svc.start(bot_id="bot-a", cli_id="fake", message="新一轮")
    except BotBusy:
        busy = True
    finally:
        task.cancel()

    check("上一轮还活着就拒绝开新轮", busy, "没有抛 BotBusy")
    old = svc.journal.state(running_id) or {}
    check("旧轮没有被判死", old.get("status") == "running", str(old.get("status")))
    check("没多出第二条 running", len(svc.journal.running_of_bot("bot-a")) == 1)


async def main() -> None:
    await snapshot_case()
    await race_case()
    await busy_case()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 条：{FAILS}")
        sys.exit(1)
    print("全部通过")


asyncio.run(main())
