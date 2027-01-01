# -*- coding: utf-8 -*-
"""生产小组：把一个编好的工位组合，一次性铺成一组 Bot。

形态照能力商店那套，三件事一一对应：

    能力商店                     生产小组
    ------------------------------------------------
    清单 catalog.json            crew-catalog.json
    zip 包 + sha256              crew-<id>-<ver>.zip（里面只有一个 preset.json）
    extras/<id>/                 extras/crews/<id>/preset.json
    装/卸                        建组 / 整组删

两条硬规矩：

1. **成员只由预设决定**。``POST /ai/crews`` 只收 presetId，不收 members，
   手调接口也塞不进第七个工位——界面上锁不住的东西，后端锁死才算数。
2. **预设包只认 preset.json**。包里出现别的文件一律拒。允许带脚本，小组预设
   就变成第二套能力商店，两套混在一起往后没法管；要脚本走能力商店。

清单来源：远程优先，本地兜底。远程那份是发布源（推 GitHub 后各机器一起更新），
本地 ``capabilities/crew-catalog.json`` 随包发——断网也建得了组。
能力包断网装不了是合理的（要下 zip），预设只是几 KB 编排定义，不该被连坐。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from core.remote import read_text as _read_remote

logger = logging.getLogger(__name__)

# 远程清单：和能力商店同一个仓库，同一个发布习惯。
DEFAULT_CREW_CATALOG = (
    "https://raw.githubusercontent.com/space2009/multibot/main/capabilities/crew-catalog.json"
)

CREW_LIST_PATH = "/ai/crews"
CREW_CATALOG_PATH = "/ai/crews/catalog"
CREW_CREATE_PATH = "/ai/crews"
CREW_DELETE_PATH = "/ai/crews/delete"
CREW_PRESET_PATH = "/ai/crews/preset"

# 组名进 Bot 名字：``<组名>·<工位短名>``，前缀太长会把左侧列表挤爆。
CREW_NAME_MAX = 20
BOT_NAME_MAX = 40


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _crew_id(text: str) -> str:
    """预设 id 会拼进目录名：只放字母数字和 -_. ，且不许跳出 extras。"""
    keep = [ch for ch in str(text or "") if ch.isalnum() or ch in "-_."]
    cid = "".join(keep)[:64]
    if not cid or cid.startswith(".") or ".." in cid:
        raise ValueError(f"预设 id 不合法：{text!r}")
    return cid


def _ver_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(text or "").replace("-", ".").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts or [0])


def _newer(a: str, b: str) -> bool:
    return _ver_tuple(a) > _ver_tuple(b)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _safe_extract(archive: Path, dest: Path) -> Path:
    """解出 preset.json；包里只要出现第二个文件就整包拒。

    返回 preset.json 所在目录。
    """
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.endswith("/"):
                continue
            # 绝对路径 / 上跳 / 盘符：一律拒，别让 zip 写到 dest 外面
            if name.startswith("/") or ".." in name.split("/") or ":" in name:
                raise ValueError(f"预设包里有不安全的路径：{name}")
            if name.rsplit("/", 1)[-1] != "preset.json":
                raise ValueError(
                    f"预设包只允许一个 preset.json，发现多余文件：{name}"
                )
        zf.extractall(dest)
    found = list(dest.rglob("preset.json"))
    if not found:
        raise ValueError("预设包里没有 preset.json")
    return found[0].parent


class CrewStore:
    """预设的装、小组的建与删。宿主不认识具体工位。"""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        bots: Any = None,
        caps: Any = None,
        connectors: Any = None,
        project_root: str | Path | None = None,
        catalog_url: str = "",
        media_root: str | Path | None = None,
    ) -> None:
        data = Path(data_dir)
        self.base = data / "extras" / "crews"
        self.base.mkdir(parents=True, exist_ok=True)
        self.tmp = data / "capabilities" / "tmp"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.state_path = data / "state" / "crews.json"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.bots = bots
        self.caps = caps
        # 连接器只用来「问一句就绪没有」，不拦建组：缺件记进 missingConnectors 交给人。
        self.connectors = connectors
        # 人这一侧的未读台账（``core/notify.py``）：整组删会把成员 Bot 一起删掉，
        # 它们名下那几条未读就再也点不到了，所以删的时候要顺手抹掉。
        self.notify: Any = None
        # 对话服务（``core/agent_chat``）：成员删了，它的会话历史也就没人翻得到了，
        # 一起清掉，别在 sessions.json 里留再也打不开的残页。
        self.chat: Any = None
        self.root = Path(project_root) if project_root else Path(__file__).resolve().parent.parent
        self.local_catalog = self.root / "capabilities" / "crew-catalog.json"
        self.catalog_url = str(catalog_url or DEFAULT_CREW_CATALOG)
        # 产物根：全组唯一落点。缺省跟数据目录走，由外层传进来的那份为准。
        self.media_root = Path(media_root) if media_root else (data / "media")

    # ---------------------------------------------------------------- 状态

    def _state(self) -> dict[str, Any]:
        data = _read_json(self.state_path)
        if not isinstance(data, dict):
            return {"installed": {}, "crews": {}}
        data.setdefault("installed", {})
        data.setdefault("crews", {})
        return data

    def _save(self, data: Mapping[str, Any]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    # ---------------------------------------------------------------- 预设

    def preset_dir(self, preset_id: str) -> Path:
        return self.base / _crew_id(preset_id)

    def preset(self, preset_id: str) -> dict[str, Any] | None:
        """装好的预设：读 preset.json，顺手把工位补齐默认值。"""
        pid = _crew_id(preset_id)
        raw = _read_json(self.preset_dir(pid) / "preset.json")
        if not isinstance(raw, dict):
            return None
        slots = []
        for item in raw.get("slots") or []:
            if not isinstance(item, dict) or not item.get("key"):
                continue
            slots.append(
                {
                    "key": str(item.get("key") or "").strip(),
                    "short": str(item.get("short") or item.get("key") or "").strip(),
                    "task": str(item.get("task") or "").strip(),
                    "level": str(item.get("level") or "act").strip(),
                    "defaultModel": str(item.get("defaultModel") or ""),
                    "defaultEffort": str(item.get("defaultEffort") or ""),
                    # 这一棒本职要用的能力：建组时自动从能力商店装上并只给这只 Bot 开链接
                    "caps": [str(c).strip() for c in (item.get("caps") or []) if str(c).strip()],
                    # 这一棒要的外部通道：任一条就绪即可（多写几个 = 任选其一）
                    "requiresConnectors": [
                        str(c).strip() for c in (item.get("requiresConnectors") or []) if str(c).strip()
                    ],
                }
            )
        if not slots:
            return None
        return {
            "id": pid,
            "name": str(raw.get("name") or pid),
            "version": str(raw.get("version") or "0.0.0"),
            "summary": str(raw.get("summary") or ""),
            "flow": [str(x) for x in (raw.get("flow") or [])] or [s["short"] for s in slots],
            "slots": slots,
        }

    def installed(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for pid, meta in (self._state().get("installed") or {}).items():
            preset = self.preset(pid)
            if preset is None:
                # 目录被删了：清单里还写着已装，就当没装，让它能重装
                continue
            rows.append({**preset, "installedAt": str((meta or {}).get("installedAt") or "")})
        rows.sort(key=lambda row: str(row.get("name") or ""))
        return rows

    # ---------------------------------------------------------------- 清单

    def _read_catalog(self) -> tuple[list[dict[str, Any]], str]:
        """远程为主，开发机上的本地清单兜底。返回 (清单, 来源说明)。

        小组预设**不随包发**（见 ``packaging/backend.spec``）：装好的程序里没有
        ``capabilities/crew-catalog.json``，断网就是既读不到远程、也没有本地那份，
        这时候明确说「联网才能建组」，别让人对着路径发愣。
        """
        raw, error = "", ""
        try:
            raw = _read_remote(self.catalog_url, timeout=8)
        except Exception as exc:  # noqa: BLE001 - 断网 / DNS / 证书，全都退本地
            error = f"远程清单读不到（{exc}）"

        data = None
        if raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                error = "远程清单不是合法 JSON"
        origin = ""
        if isinstance(data, dict):
            origin = self.catalog_url.rsplit("/", 1)[0]
        else:
            local = _read_json(self.local_catalog)
            if local is None:
                return [], (
                    f"{error}；本机也没有本地清单（小组预设不随包发），"
                    "联网后重试才能建组"
                )
            data = local
            error = f"{error}，用本地那份"
            origin = ""  # 本地清单的 url 按 capabilities/ 目录解析

        items = data.get("crews") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return [], "清单里没有 crews 列表"
        rows: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            row = dict(item)
            row["id"] = _crew_id(str(item["id"]))
            row["origin"] = origin
            rows.append(row)
        return rows, error

    def catalog(self) -> dict[str, Any]:
        entries, error = self._read_catalog()
        installed = {row["id"]: row for row in self.installed()}
        uses: dict[str, int] = {}
        for crew in (self._state().get("crews") or {}).values():
            pid = str((crew or {}).get("presetId") or "")
            uses[pid] = uses.get(pid, 0) + 1

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in entries:
            pid = entry["id"]
            seen.add(pid)
            local = installed.get(pid)
            version = str(entry.get("version") or "0.0.0")
            rows.append(
                {
                    "id": pid,
                    "name": str(entry.get("name") or pid),
                    "summary": str(entry.get("summary") or ""),
                    "version": version,
                    "flow": [str(x) for x in (entry.get("flow") or [])],
                    "url": str(entry.get("url") or ""),
                    "sha256": str(entry.get("sha256") or ""),
                    "origin": str(entry.get("origin") or ""),
                    "installed": local is not None,
                    "installedVersion": local["version"] if local else "",
                    "update": bool(local and _newer(version, local["version"])),
                    "crewCount": uses.get(pid, 0),
                }
            )
        # 官方下架了、本地还装着的：列出来，否则老组没了来源说明
        for pid, local in installed.items():
            if pid in seen:
                continue
            rows.append(
                {
                    "id": pid,
                    "name": local["name"],
                    "summary": local["summary"],
                    "version": local["version"],
                    "flow": local["flow"],
                    "url": "",
                    "sha256": "",
                    "origin": "",
                    "installed": True,
                    "installedVersion": local["version"],
                    "update": False,
                    "crewCount": uses.get(pid, 0),
                    "orphan": True,
                }
            )
        return {"error": error, "crews": rows}

    def _entry(self, preset_id: str) -> dict[str, Any] | None:
        pid = _crew_id(preset_id)
        for row in self.catalog()["crews"]:
            if row["id"] == pid:
                return row
        return None

    def _fetch_zip(self, entry: Mapping[str, Any], dest: Path) -> Path:
        """下载预设包；清单里写的是裸文件名时，先看本地 capabilities/ 有没有。"""
        url = str(entry.get("url") or "")
        origin = str(entry.get("origin") or "")
        name = url.rsplit("/", 1)[-1]
        if name and not url.startswith(("http://", "https://")):
            local = self.root / "capabilities" / name
            if local.is_file():
                shutil.copyfile(local, dest)
                return dest
        if url and not url.startswith(("http://", "https://")):
            if not origin:
                raise ValueError(f"预设包不在本地：capabilities/{name}")
            url = f"{origin.rstrip('/')}/{url.lstrip('/')}"
        if not url.startswith(("http://", "https://")):
            raise ValueError("清单里这一项没有可用的下载地址")
        with urllib.request.urlopen(url, timeout=120) as resp, dest.open("wb") as fh:  # noqa: S310
            shutil.copyfileobj(resp, fh)
        return dest

    def install(self, preset_id: str) -> dict[str, Any]:
        """下载 → 校验 → 解到临时目录 → 换上去。失败不动现有目录。"""
        pid = _crew_id(preset_id)
        entry = self._entry(pid)
        if not entry:
            raise ValueError(f"商店里没有这个预设：{pid}")

        staging = self.tmp / f"crew-{pid}-{int(datetime.now().timestamp() * 1000)}"
        staging.mkdir(parents=True, exist_ok=True)
        archive = self.tmp / f"crew-{pid}.zip"
        try:
            self._fetch_zip(entry, archive)
            want = str(entry.get("sha256") or "").lower()
            if want and _sha256(archive) != want:
                raise ValueError("预设包校验失败（sha256 不匹配）")
            unpack = staging / "unpack"
            payload = _safe_extract(archive, unpack)
            preset = _read_json(payload / "preset.json")
            if not isinstance(preset, dict):
                raise ValueError("预设包里的 preset.json 读不出来")
            if str(preset.get("id") or "") != pid:
                raise ValueError(f"预设包型号不符：包内 id 是 {preset.get('id')}")

            target = self.preset_dir(pid)
            backup = self.tmp / f"crew-{pid}.old"
            if target.exists():
                shutil.rmtree(backup, ignore_errors=True)
                target.replace(backup)
            try:
                shutil.copytree(payload, target)
            except OSError:
                if backup.exists() and not target.exists():
                    backup.replace(target)
                raise
            shutil.rmtree(backup, ignore_errors=True)

            data = self._state()
            data["installed"][pid] = {
                "version": str(preset.get("version") or "0.0.0"),
                "installedAt": _now(),
            }
            self._save(data)
            return self.preset(pid) or {}
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            archive.unlink(missing_ok=True)

    # ---------------------------------------------------------------- 小组

    def _latest_version(self, preset_id: str) -> str:
        """商店里这条预设的最新版本；读不到清单就返回空串（当成"不校验升级"）。"""
        try:
            entry = self._entry(preset_id)
        except Exception:  # noqa: BLE001 - 断网等，不该挡住房里的旧预设
            logger.warning("查预设最新版本失败 preset=%s", preset_id, exc_info=True)
            return ""
        return str((entry or {}).get("version") or "")

    def ensure_preset(self, preset_id: str) -> dict[str, Any]:
        """取预设详情：没装就装，装过但商店有新版就先升级。

        为什么升级要放在这里：``preset()`` 只读磁盘上那份副本，装了就不再问商店，
        结果远端发了新版，本机永远用旧的（编导 2803 字那版就是这么卡住的）。
        升级失败不拦建组——手上那份还能用，总比什么都建不出来强。
        """
        pid = _crew_id(preset_id)
        preset = self.preset(pid)
        if preset is None:
            self.install(pid)
            preset = self.preset(pid)
        elif _newer(self._latest_version(pid), str(preset.get("version") or "0.0.0")):
            try:
                preset = self.install(pid) or self.preset(pid)
            except Exception:  # noqa: BLE001 - 见 docstring
                logger.warning("预设升级失败，继续用本地版本 preset=%s", pid, exc_info=True)
        if preset is None:
            raise ValueError(f"商店里没有这个预设：{pid}")
        return preset

    def _name_taken(self, wanted: str) -> str:
        """同名 Bot 会让 @ 认不准人，建组前先挡一道。"""
        if self.bots is None:
            return ""
        for row in self.bots.list():
            if str(row.get("name") or "") == wanted:
                return wanted
        return ""

    def create(
        self, preset_id: str, name: str, overrides: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """按预设铺出全部成员。成员列表不接受外部传入。"""
        if self.bots is None:
            raise ValueError("没有 Bot 仓库，建不了组")
        group_name = str(name or "").strip()
        if not group_name:
            raise ValueError("小组名必填")
        if len(group_name) > CREW_NAME_MAX:
            raise ValueError(f"小组名最长 {CREW_NAME_MAX} 个字")
        pid = _crew_id(preset_id)
        # 顺手装/顺手升：不让用户先装再建，也不让建组建在过期预设上
        preset = self.ensure_preset(pid)
        if preset is None:
            raise ValueError(f"预设装不上：{pid}")

        ov = overrides if isinstance(overrides, Mapping) else {}
        made: list[tuple[str, str, str]] = []
        cap_ok: dict[str, list[str]] = {}
        cap_bad: dict[str, list[str]] = {}
        conn_bad: dict[str, list[str]] = {}
        crew_id = f"crew-{secrets.token_hex(4)}"
        try:
            for slot in preset["slots"]:
                key = slot["key"]
                row_ov = ov.get(key) if isinstance(ov.get(key), Mapping) else {}
                title = f"{group_name}·{slot['short']}"[:BOT_NAME_MAX]
                if self._name_taken(title):
                    raise ValueError(f"已经有同名 Bot「{title}」，换个小组名")
                created = self.bots.upsert(
                    {
                        "name": title,
                        "task": slot["task"],
                        "cliId": str(row_ov.get("cliId") or "") or None,
                        "level": str(row_ov.get("level") or slot["level"] or "act"),
                        "defaultModel": str(
                            row_ov.get("model")
                            or row_ov.get("defaultModel")
                            or slot["defaultModel"]
                            or ""
                        ),
                        "defaultEffort": str(
                            row_ov.get("effort")
                            or row_ov.get("defaultEffort")
                            or slot["defaultEffort"]
                            or ""
                        ),
                        "enabled": bool(row_ov.get("enabled", True)),
                    }
                )
                made.append((key, str(created["id"]), title))
            # Bot 铺齐了再装能力：装失败不算建组失败，记下来交给编导降级
            for slot, (key, bot_id, _title) in zip(preset["slots"], made):
                ok, bad = self._grant_caps(bot_id, [str(c) for c in (slot.get("caps") or [])])
                if ok:
                    cap_ok[key] = ok
                if bad:
                    cap_bad[key] = bad
            # 外部通道：只记「缺哪条」，绝不因此拦住建组
            for slot, (key, _bot_id, _title) in zip(preset["slots"], made):
                need = self._need_connectors(slot)
                if need and not self._any_connector_ready(need):
                    conn_bad[key] = need
        except Exception:
            # 铺到一半失败：把已经建出来的收掉，别留半个组
            for _key, bot_id, _title in made:
                try:
                    self.bots.remove(bot_id)
                except Exception:  # noqa: BLE001
                    logger.warning("建组回滚删 Bot 失败 %s", bot_id, exc_info=True)
            raise

        crew = {
            "id": crew_id,
            "name": group_name,
            "presetId": pid,
            "presetVersion": preset["version"],
            "createdAt": _now(),
            # 快照：以后改预设，已在跑的老组语义不漂移
            "snapshot": {
                "name": preset["name"],
                "summary": preset["summary"],
                "flow": preset["flow"],
                "slots": preset["slots"],
            },
            "slots": {key: bot_id for key, bot_id, _title in made},
            "caps": cap_ok,
            "missingCaps": cap_bad,
            "missingConnectors": conn_bad,
        }
        data = self._state()
        data["crews"][crew_id] = crew
        self._save(data)
        self._write_crew_md(crew, made)
        return self.get(crew_id) or crew

    def _need_connectors(self, slot: Mapping[str, Any]) -> list[str]:
        return [str(c) for c in (slot.get("requiresConnectors") or []) if str(c).strip()]

    def _conn_status(self, cid: str) -> str:
        """问一句连接器就绪没有；没接连接器就当没通道，不编造。"""
        if self.connectors is None:
            return ""
        try:
            return str(self.connectors.status(cid))
        except Exception:  # noqa: BLE001 - 连接器坏了不该影响建组/列表
            logger.warning("读连接器状态失败 %s", cid, exc_info=True)
            return ""

    def _conn_usable(self, cid: str) -> bool:
        """口径跟连接器自己的 usable() 一致：ready 与 connecting 才算能调（装了没登录不算）。"""
        if self.connectors is None:
            return False
        try:
            return bool(self.connectors.usable(self.connectors.status(cid)))
        except Exception:  # noqa: BLE001 - 连接器坏了不该影响建组/列表
            logger.warning("读连接器可用性失败 %s", cid, exc_info=True)
            return False

    def _usable_status(self, status: str) -> bool:
        """已有状态串能不能调，用的还是连接器那边那一份判定（不另立口径）。"""
        from core.connectors import ConnectorStore

        return ConnectorStore.usable(str(status or ""))

    def _any_connector_ready(self, need: list[str]) -> bool:
        return any(self._conn_usable(cid) for cid in need)

    def _grant_caps(self, bot_id: str, wanted: list[str]) -> tuple[list[str], list[str]]:
        """给工位装上它本职要用的能力（从能力商店装 + 只给这只 Bot 开链接）。

        装不上不算建组失败：工位照样在，缺件记进 missingCaps，编导按 degrade 收口。
        """
        if self.caps is None or not wanted:
            return [], []
        ok: list[str] = []
        bad: list[str] = []
        for cid in wanted:
            try:
                if self.caps.manifest(cid) is None:
                    self.caps.install(cid)
                self.caps.set_bot_cap(bot_id, cid, enabled=True)
                ok.append(cid)
            except Exception as exc:  # noqa: BLE001 - 单个能力装不上不该拖垮建组
                logger.warning("装能力失败 bot=%s cap=%s", bot_id, cid, exc_info=True)
                bad.append(f"{cid}（{exc}）")
        return ok, bad

    def _write_crew_md(self, crew: Mapping[str, Any], made: list[tuple[str, str, str]]) -> None:
        """编导得知道手上这台机器上，每个工位对应哪个 bot id —— send 要的是 id。

        ``multibot send --to`` 认 bot id 不认名字，写一份 CREW.md 放在编导家里，
        persona 里让它开工前读一次。
        """
        if self.bots is None:
            return
        slots = {s["key"]: s for s in (crew.get("snapshot") or {}).get("slots") or []}
        lines = [
            f"# {crew['name']}",
            "",
            f"预设 {crew.get('presetId')} v{crew.get('presetVersion')}，建于 {crew.get('createdAt')}。",
            "",
            "## 成员（派活用这里的 id，不要用名字）",
            "",
        ]
        for key, bot_id, title in made:
            short = (slots.get(key) or {}).get("short") or key
            lines.append(f"- {short}：`{bot_id}`（{title}）")
        caps_ok = crew.get("caps") or {}
        caps_bad = crew.get("missingCaps") or {}
        if caps_ok or caps_bad:
            lines += ["", "## 每棒装了什么能力", ""]
            for key, _bot_id, _title in made:
                short = (slots.get(key) or {}).get("short") or key
                has = "、".join(caps_ok.get(key) or []) or "（无）"
                line = f"- {short}：{has}"
                if caps_bad.get(key):
                    line += "；**缺** " + "、".join(caps_bad[key]) + " —— 这一棒按降级做，别等它"
                lines.append(line)
        lines += [
            "",
            "## 产物目录（唯一落点，别写在自己家里）",
            "",
            f"库根：`{self.media_root.parent}`（账本在它的 `_sys` 里，别去动）。",
            "两种片型落点不同，按这一场做的片型挑一条：",
            "① **剧情 / 漫剧 / 短剧**：落到 `成片\\<品牌名>\\<产品名>\\剧情\\<剧名>\\epNN\\`，"
            "一部剧一个剧名目录，一集一个 epNN（ep01、ep02…），**不用 v<n>**；"
            "一镜一个文件，固定在 `media\\`、首帧在 `firstframe\\`、尝试台账在 `attempts\\`、"
            "字幕在 `sub\\`、ASR 在 `asr\\`。",
            "② **口播 / 混剪 / IP 塑片**：落到 `成片\\<产品名>\\<片型>\\v<n>\\`；"
            "产品名照库里 products 的名字写，片型是 口播/剧情/混剪/IP，v 从 1 起、这场就是新的一个 v。",
            "口播/混剪那一支固定这几个名字，别改名：`video.mp4` `cover.jpg` `script.json` "
            "`timing.json` `shots\\` `meta.json`。收工按这份扫一次就入库。",
            "槽位文件名、哪类素材算什么、收工怎么入库，全在资产库规范里，开工前读一遍：",
            f"`{os.environ.get('MULTIBOT_ASSET_SPEC') or 'docs/资产库规范.md'}`",
            "",
            "## 顺序",
            "",
            " → ".join((crew.get("snapshot") or {}).get("flow") or []),
            "",
        ]
        # 剧集落点：创作台每开一集就把当集绝对路径写进来，编导不用去猜 ep 号。
        # 这一段每集重写，永远只有"当前这一集"是真的。
        if crew.get("episodeRoot"):
            lines += [
                "## 当前剧集落点（创作台每开一集就重写这一段）",
                "",
                f"- 当集目录：`{crew['episodeRoot']}`",
                f"- 当集作业单：`{crew['episodeRoot']}\\script.json`",
                f"- 全剧角色卡：`{os.path.dirname(str(crew['episodeRoot']))}\\cast.json`",
                "派单正文第一行仍要写当镜落点绝对路径：下游只认正文里的路径，不指望它翻这份文件。",
                "",
            ]
        # 通道缺件写在编导看得见的地方：开工前就该知道这一棒怎么降级，而不是跑到一半才发现。
        conn_bad = crew.get("missingConnectors") or {}
        if conn_bad:
            lines += ["## 缺通道（开工前先处理，别等它失败）", ""]
            for key, need in conn_bad.items():
                short = (slots.get(key) or {}).get("short") or key
                lines.append(
                    f"- {short}：没有可用通道（{'/'.join(need)}）。"
                    "让主人去 能力商店 →「连接」接一个账号或 Key；接不上就按 script.json 的 degrade 降级出片。"
                )
            lines.append("")
        # 编导 = 第一个工位：CREW.md 写它家里
        first_key = ((crew.get("snapshot") or {}).get("slots") or [{}])[0].get("key")
        director = crew.get("slots", {}).get(str(first_key or ""))
        if not director:
            return
        home = self.bots.home_of(director)
        if home is None:
            return
        try:
            (home / "CREW.md").write_text("\n".join(lines), encoding="utf-8")
        except OSError:
            logger.warning("写 CREW.md 失败 crew=%s", crew.get("id"), exc_info=True)

    def set_episode_root(self, crew_id: str, ep_dir: str) -> dict[str, Any]:
        """把"当集落点"写进小组状态并重写 CREW.md 的那一段。

        创作台每开一集调一次。为什么是重写而不是追加：编导每轮只带 12 条历史，
        它记不住"上一集在哪"，CREW.md 里只能有当前这一集的绝对路径是真的。
        """
        data = self._state()
        crew = data["crews"].get(str(crew_id or ""))
        if not isinstance(crew, dict):
            raise KeyError(f"没有这个小组：{crew_id}")
        crew["episodeRoot"] = str(ep_dir or "")
        self._save(data)
        if self.bots is None:
            return {"ok": True, "crewId": str(crew_id), "episodeRoot": str(ep_dir or "")}
        available = {str(row.get("id")): row for row in self.bots.list()}
        made = [
            (str(key), str(bot_id), str((available.get(str(bot_id)) or {}).get("name") or ""))
            for key, bot_id in (crew.get("slots") or {}).items()
        ]
        self._write_crew_md(crew, made)
        return {"ok": True, "crewId": str(crew_id), "episodeRoot": str(ep_dir or "")}

    def get(self, crew_id: str) -> dict[str, Any] | None:
        data = self._state()
        crew = data["crews"].get(str(crew_id or ""))
        return self._public(dict(crew)) if isinstance(crew, dict) else None

    def list(self) -> list[dict[str, Any]]:
        rows = [
            self._public(dict(row))
            for row in (self._state().get("crews") or {}).values()
            if isinstance(row, dict)
        ]
        rows.sort(key=lambda row: str(row.get("createdAt") or ""))
        return rows

    def _public(self, crew: dict[str, Any]) -> dict[str, Any]:
        """把 slots 里的 bot id 展开成成员行；bot 被单独删掉就标 missing。"""
        available = {}
        if self.bots is not None:
            available = {str(row.get("id")): row for row in self.bots.list()}
        snapshot = crew.get("snapshot") or {}
        slots_meta = {str(s.get("key")): s for s in snapshot.get("slots") or []}
        caps_ok = crew.get("caps") or {}
        caps_bad = crew.get("missingCaps") or {}
        members = []
        for key, bot_id in (crew.get("slots") or {}).items():
            bot = available.get(str(bot_id))
            meta = slots_meta.get(str(key)) or {}
            # 通道状态每次现问：用户事后去连接一个，这里要马上不再报警。
            need = [str(c) for c in (meta.get("requiresConnectors") or []) if str(c).strip()]
            conn_rows = [{"id": cid, "status": self._conn_status(cid)} for cid in need]
            # 任一条就绪就算这一棒有通道；都没就绪才报缺（列全部候选，方便人挑一个接）。
            # 口径与建组时一致（usable：ready / connecting 都算），不再只看 == "ready"，
            # 否则刚接上还在握手的通道会被误报成"没有可用通道"。
            missing_conn = (
                [] if any(self._usable_status(row["status"]) for row in conn_rows)
                else [row["id"] for row in conn_rows]
            )
            members.append(
                {
                    "key": key,
                    "short": str(meta.get("short") or key),
                    "botId": str(bot_id),
                    "name": str((bot or {}).get("name") or ""),
                    "cliId": str((bot or {}).get("cliId") or ""),
                    "level": str((bot or {}).get("level") or ""),
                    "enabled": bool((bot or {}).get("enabled", False)),
                    "missing": bot is None,
                    "caps": list(caps_ok.get(key) or meta.get("caps") or []),
                    "missingCaps": list(caps_bad.get(key) or []),
                    "requiresConnectors": need,
                    "connectors": conn_rows,
                    "missingConnectors": missing_conn,
                }
            )
        crew["members"] = members
        crew["warnings"] = self._warnings(members)
        crew.pop("slots", None)
        return crew

    @staticmethod
    def _warnings(members: list[dict[str, Any]]) -> list[str]:
        """建完组要当面说清的事：哪一棒缺通道，以及两条出路。不阻断，只提醒。"""
        out: list[str] = []
        for member in members:
            if not member.get("missingConnectors"):
                continue
            need = "/".join(member["requiresConnectors"])
            out.append(
                f"{member['short']}工位没有可用通道（{need}）：去能力商店「连接」里接你自己的账号或 Key，"
                "或等系统积分账户开放；在那之前这一棒会失败"
            )
        return out

    def _forget_bot(self, bot_id: str) -> None:
        """成员 Bot 删了，它留下的东西一起抹干净。

        两笔：会话历史（sessions.json + 对话日志，``clear`` 里顺带抹未读），
        和未读台账（没接 chat 的装配靠这一笔兜住）。都不往上抛：
        清账失败只是少清了几行，不该把删组弄成失败。
        """
        if not bot_id:
            return
        if self.chat is not None:
            try:
                self.chat.clear(bot_id)
            except Exception:  # noqa: BLE001 - 历史清不掉不能把删组弄成失败
                logger.warning("清成员对话历史失败 bot=%s", bot_id, exc_info=True)
        self._drop_unread(bot_id)

    def _drop_unread(self, bot_id: str) -> None:
        """成员 Bot 被删了，它名下的未读跟着抹（含它派 worker 记的那几条）。

        清账失败不往上抛：那只是个数不对，不该把删组弄成失败。
        """
        if self.notify is None or not bot_id:
            return
        try:
            self.notify.drop_bot(bot_id)
        except Exception:  # noqa: BLE001 - 台账清不掉不能把删组弄成失败
            logger.warning("清未读失败 bot=%s", bot_id, exc_info=True)

    def remove(self, crew_id: str) -> dict[str, Any]:
        """整组删：成员一个个删（连带家目录），删不掉的如实回报，不拦这一步。"""
        if self.bots is None:
            raise ValueError("没有 Bot 仓库，删不了组")
        cid = str(crew_id or "").strip()
        data = self._state()
        crew = data["crews"].get(cid)
        if not isinstance(crew, dict):
            raise KeyError(f"没有这个小组：{cid}")
        removed = 0
        problems: list[str] = []
        for bot_id in list((crew.get("slots") or {}).values()):
            try:
                out = self.bots.remove(str(bot_id))
                removed += 1
                self._forget_bot(str(bot_id))
                if out.get("homeError"):
                    problems.append(f"{bot_id}：家目录没删掉（{out['homeError']}）")
            except ValueError:
                # 早就被单独删了：不算失败
                pass
            except OSError as exc:
                problems.append(f"{bot_id}：{exc}")
        data["crews"].pop(cid, None)
        self._save(data)
        return {"ok": True, "id": cid, "removed": removed, "problems": problems}


# -------------------------------------------------------------------- 路由


def attach_crew_routes(app: Any, *, store: CrewStore) -> None:
    from fastapi.responses import JSONResponse

    @app.get(CREW_LIST_PATH, name="crews.list")
    def crews_list() -> dict[str, Any]:
        return {"ok": True, "crews": store.list()}

    @app.get(CREW_CATALOG_PATH, name="crews.catalog")
    def crews_catalog() -> dict[str, Any]:
        return {"ok": True, **store.catalog()}

    @app.get(CREW_PRESET_PATH, name="crews.preset")
    def crews_preset(id: str = "") -> Any:
        """建组弹窗要工位表：清单行里只有概览，细节得进预设包。没装就顺手装。"""
        try:
            preset = store.ensure_preset(str(id or ""))
        except (ValueError, KeyError, OSError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "reason": str(exc)})
        return {"ok": True, "preset": preset}

    @app.post(CREW_CREATE_PATH, name="crews.create")
    def crews_create(payload: dict[str, Any]) -> Any:
        # 只认 presetId / name / overrides。members 传进来直接无视——成员由预设定。
        try:
            crew = store.create(
                str(payload.get("presetId") or ""),
                str(payload.get("name") or ""),
                payload.get("overrides") if isinstance(payload.get("overrides"), dict) else {},
            )
        except (ValueError, KeyError, OSError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "reason": str(exc)})
        return {"ok": True, "crew": crew}

    @app.post(CREW_DELETE_PATH, name="crews.delete")
    def crews_delete(payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **store.remove(str(payload.get("crewId") or ""))}
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "reason": str(exc)})
        except (ValueError, OSError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "reason": str(exc)})


__all__ = ["CrewStore", "attach_crew_routes"]
