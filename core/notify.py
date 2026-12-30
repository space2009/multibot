# -*- coding: utf-8 -*-
"""人这一侧的通知台账：谁的会话里，有一条"我没当场看到"的 bot 发言。

跟 ``messages.json`` 分得很清：那本是给 Bot 看的（谁欠谁一句话），这本是给人看的
（哪个会话有新东西、几条）。两本混在一起，就没法回答"这条是给人还是给 Bot"。

一条未读的一生：

    ``bump``   一轮私聊收尾 / 群里某个成员说完 → 这个会话 count+1，更新一句预览
    ``read``   前端点进那个会话、或者本来就正看着 → 清零
    ``state``  前端画红点、壳刷托盘与任务栏，都读它

三条硬边界：

1. **只记账，不判断"你在不在看"**：后端不知道窗口是否最小化，判断交给前端
   （它知道 ``document.hidden`` 和焦点）。后端一厢情愿地猜，只会出现"正看着还弹通知"。
2. **一个会话只有一行**：不去做消息级流水。红点要的是"这个会话有几条新的"，
   不是把每条发言都存一遍——那本流水账在 ``chat_journal`` 里，别抄第二份。
3. **文件写坏不许带崩对话**：所有调用方都包了 try/except，这里也只管自己这一亩地。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

__all__ = ["NotifyStore", "NOTIFY_PATH", "NOTIFY_READ_PATH", "attach_notify_routes"]

NOTIFY_PATH = "/ai/notify"
NOTIFY_READ_PATH = "/ai/notify/read"

_KINDS = ("bot", "group")
_KEEP_SESSIONS = 200
_PREVIEW_CHARS = 120


def _flat(text: Any, limit: int = _PREVIEW_CHARS) -> str:
    """预览只留一行、只留末尾：通知卡片上放不下第二行，前面那段也看不出来。"""
    body = " ".join(str(text or "").split())
    return body[-limit:]


class NotifyStore:
    """``state/notify.json`` 一本小账。线程安全（FastAPI 端点跑在线程池）。"""

    def __init__(self, path: Path, *, name_of: Callable[[str], str] | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": 1, "items": {}}
        # 会话名字的兜底来源：bump 时没传 name 就来这里要一次（Bot 改名后也能对上）。
        self._name_of = name_of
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
        if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
            self._data["items"] = dict(raw["items"])

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _name(self, kind: str, ident: str) -> str:
        if self._name_of is None or kind != "bot":
            return ""
        try:
            return str(self._name_of(ident) or "")
        except Exception:  # noqa: BLE001 - 名字取不到不值得让这条未读丢掉
            return ""

    # ---------- 写 ----------

    def bump(self, kind: str, ident: str, *, name: str = "", preview: str = "") -> dict[str, Any] | None:
        """这个会话多了一条新东西。返回落定后的那一行；参数不对就返回 None（调用方别抛）。"""
        kind = str(kind or "").strip()
        ident = str(ident or "").strip()
        if kind not in _KINDS or not ident:
            return None
        key = f"{kind}:{ident}"
        now = time.time()
        with self._lock:
            row = dict(self._data["items"].get(key) or {})
            row.update(
                {
                    "kind": kind,
                    "id": ident,
                    "name": str(name or "") or str(row.get("name") or "") or self._name(kind, ident),
                    "preview": _flat(preview),
                    "at": now,
                    "count": int(row.get("count") or 0) + 1,
                }
            )
            self._data["items"][key] = row
            self._trim()
            self._save()
            return dict(row)

    def read(self, ids: Iterable[str] | str | None) -> int:
        """把给定会话清零。``ids`` 传 ``None`` 就是全清。

        认两种写法：``"bot:bot-1a2b"`` 这种带前缀的键，和裸 id（前端手里本来
        就只有 bot id / group id，让它自己拼前缀等于把格式泄漏到前端）。
        """
        if ids is None:
            with self._lock:
                dropped = sum(int(row.get("count") or 0) for row in self._data["items"].values())
                if self._data["items"]:
                    self._data["items"] = {}
                    self._save()
            return dropped

        wanted = {str(raw or "").strip() for raw in ([ids] if isinstance(ids, str) else ids)}
        wanted.discard("")
        if not wanted:
            return 0
        dropped = 0
        with self._lock:
            for key in list(self._data["items"].keys()):
                row = self._data["items"].get(key) or {}
                if key not in wanted and str(row.get("id") or "") not in wanted:
                    continue
                dropped += int(row.get("count") or 0)
                self._data["items"].pop(key, None)
            if dropped:
                self._save()
        return dropped

    def drop(self, kind: str, ident: str, *, children: bool = False) -> int:
        """把一个会话名下的未读整段抹掉（删 Bot / 删群时用）。

        跟 ``read`` 的区别：``read`` 是"人看见了"，这里"会话本身没了"——没人再来点它，
        留着只会让总数里永远挂一个找不到归属的数字。

        ``children`` 连子会话一起抹：Bot 派 worker 时用的是 ``<botId>~<workerId>``
        合成 id，父 Bot 删了，这几条也永远点不到。
        """
        kind = str(kind or "").strip()
        ident = str(ident or "").strip()
        if kind not in _KINDS or not ident:
            return 0
        dropped = 0
        with self._lock:
            for key in list(self._data["items"].keys()):
                row = self._data["items"].get(key)
                row = row if isinstance(row, dict) else {}
                if str(row.get("kind") or "") != kind:
                    continue
                row_id = str(row.get("id") or "")
                if row_id != ident and not (children and row_id.startswith(f"{ident}~")):
                    continue
                dropped += int(row.get("count") or 0)
                self._data["items"].pop(key, None)
            if dropped:
                self._save()
        return dropped

    def drop_bot(self, bot_id: str) -> int:
        """删 Bot 时连带它派出去的 worker 那几条一起抹。"""
        return self.drop("bot", bot_id, children=True)

    def drop_group(self, group_id: str) -> int:
        return self.drop("group", group_id)

    def _trim(self) -> None:
        rows = self._data["items"]
        if len(rows) <= _KEEP_SESSIONS:
            return
        ordered = sorted(rows.items(), key=lambda kv: float((kv[1] or {}).get("at") or 0))
        for key, _row in ordered[: len(rows) - _KEEP_SESSIONS]:
            rows.pop(key, None)

    # ---------- 读 ----------

    def state(self) -> dict[str, Any]:
        with self._lock:
            items = [dict(row) for row in self._data["items"].values() if isinstance(row, dict)]
        items.sort(key=lambda row: float(row.get("at") or 0), reverse=True)
        total = sum(int(row.get("count") or 0) for row in items)
        return {"total": total, "items": items}


# ---------- HTTP 面 ----------


def attach_notify_routes(app: Any, *, notify: NotifyStore) -> None:
    @app.get(NOTIFY_PATH, name="notify.state")
    def notify_state() -> dict[str, Any]:
        return notify.state()

    @app.post(NOTIFY_READ_PATH, name="notify.read")
    def notify_read(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload if isinstance(payload, dict) else {}
        ids = body.get("ids")
        notify.read(ids)
        return notify.state()
