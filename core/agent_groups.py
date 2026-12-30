# -*- coding: utf-8 -*-
"""Bot 群聊：一个群 = 几个 Bot + 一段共用的对话。

规则只有三条，别的都不要：

1. 谁说话：消息里 @ 了谁就谁答（可以 @ 多个）；没 @ 就全体按成员顺序答。
2. 谁看得见：每个成员拿到的是这段群对话（带发言人名字），不是它私聊的历史。
3. 群里的发言不进任何 Bot 的私聊历史（record=False）——群是群，私聊是私聊。

一段群对话的跑法（顺序执行，不是并发）：

    主人 → A 看到群上下文答一轮 → B 看到「主人 + A 刚说的」再答一轮 → …

顺序跑才叫群聊：后说的那个能接上前面的话。
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Mapping

from .agent_chat import BotBusy
from .handoff import find_targets

logger = logging.getLogger(__name__)

GROUPS_PATH = "/ai/groups"
CREATE_PATH = "/ai/groups/create"
UPDATE_PATH = "/ai/groups/update"
DELETE_PATH = "/ai/groups/delete"
MESSAGES_PATH = "/ai/groups/messages"
CHAT_PATH = "/ai/groups/chat"
LIVE_PATH = "/ai/groups/live"
ABORT_PATH = "/ai/groups/abort"
CLEAR_PATH = "/ai/groups/clear"

MAX_GROUP_MESSAGES = 200
# 群上下文进 prompt 的上限：一段群聊越聊越长，不截就会把本轮问题挤没。
GROUP_CONTEXT_CHARS = 6000
GROUP_TURN_CHARS = 600
GROUP_CONTEXT_TURNS = 14

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")

def _clip(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit * 2 // 5
    tail = limit - head - 1
    return f"{text[:head]}…{text[-tail:]}"

def _slots(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """能进群、能说话的 Bot：存在、启用、绑了 CLI。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if not str(row.get("id") or "").strip():
            continue
        if not row.get("enabled", True) or not str(row.get("cliId") or "").strip():
            continue
        out.append(dict(row))
    return out

class GroupStore:
    """群和群消息都在这一个 JSON 里：群不多，一个文件够，省一张表。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        with self._lock:
            if not self.path.is_file():
                return {"groups": {}, "messages": {}}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return {"groups": {}, "messages": {}}
            if not isinstance(data, dict):
                return {"groups": {}, "messages": {}}
            data.setdefault("groups", {})
            data.setdefault("messages", {})
            return data

    def _save(self, data: dict[str, Any]) -> None:
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    def list(self) -> list[dict[str, Any]]:
        data = self._load()
        rows = [dict(row) for row in data["groups"].values() if isinstance(row, dict)]
        rows.sort(key=lambda row: str(row.get("createdAt") or ""))
        for row in rows:
            row["count"] = len(data["messages"].get(str(row.get("id")), []))
        return rows

    def get(self, group_id: str) -> dict[str, Any] | None:
        row = self._load()["groups"].get(str(group_id or ""))
        return dict(row) if isinstance(row, dict) else None

    def _clean_members(self, members: Any) -> list[str]:
        out: list[str] = []
        for item in members if isinstance(members, list) else []:
            bid = str(item or "").strip()
            if bid and bid not in out:
                out.append(bid)
        return out

    def create(self, name: str, members: Any) -> dict[str, Any]:
        title = str(name or "").strip()
        if not title:
            raise ValueError("群名必填")
        picked = self._clean_members(members)
        if not picked:
            raise ValueError("群里至少要有一个 Bot")
        data = self._load()
        group_id = f"grp-{secrets.token_hex(4)}"
        while group_id in data["groups"]:
            group_id = f"grp-{secrets.token_hex(4)}"
        row = {
            "id": group_id,
            "name": title,
            "members": picked,
            "createdAt": _now(),
        }
        data["groups"][group_id] = row
        self._save(data)
        return {**row, "count": 0}

    def update(
        self, group_id: str, *, name: str | None = None, members: Any = None
    ) -> dict[str, Any]:
        data = self._load()
        row = data["groups"].get(str(group_id or ""))
        if not isinstance(row, dict):
            raise KeyError(group_id)
        if name is not None:
            title = str(name).strip()
            if not title:
                raise ValueError("群名必填")
            row["name"] = title
        if members is not None:
            picked = self._clean_members(members)
            if not picked:
                raise ValueError("群里至少要有一个 Bot")
            row["members"] = picked
        self._save(data)
        return {**row, "count": len(data["messages"].get(str(group_id), []))}

    def delete(self, group_id: str) -> bool:
        data = self._load()
        gid = str(group_id or "")
        if gid not in data["groups"]:
            return False
        data["groups"].pop(gid, None)
        data["messages"].pop(gid, None)
        self._save(data)
        return True

    def messages(self, group_id: str) -> list[dict[str, Any]]:
        rows = self._load()["messages"].get(str(group_id or ""), [])
        return [dict(row) for row in rows if isinstance(row, dict)]

    def append(self, group_id: str, message: Mapping[str, Any]) -> None:
        data = self._load()
        gid = str(group_id or "")
        if gid not in data["groups"]:
            return
        rows = list(data["messages"].get(gid, []))
        rows.append(dict(message))
        data["messages"][gid] = rows[-MAX_GROUP_MESSAGES:]
        self._save(data)

    def clear(self, group_id: str) -> int:
        data = self._load()
        gid = str(group_id or "")
        rows = data["messages"].pop(gid, [])
        self._save(data)
        return len(rows) if isinstance(rows, list) else 0

def group_prompt(
    group: Mapping[str, Any],
    members: list[Mapping[str, Any]],
    *,
    me: str,
    text: str,
    turns: list[Mapping[str, Any]],
) -> str:
    """交给群里某个成员的一轮 prompt：身份 + 最近的群消息 + 这一条 + 怎么答。"""
    names = "、".join(str(m.get("name") or "Bot") for m in members)
    lines = [
        f"[群聊「{group.get('name') or ''}」]",
        f"成员：{names}。",
        f"你是「{me}」，只代表你自己说话；你的回复会直接显示给主人和群里其他成员。",
    ]
    picked: list[str] = []
    budget = GROUP_CONTEXT_CHARS
    for turn in reversed(turns[-GROUP_CONTEXT_TURNS:]):
        body = _clip(str(turn.get("text") or "").strip(), GROUP_TURN_CHARS)
        if not body:
            continue
        who = str(turn.get("author") or ("主人" if turn.get("role") == "user" else "Bot"))
        line = f"{who}：{body}"
        if len(line) > budget:
            break
        picked.append(line)
        budget -= len(line) + 1
    if picked:
        picked.reverse()
        lines += ["", "[最近的群消息]", *picked]
    lines += [
        "",
        "[这一条]",
        f"主人：{text.strip()}",
        "",
        "[怎么答]",
        "- 只说你自己负责的那部分，别替别人表态，别复述别人刚说过的话。",
        "- 直接给结论或交付物；需要别人接手，就说清交给谁、要它做什么。",
        "- 不要写 @，把活交给谁由主人决定。",
    ]
    return "\n".join(lines)

class GroupChatService:
    """把一个群的一轮拆成「成员逐个跑」；每个成员的回答进群历史。"""

    def __init__(
        self,
        *,
        chat: Any,
        store: GroupStore,
        bots: Callable[[], list[dict[str, Any]]],
        home_resolver: Callable[[str], Any] | None = None,
    ) -> None:
        self.chat = chat
        self.store = store
        self.bots = bots
        self.home_resolver = home_resolver
        # group_id -> 正在跑的 bot_id 集合（只用来判断"这个群还在跑吗"）
        self._running: dict[str, set[str]] = {}
        # 主人点了中断：这一轮剩下的成员不再叫，也不报"没有给出内容"。
        self._stopped: dict[str, bool] = {}
        # 人这一侧的未读台账（``core/notify.py``）：群里有人说完了记一条。
        self.notify: Any = None

    # ---------- 查询 ----------

    def list(self) -> list[dict[str, Any]]:
        return self.store.list()

    def get(self, group_id: str) -> dict[str, Any] | None:
        return self.store.get(group_id)

    def create(self, name: str, members: Any) -> dict[str, Any]:
        return self.store.create(name, members)

    def update(
        self, group_id: str, *, name: str | None = None, members: Any = None
    ) -> dict[str, Any]:
        return self.store.update(group_id, name=name, members=members)

    def delete(self, group_id: str) -> bool:
        ok = self.store.delete(group_id)
        # 群没了，那条未读也没地方点了：顺手抹掉，否则它会一直挂在总数里找不到归属。
        if ok and self.notify is not None:
            try:
                self.notify.drop_group(group_id)
            except Exception:  # noqa: BLE001 - 台账清不掉不能把删群弄成失败
                logger.warning("清群未读失败 group=%s", group_id, exc_info=True)
        return ok

    def messages(self, group_id: str) -> list[dict[str, Any]]:
        return self.store.messages(group_id)

    def clear(self, group_id: str) -> int:
        return self.store.clear(group_id)

    def members(self, group_id: str) -> list[dict[str, Any]]:
        """群成员里真正能说话的：Bot 还在、启用、绑了 CLI。"""
        group = self.store.get(group_id)
        if group is None:
            return []
        rows = {str(row.get("id")): row for row in _slots(self.bots() or [])}
        out: list[dict[str, Any]] = []
        for bid in group.get("members") or []:
            row = rows.get(str(bid))
            if row is not None:
                out.append(row)
        return out

    def is_running(self, group_id: str) -> bool:
        gid = str(group_id or "")
        for bot_id in list(self._running.get(gid) or ()):
            if not self.chat.is_running(bot_id):
                self._running.get(gid, set()).discard(bot_id)
        return bool(self._running.get(gid))

    # ---------- 一轮群聊 ----------

    async def stream(self, group_id: str, message: str) -> AsyncIterator[dict[str, Any]]:
        gid = str(group_id or "").strip()
        group = self.store.get(gid)
        if group is None:
            yield {"type": "error", "reason": "这个群不存在（可能已被删除）"}
            return
        text = str(message or "").strip()
        if not text:
            yield {"type": "error", "reason": "消息为空"}
            return
        members = self.members(gid)
        if not members:
            yield {
                "type": "error",
                "reason": "群里没有能说话的 Bot：至少要有一个已启用、已绑 CLI 的成员",
            }
            return

        # 先把主人这条落进群历史：后面每个成员看上下文时都要包含它。
        self._stopped.pop(gid, None)  # 新一轮，清掉上一轮的中断标记
        self.store.append(
            gid, {"role": "user", "author": "主人", "text": text, "at": _now()}
        )

        # @ 了谁就谁答；没 @ 就全体按成员顺序答。
        hits = find_targets(text, members)
        if hits:
            wanted = {hit.bot_id for hit in hits}
            targets = [row for row in members if str(row.get("id")) in wanted]
        else:
            targets = members

        yield {
            "type": "group",
            "groupId": gid,
            "groupName": str(group.get("name") or ""),
            "members": [
                {"id": str(row.get("id")), "name": str(row.get("name") or "Bot")}
                for row in members
            ],
            "queue": [
                {"id": str(row.get("id")), "name": str(row.get("name") or "Bot")}
                for row in targets
            ],
        }

        for row in targets:
            bot_id = str(row.get("id"))
            name = str(row.get("name") or "Bot")
            if self.chat.is_running(bot_id):
                yield {
                    "type": "skip",
                    "botId": bot_id,
                    "botName": name,
                    "reason": "它正在跑另一轮，这轮跳过",
                }
                continue

            self._running.setdefault(gid, set()).add(bot_id)
            yield {"type": "member", "botId": bot_id, "botName": name, "phase": "start"}

            turns = self.store.messages(gid)
            # 最后一条是自己刚被记下的这条主人消息，prompt 里单独给，不重复塞。
            if turns and str(turns[-1].get("text", "")).strip() == text:
                turns = turns[:-1]
            prompt = group_prompt(group, members, me=name, text=text, turns=turns)

            cwd = None
            if self.home_resolver is not None:
                try:
                    home = self.home_resolver(bot_id)
                    cwd = str(home) if home else None
                except Exception:  # noqa: BLE001 - 家取不到就用进程默认目录
                    cwd = None

            try:
                chat_id = self.chat.start(
                    bot_id=bot_id,
                    cli_id=str(row.get("cliId") or ""),
                    message=prompt,
                    # 群里的上下文由 prompt 自带，不吃私聊历史，也不写进私聊历史。
                    with_history=False,
                    record=False,
                    cwd=cwd,
                    level=str(row.get("level") or "") or None,
                )
            except BotBusy:
                # 上面 is_running 到 start 之间被另一条私聊/另一个群抢走了：
                # 当普通的忙跳过，别让异常从这里把整条群聊流打断。
                self._running.get(gid, set()).discard(bot_id)
                yield {
                    "type": "skip",
                    "botId": bot_id,
                    "botName": name,
                    "reason": "它刚好被另一条对话抢先了，这轮跳过",
                }
                continue

            final = ""
            try:
                async for event in self.chat.read(chat_id):
                    kind = str(event.get("type") or "")
                    if kind == "delta":
                        yield {
                            "type": "delta",
                            "text": str(event.get("text") or ""),
                            "botId": bot_id,
                            "botName": name,
                        }
                    elif kind == "tool":
                        yield {**event, "botId": bot_id, "botName": name}
                    elif kind == "error":
                        yield {
                            "type": "error",
                            "reason": f"{name}：{event.get('reason') or '运行失败'}",
                        }
                    elif kind == "done":
                        final = str(event.get("finalText") or event.get("text") or "").strip()
            except asyncio.CancelledError:
                # 主人点了中断 / 连接断了：这一轮不能留在后台偷偷跑。
                self.chat.abort(bot_id)
                raise
            finally:
                self._running.get(gid, set()).discard(bot_id)

            if self._stopped.pop(gid, False):
                # 被中断：这一轮到此为止，别再把后面的成员叫起来。
                yield {"type": "end", "groupId": gid, "aborted": True}
                return

            if not final:
                yield {"type": "error", "reason": f"{name} 这一轮没有给出内容"}
                continue

            self.store.append(
                gid,
                {
                    "role": "assistant",
                    "author": name,
                    "botId": bot_id,
                    "text": final,
                    "at": _now(),
                    "ok": True,
                },
            )
            if self.notify is not None:
                # 给人记一条：预览带上是谁说的，通知卡片上才看得懂。
                try:
                    self.notify.bump(
                        "group",
                        gid,
                        name=str(group.get("name") or ""),
                        preview=f"{name}：{final}",
                    )
                except Exception:  # noqa: BLE001 - 记账失败不影响这一轮群聊
                    logger.warning("记群未读失败 group=%s", gid, exc_info=True)
            yield {
                "type": "done",
                "botId": bot_id,
                "botName": name,
                "text": final,
                "finalText": final,
                "ok": True,
            }

        yield {"type": "end", "groupId": gid}

    def abort(self, group_id: str) -> bool:
        """掐这个群里正在跑的成员（不碰它们在别处跑的轮次以外的东西）。"""
        gid = str(group_id or "")
        stopped = False
        self._stopped[gid] = True
        for bot_id in list(self._running.get(gid) or ()):
            try:
                if self.chat.abort(bot_id):
                    stopped = True
            except Exception:  # noqa: BLE001 - 单个掐失败不影响其它成员
                logger.warning("中断群成员失败 bot=%s", bot_id, exc_info=True)
        self._running.pop(gid, None)
        return stopped


def attach_group_routes(
    app: Any, *, service: GroupChatService, bot_store: Any = None
) -> None:
    """挂载群聊端点。bot_store 只用来校验成员是否真实存在。"""
    import json as _json

    from fastapi.responses import JSONResponse, StreamingResponse

    def _known(bot_id: str) -> bool:
        if bot_store is None:
            return True
        return bot_store.get(bot_id) is not None

    @app.get(GROUPS_PATH, name="ai.groups.list")
    def ai_groups_list() -> dict[str, Any]:
        return {"groups": service.list()}

    @app.post(CREATE_PATH, name="ai.groups.create")
    def ai_groups_create(payload: dict[str, Any]) -> Any:
        members = [str(x) for x in (payload.get("members") or []) if _known(str(x))]
        try:
            group = service.create(str(payload.get("name") or ""), members)
        except ValueError as exc:
            return JSONResponse(
                status_code=400, content={"ok": False, "code": "bad_group", "reason": str(exc)}
            )
        return {"ok": True, "group": group}

    @app.post(UPDATE_PATH, name="ai.groups.update")
    def ai_groups_update(payload: dict[str, Any]) -> Any:
        gid = str(payload.get("groupId") or "")
        members = payload.get("members")
        if isinstance(members, list):
            members = [str(x) for x in members if _known(str(x))]
        else:
            members = None
        name = payload.get("name")
        try:
            group = service.update(
                gid, name=None if name is None else str(name), members=members
            )
        except KeyError:
            return JSONResponse(
                status_code=404, content={"ok": False, "code": "unknown_group", "groupId": gid}
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400, content={"ok": False, "code": "bad_group", "reason": str(exc)}
            )
        return {"ok": True, "group": group}

    @app.post(DELETE_PATH, name="ai.groups.delete")
    def ai_groups_delete(payload: dict[str, Any]) -> Any:
        gid = str(payload.get("groupId") or "")
        if service.is_running(gid):
            return JSONResponse(
                status_code=409,
                content={"ok": False, "reason": "这个群还在跑，先中断再删"},
            )
        return {"ok": service.delete(gid), "groupId": gid}

    @app.get(MESSAGES_PATH, name="ai.groups.messages")
    def ai_groups_messages(groupId: str) -> Any:
        if service.get(groupId) is None:
            return JSONResponse(
                status_code=404,
                content={"ok": False, "code": "unknown_group", "groupId": groupId},
            )
        return {
            "groupId": groupId,
            "messages": service.messages(groupId),
            "members": [
                {"id": str(row.get("id")), "name": str(row.get("name") or "Bot")}
                for row in service.members(groupId)
            ],
        }

    @app.get(LIVE_PATH, name="ai.groups.live")
    def ai_groups_live(groupId: str) -> dict[str, Any]:
        return {"groupId": groupId, "running": service.is_running(groupId)}

    @app.post(CHAT_PATH, name="ai.groups.chat")
    def ai_groups_chat(payload: dict[str, Any]) -> Any:
        gid = str(payload.get("groupId") or "")
        message = str(payload.get("message") or "")
        if service.get(gid) is None:
            return JSONResponse(
                status_code=404, content={"ok": False, "code": "unknown_group", "groupId": gid}
            )

        async def event_stream() -> AsyncIterator[bytes]:
            async for event in service.stream(gid, message):
                yield f"data: {_json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post(ABORT_PATH, name="ai.groups.abort")
    def ai_groups_abort(payload: dict[str, Any]) -> dict[str, Any]:
        gid = str(payload.get("groupId") or "")
        return {"ok": service.abort(gid), "groupId": gid}

    @app.post(CLEAR_PATH, name="ai.groups.clear")
    def ai_groups_clear(payload: dict[str, Any]) -> Any:
        gid = str(payload.get("groupId") or "")
        if service.is_running(gid):
            return JSONResponse(
                status_code=409, content={"ok": False, "reason": "这个群还在跑，先中断再清空"}
            )
        return {"ok": True, "groupId": gid, "cleared": service.clear(gid)}

__all__ = ["GroupChatService", "GroupStore", "attach_group_routes", "group_prompt"]