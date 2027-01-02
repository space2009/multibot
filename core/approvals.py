# -*- coding: utf-8 -*-
"""人工确认卡片：任何 Bot 都能弹一张，等人点完再继续。

为什么不做成某一个业务的私事：闸门、发邮件、删东西、花钱，凡是「要人类点一下」
的活儿长相都一样。这里做成系统通道，业务方只注册一个 hook 承接副作用 ——
通用层不认识剧本，也不认识闸门。

等待策略跟 ``ask`` 一模一样（见 ``core/workers/runtime.py`` 的 ``_ASK_DEFAULT_SEC``）：
默认 600s、上限 1800s、同步阻塞交给线程池、等不到返回 timeout 不算失败。
唯一的区别在超时之后：``ask`` 的执行体是一次性 worker，没等到只能自己拍板；
这里超时**不许往下走** —— 收工等人，人点完由 ``_say`` 起下一轮。闸门要是超时就
自己放行，等于没有闸门。

一张卡一个文件（``<state>/approvals/<id>.json``）：并发安全，出事直接打开看。
等待器是进程内的 ``threading.Event``，不落盘 —— 后端只允许单实例，够用；
后端重启后等待器自然清空，那时点按一律走 ``_say``，行为仍然对。
"""

from __future__ import annotations

import json
import secrets
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

# 跟 ask 对齐：默认 600、上限 1800。别在这儿另立一套数值。
DEFAULT_WAIT = 600
MAX_WAIT = 1800

DEFAULT_ACTIONS: list[dict[str, Any]] = [
    {"id": "pass", "label": "通过", "style": "primary"},
    {"id": "reject", "label": "打回", "style": "ghost", "require_reason": True},
]


class ApprovalError(RuntimeError):
    """给前端和模型看的一句话错误。"""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def _now() -> str:
    # 到毫秒：同一秒里连弹两张卡时，界面按 created_at 倒序排才稳得住。
    return datetime.now().isoformat(timespec="milliseconds")


def _new_id() -> str:
    return f"ap-{datetime.now():%Y%m%d}-{secrets.token_hex(3)}"


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class ApprovalStore:
    """卡片台账 + 状态机 + hook 注册表 + 等待器。"""

    def __init__(self, state_dir: Path | str, *, chat: Any = None, bots: Any = None):
        self.root = Path(state_dir) / "approvals"
        self.root.mkdir(parents=True, exist_ok=True)
        self.chat = chat
        self.bots = bots
        self._hooks: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}
        self._waiters: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    # ---------- hook ----------

    def register_hook(self, name: str, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        """接入方在这里挂号。名字是白名单，外部传不进来别的。"""
        key = str(name or "").strip()
        if not key:
            raise ApprovalError("empty", "hook 名字不能为空")
        self._hooks[key] = fn

    @property
    def hooks(self) -> list[str]:
        return sorted(self._hooks)

    # ---------- 磁盘 ----------

    def _path(self, card_id: str) -> Path:
        safe = "".join(c for c in str(card_id) if c.isalnum() or c in "-_")
        return self.root / f"{safe}.json"

    def _save(self, row: Mapping[str, Any]) -> None:
        _write_json(self._path(str(row["id"])), dict(row))

    def get(self, card_id: str) -> dict[str, Any]:
        row = _read_json(self._path(card_id), None)
        if not isinstance(row, dict) or not row.get("id"):
            raise ApprovalError("not_found", f"没有这张卡：{card_id}")
        return row

    def list(
        self, *, bot_id: str = "", scope: str = "pending", limit: int = 40
    ) -> list[dict[str, Any]]:
        want = str(scope or "pending").strip()
        rows: list[dict[str, Any]] = []
        for path in self.root.glob("*.json"):
            row = _read_json(path, None)
            if not isinstance(row, dict) or not row.get("id"):
                continue
            if bot_id and str(row.get("bot_id") or "") != bot_id:
                continue
            if want == "pending" and str(row.get("state")) != "pending":
                continue
            rows.append(row)
        rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return rows[: max(1, int(limit))]

    # ---------- 建卡 ----------

    def _normalize_actions(self, actions: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i, raw in enumerate(actions or []):
            if not isinstance(raw, Mapping):
                continue
            aid = str(raw.get("id") or "").strip()
            label = str(raw.get("label") or aid).strip()
            if not aid:
                continue
            item: dict[str, Any] = {"id": aid, "label": label or aid}
            style = str(raw.get("style") or "").strip()
            item["style"] = style or ("primary" if i == 0 else "ghost")
            if raw.get("require_reason"):
                item["require_reason"] = True
            out.append(item)
        return out or [dict(a) for a in DEFAULT_ACTIONS]

    def create(
        self,
        *,
        bot_id: str,
        chat_id: str = "",
        title: str,
        detail: str = "",
        actions: Iterable[Mapping[str, Any]] | None = None,
        payload: Mapping[str, Any] | None = None,
        hook: str = "",
    ) -> dict[str, Any]:
        title = " ".join(str(title or "").split())
        if not title:
            raise ApprovalError("empty", "卡片要有标题：这件事要人确认什么")
        owner = str(bot_id or "").strip()
        if not owner:
            raise ApprovalError("no_bot", "认不出这张卡属于哪个 Bot")
        hook = str(hook or "").strip()
        if hook and hook not in self._hooks:
            have = "、".join(self.hooks) or "无"
            raise ApprovalError("no_hook", f"没注册这个 hook：{hook}（可用的：{have}）")
        card_id = _new_id()
        row: dict[str, Any] = {
            "id": card_id,
            "bot_id": owner,
            "chat_id": str(chat_id or ""),
            "title": title,
            "detail": str(detail or ""),
            "actions": self._normalize_actions(actions),
            "payload": dict(payload or {}),
            "hook": hook,
            "state": "pending",
            "created_at": _now(),
            "decided_at": None,
            "action": None,
            "reason": "",
            "notified": None,
        }
        self._save(row)
        return row

    # ---------- 等人点 ----------

    def await_decision(self, card_id: str, timeout: float = 0.0) -> dict[str, Any]:
        """原地等。等不到就把等待器摘掉，交给 decide 那条 ``_say`` 路。

        等待器是**这一步才登记**的，不是建卡就登记：只有真的有人挂在原地等，
        点按才该走「把结果交回去、不起新轮」。建卡就登记的话，一张发了就走的卡
        也会被误判成有人在等，点完既不回执也不叫醒。
        """
        limit = max(0.0, min(float(timeout or 0), float(MAX_WAIT)))
        ev = threading.Event()
        with self._lock:
            row = self.get(card_id)
            if str(row.get("state")) != "pending":
                return row  # 人已经点过了，别白等
            self._waiters[card_id] = ev
        try:
            if limit > 0:
                ev.wait(limit)
        finally:
            with self._lock:
                if self._waiters.get(card_id) is ev:
                    self._waiters.pop(card_id, None)
        return self.get(card_id)

    def _waiter(self, card_id: str) -> threading.Event | None:
        with self._lock:
            return self._waiters.get(card_id)

    # ---------- 点 ----------

    def decide(self, card_id: str, action: str, reason: str = "") -> dict[str, Any]:
        # 读卡、判重、落 decided、看有没有人在等 —— 这一段和 await_decision 的登记
        # 互斥，不然会撞上「刚登记完、人已经点了」那个缝。
        with self._lock:
            row = self.get(card_id)
            if str(row.get("state")) != "pending":
                raise ApprovalError(
                    "decided",
                    f"这张卡已经被点过了（{row.get('action')} {row.get('decided_at')}）",
                )
            action = str(action or "").strip()
            ids = [str(a.get("id")) for a in row.get("actions") or []]
            if action not in ids:
                raise ApprovalError(
                    "bad_action", f"没有这个动作：{action}（可选：{'、'.join(ids)}）"
                )
            reason = str(reason or "").strip()
            for a in row.get("actions") or []:
                if str(a.get("id")) == action and a.get("require_reason") and not reason:
                    raise ApprovalError("need_reason", f"「{a.get('label') or action}」要填一句理由")
            row["state"] = "decided"
            row["action"] = action
            row["reason"] = reason
            row["decided_at"] = _now()
            ev = self._waiters.get(card_id)
            if ev is not None:
                # 发起那一轮还挂在原地等：结果直接交回去，不起新轮。
                row["notified"] = "waiting"
            self._save(row)

        # 业务副作用：谁挂的 hook 谁来写。通用层不看也不改。
        hook = str(row.get("hook") or "")
        if hook and hook in self._hooks:
            try:
                res = self._hooks[hook](row) or {}
                row["hook_result"] = res if isinstance(res, dict) else {"raw": str(res)}
            except Exception as exc:  # noqa: BLE001 - hook 炸了也要把卡的状态落死
                row["hook_error"] = f"{type(exc).__name__}: {exc}"

        if ev is not None:
            with self._lock:
                self._save(row)
            ev.set()
            return row

        # 没人等了（超时收工，或后端重启过）：叫醒它，起下一轮。
        try:
            self._say(str(row.get("bot_id") or ""), _receipt(row))
            row["notified"] = "started"
        except Exception as exc:  # noqa: BLE001 - bot 正忙之类，原话回给人
            row["notified"] = f"failed: {exc}"
        with self._lock:
            self._save(row)
        return row

    def _say(self, bot_id: str, message: str) -> bool:
        if self.chat is None:
            raise ApprovalError("no_chat", "对话服务没装，叫不醒这个 Bot")
        bot = (self.bots.get(bot_id) if self.bots is not None else None) or {}
        cli_id = str(bot.get("cliId") or "")
        if not cli_id:
            raise ApprovalError("no_cli", f"{bot.get('name') or bot_id} 还没绑 CLI，叫不醒")
        self.chat.start(bot_id=bot_id, cli_id=cli_id, message=message, origin="approval")
        return True


def _receipt(row: Mapping[str, Any]) -> str:
    """回执句式写死，不做模板。"""
    action = str(row.get("action") or "")
    label = action
    for a in row.get("actions") or []:
        if str(a.get("id")) == action:
            label = str(a.get("label") or action)
            break
    text = f"〔确认〕{row.get('title')}：{label}"
    if row.get("reason"):
        text += f" · 理由：{row['reason']}"
    payload = row.get("payload")
    if payload:
        text += "\npayload: " + json.dumps(payload, ensure_ascii=False)
    return text


# ---------------------------------------------------------------- HTTP 面


def attach_approval_routes(app: Any, *, store: ApprovalStore) -> None:
    from fastapi import Header, HTTPException

    def _fail(exc: ApprovalError) -> HTTPException:
        status = {"not_found": 404, "decided": 409, "bad_action": 400}.get(exc.code, 400)
        return HTTPException(status_code=status, detail={"code": exc.code, "reason": str(exc)})

    @app.post("/ai/approvals", name="approvals.create")
    def approvals_create(
        payload: dict[str, Any] | None = None,
        x_worker_token: str = Header(default=""),
        x_worker_bot: str = Header(default=""),
        x_worker_chat: str = Header(default=""),
    ) -> dict[str, Any]:
        """建卡；带 wait 就顺便停在原地等人点。

        故意是同步 def：FastAPI 会把它扔进线程池，等人时不占事件循环
        （跟 workers_wait / workers_ask 一个道理）。

        归属只从 ``x-worker-bot`` 来，不接受 body 传 —— 否则谁都能冒充别人弹卡。
        """
        body = payload or {}
        if not x_worker_token:
            raise HTTPException(status_code=403, detail={"code": "no_token", "reason": "只认工具面"})
        owner = str(x_worker_bot or "").split("~")[0].strip()
        try:
            row = store.create(
                bot_id=owner,
                chat_id=str(x_worker_chat or ""),
                title=str(body.get("title") or ""),
                detail=str(body.get("detail") or ""),
                actions=body.get("actions") or [],
                payload=body.get("payload") or {},
                hook=str(body.get("hook") or ""),
            )
        except ApprovalError as exc:
            raise _fail(exc) from exc
        wait = body.get("wait")
        try:
            limit = float(wait if wait is not None else 0)
        except (TypeError, ValueError):
            limit = 0.0
        # 带了 wait 才在原地等：没带就是「发一张卡就往下走」，不占线程也不占等待器。
        if limit > 0:
            row = store.await_decision(str(row["id"]), limit)
        return {"ok": True, "card": row}

    @app.get("/ai/approvals", name="approvals.list")
    def approvals_list(botId: str = "", scope: str = "pending") -> dict[str, Any]:
        """界面轮询用。只列这个 Bot 自己的待决项。"""
        return {"ok": True, "cards": store.list(bot_id=botId, scope=scope)}

    @app.post("/ai/approvals/{card_id}/decide", name="approvals.decide")
    def approvals_decide(card_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        try:
            row = store.decide(card_id, str(body.get("action") or ""), str(body.get("reason") or ""))
        except ApprovalError as exc:
            raise _fail(exc) from exc
        return {"ok": True, "card": row}


__all__ = [
    "ApprovalStore",
    "ApprovalError",
    "attach_approval_routes",
    "DEFAULT_WAIT",
    "MAX_WAIT",
]
