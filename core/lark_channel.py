"""飞书内置通道：扫码一次，之后在单聊里直接说话。

产品口径（定稿）：

1. 点「连接飞书」→ 二维码 → 手机上扫一下；
2. 系统立刻往这个人的单聊里推一张「选一个 Bot」的卡片；
3. 点一下按钮 = 绑定成功，卡片原地变成「已连接」，之后直接说话就行。

入向走 lark-cli 的事件总线长连接（``event consume``），不需要公网入口、
不占飞书回调地址；出向用 ``im +messages-reply`` / ``im +messages-send``。

两路事件各起一条 consume：``im.message.receive_v1``（人说话）和
``card.action.trigger``（点卡片）。路由表是 ``chat_id -> botId``；
没绑过的会话直接落到默认 Bot，不弹菜单、不让用户回数字。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("multibot.lark")

STATE_NAME = "lark-channel.json"
MSG_EVENT = "im.message.receive_v1"
CARD_EVENT = "card.action.trigger"
REPLY_LIMIT = 1800
TURN_TIMEOUT = 900
CARD_LIMIT = 6          # 卡片上最多列几个 Bot，再多就把人眼睛压死了
LOGIN_WAIT = 660        # 设备码有效期 600 秒，多留一点给回调

STATUS_PATH = "/ai/lark/status"
ON_PATH = "/ai/lark/on"
OFF_PATH = "/ai/lark/off"
BIND_PATH = "/ai/lark/bind"
UNBIND_PATH = "/ai/lark/unbind"
DEFAULT_PATH = "/ai/lark/default"
LOGIN_START_PATH = "/ai/lark/login/start"
LOGIN_STATUS_PATH = "/ai/lark/login/status"
PUSH_PATH = "/ai/lark/push"

_OPEN_ID_RE = re.compile(r"ou_[0-9a-zA-Z_-]{16,}")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _json_obj(text: str) -> dict[str, Any]:
    """从一段混杂输出里抠出第一个 JSON 对象（lark-cli 会夹更新提示）。"""
    if not text:
        return {}
    text = text.strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except ValueError:
        pass
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {}


class LarkChannel:
    """一个后端一份。没启用时不起任何进程、不读事件。"""

    def __init__(
        self,
        state_dir: Path,
        *,
        chat: Any,
        bots: Callable[[], list[dict[str, Any]]],
        bot_of: Callable[[str], dict[str, Any] | None],
        cli_path: str = "",
        extra_bin_dir: Path | None = None,
    ) -> None:
        self.path = Path(state_dir) / STATE_NAME
        self.state_dir = Path(state_dir)
        self.chat = chat
        self.bots = bots
        self.bot_of = bot_of
        self.cli_path = cli_path
        self.extra_bin_dir = extra_bin_dir
        self.loop: asyncio.AbstractEventLoop | None = None
        self._procs: dict[str, subprocess.Popen] = {}
        self._threads: list[threading.Thread] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._cli_cache: list[str] | None = None
        self._login: dict[str, Any] = {"state": "idle", "openId": "", "message": ""}
        self.last_error = ""
        self.last_event_at = ""
        self.last_event_text = ""
        self.last_bot_id = ""
        self._data = self._load()

    # ---------- 状态文件 ----------

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        raw.setdefault("enabled", False)
        raw.setdefault("appId", "")
        raw.setdefault("defaultBotId", "")
        raw.setdefault("openId", "")
        raw.setdefault("onboarded", False)
        bindings = raw.get("bindings")
        raw["bindings"] = bindings if isinstance(bindings, dict) else {}
        return raw

    def _save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    @property
    def enabled(self) -> bool:
        return bool(self._data.get("enabled"))

    @property
    def bindings(self) -> dict[str, str]:
        return dict(self._data.get("bindings") or {})

    def status(self) -> dict[str, Any]:
        alive = {k: p.pid for k, p in self._procs.items() if p.poll() is None}
        return {
            "enabled": self.enabled,
            "running": bool(alive),
            "pid": next(iter(alive.values()), 0),
            "consumers": sorted(alive),
            "appId": str(self._data.get("appId") or ""),
            "openId": str(self._data.get("openId") or ""),
            "defaultBotId": str(self._data.get("defaultBotId") or ""),
            "onboarded": bool(self._data.get("onboarded")),
            "bindings": self.bindings,
            "hasCli": bool(self._cli_argv()),
            "cli": " ".join(self._cli_argv() or []),
            "lastError": self.last_error,
            "lastEventAt": self.last_event_at,
            "lastEventText": self.last_event_text,
            "lastBotId": self.last_bot_id,
        }

    # ---------- 启动 / 停止 ----------

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self.loop = loop

    def enable(self, app_id: str = "") -> dict[str, Any]:
        if app_id:
            self._data["appId"] = app_id
        self._data["enabled"] = True
        self._save()
        if not self._cli_argv():
            self.last_error = (
                "找不到可用的飞书 lark-cli：装飞书连接器，"
                "或用 MULTIBOT_LARK_CLI 指定命令（node.exe 路径 + @larksuite/cli 的 run.js）"
            )
            return self.status()
        self.start()
        # consume 是子线程里起的，给它一点时间落到 _procs 上，
        # 否则这里立刻读 running 永远是 false，人会以为开失败。
        for _ in range(40):
            if self.status()["running"] or self.last_error:
                break
            time.sleep(0.1)
        return self.status()

    def disable(self) -> dict[str, Any]:
        self._data["enabled"] = False
        self._save()
        self.stop()
        return self.status()

    def start(self) -> None:
        if not self._cli_argv():
            self.last_error = "找不到可用的飞书 lark-cli"
            logger.warning(self.last_error)
            return
        self._stop.clear()
        for key in (MSG_EVENT, CARD_EVENT):
            proc = self._procs.get(key)
            if proc and proc.poll() is None:
                continue
            thread = threading.Thread(
                target=self._pump, args=(key,), name=f"lark-{key[:12]}", daemon=True
            )
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        for key, proc in list(self._procs.items()):
            if proc and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    logger.debug("kill consume 失败(%s)", key, exc_info=True)
            self._procs.pop(key, None)

    # ---------- lark-cli 定位 ----------

    def _candidates(self) -> list[list[str]]:
        """按可信度排的候选命令。

        PATH 上可能躺着一个同名的别家 ``lark-cli.exe``（v1.0.127），它不认
        ``auth`` / ``event``。所以每个候选都要先用 ``auth status`` 探一次，
        探不过就换下一个，别把人的消息交给一个不会说话的壳子。
        """
        out: list[list[str]] = []
        explicit = (self.cli_path or os.environ.get("MULTIBOT_LARK_CLI") or "").strip()
        if explicit:
            # posix=False：Windows 路径里的反斜杠不能被当转义吃掉；带空格的路径用引号包住。
            parts = [p.strip('"') for p in shlex.split(explicit, posix=False)]
            parts = [p for p in parts if p]
            if parts:
                out.append(self._wrap_cmd(parts))
        if self.extra_bin_dir:
            for name in ("lark-cli.cmd", "lark-cli.exe", "lark-cli"):
                path = Path(self.extra_bin_dir) / name
                if path.exists():
                    out.append(self._wrap_cmd([str(path)]))
        home = Path(os.path.expanduser("~"))
        for guess in (
            home / ".workbuddy" / "binaries" / "node" / "cli-connector-packages" / "lark-cli.cmd",
            home / ".workbuddy" / "binaries" / "node" / "cli-connector-packages" / "lark-cli",
        ):
            if guess.exists():
                out.append(self._wrap_cmd([str(guess)]))
        found = shutil.which("lark-cli")
        if found:
            out.append(self._wrap_cmd([found]))
        return out

    def _cli_argv(self) -> list[str]:
        if self._cli_cache is not None:
            return self._cli_cache
        tried: list[str] = []
        for argv in self._candidates():
            if self._probe(argv):
                self._cli_cache = argv
                return argv
            tried.append(" ".join(argv[:2]))
        self._cli_cache = []
        if tried:
            logger.warning("飞书 lark-cli 都不可用：%s", "；".join(tried))
        return []

    @staticmethod
    def _probe(argv: list[str]) -> bool:
        try:
            proc = subprocess.run(
                argv + ["auth", "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        out = (proc.stdout or "") + (proc.stderr or "")
        return '"appId"' in out

    @staticmethod
    def _wrap_cmd(parts: list[str]) -> list[str]:
        if not parts:
            return []
        head = parts[0].lower()
        if head.endswith((".cmd", ".bat")):
            return ["cmd", "/c", parts[0], *parts[1:]]
        return parts

    def _run(self, args: list[str], timeout: int = 90) -> tuple[bool, str]:
        argv = self._cli_argv()
        if not argv:
            self.last_error = "找不到可用的飞书 lark-cli"
            return False, ""
        try:
            proc = subprocess.run(
                argv + args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.last_error = f"调 lark-cli 失败：{exc}"
            return False, str(exc)
        out = (proc.stdout or "") + (proc.stderr or "")
        # 有的子命令（auth login / whoami）回的是裸数据，没有 "ok" 字段，
        # 所以先看退出码，再排除明确的失败结构，别把成功当失败。
        compact = out.replace(" ", "").replace("\n", "")
        if proc.returncode == 0 and '"ok":false' not in compact:
            return True, out
        self.last_error = out.strip()[:300]
        return False, out

    # ---------- 消费线程 ----------

    def _pump(self, event_key: str) -> None:
        argv = self._cli_argv() + ["event", "consume", event_key, "--as", "bot"]
        logger.info("启动飞书通道(%s)：%s", event_key, " ".join(argv))
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,   # 一直握着：一关 stdin consume 就退出
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            self.last_error = f"起 consume 失败：{exc}"
            logger.warning(self.last_error)
            return
        self._procs[event_key] = proc
        self.last_error = ""
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                if self._stop.is_set():
                    break
                line = line.strip()
                if not line.startswith("{"):
                    if line:
                        logger.debug("[lark-%s] %s", event_key, line[:200])
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                self._dispatch(event)
        finally:
            stderr_tail = ""
            try:
                if proc.stderr is not None:
                    stderr_tail = (proc.stderr.read() or "")[-400:]
            except (OSError, ValueError):
                pass
            try:
                proc.kill()
            except OSError:
                pass
            self._procs.pop(event_key, None)
            if not self._stop.is_set():
                self.last_error = f"consume 退出({event_key}, code={proc.returncode}) {stderr_tail}".strip()
                logger.warning(self.last_error)

    def _dispatch(self, event: dict[str, Any]) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            logger.debug("没有事件循环，跳过一条飞书事件")
            return
        asyncio.run_coroutine_threadsafe(self._handle(event), loop)

    async def _handle(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind == CARD_EVENT:
            await self._handle_card(event)
        else:
            await self._handle_message(event)

    # ---------- 人说话 ----------

    async def _handle_message(self, event: dict[str, Any]) -> None:
        chat_id = str(event.get("chat_id") or "")
        message_id = str(event.get("message_id") or "")
        if not chat_id or not message_id:
            return
        if str(event.get("sender_type") or "") == "app":
            return
        text = self._plain_text(event)
        self.last_event_at = _now()
        self.last_event_text = text[:200]
        logger.info("飞书入 chat=%s msg=%s text=%r", chat_id[:12], message_id[:10], text[:80])

        everyone = [b for b in (self.bots() or []) if b.get("id")]
        if not everyone:
            await self._reply(message_id, "后端没有可用 Bot。")
            return
        usable = self._usable(everyone)

        low = text.lower().strip()
        if low in ("/bots", "/menu", "菜单", "换bot", "换 bot"):
            await asyncio.to_thread(self._send_card, chat_id, "", self._card_picker(usable))
            return
        if low.startswith("/bind"):
            want = text[5:].strip()
            hit = next((b for b in everyone if want and want in str(b.get("name") or "")), None)
            if hit:
                self._bind(chat_id, str(hit["id"]))
                await self._reply(message_id, f"已换成：{hit.get('name')}。")
                return
            await asyncio.to_thread(self._send_card, chat_id, "", self._card_picker(usable))
            return

        bound = self.bindings.get(chat_id)
        if bound and not self.bot_of(bound):
            # 绑的 Bot 被删了：抹掉脏键，落回默认，别拿这个把人拦在门外。
            with self._lock:
                self._data.setdefault("bindings", {}).pop(chat_id, None)
                self._save()
            bound = ""

        if not bound:
            pick = self._default_bot(usable)
            if not pick:
                await self._reply(
                    message_id,
                    "这台电脑上的 Bot 都还没绑 Agent（CLI）。先在桌面端给一个 Bot 选个 CLI，"
                    "再回来跟我说话。",
                )
                return
            bound = str(pick["id"])
            self._bind(chat_id, bound)
            logger.info("飞书自动接管 %s -> %s", chat_id[:12], bound)

        if not text:
            await self._reply(message_id, "收到空消息，没有可执行的内容。")
            return

        bot = self.bot_of(bound) or {}
        cli_id = str(bot.get("cliId") or "")
        self.last_bot_id = bound
        if not cli_id:
            await self._reply(message_id, "这个 Bot 还没绑 Agent（CLI），到桌面端给它选一个再来。")
            return

        answer, _failed = await self._run_turn(bound, cli_id, text)
        await self._reply(message_id, answer)

    # ---------- 点卡片 ----------

    async def _handle_card(self, event: dict[str, Any]) -> None:
        raw = str(event.get("action_value") or "")
        try:
            value = json.loads(raw) if raw else {}
        except ValueError:
            value = {}
        act = str((value or {}).get("act") or "")
        operator = str(event.get("operator_id") or "")
        chat_id = str(event.get("chat_id") or "")
        token = str(event.get("token") or "")
        usable = self._usable([b for b in (self.bots() or []) if b.get("id")])
        logger.info("飞书卡片 act=%s chat=%s who=%s", act, chat_id[:12], operator[:12])

        if act == "pick":
            bot_id = str((value or {}).get("botId") or "")
            bot = self.bot_of(bot_id)
            if not bot:
                await asyncio.to_thread(self._patch_card, token, self._card_picker(usable), operator)
                return
            if chat_id:
                self._bind(chat_id, bot_id)
            with self._lock:
                if not self._data.get("defaultBotId"):
                    self._data["defaultBotId"] = bot_id
                self._save()
            self.last_bot_id = bot_id
            await asyncio.to_thread(self._patch_card, token, self._card_picked(bot), operator)
            return

        if act == "menu":
            await asyncio.to_thread(self._patch_card, token, self._card_picker(usable), operator)
            return

    # ---------- 绑定 ----------

    def _bind(self, chat_id: str, bot_id: str) -> None:
        with self._lock:
            self._data.setdefault("bindings", {})[chat_id] = bot_id
            self._save()
        logger.info("飞书绑定 %s -> %s", chat_id[:12], bot_id)

    def set_default(self, bot_id: str) -> dict[str, Any]:
        with self._lock:
            self._data["defaultBotId"] = bot_id
            self._save()
        return self.status()

    @staticmethod
    def _usable(bots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """能接活的：启用着、并且绑了 CLI。没绑 CLI 的列出来只会让人点了没反应。"""
        return [
            b for b in bots
            if b.get("id") and b.get("cliId") and b.get("enabled", True)
        ]

    def _default_bot(self, usable: list[dict[str, Any]]) -> dict[str, Any] | None:
        want = str(self._data.get("defaultBotId") or "")
        if want:
            for bot in usable:
                if str(bot.get("id")) == want:
                    return bot
        return usable[0] if usable else None

    # ---------- 卡片 ----------

    def _card_picker(self, usable: list[dict[str, Any]]) -> dict[str, Any]:
        buttons: list[dict[str, Any]] = []
        for bot in usable[:CARD_LIMIT]:
            name = str(bot.get("name") or bot.get("id") or "")
            cli = str(bot.get("cliId") or "")
            buttons.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"{name} · {cli}" if cli else name},
                    "type": "primary" if not buttons else "default",
                    "value": {"act": "pick", "botId": str(bot.get("id"))},
                }
            )
        elements: list[dict[str, Any]] = [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": "点一下就是默认，之后在这个对话里直接说话就行。"},
            },
        ]
        if len(usable) > CARD_LIMIT:
            elements.append(
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"这里只列前 {CARD_LIMIT} 个，其余的到桌面端选。"},
                }
            )
        elements.append({"tag": "action", "actions": buttons} if buttons else {
            "tag": "div",
            "text": {"tag": "lark_md", "content": "还没有能接活的 Bot（得先给它绑个 Agent/CLI）。"},
        })
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "blue",
                "title": {"tag": "plain_text", "content": "选一个 Bot 开始"},
            },
            "elements": elements,
        }

    def _card_picked(self, bot: dict[str, Any]) -> dict[str, Any]:
        name = str(bot.get("name") or bot.get("id") or "")
        cli = str(bot.get("cliId") or "")
        title = f"已连接 {name}（{cli}）" if cli else f"已连接 {name}"
        return {
            "config": {"wide_screen_mode": True},
            "header": {"template": "green", "title": {"tag": "plain_text", "content": title}},
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": "现在直接说话就行，我这句下面接着发。"},
                },
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "换 Bot"},
                            "type": "default",
                            "value": {"act": "menu"},
                        }
                    ],
                },
            ],
        }

    def _write_tmp(self, name: str, payload: dict[str, Any]) -> Path:
        path = self.state_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _send_card(self, chat_id: str = "", user_id: str = "", card: dict[str, Any] | None = None) -> bool:
        if not card or not (chat_id or user_id):
            return False
        path = self._write_tmp("lark-card-out.json", card)
        args = ["im", "+messages-send", "--as", "bot", "--msg-type", "interactive", "--content", f"@{path}"]
        args += ["--chat-id", chat_id] if chat_id else ["--user-id", user_id]
        ok, _out = self._run(args)
        if not ok:
            logger.warning("飞书发卡片失败：%s", self.last_error)
        return ok

    def _patch_card(self, token: str, card: dict[str, Any] | None, open_id: str = "") -> bool:
        """点完之后原地改卡片。1.0 的卡必须带 open_ids，否则接口回 300090。"""
        if not token or not card:
            return False
        body = json.loads(json.dumps(card))
        if str(body.get("schema") or "") != "2.0":
            body["open_ids"] = [open_id] if open_id else []
        path = self._write_tmp("lark-card-patch.json", {"token": token, "card": body})
        ok, _out = self._run(
            ["api", "POST", "/open-apis/interactive/v1/card/update", "--as", "bot", "--data", f"@{path}"],
            timeout=60,
        )
        if not ok:
            logger.warning("飞书改卡片失败：%s", self.last_error)
        return ok

    # ---------- 扫码接入 ----------

    def login_start(self) -> dict[str, Any]:
        if not self._cli_argv():
            return {"ok": False, "reason": "找不到可用的飞书 lark-cli：装飞书连接器先"}
        ok, out = self._run(["auth", "login", "--no-wait", "--json", "--domain", "im"], timeout=90)
        data = _json_obj(out)
        url = str(data.get("verification_url") or "")
        code = str(data.get("device_code") or "")
        if not ok or not url or not code:
            return {
                "ok": False,
                "reason": "飞书没给出授权链接",
                "detail": (self.last_error or out)[:300],
            }
        png = self.state_dir / "lark-login.png"
        qr = ""
        q_ok, _q_out = self._run(
            ["auth", "qrcode", url, "-o", str(png), "--size", "360"], timeout=60
        )
        if q_ok or png.exists():
            try:
                qr = "data:image/png;base64," + base64.b64encode(png.read_bytes()).decode("ascii")
            except OSError:
                qr = ""
        with self._lock:
            self._login = {
                "state": "waiting",
                "openId": "",
                "message": "用手机飞书扫一下",
                "url": url,
                "startedAt": _now(),
            }
        threading.Thread(target=self._login_wait, args=(code,), name="lark-login", daemon=True).start()
        return {
            "ok": True,
            "state": "waiting",
            "url": url,
            "qr": qr,
            "expiresIn": int(data.get("expires_in") or 600),
        }

    def login_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._login)

    def _login_wait(self, code: str) -> None:
        ok, out = self._run(["auth", "login", "--device-code", code, "--json"], timeout=LOGIN_WAIT)
        open_id = self._open_id_of(out)
        if not ok or not open_id:
            with self._lock:
                self._login.update(
                    {
                        "state": "error",
                        "message": "扫码没完成，或者授权被取消；再点一次「连接飞书」",
                    }
                )
            return
        with self._lock:
            self._login.update({"state": "authorized", "openId": open_id, "message": "已授权"})
            self._data["openId"] = open_id
            self._save()
        self.onboard(open_id)

    def _open_id_of(self, text: str) -> str:
        hit = _OPEN_ID_RE.search(text or "")
        if hit:
            return hit.group(0)
        # 登录输出里没带就再问一次当前登录身份，别自己拼。
        _ok, out = self._run(["whoami", "--as", "user"], timeout=30)
        hit = _OPEN_ID_RE.search(out or "")
        return hit.group(0) if hit else ""

    def onboard(self, open_id: str = "") -> dict[str, Any]:
        """往这个人的单聊里推「选一个 Bot」的卡。扫码成功就自动做这一步。"""
        who = open_id or str(self._data.get("openId") or "")
        if not who:
            return {"ok": False, "reason": "还没授权，不知道发给谁"}
        if not self.enabled:
            self.enable()
        usable = self._usable([b for b in (self.bots() or []) if b.get("id")])
        if not usable:
            sent = self._send_text(
                user_id=who, text="已经连上了，但这台电脑上的 Bot 都还没绑 Agent（CLI）。先在桌面端给一个 Bot 选个 CLI。"
            )
            return {"ok": sent, "reason": "" if sent else self.last_error, "bots": 0}
        sent = self._send_card(user_id=who, card=self._card_picker(usable))
        with self._lock:
            self._data["onboarded"] = bool(sent)
            self._save()
        return {"ok": sent, "reason": "" if sent else self.last_error, "bots": len(usable)}

    # ---------- 出向 ----------

    async def _reply(self, message_id: str, text: str) -> None:
        body = text if len(text) <= REPLY_LIMIT else text[:REPLY_LIMIT] + "\n…（截断，完整内容在桌面端看）"
        ok, _out = await asyncio.to_thread(
            self._run,
            ["im", "+messages-reply", "--as", "bot", "--message-id", message_id, "--text", body],
        )
        if not ok:
            logger.warning("回帖失败 msg=%s", message_id)

    def _send_text(self, chat_id: str = "", user_id: str = "", text: str = "") -> bool:
        body = text if len(text) <= REPLY_LIMIT else text[:REPLY_LIMIT] + "\n…（截断）"
        args = ["im", "+messages-send", "--as", "bot", "--text", body]
        args += ["--chat-id", chat_id] if chat_id else ["--user-id", user_id]
        ok, _out = self._run(args)
        if not ok:
            logger.warning("发文本失败：%s", self.last_error)
        return ok

    async def send(self, chat_id: str, text: str) -> bool:
        """主动发一条（通知用，不经消息事件）。"""
        return await asyncio.to_thread(self._send_text, chat_id, "", text)

    # ---------- 一轮对话 ----------

    async def _run_turn(self, bot_id: str, cli_id: str, text: str) -> tuple[str, bool]:
        """跑一轮并把最终答案取出来。返回 (给飞书的文本, 是否属于失败提示)。"""
        collected: list[str] = []
        final = ""
        reason = ""
        try:
            async with asyncio.timeout(TURN_TIMEOUT):
                async for event in self.chat.stream(
                    bot_id=bot_id, cli_id=cli_id, message=text, origin="lark"
                ):
                    kind = event.get("type")
                    if kind == "delta" and isinstance(event.get("text"), str):
                        collected.append(event["text"])
                    elif kind == "done":
                        final = str(event.get("finalText") or event.get("text") or "")
                        if event.get("ok") is False:
                            reason = "这一轮没跑成。"
                        # done 是这一轮的最后一条；再等下去只会把这条协程挂到超时。
                        break
                    elif kind == "error":
                        reason = str(event.get("reason") or "出错了")
                    elif kind == "snapshot" and not final:
                        final = str(event.get("text") or "")
        except asyncio.TimeoutError:
            return f"这一轮超过 {TURN_TIMEOUT // 60} 分钟没结束，先在桌面端点中断。", True
        except Exception as exc:  # noqa: BLE001
            logger.warning("飞书回合异常", exc_info=True)
            return f"后端出错：{exc}", True

        answer = (final or "".join(collected)).strip()
        if reason and not answer:
            return f"{reason}", True
        if not answer:
            return "（没有输出）", True
        if reason:
            return f"{reason}\n\n{answer}", True
        return answer, False

    @staticmethod
    def _plain_text(event: dict[str, Any]) -> str:
        text = str(event.get("content") or "")
        for item in event.get("mentions") or []:
            key = str((item or {}).get("key") or "")
            if key:
                text = text.replace(key, " ")
        return " ".join(text.split()).strip()


def attach_lark_routes(app: Any, *, channel: LarkChannel) -> None:
    from fastapi import Body  # 局部导入：本模块也被 CLI 引，别在无 fastapi 环境炸
    from fastapi.responses import JSONResponse

    def _need_on() -> JSONResponse | None:
        if not channel.enabled:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "code": "lark_disabled", "reason": "飞书通道没开：先 POST /ai/lark/on"},
            )
        return None

    @app.get(STATUS_PATH, name="lark.status")
    def lark_status() -> Any:
        return {"ok": True, **channel.status(), "login": channel.login_status()}

    @app.post(ON_PATH, name="lark.on")
    def lark_on(payload: dict[str, Any] = Body(default={})) -> Any:  # noqa: B008
        app_id = str((payload or {}).get("appId") or "")
        status = channel.enable(app_id)
        if not status["running"]:
            return JSONResponse(
                status_code=502,
                content={"ok": False, "code": "lark_cli_missing", "reason": status["lastError"], **status},
            )
        return {"ok": True, **status}

    @app.post(OFF_PATH, name="lark.off")
    def lark_off() -> Any:
        return {"ok": True, **channel.disable()}

    @app.post(LOGIN_START_PATH, name="lark.login.start")
    def lark_login_start() -> Any:
        res = channel.login_start()
        if not res.get("ok"):
            return JSONResponse(status_code=502, content={"ok": False, **res})
        return res

    @app.get(LOGIN_STATUS_PATH, name="lark.login.status")
    def lark_login_status() -> Any:
        return {"ok": True, **channel.login_status(), **channel.status()}

    @app.post(DEFAULT_PATH, name="lark.default")
    def lark_default(payload: dict[str, Any] = Body(default={})) -> Any:  # noqa: B008
        bot_id = str((payload or {}).get("botId") or "").strip()
        if bot_id and not channel.bot_of(bot_id):
            return JSONResponse(
                status_code=404, content={"ok": False, "code": "unknown_bot", "botId": bot_id}
            )
        return {"ok": True, **channel.set_default(bot_id)}

    @app.post(PUSH_PATH, name="lark.push")
    def lark_push(payload: dict[str, Any] = Body(default={})) -> Any:  # noqa: B008
        res = channel.onboard(str((payload or {}).get("openId") or ""))
        if not res.get("ok"):
            return JSONResponse(status_code=502, content={"ok": False, **res})
        return res

    @app.post(BIND_PATH, name="lark.bind")
    def lark_bind(payload: dict[str, Any] = Body(default={})) -> Any:  # noqa: B008
        chat_id = str((payload or {}).get("chatId") or "").strip()
        bot_id = str((payload or {}).get("botId") or "").strip()
        if not chat_id or not bot_id:
            return JSONResponse(status_code=400, content={"ok": False, "code": "lark_bind_args"})
        if not channel.bot_of(bot_id):
            return JSONResponse(
                status_code=404, content={"ok": False, "code": "unknown_bot", "botId": bot_id}
            )
        channel._bind(chat_id, bot_id)  # noqa: SLF001 - 同模块内的写入口
        return {"ok": True, **channel.status()}

    @app.post(UNBIND_PATH, name="lark.unbind")
    def lark_unbind(payload: dict[str, Any] = Body(default={})) -> Any:  # noqa: B008
        chat_id = str((payload or {}).get("chatId") or "").strip()
        with channel._lock:  # noqa: SLF001
            channel._data.get("bindings", {}).pop(chat_id, None)  # noqa: SLF001
            channel._save()  # noqa: SLF001
        return {"ok": True, **channel.status()}
