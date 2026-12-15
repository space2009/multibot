# -*- coding: utf-8 -*-
"""切页面不掉轮：用一个假 CLI 走真实 start/_drive/read 链路跑一遍。

场景就是用户抱怨的那个：正在跑 → 把窗口切走（读者断掉）→ 过一会回来。
要求：断掉读者**不影响**后台那一轮；回来先拿到已生成的正文（快照），再接着收增量，
最后正文完整、不重复、顺序不乱。
"""
import asyncio
import sys
import tempfile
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
    """一个只会慢慢吐两行字的假 CLI（.cmd 会忽略我们传的参数）。"""
    p = dirpath / "slow-cli.cmd"
    p.write_text(
        "@echo off\r\necho SEG-ONE\r\nping -n 3 127.0.0.1 >nul\r\necho SEG-TWO\r\n",
        encoding="utf-8",
    )
    return str(p)


async def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    journal = ChatJournal(tmp / "journal.db")
    svc = AgentChatService(tmp, tmp / "sessions.json", scanner=None, journal=journal)
    exe = fake_cli(tmp)
    svc.resolve_path = lambda cli_id: exe  # type: ignore[method-assign]
    ac._adapter_args = lambda *a, **k: [exe]  # type: ignore[assignment]

    chat_id = ""

    # ---- SEG-ONE：看两眼就走（模拟切到别的 Bot / 别的页面）----
    seen = []
    agen = svc.stream(bot_id="bot-x", cli_id="fake", message="跑一下", record=False)
    async for ev in agen:
        seen.append(ev)
        if ev.get("type") == "start":
            chat_id = ev.get("chatId") or ""
        if len(seen) >= 3:
            break
    await agen.aclose()  # 读者离开，就像窗口切走了

    check("拿到 chatId（前端靠它接回）", bool(chat_id), str(chat_id))
    check("走的时候界面已经看到东西了", len(seen) >= 3, str([e.get("type") for e in seen]))
    check("读者走了，这一轮还在跑", svc.is_running("bot-x"), "")
    st = journal.state(chat_id) or {}
    check("日志里仍然是 running", st.get("status") == "running", str(st.get("status")))

    # 让它继续跑一会儿：如果断流会杀轮，这里就会变 done/aborted
    await asyncio.sleep(1.2)
    st = journal.state(chat_id) or {}
    check("断流 1.2 秒后它还活着", st.get("status") == "running", str(st.get("status")))

    # ---- SEG-TWO：回来接着看（after=0，前端就是这套）----
    back = [ev async for ev in svc.read(chat_id, after=0)]
    kinds = [e.get("type") for e in back]
    check("回来先给快照", kinds and kinds[0] == "snapshot", str(kinds[:3]))
    snap = back[0]
    check("快照里带着已说出的正文", bool(snap.get("text")), str(snap.get("text")))
    check("回到最后有 done 收尾", kinds[-1] == "done", str(kinds[-3:]))

    final = journal.text_tail(chat_id)
    text = final.get("assistant") or ""
    check("两段正文都在", "SEG-ONE" in text and "SEG-TWO" in text, text)
    check("正文没有重复", text.count("SEG-ONE") == 1 and text.count("SEG-TWO") == 1, text)
    check("顺序没乱", text.index("SEG-ONE") < text.index("SEG-TWO"), text)
    check("收尾后不再显示 running", (journal.state(chat_id) or {}).get("status") == "done", "")

    # ---- 第三段：又切回来一次（这一轮已经结束）----
    again = [ev async for ev in svc.read(chat_id, after=0)]
    kinds2 = [e.get("type") for e in again]
    check("结束的轮次还能重放快照", kinds2 and kinds2[0] == "snapshot", str(kinds2[:3]))
    check("重放不重复吐 delta", "delta" not in kinds2, str(kinds2))
    check(
        "重放的正文与终稿一致",
        (again[0].get("text") or "").strip() == text.strip(),
        f"{again[0].get('text')!r} vs {text!r}",
    )

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 条：{FAILS}")
        sys.exit(1)
    print("全部通过")


asyncio.run(main())

