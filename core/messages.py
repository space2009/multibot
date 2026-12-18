# -*- coding: utf-8 -*-
"""bot 之间的回信地址：消息、回信、回执。

跟 ``sessions.json`` 分开存：会话历史是给模型看的话，消息是给调度看的台账。
混在一起以后就没法回答"这条回执对应哪一次交接"。

一条消息的一生：
    ``handoff``  A @ B 交接，落一条 → B 那一轮的 prompt 里带着 ``msg_id``
    ``reply``    B 回 A：已接手 / 改了范围 / 做完了。每条都进 A 的未读
    ``status``   B 顺口报一句，不期待回复

两条硬边界：
1. **防环**：一条线程里已经来回过一次（``hop >= 1``）就只能在原线程里 reply，
   不能再开 ``handoff``。否则两个 bot 会互相把活推来推去。
2. **只落台账，不自己叫醒**：叫醒由后端轮询做（``unread`` 有货且那个 bot 闲着），
   这样"正在跑就不打断"这条口径跟 worker 回报是同一套。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import Header, HTTPException

__all__ = ["MessageStore", "MESSAGES_PATH", "attach_message_routes"]

MESSAGES_PATH = "/ai/messages"

_TYPES = ("handoff", "reply", "question", "status")
_KEEP_MESSAGES = 2000
_BODY_CHARS = 1500

_TYPE_LABEL = {
    "handoff": "把一件事交给你",
    "reply": "回你的话",
    "question": "问你一件事",
    "status": "顺口报了一句",
}


class MessageError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class MessageStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": 1, "messages": []}
        self._load()

    # ---------- 底座 ----------

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            try:
                self.path.replace(self.path.with_suffix(".broken"))
            except OSError:
                pass
            return
        if isinstance(raw, dict):
            self._data["messages"] = list(raw.get("messages") or [])

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---------- 读写 ----------

    def add(
        self,
        *,
        from_bot: str,
        from_name: str,
        to_bot: str,
        type: str = "handoff",
        subject: str = "",
        body: str = "",
        thread_id: str = "",
        reply_to: str = "",
    ) -> dict[str, Any]:
        kind = str(type or "handoff").strip()
        if kind not in _TYPES:
            raise MessageError("type", f"type 只能是 {'/'.join(_TYPES)}")
        if not from_bot or not to_bot:
            raise MessageError("empty", "谁发给谁？from_bot / to_bot 都要有")
        if from_bot == to_bot:
            raise MessageError("self", "不能发给自己")
        with self._lock:
            tid = str(thread_id or "").strip()
            if not tid:
                tid = f"t-{uuid.uuid4().hex[:8]}"
            hop = len([m for m in self._data["messages"] if str(m.get("thread_id")) == tid])
            if kind == "handoff" and str(thread_id or "").strip() and hop >= 1:
                raise MessageError(
                    "handoff_loop",
                    "这条线里已经交接过一次了：除非对方明确要你接手，否则用 multibot reply 回它，别再开新交接。",
                )
            row = {
                "id": f"m-{uuid.uuid4().hex[:8]}",
                "thread_id": tid,
                "from_bot": from_bot,
                "from_name": str(from_name or from_bot)[:40],
                "to_bot": to_bot,
                "type": kind,
                "subject": str(subject or "")[:200],
                "body": str(body or "")[:12000],
                "reply_to": str(reply_to or ""),
                "hop": hop,
                "created_at": time.time(),
                "read_at": 0.0,
            }
            self._data["messages"].append(row)
            self._trim()
            self._save()
            return dict(row)

    def get(self, msg_id: str) -> dict[str, Any] | None:
        with self._lock:
            for row in self._data["messages"]:
                if str(row.get("id")) == str(msg_id or ""):
                    return dict(row)
        return None

    def count(self, *, bot_id: str = "") -> int:
        with self._lock:
            if not bot_id:
                return len(self._data["messages"])
            return len([r for r in self._data["messages"] if str(r.get("to_bot")) == bot_id])

    def thread(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(r) for r in self._data["messages"] if str(r.get("thread_id")) == str(thread_id)
            ]
        rows.sort(key=lambda r: float(r.get("created_at") or 0))
        return rows

    def unread(self, bot_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(r)
                for r in self._data["messages"]
                if str(r.get("to_bot")) == bot_id and not r.get("read_at")
            ]
        rows.sort(key=lambda r: float(r.get("created_at") or 0))
        return rows

    def count_unread(self, bot_id: str) -> int:
        return len(self.unread(bot_id))

    def take_unread(self, bot_id: str) -> list[dict[str, Any]]:
        """取走未读并标已读。跟 worker 的 notice 一个口径：注入一次就算送到了。"""
        now = time.time()
        with self._lock:
            picked = [
                dict(r)
                for r in self._data["messages"]
                if str(r.get("to_bot")) == bot_id and not r.get("read_at")
            ]
            if picked:
                for r in self._data["messages"]:
                    if str(r.get("to_bot")) == bot_id and not r.get("read_at"):
                        r["read_at"] = now
                self._save()
        picked.sort(key=lambda r: float(r.get("created_at") or 0))
        return picked

    def mark_read(self, msg_id: str) -> None:
        with self._lock:
            for r in self._data["messages"]:
                if str(r.get("id")) == str(msg_id):
                    if not r.get("read_at"):
                        r["read_at"] = time.time()
                        self._save()
                    return

    def discard(self, msg_id: str) -> bool:
        """把一条没送出去的消息抽掉（对方根本没起那一轮，留着就是脏数据）。"""
        with self._lock:
            before = len(self._data["messages"])
            self._data["messages"] = [
                r for r in self._data["messages"] if str(r.get("id")) != str(msg_id)
            ]
            if len(self._data["messages"]) != before:
                self._save()
                return True
        return False

    def _trim(self) -> None:
        rows = self._data["messages"]
        if len(rows) <= _KEEP_MESSAGES:
            return
        self._data["messages"] = rows[len(rows) - _KEEP_MESSAGES:]

    # ---------- 交给模型看的那一段 ----------

    def inbox_text(self, bot_id: str) -> str:
        """把未读拼成一段 prompt 用的文本，并标已读。"""
        rows = self.take_unread(bot_id)
        if not rows:
            return ""
        lines = ["[别的 bot 给你留了话 · 先处理这个，再说别的]"]
        for row in rows:
            who = str(row.get("from_name") or row.get("from_bot") or "")
            label = _TYPE_LABEL.get(str(row.get("type") or ""), "发来一条消息")
            head = f"- {who} {label}（msg={row.get('id')}，线={row.get('thread_id')}）"
            subject = " ".join(str(row.get("subject") or "").split())
            if subject:
                head += f"：{subject}"
            lines.append(head)
            body = str(row.get("body") or "").strip()
            if body:
                body = body[:_BODY_CHARS] + ("…（已截断，全文用 multibot inbox 看不到，问它要）"
                                            if len(body) > _BODY_CHARS else "")
                lines.append("  " + body.replace("\n", "\n  "))
            lines.append(
                f"  回它：multibot reply --msg \"{row.get('id')}\" --body \"...\""
                f"；要它接着干就用 multibot send --to \"{row.get('from_bot')}\" --type handoff "
                f"--thread \"{row.get('thread_id')}\" --body \"...\""
            )
        return "\n".join(lines)


# ---------- HTTP 面（MCP 子进程专用） ----------


def attach_message_routes(app: Any, *, store: MessageStore, bots: Any, token: str) -> None:
    def _guard(value: str) -> None:
        if not token or value != token:
            raise HTTPException(status_code=403, detail="token 不对")

    def _fail(exc: MessageError) -> HTTPException:
        status = {"not_found": 404, "handoff_loop": 409, "self": 400, "empty": 400, "type": 400}.get(
            exc.code, 400
        )
        return HTTPException(status_code=status, detail={"code": exc.code, "reason": str(exc)})

    def _known(bot_id: str) -> dict[str, Any]:
        """按 id 认 bot。调用方（MCP）传的是环境里的 bot id，必须精确。"""
        for row in bots() or []:
            if str(row.get("id") or "") == str(bot_id or ""):
                return row
        raise HTTPException(
            status_code=404, detail={"code": "unknown_bot", "reason": f"没有这个 bot：{bot_id}"}
        )

    def _resolve(ref: str) -> dict[str, Any]:
        """收件人可以写 id，也可以写名字（模型更常写名字）。"""
        value = str(ref or "").strip()
        if not value:
            raise HTTPException(status_code=400, detail={"code": "empty", "reason": "发给谁？"})
        rows = [r for r in (bots() or []) if isinstance(r, dict)]
        for row in rows:
            if str(row.get("id") or "") == value:
                return row
        for row in rows:
            if str(row.get("name") or "").strip() == value:
                return row
        raise HTTPException(
            status_code=404,
            detail={"code": "unknown_bot", "reason": f"没有叫「{value}」的 bot"},
        )

    @app.post(f"{MESSAGES_PATH}/send", name="messages.send")
    def messages_send(
        payload: dict[str, Any], x_worker_token: str = Header(default="")
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        to_ref = str(payload.get("toBotId") or "").strip()
        from_bot = str(payload.get("fromBotId") or "").strip()
        if not to_ref or not from_bot:
            raise HTTPException(
                status_code=400, detail={"code": "empty", "reason": "谁发给谁？fromBotId / toBotId 都要有"}
            )
        target = _resolve(to_ref)
        _known(from_bot)
        try:
            row = store.add(
                from_bot=from_bot,
                from_name=str(payload.get("fromName") or "") or str(_known(from_bot).get("name") or ""),
                to_bot=str(target.get("id") or ""),
                type=str(payload.get("type") or "handoff"),
                subject=str(payload.get("subject") or ""),
                body=str(payload.get("body") or ""),
                thread_id=str(payload.get("threadId") or ""),
            )
        except MessageError as exc:
            raise _fail(exc) from exc
        return {"ok": True, "message": row, "to": str(target.get("name") or to_bot)}

    @app.post(f"{MESSAGES_PATH}/{{msg_id}}/reply", name="messages.reply")
    def messages_reply(
        msg_id: str, payload: dict[str, Any], x_worker_token: str = Header(default="")
    ) -> dict[str, Any]:
        _guard(x_worker_token)
        origin = store.get(msg_id)
        if origin is None:
            raise HTTPException(
                status_code=404, detail={"code": "not_found", "reason": f"没有这条消息：{msg_id}"}
            )
        from_bot = str(payload.get("fromBotId") or "").strip() or str(origin.get("to_bot") or "")
        to_bot = str(origin.get("from_bot") or "")
        if not from_bot or not to_bot:
            raise HTTPException(status_code=400, detail={"code": "empty", "reason": "这条消息没有收发人"})
        if from_bot == to_bot:
            raise HTTPException(status_code=400, detail={"code": "self", "reason": "不能回给自己"})
        try:
            row = store.add(
                from_bot=from_bot,
                from_name=str(payload.get("fromName") or "")
                or str(_known(from_bot).get("name") or ""),
                to_bot=to_bot,
                type="reply",
                subject=str(payload.get("subject") or ""),
                body=str(payload.get("body") or ""),
                thread_id=str(origin.get("thread_id") or ""),
                reply_to=msg_id,
            )
        except MessageError as exc:
            raise _fail(exc) from exc
        return {"ok": True, "message": row}

    @app.get(f"{MESSAGES_PATH}/inbox", name="messages.inbox")
    def messages_inbox(botId: str = "", x_worker_token: str = Header(default="")) -> dict[str, Any]:
        _guard(x_worker_token)
        if not botId:
            raise HTTPException(status_code=400, detail={"code": "empty", "reason": "要给哪个 bot 看？"})
        return {"ok": True, "messages": store.unread(botId)}

    @app.get(f"{MESSAGES_PATH}/thread", name="messages.thread")
    def messages_thread(threadId: str = "", x_worker_token: str = Header(default="")) -> dict[str, Any]:
        _guard(x_worker_token)
        if not threadId:
            raise HTTPException(status_code=400, detail={"code": "empty", "reason": "哪条线？"})
        return {"ok": True, "messages": store.thread(threadId)}