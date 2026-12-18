# -*- coding: utf-8 -*-
"""日志库的保留窗口：worker 的轮次必须和父 Bot 共用同一份额度。

问题现场：worker 的 bot_id 是 ``父id~worker-xxxx``，每派一次活就是一个新 id、
只有一轮。按 bot_id 精确匹配去清，它永远掉不进 ``rows[200:]``，于是临时工的
推理日志永久留档 —— 实测 12 个 worker 轮次占了整个库 28% 的体积。
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.chat_journal import ChatJournal  # noqa: E402

KEEP = 200
FAILS = []


def check(name, cond, extra=""):
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def pool(journal: ChatJournal, root: str) -> list[str]:
    """父 Bot + 它派出去的所有 worker 的 chat_id，新的在前。"""
    rows = journal._conn.execute(
        "select chat_id from journal_state where bot_id=? or bot_id like ?"
        " order by started_at desc",
        (root, f"{root}~worker-%"),
    ).fetchall()
    return [str(r["chat_id"]) for r in rows]


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    journal = ChatJournal(tmp / "journal.db")

    # 210 轮父 Bot
    for i in range(210):
        journal.begin(bot_id="bot-a", prompt=f"第 {i} 轮")
    check("父 Bot 只留 200 轮", len(pool(journal, "bot-a")) == KEEP,
          str(len(pool(journal, "bot-a"))))

    # 3 个 worker 各跑一轮（每次都是新 id，和真实派活一样）
    workers = []
    for n in range(3):
        wid = f"bot-a~worker-{n:04x}"
        workers.append(journal.begin(bot_id=wid, prompt="派出去干活"))

    # worker 进来之后额度是共享的：总数仍是 200，最老的父 Bot 轮次被顶掉
    check("worker 不额外占额度", len(pool(journal, "bot-a")) == KEEP,
          str(len(pool(journal, "bot-a"))))
    alive = set(pool(journal, "bot-a"))
    check("三个 worker 的轮次都还在", all(w in alive for w in workers),
          str([w for w in workers if w not in alive]))

    # 再来 205 轮父 Bot：worker 变成 200 轮之外的老记录，必须被顶掉，不能赖着不走
    for _ in range(205):
        journal.begin(bot_id="bot-a", prompt="继续干")
    alive = set(pool(journal, "bot-a"))
    gone = [w for w in workers if w not in alive]
    check("老的 worker 轮次会被顶掉", len(gone) == 3, str(alive & set(workers)))
    check("新轮次还在", len(alive) == KEEP, str(len(alive)))

    # 别的 Bot 不受影响
    journal.begin(bot_id="bot-b", prompt="我是另一个")
    check("别的 Bot 有自己的额度", len(pool(journal, "bot-b")) == 1,
          str(len(pool(journal, "bot-b"))))

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 条：{FAILS}")
        sys.exit(1)
    print("全部通过")


main()
