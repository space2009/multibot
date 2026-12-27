# -*- coding: utf-8 -*-
"""能力商店：一张官方清单，三个动作——列、装、卸。

分层只有两条：

    extras/<id>/            装好的能力（manifest.json + skill/）
    capabilities/state.json 装了什么、每只 Bot 用不用

能力自述只有五个字段，宿主只认字段、不认名字：

    {"id": "live-clip", "name": "直播切片", "version": "0.1.6",
     "summary": "一句话", "skill": "skill"}

商店清单是一张官方托管的 JSON，地址写死在 ``DEFAULT_CATALOG``，用户不可配置：

    {"capabilities": [{"id": "live-clip", "name": "直播切片", "version": "0.1.6",
      "summary": "…", "url": "live-clip-0.1.6.zip", "sha256": "…"}]}

``url`` 可以是相对文件名（按清单所在目录解析），也可以是完整地址。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from core.remote import read_text as _read_remote

# 官方商店源：唯一来源，用户不能改。
DEFAULT_CATALOG = "https://raw.githubusercontent.com/space2009/multibot/main/capabilities/catalog.json"

# 各家 CLI 认的 skill 目录（相对 Bot 家目录），与 bot_home.SKILL_TARGET_DIRS 一致。
SKILL_TARGET_DIRS = (".claude/skills", ".agents/skills")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _ver_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(text or "").replace("-", ".").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts or [0])


def _newer(a: str, b: str) -> bool:
    """a 比 b 新。"""
    return _ver_tuple(a) > _ver_tuple(b)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_link(path: Path) -> bool:
    """这条路径是不是我们建的那种链接（符号链接 / junction）。"""
    if path.is_symlink():
        return True
    checker = getattr(path, "is_junction", None)
    return bool(checker and checker())


def _link_dir(link: Path, target: Path) -> bool:
    """把能力 skill 接进 Bot 家目录；符号链接不行就退回 junction。

    同名位置已经站着别的东西（用户自己的 skill）时不碰，也不假装接上了。
    """
    if os.path.lexists(str(link)):
        return _is_link(link)
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    try:
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _unlink_dir(link: Path) -> None:
    """只拆我们建的链接；真实目录一律不碰（那是用户自己的东西）。"""
    if not os.path.lexists(str(link)):
        return
    if not _is_link(link):
        return
    try:
        if link.is_symlink():
            link.unlink()
        else:
            # junction 只能整目录删（内部是指针，不会删到源文件）
            os.rmdir(link)
    except OSError:
        # 拆不掉就下次再试：绝不能退回 rmtree，那会顺着链接删到别处
        pass


class CapabilityStore:
    """能力的安装、卸载与启用。宿主不关心能力具体干什么。"""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        home_of: Callable[[str], Path | None] | None = None,
        bot_of: Callable[[str], Mapping[str, Any] | None] | None = None,
    ) -> None:
        base = Path(data_dir) / "capabilities"
        base.mkdir(parents=True, exist_ok=True)
        self.base = base
        self.root = Path(data_dir) / "extras"
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = base / "state.json"
        self.tmp_dir = base / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.home_of = home_of
        self.bot_of = bot_of

    # ---------------------------------------------------------------- 状态

    def _state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"installed": {}, "bots": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"installed": {}, "bots": {}}
        if not isinstance(data, dict):
            return {"installed": {}, "bots": {}}
        data.setdefault("installed", {})
        data.setdefault("bots", {})
        return data

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    # ---------------------------------------------------------------- 清单

    def cap_dir(self, cap_id: str) -> Path:
        return self.root / _safe_id(cap_id)

    def manifest(self, cap_id: str) -> dict[str, Any] | None:
        """读能力自述；id 对不上或字段缺失就当没装好。"""
        path = self.cap_dir(cap_id) / "manifest.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(data, dict) or str(data.get("id") or "") != _safe_id(cap_id):
            return None
        return data

    def skill_dir(self, cap_id: str) -> Path | None:
        manifest = self.manifest(cap_id)
        if manifest is None:
            return None
        path = self.cap_dir(cap_id) / str(manifest.get("skill") or "skill")
        return path if path.is_dir() else None

    def installed(self) -> list[dict[str, Any]]:
        """已装能力：目录在、manifest 读得出来才算。"""
        rows: list[dict[str, Any]] = []
        for item in sorted(p for p in self.root.iterdir() if p.is_dir()):
            manifest = self.manifest(item.name)
            if manifest is None:
                continue
            rows.append(
                {
                    "id": str(manifest.get("id")),
                    "name": str(manifest.get("name") or manifest.get("id")),
                    "version": str(manifest.get("version") or "0.0.0"),
                    "summary": str(manifest.get("summary") or ""),
                }
            )
        return rows

    # ---------------------------------------------------------------- 商店

    def _read_catalog(self) -> tuple[list[dict[str, Any]], str]:
        """拉官方清单；拉不到就用上次存下的那份，本地已装的照旧列出。

        商店打开时不能干等网络：上次拉成功的那份 JSON 落盘缓存 6 小时，
        这段时间直接用它，省得每次点开都卡在远程请求上。
        """
        cache = self.root / "catalog.cache.json"
        saved = self._cached_raw(cache)
        if saved is not None and time.time() - saved[0] < 6 * 3600:
            rows, _ = self._parse_catalog(saved[1])
            if rows:
                return rows, ""
        try:
            raw = _read_remote(DEFAULT_CATALOG, timeout=8)
        except (OSError, ValueError) as exc:
            if saved is not None:
                rows, _ = self._parse_catalog(saved[1])
                if rows:
                    return rows, ""
            return [], f"清单读取失败：{exc}"
        self._save_cache(cache, raw)
        return self._parse_catalog(raw)

    @staticmethod
    def _cached_raw(cache: Path) -> tuple[float, str] | None:
        try:
            blob = json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(blob, dict):
            return None
        raw, at = blob.get("raw"), blob.get("at")
        if not isinstance(raw, str) or not isinstance(at, (int, float)):
            return None
        return float(at), raw

    @staticmethod
    def _save_cache(cache: Path, raw: str) -> None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(
                json.dumps({"at": time.time(), "raw": raw}, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass

    @staticmethod
    def _parse_catalog(raw: str) -> tuple[list[dict[str, Any]], str]:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return [], f"清单不是合法 JSON：{exc}"
        items = data.get("capabilities") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return [], "清单里没有 capabilities 列表"
        origin = DEFAULT_CATALOG.rsplit("/", 1)[0]
        rows: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            row = dict(item)
            row["id"] = _safe_id(str(row["id"]))
            row["origin"] = origin
            rows.append(row)
        return rows, ""

    def catalog(self) -> dict[str, Any]:
        entries, error = self._read_catalog()
        installed = {row["id"]: row for row in self.installed()}
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in entries:
            cid = entry["id"]
            seen.add(cid)
            local = installed.get(cid)
            version = str(entry.get("version") or "0.0.0")
            rows.append(
                {
                    "id": cid,
                    "name": str(entry.get("name") or cid),
                    "summary": str(entry.get("summary") or ""),
                    "version": version,
                    "installed": local is not None,
                    "installedVersion": local["version"] if local else "",
                    "update": bool(local and _newer(version, local["version"])),
                    "url": str(entry.get("url") or ""),
                    "sha256": str(entry.get("sha256") or ""),
                    "origin": str(entry.get("origin") or ""),
                }
            )
        # 官方下架了、本地还装着的：必须列出来，否则卸不掉。
        for cid, local in installed.items():
            if cid in seen:
                continue
            rows.append(
                {
                    "id": cid,
                    "name": local["name"],
                    "summary": local["summary"],
                    "version": local["version"],
                    "installed": True,
                    "installedVersion": local["version"],
                    "update": False,
                    "url": "",
                    "sha256": "",
                    "origin": "",
                    "orphan": True,
                }
            )
        return {"error": error, "capabilities": rows}

    # ---------------------------------------------------------------- 安装

    def _entry(self, cap_id: str) -> dict[str, Any] | None:
        for row in self.catalog()["capabilities"]:
            if row["id"] == _safe_id(cap_id):
                return row
        return None

    def _fetch_zip(self, entry: Mapping[str, Any], dest: Path) -> Path:
        url = str(entry.get("url") or "")
        origin = str(entry.get("origin") or "")
        # 清单里的 url 常写成同目录的相对文件名，要拼成完整地址。
        if url and not url.startswith(("http://", "https://")):
            url = f"{origin.rstrip('/')}/{url.lstrip('/')}"
        if not url.startswith(("http://", "https://")):
            raise ValueError("清单里这一项没有可用的下载地址")
        with urllib.request.urlopen(url, timeout=120) as resp, dest.open("wb") as fh:  # noqa: S310
            shutil.copyfileobj(resp, fh)
        return dest

    def install(self, cap_id: str) -> dict[str, Any]:
        """下载 → 校验 → 解到临时目录 → 换上去。失败不动现有目录。"""
        cid = _cap_id(cap_id)
        row = self._entry(cid)
        if not row:
            raise ValueError(f"商店里没有这个能力：{cid}")

        staging = self.tmp_dir / f"{cid}-{int(datetime.now().timestamp() * 1000)}"
        staging.mkdir(parents=True, exist_ok=True)
        archive = self.tmp_dir / f"{cid}.zip"
        try:
            self._fetch_zip(row, archive)
            want = str(row.get("sha256") or "")
            if want and _sha256(archive) != want.lower():
                raise ValueError("能力包校验失败（sha256 不匹配）")
            unpack = staging / "unpack"
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(unpack)
            manifest_path = _find_manifest(unpack)
            if manifest_path is None:
                raise ValueError("能力包里没有 manifest.json")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if str(manifest.get("id") or "") != cid:
                raise ValueError(f"能力包型号不符：包内 id 是 {manifest.get('id')}")
            payload = manifest_path.parent

            target = self.cap_dir(cid)
            backup = self.tmp_dir / f"{cid}.old"
            if target.exists():
                if backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)
                target.replace(backup)
            try:
                shutil.copytree(payload, target)
            except OSError:
                if backup.exists() and not target.exists():
                    backup.replace(target)
                raise
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

            data = self._state()
            data["installed"][cid] = {
                "version": str(manifest.get("version") or "0.0.0"),
                "installedAt": _now(),
            }
            self._save(data)
            # 装好就把所有勾了它的 Bot 重新接一次（新增的能力才需要链接）。
            for bot_id, per in (data.get("bots") or {}).items():
                if (per or {}).get(cid, {}).get("enabled"):
                    self._sync_links(bot_id)
            return self.manifest(cid) or {}
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            archive.unlink(missing_ok=True)

    def uninstall(self, cap_id: str) -> dict[str, Any]:
        cid = _cap_id(cap_id)
        data = self._state()
        for bot_id in list((data.get("bots") or {}).keys()):
            self._unlink(bot_id, cid)
            per = data["bots"].get(bot_id) or {}
            per.pop(cid, None)
        data["installed"].pop(cid, None)
        self._save(data)
        shutil.rmtree(self.cap_dir(cid), ignore_errors=True)
        return {"ok": True, "id": cid}

    # ---------------------------------------------------------------- 每只 Bot

    def bot_caps(self, bot_id: str) -> list[dict[str, Any]]:
        """这只 Bot 视角的能力列表：装了的都列，带上启用状态。"""
        data = self._state()
        per = (data.get("bots") or {}).get(str(bot_id)) or {}
        rows: list[dict[str, Any]] = []
        for cap in self.installed():
            cfg = dict(per.get(cap["id"]) or {})
            rows.append({**cap, "enabled": bool(cfg.get("enabled"))})
        return rows

    def set_bot_cap(self, bot_id: str, cap_id: str, *, enabled: bool | None = None) -> dict[str, Any]:
        cid = _cap_id(cap_id)
        if self.manifest(cid) is None:
            raise KeyError(f"没有这个能力：{cid}")
        data = self._state()
        bots = data.setdefault("bots", {})
        per = bots.setdefault(str(bot_id), {})
        cfg = dict(per.get(cid) or {})
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        per[cid] = cfg
        self._save(data)
        self._sync_links(str(bot_id))
        return {"ok": True, "id": cid, "enabled": bool(cfg.get("enabled"))}

    def _sync_links(self, bot_id: str) -> list[str]:
        """按启用清单重建该 Bot 的能力 skill 链接。禁用/卸载的要掐掉。"""
        home = self.home_of(bot_id) if self.home_of else None
        if home is None:
            return []
        data = self._state()
        per = (data.get("bots") or {}).get(bot_id) or {}
        made: list[str] = []
        installed = {row["id"] for row in self.installed()}
        for cid in installed:
            enabled = bool((per.get(cid) or {}).get("enabled"))
            skill = self.skill_dir(cid) if enabled else None
            if skill is not None:
                for rel in SKILL_TARGET_DIRS:
                    if _link_dir(Path(home) / rel / cid, skill):
                        made.append(f"{rel}/{cid}")
            else:
                self._unlink(bot_id, cid)
        for cid in list(per.keys()):
            if cid not in installed:
                self._unlink(bot_id, cid)
        return made

    def _unlink(self, bot_id: str, cid: str) -> None:
        home = self.home_of(bot_id) if self.home_of else None
        if home is None:
            return
        for rel in SKILL_TARGET_DIRS:
            _unlink_dir(Path(home) / rel / cid)


# -------------------------------------------------------------------- 工具


def _safe_id(text: str) -> str:
    keep = [ch for ch in str(text or "") if ch.isalnum() or ch in "-_."]
    return "".join(keep)[:64]


def _cap_id(text: str) -> str:
    """外部传进来的能力 id：必须是一段安全目录名。

    空串、`.`、`..`、以点开头的都拒——它们拼出来的路径会落到 ``extras`` 之外。
    """
    cid = _safe_id(text)
    if not cid or cid.startswith(".") or ".." in cid:
        raise ValueError(f"能力 id 不合法：{text!r}")
    return cid


def _find_manifest(root: Path) -> Path | None:
    """zip 里可能多套一层目录，找到 manifest.json 所在的那层。"""
    direct = root / "manifest.json"
    if direct.is_file():
        return direct
    for item in root.iterdir():
        if item.is_dir():
            nested = item / "manifest.json"
            if nested.is_file():
                return nested
    return None


# -------------------------------------------------------------------- 路由


def attach_capability_routes(app: Any, *, store: CapabilityStore, bot_store: Any = None) -> None:
    from fastapi.responses import JSONResponse

    def _bot_ok(bot_id: str) -> bool:
        if bot_store is None:
            return True
        return bot_store.get(bot_id) is not None

    @app.get("/capabilities", name="caps.list")
    def caps_list() -> dict[str, Any]:
        return {"ok": True, "capabilities": store.installed()}

    @app.get("/capabilities/catalog", name="caps.catalog")
    def caps_catalog() -> dict[str, Any]:
        return {"ok": True, **store.catalog()}

    @app.post("/capabilities/install", name="caps.install")
    def caps_install(payload: dict[str, Any]) -> Any:
        cid = str(payload.get("id") or "")
        try:
            manifest = store.install(cid)
        except (ValueError, OSError, KeyError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "reason": str(exc)})
        return {"ok": True, "id": cid, "version": str(manifest.get("version") or "")}

    @app.post("/capabilities/uninstall", name="caps.uninstall")
    def caps_uninstall(payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **store.uninstall(str(payload.get("id") or ""))}
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "reason": str(exc)})

    @app.get("/bots/{bot_id}/capabilities", name="caps.bot.list")
    def caps_bot_list(bot_id: str) -> dict[str, Any]:
        return {"ok": True, "capabilities": store.bot_caps(bot_id)}

    @app.post("/bots/{bot_id}/capabilities/{cap_id}", name="caps.bot.set")
    def caps_bot_set(bot_id: str, cap_id: str, payload: dict[str, Any]) -> Any:
        if not _bot_ok(bot_id):
            return JSONResponse(status_code=404, content={"ok": False, "reason": "没有这个 Bot"})
        enabled = payload.get("enabled")
        try:
            result = store.set_bot_cap(
                bot_id,
                cap_id,
                enabled=None if enabled is None else bool(enabled),
            )
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "reason": str(exc)})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "reason": str(exc)})
        return {"ok": True, **result}


__all__ = [
    "CapabilityStore",
    "attach_capability_routes",
]
