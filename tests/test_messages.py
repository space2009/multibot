# -*- coding: utf-8 -*-
"""bot 间消息台账自测：消息、回信、防环、收件箱渲染、HTTP 面。

跑法（**别用 pytest**，这个测试是带 sys.exit 的脚本）：
    py -3.12 tests/test_messages.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.messages import MessageError, MessageStore  # noqa: E402

FAILS = 0
BOTS = [
    {"id": "b1", "name": "架构师", "enabled": True, "cliId": "claude"},
    {"id": "b2", "name": "质检", "enabled": True, "cliId": "codex"},
]


def check(title: str, ok: bool, detail: str = "") -> None:
    global FAILS
    if not ok:
        FAILS += 1
    print(("  ok  " if ok else " FAIL ") + title + (f"  [{detail}]" if detail and not ok else ""))


print("台账")
with tempfile.TemporaryDirectory() as tmp:
    store = MessageStore(Path(tmp) / "messages.json")
    m1 = store.add(from_bot="b1", from_name="架构师", to_bot="b2", type="handoff",
                   subject="审一下", body="这段代码你看下")
    check("交接落台账", store.count() == 1 and m1["type"] == "handoff")
    check("收件人有未读", store.count_unread("b2") == 1)
    check("发件人自己没有未读", store.count_unread("b1") == 0)
    taken = store.take_unread("b2")
    check("取走未读并标已读", len(taken) == 1 and store.count_unread("b2") == 0
          and store.take_unread("b2") == [])

    r1 = store.add(from_bot="b2", from_name="质检", to_bot="b1", type="reply",
                   body="我看过了，没问题", thread_id=m1["thread_id"], reply_to=m1["id"])
    check("回信落在同一条线", r1["thread_id"] == m1["thread_id"] and r1["hop"] == 1)
    check("回信挂住原消息", r1["reply_to"] == m1["id"])
    check("线程按时间排", [m["id"] for m in store.thread(m1["thread_id"])] == [m1["id"], r1["id"]])

    # 防环：同一条线里再开 handoff 要被拦住
    try:
        store.add(from_bot="b1", from_name="架构师", to_bot="b2", type="handoff",
                  body="再交一件", thread_id=m1["thread_id"])
        check("同线重复交接被拦", False)
    except MessageError as exc:
        check("同线重复交接被拦", exc.code == "handoff_loop", exc.code)

    # 新开一条线是允许的
    m2 = store.add(from_bot="b1", from_name="架构师", to_bot="b2", type="handoff", body="另一件事")
    check("新线可以交接", m2["thread_id"] != m1["thread_id"] and m2["hop"] == 0)

    try:
        store.add(from_bot="b1", from_name="x", to_bot="b1", body="自言自语")
        check("不能发给自己", False)
    except MessageError as exc:
        check("不能发给自己", exc.code == "self")

    try:
        store.add(from_bot="b1", from_name="x", to_bot="b2", type="乱写", body="x")
        check("type 只认四种", False)
    except MessageError as exc:
        check("type 只认四种", exc.code == "type")

    # 收件箱渲染：要带 from 名字、正文、可执行的回复命令
    text = store.inbox_text("b2")
    check("收件箱有来源与正文", "架构师" in text and "另一件事" in text, text[:200])
    check("收件箱带回复命令", f'multibot reply --msg "{m2["id"]}"' in text, text[:300])
    check("取过一次就不再给", store.inbox_text("b2") == "")

    # 抽掉没送出去的那条
    check("撤回一条", store.discard(m2["id"]) is True and store.get(m2["id"]) is None)

    # 坏文件自愈
    (Path(tmp) / "messages.json").write_text("{broken", encoding="utf-8")
    again = MessageStore(Path(tmp) / "messages.json")
    check("坏台账自愈成空", again.count() == 0)


print("HTTP 面")
try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    with tempfile.TemporaryDirectory() as tmp:
        from core.messages import attach_message_routes

        store = MessageStore(Path(tmp) / "messages.json")
        app = FastAPI()
        attach_message_routes(app, store=store, bots=lambda: BOTS, token="tok")
        client = TestClient(app)
        head = {"X-Worker-Token": "tok"}

        r = client.post("/ai/messages/send", json={"fromBotId": "b1", "toBotId": "b2", "body": "x"})
        check("没 token 打不进来", r.status_code == 403, str(r.status_code))

        r = client.post(
            "/ai/messages/send",
            json={"fromBotId": "b1", "toBotId": "质检", "type": "handoff", "body": "按名字发"},
            headers=head,
        )
        check("收件人可以写名字", r.status_code == 200 and r.json()["message"]["to_bot"] == "b2",
              r.text[:200])
        msg_id = r.json()["message"]["id"]

        r = client.post(
            "/ai/messages/send",
            json={"fromBotId": "b1", "toBotId": "查无此人", "body": "x"},
            headers=head,
        )
        check("认不出的 bot 给 404", r.status_code == 404, str(r.status_code))

        r = client.post(
            f"/ai/messages/{msg_id}/reply",
            json={"fromBotId": "b2", "body": "收到，开始看"},
            headers=head,
        )
        check("回信 200", r.status_code == 200 and r.json()["message"]["type"] == "reply",
              r.text[:200])

        r = client.get("/ai/messages/inbox?botId=b1", headers=head)
        rows = r.json().get("messages") or []
        check("未读查得到", r.status_code == 200 and len(rows) == 1 and rows[0]["from_bot"] == "b2",
              r.text[:200])

        r = client.post("/ai/messages/m-nothing/reply", json={"fromBotId": "b1", "body": "x"},
                        headers=head)
        check("回不存在的消息给 404", r.status_code == 404, str(r.status_code))
except ImportError as exc:  # pragma: no cover
    print(" FAIL  httpx 没装，HTTP 面跳过：", exc)
    FAILS += 1

print("注入点")
from core.agent_chat import AgentChatService  # noqa: E402

# AgentChatService 会开 sqlite 日志，进程内句柄不释放；Windows 上删目录会拦，
# 这里是测试收尾，不是产品行为，直接把清理错误吞掉。
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    svc = AgentChatService(root, root / "sessions.json", scanner=None)
    store = MessageStore(root / "messages.json")
    svc.messages = store
    svc.inbox_provider = store.inbox_text
    store.add(from_bot="b2", from_name="质检", to_bot="b1", type="reply", body="我改了一个文件")

    prompt = svc._build_prompt("b1", "你说呢")
    check("回合边界注入未读", "我改了一个文件" in prompt, prompt[:400])
    check("注入里带回复方式", "multibot reply" in prompt)
    check("只注入一次", "我改了一个文件" not in svc._build_prompt("b1", "再说一次"))
    check("worker 回合不注入 bot 消息",
          "我改了一个文件" not in svc._build_prompt("b1", "干活", persona="你是 worker"))


print()
print("全部通过" if FAILS == 0 else f"{FAILS} 项失败")
sys.exit(0 if FAILS == 0 else 1)