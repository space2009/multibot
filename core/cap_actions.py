# -*- coding: utf-8 -*-
"""对话回合里 bot 提出的能力动作落到任务体系。

能力就是装在 Bot 家目录里的 skill，跑起来归 Bot 自己；宿主只负责把
``cap.run`` 建成任务卡，交给 scheduler 派给这只 Bot 的 CLI。
"""

from __future__ import annotations

from typing import Any, Mapping

from .tasks.events import key_task_created


class CapActionSink:
    """能力动作出口。动作名在 ``ACTIONS`` 里声明，供组合出口识别。"""

    ACTIONS = ("cap.run",)

    def __init__(
        self,
        *,
        store: Any,
        task_store: Any = None,
        events: Any = None,
        bots: Any = None,
        scheduler: Any = None,
    ) -> None:
        self.store = store
        self.task_store = task_store
        self.events = events
        self.bots = bots
        self.scheduler = scheduler

    def __call__(self, *, bot_id: str, action: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        name = str(action or "").strip()
        body = dict(payload or {})
        if name == "cap.run":
            return self._run(bot_id, body)
        return {"ok": False, "reason": f"未知能力动作：{name}"}

    # ------------------------------------------------------------------ 派任务
    def _run(self, bot_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        cap_id = str(body.get("capId") or body.get("cap") or "").strip()
        if not cap_id:
            return {"ok": False, "reason": "缺少能力 id"}
        if self.store.manifest(cap_id) is None:
            return {"ok": False, "reason": f"没有这个能力：{cap_id}"}
        if self.task_store is None:
            return {"ok": False, "reason": "任务体系未就绪"}
        bot = self.bots.get(bot_id) if self.bots else None
        if bot is None:
            return {"ok": False, "reason": "找不到这个 Bot"}

        inp = str(body.get("input") or "").strip()
        title = f"执行能力 {cap_id}"
        goal = f"用能力 {cap_id} 处理：{inp or '见参数'}"
        try:
            row = self.task_store.create_task(
                bot_id=str(bot["id"]),
                bot_name=str(bot.get("name") or ""),
                title=title,
                goal=goal,
                created_by="bot",
                payload={"capId": cap_id, "input": inp},
            )
        except Exception as exc:  # noqa: BLE001 - 提议失败回给对话
            return {"ok": False, "reason": str(exc)}

        if self.events is not None:
            self.events.produce(
                "task.created",
                key=key_task_created(str(row["id"])),
                task_id=str(row["id"]),
            )
        if self.scheduler is not None:
            self.scheduler.kick(str(row["id"]))
        return {
            "ok": True,
            "request": {"taskId": row["id"], "bot": bot.get("name"), "title": title},
        }


class CombinedActionSink:
    """按动作名分发给第一个声明了该动作的出口；都不认就回未知动作。"""

    def __init__(self, *sinks: Any) -> None:
        self._sinks = sinks

    def __call__(self, *, bot_id: str, action: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        for sink in self._sinks:
            if action in getattr(sink, "ACTIONS", ()):
                return sink(bot_id=bot_id, action=action, payload=payload)
        return {"ok": False, "reason": f"未知动作：{action}"}
