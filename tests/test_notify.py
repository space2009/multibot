# -*- coding: utf-8 -*-
"""人这一侧的未读台账自测：记账、清零、上限、坏文件、HTTP 面、两个 bump 点。

跑法（**别用 pytest**，这个测试是带 sys.exit 的脚本）：
    py -3.12 tests/test_notify.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.notify import NotifyStore, attach_notify_routes  # noqa: E402

FAILS = 0


def check(title: str, ok: bool, detail: str = "") -> None:
    global FAILS
    if not ok:
        FAILS += 1
    print(("  ok  " if ok else " FAIL ") + title + (f"  [{detail}]" if detail and not ok else ""))


print("台账")
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    store = NotifyStore(root / "notify.json", name_of=lambda bid: {"b1": "编导"}.get(bid, ""))

    check("一开始是空的", store.state() == {"total": 0, "items": []}, str(store.state()))

    row = store.bump("bot", "b1", preview="第 3 镜写好了")
    check("bump 落一条", row and row["count"] == 1, str(row))
    check("名字从 name_of 兜底", row and row["name"] == "编导", str(row))
    check("总数 1", store.state()["total"] == 1, str(store.state()))

    store.bump("bot", "b1", preview="又改了一版")
    state = store.state()
    check("同一会话合成一条、条数累加",
          len(state["items"]) == 1 and state["items"][0]["count"] == 2, str(state))
    check("预览取最新那条", state["items"][0]["preview"] == "又改了一版", str(state))

    store.bump("group", "g1", name="带货小组", preview="配音：三段 wav 已落盘")
    check("群和私聊各算一条会话", len(store.state()["items"]) == 2, str(store.state()))
    check("群用传进来的名字", store.state()["items"][0]["name"] == "带货小组",
          str(store.state()["items"][0]))

    check("非法 kind 不记", store.bump("nobody", "x") is None)

    dropped = store.read(["b1"])
    check("按裸 id 也能清", dropped == 2 and store.state()["total"] == 1, str(store.state()))
    check("清完那条就没了", all(row["id"] != "b1" for row in store.state()["items"]))

    store.read(None)
    check("传 None 全清", store.state() == {"total": 0, "items": []}, str(store.state()))

print("落盘与坏文件")
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    path = root / "notify.json"
    first = NotifyStore(path)
    first.bump("bot", "b1", preview="a")
    again = NotifyStore(path)
    check("重启后还在", again.state()["total"] == 1, str(again.state()))

    path.write_text("{broken", encoding="utf-8")
    broken = NotifyStore(path)
    check("坏文件当空账，不抛", broken.state()["total"] == 0, str(broken.state()))
    check("坏文件留成 .broken", (root / "notify.broken").is_file())

print("上限")
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    store = NotifyStore(Path(tmp) / "notify.json")
    for i in range(205):
        store.bump("bot", f"b{i}", preview=str(i))
    items = store.state()["items"]
    check("最多留 200 条会话", len(items) == 200, str(len(items)))
    check("丢的是最老的", all(row["id"] != "b0" for row in items))

print("HTTP 面")
try:
    from fastapi import FastAPI  # noqa: E402
    from fastapi.testclient import TestClient  # noqa: E402

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = NotifyStore(Path(tmp) / "notify.json")
        app = FastAPI()
        attach_notify_routes(app, notify=store)
        client = TestClient(app)

        store.bump("bot", "b1", name="编导", preview="写完了")
        r = client.get("/ai/notify")
        body = r.json()
        check("GET /ai/notify 200", r.status_code == 200, r.text[:200])
        check("总数与条目对得上",
              body["total"] == 1 and body["items"][0]["id"] == "b1", r.text[:200])

        r = client.post("/ai/notify/read", json={"ids": ["bot:b1"]})
        check("POST 清零并回新状态",
              r.status_code == 200 and r.json()["total"] == 0, r.text[:200])
except ImportError as exc:  # pragma: no cover
    print(" FAIL  httpx 没装，HTTP 面跳过：", exc)
    FAILS += 1

print("两处 bump 点")
from core.agent_chat import AgentChatService  # noqa: E402

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    svc = AgentChatService(root, root / "sessions.json", scanner=None)
    store = NotifyStore(root / "notify.json")
    svc.notify = store

    chat_id = svc.journal.begin(bot_id="b1")
    svc.journal.append(chat_id, "delta", {"type": "delta", "text": "第 3 镜写好了"})
    svc._note_unread(bot_id="b1", chat_id=chat_id, status="done", reason="")
    state = store.state()
    check("收尾记一条未读", state["total"] == 1, str(state))
    check("预览用的是正文",
          state["items"][0]["preview"] == "第 3 镜写好了", str(state["items"][0]))

    svc._note_unread(bot_id="b1", chat_id=chat_id, status="aborted", reason="被中断")
    check("用户自己掐的不算未读", store.state()["total"] == 1, str(store.state()))

    svc.journal.finish(chat_id, status="done")
    chat2 = svc.journal.begin(bot_id="b1")
    svc._note_unread(bot_id="b1", chat_id=chat2, status="failed", reason="CLI 退出码 1")
    check("失败也记（预览退回原因）",
          store.state()["items"][0]["preview"] == "CLI 退出码 1", str(store.state()))

print("群聊 bump")
from core.agent_groups import GroupChatService, GroupStore  # noqa: E402

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    bots = [{"id": "b1", "name": "配音", "enabled": True, "cliId": "claude"}]
    store = GroupStore(root / "groups.json")
    group = store.create("带货小组", ["b1"])
    svc = GroupChatService(chat=None, store=store, bots=lambda: bots)
    svc.notify = NotifyStore(root / "notify.json")
    svc.notify.bump(
        "group", group["id"], name="带货小组", preview="配音：" + "三段 wav 已落盘"
    )
    rows = svc.notify.state()["items"]
    check("群会话记一条", len(rows) == 1 and rows[0]["kind"] == "group", str(rows))
    check("预览带发言人", rows[0]["preview"] == "配音：三段 wav 已落盘", str(rows))

print()
print("全部通过" if FAILS == 0 else f"{FAILS} 项失败")
sys.exit(0 if FAILS == 0 else 1)
