# -*- coding: utf-8 -*-
"""人工确认卡片自测：建卡、白名单 hook、等人、超时、回执、HTTP 面。

跑法（**别用 pytest**，这个测试是带 sys.exit 的脚本）：
    py -3.12 tests/test_approvals.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.approvals import (  # noqa: E402
    DEFAULT_WAIT,
    MAX_WAIT,
    ApprovalError,
    ApprovalStore,
    attach_approval_routes,
)

FAILS = 0


def check(title: str, ok: bool, detail: str = "") -> None:
    global FAILS
    if not ok:
        FAILS += 1
    print(("  ok  " if ok else " FAIL ") + title + (f"  [{detail}]" if detail and not ok else ""))


def boom(card):
    raise RuntimeError("hook 炸了")


def main() -> None:
    print("数值跟 ask 对齐")
    check("默认 600", DEFAULT_WAIT == 600, str(DEFAULT_WAIT))
    check("上限 1800", MAX_WAIT == 1800, str(MAX_WAIT))

    tmp = Path(tempfile.mkdtemp(prefix="mb-approval-"))
    state = tmp / "state"
    calls: list[dict] = []

    class FakeChat:
        def __init__(self):
            self.said: list[str] = []
            self.fail = False

        def start(self, **kw):
            if self.fail:
                raise ApprovalError("busy", "这个 Bot 正在跑上一轮")
            self.said.append(kw)

    chat = FakeChat()
    bots = {"b1": {"name": "编导", "cliId": "claude"}, "b2": {"name": "闲人"}}
    store = ApprovalStore(state, chat=chat, bots=bots)
    store.register_hook("studio", lambda card: calls.append(card) or {"wrote": card["payload"].get("dir")})

    print("建卡")
    card = store.create(
        bot_id="b1",
        chat_id="c1",
        title="  锁剧本  ",
        detail="5 场",
        payload={"gate": "G0", "dir": "D:/x/ep01"},
        hook="studio",
    )
    check("标题去空白", card["title"] == "锁剧本", card["title"])
    check("默认两个动作", [a["id"] for a in card["actions"]] == ["pass", "reject"], str(card["actions"]))
    check("打回要理由", card["actions"][1].get("require_reason") is True, str(card["actions"]))
    check("首个动作实心", card["actions"][0]["style"] == "primary", str(card["actions"]))
    check("一开始 pending", card["state"] == "pending", card["state"])
    path = state / "approvals" / f"{card['id']}.json"
    check("一卡一文件", path.exists(), str(path))
    check("文件里读得到", json.loads(path.read_text("utf-8"))["id"] == card["id"])

    print("建卡的坏输入")
    for kwargs, code in (
        (dict(bot_id="b1", title="   "), "empty"),
        (dict(bot_id="", title="x"), "no_bot"),
        (dict(bot_id="b1", title="x", hook="nope"), "no_hook"),
    ):
        try:
            store.create(**kwargs)
            check(f"{code} 该报错", False, "没报")
        except ApprovalError as exc:
            check(f"{code} 报得对", exc.code == code, exc.code)

    print("列表")
    time.sleep(0.02)
    store.create(bot_id="b2", title="要不要发这封")
    pend = store.list(bot_id="b1")
    check("只列自己的", [c["title"] for c in pend] == ["锁剧本"], str([c["title"] for c in pend]))
    check("别人的也查得到", len(store.list(bot_id="b2")) == 1)
    check("scope=all 全量", len(store.list(scope="all")) == 2, str(len(store.list(scope="all"))))
    check("按时间倒序", store.list(scope="all")[0]["title"] == "要不要发这封")

    print("点之前的拦截")
    try:
        store.decide(card["id"], "nope")
        check("未知动作该报错", False)
    except ApprovalError as exc:
        check("未知动作报 bad_action", exc.code == "bad_action", exc.code)
    try:
        store.decide(card["id"], "reject")
        check("打回不给理由该报错", False)
    except ApprovalError as exc:
        check("理由必填报 need_reason", exc.code == "need_reason", exc.code)
    check("报错不改状态", store.get(card["id"])["state"] == "pending")

    print("没人等的时候点：叫醒它起下一轮")
    row = store.decide(card["id"], "pass")
    check("状态 decided", row["state"] == "decided", row["state"])
    check("记下动作与时间", row["action"] == "pass" and bool(row["decided_at"]), str(row["action"]))
    check("hook 被调到", len(calls) == 1, str(len(calls)))
    check("hook 结果落盘", row.get("hook_result", {}).get("wrote") == "D:/x/ep01", str(row.get("hook_result")))
    check("叫醒起了下一轮", row["notified"] == "started", str(row["notified"]))
    check("回执带动作和 payload", "〔确认〕锁剧本：通过" in chat.said[-1]["message"] and "payload:" in chat.said[-1]["message"], chat.said[-1]["message"])
    check("回执走同一个 Bot 和 CLI", chat.said[-1]["bot_id"] == "b1" and chat.said[-1]["cli_id"] == "claude", str(chat.said[-1]))

    try:
        store.decide(card["id"], "pass")
        check("重复点该报错", False)
    except ApprovalError as exc:
        check("重复点报 decided", exc.code == "decided", exc.code)

    print("hooks 白名单是列表不是开关")
    check("注册表有 studio", store.hooks == ["studio"], str(store.hooks))

    print("hook 炸了也要把状态落死")
    store.register_hook("boom", boom)
    c2 = store.create(bot_id="b1", title="会炸的", hook="boom")
    r2 = store.decide(c2["id"], "pass")
    check("仍是 decided", r2["state"] == "decided", r2["state"])
    check("错误留在卡上", "RuntimeError" in str(r2.get("hook_error")), str(r2.get("hook_error")))

    print("叫不醒的时候如实回报")
    c3 = store.create(bot_id="b2", title="没绑 CLI")
    r3 = store.decide(c3["id"], "pass")
    check("notified 记 failed", str(r3["notified"]).startswith("failed:"), str(r3["notified"]))
    check("原因说人话", "还没绑 CLI" in str(r3["notified"]), str(r3["notified"]))

    print("有人在等：点完直接交回结果，不起新轮")
    c4 = store.create(bot_id="b1", title="等着的")
    before = len(chat.said)
    got: dict = {}

    def waiter() -> None:
        got["row"] = store.await_decision(c4["id"], 5)

    th = threading.Thread(target=waiter, daemon=True)
    th.start()
    time.sleep(0.3)
    r4 = store.decide(c4["id"], "pass")
    th.join(3)
    check("等待方拿到了结果", got.get("row", {}).get("state") == "decided", str(got.get("row")))
    check("等待方看到动作", got.get("row", {}).get("action") == "pass", str(got.get("row")))
    check("notified=waiting", r4["notified"] == "waiting", str(r4["notified"]))
    check("没另起一轮", len(chat.said) == before, str(len(chat.said) - before))

    print("等不到：收工，卡留在 pending")
    c5 = store.create(bot_id="b1", title="没人来")
    t0 = time.time()
    r5 = store.await_decision(c5["id"], 0.4)
    spent = time.time() - t0
    check("真等满了", 0.35 <= spent < 2, f"{spent:.2f}s")
    check("没过期就成了别人的事", r5["state"] == "pending", r5["state"])

    print("超时之后人再点：走叫醒那条路")
    r5b = store.decide(c5["id"], "reject", "剧情太平")
    check("notified=started 不是 waiting", r5b["notified"] == "started", str(r5b["notified"]))
    check("理由落盘", r5b["reason"] == "剧情太平", r5b["reason"])

    print("发完就走的卡（wait=0）不会被当成有人在等")
    c6 = store.create(bot_id="b1", title="wait 0")
    r6 = store.decide(c6["id"], "pass")
    check("走的是叫醒那条路", r6["notified"] == "started", str(r6["notified"]))

    print("HTTP 面")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    attach_approval_routes(app, store=store)
    client = TestClient(app)

    resp = client.post("/ai/approvals", json={"title": "不给 token"})
    check("没 token 403", resp.status_code == 403, str(resp.status_code))
    check("错误码 no_token", resp.json()["detail"]["code"] == "no_token", resp.text)

    resp = client.post(
        "/ai/approvals",
        json={"title": "锁剧本", "detail": "S1-S5", "payload": {"gate": "G0"}, "hook": "studio"},
        headers={"x-worker-token": "t", "x-worker-bot": "b1~chat-9", "x-worker-chat": "chat-1"},
    )
    check("建卡 200", resp.status_code == 200, resp.text)
    body = resp.json()["card"]
    check("归属从 header 来", body["bot_id"] == "b1", body["bot_id"])
    check("~ 后面不算 bot", "~" not in body["bot_id"], body["bot_id"])
    check("chat 从 header 来", body["chat_id"] == "chat-1", body["chat_id"])
    check("不传 wait 就立刻回", body["state"] == "pending", body["state"])

    resp = client.get("/ai/approvals", params={"botId": "b1"})
    check("列表 200", resp.status_code == 200 and resp.json()["cards"], resp.text)

    resp = client.post(f"/ai/approvals/{body['id']}/decide", json={"action": "nope"})
    check("坏动作 400", resp.status_code == 400, str(resp.status_code))
    resp = client.post(f"/ai/approvals/{body['id']}/decide", json={"action": "reject"})
    check("缺理由 400", resp.status_code == 400, str(resp.status_code))
    check("缺理由给 need_reason", resp.json()["detail"]["code"] == "need_reason", resp.text)
    resp = client.post(f"/ai/approvals/{body['id']}/decide", json={"action": "reject", "reason": "太平"})
    check("带理由 200", resp.status_code == 200, resp.text)
    check("理由进了卡", resp.json()["card"]["reason"] == "太平", resp.text)
    resp = client.post(f"/ai/approvals/{body['id']}/decide", json={"action": "pass"})
    check("重复点 409", resp.status_code == 409, str(resp.status_code))

    resp = client.post("/ai/approvals/missing/decide", json={"action": "pass"})
    check("没有这张卡 404", resp.status_code == 404, str(resp.status_code))

    print()
    print("FAILS =", FAILS)
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
