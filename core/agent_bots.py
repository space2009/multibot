"""Bot 配置落盘 + 家目录。

一个 Bot 的配置只有这几个事实：叫什么、干什么、用哪个 CLI、默认什么模型/强度、放权到哪档。
人格与记忆不在 JSON 里，在它自己的家目录（见 ``bot_home``）。

红线：只读本地 JSON、只调本机 CLI；不联网，不落密钥。
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .bot_home import ensure_home as _ensure_home
from .bot_home import home_path

BOTS_PATH = "/ai/bots"
BOTS_DELETE_PATH = "/ai/bots/delete"
BOTS_TOGGLE_PATH = "/ai/bots/toggle"

# 两档授权：read 只读（可给建议），act 执行（可写文件、跑命令）。
# 默认执行：Bot 的存在意义就是把事做完，默认只读等于一出生就绑住手。
LEVELS = ("read", "act")
DEFAULT_LEVEL = "act"

# 存量 Bot 的档位迁移标记。老版本默认 read，翻一次到 act；
# 之后用户自己设成 read 的不会被再改（标记已经写进去了）。
LEVEL_SCHEMA = 2

ROLE_MAX_CHARS = 2000

DEFAULT_BOTS: list[dict[str, Any]] = [
    {
        "id": "bot-0001",
        "name": "助手",
        "task": "你是一个助手：把交给你的事做完，拿不准就问，别猜。",
        "enabled": True,
        "level": DEFAULT_LEVEL,
        "cliId": None,
        "defaultModel": "",
        "defaultEffort": "",
    },
]


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _role_text(raw: Any, existing: str | None = None) -> str:
    text = raw if raw is not None else existing
    text = str(text or "").strip()
    if len(text) > ROLE_MAX_CHARS:
        raise ValueError(f"角色提示词最多 {ROLE_MAX_CHARS} 字，当前 {len(text)} 字")
    return text


def _bot_defaults() -> dict[str, dict[str, Any]]:
    return {item["id"]: {**item, "cliId": None} for item in DEFAULT_BOTS}


def _normalize_level(row: Mapping[str, Any]) -> str:
    level = row.get("level")
    return level if level in LEVELS else DEFAULT_LEVEL


def _migrate_levels(data: dict[str, Any]) -> bool:
    """把 v1 的存量 Bot 从只读翻到执行档，返回是否改动过。

    老版本 ``DEFAULT_LEVEL = "read"``，新建的 Bot 全落在只读档，模型拿到的
    prompt 写着"不新建、不修改、不删除文件"，表现就是只会聊天不会干活。
    只翻一次：标记写进去之后，用户自己设成 read 的保持不动。
    """
    try:
        if int(data.get("levelSchema") or 1) >= LEVEL_SCHEMA:
            return False
    except (TypeError, ValueError):
        pass
    bots = data.get("bots")
    if isinstance(bots, dict):
        for row in bots.values():
            if isinstance(row, dict) and row.get("level") == "read":
                row["level"] = "act"
    data["levelSchema"] = LEVEL_SCHEMA
    return True


class AgentBotStore:
    """Bot 配置读写。``home_base`` 给了才建家目录。"""

    def __init__(
        self,
        state_path: str | Path,
        *,
        home_base: str | Path | None = None,
        shared_skills: str | Path | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.home_base = home_base
        self.shared_skills = Path(shared_skills) if shared_skills else None

    # ---------- 读写 ----------

    def _load(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"bots": _bot_defaults()}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"bots": _bot_defaults()}
        if not isinstance(data, dict):
            return {"bots": _bot_defaults()}
        bots = data.get("bots")
        # 空字典是合法状态：用户把 Bot 全删了就得保持空。
        # 之前这里写的是 `not bots` 也回默认值，结果删掉最后一个 Bot 之后
        # 下一次读取又把「助手」塞回来，表现就是"删不掉"。
        if not isinstance(bots, dict):
            data["bots"] = _bot_defaults()
        else:
            migrated = _migrate_levels(data)
            for row in data["bots"].values():
                if isinstance(row, dict):
                    row["level"] = _normalize_level(row)
                    row.setdefault("defaultModel", "")
                    row.setdefault("defaultEffort", "")
            if migrated:
                try:
                    self._save(data)
                except OSError:
                    pass  # 迁移落盘失败不该挡住启动，下次读还会再试
        return data

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    @staticmethod
    def _wire(item: Mapping[str, Any]) -> dict[str, Any]:
        row = dict(item)
        row["level"] = _normalize_level(row)
        return row

    def list(self) -> list[dict[str, Any]]:
        rows = [self._wire(item) for item in self._load()["bots"].values()]
        return sorted(rows, key=lambda row: str(row.get("createdAt") or ""))

    def get(self, bot_id: str) -> dict[str, Any] | None:
        item = self._load()["bots"].get(str(bot_id or ""))
        return self._wire(item) if isinstance(item, dict) else None

    def level(self, bot_id: str) -> str:
        item = self._load()["bots"].get(str(bot_id or ""))
        return _normalize_level(item) if isinstance(item, dict) else DEFAULT_LEVEL

    def set_level(self, bot_id: str, level: str) -> dict[str, Any]:
        if level not in LEVELS:
            raise ValueError(f"未知授权档位：{level!r}")
        data = self._load()
        row = data["bots"].setdefault(bot_id, {})
        row["level"] = level
        self._save(data)
        return {"botId": bot_id, "level": level}

    def upsert(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if name == "":
            raise ValueError("Bot 名称必填")
        bot_id = str(payload.get("id") or "").strip()

        data = self._load()
        if bot_id == "":
            # id 只用「bot- + 8 位十六进制」：不带第二个连字符，家目录名才不会被截成怪样子。
            existing_ids = set(data["bots"])
            while True:
                bot_id = f"bot-{secrets.token_hex(4)}"
                if bot_id not in existing_ids:
                    break

        existing = data["bots"].get(bot_id) or {}

        level = str(payload.get("level", existing.get("level", DEFAULT_LEVEL))).strip()
        if level not in LEVELS:
            raise ValueError(f"未知授权档位：{level!r}")

        cli = payload.get("cliId", existing.get("cliId"))
        row = {
            "id": bot_id,
            "name": name,
            "task": _role_text(payload.get("task"), existing.get("task")),
            "enabled": bool(payload.get("enabled", existing.get("enabled", True))),
            "level": level,
            "cliId": str(cli) if isinstance(cli, str) and cli else None,
            "defaultModel": str(payload.get("defaultModel", existing.get("defaultModel", "")) or ""),
            "defaultEffort": str(payload.get("defaultEffort", existing.get("defaultEffort", "")) or ""),
            "createdAt": existing.get("createdAt") or _now_iso(),
            "updatedAt": _now_iso(),
        }
        data["bots"][bot_id] = row
        self._save(data)
        home = self.ensure_home(row)
        return {**self._wire(row), "home": str(home) if home else None}

    # ---------- 家目录 ----------

    def ensure_home(self, row: Mapping[str, Any]) -> Path | None:
        if self.home_base is None:
            return None
        shared: list[Path] = []
        if self.shared_skills is not None and self.shared_skills.is_dir():
            shared = sorted(p for p in self.shared_skills.iterdir() if p.is_dir())
        return _ensure_home(
            base=self.home_base,
            name=str(row.get("name") or ""),
            bot_id=str(row.get("id") or ""),
            agent=str(row.get("cliId") or "") or None,
            task=str(row.get("task") or "") or None,
            avatar=str(row.get("avatar") or "") or None,
            shared_skills=shared,
        )

    def ensure_all_homes(self) -> list[Path]:
        made: list[Path] = []
        for bot_id, row in self._load()["bots"].items():
            if isinstance(row, dict) and row.get("id"):
                home = self.ensure_home({**row, "id": str(row["id"]) or bot_id})
                if home is not None:
                    made.append(home)
        return made

    def home_of(self, bot_id: str) -> Path | None:
        if self.home_base is None or not bot_id:
            return None
        row = self._load()["bots"].get(bot_id)
        if not isinstance(row, dict) or not row.get("id"):
            return None
        return home_path(self.home_base, str(row.get("name") or ""), bot_id)

    def toggle(self, bot_id: str, enabled: bool | None = None) -> dict[str, Any]:
        data = self._load()
        row = data["bots"].get(bot_id)
        if row is None:
            raise ValueError(f"没有这个 Bot：{bot_id}")
        row["enabled"] = (not bool(row.get("enabled"))) if enabled is None else bool(enabled)
        row["updatedAt"] = _now_iso()
        self._save(data)
        return self._wire(row)

    def remove(self, bot_id: str) -> dict[str, Any]:
        """删配置行；家目录留在磁盘上（人格与记忆是用户的东西，不跟着删）。"""
        data = self._load()
        row = data["bots"].pop(bot_id, None)
        if row is None:
            raise ValueError(f"没有这个 Bot：{bot_id}")
        self._save(data)
        return dict(row)


def attach_bot_routes(app: Any, *, store: AgentBotStore, running: Any = None) -> None:
    """路由薄壳：参数校验留给 store，异常统一转 ok=False。"""

    def _busy() -> list[str]:
        return list(running()) if callable(running) else []

    @app.get(BOTS_PATH, name="bots.list")
    def get_bots() -> dict[str, Any]:
        return {"bots": store.list(), "running": _busy()}

    @app.post(BOTS_PATH, name="bots.save")
    def save_bot(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return {"ok": True, "bot": store.upsert(payload)}
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}

    @app.post(BOTS_TOGGLE_PATH, name="bots.toggle")
    def toggle_bot(payload: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(payload.get("botId") or "").strip()
        if not bot_id:
            return {"ok": False, "reason": "botId 必填"}
        enabled = payload.get("enabled")
        try:
            return {"ok": True, "bot": store.toggle(bot_id, None if enabled is None else bool(enabled))}
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}

    @app.post(BOTS_DELETE_PATH, name="bots.delete")
    def delete_bot(payload: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(payload.get("botId") or "").strip()
        if not bot_id:
            return {"ok": False, "reason": "botId 必填"}
        if bot_id in _busy():
            return {"ok": False, "reason": "这个 Bot 正在跑，等它结束再删"}
        try:
            store.remove(bot_id)
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}
        return {"ok": True, "botId": bot_id}


__all__ = [
    "BOTS_DELETE_PATH",
    "BOTS_PATH",
    "BOTS_TOGGLE_PATH",
    "DEFAULT_BOTS",
    "DEFAULT_LEVEL",
    "LEVELS",
    "AgentBotStore",
    "attach_bot_routes",
]